"""Location profiles, selected by the "profile" key of a location's config."""

from webgis.profiles import ces
from webgis.profiles.base import Profile

DEFAULT = Profile()
_PROFILES = {ces.PROFILE.name: ces.PROFILE}


def get_profile(name: str | None) -> Profile:
    if not name:
        return DEFAULT
    try:
        return _PROFILES[name]
    except KeyError:
        raise ValueError(f"unknown profile {name!r} in locations.json") from None
