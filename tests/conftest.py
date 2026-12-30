"""These tests need no API key and no network."""
import pytest

from app import db, executor
from app.seed import seed


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    monkeypatch.setattr(executor.time, "sleep", lambda s: None)


@pytest.fixture
def conn(tmp_path):
    connection = db.connect(tmp_path / "test.db")
    seed(connection)
    yield connection
    connection.close()
