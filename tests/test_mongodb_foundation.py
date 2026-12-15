"""Unit and integration tests for Phase 0 Milestone 2 MongoDB Atlas Foundation."""

import sys
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from pymongo.errors import DuplicateKeyError, PyMongoError, ServerSelectionTimeoutError
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import main  # noqa: E402
from app.core import config, database  # noqa: E402
from app.services.db_service import MongoCollectionService  # noqa: E402


class _FakeAdmin:
    def __init__(self, should_fail: Exception | None = None):
        self._should_fail = should_fail

    async def command(self, name: str):
        assert name == "ping"
        if self._should_fail:
            raise self._should_fail
        return {"ok": 1.0}


class _FakeAsyncMongoClient:
    def __init__(self, uri: str, **kwargs):
        self.uri = uri
        self.kwargs = kwargs
        self.closed = False
        self.admin = _FakeAdmin()
        self._dbs: dict[str, dict] = {}

    def __getitem__(self, db_name: str):
        return {"db_name": db_name}

    async def close(self):
        self.closed = True


@pytest.fixture
def clean_mongo_manager(monkeypatch):
    manager = database.MongoManager()
    monkeypatch.setattr(database, "mongo_manager", manager)
    monkeypatch.setenv("MONGODB_URI", "")
    monkeypatch.setenv("MONGODB_DB_NAME", "uv_edtech_test")
    config.reload_settings()
    yield manager
    config.reload_settings()


def test_health_live_always_returns_alive(clean_mongo_manager):
    with TestClient(main.app) as client:
        resp = client.get("/health/live")
        assert resp.status_code == 200
        assert resp.json()["status"] == "alive"


def test_health_ready_returns_503_when_not_configured(clean_mongo_manager):
    with TestClient(main.app) as client:
        resp = client.get("/health/ready")
        assert resp.status_code == 503
        assert resp.json()["detail"]["database"]["status"] == "not_configured"


def test_health_ready_returns_200_with_pooling_and_atlas_tls(clean_mongo_manager, monkeypatch):
    created_clients: list[_FakeAsyncMongoClient] = []

    def fake_client_factory(uri: str, **kwargs):
        c = _FakeAsyncMongoClient(uri, **kwargs)
        created_clients.append(c)
        return c

    monkeypatch.setattr(database, "AsyncMongoClient", fake_client_factory)
    monkeypatch.setenv("MONGODB_URI", "mongodb+srv://user:pass@cluster0.example.mongodb.net/?retryWrites=true")
    monkeypatch.setenv("MONGODB_MIN_POOL_SIZE", "4")
    monkeypatch.setenv("MONGODB_MAX_POOL_SIZE", "32")
    config.reload_settings()

    with TestClient(main.app) as client:
        assert len(created_clients) == 1
        kwargs = created_clients[0].kwargs
        assert kwargs["minPoolSize"] == 4
        assert kwargs["maxPoolSize"] == 32
        assert "tlsCAFile" in kwargs
        assert kwargs["appname"] == "uv-edtech-api"

        resp = client.get("/health/ready")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ready"
        assert body["database"]["status"] == "connected"
        assert body["database"]["db_name"] == "uv_edtech_test"

    # Lifespan shutdown closes pool cleanly
    assert created_clients[0].closed is True


def test_health_ready_returns_503_when_cluster_unreachable(clean_mongo_manager, monkeypatch):
    def failing_client_factory(uri: str, **kwargs):
        c = _FakeAsyncMongoClient(uri, **kwargs)
        c.admin = _FakeAdmin(should_fail=ServerSelectionTimeoutError("timeout"))
        return c

    monkeypatch.setattr(database, "AsyncMongoClient", failing_client_factory)
    monkeypatch.setenv("MONGODB_URI", "mongodb+srv://user:pass@cluster0.example.mongodb.net/")
    config.reload_settings()

    with TestClient(main.app) as client:
        resp = client.get("/health/ready")
        assert resp.status_code == 503
        assert resp.json()["detail"]["database"]["status"] == "unavailable"
        # Ensure connection string is never leaked
        assert "mongodb+srv://" not in resp.text


@pytest.mark.anyio
async def test_mongo_collection_service_crud_and_error_translation():
    docs = [{"_id": "1", "title": "Pharmaceutics I"}]

    class _FakeCursor:
        def __init__(self, items):
            self._items = list(items)

        def sort(self, sort_spec):
            return self

        def skip(self, n):
            self._items = self._items[n:]
            return self

        def limit(self, n):
            self._items = self._items[:n]
            return self

        async def to_list(self, length=None):
            return self._items

    class _FakeCollection:
        def __init__(self):
            self.fail_next = None

        async def find_one(self, f, p=None):
            if self.fail_next:
                raise self.fail_next
            return docs[0] if f.get("_id") == "1" else None

        def find(self, f, p=None):
            return _FakeCursor(docs)

        async def insert_one(self, doc):
            if self.fail_next:
                raise self.fail_next
            return SimpleNamespace(inserted_id=doc.get("_id", "2"))

        async def update_one(self, f, u, upsert=False):
            return SimpleNamespace(modified_count=1)

        async def delete_one(self, f):
            return SimpleNamespace(deleted_count=1)

        async def count_documents(self, f):
            return len(docs)

        async def create_indexes(self, indexes):
            return ["idx_1"]

    fake_coll = _FakeCollection()
    fake_db = {"subjects": fake_coll}
    svc = MongoCollectionService("subjects", database=fake_db)  # type: ignore[arg-type]

    assert await svc.find_one({"_id": "1"}) == {"_id": "1", "title": "Pharmaceutics I"}
    assert len(await svc.find_many({})) == 1
    assert await svc.insert_one({"_id": "2", "title": "Organic Chem"}) == "2"
    assert await svc.update_one({"_id": "1"}, {"$set": {"title": "Updated"}}) == 1
    assert await svc.count_documents({}) == 1
    assert await svc.delete_one({"_id": "1"}) == 1

    fake_coll.fail_next = DuplicateKeyError("dup")
    with pytest.raises(database.DatabaseDuplicateKeyError):
        await svc.insert_one({"_id": "1"})

    fake_coll.fail_next = PyMongoError("generic")
    with pytest.raises(database.DatabaseOperationError):
        await svc.find_one({"_id": "1"})


def test_database_connection_string_alias_supported(monkeypatch):
    monkeypatch.delenv("MONGODB_URI", raising=False)
    monkeypatch.setenv("DATABASE_CONNECTION_STRING", "mongodb+srv://u:p@cluster.example.mongodb.net/")
    monkeypatch.setenv("MONGODB_DB_NAME", "uv_edtech_staging")
    cfg = config.reload_settings()
    assert cfg.mongodb_uri.startswith("mongodb+srv://")
    assert cfg.mongodb_db_name == "uv_edtech_staging"
    config.reload_settings()
