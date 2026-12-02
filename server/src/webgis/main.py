import csv
import io
import json
import logging
from io import BytesIO
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from webgis.annotator import ensure_token, read_token
from webgis.profiles import get_profile
from webgis.settings import Settings
from webgis.storage import get_store
from webgis.storage.base import (
    Busy,
    NotPending,
    Submission,
    InvalidData,
    Unauthorized,
    UnknownLocation,
)
from webgis.storage.datasets import contained, is_safe_segment, load_locations


def _safe_segment(value: str, what: str) -> str:
    if not is_safe_segment(value):
        raise HTTPException(status_code=400, detail=f"invalid {what}")
    return value


def _under(root: Path, path: Path) -> Path:
    normalized = contained(root, path)
    if normalized is None:
        raise HTTPException(status_code=400, detail="invalid path")
    return normalized


class ValidateIn(BaseModel):
    """Request body of /validate: the envelope fields, plus the profile's
    annotation fields flat alongside them (kept in model_extra)."""

    model_config = ConfigDict(extra="allow")

    feature_id: str = ""
    comment: str | None = None
    skipped_reason: str | None = None
    elapsed_ms: int | float | None = None

    @field_validator("feature_id", mode="before")
    @classmethod
    def _id_as_str(cls, v):
        return str(v) if isinstance(v, int) and not isinstance(v, bool) else v


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    images_dir = settings.images_dir
    store = get_store(settings)
    top, location_config = load_locations(settings.locations_path)
    check = getattr(store, "startup_check", None)
    if settings.db_mode == "postgres" and check is not None:
        try:
            check()
        except Exception:  # the check only reports; never block startup
            logging.getLogger(__name__).warning("startup check failed", exc_info=True)

    # No interactive API docs: the app has no authentication, so do not advertise routes.
    app = FastAPI(root_path=settings.base_path, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.store = store
    app.state.location_config = location_config
    app.mount("/images", StaticFiles(directory=images_dir), name="images")
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="static")

    def _error(status: int):
        def handler(request: Request, exc: Exception):
            return JSONResponse({"detail": str(exc)}, status_code=status)

        return handler

    app.add_exception_handler(UnknownLocation, _error(404))
    app.add_exception_handler(NotPending, _error(409))
    app.add_exception_handler(Unauthorized, _error(401))
    app.add_exception_handler(InvalidData, _error(422))

    def _busy(request: Request, exc: Exception):
        return JSONResponse(
            {"detail": str(exc) or "busy, retry"},
            status_code=503,
            headers={"Retry-After": "1"},
        )

    app.add_exception_handler(Busy, _busy)

    @app.get("/geo-dataset")
    def geo_dataset(location: str):
        _safe_segment(location, "location")
        return store.features(location)

    @app.get("/locations")
    def locations():
        """Served locations with their display name (locations.json "title", else the key)."""
        return [
            {"key": loc, "title": location_config.get(loc, {}).get("title", loc)}
            for loc in store.list_locations()
        ]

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
    def session_validate(session_id: str, body: ValidateIn, request: Request):
        if not body.feature_id:
            raise HTTPException(status_code=400, detail="feature_id required")
        token = read_token(request) or ""
        location = store.session_location(session_id, token)
        profile = get_profile(location_config.get(location, {}).get("profile"))
        try:
            data = profile.validate_data(body.model_extra or {})
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=json.loads(exc.json())) from exc
        sub = Submission(
            feature_id=body.feature_id,
            data=data,
            comment=body.comment,
            skipped_reason=body.skipped_reason,
            elapsed_ms=body.elapsed_ms,
        )
        result = store.submit(session_id, token, sub)
        return {"status": result.status, "progress": result.progress.model_dump()}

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
    def export(case_study: str, format: str = "csv", history: bool = False):
        _safe_segment(case_study, "case_study")
        rows = store.export(case_study, history)
        profile = get_profile(location_config.get(case_study, {}).get("profile"))
        if format == "json":
            return Response(
                json.dumps([profile.export_record(r) for r in rows], indent=1),
                media_type="application/json",
                headers={
                    "Content-Disposition": f'attachment; filename="{case_study}_validations.json"'
                },
            )
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(profile.csv_header(top))
        for r in rows:
            writer.writerow(profile.csv_row(r, top))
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

    @app.get("/facilitator/activity")
    def facilitator_activity(minutes: int = 5):
        activity = getattr(store, "activity", None)
        if activity is None:
            raise HTTPException(status_code=404, detail="activity needs the postgres store")
        if minutes < 1:
            raise HTTPException(status_code=400, detail="minutes must be >= 1")
        return activity(minutes)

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
