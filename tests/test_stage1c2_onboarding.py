"""Focused tests for Phase 1C.2: B.Pharm Academic Onboarding API, Persistence, and Guard."""

import copy
from datetime import datetime, timedelta, timezone
import sys
from pathlib import Path
from typing import Any

from fastapi import Depends
from fastapi.testclient import TestClient
from firebase_admin import auth as firebase_auth
from pymongo import ReturnDocument
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import main  # noqa: E402
from app.core import config, security  # noqa: E402
from app.services.identity_service import AuthenticatedUser, IdentityService  # noqa: E402
from tests.test_stage1b_identity import _InMemoryUsersCollection  # noqa: E402


class _OnboardingUsersCollection(_InMemoryUsersCollection):
    """Extends in-memory users collection with find_one_and_update for onboarding tests."""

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
        self.last_update_ops.append(copy.deepcopy(update_doc))
        for idx, doc in enumerate(self.docs):
            if all(doc.get(k) == v for k, v in filter_query.items()):
                before = copy.deepcopy(doc)
                updated = copy.deepcopy(doc)
                for k, v in update_doc.get("$set", {}).items():
                    updated[k] = v
                updated = self._truncate_bson_datetimes(updated)
                self.docs[idx] = updated
                if return_document == ReturnDocument.BEFORE:
                    return before
                return copy.deepcopy(updated)
        return None


# Register a test-only route using require_completed_onboarding without modifying prod routes
@main.app.get("/api/_test/protected-study")
async def _test_protected_study_route(
    user: AuthenticatedUser = Depends(security.require_completed_onboarding),
):
    return {"ok": True, "firebase_uid": user.firebase_uid, "semester": user.semester}


@pytest.fixture
def onboarding_env(monkeypatch):
    coll = _OnboardingUsersCollection()
    service = IdentityService(database={"users": coll})  # type: ignore[arg-type]
    main.app.dependency_overrides[security.get_identity_service] = lambda: service
    monkeypatch.setenv("APP_ENV", "development")
    config.reload_settings()
    yield coll, service
    main.app.dependency_overrides.clear()


def _mock_firebase_user(
    monkeypatch,
    *,
    uid: str = "fb_bpharm_1",
    email: str = "student@uv.edu",
    email_verified: bool = True,
    name: str = "Initial Name",
):
    monkeypatch.setattr(
        firebase_auth,
        "verify_id_token",
        lambda token, check_revoked=True: {
            "uid": uid,
            "email": email,
            "email_verified": email_verified,
            "name": name,
        },
    )


def _seed_synced_user(
    coll: _OnboardingUsersCollection,
    *,
    uid: str = "fb_bpharm_1",
    email: str = "student@uv.edu",
    role: str = "student",
    status: str = "active",
    email_verified: bool = True,
    created_at: datetime | None = None,
) -> dict[str, Any]:
    ts = created_at or datetime(2026, 12, 10, 8, 30, tzinfo=timezone.utc)
    doc = {
        "_id": f"mongo_{len(coll.docs) + 1}",
        "firebase_uid": uid,
        "email": email,
        "email_verified": email_verified,
        "display_name": "Initial Name",
        "photo_url": None,
        "role": role,
        "status": status,
        "full_name": None,
        "semester": None,
        "university": None,
        "college": None,
        "learning_goal": None,
        "onboarding_completed": False,
        "onboarding_completed_at": None,
        "created_at": ts,
        "updated_at": ts,
    }
    coll.docs.append(doc)
    return doc


def test_sync_and_me_return_null_academic_fields_before_onboarding(onboarding_env, monkeypatch):
    coll, _ = onboarding_env
    _mock_firebase_user(monkeypatch, uid="fb_new_1", email="newbie@uv.edu", email_verified=False)

    client = TestClient(main.app)
    sync_resp = client.post(
        "/api/auth/sync",
        headers={"Authorization": "Bearer valid_tok"},
    )
    assert sync_resp.status_code == 200
    sync_user = sync_resp.json()["user"]
    assert sync_user["onboarding_completed"] is False
    assert sync_user["onboarding_completed_at"] is None
    assert sync_user["full_name"] is None
    assert sync_user["semester"] is None
    assert sync_user["university"] is None
    assert sync_user["college"] is None
    assert sync_user["learning_goal"] is None

    me_resp = client.get("/api/me", headers={"Authorization": "Bearer valid_tok"})
    assert me_resp.status_code == 200
    assert me_resp.json()["onboarding_completed"] is False
    assert len(coll.docs) == 1


@pytest.mark.parametrize(
    ("university", "college", "expected_uni", "expected_col"),
    [
        ("  Gujarat Technological   University  ", None, "Gujarat Technological University", None),
        ("", "  L.M. College   of Pharmacy ", None, "L.M. College of Pharmacy"),
        ("  GTU  ", "  L.M. College of Pharmacy  ", "GTU", "L.M. College of Pharmacy"),
    ],
)
def test_valid_onboarding_university_and_college_variants_and_persistence(
    onboarding_env, monkeypatch, university, college, expected_uni, expected_col
):
    coll, _ = onboarding_env
    _mock_firebase_user(monkeypatch, uid="fb_u1", email="bpharm@uv.edu")
    _seed_synced_user(coll, uid="fb_u1", email="bpharm@uv.edu")

    client = TestClient(main.app)
    resp = client.put(
        "/api/me/onboarding",
        headers={"Authorization": "Bearer valid_tok"},
        json={
            "full_name": "   Aarav   Kumar   Sharma  ",
            "semester": 2,
            "university": university,
            "college": college,
            "learning_goal": "exam",
            "admission_academic_year": "2025-26",
        },
    )
    assert resp.status_code == 200
    user = resp.json()["user"]
    assert user["full_name"] == "Aarav Kumar Sharma"
    assert user["semester"] == 2
    assert user["university"] == expected_uni
    assert user["college"] == expected_col
    assert user["learning_goal"] == "exam"
    assert user["admission_academic_year"] == "2025-26"
    assert user["assigned_curriculum"] == "bpharm_2016_17"
    assert user["onboarding_completed"] is True
    assert user["onboarding_completed_at"] is not None

    # Verify persisted via GET /api/me
    me_resp = client.get("/api/me", headers={"Authorization": "Bearer valid_tok"})
    assert me_resp.status_code == 200
    me_user = me_resp.json()
    assert me_user["full_name"] == "Aarav Kumar Sharma"
    assert me_user["semester"] == 2
    assert me_user["onboarding_completed"] is True


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "   ",
        "A",
        "123456",
        "!!!---",
        "test",
        "N/A",
        "Unknown",
        "a1",
        "X" * 101,
    ],
)
def test_invalid_full_name_rejected(onboarding_env, monkeypatch, bad_name):
    coll, _ = onboarding_env
    _mock_firebase_user(monkeypatch, uid="fb_u1")
    _seed_synced_user(coll, uid="fb_u1")

    client = TestClient(main.app)
    resp = client.put(
        "/api/me/onboarding",
        headers={"Authorization": "Bearer valid_tok"},
        json={
            "full_name": bad_name,
            "semester": 1,
            "university": "GTU",
            "college": None,
            "learning_goal": "skills",
            "admission_academic_year": "2025-26",
        },
    )
    assert resp.status_code == 422
    assert coll.docs[0]["onboarding_completed"] is False


@pytest.mark.parametrize("bad_semester", [0, 5, -1, True, False, 2.5, "2", None])
def test_invalid_semester_rejected(onboarding_env, monkeypatch, bad_semester):
    coll, _ = onboarding_env
    _mock_firebase_user(monkeypatch, uid="fb_u1")
    _seed_synced_user(coll, uid="fb_u1")

    client = TestClient(main.app)
    resp = client.put(
        "/api/me/onboarding",
        headers={"Authorization": "Bearer valid_tok"},
        json={
            "full_name": "Priya Nair",
            "semester": bad_semester,
            "university": "MUHS",
            "college": None,
            "learning_goal": "career",
            "admission_academic_year": "2025-26",
        },
    )
    assert resp.status_code == 422
    assert coll.docs[0]["onboarding_completed"] is False


@pytest.mark.parametrize(
    ("university", "college"),
    [
        (None, None),
        ("", ""),
        ("   ", "   "),
        ("X", None),
        (None, "Y"),
    ],
)
def test_missing_or_short_institutions_rejected(onboarding_env, monkeypatch, university, college):
    coll, _ = onboarding_env
    _mock_firebase_user(monkeypatch, uid="fb_u1")
    _seed_synced_user(coll, uid="fb_u1")

    client = TestClient(main.app)
    resp = client.put(
        "/api/me/onboarding",
        headers={"Authorization": "Bearer valid_tok"},
        json={
            "full_name": "Priya Nair",
            "semester": 3,
            "university": university,
            "college": college,
            "learning_goal": "revision",
            "admission_academic_year": "2025-26",
        },
    )
    assert resp.status_code == 422
    assert coll.docs[0]["onboarding_completed"] is False


@pytest.mark.parametrize("bad_goal", ["", "other", "admin", "EXAM", 123])
def test_invalid_learning_goal_rejected(onboarding_env, monkeypatch, bad_goal):
    coll, _ = onboarding_env
    _mock_firebase_user(monkeypatch, uid="fb_u1")
    _seed_synced_user(coll, uid="fb_u1")

    client = TestClient(main.app)
    resp = client.put(
        "/api/me/onboarding",
        headers={"Authorization": "Bearer valid_tok"},
        json={
            "full_name": "Priya Nair",
            "semester": 4,
            "university": "MUHS",
            "college": None,
            "learning_goal": bad_goal,
            "admission_academic_year": "2025-26",
        },
    )
    assert resp.status_code == 422


@pytest.mark.parametrize(
    "extra_field",
    [
        {"role": "admin"},
        {"status": "active"},
        {"firebase_uid": "other_uid"},
        {"email_verified": True},
        {"onboarding_completed": True},
        {"onboarding_completed_at": "2020-01-01T00:00:00Z"},
        {"assigned_curriculum": "bpharm_2026_nep2020"},
        {"curriculum_assignment_source": "admin_override"},
    ],
)
def test_privileged_extra_fields_rejected(onboarding_env, monkeypatch, extra_field):
    coll, _ = onboarding_env
    _mock_firebase_user(monkeypatch, uid="fb_u1")
    _seed_synced_user(coll, uid="fb_u1")

    payload = {
        "full_name": "Priya Nair",
        "semester": 2,
        "university": "MUHS",
        "college": None,
        "learning_goal": "exam",
        "admission_academic_year": "2025-26",
        **extra_field,
    }
    client = TestClient(main.app)
    resp = client.put(
        "/api/me/onboarding",
        headers={"Authorization": "Bearer valid_tok"},
        json=payload,
    )
    assert resp.status_code == 422
    assert coll.docs[0]["role"] == "student"
    assert coll.docs[0]["onboarding_completed"] is False


def test_repeated_submission_preserves_role_status_created_and_initial_completed_at(
    onboarding_env, monkeypatch
):
    coll, _ = onboarding_env
    original_created = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)
    _mock_firebase_user(monkeypatch, uid="fb_mod", email="mod@uv.edu", email_verified=False)
    _seed_synced_user(
        coll,
        uid="fb_mod",
        email="mod@uv.edu",
        role="moderator",
        status="active",
        email_verified=False,
        created_at=original_created,
    )

    client = TestClient(main.app)
    first_resp = client.put(
        "/api/me/onboarding",
        headers={"Authorization": "Bearer valid_tok"},
        json={
            "full_name": "Meera Joshi",
            "semester": 1,
            "university": "RGUHS",
            "college": None,
            "learning_goal": "skills",
            "admission_academic_year": "2025-26",
        },
    )
    assert first_resp.status_code == 200
    first_completed_at = coll.docs[0]["onboarding_completed_at"]
    assert isinstance(first_completed_at, datetime)

    # Simulate an older completed timestamp to guarantee second submit does not reset it
    earlier = first_completed_at - timedelta(days=5)
    coll.docs[0]["onboarding_completed_at"] = earlier

    second_resp = client.put(
        "/api/me/onboarding",
        headers={"Authorization": "Bearer valid_tok"},
        json={
            "full_name": "Meera Joshi",
            "semester": 2,
            "university": "RGUHS",
            "college": "Al-Ameen College of Pharmacy",
            "learning_goal": "revision",
            "admission_academic_year": "2025-26",
        },
    )
    assert second_resp.status_code == 200
    doc = coll.docs[0]
    assert doc["role"] == "moderator"
    assert doc["status"] == "active"
    assert doc["email"] == "mod@uv.edu"
    assert doc["email_verified"] is False
    assert doc["created_at"] == original_created
    assert doc["onboarding_completed_at"] == earlier
    assert doc["semester"] == 2
    assert doc["learning_goal"] == "revision"


def test_onboarding_guard_rejects_incomplete_and_corrupt_records_and_accepts_complete(
    onboarding_env, monkeypatch
):
    coll, _ = onboarding_env
    _mock_firebase_user(monkeypatch, uid="fb_guard_1", email="guard@uv.edu")
    _seed_synced_user(coll, uid="fb_guard_1", email="guard@uv.edu")

    client = TestClient(main.app)
    # 1. Incomplete user is blocked with 403 ONBOARDING_REQUIRED
    blocked = client.get(
        "/api/_test/protected-study",
        headers={"Authorization": "Bearer valid_tok"},
    )
    assert blocked.status_code == 403
    assert blocked.json()["detail"]["code"] == "ONBOARDING_REQUIRED"

    # 2. Tampered DB doc with onboarding_completed=True but missing/invalid invariants still fails closed
    coll.docs[0]["onboarding_completed"] = True
    coll.docs[0]["semester"] = 99
    tampered = client.get(
        "/api/_test/protected-study",
        headers={"Authorization": "Bearer valid_tok"},
    )
    assert tampered.status_code == 403
    assert tampered.json()["detail"]["code"] == "ONBOARDING_REQUIRED"

    # 3. Reset flag and complete valid onboarding -> guard allows access
    coll.docs[0]["onboarding_completed"] = False
    coll.docs[0]["semester"] = None
    save_resp = client.put(
        "/api/me/onboarding",
        headers={"Authorization": "Bearer valid_tok"},
        json={
            "full_name": "Rohan Kulkarni",
            "semester": 3,
            "university": None,
            "college": "Bharati Vidyapeeth College of Pharmacy",
            "learning_goal": "exam",
            "admission_academic_year": "2025-26",
        },
    )
    assert save_resp.status_code == 200

    allowed = client.get(
        "/api/_test/protected-study",
        headers={"Authorization": "Bearer valid_tok"},
    )
    assert allowed.status_code == 200
    assert allowed.json() == {"ok": True, "firebase_uid": "fb_guard_1", "semester": 3}


@pytest.mark.parametrize(
    ("seed_kwargs", "expected_status"),
    [
        (None, 403),  # missing MongoDB user
        ({"status": "suspended", "role": "student"}, 403),
        ({"status": "active", "role": "superadmin"}, 403),
        ({"status": "active", "role": None}, 403),
    ],
)
def test_missing_suspended_or_invalid_role_rejected(
    onboarding_env, monkeypatch, seed_kwargs, expected_status
):
    coll, _ = onboarding_env
    _mock_firebase_user(monkeypatch, uid="fb_bad_acct")
    if seed_kwargs is not None:
        _seed_synced_user(coll, uid="fb_bad_acct", **seed_kwargs)

    client = TestClient(main.app)
    resp = client.put(
        "/api/me/onboarding",
        headers={"Authorization": "Bearer valid_tok"},
        json={
            "full_name": "Rohan Kulkarni",
            "semester": 1,
            "university": "GTU",
            "college": None,
            "learning_goal": "exam",
            "admission_academic_year": "2025-26",
        },
    )
    assert resp.status_code == expected_status


def test_invalid_firebase_token_rejected_with_401(onboarding_env, monkeypatch):
    def _reject(token, check_revoked=True):
        raise ValueError("invalid token")

    monkeypatch.setattr(firebase_auth, "verify_id_token", _reject)

    client = TestClient(main.app)
    resp = client.put(
        "/api/me/onboarding",
        headers={"Authorization": "Bearer bad_tok"},
        json={
            "full_name": "Rohan Kulkarni",
            "semester": 1,
            "university": "GTU",
            "college": None,
            "learning_goal": "exam",
            "admission_academic_year": "2025-26",
        },
    )
    assert resp.status_code == 401
