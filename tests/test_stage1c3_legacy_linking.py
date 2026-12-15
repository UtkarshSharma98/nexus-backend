"""Focused tests for Phase 1C.3: Legacy Account Linking, Single-Use OTP Tokens, and Email Verification."""

import asyncio
import copy
from datetime import datetime, timedelta, timezone
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
from firebase_admin import auth as firebase_auth
import jwt
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import main  # noqa: E402
from app.core import config, indexes, security  # noqa: E402
from app.services.identity_service import (  # noqa: E402
    FirebaseIdentity,
    IdentityConflictError,
    IdentityInvalidRoleError,
    IdentityService,
    IdentitySuspendedError,
    OTPVerificationTokenAlreadyUsedError,
)


def _matches_filter(doc: dict[str, Any], flt: dict[str, Any]) -> bool:
    for key, expected in flt.items():
        if key == "$or":
            if not any(_matches_filter(doc, clause) for clause in expected):
                return False
            continue
        if isinstance(expected, dict):
            if "$exists" in expected:
                exists = key in doc
                if exists != bool(expected["$exists"]):
                    return False
                continue
        if doc.get(key) != expected:
            return False
    return True


class _AsyncCursor:
    def __init__(self, docs: list[dict[str, Any]]):
        self._docs = docs
        self._limit: int | None = None

    def limit(self, n: int):
        self._limit = n
        return self

    async def to_list(self, length: int | None = None):
        max_len = self._limit if self._limit is not None else length
        if max_len is None or max_len <= 0:
            return [copy.deepcopy(d) for d in self._docs]
        return [copy.deepcopy(d) for d in self._docs[:max_len]]


class _FullUsersCollection:
    def __init__(self):
        self.docs: list[dict[str, Any]] = []

    async def find_one(self, filter_query: dict[str, Any], projection: dict[str, Any] | None = None):
        for doc in self.docs:
            if _matches_filter(doc, filter_query):
                return copy.deepcopy(doc)
        return None

    def find(self, filter_query: dict[str, Any] | None = None, projection: dict[str, Any] | None = None):
        matched = [
            d for d in self.docs if _matches_filter(d, filter_query or {})
        ]
        return _AsyncCursor(matched)

    async def update_one(
        self,
        filter_query: dict[str, Any],
        update_doc: dict[str, Any],
        upsert: bool = False,
    ):
        for doc in self.docs:
            if _matches_filter(doc, filter_query):
                return SimpleNamespace(matched_count=1, modified_count=0, upserted_id=None)
        if not upsert:
            return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=None)
        new_doc = copy.deepcopy(update_doc.get("$setOnInsert", {}))
        new_doc.setdefault("_id", f"mongo_{len(self.docs) + 1}")
        self.docs.append(new_doc)
        return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=new_doc["_id"])

    async def find_one_and_update(
        self,
        filter_query: dict[str, Any],
        update_doc: dict[str, Any],
        *,
        projection: dict[str, Any] | None = None,
        sort: list[tuple[str, int]] | None = None,
        upsert: bool = False,
        return_document: ReturnDocument = ReturnDocument.AFTER,
    ) -> dict[str, Any] | None:
        for idx, doc in enumerate(self.docs):
            if _matches_filter(doc, filter_query):
                updated = copy.deepcopy(doc)
                for k, v in update_doc.get("$set", {}).items():
                    updated[k] = v
                new_uid = updated.get("firebase_uid")
                if isinstance(new_uid, str) and new_uid > "":
                    for other_idx, other in enumerate(self.docs):
                        if other_idx != idx and other.get("firebase_uid") == new_uid:
                            raise DuplicateKeyError("E11000 uniq_users_firebase_uid")
                self.docs[idx] = updated
                return copy.deepcopy(updated if return_document == ReturnDocument.AFTER else doc)
        return None


class _OtpTokensCollection:
    def __init__(self):
        self.docs: list[dict[str, Any]] = []

    async def insert_one(self, document: dict[str, Any]):
        for existing in self.docs:
            if existing.get("jti") == document.get("jti"):
                raise DuplicateKeyError("E11000 uniq_otp_tokens_jti")
        stored = copy.deepcopy(document)
        stored.setdefault("_id", f"tok_{len(self.docs) + 1}")
        self.docs.append(stored)
        return SimpleNamespace(inserted_id=stored["_id"])


@pytest.fixture
def link_env(monkeypatch):
    users_coll = _FullUsersCollection()
    tokens_coll = _OtpTokensCollection()
    fake_db = {"users": users_coll, "otp_verification_tokens": tokens_coll}
    service = IdentityService(database=fake_db)  # type: ignore[arg-type]
    main.app.dependency_overrides[security.get_identity_service] = lambda: service
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("OTP_HMAC_SECRET", "test_phase1c3_otp_hmac_secret_32bytes")
    config.reload_settings()
    yield users_coll, tokens_coll, service
    main.app.dependency_overrides.clear()


def _mock_firebase(
    monkeypatch,
    *,
    uid: str = "fb_link_1",
    email: str = "legacy@uv.edu",
    email_verified: bool = False,
    update_recorder: list[dict[str, Any]] | None = None,
    update_exc: Exception | None = None,
):
    monkeypatch.setattr(
        firebase_auth,
        "verify_id_token",
        lambda token, check_revoked=True: {
            "uid": uid,
            "email": email,
            "email_verified": email_verified,
            "name": "Token Display Name",
        },
    )

    def _fake_update_user(target_uid: str, **kwargs):
        if update_recorder is not None:
            update_recorder.append({"uid": target_uid, **kwargs})
        if update_exc is not None:
            raise update_exc
        return SimpleNamespace(uid=target_uid, **kwargs)

    monkeypatch.setattr(firebase_auth, "update_user", _fake_update_user)


# --- A. JWT HARDENING TESTS ---


def test_otp_jwt_has_unique_jti_and_strict_validation():
    secret = "test_phase1c3_otp_hmac_secret_32bytes"
    tok1 = security.create_email_verification_token("Student@UV.EDU", secret)
    tok2 = security.create_email_verification_token("Student@UV.EDU", secret)
    assert tok1 and tok2 and tok1 != tok2

    claims1 = security.decode_email_verification_token(tok1, secret)
    claims2 = security.decode_email_verification_token(tok2, secret)
    assert claims1.email == "student@uv.edu"
    assert claims1.purpose == "email_verified"
    assert claims1.jti != claims2.jti
    assert len(claims1.jti) >= 20

    # Expired token rejected
    now = datetime.now(timezone.utc)
    expired = jwt.encode(
        {
            "sub": "student@uv.edu",
            "purpose": "email_verified",
            "jti": "jti_exp_1",
            "iat": int((now - timedelta(minutes=20)).timestamp()),
            "exp": int((now - timedelta(minutes=1)).timestamp()),
        },
        secret,
        algorithm="HS256",
    )
    with pytest.raises(security.OTPVerificationTokenError):
        security.decode_email_verification_token(expired, secret)

    # Tampered token rejected
    with pytest.raises(security.OTPVerificationTokenError):
        security.decode_email_verification_token(tok1 + "tamper", secret)

    # Missing jti rejected
    no_jti = jwt.encode(
        {
            "sub": "student@uv.edu",
            "purpose": "email_verified",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=5)).timestamp()),
        },
        secret,
        algorithm="HS256",
    )
    with pytest.raises(security.OTPVerificationTokenError):
        security.decode_email_verification_token(no_jti, secret)

    # Wrong purpose rejected
    wrong_purpose = jwt.encode(
        {
            "sub": "student@uv.edu",
            "purpose": "password_reset",
            "jti": "jti_wrong_purpose",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=5)).timestamp()),
        },
        secret,
        algorithm="HS256",
    )
    with pytest.raises(security.OTPVerificationTokenError):
        security.decode_email_verification_token(wrong_purpose, secret)

    # Invalid email rejected
    bad_email = jwt.encode(
        {
            "sub": "not-an-email",
            "purpose": "email_verified",
            "jti": "jti_bad_email",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=5)).timestamp()),
        },
        secret,
        algorithm="HS256",
    )
    with pytest.raises(security.OTPVerificationTokenError):
        security.decode_email_verification_token(bad_email, secret)


# --- B. ATOMIC SINGLE-USE TOKEN CONSUMPTION TESTS ---


@pytest.mark.anyio
async def test_single_use_token_consumption_and_concurrent_replay(link_env):
    _, tokens_coll, service = link_env
    secret = config.get_settings().effective_otp_hmac_secret
    token = security.create_email_verification_token("student@uv.edu", secret)
    assert token
    claims = security.decode_email_verification_token(token, secret)
    identity = FirebaseIdentity(uid="fb_1", email="student@uv.edu", email_verified=False)

    results = await asyncio.gather(
        service.consume_email_verification_token(
            jti=claims.jti,
            purpose=claims.purpose,
            token_email=claims.email,
            expires_at=claims.expires_at,
            firebase_identity=identity,
        ),
        service.consume_email_verification_token(
            jti=claims.jti,
            purpose=claims.purpose,
            token_email=claims.email,
            expires_at=claims.expires_at,
            firebase_identity=identity,
        ),
        return_exceptions=True,
    )
    successes = [r for r in results if r is None]
    failures = [r for r in results if isinstance(r, OTPVerificationTokenAlreadyUsedError)]
    assert len(successes) == 1
    assert len(failures) == 1
    assert len(tokens_coll.docs) == 1


def test_token_cannot_be_reused_across_endpoints(link_env, monkeypatch):
    users_coll, tokens_coll, _ = link_env
    users_coll.docs.append(
        {
            "_id": "legacy_cross",
            "email": "cross@uv.edu",
            "firebase_uid": None,
            "role": "student",
            "status": "active",
        }
    )
    secret = config.get_settings().effective_otp_hmac_secret
    token = security.create_email_verification_token("cross@uv.edu", secret)
    _mock_firebase(monkeypatch, uid="fb_cross", email="cross@uv.edu", email_verified=False)

    client = TestClient(main.app)
    r1 = client.post(
        "/api/auth/link-legacy",
        headers={"Authorization": "Bearer fb_tok"},
        json={"verification_token": token},
    )
    assert r1.status_code == 200
    assert len(tokens_coll.docs) == 1

    # Same token reused on standalone /api/auth/verify-email must be rejected (409)
    r2 = client.post(
        "/api/auth/verify-email",
        headers={"Authorization": "Bearer fb_tok"},
        json={"verification_token": token},
    )
    assert r2.status_code == 409
    assert r2.json()["detail"]["code"] == "OTP_TOKEN_ALREADY_USED"


# --- C. LEGACY ACCOUNT LINKING TESTS ---


@pytest.mark.parametrize("role", ["student", "moderator", "admin"])
def test_legacy_linking_preserves_role_profile_onboarding_and_created_at(
    link_env, monkeypatch, role
):
    users_coll, tokens_coll, _ = link_env
    created_ts = datetime(2026, 9, 15, 12, 0, tzinfo=timezone.utc)
    onboarded_ts = datetime(2026, 9, 16, 9, 30, tzinfo=timezone.utc)
    users_coll.docs.append(
        {
            "_id": f"legacy_{role}",
            "email": f"{role}@uv.edu",
            "firebase_uid": "" if role == "student" else None,
            "role": role,
            "status": "active",
            "display_name": "Preserved Name",
            "full_name": "Dr. Kavita Rao",
            "semester": 4,
            "university": "NIPER",
            "college": "NIPER Mohali",
            "learning_goal": "career",
            "onboarding_completed": True,
            "onboarding_completed_at": onboarded_ts,
            "legacy_points": 500,
            "created_at": created_ts,
        }
    )

    fb_updates: list[dict[str, Any]] = []
    _mock_firebase(
        monkeypatch,
        uid=f"fb_{role}",
        email=f"  {role.upper()}@UV.EDU ",
        email_verified=False,
        update_recorder=fb_updates,
    )
    secret = config.get_settings().effective_otp_hmac_secret
    token = security.create_email_verification_token(f"{role}@uv.edu", secret)

    client = TestClient(main.app)
    resp = client.post(
        "/api/auth/link-legacy",
        headers={"Authorization": "Bearer valid_tok"},
        json={"verification_token": token},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["linked"] is True
    u = body["user"]
    assert u["firebase_uid"] == f"fb_{role}"
    assert u["role"] == role
    assert u["status"] == "active"
    assert u["display_name"] == "Preserved Name"
    assert u["full_name"] == "Dr. Kavita Rao"
    assert u["semester"] == 4
    assert u["university"] == "NIPER"
    assert u["college"] == "NIPER Mohali"
    assert u["learning_goal"] == "career"
    assert u["onboarding_completed"] is True
    assert u["email_verified"] is True

    stored = users_coll.docs[0]
    assert stored["created_at"] == created_ts
    assert stored["onboarding_completed_at"] == onboarded_ts
    assert stored["legacy_points"] == 500
    assert fb_updates == [{"uid": f"fb_{role}", "email_verified": True}]
    assert len(tokens_coll.docs) == 1

    # Subsequent /api/auth/sync succeeds with created=False
    sync_resp = client.post(
        "/api/auth/sync",
        headers={"Authorization": "Bearer valid_tok"},
    )
    assert sync_resp.status_code == 200
    assert sync_resp.json()["created"] is False


def test_legacy_linking_rejects_missing_and_duplicate_email_records(link_env, monkeypatch):
    users_coll, tokens_coll, _ = link_env
    _mock_firebase(monkeypatch, uid="fb_missing", email="missing@uv.edu")
    secret = config.get_settings().effective_otp_hmac_secret
    tok_missing = security.create_email_verification_token("missing@uv.edu", secret)

    client = TestClient(main.app)
    r_missing = client.post(
        "/api/auth/link-legacy",
        headers={"Authorization": "Bearer tok"},
        json={"verification_token": tok_missing},
    )
    assert r_missing.status_code == 404
    assert r_missing.json()["detail"]["code"] == "LEGACY_ACCOUNT_NOT_FOUND"
    assert len(tokens_coll.docs) == 0

    # Duplicate unlinked email records fail closed (409)
    users_coll.docs.extend(
        [
            {"_id": "dup_1", "email": "dup@uv.edu", "role": "student", "status": "active"},
            {"_id": "dup_2", "email": "dup@uv.edu", "role": "student", "status": "active"},
        ]
    )
    _mock_firebase(monkeypatch, uid="fb_dup", email="dup@uv.edu")
    tok_dup = security.create_email_verification_token("dup@uv.edu", secret)
    r_dup = client.post(
        "/api/auth/link-legacy",
        headers={"Authorization": "Bearer tok"},
        json={"verification_token": tok_dup},
    )
    assert r_dup.status_code == 409
    assert r_dup.json()["detail"]["code"] == "IDENTITY_CONFLICT"


def test_legacy_linking_rejects_uid_and_email_conflicts(link_env, monkeypatch):
    users_coll, tokens_coll, _ = link_env
    users_coll.docs.extend(
        [
            {
                "_id": "u_existing_uid",
                "firebase_uid": "fb_taken",
                "email": "other@uv.edu",
                "role": "student",
                "status": "active",
            },
            {
                "_id": "u_legacy",
                "email": "target@uv.edu",
                "firebase_uid": None,
                "role": "student",
                "status": "active",
            },
            {
                "_id": "u_owned_email",
                "email": "owned@uv.edu",
                "firebase_uid": "fb_real_owner",
                "role": "student",
                "status": "active",
            },
        ]
    )
    secret = config.get_settings().effective_otp_hmac_secret
    client = TestClient(main.app)

    # UID already maps to another MongoDB user -> 409
    _mock_firebase(monkeypatch, uid="fb_taken", email="target@uv.edu")
    t1 = security.create_email_verification_token("target@uv.edu", secret)
    r1 = client.post(
        "/api/auth/link-legacy",
        headers={"Authorization": "Bearer tok"},
        json={"verification_token": t1},
    )
    assert r1.status_code == 409
    assert r1.json()["detail"]["code"] == "IDENTITY_CONFLICT"

    # Email already owned by another non-empty Firebase UID -> 409
    _mock_firebase(monkeypatch, uid="fb_new_intruder", email="owned@uv.edu")
    t2 = security.create_email_verification_token("owned@uv.edu", secret)
    r2 = client.post(
        "/api/auth/link-legacy",
        headers={"Authorization": "Bearer tok"},
        json={"verification_token": t2},
    )
    assert r2.status_code == 409
    assert r2.json()["detail"]["code"] == "IDENTITY_CONFLICT"
    assert len(tokens_coll.docs) == 0


@pytest.mark.parametrize(
    ("doc_patch", "expected_code"),
    [
        ({"status": "suspended", "role": "student"}, "ACCOUNT_SUSPENDED"),
        ({"status": "active", "role": None}, "MANUAL_RECONCILIATION_REQUIRED"),
        ({"status": "active", "role": "superadmin"}, "MANUAL_RECONCILIATION_REQUIRED"),
    ],
)
def test_legacy_linking_rejects_suspended_or_invalid_role_without_defaulting(
    link_env, monkeypatch, doc_patch, expected_code
):
    users_coll, tokens_coll, _ = link_env
    doc = {"_id": "bad_leg", "email": "bad@uv.edu", "firebase_uid": None, **doc_patch}
    users_coll.docs.append(doc)
    snapshot = copy.deepcopy(users_coll.docs)

    _mock_firebase(monkeypatch, uid="fb_bad", email="bad@uv.edu")
    secret = config.get_settings().effective_otp_hmac_secret
    token = security.create_email_verification_token("bad@uv.edu", secret)

    client = TestClient(main.app)
    resp = client.post(
        "/api/auth/link-legacy",
        headers={"Authorization": "Bearer tok"},
        json={"verification_token": token},
    )
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == expected_code
    assert users_coll.docs == snapshot
    assert len(tokens_coll.docs) == 0


@pytest.mark.anyio
async def test_concurrent_different_otp_tokens_link_legacy_only_once(link_env):
    users_coll, _, service = link_env
    users_coll.docs.append(
        {
            "_id": "legacy_race",
            "email": "race@uv.edu",
            "firebase_uid": None,
            "role": "student",
            "status": "active",
        }
    )
    secret = config.get_settings().effective_otp_hmac_secret
    tok_a = security.create_email_verification_token("race@uv.edu", secret)
    tok_b = security.create_email_verification_token("race@uv.edu", secret)
    assert tok_a and tok_b
    claims_a = security.decode_email_verification_token(tok_a, secret)
    claims_b = security.decode_email_verification_token(tok_b, secret)

    results = await asyncio.gather(
        service.link_legacy_account(
            firebase_identity=FirebaseIdentity(uid="fb_racer_a", email="race@uv.edu"),
            jti=claims_a.jti,
            purpose=claims_a.purpose,
            token_email=claims_a.email,
            expires_at=claims_a.expires_at,
        ),
        service.link_legacy_account(
            firebase_identity=FirebaseIdentity(uid="fb_racer_b", email="race@uv.edu"),
            jti=claims_b.jti,
            purpose=claims_b.purpose,
            token_email=claims_b.email,
            expires_at=claims_b.expires_at,
        ),
        return_exceptions=True,
    )
    linked = [r for r in results if not isinstance(r, Exception)]
    conflicts = [r for r in results if isinstance(r, IdentityConflictError)]
    assert len(linked) == 1
    assert len(conflicts) == 1
    assert users_coll.docs[0]["firebase_uid"] == linked[0].firebase_uid


def test_firebase_failure_during_legacy_link_keeps_link_and_consumed_token(
    link_env, monkeypatch
):
    users_coll, tokens_coll, _ = link_env
    users_coll.docs.append(
        {
            "_id": "leg_fb_fail",
            "email": "fbfail@uv.edu",
            "firebase_uid": None,
            "role": "student",
            "status": "active",
        }
    )
    _mock_firebase(
        monkeypatch,
        uid="fb_fail_user",
        email="fbfail@uv.edu",
        email_verified=False,
        update_exc=RuntimeError("Firebase Admin internal outage"),
    )
    secret = config.get_settings().effective_otp_hmac_secret
    token = security.create_email_verification_token("fbfail@uv.edu", secret)

    client = TestClient(main.app)
    resp = client.post(
        "/api/auth/link-legacy",
        headers={"Authorization": "Bearer tok"},
        json={"verification_token": token},
    )
    assert resp.status_code == 502
    assert resp.json()["detail"]["code"] == "FIREBASE_EMAIL_VERIFICATION_FAILED"
    assert "outage" not in resp.text.lower()
    # Link and consumed token are preserved; user must request a fresh OTP
    assert users_coll.docs[0]["firebase_uid"] == "fb_fail_user"
    assert len(tokens_coll.docs) == 1

    # Reusing the same token on /api/auth/verify-email fails closed
    _mock_firebase(
        monkeypatch,
        uid="fb_fail_user",
        email="fbfail@uv.edu",
        email_verified=False,
    )
    retry_old_token = client.post(
        "/api/auth/verify-email",
        headers={"Authorization": "Bearer tok"},
        json={"verification_token": token},
    )
    assert retry_old_token.status_code == 409
    assert retry_old_token.json()["detail"]["code"] == "OTP_TOKEN_ALREADY_USED"

    # Fresh OTP token succeeds on standalone /api/auth/verify-email
    fresh_token = security.create_email_verification_token("fbfail@uv.edu", secret)
    retry_fresh = client.post(
        "/api/auth/verify-email",
        headers={"Authorization": "Bearer tok"},
        json={"verification_token": fresh_token},
    )
    assert retry_fresh.status_code == 200
    assert retry_fresh.json()["verified"] is True


# --- D. STANDALONE EMAIL VERIFICATION BRIDGE TESTS ---


def test_standalone_verify_email_flow_and_rejections(link_env, monkeypatch):
    users_coll, tokens_coll, _ = link_env
    users_coll.docs.append(
        {
            "_id": "u_standalone",
            "firebase_uid": "fb_standalone",
            "email": "student@uv.edu",
            "role": "student",
            "status": "active",
            "email_verified": False,
        }
    )
    secret = config.get_settings().effective_otp_hmac_secret
    client = TestClient(main.app)

    # Wrong email rejected (401)
    _mock_firebase(monkeypatch, uid="fb_standalone", email="student@uv.edu")
    wrong_email_tok = security.create_email_verification_token("other@uv.edu", secret)
    r_wrong = client.post(
        "/api/auth/verify-email",
        headers={"Authorization": "Bearer tok"},
        json={"verification_token": wrong_email_tok},
    )
    assert r_wrong.status_code == 401
    assert r_wrong.json()["detail"]["code"] == "EMAIL_OWNERSHIP_MISMATCH"
    assert len(tokens_coll.docs) == 0

    # Valid email verifies through Firebase Admin
    fb_updates: list[dict[str, Any]] = []
    _mock_firebase(
        monkeypatch,
        uid="fb_standalone",
        email="student@uv.edu",
        update_recorder=fb_updates,
    )
    valid_tok = security.create_email_verification_token("student@uv.edu", secret)
    r_ok = client.post(
        "/api/auth/verify-email",
        headers={"Authorization": "Bearer tok"},
        json={"verification_token": valid_tok},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["verified"] is True
    assert fb_updates == [{"uid": "fb_standalone", "email_verified": True}]

    # Replay rejected (409)
    r_replay = client.post(
        "/api/auth/verify-email",
        headers={"Authorization": "Bearer tok"},
        json={"verification_token": valid_tok},
    )
    assert r_replay.status_code == 409
    assert r_replay.json()["detail"]["code"] == "OTP_TOKEN_ALREADY_USED"

    # Firebase Admin failure on fresh token keeps token consumed and returns sanitized 502
    _mock_firebase(
        monkeypatch,
        uid="fb_standalone",
        email="student@uv.edu",
        update_exc=RuntimeError("secret service-account error"),
    )
    tok_fail = security.create_email_verification_token("student@uv.edu", secret)
    r_fb_fail = client.post(
        "/api/auth/verify-email",
        headers={"Authorization": "Bearer tok"},
        json={"verification_token": tok_fail},
    )
    assert r_fb_fail.status_code == 502
    assert r_fb_fail.json()["detail"]["code"] == "FIREBASE_EMAIL_VERIFICATION_FAILED"
    assert "service-account" not in r_fb_fail.text.lower()
    assert len(tokens_coll.docs) == 2  # tok_fail was consumed before Firebase call

    # Suspended account rejected (403)
    users_coll.docs[0]["status"] = "suspended"
    tok_susp = security.create_email_verification_token("student@uv.edu", secret)
    r_susp = client.post(
        "/api/auth/verify-email",
        headers={"Authorization": "Bearer tok"},
        json={"verification_token": tok_susp},
    )
    assert r_susp.status_code == 403


# --- E. INDEX DEFINITION TESTS (CODE-ONLY, NO LIVE ATLAS) ---


def test_uniq_users_firebase_uid_excludes_empty_string_and_preserves_index_properties():
    defs = indexes.get_identity_index_definitions()
    uid_idx = next(
        idx.document
        for idx in defs["users"]
        if list(idx.document["key"].items()) == [("firebase_uid", 1)]
    )
    assert uid_idx["name"] == "uniq_users_firebase_uid"
    assert uid_idx["unique"] is True
    pfe = uid_idx["partialFilterExpression"]
    assert pfe == {"firebase_uid": {"$type": "string", "$gt": ""}}

    def _matches_partial_filter(doc: dict[str, Any]) -> bool:
        val = doc.get("firebase_uid")
        return isinstance(val, str) and val > ""

    assert _matches_partial_filter({}) is False
    assert _matches_partial_filter({"firebase_uid": None}) is False
    assert _matches_partial_filter({"firebase_uid": ""}) is False
    assert _matches_partial_filter({"firebase_uid": "fb_real_uid"}) is True
