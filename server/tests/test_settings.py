import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from webgis.settings import Settings


ENV_VARS = ("DB_MODE", "DATA_ROOT", "IMAGES_DIR", "SQLITE_PATH", "HOST", "PORT", "BASE_PATH")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_settings_env(monkeypatch, tmp_path):
    monkeypatch.setenv("DB_MODE", "postgres")
    monkeypatch.setenv("IMAGES_DIR", "/x")
    s = Settings(_env_file=None, data_root=tmp_path)
    assert s.db_mode == "postgres"
    assert s.images_dir == Path("/x")
    # unset paths derive from data_root
    assert s.sqlite_path == tmp_path / "validation.db"
    assert s.filtered_dir == tmp_path / "geo-datasets" / "filtered"
    assert s.locations_path == tmp_path / "locations.json"


def test_defaults_derive_from_data_root(monkeypatch, tmp_path):
    s = Settings(_env_file=None, data_root=tmp_path)
    assert s.db_mode == "sqlite"
    assert s.images_dir == tmp_path / "images"
    assert s.port == 8955 and s.base_path == ""


def test_env_file_shared_with_big5_databases(tmp_path):
    """server/.env also holds big5_databases keys (B5_*); Settings ignores them."""
    env = tmp_path / ".env"
    env.write_text("DB_MODE=postgres\nB5_DB_BACKEND=postgres\nB5_PG_ENV=.login.env\n")
    s = Settings(_env_file=env, data_root=tmp_path)
    assert s.db_mode == "postgres"


def test_db_mode_invalid(monkeypatch):
    monkeypatch.setenv("DB_MODE", "mysql")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_create_app_state_isolated(tmp_path):
    from fastapi.testclient import TestClient

    from webgis.main import create_app

    def make(name, ces_short):
        root = tmp_path / name
        (root / "images").mkdir(parents=True)
        (root / "geo-datasets" / "filtered").mkdir(parents=True)
        (root / "geo-datasets" / "filtered" / f"{name}.json").write_text(
            json.dumps(
                {
                    "features": [
                        {
                            "type": "Feature",
                            "geometry": {"type": "Point", "coordinates": [0, 0]},
                            "properties": {"id": "1"},
                        }
                    ]
                }
            )
        )
        (root / "locations.json").write_text(
            json.dumps(
                {
                    "ces_values": [{"key": "k", "short": ces_short, "label": "K"}],
                    "locations": {name: {"title": name, "profile": "ces"}},
                }
            ),
            encoding="utf-8",
        )
        s = Settings(_env_file=None, data_root=root, web_dist=None)
        return s, create_app(s)

    s1, app1 = make("one", "A")
    s2, app2 = make("two", "B")
    assert app1.state.settings is s1 and app2.state.settings is s2
    ses = [
        TestClient(a).post("/session", json={"case_study": n, "participant": "p"}).json()
        for a, n in ((app1, "one"), (app2, "two"))
    ]
    assert ses[0]["ces_values"][0]["short"] == "A"
    assert ses[1]["ces_values"][0]["short"] == "B"
    assert set(app1.state.location_config) == {"one"}
    assert set(app2.state.location_config) == {"two"}
    assert TestClient(app1).get("/locations").json() == [{"key": "one", "title": "one"}]
    assert TestClient(app2).get("/locations").json() == [{"key": "two", "title": "two"}]
