"""Dataset loading and queue-building helpers shared by the storage backends."""

import hashlib
import json
import math
import os
import random
import re
from pathlib import Path

from webgis.storage.base import UnknownLocation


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


DEFAULT_TARGET = 100        # posts each participant should validate
QUEUE_FACTOR = 1.5          # spare posts so skips can be backfilled
# queue composition (must sum to 1.0). Pools shrink gracefully if a stratum
# has too few posts; the shortfall is topped up from the remaining posts.
SHARE_CES = 0.6             # posts with >=1 CES category assigned by the LLM
SHARE_POS_NO_CES = 0.2      # nature-positive posts without any CES
SHARE_NEGATIVE = 0.2        # nature-negative posts
POSITIVE_SHARE = 0.8        # fallback split for datasets without CES lists


THE_HAGUE_MODEL = "Mistral-Small-3.2-24B-Instruct-2506"


def ces_short(ces_list, snake_to_short):
    return " ".join(snake_to_short.get(k, k) for k in ces_list)


def make_model_transform(model_name, snake_to_short):
    """Flatten props for datasets that store per-model LLM output under
    properties.models[<model_name>] (the_hague style)."""

    def _flatten(props):
        model = props.get("models", {}).get(model_name, {})
        out = {k: v for k, v in props.items() if k != "models"}
        nat_text = bool(model.get("nature_text"))
        nat_img = bool(model.get("nature_images"))
        out["nature_text"] = nat_text
        out["nature_images"] = nat_img
        nature = []
        if nat_text:
            nature.append("text")
        if nat_img:
            nature.append("images")
        out["nature"] = nature
        out["nature_terms_text"] = model.get("nature_terms_text", [])
        out["nature_terms_images"] = model.get("nature_terms_images", [])
        ces_dict = model.get("ces", {})
        out["ces"] = [k for k, v in ces_dict.items() if v]
        out["ces_short"] = ces_short(out["ces"], snake_to_short)
        return out

    return _flatten


def make_barcelona_transform(short_to_snake, snake_to_short):
    def _flatten(props):
        out = dict(props)
        ces = props.get("ces")
        if isinstance(ces, str):
            out["ces"] = [short_to_snake.get(ces, ces)]
        out["ces_short"] = ces_short(out.get("ces", []), snake_to_short)
        return out

    return _flatten


def transform_resolver(ces_values, location_config):
    """Return transform_for(location): the explicit transform, or a generic
    one when locations.json declares a "model" key for the case study, so new
    case studies need no code edits."""
    short_to_snake = {v["short"]: v["key"] for v in ces_values}
    snake_to_short = {v["key"]: v["short"] for v in ces_values}
    explicit = {
        "the_hague": make_model_transform(THE_HAGUE_MODEL, snake_to_short),
        "barcelona": make_barcelona_transform(short_to_snake, snake_to_short),
    }

    def transform_for(location):
        t = explicit.get(location)
        if t:
            return t
        model = location_config.get(location, {}).get("model")
        if model:
            return make_model_transform(model, snake_to_short)
        return None

    return transform_for


def load_locations(path: Path):
    """(ces_values, location_config) from locations.json, @refs resolved."""
    with path.open(encoding="utf-8") as f:
        cfg = json.load(f)
    ces_values = cfg["ces_values"]
    return ces_values, resolve_refs(cfg["locations"], {"ces_values": ces_values})


def seed_for(case_study: str, participant: str) -> int:
    h = hashlib.sha256(f"{case_study}:{participant}".encode()).hexdigest()
    return int(h[:12], 16)


def build_queue(ds: dict, seed: int, target: int) -> list[str]:
    ids = ds["order"]
    qlen = min(len(ids), math.ceil(target * QUEUE_FACTOR))
    rng = random.Random(seed)

    def props(fid):
        return ds["by_id"][fid]["properties"]

    def is_positive(fid):
        p = props(fid)
        return bool(p.get("nature_text")) or bool(p.get("nature_images"))

    def has_ces(fid):
        return bool(props(fid).get("ces"))

    has_flags = "nature_text" in props(ids[0]) if ids else False
    if has_flags:
        ces_pool = [f for f in ids if has_ces(f)]
        pos_pool = [f for f in ids if is_positive(f) and not has_ces(f)]
        neg_pool = [f for f in ids if not is_positive(f) and not has_ces(f)]
        if ces_pool:
            # stratified: CES-bearing / nature-positive-no-CES / negative,
            # topping up from the other pools when one is too small
            want = [
                (ces_pool, round(qlen * SHARE_CES)),
                (pos_pool, round(qlen * SHARE_POS_NO_CES)),
                (neg_pool, round(qlen * SHARE_NEGATIVE)),
            ]
            sample, remaining = [], []
            for pool, n in want:
                take = min(len(pool), n)
                picked = rng.sample(pool, take)
                sample.extend(picked)
                remaining.extend(f for f in pool if f not in set(picked))
            shortfall = qlen - len(sample)
            if shortfall > 0 and remaining:
                sample.extend(rng.sample(remaining, min(shortfall, len(remaining))))
            rng.shuffle(sample)
            return sample
        pos = [f for f in ids if is_positive(f)]
        neg = [f for f in ids if not is_positive(f)]
        if pos and neg:
            n_pos = min(len(pos), round(qlen * POSITIVE_SHARE))
            n_neg = min(len(neg), qlen - n_pos)
            n_pos = min(len(pos), qlen - n_neg)
            sample = rng.sample(pos, n_pos) + rng.sample(neg, n_neg)
            rng.shuffle(sample)
            return sample
    return rng.sample(ids, qlen)


def dataset_path(filtered_dir: Path, location: str) -> Path:
    """Path of a location's dataset; UnknownLocation if the name is unsafe or
    the file is missing."""
    if (
        not location
        or ".." in location
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", location)
    ):
        raise UnknownLocation(f"unknown location: {location}")
    path = Path(os.path.normpath(filtered_dir / f"{location}.json"))
    if not path.is_relative_to(Path(os.path.normpath(filtered_dir))) or not path.is_file():
        raise UnknownLocation(f"unknown location: {location}")
    return path
