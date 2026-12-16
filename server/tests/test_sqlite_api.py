"""Pins the current sqlite-backed workshop API (frontend contract)."""

import csv
import io
from datetime import datetime

CASE = "testcity"


def _session(client, participant="a"):
    r = client.post("/session", json={"case_study": CASE, "participant": participant})
    assert r.status_code == 200
    return r.json()


def _make_session(client, participant="a"):
    # target 3 comes from the fixture locations.json "workshop_target"
    # (default 100); the fixture city has 6 posts.
    return _session(client, participant)


def _validate(client, sid, fid, **kw):
    payload = {"feature_id": fid, "nature_elements": "image", "ces_judgments": {}}
    payload.update(kw)
    return client.post(f"/session/{sid}/validate", json=payload)


def test_session_next_validate_done(client):
    ses = _make_session(client)
    assert set(ses) == {
        "session_id", "case_study", "participant", "target", "progress", "ces_values",
    }
    assert ses["target"] == 3
    sid = ses["session_id"]

    nxt = client.get(f"/session/{sid}/next").json()
    assert nxt["done"] is False
    assert nxt["feature_id"]
    assert isinstance(nxt["feature"]["properties"]["ces"], list)

    r = _validate(client, sid, nxt["feature_id"], nature_elements="tree",
                  ces_judgments={"physical_recreation": True})
    assert r.status_code == 200
    assert r.json()["progress"]["validated"] == 1

    for _ in range(2):
        nxt = client.get(f"/session/{sid}/next").json()
        assert nxt["done"] is False
        _validate(client, sid, nxt["feature_id"])

    assert client.get(f"/session/{sid}/next").json()["done"] is True

    done = client.get(f"/session/{sid}/done").json()
    assert done["type"] == "FeatureCollection"
    assert len(done["features"]) == 3
    for f in done["features"]:
        assert {"id", "status", "ces_short"} <= set(f["properties"])


def test_validate_twice_409(client):
    sid = _make_session(client)["session_id"]
    fid = client.get(f"/session/{sid}/next").json()["feature_id"]
    assert _validate(client, sid, fid).status_code == 200
    assert _validate(client, sid, fid).status_code == 409


def _status_of(client, sid, fid):
    done = client.get(f"/session/{sid}/done").json()
    return {f["properties"]["id"]: f["properties"]["status"] for f in done["features"]}.get(fid)


def test_nature_none_is_not_relevant(client):
    sid = _make_session(client)["session_id"]
    fid = client.get(f"/session/{sid}/next").json()["feature_id"]
    r = _validate(client, sid, fid, nature_elements="none")
    assert r.json()["status"] == "not_relevant"
    assert _status_of(client, sid, fid) == "not_relevant"
    exported = client.get(f"/export/{CASE}?format=json").json()
    assert exported[0]["nature_elements"] == "none"


def test_skip_reason_is_skipped(client):
    sid = _make_session(client)["session_id"]
    fid = client.get(f"/session/{sid}/next").json()["feature_id"]
    r = _validate(client, sid, fid, nature_elements=None, skipped_reason="unclear")
    assert r.json()["status"] == "skipped"
    assert r.json()["progress"]["skipped"] == 1
    assert _status_of(client, sid, fid) is None  # skipped posts are not in /done
    exported = client.get(f"/export/{CASE}?format=json").json()
    assert exported[0]["skipped_reason"] == "unclear"


def test_back_returns_previous(client):
    sid = _make_session(client)["session_id"]
    fid = client.get(f"/session/{sid}/next").json()["feature_id"]
    sent = {
        "ces_judgments": {"physical_recreation": False, "scientific": "added"},
        "comment": "hmm",
        "location_incorrect": True,
        "indoor": True,
        "skipped_reason": "unclear",
    }
    assert _validate(client, sid, fid, **sent).status_code == 200

    back = client.post(f"/session/{sid}/back")
    assert back.status_code == 200
    body = back.json()
    assert body["feature_id"] == fid
    assert body["previous"] == sent
    assert body["progress"]["skipped"] == 0

    assert client.get(f"/session/{sid}/next").json()["feature_id"] == fid
    assert client.get(f"/export/{CASE}?format=json").json() == []


def test_export_csv(client):
    sid = _make_session(client, participant="=cmd")["session_id"]
    fid = client.get(f"/session/{sid}/next").json()["feature_id"]
    _validate(client, sid, fid, ces_judgments={
        "physical_recreation": True,
        "experiential_recreation": False,
        "scientific": "added",
    })
    r = client.get(f"/export/{CASE}?format=csv")
    assert r.status_code == 200
    text = r.content.decode("utf-8")
    assert text.startswith("\ufeff")
    rows = list(csv.DictReader(io.StringIO(text.removeprefix("\ufeff"))))
    assert {"ces_physical_recreation", "ces_experiential_recreation", "ces_scientific"} <= set(rows[0])
    row = rows[0]
    assert row["ces_physical_recreation"] == "agree"
    assert row["platform_id"] == row["feature_id"] == fid and row["post_uid"] == ""
    assert datetime.fromisoformat(row["created_at"]).microsecond == 0  # seconds resolution
    assert row["ces_experiential_recreation"] == "disagree"
    assert row["ces_scientific"] == "added"
    assert row["participant"] == "'=cmd"


def test_same_participant_resumes(client):
    a = _make_session(client, participant="same")
    b = _session(client, participant="same")
    c = _session(client, participant="other")
    assert a["session_id"] == b["session_id"]
    assert c["session_id"] != a["session_id"]


def test_facilitator_summary(client):
    s1 = _make_session(client, participant="p1")["session_id"]
    s2 = _session(client, participant="p2")["session_id"]
    for _ in range(2):
        _validate(client, s1, client.get(f"/session/{s1}/next").json()["feature_id"])
    _validate(client, s2, client.get(f"/session/{s2}/next").json()["feature_id"],
              skipped_reason="x", nature_elements=None)
    summary = {r["participant"]: r for r in client.get("/facilitator/summary").json()}
    assert summary["p1"]["validated"] == 2 and summary["p1"]["skipped"] == 0
    assert summary["p2"]["validated"] == 0 and summary["p2"]["skipped"] == 1
    assert summary["p1"]["case_study"] == CASE
    assert summary["p1"]["target"] == 3


def test_session_sets_cookie(client):
    r = client.post("/session", json={"case_study": CASE, "participant": "a"})
    header = r.headers["set-cookie"].lower()
    assert header.startswith("webgis_annotator=")
    assert "httponly" in header
    assert "samesite=lax" in header
    assert "max-age=31536000" in header
    assert "path=/" in header
    assert "secure" not in header


def test_cookie_kept_on_second_session(client):
    _session(client, "a")
    token = client.cookies["webgis_annotator"]
    r = client.post("/session", json={"case_study": CASE, "participant": "b"})
    assert "set-cookie" not in r.headers
    assert client.cookies["webgis_annotator"] == token


def test_token_stored_in_sessions(client, tmp_path):
    import sqlite3

    _session(client, "a")
    token = client.cookies["webgis_annotator"]
    with sqlite3.connect(tmp_path / "v.db") as conn:
        rows = conn.execute("SELECT annotator_token FROM sessions").fetchall()
    assert rows == [(token,)]


def test_locations_carry_titles(client):
    """/locations: key plus display name, the "title" of its locations.json block."""
    assert client.get("/locations").json() == [{"key": CASE, "title": "Test City"}]


def test_cli_export_matches_endpoint(client, tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from webgis import cli

    sid = _make_session(client)["session_id"]
    _validate(client, sid, client.get(f"/session/{sid}/next").json()["feature_id"])
    monkeypatch.setattr(cli, "settings", client.app.state.settings)
    for fmt in ("csv", "json"):
        out = tmp_path / f"x.{fmt}"
        r = CliRunner().invoke(cli.app, ["export", CASE, "--format", fmt, "-o", str(out)])
        assert r.exit_code == 0, r.output
        assert out.read_bytes() == client.get(f"/export/{CASE}?format={fmt}").content


def test_help_serves_the_readme(client):
    r = client.get("/help")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "<table>" in r.text
    assert "/facilitator/activity?minutes=5" in r.text
    assert 'href="../' not in r.text  # repo-relative links would be dead here
