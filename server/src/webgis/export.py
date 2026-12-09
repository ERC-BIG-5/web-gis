"""Render export rows as CSV or JSON; shared by the /export endpoint and the CLI."""

import csv
import io
import json

from webgis.profiles import get_profile
from webgis.storage.base import ExportRow


def render(rows: list[ExportRow], case_study: str, location_config: dict, top: dict, fmt: str) -> str:
    """The export file's text: ``fmt`` "json", else CSV with a UTF-8 BOM."""
    profile = get_profile(location_config.get(case_study, {}).get("profile"))
    if fmt == "json":
        return json.dumps([profile.export_record(r) for r in rows], indent=1)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(profile.csv_header(top))
    for r in rows:
        writer.writerow(profile.csv_row(r, top))
    return "﻿" + buf.getvalue()
