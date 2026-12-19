"""Tests for Official PCI B.Pharm Semesters 1-4 Syllabus Ingestion & Isolation."""

import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import main  # noqa: E402
from app.services.curriculum_service import (  # noqa: E402
    LEGACY_CURRICULUM_ID,
    NEP2020_CURRICULUM_ID,
)
from tests.test_stage1c5_cms import _mock_firebase, _seed_account, cms_env  # noqa: F401,E402

DATA_DIR = BACKEND_ROOT / "app" / "data"


def test_official_pci_dataset_files_integrity_and_provenance():
    legacy = json.loads((DATA_DIR / "pci_bpharm_2016_17_sem1_4.json").read_text(encoding="utf-8"))
    nep = json.loads((DATA_DIR / "pci_bpharm_2026_nep2020_sem1_4.json").read_text(encoding="utf-8"))

    assert len(legacy["subjects"]) == 40
    assert len(nep["subjects"]) == 50

    for expected_track, ds in [(LEGACY_CURRICULUM_ID, legacy), (NEP2020_CURRICULUM_ID, nep)]:
        for sub in ds["subjects"]:
            assert sub["curriculum_id"] == expected_track
            assert sub["semester"] in (1, 2, 3, 4)
            assert sub["source_document"]
            assert sub["source_page"]
            assert sub["source_url"].startswith("https://")
            assert sub["extraction_status"] in ("extracted", "partial", "flagged")
            assert sub["verification_status"] in ("source_verified", "flagged_for_review", "unverified")
            assert len(sub["units"]) >= 1
            for unit in sub["units"]:
                assert unit["source_document"]
                assert unit["source_page"]
                assert len(unit["topics"]) >= 1
                for topic in unit["topics"]:
                    assert topic["is_official_syllabus"] is True
                    assert len(topic["syllabus_topics"]) >= 1
                    assert topic["content"] == {}

    # Spot-check key flagged PDF discrepancies are transparently recorded, not silently hidden
    legacy_by_code = {s["code"]: s for s in legacy["subjects"]}
    assert legacy_by_code["BP206T"]["verification_status"] == "flagged_for_review"
    assert len(legacy_by_code["BP206T"]["units"]) == 3
    assert legacy_by_code["BP409P"]["verification_status"] == "flagged_for_review"
    assert legacy_by_code["BP403T"]["verification_status"] == "flagged_for_review"

    nep_by_code = {s["code"]: s for s in nep["subjects"]}
    assert nep_by_code["BP411I"]["extraction_status"] == "partial"
    assert nep_by_code["BP411I"]["verification_status"] == "flagged_for_review"
    assert nep_by_code["BP212P SEC1"]["semester"] == 2
    assert nep_by_code["BP312P AEC1"]["verification_status"] == "flagged_for_review"

    # Verify OCR glyph cleanup & PDF-recovered unit headings remain intact
    for ds in (legacy, nep):
        raw_dump = json.dumps(ds, ensure_ascii=False)
        for bad_ch in ("\uf020", "\uf0b7", "\uf0ae", "\uf03d", "\uf02d", "ð§"):
            assert bad_ch not in raw_dump

    bp402t_units = {u["unit_number"]: u["title"] for u in legacy_by_code["BP402T"]["units"]}
    assert bp402t_units["Unit I"] == "Unit I: Introduction to Medicinal Chemistry"
    assert bp402t_units["Unit II"] == "Unit II: Drugs acting on Autonomic Nervous System"

    nep_bp404t_units = {u["unit_number"]: u["title"] for u in nep_by_code["BP404T"]["units"]}
    assert (
        nep_bp404t_units["Unit V"]
        == "Unit V: Pharmacoeconomics, Rational Use of Medicines, Professional Roles, and Future Trends"
    )
    nep_bp305t_units = {u["unit_number"]: u["title"] for u in nep_by_code["BP305T"]["units"]}
    assert (
        nep_bp305t_units["Unit I"]
        == "Unit I: Chemistry of Carboxylic acids, Phenols, Amines and Polynuclear Aromatic hydrocarbons"
    )


def test_official_pci_import_preview_commit_idempotent_and_draft_gated(cms_env, monkeypatch):
    db, cms_service, _ = cms_env
    _seed_account(db["users"], uid="admin_1", email="admin@uv.test", role="admin")
    _seed_account(db["users"], uid="reviewer_1", email="rev@uv.test", role="admin")
    _seed_account(
        db["users"],
        uid="student_leg",
        email="sleg@uv.test",
        role="student",
        admission_academic_year="2025-26",
        assigned_curriculum=LEGACY_CURRICULUM_ID,
    )
    _seed_account(
        db["users"],
        uid="student_nep",
        email="snep@uv.test",
        role="student",
        admission_academic_year="2026-27",
        assigned_curriculum=NEP2020_CURRICULUM_ID,
    )

    client = TestClient(main.app)

    # Students cannot call official PCI import
    _mock_firebase(monkeypatch, uid="student_leg", email="sleg@uv.test")
    denied = client.post(
        "/api/admin/cms/import/official-pci",
        headers={"Authorization": "Bearer tok"},
        json={"curriculum_id": LEGACY_CURRICULUM_ID, "mode": "preview"},
    )
    assert denied.status_code == 403

    # Admin preview does not mutate collections
    _mock_firebase(monkeypatch, uid="admin_1", email="admin@uv.test")
    prev = client.post(
        "/api/admin/cms/import/official-pci",
        headers={"Authorization": "Bearer tok"},
        json={"curriculum_id": LEGACY_CURRICULUM_ID, "mode": "preview"},
    )
    assert prev.status_code == 200
    prev_body = prev.json()
    assert prev_body["committed"] is False
    assert prev_body["summary"]["subjects"] == 40
    assert prev_body["review_status_on_import"] == "draft"
    assert len(db["curriculum_subjects"].docs) == 0

    # Commit Legacy (all 40 subjects, Sem 1-4) + NEP 2020 Semester 1
    leg_commit = client.post(
        "/api/admin/cms/import/official-pci",
        headers={"Authorization": "Bearer tok"},
        json={"curriculum_id": LEGACY_CURRICULUM_ID, "mode": "commit", "on_duplicate": "skip"},
    )
    assert leg_commit.status_code == 200
    leg_data = leg_commit.json()
    assert leg_data["committed"] is True
    assert leg_data["summary"]["created"]["subjects"] == 40
    assert all(t["current_review_status"] == "draft" for t in db["curriculum_topics"].docs)

    nep_commit = client.post(
        "/api/admin/cms/import/official-pci",
        headers={"Authorization": "Bearer tok"},
        json={"curriculum_id": NEP2020_CURRICULUM_ID, "mode": "commit", "on_duplicate": "skip"},
    )
    assert nep_commit.status_code == 200
    nep_data = nep_commit.json()
    assert nep_data["summary"]["created"]["subjects"] == 50

    # Customize one existing Legacy subject's description, then repeat commit with on_duplicate="skip"
    first_leg_sub = next(
        s for s in db["curriculum_subjects"].docs if s["curriculum_id"] == LEGACY_CURRICULUM_ID
    )
    first_leg_sub["description"] = "PRESERVED_CUSTOM_DESCRIPTION"

    repeat = client.post(
        "/api/admin/cms/import/official-pci",
        headers={"Authorization": "Bearer tok"},
        json={"curriculum_id": LEGACY_CURRICULUM_ID, "mode": "commit", "on_duplicate": "skip"},
    )
    assert repeat.status_code == 200
    rep_body = repeat.json()
    assert rep_body["summary"]["created"] == {"subjects": 0, "units": 0, "topics": 0}
    assert rep_body["summary"]["skipped"]["subjects"] == 40
    assert first_leg_sub["description"] == "PRESERVED_CUSTOM_DESCRIPTION"

    # Verified Legacy student sees ALL 40 Legacy official PCI syllabus subjects (draft review status)
    # without implying faculty approval or exposing NEP 2020 subjects
    _mock_firebase(monkeypatch, uid="student_leg", email="sleg@uv.test")
    before_pub = client.get("/api/curriculum/my", headers={"Authorization": "Bearer tok"})
    assert before_pub.status_code == 200
    leg_sems = before_pub.json()["semesters"]
    assert sum(len(s["subjects"]) for s in leg_sems) == 40
    assert all(sub["curriculumId"] == LEGACY_CURRICULUM_ID for sem in leg_sems for sub in sem["subjects"])
    sample_topic = leg_sems[0]["subjects"][0]["units"][0]["topics"][0]
    assert sample_topic["isOfficialSyllabus"] is True
    assert sample_topic["contentStatus"] == "official_syllabus"
    assert sample_topic["reviewStatus"] is None
    assert sample_topic["material"] is None
    assert sample_topic["sourceDocument"]
    assert sample_topic["sourcePage"]
    assert sample_topic["sourceUrl"].startswith("https://")
    assert sample_topic["reviewer"] is None
    assert "verificationNotes" not in sample_topic
    assert "verification_notes" not in sample_topic
    assert all(
        "verificationNotes" not in sub
        and "verification_notes" not in sub
        and all(
            "verificationNotes" not in u
            and "verification_notes" not in u
            and all("verificationNotes" not in t and "verification_notes" not in t and t["reviewer"] is None for t in u["topics"])
            for u in sub["units"]
        )
        for sem in leg_sems
        for sub in sem["subjects"]
    )

    # Verified NEP 2020 student sees ALL 50 NEP 2020 official PCI syllabus subjects (isolated from Legacy)
    _mock_firebase(monkeypatch, uid="student_nep", email="snep@uv.test")
    nep_before_pub = client.get("/api/curriculum/my", headers={"Authorization": "Bearer tok"})
    assert nep_before_pub.status_code == 200
    nep_sems = nep_before_pub.json()["semesters"]
    assert sum(len(s["subjects"]) for s in nep_sems) == 50
    assert all(sub["curriculumId"] == NEP2020_CURRICULUM_ID for sem in nep_sems for sub in sem["subjects"])
    nep_codes = {sub["code"] for sem in nep_sems for sub in sem["subjects"]}
    assert "BP411I" in nep_codes  # flagged_for_review official PCI entry remains visible

    # Submit, distinct reviewer approve, and publish one official Legacy topic (with NO study notes)
    target_topic = next(
        t for t in db["curriculum_topics"].docs if t["curriculum_id"] == LEGACY_CURRICULUM_ID and t["semester"] == 1
    )
    _mock_firebase(monkeypatch, uid="admin_1", email="admin@uv.test")
    sub_res = client.post(
        f"/api/admin/cms/topics/{target_topic['topic_id']}/versions/{target_topic['current_version_id']}/submit",
        headers={"Authorization": "Bearer tok"},
        json={},
    )
    assert sub_res.status_code == 200

    _mock_firebase(monkeypatch, uid="reviewer_1", email="rev@uv.test")
    app_res = client.post(
        f"/api/admin/cms/topics/{target_topic['topic_id']}/versions/{target_topic['current_version_id']}/review",
        headers={"Authorization": "Bearer tok"},
        json={"action": "approve", "comment": "Verified against PCI 2016-17 PDF"},
    )
    assert app_res.status_code == 200
    pub_res = client.post(
        f"/api/admin/cms/topics/{target_topic['topic_id']}/versions/{target_topic['current_version_id']}/publish",
        headers={"Authorization": "Bearer tok"},
        json={},
    )
    assert pub_res.status_code == 200

    # Legacy student sees the published topic as verified + remaining 39 Legacy subjects as official_syllabus
    _mock_firebase(monkeypatch, uid="student_leg", email="sleg@uv.test")
    leg_stud = client.get("/api/curriculum/my", headers={"Authorization": "Bearer tok"})
    assert leg_stud.status_code == 200
    leg_sem1 = leg_stud.json()["semesters"][0]["subjects"]
    assert len(leg_sem1) >= 1
    pub_sub = leg_sem1[0]
    assert pub_sub["sourceDocument"]
    assert pub_sub["sourceUrl"].startswith("https://")
    pub_top = next(
        t
        for s in leg_stud.json()["semesters"]
        for sub in s["subjects"]
        for u in sub["units"]
        for t in u["topics"]
        if t["id"] == target_topic["topic_id"]
    )
    assert pub_top["isOfficialSyllabus"] is True
    assert pub_top["contentStatus"] == "verified"
    assert len(pub_top["syllabusTopics"]) >= 1
    assert pub_top["material"]["mainExplanation"] == []

    # NEP 2020 student stays completely isolated and sees ZERO Legacy subjects
    _mock_firebase(monkeypatch, uid="student_nep", email="snep@uv.test")
    nep_stud = client.get("/api/curriculum/my", headers={"Authorization": "Bearer tok"})
    assert nep_stud.status_code == 200
    assert all(
        sub["curriculumId"] == NEP2020_CURRICULUM_ID
        for s in nep_stud.json()["semesters"]
        for sub in s["subjects"]
    )
