import csv
import io
import json
import os
import re
from io import BytesIO
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image

from webgis.annotator import ensure_token, read_token
from webgis.settings import Settings
from webgis.storage import get_store
from webgis.storage.base import (
    NotPending,
    SubmitIn,
    Unauthorized,
    UnknownLocation,
    decision_status,
)
from webgis.storage.datasets import load_locations

# User-supplied path segments (location names, image base dirs, file names) must
# be plain names: no separators, no leading dot, no "..". Paths built from them
# are additionally checked to lie inside their root directory (lexically, so
# that image folders may contain symlinks to files stored elsewhere).
_SAFE_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _safe_segment(value: str, what: str) -> str:
    if not value or ".." in value or not _SAFE_SEGMENT.fullmatch(value):
        raise HTTPException(status_code=400, detail=f"invalid {what}")
    return value


def _under(root: Path, path: Path) -> Path:
    normalized = Path(os.path.normpath(path))
    if not normalized.is_relative_to(Path(os.path.normpath(root))):
        raise HTTPException(status_code=400, detail="invalid path")
    return normalized


def _csv_safe(value):
    """Neutralise spreadsheet formula injection: a cell starting with = + - @
    (or tab/CR) is executed by Excel/LibreOffice when the CSV is opened."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    images_dir = settings.images_dir
    store = get_store(settings)
    ces_values, location_config = load_locations(settings.locations_path)

    # No interactive API docs: the app has no authentication, so do not advertise routes.
    app = FastAPI(root_path=settings.base_path, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.store = store
    app.state.ces_values = ces_values
    app.state.location_config = location_config
    app.mount("/images", StaticFiles(directory=images_dir), name="images")

    def _error(status: int):
        def handler(request: Request, exc: Exception):
            return JSONResponse({"detail": str(exc)}, status_code=status)

        return handler

    app.add_exception_handler(UnknownLocation, _error(404))
    app.add_exception_handler(NotPending, _error(409))
    app.add_exception_handler(Unauthorized, _error(401))

    @app.get("/geo-dataset")
    def geo_dataset(location: str):
        _safe_segment(location, "location")
        return store.features(location)

    @app.get("/locations")
    def locations():
        return store.list_locations()

    @app.get("/evaluate")
    def evaluate(id: str):
        print(f"[evaluate] id={id}")
        return {"id": id, "status": "logged"}

    @app.post("/evaluate")
    async def evaluate_post(payload: dict):
        print(f"[evaluate] POST {payload}")
        return {"status": "logged", "received": payload}

    @app.get("/world")
    def world():
        path = settings.world_path
        with path.open(encoding="utf-8") as f:
            return json.load(f)

    @app.get("/scaled")
    def scaled(base: str, name: str, max_side: int = 400):
        _safe_segment(base, "base")
        _safe_segment(name, "name")
        max_side = max(16, min(max_side, 2000))
        path = _under(images_dir, images_dir / base / "orig" / name)
        if not path.is_file():
            raise HTTPException(status_code=404, detail=f"missing image: {path.name}")
        with Image.open(path) as img:
            img = img.convert("RGB")
            img.thumbnail((max_side, max_side))
            buf = BytesIO()
            img.save(buf, format="JPEG", quality=85)
        return Response(buf.getvalue(), media_type="image/jpeg")

    # ---------------------------------------------------------------------------
    # Workshop validation mode
    # ---------------------------------------------------------------------------

    @app.post("/session")
    def create_session(payload: dict, request: Request, response: Response):
        case_study = (payload.get("case_study") or "").strip()
        participant = (payload.get("participant") or "").strip()
        if not case_study or not participant:
            raise HTTPException(status_code=400, detail="case_study and participant required")
        _safe_segment(case_study, "location")
        token = ensure_token(request, response, settings.base_path)
        info = store.open_session(case_study, participant, None, token)
        return info.model_dump()

    @app.get("/session/{session_id}/next")
    def session_next(session_id: str, request: Request):
        item = store.next_item(session_id, read_token(request) or "")
        return item.model_dump(exclude_unset=True)

    @app.post("/session/{session_id}/validate")
    def session_validate(session_id: str, payload: dict, request: Request):
        feature_id = str(payload.get("feature_id") or "")
        if not feature_id:
            raise HTTPException(status_code=400, detail="feature_id required")
        body = SubmitIn(
            feature_id=feature_id,
            nature_elements=payload.get("nature_elements"),  # image|text|both|none|None
            ces_judgments=payload.get("ces_judgments") or {},
            comment=payload.get("comment"),
            location_incorrect=bool(payload.get("location_incorrect")),
            indoor=bool(payload.get("indoor")),
            skipped_reason=payload.get("skipped_reason"),
            elapsed_ms=payload.get("elapsed_ms"),
        )
        prog = store.submit(session_id, read_token(request) or "", body)
        return {"status": decision_status(body), "progress": prog.model_dump()}

    @app.post("/session/{session_id}/back")
    def session_back(session_id: str, request: Request):
        result = store.back(session_id, read_token(request) or "")
        return result.model_dump(exclude_unset=True)

    @app.get("/session/{session_id}/progress")
    def session_progress(session_id: str, request: Request):
        return store.progress(session_id, read_token(request) or "").model_dump()

    @app.get("/session/{session_id}/done")
    def session_done(session_id: str, request: Request):
        return store.done(session_id, read_token(request) or "")

    @app.get("/export/{case_study}")
    def export(case_study: str, format: str = "csv"):
        _safe_segment(case_study, "case_study")
        records = [r.model_dump() for r in store.export(case_study)]
        if format == "json":
            return Response(
                json.dumps(records, indent=1),
                media_type="application/json",
                headers={
                    "Content-Disposition": f'attachment; filename="{case_study}_validations.json"'
                },
            )
        buf = io.StringIO()
        ces_cols = [v["key"] for v in ces_values]
        writer = csv.writer(buf)
        writer.writerow(
            ["case_study", "participant", "session_id", "feature_id",
             "nature_elements", "location_incorrect", "indoor"]
            + [f"ces_{k}" for k in ces_cols]
            + ["comment", "skipped_reason", "elapsed_ms", "created_at"]
        )
        for rec in records:
            j = rec["ces_judgments"]
            writer.writerow(
                [
                    rec["case_study"],
                    _csv_safe(rec["participant"]),
                    rec["session_id"],
                    rec["feature_id"],
                    rec["nature_elements"] or "",
                    "yes" if rec["location_incorrect"] else "",
                    "yes" if rec["indoor"] else "",
                ]
                + [
                    "agree"
                    if j.get(k) is True
                    else "disagree"
                    if j.get(k) is False
                    else "added"
                    if j.get(k) == "added"
                    else ""
                    for k in ces_cols
                ]
                + [
                    _csv_safe(rec["comment"] or ""),
                    _csv_safe(rec["skipped_reason"] or ""),
                    rec["elapsed_ms"] if rec["elapsed_ms"] is not None else "",
                    rec["created_at"],
                ]
            )
        return Response(
            "\ufeff" + buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{case_study}_validations.csv"'
            },
        )

    @app.get("/facilitator/summary")
    def facilitator_summary():
        return store.summary()

    if settings.web_dist is not None and settings.web_dist.is_dir():
        app.mount("/", StaticFiles(directory=settings.web_dist, html=True), name="web")
    return app


# uvicorn loads "webgis.main:app" through this lazy attribute; keep it.
_app = None


def _default_app() -> FastAPI:
    global _app
    if _app is None:
        _app = create_app()
    return _app


def __getattr__(name):
    """Module-level `app` for uvicorn (webgis.main:app), built on first use so
    importing this module does not touch the data directory."""
    if name == "app":
        return _default_app()
    raise AttributeError(name)


def run():
    import socket
    import uvicorn

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        lan_ip = s.getsockname()[0]
        s.close()
    except OSError:
        lan_ip = "127.0.0.1"
    app = _default_app()
    settings = app.state.settings
    port = settings.port
    print(f"\n  Local:   http://127.0.0.1:{port}")
    if settings.host == "0.0.0.0":
        print(f"  Network: http://{lan_ip}:{port}  <-use this")
    print()
    uvicorn.run(app, host=settings.host, port=port)


if __name__ == "__main__":
    run()
