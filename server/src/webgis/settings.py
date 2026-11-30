"""Runtime settings for the server (server/.env or the environment)."""

from pathlib import Path
from typing import Literal

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from webgis import config


class Settings(BaseSettings):
    """Runtime config from server/.env (see server/.env.template) or the
    environment. Env vars win over the file."""

    # extra="ignore": the same .env carries big5_databases' keys (B5_DB_BACKEND, B5_PG_ENV)
    model_config = SettingsConfigDict(env_file=config.SERVER_DIR / ".env", extra="ignore")

    host: str = "0.0.0.0"
    port: int = 8955
    # Public URL prefix when served behind a reverse proxy that strips it,
    # e.g. "/web-gis". Only affects /docs and OpenAPI URLs; routes stay at root.
    base_path: str = ""

    db_mode: Literal["sqlite", "postgres"] = "sqlite"
    data_root: Path = config.DATA_ROOT
    images_dir: Path | None = None    # None -> data_root/"images"
    sqlite_path: Path | None = None   # None -> data_root/"validation.db"
    # Built frontend served at "/"; None or a missing dir -> not mounted.
    web_dist: Path | None = config.WEB_DIST

    @model_validator(mode="after")
    def _derive_paths(self):
        if self.images_dir is None:
            self.images_dir = self.data_root / "images"
        if self.sqlite_path is None:
            self.sqlite_path = self.data_root / "validation.db"
        return self

    @property
    def datasets_dir(self) -> Path:
        return self.data_root / "geo-datasets"

    @property
    def filtered_dir(self) -> Path:
        return self.datasets_dir / "filtered"

    @property
    def locations_path(self) -> Path:
        return self.data_root / "locations.json"

    @property
    def world_path(self) -> Path:
        return self.data_root / "world.geojson"
