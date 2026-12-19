"""Focused backend tests for Practice Hub Phase 1 (CMS Question Bank, Session Engine, Scoring, Progress & Security)."""

from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timedelta, timezone
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from firebase_admin import auth as firebase_auth
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError, OperationFailure

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import main  # noqa: E402
from app.core import config, security  # noqa: E402
from app.core.indexes import get_practice_index_definitions  # noqa: E402
from app.services.curriculum_service import (  # noqa: E402
    LEGACY_CURRICULUM_ID,
    NEP2020_CURRICULUM_ID,
)
from app.services.identity_service import IdentityService  # noqa: E402
from app.services.practice_service import PracticeService  # noqa: E402
from tests.test_study_hub_api import (  # noqa: E402
    _MemoryCollection,
    _mock_firebase,
    _seed_subject,
    _seed_unit_topic_version,
    _seed_user,
)


def _mcq_payload(
    *,
    stem: str = "Which part of the human body maintains homeostasis via negative feedback?",
    correct_option: str = "B",
) -> dict[str, Any]:
    return {
        "stem": stem,
        "options": [
            {"key": "A", "text": "Only skeletal muscles"},
            {"key": "B", "text": "Hypothalamus and autonomic nervous system"},
            {"key": "C", "text": "Subcutaneous adipocytes alone"},
            {"key": "D", "text": "External keratinized nails"},
        ],
        "correct_option": correct_option,
        "explanation": "The hypothalamus coordinates endocrine and autonomic responses to preserve internal stability.",
    }


class _PracticeCollection(_MemoryCollection):
    """Extends _MemoryCollection with dotted filters/updates, unique keys, and optional tx session."""

    def __init__(self, *, unique_keys: list[tuple[str, ...]] | None = None) -> None:
        super().__init__()
        self._unique_keys = unique_keys or []

    @staticmethod
    def _get_nested(doc: dict[str, Any], dotted_key: str) -> Any:
        cur: Any = doc
        for part in dotted_key.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return None
            cur = cur[part]
        return cur

    @staticmethod
    def _set_nested(doc: dict[str, Any], dotted_key: str, value: Any) -> None:
        parts = dotted_key.split(".")
        cur: dict[str, Any] = doc
        for part in parts[:-1]:
            nxt = cur.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                cur[part] = nxt
            cur = nxt
        cur[parts[-1]] = value

    @staticmethod
    def _unset_nested(doc: dict[str, Any], dotted_key: str) -> None:
        parts = dotted_key.split(".")
        cur: dict[str, Any] = doc
        for part in parts[:-1]:
            nxt = cur.get(part)
            if not isinstance(nxt, dict):
                return
            cur = nxt
        cur.pop(parts[-1], None)

    @classmethod
    def _matches_filter(cls, doc: dict[str, Any], filter_query: dict[str, Any]) -> bool:
        for k, v in filter_query.items():
            actual = cls._get_nested(doc, k) if "." in k else doc.get(k)
            if actual != v:
                return False
        return True

    def _target_docs(self, session: Any = None) -> list[dict[str, Any]]:
        if session is not None and getattr(session, "in_transaction", False):
            return session.get_stage(self)
        return self.docs

    def find(
        self,
        filter_query: dict[str, Any] | None = None,
        projection: dict[str, Any] | None = None,
        *,
        session: Any = None,
    ):
        fq = filter_query or {}
        docs = self._target_docs(session)
        matched = [copy.deepcopy(doc) for doc in docs if self._matches_filter(doc, fq)]
        from tests.test_stage1c4_dual_curriculum import _InMemoryCursor

        return _InMemoryCursor(matched)

    async def find_one(
        self,
        filter_query: dict[str, Any],
        projection: dict[str, Any] | None = None,
        *,
        session: Any = None,
    ) -> dict[str, Any] | None:
        for doc in self._target_docs(session):
            if self._matches_filter(doc, filter_query):
                return copy.deepcopy(doc)
        return None

    async def insert_one(
        self,
        document: dict[str, Any],
        *,
        session: Any = None,
    ):
        target = self._target_docs(session)
        copy_doc = copy.deepcopy(document)
        copy_doc.setdefault("_id", f"doc_{len(target) + 1}")
        for key_tuple in self._unique_keys:
            candidate = tuple(copy_doc.get(k) for k in key_tuple)
            if any(tuple(d.get(k) for k in key_tuple) == candidate for d in target):
                raise DuplicateKeyError(f"Duplicate key on {key_tuple}")
        target.append(copy_doc)
        from tests.test_stage1c4_dual_curriculum import _MockInsertResult

        return _MockInsertResult(copy_doc["_id"])

    async def find_one_and_update(
        self,
        filter_query: dict[str, Any],
        update_doc: dict[str, Any],
        *,
        projection: dict[str, Any] | None = None,
        sort: list[tuple[str, int]] | None = None,
        upsert: bool = False,
        return_document: ReturnDocument = ReturnDocument.AFTER,
        session: Any = None,
    ) -> dict[str, Any] | None:
        self.last_update_ops.append(copy.deepcopy(update_doc))
        target = self._target_docs(session)
        for idx, doc in enumerate(target):
            if self._matches_filter(doc, filter_query):
                before = copy.deepcopy(doc)
                updated = copy.deepcopy(doc)
                for k, v in update_doc.get("$set", {}).items():
                    self._set_nested(updated, k, v)
                for k in update_doc.get("$unset", {}).keys():
                    self._unset_nested(updated, k)
                for k, v in update_doc.get("$addToSet", {}).items():
                    arr = list(updated.get(k) or [])
                    if v not in arr:
                        arr.append(v)
                    updated[k] = arr
                updated = self._truncate_bson_datetimes(updated)
                target[idx] = updated
                if return_document == ReturnDocument.BEFORE:
                    return before
                return copy.deepcopy(updated)
        return None


@pytest.fixture
def practice_env(monkeypatch):
    users = _PracticeCollection()
    subjects = _PracticeCollection()
    units = _PracticeCollection()
    topics = _PracticeCollection()
    topic_versions = _PracticeCollection()
    reviews = _PracticeCollection()
    import_jobs = _PracticeCollection()
    practice_questions = _PracticeCollection()
    question_versions = _PracticeCollection()
    practice_sessions = _PracticeCollection(unique_keys=[("session_id",)])
    practice_attempts = _PracticeCollection(unique_keys=[("attempt_id",), ("session_id",)])
    practice_responses = _PracticeCollection(
        unique_keys=[("response_id",), ("attempt_id", "question_id")]
    )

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
    }

    identity_service = IdentityService(database=db)  # type: ignore[arg-type]
    practice_service = PracticeService(database=db, allow_self_approval=False)  # type: ignore[arg-type]

    main.app.dependency_overrides[security.get_identity_service] = lambda: identity_service
    main.app.dependency_overrides[security.get_practice_service] = lambda: practice_service

    monkeypatch.setenv("APP_ENV", "development")
    config.reload_settings()

    # Seed official PCI subjects/units/topics across BOTH curriculum tracks
    _seed_subject(
        subjects,
        subject_id="sub_leg_bp101t",
        curriculum_id=LEGACY_CURRICULUM_ID,
        semester=1,
        code="BP101T",
        name="Human Anatomy and Physiology I",
        slug="bp101t-hap-1",
    )
    _seed_unit_topic_version(
        units,
        topics,
        topic_versions,
        curriculum_id=LEGACY_CURRICULUM_ID,
        semester=1,
        subject_id="sub_leg_bp101t",
        unit_id="u_leg_1",
        unit_slug="bp101t-unit-1",
        unit_title="Unit I: Introduction to human body",
        topic_id="top_leg_1",
        topic_slug="bp101t-unit-1-syllabus",
        topic_title="Unit I: Introduction to human body",
        review_status="draft",
        with_notes=False,
        is_official_syllabus=True,
    )

    _seed_subject(
        subjects,
        subject_id="sub_nep_bp101t",
        curriculum_id=NEP2020_CURRICULUM_ID,
        semester=1,
        code="BP101T-NEP",
        name="Basics of Python Programming for Pharmaceutical Sciences",
        slug="s1-bp101t-python",
    )
    _seed_unit_topic_version(
        units,
        topics,
        topic_versions,
        curriculum_id=NEP2020_CURRICULUM_ID,
        semester=1,
        subject_id="sub_nep_bp101t",
        unit_id="u_nep_1",
        unit_slug="bp101t-nep-unit-1",
        unit_title="Unit I: Introduction to Python programming",
        topic_id="top_nep_1",
        topic_slug="bp101t-nep-unit-1-syllabus",
        topic_title="Unit I: Introduction to Python programming",
        review_status="draft",
        with_notes=False,
        is_official_syllabus=True,
    )

    _seed_user(
        users,
        uid="admin_author",
        email="author@uv.edu",
        role="admin",
        admission_academic_year="2024-25",
        assigned_curriculum=LEGACY_CURRICULUM_ID,
    )
    _seed_user(
        users,
        uid="admin_reviewer",
        email="reviewer@uv.edu",
        role="admin",
        admission_academic_year="2024-25",
        assigned_curriculum=LEGACY_CURRICULUM_ID,
    )
    _seed_user(
        users,
        uid="mod_1",
        email="mod@uv.edu",
        role="moderator",
        admission_academic_year="2024-25",
        assigned_curriculum=LEGACY_CURRICULUM_ID,
    )
    _seed_user(
        users,
        uid="stu_legacy_1",
        email="legacy@uv.edu",
        role="student",
        admission_academic_year="2024-25",
        assigned_curriculum=LEGACY_CURRICULUM_ID,
    )
    _seed_user(
        users,
        uid="stu_legacy_2",
        email="legacy2@uv.edu",
        role="student",
        admission_academic_year="2024-25",
        assigned_curriculum=LEGACY_CURRICULUM_ID,
    )
    _seed_user(
        users,
        uid="stu_nep_1",
        email="nep@uv.edu",
        role="student",
        admission_academic_year="2026-27",
        assigned_curriculum=NEP2020_CURRICULUM_ID,
    )
    _seed_user(
        users,
        uid="stu_unassigned",
        email="unassigned@uv.edu",
        role="student",
        admission_academic_year=None,
        assigned_curriculum=None,
        assignment_source=None,
    )

    yield db
    main.app.dependency_overrides.clear()


def _create_approve_publish_question(
    client: TestClient,
    monkeypatch,
    *,
    curriculum_id: str,
    topic_id: str,
    stem: str,
    correct_option: str = "B",
    difficulty: str = "medium",
    source_type: str = "faculty",
    publish: bool = True,
) -> tuple[str, str]:
    _mock_firebase(monkeypatch, uid="admin_author", email="author@uv.edu")
    headers = {"Authorization": "Bearer valid"}
    created = client.post(
        "/api/admin/cms/questions",
        headers=headers,
        json={
            "curriculum_id": curriculum_id,
            "topic_id": topic_id,
            "difficulty": difficulty,
            "source_type": source_type,
            "ai_model": "gemini-2.5-flash" if source_type == "ai_generated" else None,
            "content": _mcq_payload(stem=stem, correct_option=correct_option),
        },
    )
    assert created.status_code == 201
    qid = created.json()["question"]["question_id"]
    vid = created.json()["current_version"]["version_id"]
    assert created.json()["question"]["current_review_status"] == "draft"
    assert created.json()["question"]["published_version_id"] is None

    if not publish:
        return qid, vid

    assert (
        client.post(
            f"/api/admin/cms/questions/{qid}/versions/{vid}/submit",
            headers=headers,
            json={"comment": "Ready for review"},
        ).status_code
        == 200
    )
    _mock_firebase(monkeypatch, uid="admin_reviewer", email="reviewer@uv.edu")
    assert (
        client.post(
            f"/api/admin/cms/questions/{qid}/versions/{vid}/review",
            headers=headers,
            json={"action": "approve", "comment": "Clinically accurate"},
        ).status_code
        == 200
    )
    pub = client.post(
        f"/api/admin/cms/questions/{qid}/versions/{vid}/publish",
        headers=headers,
        json={"comment": "Publish to Practice Hub"},
    )
    assert pub.status_code == 200
    assert pub.json()["question"]["published_version_id"] == vid
    return qid, vid


def test_practice_index_definitions_cover_all_five_collections():
    defs = get_practice_index_definitions()
    assert set(defs.keys()) == {
        "practice_questions",
        "question_versions",
        "practice_sessions",
        "practice_attempts",
        "practice_responses",
    }
    ver_idx_names = {idx.document["name"] for idx in defs["question_versions"]}
    assert "idx_question_versions_track_topic_status" in ver_idx_names
    attempt_idx_names = {idx.document["name"] for idx in defs["practice_attempts"]}
    assert "uniq_practice_attempts_session" in attempt_idx_names
    sess_unique = next(
        idx for idx in defs["practice_attempts"] if idx.document["name"] == "uniq_practice_attempts_session"
    )
    assert sess_unique.document.get("unique") is True


def test_practice_auth_email_verification_and_track_guards(practice_env, monkeypatch):
    client = TestClient(main.app)
    # 1. Unauthenticated rejected
    assert client.get("/api/practice/catalog").status_code == 401
    assert client.get("/api/practice/progress").status_code == 401
    assert (
        client.post(
            "/api/practice/sessions",
            json={"topic_id": "top_leg_1", "question_count": 1},
        ).status_code
        == 401
    )

    # 2. Unverified email rejected across all student practice endpoints
    _mock_firebase(monkeypatch, uid="stu_legacy_1", email="legacy@uv.edu", email_verified=False)
    headers = {"Authorization": "Bearer valid"}
    cat_res = client.get("/api/practice/catalog", headers=headers)
    assert cat_res.status_code == 403
    assert cat_res.json()["detail"]["code"] == "EMAIL_VERIFICATION_REQUIRED"

    sess_res = client.post(
        "/api/practice/sessions",
        headers=headers,
        json={"topic_id": "top_leg_1", "question_count": 1},
    )
    assert sess_res.status_code == 403
    assert sess_res.json()["detail"]["code"] == "EMAIL_VERIFICATION_REQUIRED"

    # 3. Missing admission year / curriculum assignment blocked
    _mock_firebase(monkeypatch, uid="stu_unassigned", email="unassigned@uv.edu", email_verified=True)
    unassigned_res = client.get("/api/practice/catalog", headers=headers)
    assert unassigned_res.status_code == 403
    assert unassigned_res.json()["detail"]["code"] == "CURRICULUM_ASSIGNMENT_REQUIRED"

    # 4. Non-admin students and moderators cannot access Admin Question CMS
    for role_uid, role_email in [("stu_legacy_1", "legacy@uv.edu"), ("mod_1", "mod@uv.edu")]:
        _mock_firebase(monkeypatch, uid=role_uid, email=role_email, email_verified=True)
        assert client.get("/api/admin/cms/questions", headers=headers).status_code == 403
        assert (
            client.post(
                "/api/admin/cms/questions",
                headers=headers,
                json={
                    "curriculum_id": LEGACY_CURRICULUM_ID,
                    "topic_id": "top_leg_1",
                    "content": _mcq_payload(),
                },
            ).status_code
            == 403
        )


def test_question_cms_lifecycle_ai_draft_isolation_and_bulk_import(practice_env, monkeypatch):
    client = TestClient(main.app)
    headers = {"Authorization": "Bearer valid"}

    # Cross-track topic linkage must fail
    _mock_firebase(monkeypatch, uid="admin_author", email="author@uv.edu")
    cross_res = client.post(
        "/api/admin/cms/questions",
        headers=headers,
        json={
            "curriculum_id": LEGACY_CURRICULUM_ID,
            "topic_id": "top_nep_1",
            "content": _mcq_payload(),
        },
    )
    assert cross_res.status_code == 422

    # Create AI-generated draft question -> remains draft & blocked from self-approval
    ai_q_res = client.post(
        "/api/admin/cms/questions",
        headers=headers,
        json={
            "curriculum_id": LEGACY_CURRICULUM_ID,
            "topic_id": "top_leg_1",
            "source_type": "ai_generated",
            "ai_model": "gemini-2.5-flash",
            "difficulty": "hard",
            "content": _mcq_payload(stem="AI draft question on anatomical planes and sections?"),
        },
    )
    assert ai_q_res.status_code == 201
    ai_qid = ai_q_res.json()["question"]["question_id"]
    ai_vid = ai_q_res.json()["current_version"]["version_id"]
    assert ai_q_res.json()["question"]["current_review_status"] == "draft"
    assert ai_q_res.json()["question"]["published_version_id"] is None

    # Cannot publish unapproved draft directly
    assert (
        client.post(
            f"/api/admin/cms/questions/{ai_qid}/versions/{ai_vid}/publish",
            headers=headers,
            json={},
        ).status_code
        == 422
    )

    # Submit and confirm author cannot self-approve
    assert (
        client.post(
            f"/api/admin/cms/questions/{ai_qid}/versions/{ai_vid}/submit",
            headers=headers,
            json={},
        ).status_code
        == 200
    )
    self_app = client.post(
        f"/api/admin/cms/questions/{ai_qid}/versions/{ai_vid}/review",
        headers=headers,
        json={"action": "approve"},
    )
    assert self_app.status_code == 403
    assert self_app.json()["detail"]["code"] == "SELF_APPROVAL_FORBIDDEN"

    # Bulk JSON import creates drafts ONLY
    bulk_preview = client.post(
        "/api/admin/cms/questions/import/json",
        headers=headers,
        json={
            "curriculum_id": LEGACY_CURRICULUM_ID,
            "mode": "preview",
            "questions": [
                {
                    "topic_id": "top_leg_1",
                    "difficulty": "easy",
                    "source_type": "ai_generated",
                    **_mcq_payload(stem="Bulk imported AI draft question on cell organelles?"),
                }
            ],
        },
    )
    assert bulk_preview.status_code == 200
    assert bulk_preview.json()["committed"] is False
    assert bulk_preview.json()["review_status_on_import"] == "draft"

    bulk_commit = client.post(
        "/api/admin/cms/questions/import/json",
        headers=headers,
        json={
            "curriculum_id": LEGACY_CURRICULUM_ID,
            "mode": "commit",
            "questions": [
                {
                    "topic_id": "top_leg_1",
                    "difficulty": "easy",
                    "source_type": "ai_generated",
                    **_mcq_payload(stem="Bulk imported AI draft question on cell organelles?"),
                }
            ],
        },
    )
    assert bulk_commit.status_code == 200
    assert bulk_commit.json()["committed"] is True
    assert bulk_commit.json()["summary"]["created"] == 1

    # Verified Legacy student still sees ZERO eligible questions until review+publish!
    _mock_firebase(monkeypatch, uid="stu_legacy_1", email="legacy@uv.edu", email_verified=True)
    cat = client.get("/api/practice/catalog", headers=headers)
    assert cat.status_code == 200
    assert cat.json()["total_published_questions"] == 0
    no_q_sess = client.post(
        "/api/practice/sessions",
        headers=headers,
        json={"topic_id": "top_leg_1", "question_count": 1},
    )
    assert no_q_sess.status_code == 422
    assert no_q_sess.json()["detail"]["code"] == "NO_PUBLISHED_QUESTIONS"

    # Distinct reviewer approves & publishes ONE question, then author edits v2 draft
    q1_id, q1_v1 = _create_approve_publish_question(
        client,
        monkeypatch,
        curriculum_id=LEGACY_CURRICULUM_ID,
        topic_id="top_leg_1",
        stem="Which organelle synthesizes ATP via oxidative phosphorylation?",
        correct_option="B",
        publish=True,
    )
    _mock_firebase(monkeypatch, uid="admin_author", email="author@uv.edu")
    edit_res = client.put(
        f"/api/admin/cms/questions/{q1_id}",
        headers=headers,
        json={
            "content": _mcq_payload(
                stem="DRAFT v2 UNPUBLISHED STEM MUST NOT APPEAR IN PRACTICE",
                correct_option="C",
            ),
            "change_summary": "Draft revision v2",
        },
    )
    assert edit_res.status_code == 200
    assert edit_res.json()["created_new_version"] is True
    assert edit_res.json()["question"]["published_version_id"] == q1_v1

    # Student sees ONLY published v1 question (NOT v2 draft, NOT in_review AI draft, NOT bulk AI draft)
    _mock_firebase(monkeypatch, uid="stu_legacy_1", email="legacy@uv.edu", email_verified=True)
    cat_after = client.get("/api/practice/catalog", headers=headers)
    assert cat_after.json()["total_published_questions"] == 1
    sess = client.post(
        "/api/practice/sessions",
        headers=headers,
        json={"topic_id": "top_leg_1", "question_count": 1, "mode": "exam"},
    )
    assert sess.status_code == 201
    q_delivered = sess.json()["questions"][0]
    assert q_delivered["versionId"] == q1_v1
    assert "DRAFT v2 UNPUBLISHED" not in q_delivered["stem"]


def test_practice_session_scoring_isolation_no_leak_and_duplicate_prevention(
    practice_env, monkeypatch
):
    client = TestClient(main.app)
    headers = {"Authorization": "Bearer valid"}

    # Seed 2 published Legacy questions + 1 published NEP question
    q_leg_1, _ = _create_approve_publish_question(
        client,
        monkeypatch,
        curriculum_id=LEGACY_CURRICULUM_ID,
        topic_id="top_leg_1",
        stem="Legacy Q1: Structural level above tissue?",
        correct_option="B",
        difficulty="easy",
        publish=True,
    )
    q_leg_2, _ = _create_approve_publish_question(
        client,
        monkeypatch,
        curriculum_id=LEGACY_CURRICULUM_ID,
        topic_id="top_leg_1",
        stem="Legacy Q2: Autocrine signaling acts on which cell?",
        correct_option="A",
        difficulty="medium",
        source_type="ai_generated",
        publish=True,
    )
    _create_approve_publish_question(
        client,
        monkeypatch,
        curriculum_id=NEP2020_CURRICULUM_ID,
        topic_id="top_nep_1",
        stem="NEP Q1: Mutable sequence type in Python?",
        correct_option="D",
        publish=True,
    )

    # 1. Curriculum-track isolation: Legacy student cannot start a session on NEP topic
    _mock_firebase(monkeypatch, uid="stu_legacy_1", email="legacy@uv.edu", email_verified=True)
    assert (
        client.post(
            "/api/practice/sessions",
            headers=headers,
            json={"topic_id": "top_nep_1", "question_count": 1},
        ).status_code
        == 422
    )

    # Requesting more questions than exist fails cleanly
    assert (
        client.post(
            "/api/practice/sessions",
            headers=headers,
            json={"topic_id": "top_leg_1", "question_count": 5},
        ).status_code
        == 422
    )

    # 2. Start Exam Mode session & confirm NO answer/explanation leakage
    sess_res = client.post(
        "/api/practice/sessions",
        headers=headers,
        json={"topic_id": "top_leg_1", "question_count": 2, "mode": "exam"},
    )
    assert sess_res.status_code == 201
    sess_data = sess_res.json()
    session_id = sess_data["session_id"]
    raw_sess_json = json.dumps(sess_data)
    assert "correct_option" not in raw_sess_json
    assert "correctOption" not in raw_sess_json
    assert "explanation" not in raw_sess_json
    assert "admin_author" not in raw_sess_json
    assert "admin_reviewer" not in raw_sess_json

    # Save and change answer before submission; exam mode ignores reveal_feedback=True
    ans1 = client.put(
        f"/api/practice/sessions/{session_id}/answer",
        headers=headers,
        json={"question_id": q_leg_1, "selected_option": "C", "reveal_feedback": True},
    )
    assert ans1.status_code == 200
    assert ans1.json()["feedback"] is None
    assert "correct_option" not in json.dumps(ans1.json())

    # Change Q1 answer from C to B (correct), leave Q2 as C (wrong)
    ans1_change = client.put(
        f"/api/practice/sessions/{session_id}/answer",
        headers=headers,
        json={"question_id": q_leg_1, "selected_option": "B"},
    )
    assert ans1_change.status_code == 200
    assert ans1_change.json()["selected_option"] == "B"

    # Resumed Exam Mode session (before AND after submission) NEVER exposes correct answers or explanations
    resumed_exam = client.get(f"/api/practice/sessions/{session_id}", headers=headers)
    assert resumed_exam.status_code == 200
    assert "correct_option" not in json.dumps(resumed_exam.json())
    assert "correctOption" not in json.dumps(resumed_exam.json())
    assert "explanation" not in json.dumps(resumed_exam.json())
    resumed_q1 = next(q for q in resumed_exam.json()["questions"] if q["questionId"] == q_leg_1)
    assert resumed_q1["selectedOption"] == "B"

    # Cross-user IDOR blocked: another student on same track cannot view/modify/submit
    _mock_firebase(monkeypatch, uid="stu_legacy_2", email="legacy2@uv.edu", email_verified=True)
    assert client.get(f"/api/practice/sessions/{session_id}", headers=headers).status_code == 404
    assert (
        client.post(
            f"/api/practice/sessions/{session_id}/submit",
            headers=headers,
            json={},
        ).status_code
        == 404
    )

    # Reject client-supplied score tampering on submit (extra="forbid")
    _mock_firebase(monkeypatch, uid="stu_legacy_1", email="legacy@uv.edu", email_verified=True)
    tampered = client.post(
        f"/api/practice/sessions/{session_id}/submit",
        headers=headers,
        json={"score": 100},
    )
    assert tampered.status_code == 422

    # Submit cleanly -> Backend scores deterministically (Q1=B correct, Q2=C wrong -> 1/2 = 50.0%)
    submit_res = client.post(
        f"/api/practice/sessions/{session_id}/submit",
        headers=headers,
        json={"answers": {q_leg_1: "B", q_leg_2: "C"}},
    )
    assert submit_res.status_code == 200
    result = submit_res.json()
    att = result["attempt"]
    attempt_id = att["attempt_id"]
    assert att["total_questions"] == 2
    assert att["correct_count"] == 1
    assert att["incorrect_count"] == 1
    assert att["accuracy_percent"] == 50.0
    assert len(result["responses"]) == 2
    assert all(r["explanation"] for r in result["responses"])

    # Duplicate submission prevented (409 DUPLICATE_SUBMISSION)
    dup_res = client.post(
        f"/api/practice/sessions/{session_id}/submit",
        headers=headers,
        json={},
    )
    assert dup_res.status_code == 409
    assert dup_res.json()["detail"]["code"] == "DUPLICATE_SUBMISSION"

    # Attempt review accessible to owner and blocked for other student
    assert client.get(f"/api/practice/attempts/{attempt_id}", headers=headers).status_code == 200
    _mock_firebase(monkeypatch, uid="stu_legacy_2", email="legacy2@uv.edu", email_verified=True)
    assert client.get(f"/api/practice/attempts/{attempt_id}", headers=headers).status_code == 404

    # 3. Immediate Feedback Mode: allows reveal once, locks post-reveal edits
    _mock_firebase(monkeypatch, uid="stu_legacy_1", email="legacy@uv.edu", email_verified=True)
    fb_sess = client.post(
        "/api/practice/sessions",
        headers=headers,
        json={
            "topic_id": "top_leg_1",
            "question_count": 2,
            "mode": "immediate_feedback",
        },
    ).json()
    fb_sid = fb_sess["session_id"]

    fb_check = client.put(
        f"/api/practice/sessions/{fb_sid}/answer",
        headers=headers,
        json={"question_id": q_leg_2, "selected_option": "D", "reveal_feedback": True},
    )
    assert fb_check.status_code == 200
    assert fb_check.json()["feedback"]["revealed"] is True
    assert fb_check.json()["feedback"]["is_correct"] is False
    assert fb_check.json()["feedback"]["correct_option"] == "A"

    # Resumed Immediate Feedback session reveals ONLY checked question (Q2); Q1 stays unrevealed!
    resumed_fb = client.get(f"/api/practice/sessions/{fb_sid}", headers=headers)
    assert resumed_fb.status_code == 200
    res_q1 = next(q for q in resumed_fb.json()["questions"] if q["questionId"] == q_leg_1)
    res_q2 = next(q for q in resumed_fb.json()["questions"] if q["questionId"] == q_leg_2)
    assert res_q1["feedback"] is None
    assert res_q2["feedback"]["revealed"] is True
    assert res_q2["feedback"]["correct_option"] == "A"
    assert "explanation" not in json.dumps(res_q1)

    # Cannot change checked question after feedback revealed
    rechange = client.put(
        f"/api/practice/sessions/{fb_sid}/answer",
        headers=headers,
        json={"question_id": q_leg_2, "selected_option": "A"},
    )
    assert rechange.status_code == 422
    assert rechange.json()["detail"]["code"] == "QUESTION_ALREADY_CHECKED"

    # Even if client tries to send Q2="A" on submit, locked Q2 stays "D" (scored honestly!)
    fb_submit = client.post(
        f"/api/practice/sessions/{fb_sid}/submit",
        headers=headers,
        json={"answers": {q_leg_1: "B", q_leg_2: "A"}},
    )
    assert fb_submit.status_code == 200
    assert fb_submit.json()["attempt"]["correct_count"] == 1
    assert fb_submit.json()["attempt"]["accuracy_percent"] == 50.0

    # 4. Progress persistence & track isolation
    prog = client.get("/api/practice/progress", headers=headers)
    assert prog.status_code == 200
    p_data = prog.json()
    assert p_data["curriculum_id"] == LEGACY_CURRICULUM_ID
    assert p_data["overall"]["total_attempts"] == 2
    assert p_data["overall"]["questions_attempted"] == 4
    assert p_data["overall"]["correct_count"] == 2
    assert p_data["overall"]["incorrect_count"] == 2
    assert p_data["overall"]["accuracy_percent"] == 50.0
    assert len(p_data["by_subject"]) == 1
    assert p_data["by_subject"][0]["subject_code"] == "BP101T"
    assert len(p_data["by_topic"]) == 1
    assert len(p_data["recent_attempts"]) == 2

    # NEP student sees ONLY NEP catalog and empty NEP progress
    _mock_firebase(monkeypatch, uid="stu_nep_1", email="nep@uv.edu", email_verified=True)
    nep_cat = client.get("/api/practice/catalog", headers=headers)
    assert nep_cat.status_code == 200
    assert nep_cat.json()["curriculum_id"] == NEP2020_CURRICULUM_ID
    assert nep_cat.json()["total_published_questions"] == 1
    nep_prog = client.get("/api/practice/progress", headers=headers)
    assert nep_prog.status_code == 200
    assert nep_prog.json()["overall"]["total_attempts"] == 0


def test_concurrent_answer_saves_and_duplicate_submissions(practice_env, monkeypatch):
    client = TestClient(main.app)
    q1, _ = _create_approve_publish_question(
        client,
        monkeypatch,
        curriculum_id=LEGACY_CURRICULUM_ID,
        topic_id="top_leg_1",
        stem="Concurrent Q1: Normal arterial blood pH lower bound?",
        correct_option="B",
        publish=True,
    )
    q2, _ = _create_approve_publish_question(
        client,
        monkeypatch,
        curriculum_id=LEGACY_CURRICULUM_ID,
        topic_id="top_leg_1",
        stem="Concurrent Q2: Primary intracellular cation?",
        correct_option="A",
        publish=True,
    )

    _mock_firebase(monkeypatch, uid="stu_legacy_1", email="legacy@uv.edu", email_verified=True)
    sess = client.post(
        "/api/practice/sessions",
        headers={"Authorization": "Bearer valid"},
        json={"topic_id": "top_leg_1", "question_count": 2, "mode": "exam"},
    ).json()
    sid = sess["session_id"]

    practice_service = practice_env and main.app.dependency_overrides[security.get_practice_service]()

    async def _run_concurrent_ops():
        # Interleaved concurrent saves on distinct questions must not clobber each other
        await asyncio.gather(
            practice_service.save_answer(
                firebase_uid="stu_legacy_1",
                curriculum_id=LEGACY_CURRICULUM_ID,
                session_id=sid,
                question_id=q1,
                selected_option="B",
            ),
            practice_service.save_answer(
                firebase_uid="stu_legacy_1",
                curriculum_id=LEGACY_CURRICULUM_ID,
                session_id=sid,
                question_id=q2,
                selected_option="A",
            ),
        )
        resumed = await practice_service.get_session(
            firebase_uid="stu_legacy_1",
            curriculum_id=LEGACY_CURRICULUM_ID,
            session_id=sid,
        )
        sel_map = {q["questionId"]: q["selectedOption"] for q in resumed["questions"]}
        assert sel_map == {q1: "B", q2: "A"}

        # Concurrent submit_session calls must allow exactly one success + duplicate rejection
        outcomes = await asyncio.gather(
            practice_service.submit_session(
                firebase_uid="stu_legacy_1",
                curriculum_id=LEGACY_CURRICULUM_ID,
                session_id=sid,
            ),
            practice_service.submit_session(
                firebase_uid="stu_legacy_1",
                curriculum_id=LEGACY_CURRICULUM_ID,
                session_id=sid,
            ),
            return_exceptions=True,
        )
        successes = [o for o in outcomes if not isinstance(o, Exception)]
        failures = [o for o in outcomes if isinstance(o, Exception)]
        assert len(successes) == 1
        assert len(failures) == 1
        assert getattr(failures[0], "code", None) == "DUPLICATE_SUBMISSION"
        assert successes[0]["attempt"]["correct_count"] == 2
        assert len(practice_env["practice_attempts"].docs) == 1
        assert len(practice_env["practice_responses"].docs) == 2

    asyncio.run(_run_concurrent_ops())


def test_submission_recovery_after_attempt_persistence_failure(practice_env, monkeypatch):
    client = TestClient(main.app)
    headers = {"Authorization": "Bearer valid"}
    q1, _ = _create_approve_publish_question(
        client,
        monkeypatch,
        curriculum_id=LEGACY_CURRICULUM_ID,
        topic_id="top_leg_1",
        stem="Retry Q1: Normal arterial blood pH lower bound?",
        correct_option="B",
        publish=True,
    )
    q2, _ = _create_approve_publish_question(
        client,
        monkeypatch,
        curriculum_id=LEGACY_CURRICULUM_ID,
        topic_id="top_leg_1",
        stem="Retry Q2: Primary intracellular cation?",
        correct_option="A",
        publish=True,
    )

    _mock_firebase(monkeypatch, uid="stu_legacy_1", email="legacy@uv.edu", email_verified=True)
    sess = client.post(
        "/api/practice/sessions",
        headers=headers,
        json={"topic_id": "top_leg_1", "question_count": 2, "mode": "exam"},
    ).json()
    sid = sess["session_id"]

    assert (
        client.put(
            f"/api/practice/sessions/{sid}/answer",
            headers=headers,
            json={"question_id": q1, "selected_option": "B"},
        ).status_code
        == 200
    )

    from pymongo.errors import PyMongoError

    attempts_col = practice_env["practice_attempts"]
    orig_insert_one = attempts_col.insert_one
    fail_once = {"pending": True}

    async def failing_attempt_insert(document, *, session=None):
        if fail_once["pending"]:
            fail_once["pending"] = False
            raise PyMongoError("Simulated transient attempt write failure")
        return await orig_insert_one(document, session=session)

    monkeypatch.setattr(attempts_col, "insert_one", failing_attempt_insert)

    failed_res = client.post(
        f"/api/practice/sessions/{sid}/submit",
        headers=headers,
        json={"answers": {q2: "A"}},
    )
    assert failed_res.status_code == 503
    assert failed_res.json()["detail"]["code"] == "DB_UNAVAILABLE"

    # Session must NOT be marked 'submitted' without attempt & responses!
    stored_sess = practice_env["practice_sessions"].docs[0]
    assert stored_sess["status"] == "submitting"
    assert stored_sess["submission_lock"]["failed_at"] is not None
    assert len(practice_env["practice_attempts"].docs) == 0
    assert len(practice_env["practice_responses"].docs) == 0

    # Retrying submit (even with empty body) recovers the exact canonical submitted answers
    retry_res = client.post(
        f"/api/practice/sessions/{sid}/submit",
        headers=headers,
        json={},
    )
    assert retry_res.status_code == 200
    body = retry_res.json()
    assert body["attempt"]["correct_count"] == 2
    assert body["attempt"]["accuracy_percent"] == 100.0
    assert len(body["responses"]) == 2
    assert len(practice_env["practice_attempts"].docs) == 1
    assert len(practice_env["practice_responses"].docs) == 2

    final_sess = practice_env["practice_sessions"].docs[0]
    assert final_sess["status"] == "submitted"
    assert "submission_lock" not in final_sess

    # Repeated submit after full completion returns 409 DUPLICATE_SUBMISSION
    dup_res = client.post(f"/api/practice/sessions/{sid}/submit", headers=headers, json={})
    assert dup_res.status_code == 409
    assert dup_res.json()["detail"]["code"] == "DUPLICATE_SUBMISSION"
    assert len(practice_env["practice_attempts"].docs) == 1
    assert len(practice_env["practice_responses"].docs) == 2


def test_submission_recovery_after_partial_response_persistence_failure(practice_env, monkeypatch):
    client = TestClient(main.app)
    headers = {"Authorization": "Bearer valid"}
    q1, _ = _create_approve_publish_question(
        client,
        monkeypatch,
        curriculum_id=LEGACY_CURRICULUM_ID,
        topic_id="top_leg_1",
        stem="Partial Q1: Normal arterial blood pH lower bound?",
        correct_option="B",
        publish=True,
    )
    q2, _ = _create_approve_publish_question(
        client,
        monkeypatch,
        curriculum_id=LEGACY_CURRICULUM_ID,
        topic_id="top_leg_1",
        stem="Partial Q2: Primary intracellular cation?",
        correct_option="A",
        publish=True,
    )

    _mock_firebase(monkeypatch, uid="stu_legacy_1", email="legacy@uv.edu", email_verified=True)
    sess = client.post(
        "/api/practice/sessions",
        headers=headers,
        json={"topic_id": "top_leg_1", "question_count": 2, "mode": "exam"},
    ).json()
    sid = sess["session_id"]

    from pymongo.errors import PyMongoError

    responses_col = practice_env["practice_responses"]
    orig_resp_insert = responses_col.insert_one
    insert_calls = {"count": 0}

    async def fail_second_response(document, *, session=None):
        insert_calls["count"] += 1
        if insert_calls["count"] == 2:
            raise PyMongoError("Simulated failure after response #1")
        return await orig_resp_insert(document, session=session)

    monkeypatch.setattr(responses_col, "insert_one", fail_second_response)

    failed_res = client.post(
        f"/api/practice/sessions/{sid}/submit",
        headers=headers,
        json={"answers": {q1: "B", q2: "D"}},
    )
    assert failed_res.status_code == 503

    # Verify partial state: attempt + 1 response exist, session stays 'submitting'
    assert practice_env["practice_sessions"].docs[0]["status"] == "submitting"
    assert len(practice_env["practice_attempts"].docs) == 1
    assert len(practice_env["practice_responses"].docs) == 1
    first_resp_id = practice_env["practice_responses"].docs[0]["response_id"]
    attempt_id = practice_env["practice_attempts"].docs[0]["attempt_id"]

    # Recovery via GET /session heals missing response #2 while preserving exam non-leakage
    resumed = client.get(f"/api/practice/sessions/{sid}", headers=headers)
    assert resumed.status_code == 200
    resumed_data = resumed.json()
    assert resumed_data["status"] == "submitted"
    assert resumed_data["attempt_id"] == attempt_id
    assert "correctOption" not in json.dumps(resumed_data)
    assert "explanation" not in json.dumps(resumed_data)

    # First response was neither duplicated nor overwritten; total responses == 2
    assert len(practice_env["practice_attempts"].docs) == 1
    assert len(practice_env["practice_responses"].docs) == 2
    assert any(
        r["response_id"] == first_resp_id for r in practice_env["practice_responses"].docs
    )

    # Repeated submit fails with 409; attempt review shows consistent final score & responses
    dup = client.post(f"/api/practice/sessions/{sid}/submit", headers=headers, json={})
    assert dup.status_code == 409

    attempt_res = client.get(f"/api/practice/attempts/{attempt_id}", headers=headers)
    assert attempt_res.status_code == 200
    att_body = attempt_res.json()
    assert att_body["attempt"]["correct_count"] == 1
    assert att_body["attempt"]["incorrect_count"] == 1
    assert att_body["attempt"]["accuracy_percent"] == 50.0
    assert len(att_body["responses"]) == 2


class _FakeTxSession:
    def __init__(self, collections_by_obj: dict[int, _PracticeCollection], *, standalone: bool = False):
        self._cols = collections_by_obj
        self._standalone = standalone
        self.in_transaction = False
        self._staged: dict[int, list[dict[str, Any]]] = {}
        self.committed_count = 0
        self.aborted_count = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get_stage(self, col: _PracticeCollection) -> list[dict[str, Any]]:
        cid = id(col)
        if cid not in self._staged:
            self._staged[cid] = copy.deepcopy(col.docs)
        return self._staged[cid]

    async def with_transaction(self, callback):
        if self._standalone:
            raise OperationFailure(
                "Transaction numbers are only allowed on a replica set member or mongos",
                code=20,
            )
        self._staged = {}
        self.in_transaction = True
        try:
            result = await callback(self)
            for cid, staged_docs in self._staged.items():
                self._cols[cid].docs = staged_docs
            self.committed_count += 1
            return result
        except Exception:
            self._staged = {}
            self.aborted_count += 1
            raise
        finally:
            self.in_transaction = False


class _FakeTxClient:
    def __init__(self, db: dict[str, _PracticeCollection], *, standalone: bool = False):
        self._cols = {id(c): c for c in db.values()}
        self._standalone = standalone
        self.sessions_created: list[_FakeTxSession] = []

    def start_session(self):
        sess = _FakeTxSession(self._cols, standalone=self._standalone)
        self.sessions_created.append(sess)
        return sess


class _FakeTxDatabase:
    def __init__(self, db: dict[str, _PracticeCollection], *, standalone: bool = False):
        self._db = db
        self.client = _FakeTxClient(db, standalone=standalone)

    def __getitem__(self, name: str) -> _PracticeCollection:
        return self._db[name]


def test_mongodb_transaction_rollback_and_standalone_fallback(practice_env, monkeypatch):
    client = TestClient(main.app)
    headers = {"Authorization": "Bearer valid"}
    q1, _ = _create_approve_publish_question(
        client,
        monkeypatch,
        curriculum_id=LEGACY_CURRICULUM_ID,
        topic_id="top_leg_1",
        stem="Tx Q1: Normal arterial blood pH lower bound?",
        correct_option="B",
        publish=True,
    )
    q2, _ = _create_approve_publish_question(
        client,
        monkeypatch,
        curriculum_id=LEGACY_CURRICULUM_ID,
        topic_id="top_leg_1",
        stem="Tx Q2: Primary intracellular cation?",
        correct_option="A",
        publish=True,
    )

    _mock_firebase(monkeypatch, uid="stu_legacy_1", email="legacy@uv.edu", email_verified=True)

    # A. Replica-set transaction mode: abort rolls back partial writes cleanly
    tx_db = _FakeTxDatabase(practice_env, standalone=False)
    tx_service = PracticeService(database=tx_db, allow_self_approval=False)  # type: ignore[arg-type]
    main.app.dependency_overrides[security.get_practice_service] = lambda: tx_service

    sess1 = client.post(
        "/api/practice/sessions",
        headers=headers,
        json={"topic_id": "top_leg_1", "question_count": 2, "mode": "exam"},
    ).json()
    sid1 = sess1["session_id"]

    from pymongo.errors import PyMongoError

    resp_col = practice_env["practice_responses"]
    orig_resp_insert = resp_col.insert_one
    calls = {"n": 0}

    async def tx_fail_second_resp(document, *, session=None):
        calls["n"] += 1
        if calls["n"] == 2:
            raise PyMongoError("Simulated failure before tx commit")
        return await orig_resp_insert(document, session=session)

    monkeypatch.setattr(resp_col, "insert_one", tx_fail_second_resp)

    fail_tx = client.post(
        f"/api/practice/sessions/{sid1}/submit",
        headers=headers,
        json={"answers": {q1: "B", q2: "A"}},
    )
    assert fail_tx.status_code == 503
    assert tx_db.client.sessions_created[-1].aborted_count == 1
    assert len(practice_env["practice_attempts"].docs) == 0
    assert len(practice_env["practice_responses"].docs) == 0
    assert practice_env["practice_sessions"].docs[0]["status"] == "submitting"

    ok_tx = client.post(f"/api/practice/sessions/{sid1}/submit", headers=headers, json={})
    assert ok_tx.status_code == 200
    assert tx_db.client.sessions_created[-1].committed_count == 1
    assert len(practice_env["practice_attempts"].docs) == 1
    assert len(practice_env["practice_responses"].docs) == 2
    assert practice_env["practice_sessions"].docs[0]["status"] == "submitted"

    # B. Standalone fallback when MongoDB rejects transactions (code=20)
    standalone_db = _FakeTxDatabase(practice_env, standalone=True)
    standalone_service = PracticeService(database=standalone_db, allow_self_approval=False)  # type: ignore[arg-type]
    main.app.dependency_overrides[security.get_practice_service] = lambda: standalone_service

    sess2 = client.post(
        "/api/practice/sessions",
        headers=headers,
        json={"topic_id": "top_leg_1", "question_count": 2, "mode": "exam"},
    ).json()
    ok_fallback = client.post(
        f"/api/practice/sessions/{sess2['session_id']}/submit",
        headers=headers,
        json={"answers": {q1: "B", q2: "C"}},
    )
    assert ok_fallback.status_code == 200
    assert ok_fallback.json()["attempt"]["correct_count"] == 1
    assert len(practice_env["practice_attempts"].docs) == 2
    assert len(practice_env["practice_responses"].docs) == 4


def test_concurrent_answer_submit_race_and_stale_progress_recovery(practice_env, monkeypatch):
    client = TestClient(main.app)
    headers = {"Authorization": "Bearer valid"}
    q1, _ = _create_approve_publish_question(
        client,
        monkeypatch,
        curriculum_id=LEGACY_CURRICULUM_ID,
        topic_id="top_leg_1",
        stem="Race Q1: Normal arterial blood pH lower bound?",
        correct_option="B",
        publish=True,
    )
    q2, _ = _create_approve_publish_question(
        client,
        monkeypatch,
        curriculum_id=LEGACY_CURRICULUM_ID,
        topic_id="top_leg_1",
        stem="Race Q2: Primary intracellular cation?",
        correct_option="A",
        publish=True,
    )

    _mock_firebase(monkeypatch, uid="stu_legacy_1", email="legacy@uv.edu", email_verified=True)
    practice_service = main.app.dependency_overrides[security.get_practice_service]()

    async def _run_races():
        # Race 1: save_answer wins before submit_session locks -> accepted answer is scored
        s1 = await practice_service.create_session(
            firebase_uid="stu_legacy_1",
            curriculum_id=LEGACY_CURRICULUM_ID,
            topic_id="top_leg_1",
            question_count=2,
            mode="exam",
        )
        sid1 = s1["session_id"]
        await practice_service.save_answer(
            firebase_uid="stu_legacy_1",
            curriculum_id=LEGACY_CURRICULUM_ID,
            session_id=sid1,
            question_id=q1,
            selected_option="B",
        )

        async def _submit_slightly_after():
            await asyncio.sleep(0.01)
            return await practice_service.submit_session(
                firebase_uid="stu_legacy_1",
                curriculum_id=LEGACY_CURRICULUM_ID,
                session_id=sid1,
            )

        save_res, sub_res = await asyncio.gather(
            practice_service.save_answer(
                firebase_uid="stu_legacy_1",
                curriculum_id=LEGACY_CURRICULUM_ID,
                session_id=sid1,
                question_id=q2,
                selected_option="A",
            ),
            _submit_slightly_after(),
        )
        assert save_res["selected_option"] == "A"
        assert sub_res["attempt"]["correct_count"] == 2
        assert sub_res["attempt"]["accuracy_percent"] == 100.0

        # Race 2: submit_session locks 'submitting' before save_answer updates -> save_answer fails closed
        s2 = await practice_service.create_session(
            firebase_uid="stu_legacy_1",
            curriculum_id=LEGACY_CURRICULUM_ID,
            topic_id="top_leg_1",
            question_count=2,
            mode="exam",
        )
        sid2 = s2["session_id"]
        await practice_service.save_answer(
            firebase_uid="stu_legacy_1",
            curriculum_id=LEGACY_CURRICULUM_ID,
            session_id=sid2,
            question_id=q1,
            selected_option="B",
        )

        async def _save_slightly_after():
            await asyncio.sleep(0.01)
            return await practice_service.save_answer(
                firebase_uid="stu_legacy_1",
                curriculum_id=LEGACY_CURRICULUM_ID,
                session_id=sid2,
                question_id=q2,
                selected_option="A",
            )

        sub2_res, save2_res = await asyncio.gather(
            practice_service.submit_session(
                firebase_uid="stu_legacy_1",
                curriculum_id=LEGACY_CURRICULUM_ID,
                session_id=sid2,
            ),
            _save_slightly_after(),
            return_exceptions=True,
        )
        assert not isinstance(sub2_res, Exception)
        assert isinstance(save2_res, Exception)
        assert getattr(save2_res, "code", None) == "DUPLICATE_SUBMISSION"
        assert sub2_res["attempt"]["correct_count"] == 1
        assert sub2_res["attempt"]["unanswered_count"] == 1

        # Recovery 3: stalled 'submitting' session with expired lease reconciles via get_student_progress
        s3 = await practice_service.create_session(
            firebase_uid="stu_legacy_1",
            curriculum_id=LEGACY_CURRICULUM_ID,
            topic_id="top_leg_1",
            question_count=2,
            mode="exam",
        )
        sid3 = s3["session_id"]
        now = datetime.now(timezone.utc)
        await practice_service._sessions.find_one_and_update(
            {"session_id": sid3},
            {
                "$set": {
                    "status": "submitting",
                    "attempt_id": "patt_expiredrec01",
                    "draft_answers": {q1: "B", q2: "A"},
                    "submitted_at": now - timedelta(seconds=60),
                    "submission_lock": {
                        "attempt_id": "patt_expiredrec01",
                        "worker_id": "wkr_crashed",
                        "submitted_at": now - timedelta(seconds=60),
                        "lease_expires_at": now - timedelta(seconds=10),
                        "failed_at": None,
                        "submitted_answers": None,
                    },
                }
            },
        )

        prog = await practice_service.get_student_progress(
            firebase_uid="stu_legacy_1",
            curriculum_id=LEGACY_CURRICULUM_ID,
        )
        assert prog["overall"]["total_attempts"] == 3
        recovered_sess = await practice_service._sessions.find_one({"session_id": sid3})
        assert recovered_sess["status"] == "submitted"
        assert recovered_sess["attempt_id"] == "patt_expiredrec01"

    asyncio.run(_run_races())
