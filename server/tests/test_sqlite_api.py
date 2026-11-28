"""Pins the current sqlite-backed workshop API (frontend contract)."""

CASE = "testcity"


def _session(client, participant="a"):
    r = client.post("/session", json={"case_study": CASE, "participant": participant})
    assert r.status_code == 200
    return r.json()


def _make_session(client, participant="a", target=3):
    # target comes from locations.json "workshop_target" (default 100); the
    # fixture city has 6 posts, so set it on the reloaded module's config.
    import webgis.main as main

    main.LOCATION_CONFIG[CASE]["workshop_target"] = target
    return _session(client, participant)


def _validate(client, sid, fid, **kw):
    payload = {"feature_id": fid, "nature_elements": "image", "ces_judgments": {}}
    payload.update(kw)
    return client.post(f"/session/{sid}/validate", json=payload)


def test_session_next_validate_done(client):
    ses = _make_session(client, target=3)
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
    assert text.startswith("﻿")
    lines = text.lstrip("﻿").splitlines()
    header = lines[0].split(",")
    assert {"ces_physical_recreation", "ces_experiential_recreation", "ces_scientific"} <= set(header)
    row = dict(zip(header, lines[1].split(",")))
    assert row["ces_physical_recreation"] == "agree"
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
