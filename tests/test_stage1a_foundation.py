"""Focused automated tests for Stage 1A: Security Config, DB Primitives & Identity Indexes."""

import hashlib
import hmac
import sys
from pathlib import Path
from types import SimpleNamespace

from pydantic import ValidationError
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError, PyMongoError
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core import config, database, indexes, security  # noqa: E402
from app.services.db_service import MongoCollectionService, UpdateResult  # noqa: E402


# --- A. SECURITY CONFIGURATION & OTP HMAC TESTS ---


@pytest.mark.parametrize("env_name", ["production", "staging"])
def test_missing_otp_hmac_secret_fails_in_non_dev(monkeypatch, env_name):
    monkeypatch.setenv("APP_ENV", env_name)
    monkeypatch.setenv("OTP_HMAC_SECRET", "")
    with pytest.raises(ValidationError, match="OTP_HMAC_SECRET is required"):
        config.reload_settings()
    # Restore clean settings cache
    monkeypatch.setenv("APP_ENV", "development")
    config.reload_settings()


def test_valid_otp_hmac_secret_succeeds_in_production(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("OTP_HMAC_SECRET", "prod_hmac_secret_for_unit_test_only")
    settings = config.reload_settings()
    assert settings.is_development is False
    assert settings.effective_otp_hmac_secret == "prod_hmac_secret_for_unit_test_only"
    monkeypatch.setenv("APP_ENV", "development")
    config.reload_settings()


def test_dev_workflow_uses_ephemeral_hmac_secret_when_unset(monkeypatch):
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("OTP_HMAC_SECRET", "")
    settings = config.reload_settings()
    assert settings.is_development is True
    secret = settings.effective_otp_hmac_secret
    assert isinstance(secret, str) and len(secret) >= 32


def test_dev_configured_stable_otp_hmac_secret_is_reused(monkeypatch):
    stable_secret = "dev_stable_hmac_secret_value_for_test"
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("OTP_HMAC_SECRET", stable_secret)

    first = config.reload_settings().effective_otp_hmac_secret
    second = config.reload_settings().effective_otp_hmac_secret
    assert first == stable_secret
    assert second == stable_secret
    assert (
        security.hash_otp_code("654321", "student@example.com", first)
        == security.hash_otp_code("654321", "student@example.com", second)
    )


def test_hash_otp_code_requires_secret_and_uses_hmac_sha256():
    with pytest.raises(ValueError, match="OTP_HMAC_SECRET is required"):
        security.hash_otp_code("123456", "user@example.com", "")

    with pytest.raises(ValueError, match="OTP_HMAC_SECRET is required"):
        security.hash_otp_code("123456", "user@example.com", "   ")

    secret = "unit_test_secret_key"
    actual = security.hash_otp_code("123456", "user@example.com", secret)
    expected = hmac.new(
        secret.encode("utf-8"), b"user@example.com:123456", hashlib.sha256
    ).hexdigest()
    unkeyed_sha256 = hashlib.sha256(b"user@example.com:123456").hexdigest()
    assert actual == expected
    assert actual != unkeyed_sha256


# --- B. MONGODB PRIMITIVES TESTS ---


@pytest.mark.anyio
async def test_update_one_result_preserves_matched_count_and_upserted_id():
    class _FakeUpdateCollection:
        def __init__(self):
            self.fail_next: Exception | None = None
            self.next_result = SimpleNamespace(
                matched_count=1, modified_count=0, upserted_id=None
            )

        async def update_one(self, f, u, upsert=False):
            if self.fail_next:
                raise self.fail_next
            return self.next_result

    fake_coll = _FakeUpdateCollection()
    svc = MongoCollectionService("users", database={"users": fake_coll})  # type: ignore[arg-type]

    # Matched document without modification (e.g. idempotent $set)
    res_matched = await svc.update_one_result({"_id": "u1"}, {"$set": {"role": "student"}})
    assert res_matched == UpdateResult(matched_count=1, modified_count=0, upserted_id=None)
    assert res_matched.matched is True
    assert await svc.update_one({"_id": "u1"}, {"$set": {"role": "student"}}) == 0

    # Upsert inserts new document
    fake_coll.next_result = SimpleNamespace(
        matched_count=0, modified_count=0, upserted_id="new_id_123"
    )
    res_upserted = await svc.update_one_result(
        {"firebase_uid": "fb1"}, {"$set": {"email": "a@b.com"}}, upsert=True
    )
    assert res_upserted.upserted_id == "new_id_123"
    assert res_upserted.matched is True

    # Duplicate-key & generic error translation
    fake_coll.fail_next = DuplicateKeyError("dup")
    with pytest.raises(database.DatabaseDuplicateKeyError):
        await svc.update_one_result({"_id": "u1"}, {"$set": {"email": "dup@b.com"}})

    fake_coll.fail_next = PyMongoError("boom")
    with pytest.raises(database.DatabaseOperationError):
        await svc.update_one_result({"_id": "u1"}, {"$set": {"email": "err@b.com"}})


@pytest.mark.anyio
async def test_find_one_and_update_atomic_and_error_handling():
    calls = []

    class _FakeAtomicCollection:
        def __init__(self):
            self.fail_next: Exception | None = None
            self.return_doc: dict | None = {
                "_id": "tok_1",
                "jti": "jti_1",
                "used_at": "2026-12-14T00:00:00Z",
            }

        async def find_one_and_update(
            self,
            filter_query,
            update_doc,
            projection=None,
            sort=None,
            upsert=False,
            return_document=ReturnDocument.AFTER,
        ):
            calls.append(
                {
                    "filter": filter_query,
                    "update": update_doc,
                    "projection": projection,
                    "sort": sort,
                    "upsert": upsert,
                    "return_document": return_document,
                }
            )
            if self.fail_next:
                raise self.fail_next
            return self.return_doc

    fake_coll = _FakeAtomicCollection()
    svc = MongoCollectionService(
        "otp_verification_tokens",
        database={"otp_verification_tokens": fake_coll},  # type: ignore[arg-type]
    )

    doc = await svc.find_one_and_update(
        {"jti": "jti_1", "used_at": None},
        {"$set": {"used_at": "2026-12-14T00:00:00Z"}},
        projection={"_id": 0, "jti": 1, "used_at": 1},
        sort=[("created_at", -1)],
        upsert=True,
        return_document=ReturnDocument.BEFORE,
    )
    assert doc is not None and doc["jti"] == "jti_1"
    assert calls[-1]["projection"] == {"_id": 0, "jti": 1, "used_at": 1}
    assert calls[-1]["sort"] == [("created_at", -1)]
    assert calls[-1]["upsert"] is True
    assert calls[-1]["return_document"] == ReturnDocument.BEFORE

    fake_coll.return_doc = None
    missed = await svc.find_one_and_update(
        {"jti": "jti_1", "used_at": None},
        {"$set": {"used_at": "2026-12-14T00:00:00Z"}},
    )
    assert missed is None

    fake_coll.fail_next = DuplicateKeyError("dup")
    with pytest.raises(database.DatabaseDuplicateKeyError):
        await svc.find_one_and_update({"jti": "jti_1"}, {"$set": {"jti": "dup"}})

    fake_coll.fail_next = PyMongoError("io error")
    with pytest.raises(database.DatabaseOperationError):
        await svc.find_one_and_update({"jti": "jti_1"}, {"$set": {"jti": "err"}})


# --- C. IDENTITY INDEX PREPARATION TESTS ---


def test_identity_index_definitions_unique_and_ttl_rules():
    defs = indexes.get_identity_index_definitions()
    assert set(defs.keys()) == {"users", "email_otps", "otp_verification_tokens"}

    # users: unique firebase_uid & unique email with partialFilterExpression, NO TTL indexes
    users_docs = [idx.document for idx in defs["users"]]
    uid_idx = next(
        d for d in users_docs if list(d["key"].items()) == [("firebase_uid", 1)]
    )
    assert uid_idx.get("unique") is True
    assert uid_idx.get("partialFilterExpression") == {
        "firebase_uid": {"$type": "string", "$gt": ""}
    }

    email_idx = next(d for d in users_docs if list(d["key"].items()) == [("email", 1)])
    assert email_idx.get("unique") is True
    assert email_idx.get("partialFilterExpression") == {"email": {"$type": "string"}}

    assert all("expireAfterSeconds" not in d for d in users_docs)

    # email_otps: unique email + TTL on expires_at
    otp_docs = [idx.document for idx in defs["email_otps"]]
    assert any(
        list(d["key"].items()) == [("email", 1)] and d.get("unique") is True
        for d in otp_docs
    )
    assert any(
        list(d["key"].items()) == [("expires_at", 1)] and d.get("expireAfterSeconds") == 0
        for d in otp_docs
    )

    # otp_verification_tokens: unique jti + TTL on expires_at
    tok_docs = [idx.document for idx in defs["otp_verification_tokens"]]
    assert any(
        list(d["key"].items()) == [("jti", 1)] and d.get("unique") is True
        for d in tok_docs
    )
    assert any(
        list(d["key"].items()) == [("expires_at", 1)] and d.get("expireAfterSeconds") == 0
        for d in tok_docs
    )


@pytest.mark.anyio
async def test_ensure_identity_indexes_explicit_initialization():
    recorded: dict[str, list[str]] = {}

    class _FakeIndexCollection:
        def __init__(self, name: str):
            self.name = name

        async def create_indexes(self, index_models):
            names = [m.document["name"] for m in index_models]
            recorded[self.name] = names
            return names

    fake_db = {
        "users": _FakeIndexCollection("users"),
        "email_otps": _FakeIndexCollection("email_otps"),
        "otp_verification_tokens": _FakeIndexCollection("otp_verification_tokens"),
    }

    result = await indexes.ensure_identity_indexes(database=fake_db)  # type: ignore[arg-type]
    assert result == recorded
    assert "uniq_users_firebase_uid" in result["users"]
    assert "uniq_users_email" in result["users"]
    assert "ttl_email_otps_expires_at" in result["email_otps"]
    assert "ttl_otp_tokens_expires_at" in result["otp_verification_tokens"]
