"""Storage backends behind the Store protocol."""

from webgis.settings import Settings
from webgis.storage.base import Store


def get_store(settings: Settings) -> Store:
    if settings.db_mode == "postgres":
        try:
            # big5_databases' tools resolve their project root from the cwd; set it
            # once, explicitly, to the server dir (library code never does).
            from tools.env_root import root

            from webgis import config

            root(str(config.SERVER_DIR), pyproject_file=True)
            from .pg_store import PgStore
        except ImportError as exc:
            raise RuntimeError(
                "postgres mode needs big5_databases: uv sync --all-extras"
            ) from exc
        return PgStore(settings)
    from .sqlite_store import SqliteStore

    return SqliteStore(settings)
