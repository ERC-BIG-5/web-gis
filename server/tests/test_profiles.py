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
        "ruled": {"evaluator": {"not_relevant": {"field": "foo", "value": "x"}}},
        "unruled": {"evaluator": {}},
    }
    client = _client(tmp_path, locs)
    sid, fid = _open(client, "ruled")
    r = client.post(f"/session/{sid}/validate", json={"feature_id": fid, "foo": "x"})
    assert r.json()["status"] == "not_relevant"
    fid = client.get(f"/session/{sid}/next").json()["feature_id"]
    r = client.post(f"/session/{sid}/validate", json={"feature_id": fid, "foo": "y"})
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
    r = client.post(
        f"/session/{sid}/validate",
        json={"feature_id": fid, "anything": {"a": 1}, "comment": "c"},
    )
    assert r.status_code == 200 and r.json()["status"] == "validated"

    rows = client.get("/export/plain?format=json").json()
    assert rows[0]["feature_id"] == fid and rows[0]["comment"] == "c"
    assert "anything" not in rows[0]["data"]  # sqlite legacy columns keep only their own fields
    assert "data" in client.get("/export/plain?format=csv").text.splitlines()[0]
