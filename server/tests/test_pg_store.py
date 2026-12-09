"""PgStore on a throwaway Postgres (testcontainers); skipped without Docker.

Each store call opens its own session, so these also guard against reading
ORM objects after the session closed (detached/expired instances).
"""

import json
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

import importlib.util

import pytest

pytestmark = pytest.mark.pg

# find_spec, not importorskip: importing big5_databases here would run before the tools root is set
for _mod in ("big5_databases", "testcontainers"):
    if importlib.util.find_spec(_mod) is None:
        pytest.skip(f"{_mod} not installed (uv sync --all-extras)", allow_module_level=True)

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="session")
def pg_container():
    from docker.errors import DockerException
    from testcontainers.postgres import PostgresContainer

    try:
        container = PostgresContainer("pgvector/pgvector:pg18", password="pg-test-secret-7f3a", driver="psycopg")
        container.start()
    except (DockerException, ConnectionError, FileNotFoundError) as exc:
        pytest.skip(f"Docker not available: {exc}")
    try:
        yield container
    finally:
        container.stop()


DEFAULT_NATURE = {"results": [{"nature_text": "yes", "nature_images": "no",
                               "nature_terms_text": ["tree"], "nature_terms_images": []}]}
DEFAULT_CES = {"results": [{"CES": {"scientific": True}}]}
DEFAULT_OUTPUTS = [(DEFAULT_NATURE, DEFAULT_CES)] * 3


@pytest.fixture
def make_store(pg_container, tmp_path):
    """Factory (outputs, target=2) -> PgStore on a fresh database with one setup "s" for testcity.

    ``outputs``: one (nature output_data, ces output_data) pair per ppitem; None leaves the record out
    (a post without suggestion). Shapes follow the llm response models: nature_text/nature_images are
    "yes"/"no" strings, ``CES`` a dict of booleans, both under ``results[0]``.
    """
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session
    from tools.env_root import root

    from webgis import config

    root(str(config.SERVER_DIR), pyproject_file=True)  # before big5_databases is imported, as get_store does

    from big5_databases.databases import pg_schema
    from big5_databases.databases.db_models import DBPost
    from big5_databases.databases.external import PostgresConnection
    from big5_databases.databases.llm_db import (
        DBLLMConfig, DBOutputInput, DBOutputRecord, DBPostProcessItem, DBRunContext, DBRunDefinition)
    from big5_databases.databases.meta_database import MetaDatabase
    from big5_databases.databases.pg_ml_models import PgAnnotationSetup, PgMlCollection, PgPlatformCollection

    from webgis.settings import Settings
    from webgis.storage.pg_store import PgStore

    admin = create_engine(pg_container.get_connection_url(), isolation_level="AUTOCOMMIT")
    names = []

    def build(outputs=DEFAULT_OUTPUTS, target=2):
        name = f"test_{uuid.uuid4().hex[:8]}"
        names.append(name)
        with admin.connect() as c:
            c.execute(text(f'CREATE DATABASE "{name}"'))
        conn = PostgresConnection(
            name=name, user=pg_container.username, password=pg_container.password,
            host=pg_container.get_container_host_ip(),
            port=int(pg_container.get_exposed_port(pg_container.port)))
        pg_schema.upgrade(conn)
        engine = create_engine(conn.url)
        with Session(engine) as s:
            p = PgPlatformCollection(platform="t", name="p", content={})
            ml = PgMlCollection(name="ml", parent=p, content={})
            s.add_all([p, ml])
            s.flush()
            items = []
            for i in range(1, len(outputs) + 1):
                s.add(DBPost(collection_id=p.id, uid=f"u{i}", platform="t", platform_id=str(i),
                             date_created=datetime.now(timezone.utc), content={}, metadata_content={}))
                items.append(DBPostProcessItem(collection_id=ml.id, post_uid=f"u{i}", input={
                    "id": f"f{i}", "url_o": f"http://x/img{i}.jpg", "title": "t", "description": "d",
                    "tags": "a b", "latitude": 41.0 + i, "longitude": 2.0}))
            s.add_all(items)
            ctx = DBRunContext(name="x", version=1, prompts={}, sampling_params={}, content_hash="x")
            model = DBLLMConfig(vllm_config={}, config_hash="x")
            s.add_all([ctx, model])
            s.flush()
            rds = {}
            for role in ("nature", "ces"):
                rd = DBRunDefinition(run_name=role, version=1, context_id=ctx.id, model_config_id=model.id,
                                     run_hash=role)
                s.add(rd)
                s.flush()
                rds[role] = rd.id
            for k, role in enumerate(("nature", "ces")):
                for it, pair in zip(items, outputs):
                    if pair[k] is None:
                        continue
                    rec = DBOutputRecord(uid=f"{rds[role]}-{it.id}", run_definition_id=rds[role],
                                         collection_id=ml.id, input_set_hash=f"h{it.id}", attempt=0,
                                         output_data=pair[k])
                    rec.inputs.append(DBOutputInput(collection_id=ml.id, ppitem_id=it.id))
                    s.add(rec)
            s.add(PgAnnotationSetup.from_config("t", "s", {
                "collection": "p", "ml_collection": "ml", "ppitem_ids": [i.id for i in items],
                "suggestions": rds, "max_annotators_per_task": None}))
            s.commit()
        engine.dispose()

        data = tmp_path / f"data{len(names)}"
        shutil.copytree(FIXTURES, data)
        path = data / "locations.json"
        cfg = json.loads(path.read_text())
        cfg["locations"]["testcity"]["annotation_setup"] = "s"
        cfg["locations"]["testcity"]["workshop_target"] = target
        path.write_text(json.dumps(cfg))
        settings = Settings(data_root=data, db_mode="postgres", sqlite_path=tmp_path / "v.db",
                            images_dir=tmp_path, web_dist=None)
        return PgStore(settings, meta=MetaDatabase(connection=conn))

    yield build
    with admin.connect() as c:
        for name in names:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


@pytest.fixture
def store(make_store):
    return make_store()


@pytest.fixture
def app_client(monkeypatch):
    """Factory store -> TestClient of the real app on that (injected) PgStore, without a cookie."""
    from fastapi.testclient import TestClient

    from webgis import main

    def build(st):
        monkeypatch.setattr(main, "get_store", lambda settings: st)
        return TestClient(main.create_app(st.settings))

    return build


def _token(n: int) -> str:
    return str(uuid.UUID(int=n, version=4))


def _pseudonym(token: str) -> str:
    import hashlib

    return hashlib.sha256(token.encode()).hexdigest()[:12]


def _client(app_client, st, token: str | None):
    from webgis.annotator import COOKIE

    c = app_client(st)
    if token:
        c.cookies.set(COOKIE, token)
    return c


def _validate(c, sid, fid, **kw):
    payload = {"feature_id": fid, "nature_elements": "image", "ces_judgments": {}}
    payload.update(kw)
    return c.post(f"/session/{sid}/validate", json=payload)


def _open(c, participant="Ana"):
    r = c.post("/session", json={"case_study": "testcity", "participant": participant})
    assert r.status_code == 200, r.text
    return r.json()["session_id"]


def test_features_after_session_closed(store):
    assert store.list_locations() == ["testcity"]
    fc = store.features("testcity")
    assert len(fc["features"]) == 3
    props = fc["features"][0]["properties"]
    # the ces profile's transform flattens the configured model's suggestions
    assert props["nature_text"] is True and props["nature_terms_text"] == ["tree"]
    assert props["ces"] == ["scientific"]
    assert props["id"] == str(props["ppitem_id"])
    assert [f["geometry"]["coordinates"] for f in fc["features"]] == [
        [2.0, 42.0], [2.0, 43.0], [2.0, 44.0]]


def test_flow_done_back_and_summary(store):
    info = store.open_session("testcity", "Ana", 2, "tok")
    assert info.target == 2
    item = store.next_item(info.session_id, "tok")
    assert item.feature["properties"]["ces"] == ["scientific"]
    from webgis.storage.base import Submission

    res = store.submit(info.session_id, "tok", Submission(feature_id=item.feature_id, data={}, comment="c"))
    assert res.progress.validated == 1
    done = store.done(info.session_id, "tok")
    assert [f["properties"]["id"] for f in done["features"]] == [item.feature_id]
    back = store.back(info.session_id, "tok")
    assert back.feature_id == item.feature_id and back.previous["comment"] == "c"
    assert store.done(info.session_id, "tok")["features"] == []


def test_target_and_participant_persist(store):
    from webgis.storage.base import Submission

    info = store.open_session("testcity", "Ana", 1, "tok")
    assert info.target == 1
    item = store.next_item(info.session_id, "tok")
    store.submit(info.session_id, "tok", Submission(feature_id=item.feature_id, data={}))
    # a fresh store (restart / second worker) sees the stored target and participant
    assert store.next_item(info.session_id, "tok").done is True
    rows = store.export("testcity")
    assert rows[0].participant == "Ana" and rows[0].session_id == _pseudonym("tok")
    # the Flickr id and post uid travel next to the ppitem feature id
    task = store._cache["testcity"]["tasks"][int(rows[0].feature_id)]
    assert rows[0].platform_id == str(task.input["id"]) and rows[0].platform_id.startswith("f")
    assert rows[0].post_uid == task.post_uid and rows[0].post_uid
    assert datetime.fromisoformat(rows[0].created_at).microsecond == 0  # seconds resolution
    summ = store.summary()
    assert summ[0]["participant"] == "Ana" and summ[0]["target"] == 1
    # an open claim must not turn the participant into the token
    other = store.open_session("testcity", "Bo", None, "tok2")
    store.next_item(other.session_id, "tok2")
    by_token = {s["session_id"]: s for s in store.summary()}
    assert by_token[_pseudonym("tok2")]["participant"] == "Bo" and by_token[_pseudonym("tok2")]["claimed"] == 1


# -- HTTP level (real app, injected store) ------------------------------------------------------


def test_pg_flow(store, app_client):
    from sqlalchemy import select

    from big5_databases.databases.pg_ml_models import PgAnnotation

    tok = _token(1)
    c = _client(app_client, store, tok)
    sid = _open(c)
    nxt = c.get(f"/session/{sid}/next").json()
    assert nxt["done"] is False
    assert nxt["feature_id"] == nxt["feature"]["properties"]["id"]
    assert nxt["feature"]["properties"]["ces"] == ["scientific"]
    r = _validate(c, sid, nxt["feature_id"], nature_elements="tree", ces_judgments={"scientific": True})
    assert r.status_code == 200 and r.json()["progress"]["validated"] == 1
    nxt2 = c.get(f"/session/{sid}/next").json()
    _validate(c, sid, nxt2["feature_id"])
    assert c.get(f"/session/{sid}/next").json()["done"] is True  # target 2
    done = c.get(f"/session/{sid}/done").json()
    assert len(done["features"]) == 2
    back = c.post(f"/session/{sid}/back").json()
    assert back["feature_id"] == nxt2["feature_id"] and back["progress"]["validated"] == 1
    _validate(c, sid, back["feature_id"])

    with store.meta.db.get_session() as session:
        rows = [(r.ppitem_id, r.annotator_token, r.post_uid, r.annotator)
                for r in session.scalars(select(PgAnnotation).where(PgAnnotation.status.is_(None)))]
    assert len(rows) == 2
    for ppitem_id, token, post_uid, annotator in rows:
        assert ppitem_id is not None and token == tok and post_uid is None and annotator == "Ana"


def test_pg_requires_cookie(store, app_client):
    c = _client(app_client, store, _token(2))
    sid = _open(c)
    fid = c.get(f"/session/{sid}/next").json()["feature_id"]
    anon = _client(app_client, store, None)
    assert anon.get(f"/session/{sid}/next").status_code == 401
    assert _validate(anon, sid, fid).status_code == 401
    assert anon.post(f"/session/{sid}/back").status_code == 401
    assert anon.get(f"/session/{sid}/done").status_code == 401
    # a cookie that is not a v4 uuid counts as none
    bad = _client(app_client, store, "not-a-uuid")
    assert bad.get(f"/session/{sid}/next").status_code == 401


def test_pg_unknown_location_404(store, app_client):
    c = _client(app_client, store, _token(3))
    r = c.post("/session", json={"case_study": "nowhere", "participant": "Ana"})
    assert r.status_code == 404
    assert c.get("/geo-dataset", params={"location": "nowhere"}).status_code == 404
    assert c.get("/export/nowhere").status_code == 404
    assert c.get("/locations").json() == [{"key": "testcity", "title": "Test City"}]


def _order(c, sid, n):
    ids = []
    for _ in range(n):
        item = c.get(f"/session/{sid}/next").json()
        ids.append(item["feature_id"])
        assert _validate(c, sid, item["feature_id"]).status_code == 200
    return ids


def test_pg_order_stable(make_store, app_client):
    from big5_databases.databases.annotation_runs import queue_order

    st = make_store([(DEFAULT_NATURE, DEFAULT_CES)] * 5, target=5)
    ids = [int(f["properties"]["id"]) for f in st.features("testcity")["features"]]
    a, b = _token(10), _token(11)
    assert queue_order(ids, a) != queue_order(ids, b)  # seeded so that the two tokens differ
    ca, cb = _client(app_client, st, a), _client(app_client, st, b)
    first = _order(ca, _open(ca, "A"), 5)
    # same token, new session and a new client: its order was fixed by the token (it is done now,
    # so compare with the recorded export order instead of claiming again)
    assert first == [str(i) for i in queue_order(ids, a)]
    assert _order(cb, _open(cb, "B"), 5) == [str(i) for i in queue_order(ids, b)]
    assert [str(i) for i in queue_order(ids, a)] == first  # repeated call: same order


def test_models_adapter(make_store):
    """ces, ces_short and nature of the pg features equal the GeoJSON transform output of the same values."""
    from webgis.profiles.ces import make_model_transform

    model = "Mistral-Small-3.2-24B-Instruct-2506"
    # values as in data/geo-datasets/filtered/<city>.json models[model]
    ces_item = {
        "nature_terms_text": ["sea"], "nature_terms_images": ["sea", "beach"],
        "nature_text": True, "nature_images": True,
        "ces": {"physical_recreation": True, "experiential_recreation": False, "scientific": False,
                "educational": False, "heritage": True, "aesthetics": False, "social_relations": False,
                "symbolic": True, "sacred_religious": False, "entertainment": False, "existence": False,
                "bequest": True},
    }
    text_only = {"nature_terms_text": ["park"], "nature_terms_images": [], "nature_text": True,
                 "nature_images": False, "ces": {k: False for k in ces_item["ces"]}}
    none_item = {"nature_terms_text": [], "nature_terms_images": [], "nature_text": False,
                 "nature_images": False, "ces": {k: False for k in ces_item["ces"]}}

    def records(m):
        yn = {True: "yes", False: "no"}
        nature = {"results": [{"nature_text": yn[m["nature_text"]], "nature_images": yn[m["nature_images"]],
                               "nature_terms_text": m["nature_terms_text"],
                               "nature_terms_images": m["nature_terms_images"]}]}
        return nature, {"results": [{"CES": m["ces"]}]}

    values = [ces_item, text_only, none_item]
    st = make_store([records(m) for m in values])
    short = {v["key"]: v["short"] for v in st.top["ces_values"]}
    transform = make_model_transform(model, short)
    feats = st.features("testcity")["features"]
    assert len(feats) == 3
    for feat, m in zip(feats, values):
        want = transform({"models": {model: m}})
        got = feat["properties"]
        for key in ("ces", "ces_short", "nature", "nature_text", "nature_images",
                    "nature_terms_text", "nature_terms_images"):
            assert got[key] == want[key], key
    assert feats[0]["properties"]["ces_short"].startswith("PHY")
    assert feats[1]["properties"]["nature"] == ["text"]


def test_pg_no_suggestion_empty_ces(make_store):
    st = make_store([(None, None), (DEFAULT_NATURE, None), (None, DEFAULT_CES)])
    props = [f["properties"] for f in st.features("testcity")["features"]]
    assert props[0]["ces"] == [] and props[0]["ces_short"] == "" and props[0]["nature"] == []
    assert props[1]["ces"] == [] and props[1]["nature_text"] is True
    assert props[2]["ces"] == ["scientific"] and props[2]["nature_text"] is False


def test_pg_export_history(store, app_client):
    c = _client(app_client, store, _token(20))
    sid = _open(c)
    fid = c.get(f"/session/{sid}/next").json()["feature_id"]
    assert _validate(c, sid, fid, comment="first").status_code == 200
    assert _validate(c, sid, fid, comment="edited").status_code == 200  # an edit adds a row
    cur = c.get("/export/testcity", params={"format": "json"}).json()
    assert len(cur) == 1 and cur[0]["comment"] == "edited"
    hist = c.get("/export/testcity", params={"format": "json", "history": "true"}).json()
    assert [r["comment"] for r in hist] == ["first", "edited"]
    assert {r["feature_id"] for r in hist} == {fid}
    # an open claim is no row in either export
    c.get(f"/session/{sid}/next")
    assert len(c.get("/export/testcity", params={"format": "json", "history": "true"}).json()) == 2


def test_pg_summary_counts_claims(store, app_client):
    c = _client(app_client, store, _token(30))
    sid = _open(c, "Ana")
    fid = c.get(f"/session/{sid}/next").json()["feature_id"]
    row = c.get("/facilitator/summary").json()[0]
    assert row["claimed"] == 1 and row["validated"] == 0 and row["participant"] == "Ana"
    _validate(c, sid, fid, nature_elements="none")
    c.get(f"/session/{sid}/next")  # the next claim
    row = c.get("/facilitator/summary").json()[0]
    assert (row["validated"], row["not_relevant"], row["skipped"], row["claimed"]) == (1, 1, 0, 1)
    assert row["target"] == 2 and row["session_id"] == _pseudonym(_token(30))


def test_startup_check_logs_missing(make_store, app_client, caplog):
    import logging

    st = make_store()  # testcity: setup "s", 3 posts img1..3.jpg
    orig = st.settings.images_dir / "testcity" / "orig"
    orig.mkdir(parents=True)
    (orig / "img1.jpg").write_bytes(b"x")
    (orig / "img2.jpg").write_bytes(b"x")  # img3.jpg missing
    st.location_config["nosetup"] = {"base_media_path": "nosetup", "profile": "ces",
                                     "annotation_setup": "does_not_exist"}
    with caplog.at_level(logging.INFO):
        result = st.startup_check()
    assert result["testcity"] == {"setup": True, "images": 3, "images_missing": 1}
    assert result["nosetup"]["setup"] is False
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("nosetup" in m and "does_not_exist" in m for m in warnings)
    assert any("testcity" in m and "1 of 3 images missing" in m for m in warnings)
    # the app still starts with the check enabled
    c = app_client(st)
    assert c.get("/locations").status_code == 200


def test_pg_export_summary_hide_token(store, app_client):
    tok = _token(40)
    c = _client(app_client, store, tok)
    sid = _open(c, "Ana")
    fid = c.get(f"/session/{sid}/next").json()["feature_id"]
    assert _validate(c, sid, fid).status_code == 200
    c.get(f"/session/{sid}/next")  # an open claim as well
    for params in ({"format": "json"}, {"format": "json", "history": "true"}):
        r = c.get("/export/testcity", params=params)
        assert r.status_code == 200 and tok not in r.text
        assert r.json()[0]["session_id"] == _pseudonym(tok)
    r = c.get("/facilitator/summary")
    assert tok not in r.text and r.json()[0]["session_id"] == _pseudonym(tok)
    # a participant name falls back to the pseudonym, never to the token
    from webgis.storage import pg_store

    assert len(pg_store._pseudonym(tok)) == 12


def test_pg_delete_session(store):
    from webgis.storage.base import Submission

    keep = store.open_session("testcity", "Ana", 2, "tok")
    store.submit(keep.session_id, "tok", Submission(feature_id=store.next_item(keep.session_id, "tok").feature_id, data={}))
    gone = store.open_session("testcity", "Bo", 2, "tok2")
    store.submit(gone.session_id, "tok2", Submission(feature_id=store.next_item(gone.session_id, "tok2").feature_id, data={}))
    store.next_item(gone.session_id, "tok2")  # an open claim too
    sid = _pseudonym("tok2")

    [dry] = store.delete_sessions("testcity", sid)
    assert dry["session_id"] == sid and dry["participant"] == "Bo" and len(dry["rows"]) == 2
    assert {r["status"] for r in dry["rows"]} >= {"claimed"}
    assert len(store.export("testcity")) == 2  # dry run deletes nothing

    store.delete_sessions("testcity", sid, dry_run=False)
    assert [r.session_id for r in store.export("testcity")] == [_pseudonym("tok")]
    assert {s["session_id"] for s in store.summary()} == {_pseudonym("tok")}
    with store._session() as session:
        from big5_databases.databases.pg_ml_models import PgRun

        run = session.get(PgRun, int(keep.session_id))
        assert "tok2" not in run.info["tokens"] and run.progress["validated"] == 1
    with pytest.raises(KeyError):
        store.delete_sessions("testcity", sid)


def test_pg_delete_all_sessions(store):
    from webgis.storage.base import Submission

    for name, tok in (("Ana", "tok"), ("Bo", "tok2")):
        s = store.open_session("testcity", name, 2, tok)
        store.submit(s.session_id, tok, Submission(feature_id=store.next_item(s.session_id, tok).feature_id, data={}))

    dry = store.delete_sessions("testcity")
    assert {d["participant"] for d in dry} == {"Ana", "Bo"}
    assert len(store.export("testcity")) == 2  # dry run deletes nothing

    store.delete_sessions("testcity", dry_run=False)
    assert store.export("testcity") == [] and store.summary() == []
    with store._session() as session:
        from big5_databases.databases.pg_ml_models import PgRun

        run = session.get(PgRun, int(s.session_id))
        assert not (run.info.get("tokens") or {}) and run.progress["validated"] == 0
    with pytest.raises(KeyError):
        store.delete_sessions("testcity")


def test_pg_activity(store, app_client):
    c = _client(app_client, store, _token(40))
    sid = _open(c, "Ana")
    fid = c.get(f"/session/{sid}/next").json()["feature_id"]
    assert c.get("/facilitator/activity").json() == {"testcity": {}}  # a claim only
    _validate(c, sid, fid)
    fid = c.get(f"/session/{sid}/next").json()["feature_id"]
    _validate(c, sid, fid, skipped_reason="unclear")
    c.get(f"/session/{sid}/next")  # an open claim: not counted
    b = _client(app_client, store, _token(41))
    sid_b = _open(b, "Bo")
    _validate(b, sid_b, b.get(f"/session/{sid_b}/next").json()["feature_id"])
    counts = {"annotated": 1, "skipped": 1}
    assert c.get("/facilitator/activity").json() == {
        "testcity": {
            "Ana": {"total": counts, "5_min": counts},
            "Bo": {"total": {"annotated": 1, "skipped": 0}, "5_min": {"annotated": 1, "skipped": 0}},
        }
    }


def test_static_activity_page(store, app_client):
    r = app_client(store).get("/static/activity")
    assert r.status_code == 200 and str(r.url).endswith("/static/activity/")
    assert "../../facilitator/activity" in r.text
