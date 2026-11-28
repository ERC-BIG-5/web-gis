from pathlib import Path

import pytest
from pydantic import ValidationError

from webgis.settings import Settings


def test_settings_env(monkeypatch, tmp_path):
    monkeypatch.setenv("DB_MODE", "postgres")
    monkeypatch.setenv("IMAGES_DIR", "/x")
    s = Settings(data_root=tmp_path)
    assert s.db_mode == "postgres"
    assert s.images_dir == Path("/x")
    # unset paths derive from data_root
    assert s.sqlite_path == tmp_path / "validation.db"
    assert s.filtered_dir == tmp_path / "geo-datasets" / "filtered"
    assert s.locations_path == tmp_path / "locations.json"


def test_defaults_derive_from_data_root(monkeypatch, tmp_path):
    for name in ("DB_MODE", "IMAGES_DIR", "SQLITE_PATH"):
        monkeypatch.delenv(name, raising=False)
    s = Settings(data_root=tmp_path)
    assert s.db_mode == "sqlite"
    assert s.images_dir == tmp_path / "images"
    assert s.port == 8955 and s.base_path == ""


def test_db_mode_invalid(monkeypatch):
    monkeypatch.setenv("DB_MODE", "mysql")
    with pytest.raises(ValidationError):
        Settings()
