"""PgStore on a throwaway Postgres (testcontainers); skipped without Docker.

Each store call opens its own session, so these also guard against reading
ORM objects after the session closed (detached/expired instances).
"""

import json
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

pytestmark = pytest.mark.pg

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


@pytest.fixture
def store(pg_container, tmp_path):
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

    name = f"test_{uuid.uuid4().hex[:8]}"
    admin = create_engine(pg_container.get_connection_url(), isolation_level="AUTOCOMMIT")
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
        for i in range(1, 4):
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
            rd = DBRunDefinition(run_name=role, version=1, context_id=ctx.id, model_config_id=model.id, run_hash=role)
            s.add(rd)
            s.flush()
            rds[role] = rd.id
        outputs = {"nature": {"results": [{"nature_text": "yes", "nature_images": "no",
                                            "nature_terms_text": ["tree"], "nature_terms_images": []}]},
                   "ces": {"results": [{"CES": {"scientific": True}}]}}
        for role, rd in rds.items():
            for it in items:
                rec = DBOutputRecord(uid=f"{rd}-{it.id}", run_definition_id=rd, collection_id=ml.id,
                                     input_set_hash=f"h{it.id}", attempt=0, output_data=outputs[role])
                rec.inputs.append(DBOutputInput(collection_id=ml.id, ppitem_id=it.id))
                s.add(rec)
        s.add(PgAnnotationSetup.from_config("t", "s", {
            "collection": "p", "ml_collection": "ml", "ppitem_ids": [i.id for i in items],
            "suggestions": rds, "max_annotators_per_task": None}))
        s.commit()
    engine.dispose()

    data = tmp_path / "data"
    shutil.copytree(FIXTURES, data)
    path = data / "locations.json"
    cfg = json.loads(path.read_text())
    cfg["locations"]["testcity"]["annotation_setup"] = "s"
    cfg["locations"]["testcity"]["workshop_target"] = 2
    path.write_text(json.dumps(cfg))
    settings = Settings(data_root=data, sqlite_path=tmp_path / "v.db", images_dir=tmp_path, web_dist=None)
    yield PgStore(settings, meta=MetaDatabase(connection=conn))
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


def test_features_after_session_closed(store):
    assert store.list_locations() == ["testcity"]
    fc = store.features("testcity")
    assert len(fc["features"]) == 3
    props = fc["features"][0]["properties"]
    # the ces profile's transform flattens the configured model's suggestions
    assert props["nature_text"] is True and props["nature_terms_text"] == ["tree"]
    assert props["ces"] == ["scientific"]
    assert props["id"] == str(props["ppitem_id"])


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
    assert rows[0].participant == "Ana" and rows[0].session_id == "tok"
    summ = store.summary()
    assert summ[0]["participant"] == "Ana" and summ[0]["target"] == 1
    # an open claim must not turn the participant into the token
    other = store.open_session("testcity", "Bo", None, "tok2")
    store.next_item(other.session_id, "tok2")
    by_token = {s["session_id"]: s for s in store.summary()}
    assert by_token["tok2"]["participant"] == "Bo" and by_token["tok2"]["claimed"] == 1
