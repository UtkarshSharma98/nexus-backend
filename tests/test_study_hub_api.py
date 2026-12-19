"""Focused tests for Phase A-E Study Hub Student Curriculum & Progress APIs."""

from __future__ import annotations

import copy
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from firebase_admin import auth as firebase_auth
from pymongo import ReturnDocument

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import main  # noqa: E402
from app.core import config, security  # noqa: E402
from app.services.cms_service import CMSService  # noqa: E402
from app.services.curriculum_service import CurriculumService  # noqa: E402
from app.services.identity_service import IdentityService  # noqa: E402


from tests.test_stage1c4_dual_curriculum import _CurriculumCollection  # noqa: E402


class _MemoryCollection(_CurriculumCollection):
    """Extends the existing _CurriculumCollection test double with upsert=True support."""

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
        existing = await super().find_one_and_update(
            filter_query,
            update_doc,
            projection=projection,
            sort=sort,
            upsert=False,
            return_document=return_document,
        )
        if existing is not None or not upsert:
            return existing

        created: dict[str, Any] = {"_id": f"id_{len(self.docs) + 1}"}
        for k, v in update_doc.get("$setOnInsert", {}).items():
            created[k] = v
        for k, v in update_doc.get("$set", {}).items():
            created[k] = v
        created = self._truncate_bson_datetimes(created)
        self.docs.append(created)
        return None if return_document == ReturnDocument.BEFORE else copy.deepcopy(created)


def _mock_firebase(
    monkeypatch,
    *,
    uid: str = "stu_legacy_1",
    email: str = "student@uv.edu",
    email_verified: bool = True,
):
    payload = {
        "uid": uid,
        "email": email,
        "email_verified": email_verified,
        "name": "Student",
    }
    monkeypatch.setattr(
        firebase_auth,
        "verify_id_token",
        lambda token, check_revoked=True: dict(payload),
    )


def _seed_user(
    users: _MemoryCollection,
    *,
    uid: str,
    email: str,
    role: str = "student",
    admission_academic_year: str | None = "2024-25",
    assigned_curriculum: str | None = "bpharm_2016_17",
    assignment_source: str | None = "default_cutoff",
) -> None:
    now = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
    users.docs.append(
        {
            "_id": f"user_{len(users.docs) + 1}",
            "firebase_uid": uid,
            "email": email,
            "email_verified": True,
            "role": role,
            "status": "active",
            "full_name": "Test Learner",
            "semester": 1,
            "university": "PCI University",
            "college": "UV College of Pharmacy",
            "learning_goal": "Concept Mastery & University Exams",
            "admission_academic_year": admission_academic_year,
            "assigned_curriculum": assigned_curriculum,
            "curriculum_assignment_source": assignment_source,
            "onboarding_completed": bool(admission_academic_year and assigned_curriculum),
            "created_at": now,
            "updated_at": now,
        }
    )


def _seed_subject(
    subjects: _MemoryCollection,
    *,
    subject_id: str,
    curriculum_id: str,
    semester: int,
    code: str,
    name: str,
    slug: str,
    credits: float = 4.0,
    course_type: str = "Theory",
    archived: bool = False,
) -> None:
    now = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
    subjects.docs.append(
        {
            "subject_id": subject_id,
            "curriculum_id": curriculum_id,
            "semester": semester,
            "code": code,
            "name": name,
            "slug": slug,
            "description": f"Official syllabus for {name}",
            "order": len(subjects.docs) + 1,
            "course_type": course_type,
            "credits": credits,
            "teaching_hours": "3 hrs/wk",
            "practical_hours": None,
            "source_document": "PCI Syllabus PDF",
            "source_page": "12",
            "source_url": "https://www.pci.gov.in/en/course-wise-regulations/",
            "extraction_status": "extracted",
            "verification_status": "source_verified",
            "verification_notes": "INTERNAL_SUBJECT_VERIFICATION_NOTE_MUST_STAY_HIDDEN",
            "archived": archived,
            "created_by_uid": "admin_1",
            "updated_by_uid": "admin_1",
            "created_at": now,
            "updated_at": now,
        }
    )


def _seed_unit_topic_version(
    units: _MemoryCollection,
    topics: _MemoryCollection,
    versions: _MemoryCollection,
    *,
    curriculum_id: str,
    semester: int,
    subject_id: str,
    unit_id: str,
    unit_slug: str,
    unit_title: str,
    topic_id: str,
    topic_slug: str,
    topic_title: str,
    review_status: str = "published",
    archived: bool = False,
    with_notes: bool = True,
    is_official_syllabus: bool = True,
    verification_status: str = "source_verified",
    source_document: str | None = "PCI Syllabus PDF",
    source_page: str | None = "13",
) -> None:
    now = datetime(2026, 12, 10, 9, 5, tzinfo=timezone.utc)
    units.docs.append(
        {
            "unit_id": unit_id,
            "curriculum_id": curriculum_id,
            "semester": semester,
            "subject_id": subject_id,
            "slug": unit_slug,
            "order": 1,
            "title": unit_title,
            "summary": f"Summary of {unit_title}",
            "unit_number": "Unit I",
            "unit_hours": "10 hrs",
            "source_document": "PCI Syllabus PDF",
            "source_page": "13",
            "source_url": "https://www.pci.gov.in/en/course-wise-regulations/",
            "verification_notes": "INTERNAL_UNIT_VERIFICATION_NOTE_MUST_STAY_HIDDEN",
            "archived": archived,
            "created_by_uid": "admin_1",
            "updated_by_uid": "admin_1",
            "created_at": now,
            "updated_at": now,
        }
    )
    version_id = f"ver_{topic_id}"
    published_version_id = version_id if review_status == "published" else None
    topics.docs.append(
        {
            "topic_id": topic_id,
            "curriculum_id": curriculum_id,
            "semester": semester,
            "subject_id": subject_id,
            "unit_id": unit_id,
            "slug": topic_slug,
            "order": 1,
            "title": topic_title,
            "description": f"PCI unit outline for {topic_title}",
            "syllabus_topics": (
                [f"Core subtopic A of {topic_title}", f"Core subtopic B of {topic_title}"]
                if is_official_syllabus
                else []
            ),
            "is_official_syllabus": is_official_syllabus,
            "source_document": source_document,
            "source_page": source_page,
            "source_url": "https://www.pci.gov.in/en/course-wise-regulations/",
            "extraction_status": "extracted",
            "verification_status": verification_status,
            "verification_notes": "INTERNAL_TOPIC_VERIFICATION_NOTE_MUST_STAY_HIDDEN",
            "archived": archived,
            "current_version_id": version_id,
            "published_version_id": published_version_id,
            "current_review_status": review_status,
            "created_by_uid": "admin_1",
            "updated_by_uid": "admin_1",
            "created_at": now,
            "updated_at": now,
        }
    )
    versions.docs.append(
        {
            "version_id": version_id,
            "topic_id": topic_id,
            "curriculum_id": curriculum_id,
            "version_number": 1,
            "version_label": "1.0",
            "review_status": review_status,
            "approved_by_uid": "admin_2" if review_status == "published" else None,
            "reviewer_uid": "admin_2" if review_status in ("published", "rejected") else "internal_reviewer_secret",
            "review_comment": "INTERNAL_VERSION_COMMENT_MUST_STAY_HIDDEN",
            "change_summary": "INTERNAL_CHANGE_SUMMARY_MUST_STAY_HIDDEN",
            "reviewed_at": now if review_status == "published" else None,
            "published_at": now if review_status == "published" else None,
            "content": (
                {
                    "topic_introduction": (
                        f"Verified introduction for {topic_title}."
                        if review_status == "published"
                        else f"UNPUBLISHED_FACULTY_OR_AI_DRAFT_{topic_title}"
                    ),
                    "learning_objectives": ["Understand fundamental principles"],
                    "detailed_explanation": ["Detailed clinical explanation."],
                    "definitions": [],
                    "key_points": ["High-yield PCI exam point"],
                    "tables": [],
                    "diagrams": [],
                    "examples": [],
                    "exam_highlights": [],
                    "revision_summary": [],
                    "related_topic_ids": [],
                    "references": ["PCI Regulations"],
                    "ai_generated_notes": "UNPUBLISHED_AI_DRAFT_MUST_STAY_HIDDEN",
                }
                if with_notes
                else {}
            ),
            "created_at": now,
            "updated_at": now,
        }
    )


@pytest.fixture
def study_hub_env(monkeypatch):
    users = _MemoryCollection()
    subjects = _MemoryCollection()
    units = _MemoryCollection()
    topics = _MemoryCollection()
    versions = _MemoryCollection()
    reviews = _MemoryCollection()
    sources = _MemoryCollection()
    import_jobs = _MemoryCollection()
    progress = _MemoryCollection()
    overrides = _MemoryCollection()
    audits = _MemoryCollection()

    db = {
        "users": users,
        "curriculum_subjects": subjects,
        "curriculum_units": units,
        "curriculum_topics": topics,
        "curriculum_content_versions": versions,
        "curriculum_review_records": reviews,
        "curriculum_source_references": sources,
        "curriculum_import_jobs": import_jobs,
        "user_study_progress": progress,
        "curriculum_overrides": overrides,
        "curriculum_override_audits": audits,
    }
    identity_service = IdentityService(database=db)  # type: ignore[arg-type]
    curriculum_service = CurriculumService(database=db)  # type: ignore[arg-type]
    cms_service = CMSService(database=db)  # type: ignore[arg-type]

    main.app.dependency_overrides[security.get_identity_service] = lambda: identity_service
    main.app.dependency_overrides[security.get_curriculum_service] = lambda: curriculum_service
    main.app.dependency_overrides[security.get_cms_service] = lambda: cms_service
    main.app.dependency_overrides[security.get_optional_cms_service] = lambda: cms_service

    monkeypatch.setenv("APP_ENV", "development")
    config.reload_settings()

    # Seed published + draft + rejected + archived subjects across BOTH tracks
    _seed_subject(
        subjects,
        subject_id="sub_leg_pub1",
        curriculum_id="bpharm_2016_17",
        semester=1,
        code="BP101T",
        name="Human Anatomy and Physiology I",
        slug="bp101t-hap-1",
        credits=4,
    )
    _seed_unit_topic_version(
        units,
        topics,
        versions,
        curriculum_id="bpharm_2016_17",
        semester=1,
        subject_id="sub_leg_pub1",
        unit_id="u_leg_pub1",
        unit_slug="unit-1-intro",
        unit_title="Introduction to human body",
        topic_id="top_leg_pub1",
        topic_slug="homeostasis-overview",
        topic_title="Homeostasis and Cellular Organization",
        review_status="published",
    )

    _seed_subject(
        subjects,
        subject_id="sub_leg_pub2",
        curriculum_id="bpharm_2016_17",
        semester=1,
        code="BP102T",
        name="Pharmaceutical Analysis I",
        slug="bp102t-analysis-1",
        credits=4,
    )
    _seed_unit_topic_version(
        units,
        topics,
        versions,
        curriculum_id="bpharm_2016_17",
        semester=1,
        subject_id="sub_leg_pub2",
        unit_id="u_leg_pub2",
        unit_slug="unit-1-analysis",
        unit_title="Scope and Errors in Analysis",
        topic_id="top_leg_pub2",
        topic_slug="sources-of-errors",
        topic_title="Classification and Minimization of Errors",
        review_status="published",
    )

    _seed_subject(
        subjects,
        subject_id="sub_leg_draft",
        curriculum_id="bpharm_2016_17",
        semester=1,
        code="BP103T",
        name="Official Draft Pharmaceutics I",
        slug="bp103t-draft-pharmaceutics",
        credits=4,
    )
    _seed_unit_topic_version(
        units,
        topics,
        versions,
        curriculum_id="bpharm_2016_17",
        semester=1,
        subject_id="sub_leg_draft",
        unit_id="u_leg_draft",
        unit_slug="unit-1-draft",
        unit_title="Unit I: Official Dosage Forms",
        topic_id="top_leg_draft",
        topic_slug="draft-powders",
        topic_title="Draft Official PCI Entry",
        review_status="draft",
        with_notes=True,  # Ensure unpublished draft faculty/AI notes stay private!
        is_official_syllabus=True,
        verification_status="source_verified",
    )
    reviews.docs.append(
        {
            "review_id": "rev_leg_draft_1",
            "topic_id": "top_leg_draft",
            "version_id": "ver_top_leg_draft",
            "curriculum_id": "bpharm_2016_17",
            "action": "request_revision",
            "actor_uid": "internal_faculty_actor",
            "comment": "INTERNAL_REVIEW_RECORD_COMMENT_MUST_STAY_HIDDEN",
            "created_at": datetime(2026, 12, 10, 9, 10, tzinfo=timezone.utc),
        }
    )

    _seed_subject(
        subjects,
        subject_id="sub_leg_authored_draft",
        curriculum_id="bpharm_2016_17",
        semester=1,
        code="UV-199",
        name="Unpublished Faculty Draft Notes",
        slug="uv-199-authored-draft",
        credits=2,
    )
    _seed_unit_topic_version(
        units,
        topics,
        versions,
        curriculum_id="bpharm_2016_17",
        semester=1,
        subject_id="sub_leg_authored_draft",
        unit_id="u_leg_authored_draft",
        unit_slug="unit-1-authored-draft",
        unit_title="Unit I: Unpublished Notes",
        topic_id="top_leg_authored_draft",
        topic_slug="unpublished-authored-topic",
        topic_title="Unpublished Authored Notes Topic",
        review_status="draft",
        with_notes=True,
        is_official_syllabus=False,
    )

    _seed_subject(
        subjects,
        subject_id="sub_leg_unverified",
        curriculum_id="bpharm_2016_17",
        semester=1,
        code="BP105T",
        name="Unverified Official Draft",
        slug="bp105t-unverified-draft",
        credits=3,
    )
    _seed_unit_topic_version(
        units,
        topics,
        versions,
        curriculum_id="bpharm_2016_17",
        semester=1,
        subject_id="sub_leg_unverified",
        unit_id="u_leg_unverified",
        unit_slug="unit-1-unverified",
        unit_title="Unit I: Unverified",
        topic_id="top_leg_unverified",
        topic_slug="unverified-pci-topic",
        topic_title="Unverified Official PCI Draft",
        review_status="draft",
        with_notes=False,
        is_official_syllabus=True,
        verification_status="unverified",
    )

    _seed_subject(
        subjects,
        subject_id="sub_leg_rej",
        curriculum_id="bpharm_2016_17",
        semester=1,
        code="BP104T",
        name="Rejected Inorganic Chemistry",
        slug="bp104t-rejected-inorganic",
        credits=4,
    )
    _seed_unit_topic_version(
        units,
        topics,
        versions,
        curriculum_id="bpharm_2016_17",
        semester=1,
        subject_id="sub_leg_rej",
        unit_id="u_leg_rej",
        unit_slug="unit-1-rejected",
        unit_title="Rejected Impurities",
        topic_id="top_leg_rej",
        topic_slug="rejected-limit-tests",
        topic_title="Rejected Limit Tests",
        review_status="rejected",
    )

    _seed_subject(
        subjects,
        subject_id="sub_nep_pub1",
        curriculum_id="bpharm_2026_nep2020",
        semester=1,
        code="BP101T-NEP",
        name="Foundational Pharmaceutical Biology (NEP 2020)",
        slug="bp101t-nep-biology",
        credits=3,
    )
    _seed_unit_topic_version(
        units,
        topics,
        versions,
        curriculum_id="bpharm_2026_nep2020",
        semester=1,
        subject_id="sub_nep_pub1",
        unit_id="u_nep_pub1",
        unit_slug="unit-1-nep-cells",
        unit_title="Cellular Physiology (NEP 2020)",
        topic_id="top_nep_pub1",
        topic_slug="nep-cell-membranes",
        topic_title="NEP Cell Membrane Transport",
        review_status="published",
    )

    _seed_user(
        users,
        uid="stu_legacy_1",
        email="legacy@uv.edu",
        admission_academic_year="2024-25",
        assigned_curriculum="bpharm_2016_17",
    )
    _seed_user(
        users,
        uid="stu_nep_1",
        email="nep@uv.edu",
        admission_academic_year="2026-27",
        assigned_curriculum="bpharm_2026_nep2020",
    )
    _seed_user(
        users,
        uid="stu_unassigned",
        email="unassigned@uv.edu",
        admission_academic_year=None,
        assigned_curriculum=None,
        assignment_source=None,
    )
    _seed_user(
        users,
        uid="admin_1",
        email="admin@uv.edu",
        role="admin",
        admission_academic_year="2024-25",
        assigned_curriculum="bpharm_2016_17",
    )
    _seed_user(
        users,
        uid="mod_1",
        email="mod@uv.edu",
        role="moderator",
        admission_academic_year="2024-25",
        assigned_curriculum="bpharm_2016_17",
    )

    yield db
    main.app.dependency_overrides.clear()


def test_unauthenticated_curriculum_and_progress_rejected(study_hub_env):
    client = TestClient(main.app)
    for path in (
        "/api/curriculum/my",
        "/api/curriculum/semesters/1/subjects",
        "/api/curriculum/subjects/bp101t-hap-1",
        "/api/curriculum/subjects/bp101t-hap-1/units",
        "/api/curriculum/units/unit-1-intro/topics",
        "/api/curriculum/topics/homeostasis-overview",
        "/api/curriculum/progress",
    ):
        resp = client.get(path)
        assert resp.status_code == 401
    put_resp = client.put("/api/curriculum/progress/top_leg_pub1", json={"bookmarked": True})
    assert put_resp.status_code == 401


def test_missing_admission_year_blocks_curriculum_access_without_guessing(
    study_hub_env, monkeypatch
):
    _mock_firebase(monkeypatch, uid="stu_unassigned", email="unassigned@uv.edu")
    client = TestClient(main.app)
    headers = {"Authorization": "Bearer valid"}

    my_resp = client.get("/api/curriculum/my", headers=headers)
    assert my_resp.status_code == 200
    assert my_resp.json()["assigned"] is False
    assert my_resp.json()["reason"] == "missing_admission_year"

    for path in (
        "/api/curriculum/semesters/1/subjects",
        "/api/curriculum/subjects/bp101t-hap-1",
        "/api/curriculum/progress",
    ):
        res = client.get(path, headers=headers)
        assert res.status_code == 403
        assert res.json()["detail"]["code"] == "CURRICULUM_ASSIGNMENT_REQUIRED"


def test_published_only_student_endpoints_and_track_isolation(study_hub_env, monkeypatch):
    _mock_firebase(monkeypatch, uid="stu_legacy_1", email="legacy@uv.edu", email_verified=True)
    client = TestClient(main.app)
    headers = {"Authorization": "Bearer valid"}

    # Semester subjects catalog: returns published + verified official PCI 2016-17 subjects
    # (never non-official drafts, unverified drafts, rejected items, or NEP 2020)
    sem_resp = client.get("/api/curriculum/semesters/1/subjects?limit=1&offset=0", headers=headers)
    assert sem_resp.status_code == 200
    sem_data = sem_resp.json()
    assert sem_data["curriculum_id"] == "bpharm_2016_17"
    assert sem_data["total"] == 3
    assert len(sem_data["subjects"]) == 1
    assert sem_data["subjects"][0]["code"] == "BP101T"
    assert sem_data["subjects"][0]["credits"] == 4
    assert sem_data["subjects"][0]["unitCount"] == 1
    assert sem_data["subjects"][0]["topicCount"] == 1

    # Search filter works across code/name including official PCI syllabus subjects
    search_resp = client.get(
        "/api/curriculum/semesters/1/subjects?search=analysis", headers=headers
    )
    assert search_resp.status_code == 200
    assert search_resp.json()["total"] == 1
    assert search_resp.json()["subjects"][0]["code"] == "BP102T"

    # Verified official PCI syllabus entry in CMS draft status IS visible with provenance,
    # WITHOUT leaking unpublished draft notes or implying faculty approval
    official_sub = client.get(
        "/api/curriculum/subjects/bp103t-draft-pharmaceutics", headers=headers
    )
    assert official_sub.status_code == 200
    assert official_sub.json()["subject"]["code"] == "BP103T"

    official_topic_res = client.get("/api/curriculum/topics/draft-powders", headers=headers)
    assert official_topic_res.status_code == 200
    ot = official_topic_res.json()["topic"]
    assert ot["isOfficialSyllabus"] is True
    assert ot["contentStatus"] == "official_syllabus"
    assert ot["hasPublishedMaterial"] is False
    assert ot["reviewStatus"] is None
    assert ot["reviewer"] is None
    assert ot["lastReviewedAt"] is None
    assert ot["contentVersion"] is None
    assert ot["material"] is None
    assert ot["sourceDocument"] == "PCI Syllabus PDF"
    assert ot["sourcePage"] == "13"
    assert ot["sourceUrl"] == "https://www.pci.gov.in/en/course-wise-regulations/"
    assert len(ot["syllabusTopics"]) == 2
    assert "verificationNotes" not in ot
    assert "verification_notes" not in ot

    # Prove zero leakage of verificationNotes, reviewer identities, internal comments,
    # or unpublished faculty/AI draft material across ALL official-only student endpoints
    import json as _json

    for ep in (
        "/api/curriculum/my",
        "/api/curriculum/semesters/1/subjects",
        "/api/curriculum/subjects/bp103t-draft-pharmaceutics",
        "/api/curriculum/subjects/bp103t-draft-pharmaceutics/units",
        "/api/curriculum/units/unit-1-draft/topics",
        "/api/curriculum/topics/draft-powders",
    ):
        ep_res = client.get(ep, headers=headers)
        assert ep_res.status_code == 200
        raw_payload = _json.dumps(ep_res.json())
        assert "verificationNotes" not in raw_payload
        assert "verification_notes" not in raw_payload
        assert "INTERNAL_SUBJECT_VERIFICATION_NOTE_MUST_STAY_HIDDEN" not in raw_payload
        assert "INTERNAL_UNIT_VERIFICATION_NOTE_MUST_STAY_HIDDEN" not in raw_payload
        assert "INTERNAL_TOPIC_VERIFICATION_NOTE_MUST_STAY_HIDDEN" not in raw_payload
        assert "INTERNAL_REVIEW_RECORD_COMMENT_MUST_STAY_HIDDEN" not in raw_payload
        assert "INTERNAL_VERSION_COMMENT_MUST_STAY_HIDDEN" not in raw_payload
        assert "INTERNAL_CHANGE_SUMMARY_MUST_STAY_HIDDEN" not in raw_payload
        assert "internal_reviewer_secret" not in raw_payload
        assert "internal_faculty_actor" not in raw_payload
        assert "admin_1" not in raw_payload
        assert "UNPUBLISHED_FACULTY_OR_AI_DRAFT" not in raw_payload
        assert "UNPUBLISHED_AI_DRAFT_MUST_STAY_HIDDEN" not in raw_payload

    # Provenance remains intact on subject, unit, and topic nodes
    sub_body = official_sub.json()["subject"]
    assert "verificationNotes" not in sub_body
    assert sub_body["sourceDocument"] == "PCI Syllabus PDF"
    assert sub_body["sourcePage"] == "12"
    assert sub_body["sourceUrl"] == "https://www.pci.gov.in/en/course-wise-regulations/"
    unit_body = official_topic_res.json()["unit"]
    assert "verificationNotes" not in unit_body
    assert unit_body["sourceDocument"] == "PCI Syllabus PDF"
    assert unit_body["sourcePage"] == "13"
    assert unit_body["sourceUrl"] == "https://www.pci.gov.in/en/course-wise-regulations/"

    # Non-official authored drafts, unverified drafts, and rejected subjects stay 404
    assert (
        client.get("/api/curriculum/subjects/uv-199-authored-draft", headers=headers).status_code
        == 404
    )
    assert (
        client.get("/api/curriculum/topics/unpublished-authored-topic", headers=headers).status_code
        == 404
    )
    assert (
        client.get("/api/curriculum/subjects/bp105t-unverified-draft", headers=headers).status_code
        == 404
    )
    assert (
        client.get("/api/curriculum/topics/unverified-pci-topic", headers=headers).status_code
        == 404
    )
    assert (
        client.get("/api/curriculum/subjects/bp104t-rejected-inorganic", headers=headers).status_code
        == 404
    )
    assert (
        client.get("/api/curriculum/topics/rejected-limit-tests", headers=headers).status_code
        == 404
    )

    # Cross-track NEP 2020 content is inaccessible to 2016-17 student
    assert client.get("/api/curriculum/subjects/bp101t-nep-biology", headers=headers).status_code == 404
    assert client.get("/api/curriculum/topics/nep-cell-membranes", headers=headers).status_code == 404

    # Granular published subject -> units -> unit topics -> topic detail with provenance
    sub_detail = client.get("/api/curriculum/subjects/bp101t-hap-1", headers=headers)
    assert sub_detail.status_code == 200
    assert len(sub_detail.json()["units"]) == 1

    units_resp = client.get("/api/curriculum/subjects/bp101t-hap-1/units", headers=headers)
    assert units_resp.status_code == 200
    assert units_resp.json()["units"][0]["topics"][0]["material"] is None

    unit_topics = client.get(
        "/api/curriculum/units/unit-1-intro/topics?subject_slug=bp101t-hap-1",
        headers=headers,
    )
    assert unit_topics.status_code == 200
    assert len(unit_topics.json()["topics"]) == 1

    topic_detail = client.get(
        "/api/curriculum/topics/homeostasis-overview?unit_slug=unit-1-intro&subject_slug=bp101t-hap-1",
        headers=headers,
    )
    assert topic_detail.status_code == 200
    td = topic_detail.json()["topic"]
    assert td["sourceDocument"] == "PCI Syllabus PDF"
    assert td["sourcePage"] == "13"
    assert len(td["syllabusTopics"]) == 2
    assert "Verified introduction" in td["material"]["topicIntroduction"]

    # Switch to NEP 2020 student -> sees ONLY NEP 2020 content
    _mock_firebase(monkeypatch, uid="stu_nep_1", email="nep@uv.edu", email_verified=True)
    nep_sem = client.get("/api/curriculum/semesters/1/subjects", headers=headers)
    assert nep_sem.status_code == 200
    assert [s["code"] for s in nep_sem.json()["subjects"]] == ["BP101T-NEP"]
    assert client.get("/api/curriculum/subjects/bp101t-hap-1", headers=headers).status_code == 404


def test_unverified_email_hides_material_and_blocks_progress_persistence(
    study_hub_env, monkeypatch
):
    _mock_firebase(monkeypatch, uid="stu_legacy_1", email="legacy@uv.edu", email_verified=False)
    client = TestClient(main.app)
    headers = {"Authorization": "Bearer valid"}

    topic_detail = client.get("/api/curriculum/topics/homeostasis-overview", headers=headers)
    assert topic_detail.status_code == 200
    assert topic_detail.json()["topic"]["material"] is None
    assert len(topic_detail.json()["topic"]["syllabusTopics"]) == 2

    prog_get = client.get("/api/curriculum/progress", headers=headers)
    assert prog_get.status_code == 200
    assert prog_get.json()["persisted"] is False
    assert prog_get.json()["topics"] == {}

    prog_put = client.put(
        "/api/curriculum/progress/top_leg_pub1",
        json={"bookmarked": True},
        headers=headers,
    )
    assert prog_put.status_code == 403
    assert prog_put.json()["detail"]["code"] == "EMAIL_VERIFICATION_REQUIRED"


def test_study_progress_persistence_track_isolated_and_rejects_drafts(
    study_hub_env, monkeypatch
):
    _mock_firebase(monkeypatch, uid="stu_legacy_1", email="legacy@uv.edu", email_verified=True)
    client = TestClient(main.app)
    headers = {"Authorization": "Bearer valid"}

    # Save bookmark, then complete -> bookmark remains True
    r1 = client.put(
        "/api/curriculum/progress/top_leg_pub1",
        json={"bookmarked": True},
        headers=headers,
    )
    assert r1.status_code == 200
    assert r1.json()["persisted"] is True
    assert r1.json()["bookmarked"] is True
    assert r1.json()["completed"] is False

    r2 = client.put(
        "/api/curriculum/progress/top_leg_pub1",
        json={"completed": True},
        headers=headers,
    )
    assert r2.status_code == 200
    assert r2.json()["bookmarked"] is True
    assert r2.json()["completed"] is True

    loaded = client.get("/api/curriculum/progress", headers=headers)
    assert loaded.status_code == 200
    assert loaded.json()["persisted"] is True
    assert loaded.json()["topics"]["top_leg_pub1"]["bookmarked"] is True
    assert loaded.json()["topics"]["top_leg_pub1"]["completed"] is True

    # Persists progress on verified official PCI syllabus topic too
    official_prog = client.put(
        "/api/curriculum/progress/top_leg_draft",
        json={"bookmarked": True},
        headers=headers,
    )
    assert official_prog.status_code == 200
    assert official_prog.json()["bookmarked"] is True

    # Rejects non-official authored draft, unverified draft, rejected topic, or cross-track NEP topic
    assert (
        client.put(
            "/api/curriculum/progress/top_leg_authored_draft",
            json={"bookmarked": True},
            headers=headers,
        ).status_code
        == 404
    )
    assert (
        client.put(
            "/api/curriculum/progress/top_leg_unverified",
            json={"bookmarked": True},
            headers=headers,
        ).status_code
        == 404
    )
    assert (
        client.put(
            "/api/curriculum/progress/top_leg_rej",
            json={"bookmarked": True},
            headers=headers,
        ).status_code
        == 404
    )
    assert (
        client.put(
            "/api/curriculum/progress/top_nep_pub1",
            json={"bookmarked": True},
            headers=headers,
        ).status_code
        == 404
    )

    # Another student's progress is completely empty / isolated
    _mock_firebase(monkeypatch, uid="stu_nep_1", email="nep@uv.edu", email_verified=True)
    nep_prog = client.get("/api/curriculum/progress", headers=headers)
    assert nep_prog.status_code == 200
    assert nep_prog.json()["topics"] == {}


def test_admin_catalog_preview_requires_admin_and_exposes_drafts_safely(
    study_hub_env, monkeypatch
):
    client = TestClient(main.app)
    headers = {"Authorization": "Bearer valid"}

    # Student blocked from admin CMS catalog
    _mock_firebase(monkeypatch, uid="stu_legacy_1", email="legacy@uv.edu", email_verified=True)
    assert (
        client.get("/api/admin/cms/catalog?curriculum_id=bpharm_2016_17", headers=headers).status_code
        == 403
    )

    # Admin can inspect draft entries without publishing them
    _mock_firebase(monkeypatch, uid="admin_1", email="admin@uv.edu", email_verified=True)
    cat = client.get("/api/admin/cms/catalog?curriculum_id=bpharm_2016_17", headers=headers)
    assert cat.status_code == 200
    topic_statuses = {t["topic_id"]: t["current_review_status"] for t in cat.json()["topics"]}
    assert topic_statuses["top_leg_draft"] == "draft"
    assert topic_statuses["top_leg_authored_draft"] == "draft"
    assert topic_statuses["top_leg_pub1"] == "published"

    # Moderator cannot access admin CMS catalog
    _mock_firebase(monkeypatch, uid="mod_1", email="mod@uv.edu", email_verified=True)
    assert (
        client.get("/api/admin/cms/catalog?curriculum_id=bpharm_2016_17", headers=headers).status_code
        == 403
    )

    # Admin calling student curriculum endpoint stays scoped cleanly without leaking admin metadata
    _mock_firebase(monkeypatch, uid="admin_1", email="admin@uv.edu", email_verified=True)
    admin_my = client.get("/api/curriculum/my", headers=headers)
    assert admin_my.status_code == 200
    assert admin_my.json()["curriculum"]["curriculum_id"] == "bpharm_2016_17"
    sem1_codes = [s["code"] for s in admin_my.json()["semesters"][0]["subjects"]]
    assert "BP103T" in sem1_codes
    assert "UV-199" not in sem1_codes
