# Annotation results

## Export

`GET /export/{case_study}` returns all annotations of a case study.

- `format=csv` (default) or `format=json`
- `history=true`: every row, including edits; otherwise only the current answer per (post, session)

```bash
curl -s "http://<server>/export/amb?format=csv" -o amb.csv
```

Same output from the CLI (in `server/`):

```bash
.venv/bin/typer main.py run export amb                  # -> amb_validations.csv
.venv/bin/typer main.py run export amb --format json --history -o -   # stdout
```

Columns (CES profile): `case_study, participant, session_id, feature_id, platform_id, post_uid`,
the answer fields (`nature_elements, location_incorrect, indoor, ces_*`), then
`comment, skipped_reason, elapsed_ms, created_at`.

- `session_id`: a pseudonym of the annotator token (first 12 hex characters of its sha256)
- `feature_id`: the ppitem id (Postgres mode)
- `platform_id`: the Flickr id; `post_uid`: the big5 post uid
- `created_at`: ISO 8601, seconds resolution

`GET /facilitator/summary` lists the sessions per case study, with their counts.

## Delete sessions

Removes test sessions. It runs on the deploy host only (no HTTP endpoint), in Postgres mode:

```bash
cd server
.venv/bin/typer main.py run delete-session <case_study>                      # list all sessions, delete nothing
.venv/bin/typer main.py run delete-session <case_study> --yes                # delete all sessions of the case study
.venv/bin/typer main.py run delete-session <case_study> <session_id>         # list one session's rows
.venv/bin/typer main.py run delete-session <case_study> <session_id> --yes   # delete that session
```

It deletes all rows of the session(s) (answers, skips, open claims), removes their tokens from the
run and recomputes the run's progress. A restart is not needed. If an annotator opens the app again
with the same cookie, they start from zero.
