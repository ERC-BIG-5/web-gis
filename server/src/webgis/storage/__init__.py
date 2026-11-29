"""Storage backends behind the Store protocol."""

from webgis.settings import Settings
from webgis.storage.base import Store


def get_store(settings: Settings) -> Store:
    if settings.db_mode == "postgres":
        try:
            from .pg_store import PgStore
        except ImportError as exc:
            raise RuntimeError(
                "postgres mode needs big5_databases: uv sync --all-extras"
            ) from exc
        return PgStore(settings)
    from .sqlite_store import SqliteStore

    return SqliteStore(settings)
