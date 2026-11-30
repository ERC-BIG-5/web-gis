"""The Profile: everything a location type decides beyond generic storage."""

import json
from dataclasses import dataclass
from typing import Callable

from pydantic import BaseModel

from webgis.storage.base import ExportRow
from webgis.storage.datasets import plain_queue


def csv_safe(value):
    """Neutralise spreadsheet formula injection: a cell starting with = + - @
    (or tab/CR) is executed by Excel/LibreOffice when the CSV is opened."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def _no_transform(location, location_config, top):
    return None


def _no_extra(top):
    return {}


def _no_done_extra(props):
    return {}


def _input_properties(input, suggestions, cfg):
    return dict(input)


def _point_geometry(input):
    """Point from the input's longitude/latitude, None when they are absent."""
    lon, lat = input.get("longitude"), input.get("latitude")
    if lon is None or lat is None:
        return None
    return {"type": "Point", "coordinates": [float(lon), float(lat)]}


def _csv_header(top):
    return ["case_study", "participant", "session_id", "feature_id",
            "platform_id", "post_uid", "data",
            "comment", "skipped_reason", "elapsed_ms", "created_at"]


def _csv_row(row: ExportRow, top):
    return [
        row.case_study,
        csv_safe(row.participant),
        row.session_id,
        row.feature_id,
        row.platform_id or "",
        row.post_uid or "",
        csv_safe(json.dumps(row.data)),
        csv_safe(row.comment or ""),
        csv_safe(row.skipped_reason or ""),
        row.elapsed_ms if row.elapsed_ms is not None else "",
        row.created_at,
    ]


def _export_record(row: ExportRow):
    return row.model_dump()


@dataclass(frozen=True)
class Profile:
    """Defaults describe a location without a profile: free-form data, no
    property transform, a plain random queue, generic export."""

    name: str = ""
    data_model: type[BaseModel] | None = None
    # (location, location_config, top) -> properties transform or None
    transform_for: Callable = _no_transform
    # (dataset, seed, target) -> ordered feature ids
    build_queue: Callable = plain_queue
    # extra keys of the session response, from the shared locations.json sections
    session_extra: Callable = _no_extra
    # feature properties -> extra keys of a /done feature
    done_extra: Callable = _no_done_extra
    # Postgres store: (task input, suggestion records by role, location config)
    # -> feature properties, and task input -> GeoJSON geometry
    feature_properties: Callable = _input_properties
    feature_geometry: Callable = _point_geometry
    csv_header: Callable = _csv_header
    csv_row: Callable = _csv_row
    export_record: Callable = _export_record
    # data keys handed back to the form when a decision is undone (/back);
    # None passes all of the data through
    previous_keys: tuple[str, ...] | None = None

    def validate_data(self, data: dict) -> dict:
        """Validate the annotation payload; pydantic.ValidationError if invalid."""
        if self.data_model is None:
            return data
        return self.data_model(**data).model_dump()
