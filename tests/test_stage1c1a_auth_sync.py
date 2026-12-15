"""Focused tests for Stage 1C.1A: POST /api/auth/sync account synchronization."""

import copy
import sys
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from firebase_admin import auth as firebase_auth
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import main  # noqa: E402
from app.core import config, database, security  # noqa: E402
from app.services.identity_service import IdentityService  # noqa: E402
from tests.test_stage1b_identity import _InMemoryUsersCollection  # noqa: E402


@pytest.fixture
def sync_env(monkeypatch):
    coll = _InMemoryUsersCollection()
    service = IdentityService(database={"users": coll})  # type: ignore[arg-type]
    main.app.dependency_overrides[security.get_identity_service] = lambda: service
    monkeypatch.setenv("APP_ENV", "development")
    config.reload_settings()
    yield coll, service
    main.app.dependency_overrides.clear()


def test_first_sync_creates_single_student_and_ignores_client_spoof_body(sync_env, monkeypatch):
    coll, _ = sync_env
    monkeypatch.setattr(
        firebase_auth,
        "verify_id_token",
        lambda token, check_revoked=True: {
            "uid": "fb_sync_1",
            "email": "  BPharm.Student@UV.EDU ",
            "email_verified": True,
            "name": "Kabir Mehta",
            "admin": True,
            "role": "admin",
        },
    )

    client = TestClient(main.app)
    resp1 = client.post(
        "/api/auth/sync",
        headers={"Authorization": "Bearer valid_tok"},
        json={
            "uid": "spoofed_uid",
            "email": "spoof@evil.com",
            "role": "admin",
            "status": "active",
            "email_verified": True,
        },
    )
    assert resp1.status_code == 200
    body1 = resp1.json()
    assert body1["created"] is True
    assert body1["user"]["firebase_uid"] == "fb_sync_1"
    assert body1["user"]["email"] == "bpharm.student@uv.edu"
    assert body1["user"]["role"] == "student"  # Firebase & body admin claims ignored
    assert body1["user"]["status"] == "active"
    assert body1["user"]["email_verified"] is True
    assert len(coll.docs) == 1

    # Repeated synchronization does not create duplicates
    resp2 = client.post("/api/auth/sync", headers={"Authorization": "Bearer valid_tok"})
    assert resp2.status_code == 200
    body2 = resp2.json()
    assert body2["created"] is False
    assert body2["user"]["id"] == body1["user"]["id"]
    assert len(coll.docs) == 1


@pytest.mark.parametrize("existing_role", ["admin", "moderator"])
def test_sync_preserves_existing_privileged_roles_and_profile_fields(
    sync_env, monkeypatch, existing_role
):
    coll, _ = sync_env
    coll.docs.append(
        {
            "_id": "mongo_priv_1",
            "firebase_uid": "fb_priv_1",
            "email": "staff@uv.edu",
            "display_name": "Original Staff Name",
            "role": existing_role,
            "status": "active",
            "email_verified": True,
            "internal_audit_tag": "keep_untouched",
        }
    )

    monkeypatch.setattr(
        firebase_auth,
        "verify_id_token",
        lambda token, check_revoked=True: {
            "uid": "fb_priv_1",
            "email": "STAFF@uv.edu",
            "email_verified": True,
            "name": "Changed Token Name",
        },
    )

    client = TestClient(main.app)
    resp = client.post("/api/auth/sync", headers={"Authorization": "Bearer valid_tok"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["created"] is False
    assert body["user"]["role"] == existing_role
    assert body["user"]["display_name"] == "Original Staff Name"
    assert "internal_audit_tag" not in body["user"]
    assert coll.docs[0]["internal_audit_tag"] == "keep_untouched"


@pytest.mark.parametrize("legacy_uid", [None, "", "   "])
def test_sync_unlinked_legacy_email_collision_returns_409_without_merging(
    sync_env, monkeypatch, legacy_uid
):
    coll, _ = sync_env
    legacy_doc: dict[str, Any] = {
        "_id": "legacy_1",
        "email": "legacy@uv.edu",
        "role": "student",
        "status": "active",
        "display_name": "Legacy Learner",
    }
    if legacy_uid is not None:
        legacy_doc["firebase_uid"] = legacy_uid
    coll.docs.append(legacy_doc)
    snapshot = copy.deepcopy(coll.docs)

    monkeypatch.setattr(
        firebase_auth,
        "verify_id_token",
        lambda token, check_revoked=True: {
            "uid": "fb_new_claiming_legacy",
            "email": "LEGACY@uv.edu",
            "email_verified": True,
        },
    )

    client = TestClient(main.app)
    resp = client.post("/api/auth/sync", headers={"Authorization": "Bearer valid_tok"})
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "LEGACY_LINKING_REQUIRED"
    assert coll.docs == snapshot


def test_sync_different_uid_and_email_conflicts_return_409(sync_env, monkeypatch):
    coll, _ = sync_env
    coll.docs.append(
        {
            "_id": "u_owner",
            "firebase_uid": "fb_owner",
            "email": "owner@uv.edu",
            "role": "student",
            "status": "active",
        }
    )
    snapshot = copy.deepcopy(coll.docs)
    client = TestClient(main.app)

    # Different Firebase UID owning same email -> 409 IDENTITY_CONFLICT
    monkeypatch.setattr(
        firebase_auth,
        "verify_id_token",
        lambda token, check_revoked=True: {
            "uid": "fb_intruder",
            "email": "OWNER@uv.edu",
            "email_verified": True,
        },
    )
    resp1 = client.post("/api/auth/sync", headers={"Authorization": "Bearer tok1"})
    assert resp1.status_code == 409
    assert resp1.json()["detail"]["code"] == "IDENTITY_CONFLICT"

    # Same Firebase UID presenting different email -> 409 IDENTITY_CONFLICT
    monkeypatch.setattr(
        firebase_auth,
        "verify_id_token",
        lambda token, check_revoked=True: {
            "uid": "fb_owner",
            "email": "other@uv.edu",
            "email_verified": True,
        },
    )
    resp2 = client.post("/api/auth/sync", headers={"Authorization": "Bearer tok2"})
    assert resp2.status_code == 409
    assert resp2.json()["detail"]["code"] == "IDENTITY_CONFLICT"
    assert coll.docs == snapshot


@pytest.mark.parametrize(
    "bad_user",
    [
        {"firebase_uid": "fb_bad", "email": "b@uv.edu", "role": "student", "status": "suspended"},
        {"firebase_uid": "fb_bad", "email": "b@uv.edu", "role": "student", "status": "disabled"},
        {"firebase_uid": "fb_bad", "email": "b@uv.edu", "status": "active"},
        {"firebase_uid": "fb_bad", "email": "b@uv.edu", "role": "superadmin", "status": "active"},
    ],
)
def test_sync_suspended_or_invalid_role_accounts_fail_closed(sync_env, monkeypatch, bad_user):
    coll, _ = sync_env
    doc = {"_id": "u_bad", **bad_user}
    coll.docs.append(doc)
    snapshot = copy.deepcopy(coll.docs)

    monkeypatch.setattr(
        firebase_auth,
        "verify_id_token",
        lambda token, check_revoked=True: {
            "uid": "fb_bad",
            "email": "b@uv.edu",
            "email_verified": True,
            "admin": True,
        },
    )

    client = TestClient(main.app)
    resp = client.post("/api/auth/sync", headers={"Authorization": "Bearer tok"})
    assert resp.status_code == 403
    assert coll.docs == snapshot


def test_sync_unverified_email_succeeds_without_gaining_verified_status(sync_env, monkeypatch):
    monkeypatch.setattr(
        firebase_auth,
        "verify_id_token",
        lambda token, check_revoked=True: {
            "uid": "fb_unverified",
            "email": "unverified@uv.edu",
            "email_verified": False,
            "name": "New Learner",
        },
    )

    client = TestClient(main.app)
    sync_resp = client.post("/api/auth/sync", headers={"Authorization": "Bearer tok"})
    assert sync_resp.status_code == 200
    sync_body = sync_resp.json()
    assert sync_body["created"] is True
    assert sync_body["user"]["email_verified"] is False
    assert sync_body["user"]["role"] == "student"

    me_resp = client.get("/api/me", headers={"Authorization": "Bearer tok"})
    assert me_resp.status_code == 200
    assert me_resp.json()["email_verified"] is False


def test_sync_rejects_invalid_token_401_and_handles_db_unavailable_503(monkeypatch):
    monkeypatch.setattr(
        firebase_auth,
        "verify_id_token",
        lambda token, check_revoked=True: (_ for _ in ()).throw(
            firebase_auth.ExpiredIdTokenError("expired", cause=None)
        ),
    )
    client = TestClient(main.app)
    resp_401 = client.post("/api/auth/sync", headers={"Authorization": "Bearer expired_tok"})
    assert resp_401.status_code == 401

    # Valid token, DB unavailable -> 503 without leaking connection strings
    monkeypatch.setattr(
        firebase_auth,
        "verify_id_token",
        lambda token, check_revoked=True: {
            "uid": "fb_db_down",
            "email": "x@uv.edu",
            "email_verified": True,
        },
    )

    class _DownService:
        async def provision_first_login_user(self, identity):
            raise database.DatabaseUnavailableError("cluster unreachable")

    main.app.dependency_overrides[security.get_identity_service] = lambda: _DownService()
    try:
        resp_503 = client.post("/api/auth/sync", headers={"Authorization": "Bearer valid_tok"})
        assert resp_503.status_code == 503
        assert "mongodb+srv://" not in resp_503.text
    finally:
        main.app.dependency_overrides.clear()
