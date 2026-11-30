"""The Store protocol and the models/exceptions shared by all backends."""

import json
from typing import Protocol

from pydantic import BaseModel, ConfigDict


class UnknownLocation(Exception):
    """Unknown location or session (HTTP 404)."""


class UnknownSession(UnknownLocation):
    pass


class NotPending(Exception):
    """The post is not pending / nothing to undo (HTTP 409)."""


class InvalidData(Exception):
    """The store cannot persist this annotation data (HTTP 422)."""


class Unauthorized(Exception):
    """The annotator token does not own the session (HTTP 401)."""


class Busy(Exception):
    """The store is contended right now; the client should retry (HTTP 503)."""


def check_persistable(data: dict) -> None:
    """Any JSON-serialisable dict is accepted; refuse the rest loudly."""
    try:
        json.dumps(data)
    except (TypeError, ValueError) as e:
        raise InvalidData(f"data is not JSON-serialisable: {e}") from None


class Progress(BaseModel):
    validated: int
    skipped: int
    pending: int
    target: int
    elapsed_s: int


class SessionInfo(BaseModel):
    """Extra keys (e.g. the profile's shared config sections) are passed on."""

    model_config = ConfigDict(extra="allow")

    session_id: int | str
    case_study: str
    participant: str
    target: int
    progress: Progress


class NextItem(BaseModel):
    """Next post to annotate. Serialise with exclude_unset: a finished
    session carries only done + progress."""

    done: bool
    progress: Progress
    position: int | None = None
    feature_id: str | None = None
    feature: dict | None = None
    base_media_path: str | None = None


class BackResult(NextItem):
    previous: dict


class Submission(BaseModel):
    """One decision about a post. `data` is the profile-validated annotation
    content; the store treats it as opaque."""

    feature_id: str
    data: dict = {}
    comment: str | None = None
    skipped_reason: str | None = None
    elapsed_ms: int | float | None = None


class SubmitResult(BaseModel):
    status: str  # validated | not_relevant | skipped
    progress: Progress


class ExportRow(BaseModel):
    case_study: str
    participant: str
    session_id: int | str
    feature_id: str
    platform_id: str | None = None  # the platform's post id (Flickr id)
    post_uid: str | None = None     # big5 post uid (Postgres mode only)
    data: dict
    comment: str | None
    skipped_reason: str | None
    elapsed_ms: int | float | None
    created_at: str


def decision_status(sub: Submission, not_relevant: dict | None = None) -> str:
    """Queue status a submission results in. `not_relevant` is the location's
    optional evaluator rule {"field": ..., "value": ...} matched against data."""
    if sub.skipped_reason:
        return "skipped"
    if not_relevant and sub.data.get(not_relevant["field"]) == not_relevant["value"]:
        return "not_relevant"
    return "validated"


class Store(Protocol):
    def list_locations(self) -> list[str]: ...

    def features(self, location: str) -> dict: ...

    def open_session(
        self, location: str, participant: str, target: int | None, token: str
    ) -> SessionInfo: ...

    def next_item(self, session_id: str, token: str) -> NextItem: ...

    def session_location(self, session_id: str, token: str) -> str: ...

    def submit(self, session_id: str, token: str, sub: Submission) -> SubmitResult: ...

    def back(self, session_id: str, token: str) -> BackResult: ...

    def progress(self, session_id: str, token: str) -> Progress: ...

    def done(self, session_id: str, token: str) -> dict: ...

    def export(self, location: str, history: bool = False) -> list[ExportRow]: ...

    def summary(self) -> list[dict]: ...
