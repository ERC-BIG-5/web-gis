"""Generic dataset helpers shared by the storage backends: path safety,
locations.json / GeoJSON loading and the default (profile-less) queue."""

import hashlib
import json
import math
import os
import random
import re
from pathlib import Path

from webgis.storage.base import UnknownLocation

DEFAULT_TARGET = 100        # posts each participant should validate
QUEUE_FACTOR = 1.5          # spare posts so skips can be backfilled

# User-supplied path segments (location names, image base dirs, file names) must
# be plain names: no separators, no leading dot, no "..". Paths built from them
# are additionally checked to lie inside their root directory (lexically, so
# that image folders may contain symlinks to files stored elsewhere).
_SAFE_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def is_safe_segment(value: str) -> bool:
    return bool(value) and ".." not in value and bool(_SAFE_SEGMENT.fullmatch(value))


def contained(root: Path, path: Path) -> Path | None:
    """The normalized path if it lies inside root, else None."""
    normalized = Path(os.path.normpath(path))
    if normalized.is_relative_to(Path(os.path.normpath(root))):
        return normalized
    return None


def dataset_path(filtered_dir: Path, location: str) -> Path:
    """Path of a location's dataset; UnknownLocation if the name is unsafe or
    the file is missing."""
    path = is_safe_segment(location) and contained(filtered_dir, filtered_dir / f"{location}.json")
    if not path or not path.is_file():
        raise UnknownLocation(f"unknown location: {location}")
    return path


def resolve_refs(obj, refs):
    if isinstance(obj, str) and obj.startswith("@"):
        key = obj[1:]
        if key not in refs:
            raise ValueError(f"unknown reference @{key} in locations.json")
        return refs[key]
    if isinstance(obj, dict):
        return {k: resolve_refs(v, refs) for k, v in obj.items()}
    if isinstance(obj, list):
        return [resolve_refs(v, refs) for v in obj]
    return obj


def load_locations(path: Path) -> tuple[dict, dict]:
    """(top, location_config) from locations.json: top is the file's shared
    sections (everything except "locations"), @refs to them resolved."""
    with path.open(encoding="utf-8") as f:
        cfg = json.load(f)
    top = {k: v for k, v in cfg.items() if k != "locations"}
    return top, resolve_refs(cfg["locations"], top)


def validate_locations(location_config: dict) -> None:
    """Fail early on a bad location block: an unknown profile or a malformed
    evaluator.not_relevant rule."""
    from webgis.profiles import get_profile  # profiles import this module

    for name, cfg in location_config.items():
        get_profile(cfg.get("profile"))
        rule = (cfg.get("evaluator") or {}).get("not_relevant")
        if rule is not None and not (
            isinstance(rule, dict) and "field" in rule and "value" in rule
        ):
            raise ValueError(
                f"location {name}: evaluator.not_relevant needs 'field' and 'value'"
            )


def seed_for(case_study: str, participant: str) -> int:
    h = hashlib.sha256(f"{case_study}:{participant}".encode()).hexdigest()
    return int(h[:12], 16)


def queue_length(ds: dict, target: int) -> int:
    return min(len(ds["order"]), math.ceil(target * QUEUE_FACTOR))


def plain_queue(ds: dict, seed: int, target: int) -> list[str]:
    """Default queue: a seeded random sample of the posts."""
    return random.Random(seed).sample(ds["order"], queue_length(ds, target))
