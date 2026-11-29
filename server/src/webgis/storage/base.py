"""The Store protocol and the models/exceptions shared by all backends."""

from typing import Protocol

from pydantic import BaseModel


class UnknownLocation(Exception):
    """Unknown location or session (HTTP 404)."""


class UnknownSession(UnknownLocation):
    pass


class NotPending(Exception):
    """The post is not pending / nothing to undo (HTTP 409)."""


class Unauthorized(Exception):
    """The annotator token does not own the session (HTTP 401)."""


class Progress(BaseModel):
    validated: int
    skipped: int
    pending: int
    target: int
    elapsed_s: int


class SessionInfo(BaseModel):
    session_id: int | str
    case_study: str
    participant: str
    target: int
    progress: Progress
    ces_values: list[dict]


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


class SubmitIn(BaseModel):
    feature_id: str
    nature_elements: str | None = None
    ces_judgments: dict = {}
    comment: str | None = None
    location_incorrect: bool = False
    indoor: bool = False
    skipped_reason: str | None = None
    elapsed_ms: int | float | None = None


class ExportRow(BaseModel):
    case_study: str
    participant: str
    session_id: int | str
    feature_id: str
    nature_elements: str | None
    location_incorrect: bool
    indoor: bool
    ces_judgments: dict
    comment: str | None
    skipped_reason: str | None
    elapsed_ms: int | float | None
    created_at: str


def decision_status(body: SubmitIn) -> str:
    """Queue status a submission results in."""
    if body.skipped_reason:
        return "skipped"
    if body.nature_elements == "none":
        return "not_relevant"
    return "validated"


class Store(Protocol):
    def list_locations(self) -> list[str]: ...

    def features(self, location: str) -> dict: ...

    def open_session(
        self, location: str, participant: str, target: int | None, token: str
    ) -> SessionInfo: ...

    def next_item(self, session_id: str, token: str) -> NextItem: ...

    def submit(self, session_id: str, token: str, body: SubmitIn) -> Progress: ...

    def back(self, session_id: str, token: str) -> BackResult: ...

    def progress(self, session_id: str, token: str) -> Progress: ...

    def done(self, session_id: str, token: str) -> dict: ...

    def export(self, location: str, history: bool = False) -> list[ExportRow]: ...

    def summary(self) -> list[dict]: ...
