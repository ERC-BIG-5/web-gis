"""Maintenance CLI for the web-gis data folder.

    uv sync --extra cli          # once
    typer main.py run list-locations   (from server/)
"""

import json
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from webgis.settings import Settings

settings = Settings()

app = typer.Typer(no_args_is_help=True, add_completion=False)
console = Console()


@app.callback()
def _main():
    """Maintenance commands for the web-gis data folder."""


def _load_config() -> dict:
    if not settings.locations_path.is_file():
        return {}
    with settings.locations_path.open(encoding="utf-8") as f:
        return json.load(f).get("locations", {})


def _features(path: Path) -> list[dict] | None:
    if not path.is_file():
        return None
    with path.open(encoding="utf-8") as f:
        return json.load(f).get("features", [])


def _image_status(features: list[dict] | None, base: str) -> tuple[str, str]:
    """(orig, thumb) cells: count on disk plus how many features lack an image."""
    orig_dir = settings.images_dir / base / "orig"
    thumb_dir = settings.images_dir / base / "thumb"
    cells = []
    for d in (orig_dir, thumb_dir):
        if not d.is_dir():
            cells.append("[red]-[/red]")
            continue
        on_disk = {p.name for p in d.iterdir() if p.is_file()}
        cell = str(len(on_disk))
        if features:
            wanted = {f.get("properties", {}).get("image_name") for f in features}
            wanted.discard(None)
            missing = len(wanted - on_disk)
            if missing:
                cell += f" [red]({missing} missing)[/red]"
        cells.append(cell)
    return cells[0], cells[1]


@app.command("list-locations")
def list_locations():
    """Show every location known from datasets, config or image folders.

    Columns:

    - location: name shared by dataset file, config block and image folder.

    - raw: feature count in data/geo-datasets/<location>.json.

    - filtered (served): feature count in data/geo-datasets/filtered/<location>.json, the file the server actually serves.

    - config: whether data/locations.json has a block for this location.

    - profile: the "profile" key of that block (how the location is annotated and exported).

    - orig images: files in data/images/<base_media_path>/orig, plus how many features reference an image that is not there.

    - thumbs: same for data/images/<base_media_path>/thumb (map markers).

    "-" means the file or folder does not exist.
    """
    config = _load_config()
    names = set(config)
    for d in (settings.datasets_dir, settings.filtered_dir):
        names.update(p.stem for p in d.glob("*.json"))
    names.update(p.name for p in settings.images_dir.iterdir() if p.is_dir())

    table = Table(title="Locations", show_lines=False)
    table.add_column("location", style="bold")
    table.add_column("raw", justify="right")
    table.add_column("filtered (served)", justify="right")
    table.add_column("config")
    table.add_column("profile")
    table.add_column("orig images", justify="right")
    table.add_column("thumbs", justify="right")

    for name in sorted(names):
        raw = _features(settings.datasets_dir / f"{name}.json")
        served = _features(settings.filtered_dir / f"{name}.json")
        cfg = config.get(name)
        base = (cfg or {}).get("base_media_path", name)
        orig_cell, thumb_cell = _image_status(served or raw, base)
        table.add_row(
            name,
            str(len(raw)) if raw is not None else "[red]-[/red]",
            str(len(served)) if served is not None else "[red]-[/red]",
            "[green]yes[/green]" if cfg else "[red]no[/red]",
            (cfg or {}).get("profile") or "-",
            orig_cell,
            thumb_cell,
        )
    console.print(table)


@app.command()
def annotations():
    """Count workshop annotations per location, read through the configured store.

    Columns:

    - location: the case_study participants logged in with.

    - participants: sessions, i.e. distinct participant names for that location.

    - annotations: all recorded decisions, including skipped ones.

    - skipped: decisions where the participant gave a skip reason instead of a judgment.

    - posts: distinct features that received at least one annotation.
    """
    if settings.db_mode == "sqlite" and not settings.sqlite_path.is_file():
        console.print(f"[red]no database at {settings.sqlite_path}[/red]")
        raise typer.Exit(1)
    from webgis.storage import get_store

    store = get_store(settings)
    participants: dict[str, int] = {}
    for s in store.summary():
        participants[s["case_study"]] = participants.get(s["case_study"], 0) + 1

    table = Table(title="Annotations")
    table.add_column("location", style="bold")
    for col in ("participants", "annotations", "skipped", "posts"):
        table.add_column(col, justify="right")
    for location in sorted(participants):
        rows = store.export(location)
        table.add_row(
            location,
            str(participants[location]),
            str(len(rows)),
            str(sum(1 for r in rows if r.skipped_reason)),
            str(len({r.feature_id for r in rows})),
        )
    console.print(table)



@app.command("delete-session")
def delete_session(
    case_study: str,
    session_id: str,
    yes: bool = typer.Option(False, "--yes", help="Delete; without it only the rows are listed."),
):
    """Delete all annotations of one session (the export's session_id) in a case study; Postgres mode.

    Lists the session's rows first; deletes only with --yes.
    """
    if settings.db_mode != "postgres":
        console.print("[red]delete-session needs DB_MODE=postgres[/red]")
        raise typer.Exit(1)
    from webgis.storage import get_store

    store = get_store(settings)
    try:
        found = store.delete_session(case_study, session_id, dry_run=True)
    except (KeyError, ValueError) as exc:
        console.print(f"[red]{exc.args[0]}[/red]")
        raise typer.Exit(1)
    rows = found["rows"]
    table = Table(title=f"{case_study} / {session_id} / participant {found['participant']}")
    for col in ("ppitem_id", "platform_id", "status", "skipped_reason", "created_at"):
        table.add_column(col)
    for r in rows:
        table.add_row(*(str(r[c]) if r[c] is not None else "-" for c in
                        ("ppitem_id", "platform_id", "status", "skipped_reason", "created_at")))
    console.print(table)
    claims = sum(1 for r in rows if r["status"] == "claimed")
    console.print(f"{len(rows)} rows ({claims} claims)")
    if not yes:
        console.print("dry run: nothing deleted (add --yes)")
        return
    store.delete_session(case_study, session_id, dry_run=False)
    console.print(f"[green]deleted {len(rows)} rows[/green]")

if __name__ == "__main__":
    app()
