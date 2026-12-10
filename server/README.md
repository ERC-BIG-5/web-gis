# web-gis server

FastAPI app (`src/webgis/main.py`) plus a maintenance CLI (`src/webgis/cli.py`).
Setup, config and deploy: see the [root README](../README.md).

```bash
uv sync --all-extras
.venv/bin/webgis-server                  # run the server
.venv/bin/typer main.py run --help       # maintenance CLI
```

## Endpoints

All paths are relative to `BASE_PATH`. There is no authentication and no OpenAPI/docs page.
Session endpoints identify the annotator by the `webgis_annotator` cookie (set by `POST /session`).

### Map / data

| Method | Path | Description |
|---|---|---|
| GET | `/locations` | Served locations: `[{key, title}]` |
| GET | `/geo-dataset?location=` | GeoJSON features of a location |
| GET | `/world` | World GeoJSON |
| GET | `/scaled?base=&name=&max_side=400` | JPEG thumbnail of `images/<base>/orig/<name>` (16–2000 px) |
| GET/POST | `/evaluate` | Logs the id / payload only |
| GET | `/images/...`, `/static/...` | Static files; the built frontend is served at `/` |

### Validation sessions

| Method | Path | Description |
|---|---|---|
| POST | `/session` | Body `{case_study, participant}`; opens or resumes a session |
| GET | `/session/{id}/next` | Next item to validate |
| POST | `/session/{id}/validate` | Body `{feature_id, comment?, skipped_reason?, elapsed_ms?, …profile fields}` |
| POST | `/session/{id}/back` | Go back to the previous item |
| GET | `/session/{id}/progress` | Progress counts |
| GET | `/session/{id}/done` | Summary at the end of a session |

### Results / facilitator

| Method | Path | Description |
|---|---|---|
| GET | `/export/{case_study}?format=csv\|json&history=false` | All annotations; see [annotation-results](../docs/annotation-results.md) |
| GET | `/facilitator/summary` | Sessions per case study, with counts |
| GET | `/facilitator/activity?minutes=5` | Recent activity (Postgres only) |

### HTML pages

Static pages in `src/webgis/static/`, served under `/static/`:

| Path | Description |
|---|---|
| `/static/activity/?minutes=5` | `/facilitator/activity` as a table (per case study and annotator), with a minutes field and refresh button |

Errors: `401` bad session/token, `404` unknown location, `409` item not pending,
`422` invalid data, `503` busy (retry, `Retry-After: 1`).

## CLI

From `server/`: `.venv/bin/typer main.py run <command>`

- `list-locations`: datasets, config, images per location
- `annotations`: validation counts per location
- `export <case_study> [--format json] [--history] [-o file|-]`: same output as `/export`
- `delete-session <case_study> [session_id] [--yes]`: list, then delete one or all sessions
