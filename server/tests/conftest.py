import importlib
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def client(tmp_path, monkeypatch):
    """TestClient on the current module-level app, pointed at fixture data.

    main.py does `from webgis.config import X`, so the config constants are
    patched first and webgis.main is reloaded to re-bind them.
    """
    import webgis.config as config

    data = tmp_path / "data"
    filtered = data / "geo-datasets" / "filtered"
    images = data / "images"
    filtered.mkdir(parents=True)
    images.mkdir()
    shutil.copy(FIXTURES / "filtered" / "testcity.json", filtered / "testcity.json")
    shutil.copy(FIXTURES / "locations.json", data / "locations.json")

    monkeypatch.setattr(config, "DATA_ROOT", data)
    monkeypatch.setattr(config, "FILTERED_DIR", filtered)
    monkeypatch.setattr(config, "LOCATIONS_CONFIG_PATH", data / "locations.json")
    monkeypatch.setattr(config, "DB_PATH", data / "validation.db")
    monkeypatch.setattr(config, "IMAGES_DIR", images)
    monkeypatch.setattr(config, "WEB_DIST", tmp_path / "no-web-dist")

    import webgis.main as main

    main = importlib.reload(main)
    return TestClient(main.app)
