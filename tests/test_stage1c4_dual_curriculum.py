"""Focused tests for Phase 1C.4: Dual-Curriculum Architecture, Overrides, and Content Versioning."""

import copy
from datetime import datetime, timezone
import sys
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from firebase_admin import auth as firebase_auth
from pymongo import ReturnDocument
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import main  # noqa: E402
from app.core import config, security  # noqa: E402
from app.services.curriculum_service import (  # noqa: E402
    CurriculumService,
    LEGACY_CURRICULUM_ID,
    NEP2020_CURRICULUM_ID,
    VersionedCurriculumNode,
    assign_default_curriculum_by_start_year,
    is_content_verified_for_student,
    parse_admission_academic_year,
)
from app.services.identity_service import IdentityService  # noqa: E402
from tests.test_stage1b_identity import _InMemoryUsersCollection  # noqa: E402


class _MockInsertResult:
    def __init__(self, inserted_id: Any) -> None:
        self.inserted_id = inserted_id


class _InMemoryCursor:
    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self._docs = docs
        self._skip = 0
        self._limit: int | None = None

    def sort(self, sort_spec: list[tuple[str, int]]) -> "_InMemoryCursor":
        for field, direction in reversed(sort_spec):
            reverse = direction < 0
            self._docs.sort(
                key=lambda d: (
                    d.get(field) is None,
                    d.get(field) if d.get(field) is not None else "",
                ),
                reverse=reverse,
            )
        return self

    def skip(self, count: int) -> "_InMemoryCursor":
        self._skip = count
        return self

    def limit(self, count: int) -> "_InMemoryCursor":
        self._limit = count
        return self

    async def to_list(self, length: int | None = None) -> list[dict[str, Any]]:
        sliced = self._docs[self._skip :]
        max_len = self._limit if self._limit is not None else length
        if max_len is not None and max_len > 0:
            sliced = sliced[:max_len]
        return [copy.deepcopy(d) for d in sliced]


class _CurriculumCollection(_InMemoryUsersCollection):
    """Extends in-memory users collection with find() cursor + find_one_and_update()."""

    async def insert_one(self, document: dict[str, Any]) -> _MockInsertResult:
        copy_doc = copy.deepcopy(document)
        copy_doc.setdefault("_id", f"doc_{len(self.docs) + 1}")
        self.docs.append(copy_doc)
        return _MockInsertResult(copy_doc["_id"])

    def find(
        self, filter_query: dict[str, Any] | None = None, projection: dict[str, Any] | None = None
    ) -> _InMemoryCursor:
        fq = filter_query or {}
        matched = [
            copy.deepcopy(doc)
            for doc in self.docs
            if all(doc.get(k) == v for k, v in fq.items())
        ]
        return _InMemoryCursor(matched)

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


@pytest.fixture
def dual_curriculum_env(monkeypatch):
    users = _CurriculumCollection()
    overrides = _CurriculumCollection()
    audits = _CurriculumCollection()
    db = {
        "users": users,
        "curriculum_overrides": overrides,
        "curriculum_override_audits": audits,
    }
    identity_service = IdentityService(database=db)  # type: ignore[arg-type]
    curriculum_service = CurriculumService(database=db)  # type: ignore[arg-type]

    main.app.dependency_overrides[security.get_identity_service] = lambda: identity_service
    main.app.dependency_overrides[security.get_curriculum_service] = lambda: curriculum_service
    monkeypatch.setenv("APP_ENV", "development")
    config.reload_settings()
    yield users, overrides, audits, identity_service, curriculum_service
    main.app.dependency_overrides.clear()


def _mock_firebase(
    monkeypatch,
    *,
    uid: str = "fb_u1",
    email: str = "student@uv.edu",
    email_verified: bool = True,
    claims: dict[str, Any] | None = None,
):
    payload: dict[str, Any] = {
        "uid": uid,
        "email": email,
        "email_verified": email_verified,
        "name": "Student",
    }
    if claims:
        payload.update(claims)
    monkeypatch.setattr(
        firebase_auth,
        "verify_id_token",
        lambda token, check_revoked=True: dict(payload),
    )


def _seed_user(
    coll: _CurriculumCollection,
    *,
    uid: str,
    email: str,
    role: str = "student",
    status: str = "active",
    full_name: str | None = None,
    semester: int | None = None,
    university: str | None = None,
    college: str | None = None,
    learning_goal: str | None = None,
    onboarding_completed: bool = False,
    admission_academic_year: str | None = None,
    assigned_curriculum: str | None = None,
    curriculum_assignment_source: str | None = None,
) -> dict[str, Any]:
    ts = datetime(2026, 12, 10, 8, 30, tzinfo=timezone.utc)
    doc = {
        "_id": f"mongo_{len(coll.docs) + 1}",
        "firebase_uid": uid,
        "email": email,
        "email_verified": True,
        "display_name": "Student",
        "photo_url": None,
        "role": role,
        "status": status,
        "full_name": full_name,
        "semester": semester,
        "university": university,
        "college": college,
        "learning_goal": learning_goal,
        "admission_academic_year": admission_academic_year,
        "assigned_curriculum": assigned_curriculum,
        "curriculum_assignment_source": curriculum_assignment_source,
        "curriculum_assigned_at": ts if assigned_curriculum else None,
        "curriculum_override_id": None,
        "onboarding_completed": onboarding_completed,
        "onboarding_completed_at": ts if onboarding_completed else None,
        "created_at": ts,
        "updated_at": ts,
    }
    coll.docs.append(doc)
    return doc


@pytest.mark.parametrize(
    ("raw_input", "expected_ay", "expected_year", "expected_track"),
    [
        ("2024-25", "2024-25", 2024, LEGACY_CURRICULUM_ID),
        ("AY 2025–26", "2025-26", 2025, LEGACY_CURRICULUM_ID),
        ("2025-2026", "2025-26", 2025, LEGACY_CURRICULUM_ID),
        ("2026-27", "2026-27", 2026, NEP2020_CURRICULUM_ID),
        ("AY 2027-28", "2027-28", 2027, NEP2020_CURRICULUM_ID),
    ],
)
def test_parse_admission_year_and_official_cutoff(
    raw_input, expected_ay, expected_year, expected_track
):
    canonical, start_year = parse_admission_academic_year(raw_input)
    assert canonical == expected_ay
    assert start_year == expected_year
    assert assign_default_curriculum_by_start_year(start_year) == expected_track


@pytest.mark.parametrize("bad_input", ["", "2025", "2025-27", "2010-11", "2099-00", "next year", 2025])
def test_parse_admission_year_rejects_invalid_formats(bad_input):
    with pytest.raises(ValueError):
        parse_admission_academic_year(bad_input)


@pytest.mark.parametrize(
    ("semester", "admission_ay", "expected_track"),
    [
        (1, "2025-26", LEGACY_CURRICULUM_ID),
        (4, "2025-26", LEGACY_CURRICULUM_ID),
        (1, "2026-27", NEP2020_CURRICULUM_ID),
        (3, "2026-27", NEP2020_CURRICULUM_ID),
    ],
)
def test_onboarding_assigns_curriculum_by_admission_year_not_semester(
    dual_curriculum_env, monkeypatch, semester, admission_ay, expected_track
):
    users, _, _, _, _ = dual_curriculum_env
    _mock_firebase(monkeypatch, uid="fb_stu", email="stu@uv.edu")
    _seed_user(users, uid="fb_stu", email="stu@uv.edu")

    client = TestClient(main.app)
    resp = client.put(
        "/api/me/onboarding",
        headers={"Authorization": "Bearer tok"},
        json={
            "full_name": "Kavya Deshmukh",
            "semester": semester,
            "university": "ICFAI University",
            "college": None,
            "learning_goal": "exam",
            "admission_academic_year": admission_ay,
        },
    )
    assert resp.status_code == 200
    user = resp.json()["user"]
    assert user["admission_academic_year"] == admission_ay
    assert user["assigned_curriculum"] == expected_track
    assert user["curriculum_assignment_source"] == "official_ay_cutoff"
    assert user["curriculum_override_id"] is None

    curr_resp = client.get("/api/curriculum/my", headers={"Authorization": "Bearer tok"})
    assert curr_resp.status_code == 200
    curr = curr_resp.json()
    assert curr["assigned"] is True
    assert curr["curriculum"]["curriculum_id"] == expected_track
    assert [s["semester"] for s in curr["semesters"]] == [1, 2, 3, 4]
    assert all(s["curriculum_id"] == expected_track for s in curr["semesters"])


def test_missing_admission_year_rejected_on_onboarding_and_safe_on_legacy_profile(
    dual_curriculum_env, monkeypatch
):
    users, _, _, _, _ = dual_curriculum_env
    _mock_firebase(monkeypatch, uid="fb_pre1c4", email="existing@uv.edu")
    # Existing onboarded user prior to Phase 1C.4 with missing admission_academic_year
    _seed_user(
        users,
        uid="fb_pre1c4",
        email="existing@uv.edu",
        full_name="Existing Learner",
        semester=2,
        university="ICFAI University",
        learning_goal="exam",
        onboarding_completed=True,
        admission_academic_year=None,
        assigned_curriculum=None,
    )

    client = TestClient(main.app)

    # Profile stays onboarded safely without guessing a curriculum track
    me_resp = client.get("/api/me", headers={"Authorization": "Bearer tok"})
    assert me_resp.status_code == 200
    assert me_resp.json()["onboarding_completed"] is True
    assert me_resp.json()["assigned_curriculum"] is None

    # /api/curriculum/my reports missing_admission_year instead of guessing
    curr_resp = client.get("/api/curriculum/my", headers={"Authorization": "Bearer tok"})
    assert curr_resp.status_code == 200
    assert curr_resp.json()["assigned"] is False
    assert curr_resp.json()["curriculum"] is None
    assert curr_resp.json()["reason"] == "missing_admission_year"

    # Omitting admission_academic_year on PUT /api/me/onboarding returns 422
    bad_onb = client.put(
        "/api/me/onboarding",
        headers={"Authorization": "Bearer tok"},
        json={
            "full_name": "Existing Learner",
            "semester": 2,
            "university": "ICFAI University",
            "college": None,
            "learning_goal": "exam",
        },
    )
    assert bad_onb.status_code == 422

    # Saving via PUT /api/me/admission-year resolves authoritative curriculum
    ay_resp = client.put(
        "/api/me/admission-year",
        headers={"Authorization": "Bearer tok"},
        json={"admission_academic_year": "2026-27"},
    )
    assert ay_resp.status_code == 200
    assert ay_resp.json()["user"]["assigned_curriculum"] == NEP2020_CURRICULUM_ID
    assert ay_resp.json()["user"]["curriculum_assignment_source"] == "official_ay_cutoff"


@pytest.mark.parametrize(
    "spoof_field",
    [
        {"assigned_curriculum": NEP2020_CURRICULUM_ID},
        {"curriculum_assignment_source": "institution_override"},
        {"curriculum_override_id": "ov_fake"},
    ],
)
def test_student_cannot_manipulate_assigned_curriculum_in_payload(
    dual_curriculum_env, monkeypatch, spoof_field
):
    users, _, _, _, _ = dual_curriculum_env
    _mock_firebase(monkeypatch, uid="fb_stu", email="stu@uv.edu")
    _seed_user(users, uid="fb_stu", email="stu@uv.edu")

    client = TestClient(main.app)
    resp = client.put(
        "/api/me/onboarding",
        headers={"Authorization": "Bearer tok"},
        json={
            "full_name": "Spoof Attempt",
            "semester": 1,
            "university": "GTU",
            "college": None,
            "learning_goal": "exam",
            "admission_academic_year": "2025-26",
            **spoof_field,
        },
    )
    assert resp.status_code == 422


@pytest.mark.parametrize(
    ("mongo_role", "firebase_claims"),
    [
        ("student", None),
        ("student", {"admin": True, "role": "admin"}),
        ("moderator", {"admin": True, "role": "admin"}),
    ],
)
def test_non_admin_and_firebase_claim_admin_blocked_from_override_endpoints(
    dual_curriculum_env, monkeypatch, mongo_role, firebase_claims
):
    users, overrides, audits, _, _ = dual_curriculum_env
    _mock_firebase(
        monkeypatch,
        uid="fb_non_admin",
        email="mod@uv.edu",
        claims=firebase_claims,
    )
    _seed_user(users, uid="fb_non_admin", email="mod@uv.edu", role=mongo_role)

    client = TestClient(main.app)
    override_body = {
        "institution_name": "Example University",
        "institution_type": "university",
        "from_academic_year": "2025-26",
        "to_academic_year": "2025-26",
        "assigned_curriculum": NEP2020_CURRICULUM_ID,
        "reason": "Approved early transition notice",
        "approval_reference": "REG-2026-01",
    }

    create_resp = client.post(
        "/api/admin/curriculum-overrides",
        headers={"Authorization": "Bearer tok"},
        json=override_body,
    )
    assert create_resp.status_code == 403
    assert create_resp.json()["detail"]["code"] == "ADMIN_REQUIRED"

    list_resp = client.get(
        "/api/admin/curriculum-overrides",
        headers={"Authorization": "Bearer tok"},
    )
    assert list_resp.status_code == 403

    patch_resp = client.patch(
        "/api/admin/curriculum-overrides/ov_123",
        headers={"Authorization": "Bearer tok"},
        json={"active": False, "reason": "Unauthorized disable", "approval_reference": "NA-1"},
    )
    assert patch_resp.status_code == 403
    assert len(overrides.docs) == 0
    assert len(audits.docs) == 0


def test_admin_override_lifecycle_audit_trail_and_assignment_precedence(
    dual_curriculum_env, monkeypatch
):
    users, overrides, audits, _, _ = dual_curriculum_env
    _seed_user(users, uid="fb_admin", email="admin@uv.edu", role="admin")
    _seed_user(users, uid="fb_uni_stu", email="stu1@uv.edu", role="student")

    client = TestClient(main.app)

    # 1. Admin creates institution-specific override for Approved Pharmacy College for AY 2025-26
    _mock_firebase(monkeypatch, uid="fb_admin", email="admin@uv.edu")
    create_resp = client.post(
        "/api/admin/curriculum-overrides",
        headers={"Authorization": "Bearer admin_tok"},
        json={
            "institution_name": "  Approved   Pharmacy   University ",
            "institution_type": "university",
            "from_academic_year": "2025-26",
            "to_academic_year": "2025-26",
            "assigned_curriculum": NEP2020_CURRICULUM_ID,
            "reason": "Verified Academic Council resolution #44",
            "approval_reference": "AC-RES-2025-44",
        },
    )
    assert create_resp.status_code == 201
    created_ov = create_resp.json()
    override_id = created_ov["override_id"]
    assert created_ov["normalized_institution_name"] == "approved pharmacy university"
    assert created_ov["assigned_curriculum"] == NEP2020_CURRICULUM_ID
    assert created_ov["created_by_uid"] == "fb_admin"
    assert len(overrides.docs) == 1
    assert len(audits.docs) == 1
    assert audits.docs[0]["action"] == "override_created"
    assert audits.docs[0]["approval_reference"] == "AC-RES-2025-44"

    # 2. Student at that university admitted in AY 2025-26 receives override track
    _mock_firebase(monkeypatch, uid="fb_uni_stu", email="stu1@uv.edu")
    stu_resp = client.put(
        "/api/me/onboarding",
        headers={"Authorization": "Bearer stu_tok"},
        json={
            "full_name": "Ananya Verma",
            "semester": 1,
            "university": "Approved Pharmacy University",
            "college": None,
            "learning_goal": "exam",
            "admission_academic_year": "2025-26",
        },
    )
    assert stu_resp.status_code == 200
    stu_user = stu_resp.json()["user"]
    assert stu_user["assigned_curriculum"] == NEP2020_CURRICULUM_ID
    assert stu_user["curriculum_assignment_source"] == "institution_override"
    assert stu_user["curriculum_override_id"] == override_id

    # 3. Admin deactivates the override -> immutable audit entry recorded & student falls back to official cutoff
    _mock_firebase(monkeypatch, uid="fb_admin", email="admin@uv.edu")
    patch_resp = client.patch(
        f"/api/admin/curriculum-overrides/{override_id}",
        headers={"Authorization": "Bearer admin_tok"},
        json={
            "active": False,
            "reason": "Notification superseded by circular #90",
            "approval_reference": "CIR-2026-90",
        },
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["active"] is False

    list_resp = client.get(
        "/api/admin/curriculum-overrides",
        headers={"Authorization": "Bearer admin_tok"},
    )
    assert list_resp.status_code == 200
    assert len(list_resp.json()["audits"]) == 2
    assert list_resp.json()["audits"][0]["action"] == "override_deactivated"

    # Re-evaluating student admission year now uses official AY 2025-26 cutoff
    _mock_firebase(monkeypatch, uid="fb_uni_stu", email="stu1@uv.edu")
    recheck = client.put(
        "/api/me/admission-year",
        headers={"Authorization": "Bearer stu_tok"},
        json={"admission_academic_year": "2025-26"},
    )
    assert recheck.status_code == 200
    assert recheck.json()["user"]["assigned_curriculum"] == LEGACY_CURRICULUM_ID
    assert recheck.json()["user"]["curriculum_assignment_source"] == "official_ay_cutoff"
    assert recheck.json()["user"]["curriculum_override_id"] is None


def test_unreviewed_and_cross_track_content_fails_closed():
    now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)

    draft_node = VersionedCurriculumNode(
        curriculum_id=LEGACY_CURRICULUM_ID,
        source="PCI",
        provenance="Draft syllabus ingest",
        academic_year_applicability="Admissions up to AY 2025-26",
        content_version="1.1.0",
        review_status="draft",
        reviewer="Dr. Reviewer",
        last_reviewed_at=now,
    )
    assert is_content_verified_for_student(draft_node, LEGACY_CURRICULUM_ID) is False

    missing_reviewer_node = VersionedCurriculumNode(
        curriculum_id=LEGACY_CURRICULUM_ID,
        source="PCI",
        provenance="Unverified",
        academic_year_applicability="Admissions up to AY 2025-26",
        content_version="1.1.0",
        review_status="approved",
        reviewer=None,
        approved_by=None,
        last_reviewed_at=now,
    )
    assert is_content_verified_for_student(missing_reviewer_node, LEGACY_CURRICULUM_ID) is False

    approved_nep_node = VersionedCurriculumNode(
        curriculum_id=NEP2020_CURRICULUM_ID,
        source="PCI NEP 2020",
        provenance="Official circular",
        academic_year_applicability="Admissions from AY 2026-27 onward",
        content_version="2.0.0",
        review_status="published",
        reviewer="Faculty Board",
        approved_by="Academic Lead",
        last_reviewed_at=now,
    )
    # Valid for its own track
    assert is_content_verified_for_student(approved_nep_node, NEP2020_CURRICULUM_ID) is True
    # Must fail closed for the legacy track
    assert is_content_verified_for_student(approved_nep_node, LEGACY_CURRICULUM_ID) is False
