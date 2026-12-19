"""Focused tests for AI-First Practice Hub Question Generation, Grounding, Targets & Workflow."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import main  # noqa: E402
from app.core import config, security  # noqa: E402
from app.services.curriculum_service import (  # noqa: E402
    LEGACY_CURRICULUM_ID,
    NEP2020_CURRICULUM_ID,
)
from app.services.identity_service import IdentityService  # noqa: E402
from app.services.practice_service import PracticeService  # noqa: E402
from tests.test_practice_hub import _PracticeCollection  # noqa: E402
from tests.test_study_hub_api import (  # noqa: E402
    _mock_firebase,
    _seed_subject,
    _seed_unit_topic_version,
    _seed_user,
)


class _ScriptedGeminiModels:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    def generate_content(self, *, model: str, contents: str, config: Any = None):
        self.calls.append({"model": model, "contents": contents, "config": config})
        result = self._handler(len(self.calls), model, contents, config)
        if isinstance(result, Exception):
            raise result
        text = result if isinstance(result, str) else json.dumps(result)
        return SimpleNamespace(text=text)


class _ScriptedGeminiClient:
    def __init__(self, handler) -> None:
        self.models = _ScriptedGeminiModels(handler)


def _valid_ai_mcq(
    *,
    stem: str,
    difficulty: str = "medium",
    correct_option: str = "B",
    source_reference: str | None = None,
) -> dict[str, Any]:
    wrong_keys = [k for k in ("A", "B", "C", "D") if k != correct_option]
    return {
        "stem": stem,
        "options": [
            {"key": "A", "text": "Alpha adrenergic receptor stimulation only"},
            {"key": "B", "text": "Competitive inhibition at the enzyme active site"},
            {"key": "C", "text": "Irreversible covalent cross-linking of ribosomal RNA"},
            {"key": "D", "text": "Direct osmotic lysis of mitochondrial membranes"},
        ],
        "correct_option": correct_option,
        "explanation": "Competitive inhibitors bind reversibly at the active site and increase apparent Km without changing Vmax.",
        "distractor_rationales": {
            wrong_keys[0]: "This receptor mechanism is unrelated to enzymatic Km kinetics.",
            wrong_keys[1]: "Covalent cross-linking does not describe reversible enzyme kinetics.",
            wrong_keys[2]: "Osmotic membrane lysis is a non-specific physical effect.",
        },
        "difficulty": difficulty,
        "source_reference": source_reference,
        "tags": ["pharmacology", difficulty],
    }


def _build_ai_env(monkeypatch, handler):
    users = _PracticeCollection()
    subjects = _PracticeCollection()
    units = _PracticeCollection()
    topics = _PracticeCollection()
    topic_versions = _PracticeCollection()
    reviews = _PracticeCollection()
    import_jobs = _PracticeCollection()
    practice_questions = _PracticeCollection(unique_keys=[("question_id",)])
    question_versions = _PracticeCollection(unique_keys=[("version_id",)])
    practice_sessions = _PracticeCollection(unique_keys=[("session_id",)])
    practice_attempts = _PracticeCollection(unique_keys=[("attempt_id",), ("session_id",)])
    practice_responses = _PracticeCollection(
        unique_keys=[("response_id",), ("attempt_id", "question_id")]
    )
    practice_targets = _PracticeCollection()
    practice_generation_jobs = _PracticeCollection()
    curriculum_sources = _PracticeCollection()

    db = {
        "users": users,
        "curriculum_subjects": subjects,
        "curriculum_units": units,
        "curriculum_topics": topics,
        "curriculum_content_versions": topic_versions,
        "curriculum_review_records": reviews,
        "curriculum_import_jobs": import_jobs,
        "practice_questions": practice_questions,
        "question_versions": question_versions,
        "practice_sessions": practice_sessions,
        "practice_attempts": practice_attempts,
        "practice_responses": practice_responses,
        "practice_topic_targets": practice_targets,
        "practice_generation_jobs": practice_generation_jobs,
        "curriculum_sources": curriculum_sources,
    }

    gemini_client = _ScriptedGeminiClient(handler) if handler is not None else None
    identity_service = IdentityService(database=db)  # type: ignore[arg-type]
    practice_service = PracticeService(
        database=db,  # type: ignore[arg-type]
        allow_self_approval=False,
        gemini_client=gemini_client,
    )

    main.app.dependency_overrides[security.get_identity_service] = lambda: identity_service
    main.app.dependency_overrides[security.get_practice_service] = lambda: practice_service

    monkeypatch.setenv("APP_ENV", "development")
    config.reload_settings()

    # Legacy grounded topic (published CMS content) + syllabus-only topic
    _seed_subject(
        subjects,
        subject_id="sub_leg_1",
        curriculum_id=LEGACY_CURRICULUM_ID,
        semester=1,
        code="BP104T",
        name="Pharmaceutical Inorganic Chemistry",
        slug="bp104t-inorganic",
    )
    _seed_unit_topic_version(
        units,
        topics,
        topic_versions,
        unit_id="unit_leg_1",
        unit_slug="unit-1-acids-buffers",
        topic_id="top_grounded",
        topic_slug="buffer-isotonic",
        curriculum_id=LEGACY_CURRICULUM_ID,
        semester=1,
        subject_id="sub_leg_1",
        unit_title="Acids, Bases and Buffers",
        topic_title="Buffer Capacity and Isotonic Solutions",
        review_status="published",
        with_notes=True,
    )
    _seed_unit_topic_version(
        units,
        topics,
        topic_versions,
        unit_id="unit_leg_2",
        unit_slug="unit-2-limit-tests",
        topic_id="top_syllabus_only",
        topic_slug="limit-test-chlorides",
        curriculum_id=LEGACY_CURRICULUM_ID,
        semester=1,
        subject_id="sub_leg_1",
        unit_title="Limit Tests",
        topic_title="Limit Test for Chlorides and Sulphates",
        review_status="draft",
        is_official_syllabus=True,
        verification_status="source_verified",
        with_notes=False,
    )

    # NEP track subject/topic
    _seed_subject(
        subjects,
        subject_id="sub_nep_1",
        curriculum_id=NEP2020_CURRICULUM_ID,
        semester=1,
        code="BP101N",
        name="Human Anatomy and Physiology I (NEP)",
        slug="bp101n-hap",
    )
    _seed_unit_topic_version(
        units,
        topics,
        topic_versions,
        unit_id="unit_nep_1",
        unit_slug="unit-1-cell-org",
        topic_id="top_nep_1",
        topic_slug="epithelial-tissue",
        curriculum_id=NEP2020_CURRICULUM_ID,
        semester=1,
        subject_id="sub_nep_1",
        unit_title="Cellular Organization",
        topic_title="Epithelial Tissue Classification",
        review_status="published",
        with_notes=True,
    )

    _seed_user(users, uid="admin_author", email="author@uv.edu", role="admin")
    _seed_user(users, uid="admin_reviewer", email="reviewer@uv.edu", role="admin")
    _seed_user(users, uid="mod_1", email="mod@uv.edu", role="moderator")
    _seed_user(
        users,
        uid="stu_leg_1",
        email="sleg@uv.edu",
        role="student",
        admission_academic_year="2024-25",
        assigned_curriculum=LEGACY_CURRICULUM_ID,
    )
    _seed_user(
        users,
        uid="stu_nep_1",
        email="snep@uv.edu",
        role="student",
        admission_academic_year="2026-27",
        assigned_curriculum=NEP2020_CURRICULUM_ID,
    )
    return db, gemini_client


def _cleanup_overrides():
    main.app.dependency_overrides.clear()


def test_ai_generation_all_difficulties_batching_targets_and_no_repeat(monkeypatch):
    counter = {"idx": 0}

    def handler(call_num, model, contents, cfg):
        # Inspect prompt difficulty and requested batch count
        diff = "easy" if "difficulty 'easy'" in contents else ("medium" if "difficulty 'medium'" in contents else "hard")
        batch = []
        for _ in range(5):
            counter["idx"] += 1
            batch.append(
                _valid_ai_mcq(
                    stem=f"Pharmacology buffered {diff} question #{counter['idx']} for isotonic solutions?",
                    difficulty=diff,
                    correct_option="B",
                )
            )
        return {"questions": batch}

    db, gemini_client = _build_ai_env(monkeypatch, handler)
    try:
        client = TestClient(main.app)
        headers = {"Authorization": "Bearer valid"}

        # Non-admin blocked cleanly
        _mock_firebase(monkeypatch, uid="stu_leg_1", email="sleg@uv.edu", email_verified=True)
        assert (
            client.post(
                "/api/admin/cms/questions/ai/generate",
                headers=headers,
                json={"curriculum_id": LEGACY_CURRICULUM_ID, "topic_id": "top_grounded"},
            ).status_code
            == 403
        )
        _mock_firebase(monkeypatch, uid="mod_1", email="mod@uv.edu", email_verified=True)
        assert (
            client.get(
                f"/api/admin/cms/questions/overview?curriculum_id={LEGACY_CURRICULUM_ID}",
                headers=headers,
            ).status_code
            == 403
        )

        # Admin sees default 10 / 10 / 5 = 25 target
        _mock_firebase(monkeypatch, uid="admin_author", email="author@uv.edu", email_verified=True)
        ov0 = client.get(
            f"/api/admin/cms/questions/overview?curriculum_id={LEGACY_CURRICULUM_ID}&topic_id=top_grounded",
            headers=headers,
        ).json()
        assert ov0["default_targets"] == {"easy": 10, "medium": 10, "hard": 5, "total": 25}
        assert ov0["topics"][0]["missing"] == {"easy": 10, "medium": 10, "hard": 5, "total": 25}
        assert ov0["topics"][0]["grounding_status"] == "grounded"

        # Generate full missing target (10E + 10M + 5H = 25 across 5 batches of 5) and save as drafts
        gen_res = client.post(
            "/api/admin/cms/questions/ai/generate",
            headers=headers,
            json={
                "curriculum_id": LEGACY_CURRICULUM_ID,
                "topic_id": "top_grounded",
                "save_as_drafts": True,
                "idempotency_key": "fill-topic-grounded-v1",
            },
        )
        assert gen_res.status_code == 200
        body = gen_res.json()
        assert body["status"] == "saved"
        assert body["api_calls_made"] == 5
        assert body["created_count"] == 25
        assert body["grounding_status"] == "grounded"
        assert body["source_review_required"] is False
        assert body["topic_overview"]["ai_draft_count"] == 25
        assert body["topic_overview"]["faculty_draft_count"] == 0
        assert body["topic_overview"]["published_count"] == 0
        assert body["topic_overview"]["missing"]["total"] == 0
        assert all(q["published_version_id"] is None and q["current_review_status"] == "draft" for q in db["practice_questions"].docs)
        assert all("Why other options are incorrect" in v["explanation"] for v in db["question_versions"].docs)
        assert all(v.get("distractor_rationales") for v in db["question_versions"].docs)

        # Calling generate again once target is reached makes 0 Gemini API calls
        before_calls = len(gemini_client.models.calls)
        again_res = client.post(
            "/api/admin/cms/questions/ai/generate",
            headers=headers,
            json={
                "curriculum_id": LEGACY_CURRICULUM_ID,
                "topic_id": "top_grounded",
                "save_as_drafts": True,
            },
        )
        assert again_res.status_code == 200
        assert again_res.json()["status"] == "target_already_met"
        assert again_res.json()["api_calls_made"] == 0
        assert len(gemini_client.models.calls) == before_calls

        # Idempotency key replay also avoids calling Gemini again
        idem_res = client.post(
            "/api/admin/cms/questions/ai/generate",
            headers=headers,
            json={
                "curriculum_id": LEGACY_CURRICULUM_ID,
                "topic_id": "top_grounded",
                "save_as_drafts": True,
                "idempotency_key": "fill-topic-grounded-v1",
            },
        )
        assert idem_res.status_code == 200
        assert idem_res.json()["deduplicated_job"] is True
        assert len(gemini_client.models.calls) == before_calls
    finally:
        _cleanup_overrides()


def test_ai_validation_duplicate_anti_hallucination_and_source_review_flagging(monkeypatch):
    def handler(call_num, model, contents, cfg):
        if call_num == 1:
            return {
                "questions": [
                    # Invalid: duplicate option texts
                    {
                        "stem": "Invalid MCQ with identical options for isotonic tonicity measurement?",
                        "options": [
                            {"key": "A", "text": "Same option"},
                            {"key": "B", "text": "Same option"},
                            {"key": "C", "text": "Option C text"},
                            {"key": "D", "text": "Option D text"},
                        ],
                        "correct_option": "A",
                        "explanation": "Explanation length passes minimum validation requirements here.",
                        "difficulty": "easy",
                    },
                    # Invalid: ambiguous 'All of the above'
                    {
                        "stem": "Invalid MCQ with all of the above choice in chloride limit test?",
                        "options": [
                            {"key": "A", "text": "Silver nitrate"},
                            {"key": "B", "text": "Nitric acid"},
                            {"key": "C", "text": "Distilled water"},
                            {"key": "D", "text": "All of the above"},
                        ],
                        "correct_option": "D",
                        "explanation": "Should be rejected by strict single-best-answer validation.",
                        "difficulty": "easy",
                    },
                    # Invalid: wrong difficulty (hard instead of easy)
                    _valid_ai_mcq(
                        stem="Wrong difficulty easy call returning hard pharmacology question?",
                        difficulty="hard",
                    ),
                    # Valid item 1 (with fabricated external URL that must be stripped + flagged)
                    _valid_ai_mcq(
                        stem="What reagent precipitates chloride ions as silver chloride in the limit test?",
                        difficulty="easy",
                        source_reference="Invented Book p.99 https://fake-pharma-notes.example/ch1",
                    ),
                    # Duplicate of item 1 (near-identical stem)
                    _valid_ai_mcq(
                        stem="What reagent precipitates chloride ions as silver chloride in the limit test",
                        difficulty="easy",
                    ),
                ]
            }
        return {"questions": []}

    db, _ = _build_ai_env(monkeypatch, handler)
    try:
        client = TestClient(main.app)
        headers = {"Authorization": "Bearer valid"}
        _mock_firebase(monkeypatch, uid="admin_author", email="author@uv.edu", email_verified=True)

        # Attached stored_unextracted PDF binary must NOT count as factual source grounding!
        db["curriculum_sources"].docs.append(
            {
                "source_id": "src_unextracted_1",
                "curriculum_id": LEGACY_CURRICULUM_ID,
                "topic_id": "top_syllabus_only",
                "title": "Unextracted PDF Reference",
                "citation": "Remington Ch.4",
                "provenance": "Uploaded official source PDF",
                "extraction_status": "stored_unextracted",
            }
        )

        # Configure custom smaller target on syllabus-only topic
        tgt_res = client.put(
            "/api/admin/cms/topics/top_syllabus_only/practice-targets",
            headers=headers,
            json={
                "curriculum_id": LEGACY_CURRICULUM_ID,
                "easy_target": 2,
                "medium_target": 0,
                "hard_target": 0,
            },
        )
        assert tgt_res.status_code == 200
        assert tgt_res.json()["topic_overview"]["target"] == {"easy": 2, "medium": 0, "hard": 0, "total": 2}
        assert tgt_res.json()["topic_overview"]["grounding_status"] == "needs_source_review"

        # Preview generation keeps valid item 1, rejects 3 malformed items, skips 1 duplicate
        prev_res = client.post(
            "/api/admin/cms/questions/ai/generate",
            headers=headers,
            json={
                "curriculum_id": LEGACY_CURRICULUM_ID,
                "topic_id": "top_syllabus_only",
                "easy_count": 2,
                "medium_count": 0,
                "hard_count": 0,
                "save_as_drafts": False,
            },
        )
        assert prev_res.status_code == 200
        pdata = prev_res.json()
        assert len(pdata["preview_questions"]) == 1
        assert pdata["invalid_count"] == 3
        assert pdata["duplicate_count"] == 1
        assert pdata["grounding_status"] == "needs_source_review"
        assert pdata["source_review_required"] is True
        q_item = pdata["preview_questions"][0]
        assert "fake-pharma-notes" not in (q_item.get("source_attribution") or "")
        assert "fake-pharma-notes" not in (q_item.get("source_url") or "")
        assert q_item["source_review_required"] is True

        # Even if client tries to spoof source_grounding_status='grounded' or fake URL on save-drafts,
        # server forces needs_source_review and strips unverified URLs
        spoofed_preview = [
            {
                **pdata["preview_questions"][0],
                "source_grounding_status": "grounded",
                "source_review_required": False,
                "source_attribution": "Claimed Ref https://unverified-site.example/doc",
                "source_url": "https://unverified-site.example/doc",
            }
        ]
        # Saving preview drafts twice is idempotent (1st saves 1, 2nd skips duplicate cleanly)
        save1 = client.post(
            "/api/admin/cms/questions/ai/save-drafts",
            headers=headers,
            json={
                "curriculum_id": LEGACY_CURRICULUM_ID,
                "topic_id": "top_syllabus_only",
                "job_id": pdata["job_id"],
                "questions": spoofed_preview,
            },
        )
        assert save1.status_code == 200
        assert save1.json()["created_count"] == 1
        assert save1.json()["review_status"] == "draft"
        assert save1.json()["topic_overview"]["source_review_pending_count"] == 1
        saved_q_doc = db["practice_questions"].docs[0]
        assert saved_q_doc["source_grounding_status"] == "needs_source_review"
        assert saved_q_doc["source_review_required"] is True
        assert "unverified-site" not in (saved_q_doc.get("source_attribution") or "")
        assert "unverified-site" not in (saved_q_doc.get("source_url") or "")

        save2 = client.post(
            "/api/admin/cms/questions/ai/save-drafts",
            headers=headers,
            json={
                "curriculum_id": LEGACY_CURRICULUM_ID,
                "topic_id": "top_syllabus_only",
                "job_id": pdata["job_id"],
                "questions": pdata["preview_questions"],
            },
        )
        assert save2.status_code == 200
        assert save2.json()["created_count"] == 0
        assert save2.json()["skipped_duplicate_count"] == 1
        assert len(db["practice_questions"].docs) == 1
    finally:
        _cleanup_overrides()


def test_partial_batch_failure_recovery_and_full_review_to_student_practice_flow(monkeypatch):
    state = {"call": 0}

    def handler(call_num, model, contents, cfg):
        state["call"] += 1
        if call_num == 2:
            raise RuntimeError("Transient upstream Gemini quota timeout")
        offset = call_num * 10
        return {
            "questions": [
                _valid_ai_mcq(
                    stem=f"Unique batch {call_num} buffered solution MCQ #{offset + i} for student practice?",
                    difficulty="easy",
                    correct_option="B",
                )
                for i in range(5)
            ]
        }

    db, gemini_client = _build_ai_env(monkeypatch, handler)
    try:
        client = TestClient(main.app)
        headers = {"Authorization": "Bearer valid"}
        _mock_firebase(monkeypatch, uid="admin_author", email="author@uv.edu", email_verified=True)

        # Configure topic target = 7 Easy (requires 2 batches of 5 + 2)
        assert (
            client.put(
                "/api/admin/cms/topics/top_grounded/practice-targets",
                headers=headers,
                json={
                    "curriculum_id": LEGACY_CURRICULUM_ID,
                    "easy_target": 7,
                    "medium_target": 0,
                    "hard_target": 0,
                },
            ).status_code
            == 200
        )

        # Batch 1 saves 5 drafts; Batch 2 fails -> partial_failure with 5 drafts preserved
        part_res = client.post(
            "/api/admin/cms/questions/ai/generate",
            headers=headers,
            json={
                "curriculum_id": LEGACY_CURRICULUM_ID,
                "topic_id": "top_grounded",
                "save_as_drafts": True,
            },
        )
        assert part_res.status_code == 200
        part = part_res.json()
        assert part["status"] == "partial_failure"
        assert part["created_count"] == 5
        assert len(part["batch_errors"]) == 1
        assert part["topic_overview"]["ai_draft_count"] == 5
        assert part["topic_overview"]["missing"]["easy"] == 2

        # Retry fills ONLY remaining 2 missing Easy questions (total = 7) without duplicates
        retry_res = client.post(
            "/api/admin/cms/questions/ai/generate",
            headers=headers,
            json={
                "curriculum_id": LEGACY_CURRICULUM_ID,
                "topic_id": "top_grounded",
                "save_as_drafts": True,
            },
        )
        assert retry_res.status_code == 200
        ret = retry_res.json()
        assert ret["status"] == "saved"
        assert ret["planned_counts"] == {"easy": 2, "medium": 0, "hard": 0}
        assert ret["created_count"] == 2
        assert ret["topic_overview"]["ai_draft_count"] == 7
        assert ret["topic_overview"]["missing"]["total"] == 0

        # Secondary faculty contribution works alongside AI drafts and shows separately in overview
        fac_res = client.post(
            "/api/admin/cms/questions",
            headers=headers,
            json={
                "curriculum_id": LEGACY_CURRICULUM_ID,
                "topic_id": "top_grounded",
                "difficulty": "medium",
                "source_type": "faculty",
                "content": {
                    "stem": "Which equation relates buffer pH to pKa and salt-to-acid ratio?",
                    "options": [
                        {"key": "A", "text": "Nernst equation"},
                        {"key": "B", "text": "Henderson-Hasselbalch equation"},
                        {"key": "C", "text": "Stokes-Einstein equation"},
                        {"key": "D", "text": "Fick's first law"},
                    ],
                    "correct_option": "B",
                    "explanation": "Henderson-Hasselbalch calculates buffer pH from pKa + log([A-]/[HA]).",
                },
            },
        )
        assert fac_res.status_code == 201

        ov_check = client.get(
            f"/api/admin/cms/questions/overview?curriculum_id={LEGACY_CURRICULUM_ID}&topic_id=top_grounded",
            headers=headers,
        ).json()["topics"][0]
        assert ov_check["ai_draft_count"] == 7
        assert ov_check["faculty_draft_count"] == 1
        assert ov_check["published_count"] == 0

        # Student sees ZERO draft questions before review & publish (both Legacy & NEP tracks!)
        _mock_firebase(monkeypatch, uid="stu_leg_1", email="sleg@uv.edu", email_verified=True)
        stu_cat_before = client.get("/api/practice/catalog", headers=headers).json()
        assert stu_cat_before["total_published_questions"] == 0

        _mock_firebase(monkeypatch, uid="stu_nep_1", email="snep@uv.edu", email_verified=True)
        assert client.get("/api/practice/catalog", headers=headers).json()["total_published_questions"] == 0

        # Independent reviewer approves & publishes ONE AI-generated question -> student sees it automatically!
        ai_q = next(q for q in db["practice_questions"].docs if q["source_type"] == "ai_generated")
        qid = ai_q["question_id"]
        vid = ai_q["current_version_id"]

        _mock_firebase(monkeypatch, uid="admin_author", email="author@uv.edu", email_verified=True)
        assert (
            client.post(
                f"/api/admin/cms/questions/{qid}/versions/{vid}/submit",
                headers=headers,
                json={},
            ).status_code
            == 200
        )

        # Two-person review gate: author cannot approve/publish own AI draft
        assert (
            client.post(
                f"/api/admin/cms/questions/{qid}/versions/{vid}/review",
                headers=headers,
                json={"action": "approve"},
            ).status_code
            == 403
        )

        _mock_firebase(monkeypatch, uid="admin_reviewer", email="reviewer@uv.edu", email_verified=True)
        assert (
            client.post(
                f"/api/admin/cms/questions/{qid}/versions/{vid}/review",
                headers=headers,
                json={"action": "approve", "comment": "Verified accuracy"},
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/api/admin/cms/questions/{qid}/versions/{vid}/publish",
                headers=headers,
                json={"comment": "Publish verified AI question"},
            ).status_code
            == 200
        )

        # Legacy student now sees 1 published question; NEP student still sees 0
        _mock_firebase(monkeypatch, uid="stu_nep_1", email="snep@uv.edu", email_verified=True)
        assert client.get("/api/practice/catalog", headers=headers).json()["total_published_questions"] == 0

        _mock_firebase(monkeypatch, uid="stu_leg_1", email="sleg@uv.edu", email_verified=True)
        stu_cat_after = client.get("/api/practice/catalog", headers=headers).json()
        assert stu_cat_after["total_published_questions"] == 1

        # Student can practice & submit the published AI MCQ cleanly
        sess = client.post(
            "/api/practice/sessions",
            headers=headers,
            json={"topic_id": "top_grounded", "question_count": 1, "mode": "exam"},
        )
        assert sess.status_code == 201
        sid = sess.json()["session_id"]
        sub = client.post(
            f"/api/practice/sessions/{sid}/submit",
            headers=headers,
            json={"answers": {qid: "B"}},
        )
        assert sub.status_code == 200
        assert sub.json()["attempt"]["correct_count"] == 1
        assert sub.json()["attempt"]["accuracy_percent"] == 100.0

        # Jobs audit log records full metadata, grounding status, batch errors & never leaks actor/keys
        _mock_firebase(monkeypatch, uid="admin_author", email="author@uv.edu", email_verified=True)
        jobs_res = client.get(
            f"/api/admin/cms/questions/ai/jobs?curriculum_id={LEGACY_CURRICULUM_ID}",
            headers=headers,
        )
        assert jobs_res.status_code == 200
        jobs = jobs_res.json()["jobs"]
        assert len(jobs) >= 2
        partial_job = next(j for j in jobs if j["status"] == "partial_failure")
        assert partial_job["curriculum_id"] == LEGACY_CURRICULUM_ID
        assert partial_job["subject_name"] == "Pharmaceutical Inorganic Chemistry"
        assert partial_job["unit_title"] == "Acids, Bases and Buffers"
        assert partial_job["topic_title"] == "Buffer Capacity and Isotonic Solutions"
        assert partial_job["generated_count"] == 5
        assert partial_job["created_count"] == 5
        assert partial_job["grounding_status"] == "grounded"
        assert len(partial_job["batch_errors"]) == 1
        assert "actor_uid" not in partial_job
        assert "preview_questions" not in partial_job
        assert "GEMINI_API_KEY" not in json.dumps(jobs)
    finally:
        _cleanup_overrides()


def test_ai_generation_missing_key_and_rate_limit(monkeypatch):
    _build_ai_env(monkeypatch, None)
    try:
        client = TestClient(main.app)
        headers = {"Authorization": "Bearer valid"}
        _mock_firebase(monkeypatch, uid="admin_author", email="author@uv.edu", email_verified=True)

        # Missing GEMINI_API_KEY fails safely with 503 AI_NOT_CONFIGURED
        monkeypatch.setenv("GEMINI_API_KEY", "")
        config.reload_settings()
        no_key = client.post(
            "/api/admin/cms/questions/ai/generate",
            headers=headers,
            json={
                "curriculum_id": LEGACY_CURRICULUM_ID,
                "topic_id": "top_grounded",
                "easy_count": 1,
                "medium_count": 0,
                "hard_count": 0,
            },
        )
        assert no_key.status_code == 503
        assert no_key.json()["detail"]["code"] == "AI_NOT_CONFIGURED"

        # Rate limit enforcement (max 1 call per window)
        db, _ = _build_ai_env(
            monkeypatch,
            lambda c, m, p, cfg: {
                "questions": [
                    _valid_ai_mcq(
                        stem=f"Rate-limit test pharmacology question #{c}?",
                        difficulty="easy",
                    )
                ]
            },
        )
        monkeypatch.setenv("AI_QUESTION_RATE_LIMIT_MAX_CALLS", "1")
        config.reload_settings()

        first = client.post(
            "/api/admin/cms/questions/ai/generate",
            headers=headers,
            json={
                "curriculum_id": LEGACY_CURRICULUM_ID,
                "topic_id": "top_grounded",
                "easy_count": 1,
                "medium_count": 0,
                "hard_count": 0,
                "save_as_drafts": True,
            },
        )
        assert first.status_code == 200

        limited = client.post(
            "/api/admin/cms/questions/ai/generate",
            headers=headers,
            json={
                "curriculum_id": LEGACY_CURRICULUM_ID,
                "topic_id": "top_grounded",
                "easy_count": 1,
                "medium_count": 0,
                "hard_count": 0,
            },
        )
        assert limited.status_code == 429
        assert limited.json()["detail"]["code"] == "AI_RATE_LIMIT_EXCEEDED"
    finally:
        _cleanup_overrides()
