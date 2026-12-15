"""Focused tests for Stage 1B: Firebase Identity Verification & MongoDB Identity Sync."""

import asyncio
import copy
from datetime import datetime, timezone
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
from firebase_admin import auth as firebase_auth
from pymongo.errors import DuplicateKeyError
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import main  # noqa: E402
from app.core import config, security  # noqa: E402
from app.services.identity_service import (  # noqa: E402
    FirebaseIdentity,
    IdentityConflictError,
    IdentityInvalidRoleError,
    IdentityNotFoundError,
    IdentityService,
    IdentitySuspendedError,
)


class _InMemoryUsersCollection:
    """In-memory MongoDB users collection simulating BSON ms dates and unique constraints."""

    def __init__(self, simulate_upsert_race: bool = False):
        self.docs: list[dict[str, Any]] = []
        self.simulate_upsert_race = simulate_upsert_race
        self._race_gate_hit = False
        self.last_update_ops: list[dict[str, Any]] = []

    @staticmethod
    def _truncate_bson_datetimes(doc: dict[str, Any]) -> dict[str, Any]:
        out = copy.deepcopy(doc)
        for k, v in out.items():
            if isinstance(v, datetime):
                out[k] = v.replace(microsecond=(v.microsecond // 1000) * 1000)
        return out

    async def find_one(self, filter_query: dict[str, Any], projection: dict[str, Any] | None = None):
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in filter_query.items()):
                return copy.deepcopy(doc)
        return None

    async def update_one(
        self,
        filter_query: dict[str, Any],
        update_doc: dict[str, Any],
        upsert: bool = False,
    ):
        self.last_update_ops.append(copy.deepcopy(update_doc))

        if self.simulate_upsert_race:
            await asyncio.sleep(0)

        for doc in self.docs:
            if all(doc.get(k) == v for k, v in filter_query.items()):
                if self.simulate_upsert_race and not self._race_gate_hit:
                    self._race_gate_hit = True
                    raise DuplicateKeyError("E11000 duplicate key error on uniq_users_firebase_uid")
                return SimpleNamespace(matched_count=1, modified_count=0, upserted_id=None)

        if not upsert:
            return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=None)

        new_doc = self._truncate_bson_datetimes(update_doc.get("$setOnInsert", {}))
        new_doc.setdefault("_id", f"mongo_{len(self.docs) + 1}")

        for existing in self.docs:
            if existing.get("firebase_uid") == new_doc.get("firebase_uid"):
                raise DuplicateKeyError("E11000 duplicate key error on uniq_users_firebase_uid")
            if new_doc.get("email") and existing.get("email") == new_doc.get("email"):
                raise DuplicateKeyError("E11000 duplicate key error on uniq_users_email")

        self.docs.append(new_doc)
        return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=new_doc["_id"])


@pytest.fixture
def identity_env(monkeypatch):
    coll = _InMemoryUsersCollection()
    fake_db = {"users": coll}
    service = IdentityService(database=fake_db)  # type: ignore[arg-type]
    main.app.dependency_overrides[security.get_identity_service] = lambda: service
    monkeypatch.setenv("APP_ENV", "development")
    config.reload_settings()
    yield coll, service
    main.app.dependency_overrides.clear()


# --- 1 & 2. FIREBASE IDENTITY VERIFICATION (NO MONGODB USER REQUIRED) ---


@pytest.mark.anyio
async def test_verify_firebase_identity_valid_without_mongo_user(monkeypatch):
    captured = {}

    def fake_verify(token: str, check_revoked: bool = True):
        captured["token"] = token
        captured["check_revoked"] = check_revoked
        return {
            "uid": "fb_new_user_1",
            "email": "  New.Student@UV.EDU ",
            "email_verified": True,
            "name": "Aarav Sharma",
            "picture": "https://example.com/a.png",
            "admin": True,
            "role": "admin",
        }

    monkeypatch.setattr(firebase_auth, "verify_id_token", fake_verify)

    from fastapi.security import HTTPAuthorizationCredentials

    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials="valid_jwt_token")
    identity = await security.verify_firebase_identity(creds)

    assert captured == {"token": "valid_jwt_token", "check_revoked": True}
    assert identity.uid == "fb_new_user_1"
    assert identity.email == "new.student@uv.edu"
    assert identity.email_verified is True
    assert identity.display_name == "Aarav Sharma"
    assert not hasattr(identity, "role")
    assert not hasattr(identity, "admin")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("claim_present", "claim_value", "expected"),
    [
        (True, True, True),
        (True, False, False),
        (False, None, False),
        (True, None, False),
        (True, "true", False),
        (True, "false", False),
        (True, "1", False),
        (True, 1, False),
    ],
)
async def test_verify_firebase_identity_email_verified_strict_boolean(
    monkeypatch, claim_present, claim_value, expected
):
    payload: dict[str, Any] = {"uid": "fb_claim_check", "email": "check@uv.edu"}
    if claim_present:
        payload["email_verified"] = claim_value

    monkeypatch.setattr(
        firebase_auth,
        "verify_id_token",
        lambda token, check_revoked=True: payload,
    )

    from fastapi.security import HTTPAuthorizationCredentials

    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials="tok")
    identity = await security.verify_firebase_identity(creds)
    assert identity.email_verified is expected


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: Exception("Invalid ID token"),
        lambda: firebase_auth.ExpiredIdTokenError("Token expired", cause=None),
        lambda: firebase_auth.RevokedIdTokenError("Token revoked"),
    ],
)
def test_get_me_rejects_invalid_expired_revoked_tokens(identity_env, monkeypatch, exc_factory):
    def fake_verify(token: str, check_revoked: bool = True):
        raise exc_factory()

    monkeypatch.setattr(firebase_auth, "verify_id_token", fake_verify)

    client = TestClient(main.app)
    resp = client.get("/api/me", headers={"Authorization": "Bearer bad_token"})
    assert resp.status_code == 401
    assert "Bearer" in resp.headers.get("www-authenticate", "")


# --- 3, 4, 5, 6. MONGODB IDENTITY SERVICE & CONCURRENCY / CONFLICTS ---


@pytest.mark.anyio
async def test_first_time_user_creation_uses_set_on_insert_and_normalizes_email():
    coll = _InMemoryUsersCollection()
    service = IdentityService(database={"users": coll})  # type: ignore[arg-type]

    identity = FirebaseIdentity(
        uid="fb_001",
        email="  Priya.Verma@Pharma.EDU ",
        email_verified=True,
        display_name="  Priya Verma ",
    )
    doc, created = await service.provision_first_login_user(identity)

    assert created is True
    assert doc["firebase_uid"] == "fb_001"
    assert doc["email"] == "priya.verma@pharma.edu"
    assert doc["role"] == "student"
    assert doc["status"] == "active"
    assert "$setOnInsert" in coll.last_update_ops[0]
    assert "$set" not in coll.last_update_ops[0]


@pytest.mark.anyio
async def test_existing_user_and_missing_role_records_are_preserved():
    coll = _InMemoryUsersCollection()
    coll.docs.append(
        {
            "_id": "u_admin",
            "firebase_uid": "fb_admin",
            "email": "admin@uv.edu",
            "display_name": "Original Admin",
            "role": "admin",
            "status": "active",
            "custom_flag": "keep_me",
        }
    )
    coll.docs.append(
        {
            "_id": "u_corrupt",
            "firebase_uid": "fb_missing_role",
            "email": "broken@uv.edu",
            "status": "active",
            # role intentionally missing
        }
    )
    service = IdentityService(database={"users": coll})  # type: ignore[arg-type]

    doc, created = await service.provision_first_login_user(
        FirebaseIdentity(
            uid="fb_admin",
            email="ADMIN@uv.edu",
            display_name="Attempted Overwrite",
        )
    )
    assert created is False
    assert doc["role"] == "admin"
    assert doc["display_name"] == "Original Admin"
    assert doc["custom_flag"] == "keep_me"

    # Existing record with missing role MUST NOT receive a default student role
    corrupt_doc, corrupt_created = await service.provision_first_login_user(
        FirebaseIdentity(uid="fb_missing_role", email="broken@uv.edu")
    )
    assert corrupt_created is False
    assert "role" not in corrupt_doc
    with pytest.raises(IdentityInvalidRoleError):
        await service.resolve_authenticated_user(
            FirebaseIdentity(uid="fb_missing_role", email="broken@uv.edu")
        )


@pytest.mark.anyio
async def test_concurrent_first_login_succeeds_without_duplicate_records():
    coll = _InMemoryUsersCollection(simulate_upsert_race=True)
    service = IdentityService(database={"users": coll})  # type: ignore[arg-type]
    identity = FirebaseIdentity(
        uid="fb_concurrent",
        email="Concurrent@UV.edu",
        email_verified=True,
        display_name="Race Tester",
    )

    res_a, res_b = await asyncio.gather(
        service.provision_first_login_user(identity),
        service.provision_first_login_user(identity),
    )

    assert len(coll.docs) == 1
    assert res_a[0]["firebase_uid"] == "fb_concurrent"
    assert res_b[0]["firebase_uid"] == "fb_concurrent"
    assert {res_a[1], res_b[1]} == {True, False}


@pytest.mark.anyio
async def test_duplicate_uid_and_email_conflicts_fail_without_merging():
    coll = _InMemoryUsersCollection()
    coll.docs.append(
        {
            "_id": "u_existing",
            "firebase_uid": "fb_owner",
            "email": "owner@uv.edu",
            "role": "student",
            "status": "active",
        }
    )
    service = IdentityService(database={"users": coll})  # type: ignore[arg-type]

    # Different Firebase UID claiming an already-registered email -> conflict, no merge
    with pytest.raises(IdentityConflictError):
        await service.provision_first_login_user(
            FirebaseIdentity(uid="fb_other_uid", email="OWNER@uv.edu")
        )
    assert len(coll.docs) == 1
    assert coll.docs[0]["firebase_uid"] == "fb_owner"

    # Same Firebase UID presenting a different email -> conflict, no overwrite
    with pytest.raises(IdentityConflictError):
        await service.provision_first_login_user(
            FirebaseIdentity(uid="fb_owner", email="different@uv.edu")
        )
    assert coll.docs[0]["email"] == "owner@uv.edu"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("include_email", "bad_email"),
    [
        (False, None),
        (True, None),
        (True, ""),
        (True, "   "),
        (True, "not-an-email"),
        (True, "missing-tld@localhost"),
        (True, 12345),
        (True, ["owner@uv.edu"]),
    ],
)
async def test_incomplete_existing_uid_record_fails_closed_without_repair(
    include_email, bad_email
):
    coll = _InMemoryUsersCollection()
    existing_doc: dict[str, Any] = {
        "_id": "u_incomplete",
        "firebase_uid": "fb_incomplete",
        "role": "student",
        "status": "active",
        "display_name": "Preserve Me",
    }
    if include_email:
        existing_doc["email"] = bad_email
    coll.docs.append(existing_doc)
    snapshot_before = copy.deepcopy(coll.docs)

    service = IdentityService(database={"users": coll})  # type: ignore[arg-type]
    with pytest.raises(IdentityConflictError):
        await service.provision_first_login_user(
            FirebaseIdentity(
                uid="fb_incomplete",
                email="new.valid@uv.edu",
                display_name="Should Not Overwrite",
            )
        )

    # Record must remain completely untouched (manual reconciliation policy)
    assert coll.docs == snapshot_before


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("stored_present", "stored_value", "expected"),
    [
        (True, True, True),
        (True, False, False),
        (False, None, False),
        (True, None, False),
        (True, "true", False),
        (True, "false", False),
        (True, "1", False),
        (True, 1, False),
    ],
)
async def test_resolve_authenticated_user_stored_email_verified_strict_boolean(
    stored_present, stored_value, expected
):
    coll = _InMemoryUsersCollection()
    doc: dict[str, Any] = {
        "_id": "u_verify_check",
        "firebase_uid": "fb_verify_check",
        "email": "verify@uv.edu",
        "role": "student",
        "status": "active",
    }
    if stored_present:
        doc["email_verified"] = stored_value
    coll.docs.append(doc)

    service = IdentityService(database={"users": coll})  # type: ignore[arg-type]
    resolved = await service.resolve_authenticated_user(
        FirebaseIdentity(uid="fb_verify_check", email="verify@uv.edu")
    )
    assert resolved.email_verified is expected


# --- 7, 8, 9. AUTHENTICATED CURRENT-USER DEPENDENCY & GET /api/me ---


def test_get_me_returns_safe_profile_and_ignores_firebase_admin_claim(identity_env, monkeypatch):
    coll, _ = identity_env
    coll.docs.append(
        {
            "_id": "mongo_user_42",
            "firebase_uid": "fb_student_1",
            "email": "student@uv.edu",
            "display_name": "Riya Patel",
            "role": "student",
            "status": "active",
            "email_verified": True,
            "created_at": datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc),
            "internal_secret_note": "must_never_leak",
        }
    )

    # Firebase token carries forged/stale custom claims admin=True, role="admin"
    monkeypatch.setattr(
        firebase_auth,
        "verify_id_token",
        lambda token, check_revoked=True: {
            "uid": "fb_student_1",
            "email": "student@uv.edu",
            "email_verified": True,
            "admin": True,
            "role": "admin",
        },
    )

    client = TestClient(main.app)
    resp = client.get("/api/me", headers={"Authorization": "Bearer valid_tok"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["id"] == "mongo_user_42"
    assert body["firebase_uid"] == "fb_student_1"
    assert body["role"] == "student"  # Firebase admin claim did NOT override MongoDB role
    assert body["status"] == "active"
    assert "internal_secret_note" not in body


def test_get_me_rejects_missing_mongo_user(identity_env, monkeypatch):
    monkeypatch.setattr(
        firebase_auth,
        "verify_id_token",
        lambda token, check_revoked=True: {"uid": "fb_unprovisioned", "email": "x@uv.edu"},
    )
    client = TestClient(main.app)
    resp = client.get("/api/me", headers={"Authorization": "Bearer valid_tok"})
    assert resp.status_code == 403


@pytest.mark.parametrize("bad_status", ["suspended", "disabled", ""])
def test_get_me_rejects_suspended_or_disabled_user(identity_env, monkeypatch, bad_status):
    coll, _ = identity_env
    coll.docs.append(
        {
            "_id": "u_susp",
            "firebase_uid": "fb_susp",
            "email": "susp@uv.edu",
            "role": "student",
            "status": bad_status,
        }
    )
    monkeypatch.setattr(
        firebase_auth,
        "verify_id_token",
        lambda token, check_revoked=True: {"uid": "fb_susp", "email": "susp@uv.edu"},
    )
    client = TestClient(main.app)
    resp = client.get("/api/me", headers={"Authorization": "Bearer valid_tok"})
    assert resp.status_code == 403


@pytest.mark.parametrize("bad_role", [None, "", "superadmin", 123])
def test_get_me_fails_closed_on_missing_or_invalid_role(identity_env, monkeypatch, bad_role):
    coll, _ = identity_env
    doc = {
        "_id": "u_bad_role",
        "firebase_uid": "fb_bad_role",
        "email": "role@uv.edu",
        "status": "active",
    }
    if bad_role is not None:
        doc["role"] = bad_role
    coll.docs.append(doc)

    monkeypatch.setattr(
        firebase_auth,
        "verify_id_token",
        lambda token, check_revoked=True: {"uid": "fb_bad_role", "email": "role@uv.edu"},
    )
    client = TestClient(main.app)
    resp = client.get("/api/me", headers={"Authorization": "Bearer valid_tok"})
    assert resp.status_code == 403
