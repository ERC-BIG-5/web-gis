from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from webgis.main import create_app
from webgis.settings import Settings

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def client(tmp_path):
    """TestClient on a fresh app pointed at the fixture data.

    The fixture locations.json sets testcity's workshop_target to 3 (the
    city has 6 posts); the sqlite db and images dir live in tmp_path.
    """
    settings = Settings(
        data_root=FIXTURES,
        sqlite_path=tmp_path / "v.db",
        images_dir=tmp_path,
        web_dist=None,
    )
    return TestClient(create_app(settings))
