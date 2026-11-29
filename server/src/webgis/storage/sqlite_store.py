"""SQLite-backed Store (the original workshop storage)."""

import json
import sqlite3
from datetime import datetime, timezone

from webgis.settings import Settings
from webgis.storage.base import (
    BackResult,
    InvalidData,
    ExportRow,
    NextItem,
    NotPending,
    Progress,
    SessionInfo,
    Submission,
    SubmitResult,
    UnknownSession,
    decision_status,
)
from webgis.profiles import get_profile
from webgis.storage.datasets import DEFAULT_TARGET, dataset_path, load_locations, seed_for


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# The sqlite schema is the original workshop one: the annotation `data` lives in
# dedicated columns. These two functions are the only place that knows them.
_PREVIOUS_KEYS = ("ces_judgments", "location_incorrect", "indoor")


_LEGACY_KEYS = ("nature_elements", "ces_judgments", "location_incorrect", "indoor")


def _check_persistable(data: dict) -> None:
    """The legacy store only persists its own columns; refuse the rest loudly."""
    unknown = sorted(set(data) - set(_LEGACY_KEYS))
    if unknown:
        raise InvalidData(f"sqlite store cannot persist data keys: {', '.join(unknown)}")
    for key in ("nature_elements", "location_incorrect", "indoor"):
        if isinstance(data.get(key), (dict, list)):
            raise InvalidData(f"sqlite store needs a scalar for {key}")
    if not isinstance(data.get("ces_judgments") or {}, dict):
        raise InvalidData("sqlite store needs an object for ces_judgments")


def _data_to_columns(data: dict) -> tuple:
    """(nature_elements, ces_judgments json, location_incorrect, indoor)"""
    _check_persistable(data)
    return (
        data.get("nature_elements"),
        json.dumps(data.get("ces_judgments") or {}),
        1 if data.get("location_incorrect") else 0,
        1 if data.get("indoor") else 0,
    )


def _data_from_row(r) -> dict:
    return {
        "nature_elements": r["nature_elements"],
        "ces_judgments": json.loads(r["ces_judgments"] or "{}"),
        "location_incorrect": bool(r["location_incorrect"]),
        "indoor": bool(r["indoor"]),
    }


class SqliteStore:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.filtered_dir = settings.filtered_dir
        self.top, self.location_config = load_locations(settings.locations_path)
        for name, cfg in self.location_config.items():
            get_profile(cfg.get("profile"))  # fail early on an unknown profile
            rule = (cfg.get("evaluator") or {}).get("not_relevant")
            if rule is not None and not (
                isinstance(rule, dict) and "field" in rule and "value" in rule
            ):
                raise ValueError(
                    f"location {name}: evaluator.not_relevant needs 'field' and 'value'"
                )
        self._dataset_cache: dict = {}
        self._init_db()
        self._migrate_db()

    # -- db plumbing ---------------------------------------------------------

    def _db(self):
        conn = sqlite3.connect(self.settings.sqlite_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self):
        with self._db() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    case_study TEXT NOT NULL,
                    participant TEXT NOT NULL,
                    seed INTEGER NOT NULL,
                    target INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE (case_study, participant)
                );
                CREATE TABLE IF NOT EXISTS queue (
                    session_id INTEGER NOT NULL REFERENCES sessions(id),
                    position INTEGER NOT NULL,
                    feature_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    PRIMARY KEY (session_id, position)
                );
                CREATE TABLE IF NOT EXISTS validations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER NOT NULL REFERENCES sessions(id),
                    feature_id TEXT NOT NULL,
                    nature_elements TEXT,
                    ces_judgments TEXT,
                    comment TEXT,
                    skipped_reason TEXT,
                    elapsed_ms INTEGER,
                    created_at TEXT NOT NULL
                );
                """
            )

    def _migrate_db(self):
        with self._db() as conn:
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(validations)")]
            if "location_incorrect" not in cols:
                conn.execute(
                    "ALTER TABLE validations ADD COLUMN location_incorrect INTEGER DEFAULT 0"
                )
            if "indoor" not in cols:
                conn.execute("ALTER TABLE validations ADD COLUMN indoor INTEGER DEFAULT 0")
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(sessions)")]
            if "annotator_token" not in cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN annotator_token TEXT")

    @staticmethod
    def _sid(session_id: str) -> int:
        try:
            return int(session_id)
        except ValueError:
            raise UnknownSession("unknown session") from None

    @staticmethod
    def _progress(conn, session_id: int) -> Progress:
        ses = conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if ses is None:
            raise UnknownSession("unknown session")
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM queue WHERE session_id=? GROUP BY status",
            (session_id,),
        ).fetchall()
        counts = {r["status"]: r["n"] for r in rows}
        validated = counts.get("validated", 0) + counts.get("not_relevant", 0)
        created = datetime.fromisoformat(ses["created_at"])
        elapsed_s = int((datetime.now(timezone.utc) - created).total_seconds())
        return Progress(
            validated=validated,
            skipped=counts.get("skipped", 0),
            pending=counts.get("pending", 0),
            target=ses["target"],
            elapsed_s=elapsed_s,
        )

    def _profile(self, location: str):
        return get_profile(self.location_config.get(location, {}).get("profile"))

    def _dataset(self, location: str):
        """Load, transform and index a case study's features (cached)."""
        if location in self._dataset_cache:
            return self._dataset_cache[location]
        path = dataset_path(self.filtered_dir, location)
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
        transform = self._profile(location).transform_for(location, self.location_config, self.top)
        by_id, order = {}, []
        for i, feat in enumerate(data["features"]):
            props = feat["properties"]
            if transform:
                props = transform(props)
            fid = str(props.get("id") or props.get("name") or i)
            by_id[fid] = {
                "type": "Feature",
                "geometry": feat["geometry"],
                "properties": props,
            }
            order.append(fid)
        base = self.location_config.get(location, {}).get("base_media_path", location)
        entry = {"by_id": by_id, "order": order, "base_media_path": base}
        self._dataset_cache[location] = entry
        return entry

    # -- Store ---------------------------------------------------------------

    def list_locations(self) -> list[str]:
        return sorted(p.stem for p in self.filtered_dir.glob("*.json"))

    def features(self, location: str) -> dict:
        path = dataset_path(self.filtered_dir, location)
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
        transform = self._profile(location).transform_for(location, self.location_config, self.top)
        if transform:
            for feat in data["features"]:
                feat["properties"] = transform(feat["properties"])
        config = self.location_config.get(location, {})
        for key in ("classification", "base_media_path", "popup_fields", "evaluator"):
            if key in config:
                data[key] = config[key]
        return data

    def open_session(
        self, location: str, participant: str, target: int | None, token: str
    ) -> SessionInfo:
        ds = self._dataset(location)  # validates the case study exists
        if target is None:
            target = int(
                self.location_config.get(location, {}).get("workshop_target", DEFAULT_TARGET)
            )
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE case_study=? AND participant=?",
                (location, participant),
            ).fetchone()
            if row is None:
                seed = seed_for(location, participant)
                profile = self._profile(location)
                cur = conn.execute(
                    "INSERT INTO sessions (case_study, participant, seed, target,"
                    " created_at, annotator_token) VALUES (?,?,?,?,?,?)",
                    (location, participant, seed, target, _now(), token),
                )
                session_id = cur.lastrowid
                queue = profile.build_queue(ds, seed, target)
                conn.executemany(
                    "INSERT INTO queue (session_id, position, feature_id) VALUES (?,?,?)",
                    [(session_id, i, fid) for i, fid in enumerate(queue)],
                )
            else:
                session_id = row["id"]
            prog = self._progress(conn, session_id)
        return SessionInfo(
            session_id=session_id,
            case_study=location,
            participant=participant,
            target=prog.target,
            progress=prog,
            **self._profile(location).session_extra(self.top),
        )

    def next_item(self, session_id: str, token: str) -> NextItem:
        sid = self._sid(session_id)
        with self._db() as conn:
            prog = self._progress(conn, sid)
            if prog.validated >= prog.target:
                return NextItem(done=True, progress=prog)
            ses = conn.execute("SELECT case_study FROM sessions WHERE id=?", (sid,)).fetchone()
            ds = self._dataset(ses["case_study"])
            while True:
                row = conn.execute(
                    "SELECT position, feature_id FROM queue"
                    " WHERE session_id=? AND status='pending' ORDER BY position LIMIT 1",
                    (sid,),
                ).fetchone()
                if row is None:
                    return NextItem(done=True, progress=prog)
                feature = ds["by_id"].get(row["feature_id"])
                if feature is not None:
                    break
                # The queue was built against an older version of the dataset.
                # Drop the stale entry instead of failing the whole session.
                print(
                    f"[session {sid}] feature {row['feature_id']} missing"
                    " from dataset, marking queue entry 'missing'"
                )
                conn.execute(
                    "UPDATE queue SET status='missing' WHERE session_id=? AND position=?",
                    (sid, row["position"]),
                )
            prog = self._progress(conn, sid)
        return NextItem(
            done=False,
            position=row["position"],
            feature_id=row["feature_id"],
            feature=feature,
            base_media_path=ds["base_media_path"],
            progress=prog,
        )

    def session_location(self, session_id: str, token: str) -> str:
        with self._db() as conn:
            row = conn.execute(
                "SELECT case_study FROM sessions WHERE id=?", (self._sid(session_id),)
            ).fetchone()
        if row is None:
            raise UnknownSession("unknown session")
        return row["case_study"]

    def submit(self, session_id: str, token: str, sub: Submission) -> SubmitResult:
        sid = self._sid(session_id)
        location = self.session_location(session_id, token)
        rule = self.location_config.get(location, {}).get("evaluator", {}).get("not_relevant")
        status = decision_status(sub, rule)
        _check_persistable(sub.data)
        with self._db() as conn:
            upd = conn.execute(
                "UPDATE queue SET status=? WHERE session_id=? AND feature_id=?"
                " AND status='pending'",
                (status, sid, sub.feature_id),
            )
            if upd.rowcount == 0:
                raise NotPending("post not pending (already validated?)")
            nature, judgments, incorrect, indoor = _data_to_columns(sub.data)
            conn.execute(
                "INSERT INTO validations (session_id, feature_id, nature_elements,"
                " ces_judgments, comment, skipped_reason, elapsed_ms,"
                " location_incorrect, indoor, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    sid,
                    sub.feature_id,
                    nature,
                    judgments,
                    sub.comment or None,
                    sub.skipped_reason or None,
                    sub.elapsed_ms,
                    incorrect,
                    indoor,
                    _now(),
                ),
            )
            return SubmitResult(status=status, progress=self._progress(conn, sid))

    def back(self, session_id: str, token: str) -> BackResult:
        """Undo the most recent decision of this session: delete its validation
        row, put the post back to 'pending' and return it (like next) together
        with the previous answers so the form can be pre-filled."""
        sid = self._sid(session_id)
        with self._db() as conn:
            self._progress(conn, sid)  # unknown session
            last = conn.execute(
                "SELECT * FROM validations WHERE session_id=? ORDER BY id DESC LIMIT 1",
                (sid,),
            ).fetchone()
            if last is None:
                raise NotPending("no previous post")
            ses = conn.execute("SELECT case_study FROM sessions WHERE id=?", (sid,)).fetchone()
            ds = self._dataset(ses["case_study"])
            feature = ds["by_id"].get(last["feature_id"])
            if feature is None:
                raise NotPending("previous post no longer in dataset")
            row = conn.execute(
                "SELECT position FROM queue WHERE session_id=? AND feature_id=?",
                (sid, last["feature_id"]),
            ).fetchone()
            conn.execute(
                "UPDATE queue SET status='pending' WHERE session_id=? AND feature_id=?",
                (sid, last["feature_id"]),
            )
            conn.execute("DELETE FROM validations WHERE id=?", (last["id"],))
            prog = self._progress(conn, sid)
        return BackResult(
            done=False,
            position=row["position"] if row else None,
            feature_id=last["feature_id"],
            feature=feature,
            base_media_path=ds["base_media_path"],
            progress=prog,
            previous={
                **{k: v for k, v in _data_from_row(last).items() if k in _PREVIOUS_KEYS},
                "comment": last["comment"],
                "skipped_reason": last["skipped_reason"],
            },
        )

    def progress(self, session_id: str, token: str) -> Progress:
        with self._db() as conn:
            return self._progress(conn, self._sid(session_id))

    def done(self, session_id: str, token: str) -> dict:
        sid = self._sid(session_id)
        with self._db() as conn:
            ses = conn.execute(
                "SELECT case_study FROM sessions WHERE id=?", (sid,)
            ).fetchone()
            if ses is None:
                raise UnknownSession("unknown session")
            rows = conn.execute(
                "SELECT feature_id, status FROM queue WHERE session_id=?"
                " AND status IN ('validated','not_relevant')",
                (sid,),
            ).fetchall()
        ds = self._dataset(ses["case_study"])
        feats = []
        for r in rows:
            f = ds["by_id"].get(r["feature_id"])
            if not f:
                continue
            p = f["properties"]
            feats.append(
                {
                    "type": "Feature",
                    "geometry": f["geometry"],
                    "properties": {
                        "id": r["feature_id"],
                        "status": r["status"],
                        **self._profile(ses["case_study"]).done_extra(p),
                    },
                }
            )
        return {"type": "FeatureCollection", "features": feats}

    def export(self, location: str, history: bool = False) -> list[ExportRow]:
        # history is meaningful for Postgres only: sqlite deletes undone rows.
        with self._db() as conn:
            rows = conn.execute(
                "SELECT v.*, s.participant, s.case_study FROM validations v"
                " JOIN sessions s ON s.id = v.session_id"
                " WHERE s.case_study=? ORDER BY v.created_at",
                (location,),
            ).fetchall()
        return [
            ExportRow(
                case_study=r["case_study"],
                participant=r["participant"],
                session_id=r["session_id"],
                feature_id=r["feature_id"],
                data=_data_from_row(r),
                comment=r["comment"],
                skipped_reason=r["skipped_reason"],
                elapsed_ms=r["elapsed_ms"],
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def summary(self) -> list[dict]:
        with self._db() as conn:
            sessions = conn.execute("SELECT * FROM sessions ORDER BY case_study").fetchall()
            out = []
            for s in sessions:
                prog = self._progress(conn, s["id"])
                last = conn.execute(
                    "SELECT MAX(created_at) AS t FROM validations WHERE session_id=?",
                    (s["id"],),
                ).fetchone()
                out.append(
                    {
                        "session_id": s["id"],
                        "case_study": s["case_study"],
                        "participant": s["participant"],
                        "validated": prog.validated,
                        "skipped": prog.skipped,
                        "target": prog.target,
                        "last_activity": last["t"],
                        "created_at": s["created_at"],
                    }
                )
        return out
