"""The CES (cultural ecosystem services) validation profile: LLM-output
property transforms, stratified queue sampling, the annotation data model and
the CSV export layout. Selected per location with "profile": "ces"."""

import logging
import random
from pathlib import Path

from pydantic import BaseModel, field_validator

from webgis.profiles.base import Profile, csv_safe
from webgis.storage.base import ExportRow
from webgis.storage.datasets import queue_length

logger = logging.getLogger(__name__)

# queue composition (must sum to 1.0). Pools shrink gracefully if a stratum
# has too few posts; the shortfall is topped up from the remaining posts.
SHARE_CES = 0.6             # posts with >=1 CES category assigned by the LLM
SHARE_POS_NO_CES = 0.2      # nature-positive posts without any CES
SHARE_NEGATIVE = 0.2        # nature-negative posts
POSITIVE_SHARE = 0.8        # fallback split for datasets without CES lists


# Dedicated columns of the sqlite `validations` table before the generic `data`
# column existed (name -> kind); old rows are folded into `data` on migration.
LEGACY_SQLITE_COLUMNS = {
    "nature_elements": "text",
    "ces_judgments": "json",
    "location_incorrect": "flag",
    "indoor": "flag",
}


def ces_short(ces_list, snake_to_short):
    return " ".join(snake_to_short.get(k, k) for k in ces_list)


def make_model_transform(model_name, snake_to_short):
    """Flatten props for datasets that store per-model LLM output under
    properties.models[<model_name>] (one nested dict per LLM)."""
    rank = {k: i for i, k in enumerate(snake_to_short)}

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
        # ces_values order: Postgres jsonb does not keep the key order of the suggestions
        out["ces"] = sorted((k for k, v in ces_dict.items() if v), key=lambda k: rank.get(k, len(rank)))
        out["ces_short"] = ces_short(out["ces"], snake_to_short)
        return out

    return _flatten


def make_short_code_transform(short_to_snake, snake_to_short):
    def _flatten(props):
        out = dict(props)
        ces = props.get("ces")
        if isinstance(ces, str):
            out["ces"] = [short_to_snake.get(ces, ces)]
        out["ces_short"] = ces_short(out.get("ces", []), snake_to_short)
        return out

    return _flatten


def transform_resolver(ces_values, location_config):
    """Return transform_for(location), selected by the location's config block:
    "model" flattens properties.models[<model>]; "ces_format": "short" maps a
    single short CES code to the key list. Neither key means no transform."""
    short_to_snake = {v["short"]: v["key"] for v in ces_values}
    snake_to_short = {v["key"]: v["short"] for v in ces_values}

    def transform_for(location):
        cfg = location_config.get(location, {})
        if cfg.get("ces_format") == "short":
            return make_short_code_transform(short_to_snake, snake_to_short)
        if cfg.get("model"):
            return make_model_transform(cfg["model"], snake_to_short)
        return None

    return transform_for


def build_queue(ds: dict, seed: int, target: int) -> list[str]:
    ids = ds["order"]
    qlen = queue_length(ds, target)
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


class CesData(BaseModel):
    """What a participant records for one post (the `data` of a submission)."""

    nature_elements: str | None = None  # image|text|both|none|None
    ces_judgments: dict = {}
    location_incorrect: bool = False
    indoor: bool = False

    @field_validator("ces_judgments", mode="before")
    @classmethod
    def _no_judgments(cls, v):
        return {} if v is None else v

    @field_validator("location_incorrect", "indoor", mode="before")
    @classmethod
    def _no_flag(cls, v):
        return False if v is None else v


def _yes(value) -> bool:
    """LLM flags arrive as bool or as "yes"/"no" strings."""
    if isinstance(value, str):
        return value.strip().lower() in ("yes", "true")
    return bool(value)


def _first_result(record) -> dict | None:
    """First result of a suggestion's output data (a plain dict, or None)."""
    results = (record.get("results")) if record else None
    return results[0] if results else None


def models_from_records(nature, ces, model: str) -> dict:
    """Per-model LLM output of a post, in the shape of properties.models in
    the geo-datasets: {model: {nature_text, nature_images, nature_terms_text,
    nature_terms_images, ces: {key: bool}}}. `nature` and `ces` are the
    records' output_data dicts (or None); a missing record omits its part."""
    out = {}
    result = _first_result(nature)
    if result is None:
        logger.warning("no nature record for model %s", model)
    else:
        out["nature_text"] = _yes(result.get("nature_text"))
        out["nature_images"] = _yes(result.get("nature_images"))
        out["nature_terms_text"] = list(result.get("nature_terms_text") or [])
        out["nature_terms_images"] = list(result.get("nature_terms_images") or [])
    result = _first_result(ces)
    if result is None:
        logger.warning("no CES record for model %s", model)
    else:
        out["ces"] = {k: _yes(v) for k, v in (result.get("CES") or {}).items()}
    return {model: out}


def _feature_properties(input, suggestions, cfg):
    """Feature properties of a flickr-style task input (Postgres store)."""
    props = {
        "id": input.get("id"),
        # the downloader stores every image as <stem>.jpg, also flickr png originals
        "image_name": f"{Path(input['url_o']).stem}.jpg" if input.get("url_o") else None,
        "text": f"{input.get('title') or ''}\n{input.get('description') or ''}",
        "tags": input.get("tags"),
    }
    if cfg.get("model"):
        props["models"] = models_from_records(
            suggestions.get("nature"), suggestions.get("ces"), cfg["model"]
        )
    return props


def _transform_for(location, location_config, top):
    return transform_resolver(top["ces_values"], location_config)(location)


def _session_extra(top):
    return {"ces_values": top["ces_values"]}


def _judgment_cell(j, key):
    v = j.get(key)
    if v is True:
        return "agree"
    if v is False:
        return "disagree"
    if v == "added":
        return "added"
    return ""


def _csv_header(top):
    return (
        ["case_study", "participant", "session_id", "feature_id", "platform_id", "post_uid",
         "nature_elements", "location_incorrect", "indoor"]
        + [f"ces_{v['key']}" for v in top["ces_values"]]
        + ["comment", "skipped_reason", "elapsed_ms", "created_at"]
    )


def _csv_row(row: ExportRow, top):
    d = row.data
    j = d.get("ces_judgments") or {}
    return (
        [
            row.case_study,
            csv_safe(row.participant),
            row.session_id,
            row.feature_id,
            row.platform_id or "",
            row.post_uid or "",
            d.get("nature_elements") or "",
            "yes" if d.get("location_incorrect") else "",
            "yes" if d.get("indoor") else "",
        ]
        + [_judgment_cell(j, v["key"]) for v in top["ces_values"]]
        + [
            csv_safe(row.comment or ""),
            csv_safe(row.skipped_reason or ""),
            row.elapsed_ms if row.elapsed_ms is not None else "",
            row.created_at,
        ]
    )


def _export_record(row: ExportRow):
    d = row.data
    return {
        "case_study": row.case_study,
        "participant": row.participant,
        "session_id": row.session_id,
        "feature_id": row.feature_id,
        "platform_id": row.platform_id,
        "post_uid": row.post_uid,
        "nature_elements": d.get("nature_elements"),
        "location_incorrect": bool(d.get("location_incorrect")),
        "indoor": bool(d.get("indoor")),
        "ces_judgments": d.get("ces_judgments") or {},
        "comment": row.comment,
        "skipped_reason": row.skipped_reason,
        "elapsed_ms": row.elapsed_ms,
        "created_at": row.created_at,
    }


def _done_extra(props):
    return {"ces_short": props.get("ces_short", "")}


PROFILE = Profile(
    name="ces",
    data_model=CesData,
    transform_for=_transform_for,
    build_queue=build_queue,
    session_extra=_session_extra,
    feature_properties=_feature_properties,
    done_extra=_done_extra,
    csv_header=_csv_header,
    csv_row=_csv_row,
    export_record=_export_record,
    previous_keys=("ces_judgments", "location_incorrect", "indoor"),
)
