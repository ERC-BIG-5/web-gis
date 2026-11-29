"""Paths shared by the server (main.py) and the maintenance CLI (cli.py)."""

from pathlib import Path


def find_project_dir(start: Path = Path(__file__)) -> Path:
    """Nearest ancestor of `start` that holds a pyproject.toml."""
    for parent in start.resolve().parents:
        if (parent / "pyproject.toml").is_file():
            return parent
    raise FileNotFoundError(f"no pyproject.toml above {start}")


SERVER_DIR = find_project_dir()   # server/ (pyproject.toml, .env)
ROOT = SERVER_DIR.parent          # repo root
DATA_ROOT = ROOT / "data"
WEB_DIST = ROOT / "web" / "dist"
