"""Postgres-backed Store on big5_databases annotation runs.

A location is offered when its config names an existing annotation setup
("annotation_setup"). The setup's one run is the session: session_id is the run
id, an annotator is a token (annotator_token), feature_id is the ppitem id.
Content-specific feature building lives in the location's Profile.
"""

import copy
import hashlib
import logging
import os
import threading
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, delete, func, select

from big5_databases.databases import annotation_runs as ar
from big5_databases.databases.meta_database import MetaDatabase
from big5_databases.databases.pg_ml_models import PgAnnotation, PgAnnotationSetup, PgRun

from webgis.profiles import get_profile
from webgis.settings import Settings
from webgis.storage.base import (
    BackResult,
    Busy,
    ExportRow,
    NextItem,
    NotPending,
    Progress,
    SessionInfo,
    Submission,
    SubmitResult,
    Unauthorized,
    UnknownLocation,
    UnknownSession,
    check_persistable,
    decision_status,
)
from webgis.storage.datasets import DEFAULT_TARGET, load_locations, validate_locations

logger = logging.getLogger(__name__)


def _post_ids(task) -> dict:
    """platform_id (input "id") and post_uid of a task; None for a ppitem no longer in the setup."""
    if task is None:
        return {"platform_id": None, "post_uid": None}
    pid = (task.input or {}).get("id")
    return {"platform_id": str(pid) if pid is not None else None, "post_uid": task.post_uid}


def _pseudonym(token: str) -> str:
    """Public stand-in for an annotator token: the token is the write credential, so export and summary
    show the first 12 hex characters of its sha256 instead."""
    return hashlib.sha256(token.encode()).hexdigest()[:12]

# keys the store adds to the stored data; not handed back to the form
_STORE_KEYS = ("status", "feature_id")


class PgStore:
    def __init__(self, settings: Settings, meta: MetaDatabase | None = None):
        self.settings = settings
        self.top, self.location_config = load_locations(settings.locations_path)
        validate_locations(self.location_config)
        self.meta = meta or MetaDatabase()
        self._cache: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._setups: dict[str, str] = {}  # location -> setup name (existing ones)
        with self.meta.db.get_session() as session:
            for name, cfg in self.location_config.items():
                setup_name = cfg.get("annotation_setup")
                if not setup_name:
                    continue
                exists = session.execute(
                    select(PgAnnotationSetup.id).where(PgAnnotationSetup.name == setup_name)
                ).first()
                if exists is None:
                    logger.warning(f"location {name}: annotation setup '{setup_name}' not found")
                    continue
                self._setups[name] = setup_name
        self._by_setup = {v: k for k, v in self._setups.items()}

    # -- helpers -------------------------------------------------------------

    def _session(self):
        return self.meta.db.get_session()

    def _profile(self, location: str):
        return get_profile(self.location_config.get(location, {}).get("profile"))

    def _setup(self, session, location: str) -> PgAnnotationSetup:
        name = self._setups.get(location)
        if name is None:
            raise UnknownLocation(f"unknown location: {location}")
        return session.execute(
            select(PgAnnotationSetup).where(PgAnnotationSetup.name == name)
        ).scalar_one()

    def _context(self, session, session_id: str, token: str | None):
        """(location, setup, run) of a session id; Unauthorized without a token."""
        if not token:
            raise Unauthorized("missing annotator token")
        try:
            run_id = int(session_id)
        except (TypeError, ValueError):
            raise UnknownSession("unknown session") from None
        run = session.get(PgRun, run_id)
        if run is None or run.annotation_setup_id is None:
            raise UnknownSession("unknown session")
        setup = session.get(PgAnnotationSetup, run.annotation_setup_id)
        location = self._by_setup.get(setup.name)
        if location is None:
            raise UnknownSession("unknown session")
        return location, setup, run

    def _entry(self, session, location: str, setup: PgAnnotationSetup) -> dict:
        """Cached tasks and features of a location (filled on first use)."""
        with self._lock:
            entry = self._cache.get(location)
            if entry is None:
                tasks = ar.load_tasks(session, setup)
                for t in tasks:
                    # plain data: ORM records are detached once the session closes
                    t.suggestions = {
                        role: copy.deepcopy(rec.output_data) if rec is not None else None
                        for role, rec in t.suggestions.items()
                    }
                entry = {
                    "order": [t.ppitem_id for t in tasks],
                    "tasks": {t.ppitem_id: t for t in tasks},
                    "features": {},
                }
                self._cache[location] = entry
            return entry

    def _feature(self, location: str, entry: dict, ppitem_id: int) -> dict:
        feature = entry["features"].get(ppitem_id)
        if feature is None:
            task = entry["tasks"][ppitem_id]
            cfg = self.location_config.get(location, {})
            profile = self._profile(location)
            props = {
                "ppitem_id": task.ppitem_id,
                "post_uid": task.post_uid,
                **profile.feature_properties(task.input, task.suggestions, cfg),
            }
            # the client keys features by properties.id: make it the feature id
            if "id" in props:
                props["source_id"] = props["id"]
            props["id"] = str(task.ppitem_id)
            transform = profile.transform_for(location, self.location_config, self.top)
            if transform:
                props = transform(props)
            feature = {
                "type": "Feature",
                "geometry": profile.feature_geometry(task.input),
                "properties": props,
            }
            entry["features"][ppitem_id] = feature
        return feature

    @staticmethod
    def _token_info(run, token: str) -> dict:
        """Persisted per-token data {participant, target} (run.info["tokens"])."""
        return ((run.info or {}).get("tokens") or {}).get(token) or {}

    def _target(self, location: str, total: int, run=None, token: str | None = None) -> int:
        """The token's requested target when stored, else the location's; capped at the total."""
        target = self._token_info(run, token).get("target") if run is not None else None
        if target is None:
            target = int(
                self.location_config.get(location, {}).get("workshop_target", DEFAULT_TARGET)
            )
        return min(int(target), total)

    def _progress(self, session, location: str, setup, run, token: str) -> Progress:
        rows = ar.current_annotations(session, run, token)
        skipped = sum(1 for r in rows if r.skipped_reason is not None)
        validated = len(rows) - skipped
        total = len(setup.config["ppitem_ids"])
        first = session.execute(
            select(func.min(PgAnnotation.created_at)).where(
                PgAnnotation.run_id == run.id, PgAnnotation.annotator_token == token
            )
        ).scalar_one()
        elapsed = int((datetime.now(timezone.utc) - first).total_seconds()) if first else 0
        return Progress(
            validated=validated,
            skipped=skipped,
            pending=max(total - len(rows), 0),
            target=self._target(location, total, run, token),
            elapsed_s=elapsed,
        )

    def _store_progress(self, session, run) -> None:
        run.progress = ar.run_progress(session, run)

    # -- startup check -------------------------------------------------------

    def startup_check(self) -> dict[str, dict]:
        """Per location: is its annotation setup found, and how many of the setup's
        images are missing under images_dir/<base_media_path>/orig.

        One pass per city (one directory listing, no per-image stat); logs one line
        per city (info when fine, warning otherwise). Never raises.
        """
        result: dict[str, dict] = {}
        for location, cfg in self.location_config.items():
            setup_name = cfg.get("annotation_setup")
            info = {"setup": location in self._setups, "images": 0, "images_missing": 0}
            result[location] = info
            try:
                if not setup_name:
                    logger.warning(f"startup check {location}: no annotation_setup configured")
                    continue
                if not info["setup"]:
                    logger.warning(
                        f"startup check {location}: annotation setup '{setup_name}' not found"
                    )
                    continue
                with self._session() as session:
                    entry = self._entry(session, location, self._setup(session, location))
                orig = self.settings.images_dir / cfg.get("base_media_path", location) / "orig"
                try:
                    with os.scandir(orig) as it:
                        present = {e.name for e in it}
                except OSError:
                    present = set()
                missing = 0
                for pid in entry["order"]:
                    name = self._feature(location, entry, pid)["properties"].get("image_name")
                    info["images"] += 1
                    if not name or name not in present:
                        missing += 1
                        logger.debug(f"startup check {location}: missing image {name!r} (ppitem {pid})")
                info["images_missing"] = missing
                if missing:
                    logger.warning(
                        f"startup check {location}: setup '{setup_name}' ok, "
                        f"{missing} of {info['images']} images missing in {orig}"
                    )
                else:
                    logger.info(
                        f"startup check {location}: setup '{setup_name}' ok, "
                        f"all {info['images']} images present"
                    )
            except Exception:
                logger.warning(f"startup check {location} failed", exc_info=True)
        return result

    # -- Store ---------------------------------------------------------------

    def list_locations(self) -> list[str]:
        return sorted(self._setups)

    def features(self, location: str) -> dict:
        with self._session() as session:
            setup = self._setup(session, location)
            entry = self._entry(session, location, setup)
        data = {
            "type": "FeatureCollection",
            "features": [self._feature(location, entry, pid) for pid in entry["order"]],
        }
        config = self.location_config.get(location, {})
        for key in ("classification", "base_media_path", "popup_fields", "evaluator"):
            if key in config:
                data[key] = config[key]
        return data

    def open_session(
        self, location: str, participant: str, target: int | None, token: str
    ) -> SessionInfo:
        if not token:
            raise Unauthorized("missing annotator token")
        with self._session() as session:
            setup = self._setup(session, location)
            run = ar.get_or_create_setup_run(session, setup)
            # lock the run row: concurrent sessions update run.info read-modify-write
            session.execute(select(PgRun.id).where(PgRun.id == run.id).with_for_update())
            session.refresh(run)
            info = dict(run.info or {})
            tokens = dict(info.get("tokens") or {})
            entry = dict(tokens.get(token) or {})
            entry["participant"] = participant
            if target is not None:
                entry["target"] = int(target)
            tokens[token] = entry
            run.info = {**info, "tokens": tokens}
            prog = self._progress(session, location, setup, run, token)
            session_id = str(run.id)
        return SessionInfo(
            session_id=session_id,
            case_study=location,
            participant=participant,
            target=prog.target,
            progress=prog,
            **self._profile(location).session_extra(self.top),
        )

    def next_item(self, session_id: str, token: str) -> NextItem:
        with self._session() as session:
            location, setup, run = self._context(session, session_id, token)
            entry = self._entry(session, location, setup)
            prog = self._progress(session, location, setup, run, token)
            if prog.validated >= prog.target:
                return NextItem(done=True, progress=prog)
            order = ar.queue_order(entry["order"], token)
            try:
                pid = ar.claim_next(
                    session, run, token, order, setup.config.get("max_annotators_per_task")
                )
            except ar.ClaimContendedError as exc:
                raise Busy(str(exc)) from exc
            if pid is None:
                return NextItem(done=True, progress=prog)
            feature = self._feature(location, entry, pid)
            return NextItem(
                done=False,
                position=entry["order"].index(pid),
                feature_id=str(pid),
                feature=feature,
                base_media_path=self.location_config.get(location, {}).get(
                    "base_media_path", location
                ),
                progress=prog,
            )

    def session_location(self, session_id: str, token: str) -> str:
        with self._session() as session:
            return self._context(session, session_id, token)[0]

    def submit(self, session_id: str, token: str, sub: Submission) -> SubmitResult:
        check_persistable(sub.data)
        try:
            ppitem_id = int(sub.feature_id)
        except ValueError:
            raise NotPending("unknown post") from None
        with self._session() as session:
            location, setup, run = self._context(session, session_id, token)
            rule = (self.location_config.get(location, {}).get("evaluator") or {}).get(
                "not_relevant"
            )
            status = decision_status(sub, rule)
            data = {**sub.data, "status": status, "feature_id": sub.feature_id}
            elapsed = None if sub.elapsed_ms is None else int(round(sub.elapsed_ms))
            try:
                ar.submit_annotation(
                    session,
                    run,
                    token,
                    ppitem_id,
                    data,
                    self._token_info(run, token).get("participant") or _pseudonym(token),
                    comment=sub.comment,
                    skipped_reason=sub.skipped_reason,
                    elapsed_ms=elapsed,
                )
            except (ar.NotClaimed, ValueError) as exc:
                raise NotPending("post not pending (not claimed)") from exc
            self._store_progress(session, run)
            prog = self._progress(session, location, setup, run, token)
        return SubmitResult(status=status, progress=prog)

    def back(self, session_id: str, token: str) -> BackResult:
        with self._session() as session:
            location, setup, run = self._context(session, session_id, token)
            removed = ar.delete_last_annotation(session, run, token)
            if removed is None:
                raise NotPending("no previous post")
            entry = self._entry(session, location, setup)
            if removed.ppitem_id not in entry["tasks"]:
                raise NotPending("previous post no longer in the setup")
            self._store_progress(session, run)
            prog = self._progress(session, location, setup, run, token)
            keys = self._profile(location).previous_keys
            previous = {
                **{
                    k: v
                    for k, v in removed.data.items()
                    if k not in _STORE_KEYS and (keys is None or k in keys)
                },
                "comment": removed.comment,
                "skipped_reason": removed.skipped_reason,
            }
            return BackResult(
                done=False,
                position=entry["order"].index(removed.ppitem_id),
                feature_id=str(removed.ppitem_id),
                feature=self._feature(location, entry, removed.ppitem_id),
                base_media_path=self.location_config.get(location, {}).get(
                    "base_media_path", location
                ),
                progress=prog,
                previous=previous,
            )

    def progress(self, session_id: str, token: str) -> Progress:
        with self._session() as session:
            location, setup, run = self._context(session, session_id, token)
            return self._progress(session, location, setup, run, token)

    def done(self, session_id: str, token: str) -> dict:
        with self._session() as session:
            location, setup, run = self._context(session, session_id, token)
            entry = self._entry(session, location, setup)
            profile = self._profile(location)
            feats = []
            for r in ar.current_annotations(session, run, token):
                if r.skipped_reason is not None or r.ppitem_id not in entry["tasks"]:
                    continue
                f = self._feature(location, entry, r.ppitem_id)
                feats.append(
                    {
                        "type": "Feature",
                        "geometry": f["geometry"],
                        "properties": {
                            "id": str(r.ppitem_id),
                            "status": r.data.get("status", "validated"),
                            **profile.done_extra(f["properties"]),
                        },
                    }
                )
        return {"type": "FeatureCollection", "features": feats}

    def export(self, location: str, history: bool = False) -> list[ExportRow]:
        with self._session() as session:
            setup = self._setup(session, location)
            run = session.execute(
                select(PgRun).where(PgRun.annotation_setup_id == setup.id)
            ).scalar_one_or_none()
            if run is None:
                return []
            if history:
                rows = list(
                    session.scalars(
                        select(PgAnnotation)
                        .where(
                            PgAnnotation.run_id == run.id,
                            PgAnnotation.ppitem_id.is_not(None),
                            ~PgAnnotation.status.is_not_distinct_from(ar.CLAIM_STATUS),
                        )
                        .order_by(PgAnnotation.created_at, PgAnnotation.id)
                    )
                )
            else:
                rows = list(reversed(ar.current_annotations(session, run)))
            tasks = self._entry(session, location, setup)["tasks"]
            return [
                ExportRow(
                    case_study=location,
                    participant=r.annotator,
                    session_id=_pseudonym(r.annotator_token),
                    feature_id=str(r.ppitem_id),
                    **_post_ids(tasks.get(r.ppitem_id)),
                    data=r.data,
                    comment=r.comment,
                    skipped_reason=r.skipped_reason,
                    elapsed_ms=r.elapsed_ms,
                    created_at=r.created_at.isoformat(timespec="seconds"),
                )
                for r in rows
            ]

    def delete_sessions(self, location: str, session_id: str | None = None, dry_run: bool = True) -> list[dict]:
        """Remove annotators' rows (answers, skips, claims) from the location's run.

        ``session_id`` is the export's pseudonym; None selects every session of the location. Returns one
        {session_id, participant, rows: [{ppitem_id, platform_id, status, skipped_reason, created_at}]} per
        session; deletes, drops the tokens from run.info and recomputes run.progress only when ``dry_run``
        is False. KeyError when no token matches, ValueError when several match one session id.
        """
        with self._session() as session:
            setup = self._setup(session, location)
            run = session.execute(
                select(PgRun).where(PgRun.annotation_setup_id == setup.id)
            ).scalar_one_or_none()
            tokens = [] if run is None else session.scalars(
                select(PgAnnotation.annotator_token).where(PgAnnotation.run_id == run.id).distinct()
            ).all()
            if session_id is None:
                if not tokens:
                    raise KeyError(f"no sessions in {location}")
            else:
                tokens = [t for t in tokens if _pseudonym(t) == session_id]
                if not tokens:
                    raise KeyError(f"no session {session_id} in {location}")
                if len(tokens) > 1:
                    raise ValueError(f"session id {session_id} matches {len(tokens)} tokens in {location}")
            tasks = self._entry(session, location, setup)["tasks"]
            result = []
            for token in tokens:
                rows = session.scalars(
                    select(PgAnnotation).where(PgAnnotation.run_id == run.id, PgAnnotation.annotator_token == token)
                    .order_by(PgAnnotation.created_at, PgAnnotation.id)
                ).all()
                result.append({
                    "session_id": _pseudonym(token),
                    "participant": self._token_info(run, token).get("participant")
                    or next((r.annotator for r in rows if r.annotator != token), None),
                    "rows": [
                        {
                            "ppitem_id": r.ppitem_id,
                            "platform_id": _post_ids(tasks.get(r.ppitem_id))["platform_id"],
                            "status": r.status,
                            "skipped_reason": r.skipped_reason,
                            "created_at": r.created_at.isoformat(timespec="seconds") if r.created_at else None,
                        }
                        for r in rows
                    ],
                })
            if dry_run:
                return result
            session.execute(
                delete(PgAnnotation).where(PgAnnotation.run_id == run.id, PgAnnotation.annotator_token.in_(tokens))
            )
            info = copy.deepcopy(run.info or {})
            for token in tokens:
                (info.get("tokens") or {}).pop(token, None)
            run.info = info
            self._store_progress(session, run)
            session.commit()
            n = sum(len(r["rows"]) for r in result)
            logger.info(f"{location}: deleted {n} rows of {len(result)} session(s)")
        return result

    def summary(self) -> list[dict]:
        out = []
        with self._session() as session:
            for location in sorted(self._setups):
                setup = self._setup(session, location)
                run = session.execute(
                    select(PgRun).where(PgRun.annotation_setup_id == setup.id)
                ).scalar_one_or_none()
                if run is None:
                    continue
                total = len(setup.config["ppitem_ids"])
                first = dict(
                    session.execute(
                        select(PgAnnotation.annotator_token, func.min(PgAnnotation.created_at))
                        .where(PgAnnotation.run_id == run.id)
                        .group_by(PgAnnotation.annotator_token)
                    ).all()
                )
                per: dict[str, dict] = {}
                for r in ar.current_annotations(session, run, include_claims=True):
                    s = per.setdefault(
                        r.annotator_token,
                        {
                            "session_id": _pseudonym(r.annotator_token),
                            "case_study": location,
                            "participant": None,
                            "validated": 0,
                            "not_relevant": 0,
                            "skipped": 0,
                            "claimed": 0,
                            "target": self._target(location, total, run, r.annotator_token),
                            "last_activity": None,
                            "created_at": first[r.annotator_token].isoformat(),
                        },
                    )
                    if r.status == ar.CLAIM_STATUS:
                        s["claimed"] += 1
                        continue
                    if s["participant"] is None:  # newest non-claim row: claims carry the token
                        s["participant"] = r.annotator
                    if r.skipped_reason is not None:
                        s["skipped"] += 1
                    else:
                        # validated counts not_relevant too, as in the sqlite store
                        s["validated"] += 1
                        if r.data.get("status") == "not_relevant":
                            s["not_relevant"] += 1
                    t = r.created_at.isoformat()
                    if s["last_activity"] is None or t > s["last_activity"]:
                        s["last_activity"] = t
                for tok, s in per.items():
                    s["participant"] = (
                        self._token_info(run, tok).get("participant") or s["participant"] or _pseudonym(tok)
                    )
                out.extend(per.values())
        return out

    def activity(self, minutes: int = 5) -> dict[str, dict]:
        """Per case study and annotator name: annotated / skipped counts, in total and in the last ``minutes``.

        One query over the current rows (newest per run, ppitem and token, as ``ar.current_annotations``),
        claims excluded. ``{case_study: {name: {"total": {annotated, skipped}, "<m>_min": {...}}}}``;
        every configured case study is a key, also without annotations.
        """
        A = PgAnnotation
        rank = func.row_number().over(
            partition_by=(A.run_id, A.ppitem_id, A.annotator_token),
            order_by=(A.created_at.desc(), A.id.desc()),
        )
        cur = (
            select(A.run_id, A.annotator, A.status, A.skipped_reason, A.created_at, rank.label("rn"))
            .where(A.ppitem_id.is_not(None))
            .subquery()
        )
        recent = cur.c.created_at >= datetime.now(timezone.utc) - timedelta(minutes=minutes)
        skipped = cur.c.skipped_reason.is_not(None)

        def n(cond):
            return func.count(case((cond, 1)))

        stmt = (
            select(
                PgAnnotationSetup.name,
                cur.c.annotator,
                n(~skipped),
                n(skipped),
                n(~skipped & recent),
                n(skipped & recent),
            )
            .join(PgRun, PgRun.id == cur.c.run_id)
            .join(PgAnnotationSetup, PgAnnotationSetup.id == PgRun.annotation_setup_id)
            .where(
                cur.c.rn == 1,
                ~cur.c.status.is_not_distinct_from(ar.CLAIM_STATUS),
                PgAnnotationSetup.name.in_(list(self._by_setup)),
            )
            .group_by(PgAnnotationSetup.name, cur.c.annotator)
            .order_by(PgAnnotationSetup.name, cur.c.annotator)
        )
        out: dict[str, dict] = {location: {} for location in sorted(self._setups)}
        with self._session() as session:
            for setup_name, name, ann, skp, ann_r, skp_r in session.execute(stmt):
                out[self._by_setup[setup_name]][name] = {
                    "total": {"annotated": ann, "skipped": skp},
                    f"{minutes}_min": {"annotated": ann_r, "skipped": skp_r},
                }
        return out
