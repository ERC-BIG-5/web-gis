"""Profile-driven behaviour: data validation, not_relevant rule, no-profile locations."""

import json

from fastapi.testclient import TestClient

from webgis.main import create_app
from webgis.settings import Settings


def _client(tmp_path, locations):
    root = tmp_path / "root"
    filtered = root / "geo-datasets" / "filtered"
    filtered.mkdir(parents=True)
    (root / "images").mkdir()
    feats = [
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [0, i]},
            "properties": {"id": str(i), "text": f"p{i}"},
        }
        for i in range(4)
    ]
    for name in locations:
        (filtered / f"{name}.json").write_text(
            json.dumps({"type": "FeatureCollection", "features": feats})
        )
    (root / "locations.json").write_text(
        json.dumps({"ces_values": [], "locations": locations})
    )
    settings = Settings(
        _env_file=None, data_root=root, sqlite_path=tmp_path / "p.db", web_dist=None
    )
    return TestClient(create_app(settings))


def _open(client, case):
    sid = client.post("/session", json={"case_study": case, "participant": "p"}).json()[
        "session_id"
    ]
    return sid, client.get(f"/session/{sid}/next").json()["feature_id"]


def test_bad_field_type_is_422(client):
    sid = client.post("/session", json={"case_study": "testcity", "participant": "a"}).json()[
        "session_id"
    ]
    fid = client.get(f"/session/{sid}/next").json()["feature_id"]
    r = client.post(
        f"/session/{sid}/validate", json={"feature_id": fid, "ces_judgments": "oops"}
    )
    assert r.status_code == 422
    r = client.post(f"/session/{sid}/validate", json={"feature_id": fid, "comment": 5})
    assert r.status_code == 422
    # nothing was recorded
    assert client.get(f"/session/{sid}/progress").json()["validated"] == 0


def test_missing_feature_id_is_400(client):
    sid = client.post("/session", json={"case_study": "testcity", "participant": "a"}).json()[
        "session_id"
    ]
    r = client.post(f"/session/{sid}/validate", json={"comment": "x"})
    assert r.status_code == 400


def test_not_relevant_rule_comes_from_config(tmp_path):
    locs = {
        "ruled": {"evaluator": {"not_relevant": {"field": "nature_elements", "value": "x"}}},
        "unruled": {"evaluator": {}},
    }
    client = _client(tmp_path, locs)
    sid, fid = _open(client, "ruled")
    r = client.post(f"/session/{sid}/validate", json={"feature_id": fid, "nature_elements": "x"})
    assert r.json()["status"] == "not_relevant"
    fid = client.get(f"/session/{sid}/next").json()["feature_id"]
    r = client.post(f"/session/{sid}/validate", json={"feature_id": fid, "nature_elements": "y"})
    assert r.json()["status"] == "validated"

    sid, fid = _open(client, "unruled")
    r = client.post(
        f"/session/{sid}/validate", json={"feature_id": fid, "nature_elements": "none"}
    )
    assert r.json()["status"] == "validated"


def test_location_without_profile_is_generic(tmp_path):
    client = _client(tmp_path, {"plain": {"workshop_target": 2}})
    ds = client.get("/geo-dataset", params={"location": "plain"}).json()
    assert "ces_short" not in ds["features"][0]["properties"]

    info = client.post("/session", json={"case_study": "plain", "participant": "p"}).json()
    assert "ces_values" not in info
    sid = info["session_id"]
    fid = client.get(f"/session/{sid}/next").json()["feature_id"]
    # arbitrary JSON data round-trips through the generic data column
    payload = {"anything": {"a": 1}, "nature_elements": {"b": [2]}, "n": 3}
    r = client.post(
        f"/session/{sid}/validate", json={"feature_id": fid, **payload, "comment": "c"}
    )
    assert r.status_code == 200 and r.json()["status"] == "validated"

    rows = client.get("/export/plain?format=json").json()
    assert rows[0]["feature_id"] == fid and rows[0]["comment"] == "c"
    assert rows[0]["data"] == payload
    assert "data" in client.get("/export/plain?format=csv").text.splitlines()[0]
    done = client.get(f"/session/{sid}/done").json()
    assert "ces_short" not in done["features"][0]["properties"]


def test_bad_not_relevant_rule_fails_at_startup(tmp_path):
    import pytest

    with pytest.raises(ValueError, match="not_relevant"):
        _client(tmp_path, {"x": {"evaluator": {"not_relevant": {"field": "foo"}}}})


def test_unserialisable_data_is_invalid():
    import pytest

    from webgis.storage.base import InvalidData
    from webgis.storage.base import check_persistable as _check_persistable

    _check_persistable({"a": [1, {"b": None}]})
    with pytest.raises(InvalidData):
        _check_persistable({"a": object()})


def test_legacy_rows_are_read_into_data(tmp_path):
    import sqlite3

    root = tmp_path / "root"
    (root / "geo-datasets" / "filtered").mkdir(parents=True)
    (root / "images").mkdir()
    (root / "locations.json").write_text(json.dumps({"ces_values": [], "locations": {}}))
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, case_study TEXT NOT NULL,
            participant TEXT NOT NULL, seed INTEGER NOT NULL, target INTEGER NOT NULL,
            created_at TEXT NOT NULL, UNIQUE (case_study, participant));
        CREATE TABLE validations (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER NOT NULL,
            feature_id TEXT NOT NULL, nature_elements TEXT, ces_judgments TEXT, comment TEXT,
            skipped_reason TEXT, elapsed_ms INTEGER, created_at TEXT NOT NULL,
            location_incorrect INTEGER DEFAULT 0, indoor INTEGER DEFAULT 0);
        INSERT INTO sessions VALUES (1, 'old', 'p', 1, 3, '2026-01-01T00:00:00+00:00');
        INSERT INTO validations (session_id, feature_id, nature_elements, ces_judgments, comment,
            created_at, location_incorrect, indoor)
            VALUES (1, '1000', 'image', '{"aes": true}', 'c', '2026-01-01T00:00:01+00:00', 1, 0);
        """
    )
    conn.commit()
    conn.close()
    from webgis.storage.sqlite_store import SqliteStore

    store = SqliteStore(
        Settings(_env_file=None, data_root=root, sqlite_path=db, web_dist=None)
    )
    rows = store.export("old")
    assert rows[0].data == {
        "nature_elements": "image",
        "ces_judgments": {"aes": True},
        "location_incorrect": True,
        "indoor": False,
    }


def test_ces_transform_is_selected_by_location_config():
    from webgis.profiles.ces import transform_resolver

    values = [{"key": "aesthetics", "short": "AES"}]
    cfg = {
        "short": {"ces_format": "short"},
        "nested": {"model": "m"},
        "none": {},
    }
    tf = transform_resolver(values, cfg)
    assert tf("none") is None and tf("missing") is None
    assert tf("short")({"ces": "AES"}) == {"ces": ["aesthetics"], "ces_short": "AES"}
    out = tf("nested")({"models": {"m": {"ces": {"aesthetics": True}}}})
    assert out["ces"] == ["aesthetics"] and out["ces_short"] == "AES"


_LEGACY_SQL = """
CREATE TABLE sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, case_study TEXT NOT NULL,
    participant TEXT NOT NULL, seed INTEGER NOT NULL, target INTEGER NOT NULL,
    created_at TEXT NOT NULL, UNIQUE (case_study, participant));
CREATE TABLE queue (session_id INTEGER NOT NULL, position INTEGER NOT NULL,
    feature_id TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
    PRIMARY KEY (session_id, position));
CREATE TABLE validations (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER NOT NULL,
    feature_id TEXT NOT NULL, nature_elements TEXT, ces_judgments TEXT, comment TEXT,
    skipped_reason TEXT, elapsed_ms INTEGER, created_at TEXT NOT NULL,
    location_incorrect INTEGER DEFAULT 0, indoor INTEGER DEFAULT 0);
INSERT INTO sessions VALUES (1, 'testcity', 'p', 1, 3, '2026-01-01T00:00:00+00:00');
INSERT INTO queue VALUES (1, 0, '1000', 'validated'), (1, 1, '1001', 'validated'),
    (1, 2, '1002', 'pending');
INSERT INTO validations (session_id, feature_id, nature_elements, ces_judgments, comment,
    created_at, location_incorrect, indoor)
    VALUES (1, '1000', 'image', '{"aes": true}', 'c', '2026-01-01T00:00:01+00:00', 1, 0);
"""

_LEGACY_DATA = {
    "nature_elements": "image",
    "ces_judgments": {"aes": True},
    "location_incorrect": True,
    "indoor": False,
}


def _legacy_store(tmp_path):
    import sqlite3

    from webgis.storage.sqlite_store import SqliteStore
    from conftest import FIXTURES

    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(db)
    conn.executescript(_LEGACY_SQL)
    conn.commit()
    conn.close()
    settings = Settings(
        _env_file=None, data_root=FIXTURES, sqlite_path=db, images_dir=tmp_path, web_dist=None
    )
    return SqliteStore(settings), db


def test_fresh_db_has_no_ces_columns(tmp_path):
    import sqlite3

    from webgis.storage.sqlite_store import SqliteStore
    from conftest import FIXTURES

    db = tmp_path / "fresh.db"
    SqliteStore(Settings(_env_file=None, data_root=FIXTURES, sqlite_path=db, web_dist=None))
    cols = {r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(validations)")}
    assert "data" in cols
    assert not cols & {"nature_elements", "ces_judgments", "location_incorrect", "indoor"}


def test_migration_folds_legacy_rows_idempotently(tmp_path):
    import sqlite3

    store, db = _legacy_store(tmp_path)
    store._migrate_db()  # second run
    raw = sqlite3.connect(db).execute("SELECT data FROM validations").fetchall()
    assert [json.loads(r[0]) for r in raw] == [_LEGACY_DATA]
    assert store.export("testcity")[0].data == _LEGACY_DATA


def test_mixed_legacy_and_new_rows_and_back_on_legacy_row(tmp_path):
    from webgis.storage.base import Submission

    store, _ = _legacy_store(tmp_path)
    new = {"nature_elements": "text", "ces_judgments": {}, "location_incorrect": False,
           "indoor": True}
    store.submit("1", "t", Submission(feature_id="1002", data=new))
    assert [r.data for r in store.export("testcity")] == [_LEGACY_DATA, new]

    assert store.back("1", "t").previous["indoor"] is True  # newest row first
    back = store.back("1", "t")  # now the folded legacy row
    assert back.feature_id == "1000"
    assert back.previous == {
        "ces_judgments": {"aes": True},
        "location_incorrect": True,
        "indoor": False,
        "comment": "c",
        "skipped_reason": None,
    }


def test_back_on_generic_location_returns_data(tmp_path):
    client = _client(tmp_path, {"plain": {"workshop_target": 3}})
    sid, fid = _open(client, "plain")
    payload = {"anything": {"a": 1}, "n": 3}
    client.post(f"/session/{sid}/validate", json={"feature_id": fid, **payload, "comment": "c"})
    body = client.post(f"/session/{sid}/back").json()
    assert body["previous"] == {**payload, "comment": "c", "skipped_reason": None}


def test_ces_image_name_is_always_jpg():
    """Images are downloaded as <stem>.jpg whatever the url_o extension (flickr png originals)."""
    from webgis.profiles.ces import _feature_properties

    props = _feature_properties({"id": "1", "url_o": "http://x/53834803843_6d8f6e8b39_o.png"}, {}, {})
    assert props["image_name"] == "53834803843_6d8f6e8b39_o.jpg"
    assert _feature_properties({"id": "2", "url_o": "http://x/a_o.jpg"}, {}, {})["image_name"] == "a_o.jpg"
    assert _feature_properties({"id": "3"}, {}, {})["image_name"] is None
