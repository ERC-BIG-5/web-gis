"""Anonymous annotator identity: a long-lived random cookie."""

import uuid

from fastapi import Request, Response

COOKIE = "webgis_annotator"
MAX_AGE = 31536000  # one year


def _valid(value: str | None) -> bool:
    if not value:
        return False
    try:
        return uuid.UUID(value).version == 4
    except ValueError:
        return False


def read_token(request: Request) -> str | None:
    value = request.cookies.get(COOKIE)
    return value if _valid(value) else None


def ensure_token(request: Request, response: Response, base_path: str) -> str:
    """The request's annotator token; sets a fresh cookie when absent/invalid."""
    token = read_token(request)
    if token is not None:
        return token
    token = str(uuid.uuid4())
    response.set_cookie(
        COOKIE,
        token,
        max_age=MAX_AGE,
        path=base_path or "/",
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )
    return token
