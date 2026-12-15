"""Focused tests for Study Hub Content Pipeline + Admin CMS."""

import base64
from datetime import datetime, timezone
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
from app.core import config, security  # noqa: E402
from app.core.indexes import get_cms_index_definitions  # noqa: E402
from app.services.cms_service import CMSService  # noqa: E402
from app.services.curriculum_service import (  # noqa: E402
    CurriculumService,
    LEGACY_CURRICULUM_ID,
    NEP2020_CURRICULUM_ID,
)
from app.services.identity_service import IdentityService  # noqa: E402
from tests.test_stage1c4_dual_curriculum import _CurriculumCollection  # noqa: E402


@pytest.fixture
def cms_env(monkeypatch, tmp_path):
    users = _CurriculumCollection()
    overrides = _CurriculumCollection()
    audits = _CurriculumCollection()
    subjects = _CurriculumCollection()
    units = _CurriculumCollection()
    topics = _CurriculumCollection()
    versions = _CurriculumCollection()
    reviews = _CurriculumCollection()
    sources = _CurriculumCollection()
    import_jobs = _CurriculumCollection()

    db = {
        "users": users,
        "curriculum_overrides": overrides,
        "curriculum_override_audits": audits,
        "curriculum_subjects": subjects,
        "curriculum_units": units,
        "curriculum_topics": topics,
        "curriculum_content_versions": versions,
        "curriculum_review_records": reviews,
        "curriculum_source_references": sources,
        "curriculum_import_jobs": import_jobs,
    }
    identity_service = IdentityService(database=db)  # type: ignore[arg-type]
    curriculum_service = CurriculumService(database=db)  # type: ignore[arg-type]
    cms_service = CMSService(
        database=db,  # type: ignore[arg-type]
        upload_dir=tmp_path / "cms_sources",
        allow_self_approval=False,
    )

    main.app.dependency_overrides[security.get_identity_service] = lambda: identity_service
    main.app.dependency_overrides[security.get_curriculum_service] = lambda: curriculum_service
    main.app.dependency_overrides[security.get_cms_service] = lambda: cms_service
    monkeypatch.setenv("APP_ENV", "development")
    config.reload_settings()
    yield db, cms_service, tmp_path
    main.app.dependency_overrides.clear()


def _mock_firebase(
    monkeypatch,
    *,
    uid: str,
    email: str,
    email_verified: bool = True,
    claims: dict[str, Any] | None = None,
):
    payload: dict[str, Any] = {
        "uid": uid,
        "email": email,
        "email_verified": email_verified,
        "name": "User",
    }
    if claims:
        payload.update(claims)
    monkeypatch.setattr(
        firebase_auth,
        "verify_id_token",
        lambda token, check_revoked=True: dict(payload),
    )


def _seed_account(
    coll: _CurriculumCollection,
    *,
    uid: str,
    email: str,
    role: str = "student",
    admission_academic_year: str | None = "2025-26",
    assigned_curriculum: str | None = LEGACY_CURRICULUM_ID,
):
    ts = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
    coll.docs.append(
        {
            "_id": f"u_{len(coll.docs) + 1}",
            "firebase_uid": uid,
            "email": email,
            "email_verified": True,
            "display_name": "Account",
            "photo_url": None,
            "role": role,
            "status": "active",
            "full_name": "Test User",
            "semester": 1,
            "university": "GTU",
            "college": None,
            "learning_goal": "exam",
            "admission_academic_year": admission_academic_year,
            "assigned_curriculum": assigned_curriculum,
            "curriculum_assignment_source": "official_ay_cutoff" if assigned_curriculum else None,
            "curriculum_assigned_at": ts if assigned_curriculum else None,
            "curriculum_override_id": None,
            "onboarding_completed": True,
            "onboarding_completed_at": ts,
            "created_at": ts,
            "updated_at": ts,
        }
    )


@pytest.mark.parametrize(
    ("role", "claims"),
    [
        ("student", None),
        ("student", {"admin": True, "role": "admin"}),
        ("moderator", {"admin": True, "role": "admin"}),
    ],
)
def test_non_admins_and_firebase_claim_admins_cannot_access_cms(
    cms_env, monkeypatch, role, claims
):
    db, _, _ = cms_env
    _seed_account(db["users"], uid="fb_non_admin", email="non@uv.edu", role=role)
    _mock_firebase(monkeypatch, uid="fb_non_admin", email="non@uv.edu", claims=claims)

    client = TestClient(main.app)
    assert (
        client.get(
            "/api/admin/cms/catalog",
            headers={"Authorization": "Bearer tok"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/admin/cms/subjects",
            headers={"Authorization": "Bearer tok"},
            json={
                "curriculum_id": LEGACY_CURRICULUM_ID,
                "semester": 1,
                "name": "Unauthorized Subject",
            },
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/admin/cms/import/json",
            headers={"Authorization": "Bearer tok"},
            json={
                "curriculum_id": LEGACY_CURRICULUM_ID,
                "mode": "preview",
                "payload": {"subjects": []},
            },
        ).status_code
        == 403
    )


def test_cms_content_lifecycle_self_approval_block_versioning_and_student_isolation(
    cms_env, monkeypatch
):
    db, _, _ = cms_env
    _seed_account(db["users"], uid="fb_author", email="author@uv.edu", role="admin")
    _seed_account(db["users"], uid="fb_reviewer", email="reviewer@uv.edu", role="admin")
    _seed_account(
        db["users"],
        uid="fb_stu_legacy",
        email="legacy@uv.edu",
        role="student",
        admission_academic_year="2025-26",
        assigned_curriculum=LEGACY_CURRICULUM_ID,
    )
    _seed_account(
        db["users"],
        uid="fb_stu_nep",
        email="nep@uv.edu",
        role="student",
        admission_academic_year="2026-27",
        assigned_curriculum=NEP2020_CURRICULUM_ID,
    )

    client = TestClient(main.app)

    # 1. Author admin creates Subject -> Unit -> Topic in bpharm_2016_17
    _mock_firebase(monkeypatch, uid="fb_author", email="author@uv.edu")
    sub_res = client.post(
        "/api/admin/cms/subjects",
        headers={"Authorization": "Bearer auth_tok"},
        json={
            "curriculum_id": LEGACY_CURRICULUM_ID,
            "semester": 1,
            "code": "TEST-101",
            "name": "Synthetic Test Subject",
            "description": "Isolated test fixture subject",
        },
    )
    assert sub_res.status_code == 201
    subject_id = sub_res.json()["subject"]["subject_id"]

    # Cross-track unit creation must fail
    bad_unit = client.post(
        "/api/admin/cms/units",
        headers={"Authorization": "Bearer auth_tok"},
        json={
            "curriculum_id": NEP2020_CURRICULUM_ID,
            "subject_id": subject_id,
            "title": "Cross-Track Unit",
        },
    )
    assert bad_unit.status_code == 422

    unit_res = client.post(
        "/api/admin/cms/units",
        headers={"Authorization": "Bearer auth_tok"},
        json={
            "curriculum_id": LEGACY_CURRICULUM_ID,
            "subject_id": subject_id,
            "title": "Unit One",
            "order": 1,
        },
    )
    assert unit_res.status_code == 201
    unit_id = unit_res.json()["unit"]["unit_id"]

    # Create topic -> starts in draft v1.0
    topic_res = client.post(
        "/api/admin/cms/topics",
        headers={"Authorization": "Bearer auth_tok"},
        json={
            "curriculum_id": LEGACY_CURRICULUM_ID,
            "subject_id": subject_id,
            "unit_id": unit_id,
            "title": "Synthetic Topic One",
            "description": "Initial topic fixture",
        },
    )
    assert topic_res.status_code == 201
    topic_id = topic_res.json()["topic"]["topic_id"]
    v1_id = topic_res.json()["current_version"]["version_id"]
    assert topic_res.json()["current_version"]["review_status"] == "draft"

    # Also create an unpublished NEP 2020 topic to test isolation and cross-track link rejection
    nep_sub = client.post(
        "/api/admin/cms/subjects",
        headers={"Authorization": "Bearer auth_tok"},
        json={
            "curriculum_id": NEP2020_CURRICULUM_ID,
            "semester": 1,
            "code": "NEP-101",
            "name": "NEP Synthetic Subject",
        },
    ).json()["subject"]
    nep_unit = client.post(
        "/api/admin/cms/units",
        headers={"Authorization": "Bearer auth_tok"},
        json={
            "curriculum_id": NEP2020_CURRICULUM_ID,
            "subject_id": nep_sub["subject_id"],
            "title": "NEP Unit 1",
        },
    ).json()["unit"]
    nep_topic = client.post(
        "/api/admin/cms/topics",
        headers={"Authorization": "Bearer auth_tok"},
        json={
            "curriculum_id": NEP2020_CURRICULUM_ID,
            "subject_id": nep_sub["subject_id"],
            "unit_id": nep_unit["unit_id"],
            "title": "NEP Draft Topic",
        },
    ).json()["topic"]

    # Reject cross-track related_topic_ids when saving content
    bad_save = client.put(
        f"/api/admin/cms/topics/{topic_id}/content",
        headers={"Authorization": "Bearer auth_tok"},
        json={
            "content": {
                "topic_introduction": "Intro",
                "related_topic_ids": [nep_topic["topic_id"]],
            }
        },
    )
    assert bad_save.status_code == 422

    # Save valid structured content across all required fields
    save_res = client.put(
        f"/api/admin/cms/topics/{topic_id}/content",
        headers={"Authorization": "Bearer auth_tok"},
        json={
            "content": {
                "topic_introduction": "Introduction to v1 topic.",
                "learning_objectives": ["Objective A", "Objective B"],
                "detailed_explanation": ["Paragraph 1 of v1 material."],
                "definitions": [{"term": "Term A", "definition": "Def A"}],
                "key_points": ["Key Point 1"],
                "tables": [{"caption": "Table 1", "headers": ["Col1"], "rows": [["Val1"]]}],
                "examples": [{"title": "Example 1", "explanation": "Worked out."}],
                "diagrams": [
                    {
                        "title": "Diagram 1",
                        "caption": "Schematic diagram",
                        "image_url": "https://example.com/diag.png",
                    }
                ],
                "exam_highlights": ["Important highlight"],
                "revision_summary": ["Quick takeaway"],
                "related_topic_ids": [],
                "references": [
                    {
                        "title": "Reference Text",
                        "citation": "Ch. 1",
                        "provenance": "Editorial",
                    }
                ],
            },
            "change_summary": "Complete v1 draft",
        },
    )
    assert save_res.status_code == 200
    assert save_res.json()["created_new_version"] is False

    # Cannot publish a draft directly!
    premature_pub = client.post(
        f"/api/admin/cms/topics/{topic_id}/versions/{v1_id}/publish",
        headers={"Authorization": "Bearer auth_tok"},
        json={"comment": "Skip review"},
    )
    assert premature_pub.status_code == 409
    assert premature_pub.json()["detail"]["code"] == "APPROVAL_REQUIRED"

    # Submit v1 for review -> status becomes in_review
    sub_rev = client.post(
        f"/api/admin/cms/topics/{topic_id}/versions/{v1_id}/submit",
        headers={"Authorization": "Bearer auth_tok"},
        json={"comment": "Ready for peer review"},
    )
    assert sub_rev.status_code == 200
    assert sub_rev.json()["version"]["review_status"] == "in_review"

    # Author cannot approve their own submission!
    self_app = client.post(
        f"/api/admin/cms/topics/{topic_id}/versions/{v1_id}/review",
        headers={"Authorization": "Bearer auth_tok"},
        json={"action": "approve", "comment": "Self approve"},
    )
    assert self_app.status_code == 403
    assert self_app.json()["detail"]["code"] == "SELF_APPROVAL_FORBIDDEN"

    # Draft/in_review topic must NOT appear in Student Study Hub
    _mock_firebase(monkeypatch, uid="fb_stu_legacy", email="legacy@uv.edu")
    stu_before = client.get("/api/curriculum/my", headers={"Authorization": "Bearer stu_tok"})
    assert stu_before.status_code == 200
    assert stu_before.json()["semesters"][0]["subjects"] == []

    # Distinct reviewer admin rejects without comment -> 422, then requests revision with comment
    _mock_firebase(monkeypatch, uid="fb_reviewer", email="reviewer@uv.edu")
    no_comment_rev = client.post(
        f"/api/admin/cms/topics/{topic_id}/versions/{v1_id}/review",
        headers={"Authorization": "Bearer rev_tok"},
        json={"action": "request_revision", "comment": ""},
    )
    assert no_comment_rev.status_code == 422

    req_rev = client.post(
        f"/api/admin/cms/topics/{topic_id}/versions/{v1_id}/review",
        headers={"Authorization": "Bearer rev_tok"},
        json={"action": "request_revision", "comment": "Expand summary points."},
    )
    assert req_rev.status_code == 200
    assert req_rev.json()["version"]["review_status"] == "revision_requested"

    # Author re-submits and distinct reviewer approves -> published
    _mock_firebase(monkeypatch, uid="fb_author", email="author@uv.edu")
    assert (
        client.post(
            f"/api/admin/cms/topics/{topic_id}/versions/{v1_id}/submit",
            headers={"Authorization": "Bearer auth_tok"},
            json={"comment": "Resubmitted"},
        ).status_code
        == 200
    )
    _mock_firebase(monkeypatch, uid="fb_reviewer", email="reviewer@uv.edu")
    app_res = client.post(
        f"/api/admin/cms/topics/{topic_id}/versions/{v1_id}/review",
        headers={"Authorization": "Bearer rev_tok"},
        json={"action": "approve", "comment": "Looks accurate."},
    )
    assert app_res.status_code == 200
    assert app_res.json()["version"]["review_status"] == "approved"

    pub_res = client.post(
        f"/api/admin/cms/topics/{topic_id}/versions/{v1_id}/publish",
        headers={"Authorization": "Bearer rev_tok"},
        json={"comment": "Publish v1"},
    )
    assert pub_res.status_code == 200
    assert pub_res.json()["version"]["review_status"] == "published"

    # Legacy verified student now sees v1 material
    _mock_firebase(monkeypatch, uid="fb_stu_legacy", email="legacy@uv.edu", email_verified=True)
    stu_legacy = client.get("/api/curriculum/my", headers={"Authorization": "Bearer stu_tok"})
    assert stu_legacy.status_code == 200
    sem1_subs = stu_legacy.json()["semesters"][0]["subjects"]
    assert len(sem1_subs) == 1
    pub_topic = sem1_subs[0]["units"][0]["topics"][0]
    assert pub_topic["contentVersion"] == "1.0"
    assert pub_topic["material"]["topicIntroduction"] == "Introduction to v1 topic."
    assert pub_topic["material"]["revisionSummary"] == ["Quick takeaway"]

    # Unverified legacy student gets outline only, without full topic material notes
    _mock_firebase(monkeypatch, uid="fb_stu_legacy", email="legacy@uv.edu", email_verified=False)
    stu_unverified = client.get("/api/curriculum/my", headers={"Authorization": "Bearer stu_tok"})
    assert stu_unverified.json()["semesters"][0]["subjects"][0]["units"][0]["topics"][0]["material"] is None

    # NEP 2020 student sees ZERO legacy subjects (strict track isolation!)
    _mock_firebase(monkeypatch, uid="fb_stu_nep", email="nep@uv.edu", email_verified=True)
    stu_nep = client.get("/api/curriculum/my", headers={"Authorization": "Bearer nep_tok"})
    assert all(len(s["subjects"]) == 0 for s in stu_nep.json()["semesters"])

    # Editing published topic creates v2.0 draft WITHOUT altering live v1.0 student view!
    _mock_firebase(monkeypatch, uid="fb_author", email="author@uv.edu")
    edit_pub = client.put(
        f"/api/admin/cms/topics/{topic_id}/content",
        headers={"Authorization": "Bearer auth_tok"},
        json={
            "content": {
                "topic_introduction": "Draft v2 introduction not yet reviewed.",
                "learning_objectives": ["Objective v2"],
            },
            "change_summary": "Draft v2 revision",
        },
    )
    assert edit_pub.status_code == 200
    assert edit_pub.json()["created_new_version"] is True
    assert edit_pub.json()["version"]["version_number"] == 2
    assert edit_pub.json()["version"]["review_status"] == "draft"
    assert edit_pub.json()["published_version_id"] == v1_id

    _mock_firebase(monkeypatch, uid="fb_stu_legacy", email="legacy@uv.edu", email_verified=True)
    stu_still_v1 = client.get("/api/curriculum/my", headers={"Authorization": "Bearer stu_tok"})
    still_topic = stu_still_v1.json()["semesters"][0]["subjects"][0]["units"][0]["topics"][0]
    assert still_topic["contentVersion"] == "1.0"
    assert still_topic["material"]["topicIntroduction"] == "Introduction to v1 topic."

    # Unpublish hides topic from students again
    _mock_firebase(monkeypatch, uid="fb_reviewer", email="reviewer@uv.edu")
    unpub = client.post(
        f"/api/admin/cms/topics/{topic_id}/unpublish",
        headers={"Authorization": "Bearer rev_tok"},
        json={"comment": "Take down temporarily"},
    )
    assert unpub.status_code == 200
    _mock_firebase(monkeypatch, uid="fb_stu_legacy", email="legacy@uv.edu", email_verified=True)
    stu_after_unpub = client.get("/api/curriculum/my", headers={"Authorization": "Bearer stu_tok"})
    assert stu_after_unpub.json()["semesters"][0]["subjects"] == []

    # Verify version history and review trail captured all transitions
    _mock_firebase(monkeypatch, uid="fb_author", email="author@uv.edu")
    ws = client.get(
        f"/api/admin/cms/topics/{topic_id}",
        headers={"Authorization": "Bearer auth_tok"},
    ).json()
    assert [v["version_number"] for v in ws["versions"]] == [2, 1]
    assert len(ws["reviews"]) >= 5


def test_ingestion_json_csv_duplicate_detection_and_pdf_storage(cms_env, monkeypatch):
    db, _, _ = cms_env
    _seed_account(db["users"], uid="fb_admin", email="admin@uv.edu", role="admin")
    _mock_firebase(monkeypatch, uid="fb_admin", email="admin@uv.edu")

    client = TestClient(main.app)

    # 1. JSON preview detects cross-track invalid entries
    bad_json = client.post(
        "/api/admin/cms/import/json",
        headers={"Authorization": "Bearer tok"},
        json={
            "curriculum_id": LEGACY_CURRICULUM_ID,
            "mode": "preview",
            "payload": {
                "subjects": [
                    {
                        "curriculum_id": NEP2020_CURRICULUM_ID,
                        "semester": 1,
                        "name": "Wrong Track Subject",
                        "units": [],
                    }
                ]
            },
        },
    )
    assert bad_json.status_code == 200
    assert len(bad_json.json()["errors"]) == 1
    assert len(db["curriculum_subjects"].docs) == 0

    # 2. Valid JSON commit creates strictly draft records
    good_json_payload = {
        "curriculum_id": LEGACY_CURRICULUM_ID,
        "mode": "commit",
        "source_attribution": "Test Syllabus JSON Fixture",
        "payload": {
            "subjects": [
                {
                    "semester": 2,
                    "code": "IMP-201",
                    "name": "Imported Synthetic Subject",
                    "units": [
                        {
                            "title": "Imported Unit",
                            "topics": [
                                {
                                    "title": "Imported Draft Topic",
                                    "content": {
                                        "topic_introduction": "Imported draft intro."
                                    },
                                }
                            ],
                        }
                    ],
                }
            ]
        },
    }
    ok_json = client.post(
        "/api/admin/cms/import/json",
        headers={"Authorization": "Bearer tok"},
        json=good_json_payload,
    )
    assert ok_json.status_code == 200
    assert ok_json.json()["committed"] is True
    assert ok_json.json()["review_status_on_import"] == "draft"
    assert db["curriculum_topics"].docs[0]["current_review_status"] == "draft"
    assert db["curriculum_topics"].docs[0]["published_version_id"] is None

    # 3. Repeating same JSON detects duplicate slug/code and refuses commit with 422
    dup_json = client.post(
        "/api/admin/cms/import/json",
        headers={"Authorization": "Bearer tok"},
        json=good_json_payload,
    )
    assert dup_json.status_code == 422
    assert len(dup_json.json()["detail"]["report"]["duplicates"]) >= 1

    # 4. CSV import commit for NEP 2020 track
    csv_body = (
        "semester,subject_code,subject_name,unit_order,unit_title,topic_order,topic_title,learning_objectives\n"
        "1,CSV-101,CSV Fixture Subject,1,CSV Unit 1,1,CSV Topic 1,Learn A|Learn B\n"
    )
    ok_csv = client.post(
        "/api/admin/cms/import/csv",
        headers={"Authorization": "Bearer tok"},
        json={
            "curriculum_id": NEP2020_CURRICULUM_ID,
            "mode": "commit",
            "filename": "test.csv",
            "source_attribution": "CSV Test Source",
            "csv_text": csv_body,
        },
    )
    assert ok_csv.status_code == 200
    assert ok_csv.json()["committed"] is True
    assert ok_csv.json()["summary"]["topics"] == 1

    # 5. Safe PDF storage rejects non-PDF bytes and stores real %PDF- safely without claiming extraction
    bad_pdf = client.post(
        "/api/admin/cms/sources/upload",
        headers={"Authorization": "Bearer tok"},
        json={
            "curriculum_id": LEGACY_CURRICULUM_ID,
            "filename": "bad.pdf",
            "title": "Fake PDF",
            "pdf_base64": base64.b64encode(b"not a real pdf binary").decode("ascii"),
        },
    )
    assert bad_pdf.status_code == 422

    good_pdf = client.post(
        "/api/admin/cms/sources/upload",
        headers={"Authorization": "Bearer tok"},
        json={
            "curriculum_id": LEGACY_CURRICULUM_ID,
            "filename": "syllabus_ref.pdf",
            "content_type": "application/pdf",
            "title": "Official Reference Fixture",
            "citation": "Circular 2026",
            "provenance": "Admin Upload",
            "pdf_base64": base64.b64encode(b"%PDF-1.4\n%test-pdf-bytes\n").decode(
                "ascii"
            ),
        },
    )
    assert good_pdf.status_code == 201
    src = good_pdf.json()["source"]
    assert src["extraction_status"] == "stored_unextracted"
    assert len(src["sha256"]) == 64
    assert "storage_key" not in src


def test_cms_index_definitions_cover_hierarchy_versions_reviews_and_jobs():
    defs = get_cms_index_definitions()
    assert {
        "curriculum_subjects",
        "curriculum_units",
        "curriculum_topics",
        "curriculum_content_versions",
        "curriculum_review_records",
        "curriculum_source_references",
        "curriculum_import_jobs",
    }.issubset(defs.keys())
    subject_names = {idx.document["name"] for idx in defs["curriculum_subjects"]}
    assert "uniq_cms_subjects_track_slug" in subject_names
    assert "uniq_cms_subjects_track_sem_code" in subject_names
