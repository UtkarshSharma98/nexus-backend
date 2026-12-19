"""Practice Hub Phase 1: Question Bank CMS, Session Engine, Backend Scoring & Progress Analytics."""

import copy
from datetime import datetime, timedelta, timezone
import logging
import random
from typing import Any, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pymongo import ReturnDocument
from pymongo.asynchronous.client_session import AsyncClientSession
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import ConfigurationError, OperationFailure, PyMongoError

from app.core.config import get_settings
from app.core.database import DatabaseOperationError, get_mongo_database
from app.services.cms_service import (
    CMSConflictError,
    CMSNotFoundError,
    CMSReviewAction,
    CMSReviewStatus,
    CMSSelfApprovalForbiddenError,
    CMSService,
    CMSValidationError,
    CMSWorkflowError,
    _clean_multiline,
    _clean_optional_text,
    _clean_text,
    _validate_safe_url,
    validate_curriculum_track,
    validate_semester_number,
)
from app.services.curriculum_service import CurriculumTrackId
from app.services.db_service import DatabaseDuplicateKeyError, MongoCollectionService

logger = logging.getLogger("uv_edtech.practice")

PracticeOptionKey = Literal["A", "B", "C", "D"]
PracticeDifficulty = Literal["easy", "medium", "hard"]
PracticeQuestionSource = Literal["faculty", "ai_generated"]
PracticeSessionMode = Literal["exam", "immediate_feedback"]
PracticeSessionStatus = Literal["in_progress", "submitting", "submitted"]

_VALID_OPTION_KEYS: tuple[PracticeOptionKey, ...] = ("A", "B", "C", "D")
_VALID_DIFFICULTIES = frozenset({"easy", "medium", "hard"})
_VALID_SOURCE_TYPES = frozenset({"faculty", "ai_generated"})
_SUBMISSION_LEASE_SECONDS = 30


def _as_utc(value: Any) -> datetime | None:
    """Normalize BSON naive/aware datetimes to UTC for safe comparisons."""
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iter_exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        chain.append(cur)
        cur = cur.__cause__ or cur.__context__
    return chain


def _is_transaction_unsupported_error(exc: BaseException) -> bool:
    """Return True only when the MongoDB deployment does not support transactions."""
    for err in _iter_exception_chain(exc):
        if isinstance(err, (NotImplementedError, ConfigurationError)):
            return True
        if isinstance(err, OperationFailure):
            code = getattr(err, "code", None)
            msg = str(err).lower()
            if code in (20, 263) or any(
                phrase in msg
                for phrase in (
                    "transaction numbers are only allowed",
                    "transactions are not supported",
                    "standalone servers do not support transactions",
                )
            ):
                return True
    return False


def _find_transient_tx_error(exc: BaseException) -> PyMongoError | None:
    for err in _iter_exception_chain(exc):
        if isinstance(err, PyMongoError) and err.has_error_label("TransientTransactionError"):
            return err
    return None


class PracticeDuplicateSubmissionError(CMSConflictError):
    """Raised when a practice session is submitted more than once."""

    def __init__(self, message: str = "Practice session has already been submitted.") -> None:
        super().__init__(message)
        self.code = "DUPLICATE_SUBMISSION"


class QuestionOptionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: PracticeOptionKey
    text: str = Field(min_length=1, max_length=1000)

    @field_validator("text")
    @classmethod
    def _clean_opt(cls, value: str) -> str:
        cleaned = _clean_multiline(value)
        if not cleaned:
            raise ValueError("Option text cannot be empty.")
        return cleaned


class QuestionContentPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stem: str = Field(min_length=5, max_length=2000)
    options: list[QuestionOptionPayload] = Field(min_length=4, max_length=4)
    correct_option: PracticeOptionKey
    explanation: str = Field(min_length=5, max_length=3000)

    @field_validator("stem", "explanation")
    @classmethod
    def _clean_body(cls, value: str) -> str:
        cleaned = _clean_multiline(value)
        if len(cleaned) < 5:
            raise ValueError("Question stem and explanation must be at least 5 characters.")
        return cleaned

    @field_validator("options")
    @classmethod
    def _validate_four_options(
        cls, value: list[QuestionOptionPayload]
    ) -> list[QuestionOptionPayload]:
        by_key: dict[PracticeOptionKey, QuestionOptionPayload] = {}
        for opt in value:
            if opt.key in by_key:
                raise ValueError(f"Duplicate option key '{opt.key}'.")
            by_key[opt.key] = opt
        if set(by_key.keys()) != set(_VALID_OPTION_KEYS):
            raise ValueError("MCQ questions must provide exactly options A, B, C, and D.")
        return [by_key[k] for k in _VALID_OPTION_KEYS]


def _normalize_tags(raw_tags: list[str] | None) -> list[str]:
    if not raw_tags:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for tag in raw_tags:
        cleaned = _clean_text(tag)
        if not cleaned:
            continue
        clipped = cleaned[:50]
        lowered = clipped.lower()
        if lowered in seen:
            continue
        seen.add(lowered)
        out.append(clipped)
        if len(out) >= 10:
            break
    return out


class PracticeService:
    """Manages Practice Hub question bank CMS, student session delivery, scoring, and analytics."""

    def __init__(
        self,
        database: AsyncDatabase | None = None,
        *,
        allow_self_approval: bool | None = None,
    ) -> None:
        self._database = database
        settings = get_settings()
        self._allow_self_approval = (
            settings.cms_allow_self_approval
            if allow_self_approval is None
            else bool(allow_self_approval)
        )
        # Practice Hub collections
        self._questions = MongoCollectionService("practice_questions", database=database)
        self._versions = MongoCollectionService("question_versions", database=database)
        self._sessions = MongoCollectionService("practice_sessions", database=database)
        self._attempts = MongoCollectionService("practice_attempts", database=database)
        self._responses = MongoCollectionService("practice_responses", database=database)

        # Existing curriculum CMS collections (read-only hierarchy & shared review trail)
        self._subjects = MongoCollectionService("curriculum_subjects", database=database)
        self._units = MongoCollectionService("curriculum_units", database=database)
        self._topics = MongoCollectionService("curriculum_topics", database=database)
        self._reviews = MongoCollectionService("curriculum_review_records", database=database)
        self._import_jobs = MongoCollectionService("curriculum_import_jobs", database=database)
        self._topic_versions = MongoCollectionService(
            "curriculum_content_versions", database=database
        )

    @staticmethod
    def _strip_mongo_id(doc: dict[str, Any] | None) -> dict[str, Any] | None:
        if doc is None:
            return None
        return {k: v for k, v in doc.items() if k != "_id"}

    @classmethod
    def _strip_mongo_list(cls, docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {k: v for k, v in d.items() if k != "_id"}
            for d in docs
        ]

    @staticmethod
    def _validate_difficulty(value: str) -> PracticeDifficulty:
        cleaned = _clean_text(value).lower()
        if cleaned not in _VALID_DIFFICULTIES:
            raise CMSValidationError(
                f"Unsupported difficulty '{value}'. Allowed: {sorted(_VALID_DIFFICULTIES)}."
            )
        return cleaned  # type: ignore[return-value]

    @staticmethod
    def _validate_source_type(value: str) -> PracticeQuestionSource:
        cleaned = _clean_text(value).lower()
        if cleaned not in _VALID_SOURCE_TYPES:
            raise CMSValidationError(
                f"Unsupported source_type '{value}'. Allowed: {sorted(_VALID_SOURCE_TYPES)}."
            )
        return cleaned  # type: ignore[return-value]

    async def _resolve_valid_topic_hierarchy(
        self,
        *,
        curriculum_id: CurriculumTrackId,
        topic_id: str,
        semester: int | None = None,
        subject_id: str | None = None,
        unit_id: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        clean_topic_id = _clean_text(topic_id)
        if not clean_topic_id:
            raise CMSValidationError("Topic ID is required.")
        topic = await self._topics.find_one({"topic_id": clean_topic_id})
        if topic is None:
            raise CMSNotFoundError("Target topic not found.")
        if topic.get("archived") or topic.get("current_review_status") in ("archived", "rejected"):
            raise CMSValidationError("Target topic is archived or unavailable for practice.")
        if topic.get("curriculum_id") != curriculum_id:
            raise CMSValidationError(
                "Cross-track reference forbidden: topic does not belong to the specified curriculum track."
            )

        unit = await self._units.find_one({"unit_id": topic["unit_id"]})
        subject = await self._subjects.find_one({"subject_id": topic["subject_id"]})
        if unit is None or subject is None:
            raise CMSNotFoundError("Parent unit or subject not found for topic.")
        if unit.get("archived") or subject.get("archived"):
            raise CMSValidationError("Parent unit or subject is archived.")
        if unit.get("curriculum_id") != curriculum_id or subject.get("curriculum_id") != curriculum_id:
            raise CMSValidationError("Cross-track hierarchy mismatch on topic.")
        if unit.get("subject_id") != subject.get("subject_id"):
            raise CMSValidationError("Invalid curriculum hierarchy: unit does not match subject.")

        if semester is not None and int(subject["semester"]) != validate_semester_number(semester):
            raise CMSValidationError("Topic does not belong to the requested semester.")
        if subject_id is not None and subject["subject_id"] != _clean_text(subject_id):
            raise CMSValidationError("Topic does not belong to the specified subject.")
        if unit_id is not None and unit["unit_id"] != _clean_text(unit_id):
            raise CMSValidationError("Topic does not belong to the specified unit.")

        return subject, unit, topic

    @staticmethod
    def _build_question_version_doc(
        *,
        version_id: str,
        question_id: str,
        curriculum_id: CurriculumTrackId,
        semester: int,
        subject_id: str,
        unit_id: str,
        topic_id: str,
        version_number: int,
        content: QuestionContentPayload,
        author_uid: str,
        change_summary: str,
        now: datetime,
    ) -> dict[str, Any]:
        return {
            "version_id": version_id,
            "question_id": question_id,
            "curriculum_id": curriculum_id,
            "semester": int(semester),
            "subject_id": subject_id,
            "unit_id": unit_id,
            "topic_id": topic_id,
            "version_number": version_number,
            "version_label": f"{version_number}.0",
            "review_status": "draft",
            "stem": content.stem,
            "options": [opt.model_dump() for opt in content.options],
            "correct_option": content.correct_option,
            "explanation": content.explanation,
            "change_summary": _clean_text(change_summary) or "Draft update",
            "author_uid": author_uid,
            "submitted_by_uid": None,
            "submitted_at": None,
            "reviewer_uid": None,
            "approved_by_uid": None,
            "reviewed_at": None,
            "review_comment": None,
            "published_by_uid": None,
            "published_at": None,
            "created_at": now,
            "updated_at": now,
        }

    async def _append_question_review_record(
        self,
        *,
        question_id: str,
        version_id: str,
        curriculum_id: CurriculumTrackId,
        action: str,
        from_status: str,
        to_status: str,
        actor_uid: str,
        actor_role: str,
        comment: str | None,
        created_at: datetime,
    ) -> dict[str, Any]:
        record = {
            "review_id": f"qrev_{uuid.uuid4().hex[:12]}",
            "entity_type": "practice_question",
            "question_id": question_id,
            "topic_id": question_id,
            "version_id": version_id,
            "curriculum_id": curriculum_id,
            "action": action,
            "from_status": from_status,
            "to_status": to_status,
            "actor_uid": actor_uid,
            "actor_role": actor_role,
            "comment": _clean_multiline(comment) or None,
            "created_at": created_at,
        }
        await self._reviews.insert_one(record)
        return self._strip_mongo_id(record) or record

    # ------------------------------------------------------------------
    # Admin / Question Bank CMS Operations (Draft-Gated)
    # ------------------------------------------------------------------

    async def create_question(
        self,
        *,
        curriculum_id: str,
        topic_id: str,
        content: QuestionContentPayload,
        difficulty: str = "medium",
        source_type: str = "faculty",
        source_document: str | None = None,
        source_page: str | int | None = None,
        source_url: str | None = None,
        source_attribution: str | None = None,
        ai_model: str | None = None,
        tags: list[str] | None = None,
        actor_uid: str,
        semester: int | None = None,
        subject_id: str | None = None,
        unit_id: str | None = None,
    ) -> dict[str, Any]:
        track_id = validate_curriculum_track(curriculum_id)
        norm_difficulty = self._validate_difficulty(difficulty)
        norm_source = self._validate_source_type(source_type)

        try:
            clean_url = _validate_safe_url(source_url)
        except ValueError as exc:
            raise CMSValidationError(str(exc)) from exc

        subject, unit, topic = await self._resolve_valid_topic_hierarchy(
            curriculum_id=track_id,
            topic_id=topic_id,
            semester=semester,
            subject_id=subject_id,
            unit_id=unit_id,
        )

        clean_page = (
            str(source_page)
            if isinstance(source_page, int) and not isinstance(source_page, bool)
            else _clean_optional_text(str(source_page) if source_page is not None else None)
        )
        now = datetime.now(timezone.utc)
        question_id = f"qst_{uuid.uuid4().hex[:12]}"
        version_id = f"qver_{uuid.uuid4().hex[:12]}"

        version_doc = self._build_question_version_doc(
            version_id=version_id,
            question_id=question_id,
            curriculum_id=track_id,
            semester=int(subject["semester"]),
            subject_id=subject["subject_id"],
            unit_id=unit["unit_id"],
            topic_id=topic["topic_id"],
            version_number=1,
            content=content,
            author_uid=actor_uid,
            change_summary=(
                "Initial AI-generated question draft"
                if norm_source == "ai_generated"
                else "Initial faculty question draft"
            ),
            now=now,
        )

        question_doc = {
            "question_id": question_id,
            "curriculum_id": track_id,
            "semester": int(subject["semester"]),
            "subject_id": subject["subject_id"],
            "unit_id": unit["unit_id"],
            "topic_id": topic["topic_id"],
            "difficulty": norm_difficulty,
            "source_type": norm_source,
            "source_document": _clean_optional_text(source_document) or topic.get("source_document"),
            "source_page": clean_page or topic.get("source_page"),
            "source_url": clean_url or topic.get("source_url"),
            "source_attribution": _clean_optional_text(source_attribution),
            "ai_model": _clean_optional_text(ai_model) if norm_source == "ai_generated" else None,
            "tags": _normalize_tags(tags),
            "archived": False,
            # Always start as draft with no published version (never auto-publish AI or faculty items)
            "current_version_id": version_id,
            "published_version_id": None,
            "current_review_status": "draft",
            "created_by_uid": actor_uid,
            "updated_by_uid": actor_uid,
            "created_at": now,
            "updated_at": now,
        }

        try:
            await self._questions.insert_one(question_doc)
            await self._versions.insert_one(version_doc)
        except DatabaseDuplicateKeyError as exc:
            raise CMSConflictError("Duplicate practice question identifier.") from exc

        return {
            "question": self._strip_mongo_id(question_doc),
            "current_version": self._strip_mongo_id(version_doc),
        }

    async def update_question_content(
        self,
        question_id: str,
        *,
        content: QuestionContentPayload | None = None,
        difficulty: str | None = None,
        source_document: str | None = None,
        source_page: str | int | None = None,
        source_url: str | None = None,
        source_attribution: str | None = None,
        tags: list[str] | None = None,
        change_summary: str | None = None,
        actor_uid: str,
    ) -> dict[str, Any]:
        question = await self._questions.find_one({"question_id": question_id})
        if question is None:
            raise CMSNotFoundError("Practice question not found.")
        if question.get("archived"):
            raise CMSWorkflowError("Archived questions cannot be edited; unarchive first.")

        now = datetime.now(timezone.utc)
        q_updates: dict[str, Any] = {
            "updated_by_uid": actor_uid,
            "updated_at": now,
        }
        if difficulty is not None:
            q_updates["difficulty"] = self._validate_difficulty(difficulty)
        if source_document is not None:
            q_updates["source_document"] = _clean_optional_text(source_document)
        if source_page is not None:
            q_updates["source_page"] = (
                str(source_page)
                if isinstance(source_page, int) and not isinstance(source_page, bool)
                else _clean_optional_text(str(source_page))
            )
        if source_url is not None:
            try:
                q_updates["source_url"] = _validate_safe_url(source_url)
            except ValueError as exc:
                raise CMSValidationError(str(exc)) from exc
        if source_attribution is not None:
            q_updates["source_attribution"] = _clean_optional_text(source_attribution)
        if tags is not None:
            q_updates["tags"] = _normalize_tags(tags)

        if content is None:
            updated_q = await self._questions.find_one_and_update(
                {"question_id": question_id},
                {"$set": q_updates},
                return_document=ReturnDocument.AFTER,
            )
            current_ver = await self._versions.find_one(
                {"version_id": question.get("current_version_id")}
            )
            return {
                "question": self._strip_mongo_id(updated_q),
                "version": self._strip_mongo_id(current_ver),
                "created_new_version": False,
            }

        latest_versions = await self._versions.find_many(
            {"question_id": question_id},
            sort=[("version_number", -1)],
            limit=1,
        )
        latest = latest_versions[0] if latest_versions else None
        created_new = False

        if latest is not None and latest.get("review_status") in ("draft", "revision_requested"):
            updated_version = await self._versions.find_one_and_update(
                {"version_id": latest["version_id"]},
                {
                    "$set": {
                        "stem": content.stem,
                        "options": [opt.model_dump() for opt in content.options],
                        "correct_option": content.correct_option,
                        "explanation": content.explanation,
                        "change_summary": _clean_text(change_summary)
                        or latest.get("change_summary")
                        or "Updated draft",
                        "review_status": "draft",
                        "author_uid": actor_uid,
                        "updated_at": now,
                    }
                },
                return_document=ReturnDocument.AFTER,
            )
            q_updates["current_version_id"] = latest["version_id"]
            if question.get("published_version_id") is None:
                q_updates["current_review_status"] = "draft"
            version_doc = self._strip_mongo_id(updated_version) or latest
        else:
            next_num = int(latest["version_number"]) + 1 if latest else 1
            new_version_id = f"qver_{uuid.uuid4().hex[:12]}"
            new_ver = self._build_question_version_doc(
                version_id=new_version_id,
                question_id=question_id,
                curriculum_id=question["curriculum_id"],
                semester=int(question["semester"]),
                subject_id=question["subject_id"],
                unit_id=question["unit_id"],
                topic_id=question["topic_id"],
                version_number=next_num,
                content=content,
                author_uid=actor_uid,
                change_summary=change_summary or f"Draft v{next_num}.0",
                now=now,
            )
            await self._versions.insert_one(new_ver)
            q_updates["current_version_id"] = new_version_id
            # Preserve existing published_version_id while new version remains draft!
            if question.get("published_version_id") is None:
                q_updates["current_review_status"] = "draft"
            version_doc = self._strip_mongo_id(new_ver) or new_ver
            created_new = True

        updated_q = await self._questions.find_one_and_update(
            {"question_id": question_id},
            {"$set": q_updates},
            return_document=ReturnDocument.AFTER,
        )
        return {
            "question": self._strip_mongo_id(updated_q),
            "version": version_doc,
            "created_new_version": created_new,
        }

    async def submit_question_for_review(
        self,
        question_id: str,
        *,
        version_id: str,
        actor_uid: str,
        actor_role: str,
        comment: str | None = None,
    ) -> dict[str, Any]:
        question = await self._questions.find_one({"question_id": question_id})
        if question is None:
            raise CMSNotFoundError("Practice question not found.")
        if question.get("archived"):
            raise CMSWorkflowError("Archived questions cannot be submitted for review.")
        version = await self._versions.find_one(
            {"version_id": version_id, "question_id": question_id}
        )
        if version is None:
            raise CMSNotFoundError("Question version not found.")
        current_status = version.get("review_status")
        if current_status not in ("draft", "revision_requested"):
            raise CMSWorkflowError(
                f"Cannot submit question version in '{current_status}' status for review."
            )

        now = datetime.now(timezone.utc)
        updated_ver = await self._versions.find_one_and_update(
            {"version_id": version_id},
            {
                "$set": {
                    "review_status": "in_review",
                    "submitted_by_uid": actor_uid,
                    "submitted_at": now,
                    "updated_at": now,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        await self._questions.find_one_and_update(
            {"question_id": question_id},
            {
                "$set": {
                    "current_version_id": version_id,
                    "current_review_status": "in_review",
                    "updated_by_uid": actor_uid,
                    "updated_at": now,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        review = await self._append_question_review_record(
            question_id=question_id,
            version_id=version_id,
            curriculum_id=question["curriculum_id"],
            action="submit_for_review",
            from_status=str(current_status),
            to_status="in_review",
            actor_uid=actor_uid,
            actor_role=actor_role,
            comment=comment,
            created_at=now,
        )
        return {
            "version": self._strip_mongo_id(updated_ver),
            "review": review,
        }

    async def review_question_version(
        self,
        question_id: str,
        *,
        version_id: str,
        action: CMSReviewAction,
        actor_uid: str,
        actor_role: str,
        comment: str | None = None,
    ) -> dict[str, Any]:
        question = await self._questions.find_one({"question_id": question_id})
        if question is None:
            raise CMSNotFoundError("Practice question not found.")
        version = await self._versions.find_one(
            {"version_id": version_id, "question_id": question_id}
        )
        if version is None:
            raise CMSNotFoundError("Question version not found.")

        current_status = version.get("review_status")
        if current_status != "in_review":
            raise CMSWorkflowError(
                f"Review actions require 'in_review' status (found '{current_status}')."
            )

        clean_comment = _clean_multiline(comment)
        if action in ("reject", "request_revision") and len(clean_comment) < 3:
            raise CMSValidationError(
                "A review comment is required when rejecting or requesting revisions."
            )

        if action == "approve" and not self._allow_self_approval:
            if actor_uid in (version.get("author_uid"), version.get("submitted_by_uid")):
                raise CMSSelfApprovalForbiddenError(
                    "Authors and submitters cannot approve their own question under current review policy."
                )

        next_status_map: dict[str, CMSReviewStatus] = {
            "approve": "approved",
            "reject": "rejected",
            "request_revision": "revision_requested",
        }
        next_status = next_status_map[action]
        now = datetime.now(timezone.utc)

        ver_updates: dict[str, Any] = {
            "review_status": next_status,
            "reviewer_uid": actor_uid,
            "reviewed_at": now,
            "review_comment": clean_comment or None,
            "updated_at": now,
        }
        if action == "approve":
            ver_updates["approved_by_uid"] = actor_uid

        updated_ver = await self._versions.find_one_and_update(
            {"version_id": version_id},
            {"$set": ver_updates},
            return_document=ReturnDocument.AFTER,
        )
        await self._questions.find_one_and_update(
            {"question_id": question_id},
            {
                "$set": {
                    "current_version_id": version_id,
                    "current_review_status": next_status,
                    "updated_by_uid": actor_uid,
                    "updated_at": now,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        review = await self._append_question_review_record(
            question_id=question_id,
            version_id=version_id,
            curriculum_id=question["curriculum_id"],
            action=action,
            from_status="in_review",
            to_status=next_status,
            actor_uid=actor_uid,
            actor_role=actor_role,
            comment=clean_comment or None,
            created_at=now,
        )
        return {
            "version": self._strip_mongo_id(updated_ver),
            "review": review,
        }

    async def publish_question_version(
        self,
        question_id: str,
        *,
        version_id: str,
        actor_uid: str,
        actor_role: str,
        comment: str | None = None,
    ) -> dict[str, Any]:
        question = await self._questions.find_one({"question_id": question_id})
        if question is None:
            raise CMSNotFoundError("Practice question not found.")
        if question.get("archived"):
            raise CMSWorkflowError("Archived questions cannot be published.")
        version = await self._versions.find_one(
            {"version_id": version_id, "question_id": question_id}
        )
        if version is None:
            raise CMSNotFoundError("Question version not found.")
        if version.get("review_status") != "approved":
            raise CMSWorkflowError(
                f"Publishing requires 'approved' status (version is '{version.get('review_status')}').",
                code="APPROVAL_REQUIRED",
            )
        if not (version.get("approved_by_uid") or version.get("reviewer_uid")):
            raise CMSWorkflowError(
                "Approved question version is missing reviewer attribution.",
                code="APPROVAL_REQUIRED",
            )

        # Confirm parent hierarchy is still valid and non-archived
        await self._resolve_valid_topic_hierarchy(
            curriculum_id=question["curriculum_id"],
            topic_id=question["topic_id"],
        )

        now = datetime.now(timezone.utc)
        updated_ver = await self._versions.find_one_and_update(
            {
                "version_id": version_id,
                "question_id": question_id,
                "review_status": "approved",
            },
            {
                "$set": {
                    "review_status": "published",
                    "published_by_uid": actor_uid,
                    "published_at": now,
                    "updated_at": now,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if updated_ver is None:
            raise CMSWorkflowError(
                "Publishing requires an 'approved' question version.",
                code="APPROVAL_REQUIRED",
            )
        updated_q = await self._questions.find_one_and_update(
            {"question_id": question_id, "archived": False},
            {
                "$set": {
                    "current_version_id": version_id,
                    "published_version_id": version_id,
                    "current_review_status": "published",
                    "updated_by_uid": actor_uid,
                    "updated_at": now,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if updated_q is None:
            raise CMSWorkflowError("Archived or missing question cannot be published.")
        review = await self._append_question_review_record(
            question_id=question_id,
            version_id=version_id,
            curriculum_id=question["curriculum_id"],
            action="publish",
            from_status="approved",
            to_status="published",
            actor_uid=actor_uid,
            actor_role=actor_role,
            comment=comment,
            created_at=now,
        )
        return {
            "question": self._strip_mongo_id(updated_q),
            "version": self._strip_mongo_id(updated_ver),
            "review": review,
        }

    async def unpublish_question(
        self,
        question_id: str,
        *,
        actor_uid: str,
        actor_role: str,
        comment: str | None = None,
    ) -> dict[str, Any]:
        question = await self._questions.find_one({"question_id": question_id})
        if question is None:
            raise CMSNotFoundError("Practice question not found.")
        pub_ver_id = question.get("published_version_id")
        if not pub_ver_id:
            raise CMSWorkflowError("Practice question is not currently published.")

        now = datetime.now(timezone.utc)
        await self._versions.find_one_and_update(
            {"version_id": pub_ver_id},
            {"$set": {"review_status": "approved", "updated_at": now}},
            return_document=ReturnDocument.AFTER,
        )
        updated_q = await self._questions.find_one_and_update(
            {"question_id": question_id},
            {
                "$set": {
                    "published_version_id": None,
                    "current_review_status": "approved",
                    "updated_by_uid": actor_uid,
                    "updated_at": now,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        review = await self._append_question_review_record(
            question_id=question_id,
            version_id=pub_ver_id,
            curriculum_id=question["curriculum_id"],
            action="unpublish",
            from_status="published",
            to_status="approved",
            actor_uid=actor_uid,
            actor_role=actor_role,
            comment=comment,
            created_at=now,
        )
        return {"question": self._strip_mongo_id(updated_q), "review": review}

    async def archive_question(
        self,
        question_id: str,
        *,
        actor_uid: str,
        actor_role: str,
        comment: str | None = None,
    ) -> dict[str, Any]:
        question = await self._questions.find_one({"question_id": question_id})
        if question is None:
            raise CMSNotFoundError("Practice question not found.")
        now = datetime.now(timezone.utc)
        from_status = question.get("current_review_status", "draft")
        updated_q = await self._questions.find_one_and_update(
            {"question_id": question_id},
            {
                "$set": {
                    "archived": True,
                    "published_version_id": None,
                    "current_review_status": "archived",
                    "updated_by_uid": actor_uid,
                    "updated_at": now,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        review = await self._append_question_review_record(
            question_id=question_id,
            version_id=question.get("current_version_id") or "",
            curriculum_id=question["curriculum_id"],
            action="archive",
            from_status=str(from_status),
            to_status="archived",
            actor_uid=actor_uid,
            actor_role=actor_role,
            comment=comment,
            created_at=now,
        )
        return {"question": self._strip_mongo_id(updated_q), "review": review}

    async def list_admin_questions(
        self,
        *,
        curriculum_id: str | None = None,
        semester: int | None = None,
        subject_id: str | None = None,
        unit_id: str | None = None,
        topic_id: str | None = None,
        review_status: str | None = None,
        source_type: str | None = None,
        difficulty: str | None = None,
        search: str | None = None,
        include_archived: bool = False,
        limit: int = 200,
    ) -> dict[str, Any]:
        query: dict[str, Any] = {}
        if curriculum_id:
            query["curriculum_id"] = validate_curriculum_track(curriculum_id)
        if semester is not None:
            query["semester"] = validate_semester_number(semester)
        if subject_id:
            query["subject_id"] = subject_id.strip()
        if unit_id:
            query["unit_id"] = unit_id.strip()
        if topic_id:
            query["topic_id"] = topic_id.strip()
        if source_type:
            query["source_type"] = self._validate_source_type(source_type)
        if difficulty:
            query["difficulty"] = self._validate_difficulty(difficulty)

        questions = await self._questions.find_many(query, limit=1000)
        if not include_archived:
            questions = [q for q in questions if not q.get("archived")]
        if review_status:
            questions = [
                q for q in questions if q.get("current_review_status") == review_status
            ]

        version_query: dict[str, Any] = {}
        if "curriculum_id" in query:
            version_query["curriculum_id"] = query["curriculum_id"]
        versions = await self._versions.find_many(version_query, limit=3000)
        version_by_id = {v["version_id"]: v for v in versions}

        needle = _clean_text(search).lower()
        results: list[dict[str, Any]] = []
        for q in questions:
            cur_ver = version_by_id.get(q.get("current_version_id") or "")
            if needle:
                haystack = " ".join(
                    str(part or "")
                    for part in (
                        cur_ver.get("stem") if cur_ver else "",
                        " ".join(q.get("tags") or []),
                        q.get("source_document"),
                    )
                ).lower()
                if needle not in haystack:
                    continue
            results.append(
                {
                    **self._strip_mongo_id(q),  # type: ignore[arg-type]
                    "current_version": self._strip_mongo_id(cur_ver),
                }
            )

        results.sort(
            key=lambda item: (
                item.get("semester", 1),
                item.get("updated_at") or datetime.min.replace(tzinfo=timezone.utc),
            ),
            reverse=False,
        )
        return {
            "total": len(results),
            "questions": results[: max(1, min(limit, 500))],
        }

    async def get_question_workspace(self, question_id: str) -> dict[str, Any]:
        question = await self._questions.find_one({"question_id": question_id})
        if question is None:
            raise CMSNotFoundError("Practice question not found.")
        versions = await self._versions.find_many(
            {"question_id": question_id},
            sort=[("version_number", -1)],
            limit=200,
        )
        reviews = await self._reviews.find_many(
            {"question_id": question_id},
            sort=[("created_at", -1)],
            limit=200,
        )
        subject = await self._subjects.find_one({"subject_id": question["subject_id"]})
        unit = await self._units.find_one({"unit_id": question["unit_id"]})
        topic = await self._topics.find_one({"topic_id": question["topic_id"]})
        return {
            "question": self._strip_mongo_id(question),
            "subject": self._strip_mongo_id(subject),
            "unit": self._strip_mongo_id(unit),
            "topic": self._strip_mongo_id(topic),
            "versions": self._strip_mongo_list(versions),
            "reviews": self._strip_mongo_list(reviews),
        }

    async def ingest_questions_json(
        self,
        *,
        curriculum_id: str,
        items: list[dict[str, Any]],
        mode: Literal["preview", "commit"],
        actor_uid: str,
        source_attribution: str | None = None,
    ) -> dict[str, Any]:
        """
        Preview or commit bulk MCQ JSON import strictly as unreviewed drafts.
        Never auto-publishes faculty or AI-generated questions.
        """
        track_id = validate_curriculum_track(curriculum_id)
        if not isinstance(items, list) or len(items) == 0:
            raise CMSValidationError("Questions list must be a non-empty JSON array.")
        if len(items) > 250:
            raise CMSValidationError("Bulk question import supports up to 250 items per batch.")

        errors: list[dict[str, Any]] = []
        validated: list[dict[str, Any]] = []
        preview_items: list[dict[str, Any]] = []

        # Preload curriculum hierarchy maps to avoid repeated queries
        subjects = await self._subjects.find_many({"curriculum_id": track_id}, limit=500)
        units = await self._units.find_many({"curriculum_id": track_id}, limit=1500)
        topics = await self._topics.find_many({"curriculum_id": track_id}, limit=3000)

        sub_by_id = {s["subject_id"]: s for s in subjects if not s.get("archived")}
        unit_by_id = {u["unit_id"]: u for u in units if not u.get("archived")}
        topic_by_id = {
            t["topic_id"]: t
            for t in topics
            if not t.get("archived") and t.get("current_review_status") not in ("archived", "rejected")
        }
        topic_by_slug = {
            t["slug"]: t
            for t in topic_by_id.values()
        }

        for idx, raw in enumerate(items):
            loc = f"questions[{idx}]"
            if not isinstance(raw, dict):
                errors.append({"location": loc, "field": None, "message": "Item must be an object."})
                continue

            item_track = raw.get("curriculum_id") or track_id
            if item_track != track_id:
                errors.append(
                    {
                        "location": f"{loc}.curriculum_id",
                        "field": "curriculum_id",
                        "message": f"Cross-track item '{item_track}' blocked for '{track_id}' import.",
                    }
                )
                continue

            raw_topic_id = _clean_optional_text(raw.get("topic_id"))
            raw_topic_slug = _clean_optional_text(raw.get("topic_slug"))
            topic = (
                topic_by_id.get(raw_topic_id)
                if raw_topic_id
                else topic_by_slug.get(raw_topic_slug or "")
            )
            if topic is None:
                errors.append(
                    {
                        "location": f"{loc}.topic_id",
                        "field": "topic_id",
                        "message": "Matching non-archived topic was not found in target curriculum.",
                    }
                )
                continue
            unit = unit_by_id.get(topic["unit_id"])
            subject = sub_by_id.get(topic["subject_id"])
            if unit is None or subject is None:
                errors.append(
                    {
                        "location": loc,
                        "field": "topic_id",
                        "message": "Parent subject or unit is archived or missing.",
                    }
                )
                continue

            try:
                difficulty = self._validate_difficulty(str(raw.get("difficulty") or "medium"))
                source_type = self._validate_source_type(str(raw.get("source_type") or "faculty"))
                clean_url = _validate_safe_url(raw.get("source_url"))
                content = QuestionContentPayload(
                    stem=raw.get("stem"),
                    options=raw.get("options"),
                    correct_option=raw.get("correct_option"),
                    explanation=raw.get("explanation"),
                )
            except Exception as exc:
                errors.append({"location": loc, "field": "content", "message": str(exc)})
                continue

            validated.append(
                {
                    "subject": subject,
                    "unit": unit,
                    "topic": topic,
                    "content": content,
                    "difficulty": difficulty,
                    "source_type": source_type,
                    "source_document": _clean_optional_text(raw.get("source_document"))
                    or topic.get("source_document"),
                    "source_page": _clean_optional_text(
                        str(raw["source_page"]) if raw.get("source_page") is not None else None
                    )
                    or topic.get("source_page"),
                    "source_url": clean_url or topic.get("source_url"),
                    "source_attribution": _clean_optional_text(raw.get("source_attribution"))
                    or _clean_optional_text(source_attribution),
                    "ai_model": _clean_optional_text(raw.get("ai_model"))
                    if source_type == "ai_generated"
                    else None,
                    "tags": _normalize_tags(raw.get("tags") if isinstance(raw.get("tags"), list) else None),
                }
            )
            preview_items.append(
                {
                    "semester": int(subject["semester"]),
                    "subject_code": subject.get("code"),
                    "topic_id": topic["topic_id"],
                    "difficulty": difficulty,
                    "source_type": source_type,
                    "stem_preview": content.stem[:100],
                }
            )

        should_commit = mode == "commit" and len(errors) == 0
        created_count = 0
        job_id = f"qjob_{uuid.uuid4().hex[:12]}"
        now = datetime.now(timezone.utc)

        if should_commit:
            for item in validated:
                question_id = f"qst_{uuid.uuid4().hex[:12]}"
                version_id = f"qver_{uuid.uuid4().hex[:12]}"
                ver_doc = self._build_question_version_doc(
                    version_id=version_id,
                    question_id=question_id,
                    curriculum_id=track_id,
                    semester=int(item["subject"]["semester"]),
                    subject_id=item["subject"]["subject_id"],
                    unit_id=item["unit"]["unit_id"],
                    topic_id=item["topic"]["topic_id"],
                    version_number=1,
                    content=item["content"],
                    author_uid=actor_uid,
                    change_summary="Bulk JSON import (draft)",
                    now=now,
                )
                q_doc = {
                    "question_id": question_id,
                    "curriculum_id": track_id,
                    "semester": int(item["subject"]["semester"]),
                    "subject_id": item["subject"]["subject_id"],
                    "unit_id": item["unit"]["unit_id"],
                    "topic_id": item["topic"]["topic_id"],
                    "difficulty": item["difficulty"],
                    "source_type": item["source_type"],
                    "source_document": item["source_document"],
                    "source_page": item["source_page"],
                    "source_url": item["source_url"],
                    "source_attribution": item["source_attribution"],
                    "ai_model": item["ai_model"],
                    "tags": item["tags"],
                    "archived": False,
                    "current_version_id": version_id,
                    "published_version_id": None,
                    "current_review_status": "draft",
                    "created_by_uid": actor_uid,
                    "updated_by_uid": actor_uid,
                    "created_at": now,
                    "updated_at": now,
                }
                await self._questions.insert_one(q_doc)
                await self._versions.insert_one(ver_doc)
                created_count += 1

        await self._import_jobs.insert_one(
            {
                "job_id": job_id,
                "entity_type": "practice_questions",
                "curriculum_id": track_id,
                "format": "json",
                "mode": mode,
                "status": "committed" if should_commit else "previewed",
                "source_attribution": _clean_optional_text(source_attribution),
                "actor_uid": actor_uid,
                "summary": {"valid": len(validated), "created": created_count},
                "error_count": len(errors),
                "created_at": now,
            }
        )

        return {
            "job_id": job_id,
            "committed": should_commit,
            "curriculum_id": track_id,
            "review_status_on_import": "draft",
            "summary": {"total": len(items), "valid": len(validated), "created": created_count},
            "errors": errors,
            "preview": preview_items[:30],
        }

    # ------------------------------------------------------------------
    # Student Practice Catalog, Eligibility, Session & Scoring Engine
    # ------------------------------------------------------------------

    @staticmethod
    def _index_published_question_versions(
        versions: list[dict[str, Any]],
        track_id: str,
    ) -> dict[str, dict[str, Any]]:
        return {
            v["version_id"]: v
            for v in versions
            if v.get("curriculum_id") == track_id
            and v.get("review_status") == "published"
            and (v.get("approved_by_uid") or v.get("reviewer_uid"))
            and v.get("published_at") is not None
        }

    @staticmethod
    def _resolve_published_question_version(
        question: dict[str, Any],
        published_versions_by_id: dict[str, dict[str, Any]],
        track_id: str,
    ) -> dict[str, Any] | None:
        if question.get("archived") or question.get("curriculum_id") != track_id:
            return None
        if question.get("current_review_status") != "published":
            return None
        pub_ver_id = question.get("published_version_id")
        if not pub_ver_id:
            return None
        ver = published_versions_by_id.get(pub_ver_id)
        if ver is None:
            return None
        if ver.get("question_id") != question.get("question_id"):
            return None
        if ver.get("curriculum_id") != track_id or ver.get("review_status") != "published":
            return None
        options = ver.get("options") or []
        if len(options) != 4 or ver.get("correct_option") not in _VALID_OPTION_KEYS:
            return None
        return ver

    @staticmethod
    def _format_student_question(
        q: dict[str, Any],
        ver: dict[str, Any],
        *,
        order: int,
        selected_option: str | None = None,
        revealed_feedback: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        Format question for active student practice.
        NEVER leaks `correct_option`, `explanation` (unless explicitly checked in
        immediate_feedback mode), or internal reviewer/author identifiers.
        """
        item: dict[str, Any] = {
            "order": order,
            "questionId": q["question_id"],
            "versionId": ver["version_id"],
            "stem": ver["stem"],
            "options": [
                {"key": opt["key"], "text": opt["text"]}
                for opt in ver.get("options", [])
            ],
            "difficulty": q.get("difficulty", "medium"),
            "sourceType": q.get("source_type", "faculty"),
            "sourceDocument": q.get("source_document"),
            "sourcePage": q.get("source_page"),
            "sourceUrl": q.get("source_url"),
            "selectedOption": selected_option,
            "feedback": revealed_feedback,
        }
        return item

    @staticmethod
    def _format_review_item(
        q: dict[str, Any] | None,
        ver: dict[str, Any],
        *,
        order: int,
        selected_option: str | None,
        is_correct: bool,
    ) -> dict[str, Any]:
        return {
            "order": order,
            "questionId": ver["question_id"],
            "versionId": ver["version_id"],
            "stem": ver["stem"],
            "options": [
                {"key": opt["key"], "text": opt["text"]}
                for opt in ver.get("options", [])
            ],
            "selectedOption": selected_option,
            "correctOption": ver["correct_option"],
            "isCorrect": is_correct,
            "explanation": ver["explanation"],
            "difficulty": (q or {}).get("difficulty", "medium"),
            "sourceType": (q or {}).get("source_type", "faculty"),
            "sourceDocument": (q or {}).get("source_document"),
            "sourcePage": (q or {}).get("source_page"),
            "sourceUrl": (q or {}).get("source_url"),
        }

    async def get_student_practice_catalog(
        self,
        *,
        curriculum_id: CurriculumTrackId,
    ) -> dict[str, Any]:
        """
        Return the student's Semesters 1-4 curriculum hierarchy annotated with
        eligible published MCQ counts per topic/unit/subject (zero draft leakage).
        """
        track_id = validate_curriculum_track(curriculum_id)
        cms = CMSService(database=self._database)
        semesters = await cms.get_published_curriculum_semesters(
            curriculum_id=track_id,
            include_material=False,
        )

        questions = await self._questions.find_many(
            {"curriculum_id": track_id, "current_review_status": "published"},
            limit=5000,
        )
        versions = await self._versions.find_many(
            {"curriculum_id": track_id, "review_status": "published"},
            limit=5000,
        )
        pub_versions_by_id = self._index_published_question_versions(versions, track_id)

        topic_counts: dict[str, int] = {}
        topic_difficulties: dict[str, dict[str, int]] = {}
        for q in questions:
            ver = self._resolve_published_question_version(q, pub_versions_by_id, track_id)
            if ver is None:
                continue
            tid = q["topic_id"]
            topic_counts[tid] = topic_counts.get(tid, 0) + 1
            diff = q.get("difficulty", "medium")
            diff_map = topic_difficulties.setdefault(tid, {"easy": 0, "medium": 0, "hard": 0})
            if diff in diff_map:
                diff_map[diff] += 1

        total_published_questions = 0
        out_semesters: list[dict[str, Any]] = []
        for sem_entry in semesters:
            sem_subjects: list[dict[str, Any]] = []
            sem_q_count = 0
            for sub in sem_entry.get("subjects", []):
                sub_q_count = 0
                out_units: list[dict[str, Any]] = []
                for unit in sub.get("units", []):
                    unit_q_count = 0
                    out_topics: list[dict[str, Any]] = []
                    for top in unit.get("topics", []):
                        tid = top["id"]
                        q_count = topic_counts.get(tid, 0)
                        unit_q_count += q_count
                        out_topics.append(
                            {
                                "id": tid,
                                "slug": top["slug"],
                                "order": top["order"],
                                "title": top["title"],
                                "description": top.get("description"),
                                "questionCount": q_count,
                                "difficultyBreakdown": topic_difficulties.get(
                                    tid, {"easy": 0, "medium": 0, "hard": 0}
                                ),
                            }
                        )
                    sub_q_count += unit_q_count
                    out_units.append(
                        {
                            "id": unit["id"],
                            "slug": unit["slug"],
                            "order": unit["order"],
                            "title": unit["title"],
                            "unitNumber": unit.get("unitNumber"),
                            "unitHours": unit.get("unitHours"),
                            "questionCount": unit_q_count,
                            "topics": out_topics,
                        }
                    )
                sem_q_count += sub_q_count
                sem_subjects.append(
                    {
                        "id": sub["id"],
                        "slug": sub["slug"],
                        "curriculumId": track_id,
                        "semester": sub["semester"],
                        "code": sub.get("code"),
                        "name": sub["name"],
                        "courseType": sub.get("courseType"),
                        "credits": sub.get("credits"),
                        "questionCount": sub_q_count,
                        "units": out_units,
                    }
                )
            total_published_questions += sem_q_count
            out_semesters.append(
                {
                    "semester": sem_entry["semester"],
                    "curriculumId": track_id,
                    "questionCount": sem_q_count,
                    "subjects": sem_subjects,
                }
            )

        return {
            "curriculum_id": track_id,
            "total_published_questions": total_published_questions,
            "semesters": out_semesters,
        }

    async def create_session(
        self,
        *,
        firebase_uid: str,
        curriculum_id: CurriculumTrackId,
        topic_id: str,
        question_count: int = 10,
        mode: PracticeSessionMode = "exam",
        difficulty: Literal["all", "easy", "medium", "hard"] = "all",
    ) -> dict[str, Any]:
        track_id = validate_curriculum_track(curriculum_id)
        if mode not in ("exam", "immediate_feedback"):
            raise CMSValidationError("Unsupported practice mode.")
        if difficulty != "all":
            self._validate_difficulty(difficulty)

        subject, unit, topic = await self._resolve_valid_topic_hierarchy(
            curriculum_id=track_id,
            topic_id=topic_id,
        )
        # Ensure the topic itself is eligible (either published CMS or verified official PCI)
        cms = CMSService(database=self._database)
        pub_topic_vers = await self._topic_versions.find_many(
            {"curriculum_id": track_id, "topic_id": topic["topic_id"], "review_status": "published"},
            limit=5,
        )
        pub_ver_map = cms._index_published_versions(pub_topic_vers, track_id)
        topic_visible, _ = cms._resolve_student_topic_visibility(topic, pub_ver_map, track_id)
        if not topic_visible:
            raise CMSNotFoundError("Topic was not found in the assigned curriculum.")

        questions = await self._questions.find_many(
            {
                "curriculum_id": track_id,
                "topic_id": topic["topic_id"],
                "current_review_status": "published",
            },
            limit=1000,
        )
        versions = await self._versions.find_many(
            {
                "curriculum_id": track_id,
                "topic_id": topic["topic_id"],
                "review_status": "published",
            },
            limit=1000,
        )
        pub_versions_by_id = self._index_published_question_versions(versions, track_id)

        eligible_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for q in questions:
            if difficulty != "all" and q.get("difficulty") != difficulty:
                continue
            ver = self._resolve_published_question_version(q, pub_versions_by_id, track_id)
            if ver is not None:
                eligible_pairs.append((q, ver))

        if not eligible_pairs:
            raise CMSWorkflowError(
                "No approved & published practice questions are available for this topic yet.",
                code="NO_PUBLISHED_QUESTIONS",
            )
        if question_count < 1 or question_count > len(eligible_pairs):
            raise CMSValidationError(
                f"Requested {question_count} question(s), but {len(eligible_pairs)} eligible published question(s) are available for this topic."
            )

        selected_pairs = random.sample(eligible_pairs, question_count)
        now = datetime.now(timezone.utc)
        session_id = f"psess_{uuid.uuid4().hex[:12]}"

        frozen_items = [
            {
                "order": idx + 1,
                "question_id": q["question_id"],
                "version_id": ver["version_id"],
            }
            for idx, (q, ver) in enumerate(selected_pairs)
        ]

        session_doc = {
            "session_id": session_id,
            "firebase_uid": firebase_uid,
            "curriculum_id": track_id,
            "semester": int(subject["semester"]),
            "subject_id": subject["subject_id"],
            "subject_code": subject.get("code"),
            "subject_name": subject["name"],
            "unit_id": unit["unit_id"],
            "unit_title": unit["title"],
            "topic_id": topic["topic_id"],
            "topic_title": topic["title"],
            "mode": mode,
            "difficulty_filter": difficulty,
            "question_count": len(frozen_items),
            "items": frozen_items,
            "draft_answers": {},
            "checked_question_ids": [],
            "status": "in_progress",
            "attempt_id": None,
            "created_at": now,
            "updated_at": now,
            "submitted_at": None,
        }
        await self._sessions.insert_one(session_doc)

        rendered_questions = [
            self._format_student_question(q, ver, order=idx + 1)
            for idx, (q, ver) in enumerate(selected_pairs)
        ]
        return self._format_session_response(session_doc, rendered_questions)

    @staticmethod
    def _format_session_response(
        session_doc: dict[str, Any],
        questions: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return {
            "session_id": session_doc["session_id"],
            "curriculum_id": session_doc["curriculum_id"],
            "semester": int(session_doc["semester"]),
            "subject": {
                "id": session_doc["subject_id"],
                "code": session_doc.get("subject_code"),
                "name": session_doc["subject_name"],
            },
            "unit": {
                "id": session_doc["unit_id"],
                "title": session_doc["unit_title"],
            },
            "topic": {
                "id": session_doc["topic_id"],
                "title": session_doc["topic_title"],
            },
            "mode": session_doc["mode"],
            "difficulty_filter": session_doc.get("difficulty_filter", "all"),
            "status": session_doc["status"],
            "attempt_id": session_doc.get("attempt_id"),
            "question_count": int(session_doc["question_count"]),
            "checked_question_ids": list(session_doc.get("checked_question_ids") or []),
            "questions": questions,
            "created_at": (
                session_doc["created_at"].isoformat()
                if isinstance(session_doc.get("created_at"), datetime)
                else session_doc.get("created_at")
            ),
        }

    async def get_session(
        self,
        *,
        firebase_uid: str,
        curriculum_id: CurriculumTrackId,
        session_id: str,
    ) -> dict[str, Any]:
        track_id = validate_curriculum_track(curriculum_id)
        sid = session_id.strip()
        session_doc = await self._sessions.find_one(
            {
                "session_id": sid,
                "firebase_uid": firebase_uid,
                "curriculum_id": track_id,
            }
        )
        if session_doc is None:
            raise CMSNotFoundError("Practice session not found.")

        if await self._reconcile_session_submission_if_stale(session_doc):
            refreshed = await self._sessions.find_one(
                {
                    "session_id": sid,
                    "firebase_uid": firebase_uid,
                    "curriculum_id": track_id,
                }
            )
            if refreshed is not None:
                session_doc = refreshed

        q_docs = await self._questions.find_many(
            {"curriculum_id": track_id, "topic_id": session_doc["topic_id"]},
            limit=1000,
        )
        v_docs = await self._versions.find_many(
            {"curriculum_id": track_id, "topic_id": session_doc["topic_id"]},
            limit=2000,
        )
        q_map = {q["question_id"]: q for q in q_docs}
        v_map = {v["version_id"]: v for v in v_docs}

        draft_answers: dict[str, str] = session_doc.get("draft_answers") or {}
        checked_set = set(session_doc.get("checked_question_ids") or [])
        questions_out: list[dict[str, Any]] = []

        for item in session_doc.get("items", []):
            qid = item["question_id"]
            vid = item["version_id"]
            q_doc = q_map.get(qid, {"question_id": qid})
            v_doc = v_map.get(vid)
            if v_doc is None:
                continue
            selected = draft_answers.get(qid)
            revealed = None
            if (
                session_doc["mode"] == "immediate_feedback"
                and qid in checked_set
                and selected is not None
            ):
                revealed = {
                    "revealed": True,
                    "is_correct": selected == v_doc["correct_option"],
                    "correct_option": v_doc["correct_option"],
                    "explanation": v_doc["explanation"],
                }
            questions_out.append(
                self._format_student_question(
                    q_doc,
                    v_doc,
                    order=int(item["order"]),
                    selected_option=selected,
                    revealed_feedback=revealed,
                )
            )
        return self._format_session_response(session_doc, questions_out)

    async def save_answer(
        self,
        *,
        firebase_uid: str,
        curriculum_id: CurriculumTrackId,
        session_id: str,
        question_id: str,
        selected_option: PracticeOptionKey | None,
        reveal_feedback: bool = False,
    ) -> dict[str, Any]:
        track_id = validate_curriculum_track(curriculum_id)
        session_doc = await self._sessions.find_one(
            {
                "session_id": session_id.strip(),
                "firebase_uid": firebase_uid,
                "curriculum_id": track_id,
            }
        )
        if session_doc is None:
            raise CMSNotFoundError("Practice session not found.")
        if session_doc.get("status") != "in_progress":
            raise PracticeDuplicateSubmissionError(
                "Cannot modify answers after the practice session has been submitted."
            )

        item = next(
            (i for i in session_doc.get("items", []) if i["question_id"] == question_id.strip()),
            None,
        )
        if item is None:
            raise CMSNotFoundError("Question is not part of this practice session.")

        checked_ids = list(session_doc.get("checked_question_ids") or [])
        if (
            session_doc.get("mode") == "immediate_feedback"
            and item["question_id"] in checked_ids
        ):
            raise CMSWorkflowError(
                "Answer cannot be changed after feedback has been revealed for this question.",
                code="QUESTION_ALREADY_CHECKED",
            )

        now = datetime.now(timezone.utc)
        if selected_option is not None and selected_option not in _VALID_OPTION_KEYS:
            raise CMSValidationError("Selected option must be A, B, C, or D.")

        feedback_payload: dict[str, Any] | None = None
        update_ops: dict[str, Any] = {"$set": {"updated_at": now}}
        if selected_option is None:
            update_ops["$unset"] = {f"draft_answers.{item['question_id']}": ""}
        else:
            update_ops["$set"][f"draft_answers.{item['question_id']}"] = selected_option

        # Exam mode strictly forbids revealing answers or explanations before submission!
        if session_doc.get("mode") == "immediate_feedback" and reveal_feedback:
            if selected_option is None:
                raise CMSValidationError("Select an option before checking the answer.")
            ver_doc = await self._versions.find_one({"version_id": item["version_id"]})
            if ver_doc is None:
                raise CMSNotFoundError("Question version is unavailable.")
            update_ops["$addToSet"] = {"checked_question_ids": item["question_id"]}
            feedback_payload = {
                "revealed": True,
                "is_correct": selected_option == ver_doc["correct_option"],
                "correct_option": ver_doc["correct_option"],
                "explanation": ver_doc["explanation"],
            }

        updated_session = await self._sessions.find_one_and_update(
            {
                "session_id": session_doc["session_id"],
                "firebase_uid": firebase_uid,
                "curriculum_id": track_id,
                "status": "in_progress",
            },
            update_ops,
            return_document=ReturnDocument.AFTER,
        )
        if updated_session is None:
            raise PracticeDuplicateSubmissionError(
                "Cannot modify answers after the practice session has been submitted."
            )
        return {
            "session_id": session_doc["session_id"],
            "question_id": item["question_id"],
            "selected_option": selected_option,
            "mode": session_doc["mode"],
            "feedback": feedback_payload,
        }

    def _get_transaction_client(self) -> Any | None:
        client = getattr(self._database, "client", None) if self._database is not None else None
        if client is None and self._database is None:
            try:
                client = getattr(get_mongo_database(), "client", None)
            except Exception:
                client = None
        if client is not None and callable(getattr(client, "start_session", None)):
            return client
        return None

    @staticmethod
    def _validate_submit_answers_payload(
        items: list[dict[str, Any]],
        answers: dict[str, PracticeOptionKey | None] | None,
    ) -> None:
        if answers is None:
            return
        valid_q_ids = {item["question_id"] for item in items}
        for qid, opt in answers.items():
            if qid not in valid_q_ids:
                raise CMSValidationError(f"Unknown question '{qid}' for this session.")
            if opt is not None and opt not in _VALID_OPTION_KEYS:
                raise CMSValidationError("Selected option must be A, B, C, or D.")

    @staticmethod
    def _compute_merged_answers(
        session_doc: dict[str, Any],
        answers_override: dict[str, PracticeOptionKey | None] | None,
    ) -> dict[str, str]:
        lock = session_doc.get("submission_lock")
        if isinstance(lock, dict) and isinstance(lock.get("merged_answers"), dict):
            return dict(lock["merged_answers"])

        effective_override = answers_override
        if (
            effective_override is None
            and isinstance(lock, dict)
            and isinstance(lock.get("submitted_answers"), dict)
        ):
            effective_override = lock["submitted_answers"]

        checked_set = set(session_doc.get("checked_question_ids") or [])
        merged_answers: dict[str, str] = dict(session_doc.get("draft_answers") or {})
        if effective_override is not None:
            valid_q_ids = {item["question_id"] for item in session_doc.get("items", [])}
            for qid, opt in effective_override.items():
                if qid not in valid_q_ids:
                    raise CMSValidationError(f"Unknown question '{qid}' for this session.")
                # Never overwrite already-checked immediate-feedback responses
                if session_doc.get("mode") == "immediate_feedback" and qid in checked_set:
                    continue
                if opt is None:
                    merged_answers.pop(qid, None)
                else:
                    if opt not in _VALID_OPTION_KEYS:
                        raise CMSValidationError("Selected option must be A, B, C, or D.")
                    merged_answers[qid] = opt
        return merged_answers

    @staticmethod
    def _is_lock_stale(lock: dict[str, Any] | None, now: datetime) -> bool:
        if not isinstance(lock, dict):
            return True
        if lock.get("failed_at") is not None:
            return True
        lease_exp = _as_utc(lock.get("lease_expires_at"))
        return lease_exp is None or lease_exp <= now

    async def _is_submission_persisted_complete(
        self,
        session_doc: dict[str, Any],
        *,
        session: AsyncClientSession | None = None,
    ) -> tuple[bool, dict[str, Any] | None, list[dict[str, Any]]]:
        attempt_doc = await self._attempts.find_one(
            {"session_id": session_doc["session_id"]},
            session=session,
        )
        if attempt_doc is None:
            return False, None, []
        resp_docs = await self._responses.find_many(
            {"attempt_id": attempt_doc["attempt_id"]},
            limit=500,
            session=session,
        )
        expected_q_ids = {item["question_id"] for item in session_doc.get("items", [])}
        persisted_q_ids = {r["question_id"] for r in resp_docs}
        return persisted_q_ids == expected_q_ids, attempt_doc, resp_docs

    async def _mark_submission_failed(
        self,
        *,
        session_id: str,
        firebase_uid: str,
        curriculum_id: CurriculumTrackId,
        worker_id: str,
    ) -> None:
        now = datetime.now(timezone.utc)
        try:
            await self._sessions.find_one_and_update(
                {
                    "session_id": session_id,
                    "firebase_uid": firebase_uid,
                    "curriculum_id": curriculum_id,
                    "status": "submitting",
                    "submission_lock.worker_id": worker_id,
                },
                {
                    "$set": {
                        "updated_at": now,
                        "submission_lock.failed_at": now,
                    }
                },
                return_document=ReturnDocument.AFTER,
            )
        except Exception:
            logger.warning(
                "Unable to mark failed_at on practice session %s submission lock",
                session_id,
            )

    async def _build_attempt_and_responses(
        self,
        session_doc: dict[str, Any],
        *,
        track_id: CurriculumTrackId,
        firebase_uid: str,
        attempt_id: str,
        submitted_at: datetime,
        merged_answers: dict[str, str],
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
        items = sorted(session_doc.get("items", []), key=lambda x: int(x["order"]))
        q_docs = await self._questions.find_many(
            {"curriculum_id": track_id, "topic_id": session_doc["topic_id"]},
            limit=1000,
        )
        v_docs = await self._versions.find_many(
            {"curriculum_id": track_id, "topic_id": session_doc["topic_id"]},
            limit=2000,
        )
        q_map = {q["question_id"]: q for q in q_docs}
        v_map = {v["version_id"]: v for v in v_docs}

        correct_count = 0
        answered_count = 0
        unanswered_count = 0
        review_items: list[dict[str, Any]] = []
        response_docs: list[dict[str, Any]] = []

        for item in items:
            qid = item["question_id"]
            vid = item["version_id"]
            q_doc = q_map.get(qid)
            v_doc = v_map.get(vid)
            if v_doc is None:
                raise CMSNotFoundError("Question version missing during attempt scoring.")

            selected = merged_answers.get(qid)
            if selected is None:
                unanswered_count += 1
            else:
                answered_count += 1

            # Backend-authoritative scoring: never trust client scores or correctness
            is_correct = selected is not None and selected == v_doc["correct_option"]
            if is_correct:
                correct_count += 1

            response_docs.append(
                {
                    "response_id": f"presp_{uuid.uuid4().hex[:12]}",
                    "attempt_id": attempt_id,
                    "session_id": session_doc["session_id"],
                    "firebase_uid": firebase_uid,
                    "curriculum_id": track_id,
                    "semester": int(session_doc["semester"]),
                    "subject_id": session_doc["subject_id"],
                    "unit_id": session_doc["unit_id"],
                    "topic_id": session_doc["topic_id"],
                    "question_id": qid,
                    "version_id": vid,
                    "order": int(item["order"]),
                    "selected_option": selected,
                    "correct_option": v_doc["correct_option"],
                    "is_correct": is_correct,
                    "difficulty": (q_doc or {}).get("difficulty", "medium"),
                    "source_type": (q_doc or {}).get("source_type", "faculty"),
                    "answered_at": submitted_at,
                }
            )
            review_items.append(
                self._format_review_item(
                    q_doc,
                    v_doc,
                    order=int(item["order"]),
                    selected_option=selected,
                    is_correct=is_correct,
                )
            )

        total_questions = len(items)
        incorrect_count = total_questions - correct_count
        accuracy_percent = (
            round((correct_count / total_questions) * 100.0, 1)
            if total_questions > 0
            else 0.0
        )

        attempt_doc = {
            "attempt_id": attempt_id,
            "session_id": session_doc["session_id"],
            "firebase_uid": firebase_uid,
            "curriculum_id": track_id,
            "semester": int(session_doc["semester"]),
            "subject_id": session_doc["subject_id"],
            "subject_code": session_doc.get("subject_code"),
            "subject_name": session_doc["subject_name"],
            "unit_id": session_doc["unit_id"],
            "unit_title": session_doc["unit_title"],
            "topic_id": session_doc["topic_id"],
            "topic_title": session_doc["topic_title"],
            "mode": session_doc["mode"],
            "total_questions": total_questions,
            "answered_count": answered_count,
            "correct_count": correct_count,
            "incorrect_count": incorrect_count,
            "unanswered_count": unanswered_count,
            "accuracy_percent": accuracy_percent,
            "submitted_at": submitted_at,
            "created_at": session_doc.get("created_at") or submitted_at,
        }
        return attempt_doc, response_docs, review_items

    async def _persist_submission_in_tx(
        self,
        mongo_session: AsyncClientSession,
        *,
        session_doc: dict[str, Any],
        worker_id: str,
        attempt_doc: dict[str, Any],
        response_docs: list[dict[str, Any]],
        merged_answers: dict[str, str],
        review_items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        sid = session_doc["session_id"]
        uid = session_doc["firebase_uid"]
        track_id = session_doc["curriculum_id"]
        now = datetime.now(timezone.utc)

        try:
            tx_session = await self._sessions.find_one(
                {"session_id": sid, "firebase_uid": uid, "curriculum_id": track_id},
                session=mongo_session,
            )
            if tx_session is None:
                raise CMSNotFoundError("Practice session not found.")
            if tx_session.get("status") == "submitting":
                lock_owner = (tx_session.get("submission_lock") or {}).get("worker_id")
                if lock_owner != worker_id:
                    raise PracticeDuplicateSubmissionError()

            existing_attempt = await self._attempts.find_one(
                {"session_id": sid},
                session=mongo_session,
            )
            if existing_attempt is None:
                await self._attempts.insert_one(
                    copy.deepcopy(attempt_doc),
                    session=mongo_session,
                )
                final_attempt = attempt_doc
            else:
                final_attempt = existing_attempt

            canonical_attempt_id = final_attempt["attempt_id"]
            existing_resps = await self._responses.find_many(
                {"attempt_id": canonical_attempt_id},
                limit=500,
                session=mongo_session,
            )
            existing_q_ids = {r["question_id"] for r in existing_resps}

            for r_doc in response_docs:
                if r_doc["question_id"] in existing_q_ids:
                    continue
                doc_to_insert = copy.deepcopy(r_doc)
                doc_to_insert["attempt_id"] = canonical_attempt_id
                await self._responses.insert_one(doc_to_insert, session=mongo_session)

            final_filter: dict[str, Any] = {
                "session_id": sid,
                "firebase_uid": uid,
                "curriculum_id": track_id,
            }
            if tx_session.get("status") == "submitting":
                final_filter["status"] = "submitting"
                final_filter["submission_lock.worker_id"] = worker_id

            finalized = await self._sessions.find_one_and_update(
                final_filter,
                {
                    "$set": {
                        "status": "submitted",
                        "attempt_id": canonical_attempt_id,
                        "draft_answers": merged_answers,
                        "submitted_at": final_attempt.get("submitted_at") or now,
                        "updated_at": now,
                    },
                    "$unset": {"submission_lock": ""},
                },
                return_document=ReturnDocument.AFTER,
                session=mongo_session,
            )
            if finalized is None:
                raise PracticeDuplicateSubmissionError()
            return self._format_attempt_result(final_attempt, review_items)
        except Exception as exc:
            transient = _find_transient_tx_error(exc)
            if transient is not None:
                raise transient from exc
            raise

    async def _persist_submission_checkpoint(
        self,
        *,
        session_doc: dict[str, Any],
        worker_id: str,
        attempt_doc: dict[str, Any],
        response_docs: list[dict[str, Any]],
        merged_answers: dict[str, str],
        review_items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        sid = session_doc["session_id"]
        uid = session_doc["firebase_uid"]
        track_id = session_doc["curriculum_id"]
        now = datetime.now(timezone.utc)
        expected_q_ids = {item["question_id"] for item in session_doc.get("items", [])}

        # Checkpoint canonical merged answers onto the active lock so recovery
        # never relies on transient client payloads.
        if session_doc.get("status") == "submitting":
            checkpointed = await self._sessions.find_one_and_update(
                {
                    "session_id": sid,
                    "firebase_uid": uid,
                    "curriculum_id": track_id,
                    "status": "submitting",
                    "submission_lock.worker_id": worker_id,
                },
                {
                    "$set": {
                        "draft_answers": merged_answers,
                        "updated_at": now,
                        "submission_lock.merged_answers": merged_answers,
                    }
                },
                return_document=ReturnDocument.AFTER,
            )
            if checkpointed is None:
                raise PracticeDuplicateSubmissionError()

        # Step 1: Idempotently persist attempt document (one attempt per session_id)
        existing_attempt = await self._attempts.find_one({"session_id": sid})
        if existing_attempt is None:
            try:
                await self._attempts.insert_one(copy.deepcopy(attempt_doc))
                final_attempt = attempt_doc
            except DatabaseDuplicateKeyError:
                existing_attempt = await self._attempts.find_one({"session_id": sid})
                if existing_attempt is None:
                    raise
                final_attempt = existing_attempt
        else:
            final_attempt = existing_attempt

        canonical_attempt_id = final_attempt["attempt_id"]

        # Step 2: Idempotently persist only missing response documents
        existing_resps = await self._responses.find_many(
            {"attempt_id": canonical_attempt_id},
            limit=500,
        )
        existing_q_ids = {r["question_id"] for r in existing_resps}

        for r_doc in response_docs:
            if r_doc["question_id"] in existing_q_ids:
                continue
            doc_to_insert = copy.deepcopy(r_doc)
            doc_to_insert["attempt_id"] = canonical_attempt_id
            try:
                await self._responses.insert_one(doc_to_insert)
                existing_q_ids.add(r_doc["question_id"])
            except DatabaseDuplicateKeyError:
                persisted = await self._responses.find_one(
                    {
                        "attempt_id": canonical_attempt_id,
                        "question_id": r_doc["question_id"],
                    }
                )
                if persisted is None:
                    raise
                existing_q_ids.add(r_doc["question_id"])

        # Step 3: Verify complete persistence before finalizing session -> 'submitted'
        verified_attempt = await self._attempts.find_one({"session_id": sid})
        verified_resps = await self._responses.find_many(
            {"attempt_id": canonical_attempt_id},
            limit=500,
        )
        verified_q_ids = {r["question_id"] for r in verified_resps}
        if verified_attempt is None or verified_q_ids != expected_q_ids:
            raise DatabaseOperationError(
                "Incomplete practice submission persistence prevented finalization."
            )

        final_filter: dict[str, Any] = {
            "session_id": sid,
            "firebase_uid": uid,
            "curriculum_id": track_id,
        }
        if session_doc.get("status") == "submitting":
            final_filter["status"] = "submitting"
            final_filter["submission_lock.worker_id"] = worker_id

        finalized = await self._sessions.find_one_and_update(
            final_filter,
            {
                "$set": {
                    "status": "submitted",
                    "attempt_id": canonical_attempt_id,
                    "draft_answers": merged_answers,
                    "submitted_at": final_attempt.get("submitted_at") or now,
                    "updated_at": now,
                },
                "$unset": {"submission_lock": ""},
            },
            return_document=ReturnDocument.AFTER,
        )
        if finalized is None:
            raise PracticeDuplicateSubmissionError()
        return self._format_attempt_result(final_attempt, review_items)

    async def _persist_locked_submission(
        self,
        session_doc: dict[str, Any],
        *,
        worker_id: str,
        answers_override: dict[str, PracticeOptionKey | None] | None = None,
    ) -> dict[str, Any]:
        sid = session_doc["session_id"]
        uid = session_doc["firebase_uid"]
        track_id = validate_curriculum_track(session_doc["curriculum_id"])
        lock = session_doc.get("submission_lock") or {}
        attempt_id = (
            lock.get("attempt_id")
            or session_doc.get("attempt_id")
            or f"patt_{uuid.uuid4().hex[:12]}"
        )
        submitted_at = (
            _as_utc(lock.get("submitted_at"))
            or _as_utc(session_doc.get("submitted_at"))
            or datetime.now(timezone.utc)
        )

        try:
            merged_answers = self._compute_merged_answers(session_doc, answers_override)
            attempt_doc, response_docs, review_items = await self._build_attempt_and_responses(
                session_doc,
                track_id=track_id,
                firebase_uid=uid,
                attempt_id=attempt_id,
                submitted_at=submitted_at,
                merged_answers=merged_answers,
            )

            tx_client = self._get_transaction_client()
            if tx_client is not None:
                try:
                    async with tx_client.start_session() as mongo_session:
                        return await mongo_session.with_transaction(
                            lambda s: self._persist_submission_in_tx(
                                s,
                                session_doc=session_doc,
                                worker_id=worker_id,
                                attempt_doc=attempt_doc,
                                response_docs=response_docs,
                                merged_answers=merged_answers,
                                review_items=review_items,
                            )
                        )
                except Exception as exc:
                    if not _is_transaction_unsupported_error(exc):
                        raise

            return await self._persist_submission_checkpoint(
                session_doc=session_doc,
                worker_id=worker_id,
                attempt_doc=attempt_doc,
                response_docs=response_docs,
                merged_answers=merged_answers,
                review_items=review_items,
            )
        except PracticeDuplicateSubmissionError:
            raise
        except Exception:
            if session_doc.get("status") == "submitting":
                await self._mark_submission_failed(
                    session_id=sid,
                    firebase_uid=uid,
                    curriculum_id=track_id,
                    worker_id=worker_id,
                )
            raise

    async def _acquire_recovery_lock(
        self,
        session_doc: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str]:
        now = datetime.now(timezone.utc)
        lock = session_doc.get("submission_lock")
        if session_doc.get("status") == "submitting" and not self._is_lock_stale(lock, now):
            return None, ""

        new_worker_id = f"wkr_{uuid.uuid4().hex[:10]}"
        lease_until = now + timedelta(seconds=_SUBMISSION_LEASE_SECONDS)
        attempt_id = (
            (lock or {}).get("attempt_id")
            if isinstance(lock, dict)
            else None
        ) or session_doc.get("attempt_id") or f"patt_{uuid.uuid4().hex[:12]}"
        submitted_at = (
            _as_utc((lock or {}).get("submitted_at"))
            if isinstance(lock, dict)
            else None
        ) or _as_utc(session_doc.get("submitted_at")) or now

        sid = session_doc["session_id"]
        uid = session_doc["firebase_uid"]
        track_id = session_doc["curriculum_id"]

        if session_doc.get("status") == "submitting":
            prev_worker = lock.get("worker_id") if isinstance(lock, dict) else None
            filter_q: dict[str, Any] = {
                "session_id": sid,
                "firebase_uid": uid,
                "curriculum_id": track_id,
                "status": "submitting",
            }
            if prev_worker is not None:
                filter_q["submission_lock.worker_id"] = prev_worker

            claimed = await self._sessions.find_one_and_update(
                filter_q,
                {
                    "$set": {
                        "updated_at": now,
                        "submission_lock.attempt_id": attempt_id,
                        "submission_lock.worker_id": new_worker_id,
                        "submission_lock.submitted_at": submitted_at,
                        "submission_lock.lease_expires_at": lease_until,
                        "submission_lock.failed_at": None,
                    }
                },
                return_document=ReturnDocument.AFTER,
            )
            return claimed, new_worker_id

        if session_doc.get("status") == "submitted":
            complete, _, _ = await self._is_submission_persisted_complete(session_doc)
            if complete:
                return None, ""
            prev_worker = lock.get("worker_id") if isinstance(lock, dict) else None
            if isinstance(lock, dict) and not self._is_lock_stale(lock, now):
                return None, ""
            filter_sub: dict[str, Any] = {
                "session_id": sid,
                "firebase_uid": uid,
                "curriculum_id": track_id,
                "status": "submitted",
            }
            if prev_worker is not None:
                filter_sub["submission_lock.worker_id"] = prev_worker
            claimed_sub = await self._sessions.find_one_and_update(
                filter_sub,
                {
                    "$set": {
                        "status": "submitting",
                        "attempt_id": attempt_id,
                        "submitted_at": submitted_at,
                        "updated_at": now,
                        "submission_lock": {
                            "attempt_id": attempt_id,
                            "worker_id": new_worker_id,
                            "submitted_at": submitted_at,
                            "lease_expires_at": lease_until,
                            "failed_at": None,
                            "submitted_answers": None,
                        },
                    }
                },
                return_document=ReturnDocument.AFTER,
            )
            return claimed_sub, new_worker_id

        return None, ""

    async def _reconcile_session_submission_if_stale(
        self,
        session_doc: dict[str, Any],
    ) -> bool:
        status_val = session_doc.get("status")
        if status_val == "in_progress":
            return False
        if status_val == "submitted":
            complete, _, _ = await self._is_submission_persisted_complete(session_doc)
            if complete:
                return False

        recovered_doc, worker_id = await self._acquire_recovery_lock(session_doc)
        if recovered_doc is None:
            return False

        try:
            await self._persist_locked_submission(recovered_doc, worker_id=worker_id)
            return True
        except PracticeDuplicateSubmissionError:
            return False

    async def submit_session(
        self,
        *,
        firebase_uid: str,
        curriculum_id: CurriculumTrackId,
        session_id: str,
        answers: dict[str, PracticeOptionKey | None] | None = None,
    ) -> dict[str, Any]:
        track_id = validate_curriculum_track(curriculum_id)
        sid = session_id.strip()
        session_doc = await self._sessions.find_one(
            {
                "session_id": sid,
                "firebase_uid": firebase_uid,
                "curriculum_id": track_id,
            }
        )
        if session_doc is None:
            raise CMSNotFoundError("Practice session not found.")

        self._validate_submit_answers_payload(session_doc.get("items", []), answers)

        now = datetime.now(timezone.utc)
        attempt_id = f"patt_{uuid.uuid4().hex[:12]}"
        worker_id = f"wkr_{uuid.uuid4().hex[:10]}"
        lease_until = now + timedelta(seconds=_SUBMISSION_LEASE_SECONDS)

        # Atomic state transition out of 'in_progress' BEFORE scoring or persisting.
        # ReturnDocument.AFTER guarantees we observe every save_answer committed
        # before submission closed, while any concurrent/later save_answer fails with 409.
        claimed = await self._sessions.find_one_and_update(
            {
                "session_id": sid,
                "firebase_uid": firebase_uid,
                "curriculum_id": track_id,
                "status": "in_progress",
            },
            {
                "$set": {
                    "status": "submitting",
                    "attempt_id": attempt_id,
                    "submitted_at": now,
                    "updated_at": now,
                    "submission_lock": {
                        "attempt_id": attempt_id,
                        "worker_id": worker_id,
                        "submitted_at": now,
                        "lease_expires_at": lease_until,
                        "failed_at": None,
                        "submitted_answers": copy.deepcopy(answers) if answers is not None else None,
                    },
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if claimed is not None:
            return await self._persist_locked_submission(
                claimed,
                worker_id=worker_id,
                answers_override=answers,
            )

        # Session was NOT 'in_progress': inspect whether it is already finalized,
        # actively being submitted by another worker, or recoverable after partial failure.
        latest = await self._sessions.find_one(
            {
                "session_id": sid,
                "firebase_uid": firebase_uid,
                "curriculum_id": track_id,
            }
        )
        if latest is None:
            raise CMSNotFoundError("Practice session not found.")

        if latest.get("status") == "submitted":
            complete, _, _ = await self._is_submission_persisted_complete(latest)
            if complete:
                raise PracticeDuplicateSubmissionError()

        recovered, rec_worker_id = await self._acquire_recovery_lock(latest)
        if recovered is None:
            raise PracticeDuplicateSubmissionError()

        return await self._persist_locked_submission(recovered, worker_id=rec_worker_id)

    @staticmethod
    def _format_attempt_summary(attempt_doc: dict[str, Any]) -> dict[str, Any]:
        sub_at = attempt_doc.get("submitted_at")
        return {
            "attempt_id": attempt_doc["attempt_id"],
            "session_id": attempt_doc["session_id"],
            "curriculum_id": attempt_doc["curriculum_id"],
            "semester": int(attempt_doc["semester"]),
            "subject_id": attempt_doc["subject_id"],
            "subject_code": attempt_doc.get("subject_code"),
            "subject_name": attempt_doc["subject_name"],
            "unit_id": attempt_doc["unit_id"],
            "unit_title": attempt_doc["unit_title"],
            "topic_id": attempt_doc["topic_id"],
            "topic_title": attempt_doc["topic_title"],
            "mode": attempt_doc["mode"],
            "total_questions": int(attempt_doc["total_questions"]),
            "answered_count": int(attempt_doc["answered_count"]),
            "correct_count": int(attempt_doc["correct_count"]),
            "incorrect_count": int(attempt_doc["incorrect_count"]),
            "unanswered_count": int(attempt_doc.get("unanswered_count", 0)),
            "accuracy_percent": float(attempt_doc["accuracy_percent"]),
            "submitted_at": (
                sub_at.isoformat() if isinstance(sub_at, datetime) else str(sub_at or "")
            ),
        }

    def _format_attempt_result(
        self,
        attempt_doc: dict[str, Any],
        review_items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return {
            "attempt": self._format_attempt_summary(attempt_doc),
            "responses": review_items,
        }

    async def get_attempt_result(
        self,
        *,
        firebase_uid: str,
        curriculum_id: CurriculumTrackId,
        attempt_id: str,
    ) -> dict[str, Any]:
        track_id = validate_curriculum_track(curriculum_id)
        attempt_doc = await self._attempts.find_one(
            {
                "attempt_id": attempt_id.strip(),
                "firebase_uid": firebase_uid,
                "curriculum_id": track_id,
            }
        )
        if attempt_doc is None:
            raise CMSNotFoundError("Practice attempt not found.")

        resp_docs = await self._responses.find_many(
            {"attempt_id": attempt_doc["attempt_id"], "firebase_uid": firebase_uid},
            sort=[("order", 1)],
            limit=200,
        )
        expected_total = int(attempt_doc.get("total_questions", 0))
        if len(resp_docs) < expected_total and attempt_doc.get("session_id"):
            session_doc = await self._sessions.find_one(
                {
                    "session_id": attempt_doc["session_id"],
                    "firebase_uid": firebase_uid,
                    "curriculum_id": track_id,
                }
            )
            if session_doc is not None and await self._reconcile_session_submission_if_stale(
                session_doc
            ):
                resp_docs = await self._responses.find_many(
                    {"attempt_id": attempt_doc["attempt_id"], "firebase_uid": firebase_uid},
                    sort=[("order", 1)],
                    limit=200,
                )

        q_docs = await self._questions.find_many(
            {"curriculum_id": track_id, "topic_id": attempt_doc["topic_id"]},
            limit=1000,
        )
        v_docs = await self._versions.find_many(
            {"curriculum_id": track_id, "topic_id": attempt_doc["topic_id"]},
            limit=2000,
        )
        q_map = {q["question_id"]: q for q in q_docs}
        v_map = {v["version_id"]: v for v in v_docs}

        review_items: list[dict[str, Any]] = []
        for r in resp_docs:
            v_doc = v_map.get(r["version_id"])
            if v_doc is None:
                continue
            review_items.append(
                self._format_review_item(
                    q_map.get(r["question_id"]),
                    v_doc,
                    order=int(r.get("order", 1)),
                    selected_option=r.get("selected_option"),
                    is_correct=bool(r.get("is_correct", False)),
                )
            )
        review_items.sort(key=lambda item: item["order"])
        return self._format_attempt_result(attempt_doc, review_items)

    async def get_student_progress(
        self,
        *,
        firebase_uid: str,
        curriculum_id: CurriculumTrackId,
    ) -> dict[str, Any]:
        track_id = validate_curriculum_track(curriculum_id)
        stalled_sessions = await self._sessions.find_many(
            {
                "firebase_uid": firebase_uid,
                "curriculum_id": track_id,
                "status": "submitting",
            },
            limit=25,
        )
        for stalled in stalled_sessions:
            try:
                await self._reconcile_session_submission_if_stale(stalled)
            except Exception:
                logger.warning(
                    "Deferred reconciliation for stalled practice session %s",
                    stalled.get("session_id"),
                )

        attempts = await self._attempts.find_many(
            {"firebase_uid": firebase_uid, "curriculum_id": track_id},
            sort=[("submitted_at", -1)],
            limit=500,
        )

        total_attempts = len(attempts)
        total_questions = 0
        total_correct = 0
        by_subject: dict[str, dict[str, Any]] = {}
        by_topic: dict[str, dict[str, Any]] = {}

        for att in attempts:
            q_cnt = int(att.get("total_questions", 0))
            c_cnt = int(att.get("correct_count", 0))
            total_questions += q_cnt
            total_correct += c_cnt

            sid = att["subject_id"]
            sub_entry = by_subject.setdefault(
                sid,
                {
                    "subject_id": sid,
                    "subject_code": att.get("subject_code"),
                    "subject_name": att.get("subject_name"),
                    "semester": int(att["semester"]),
                    "attempts": 0,
                    "questions_attempted": 0,
                    "correct_count": 0,
                    "incorrect_count": 0,
                    "accuracy_percent": 0.0,
                },
            )
            sub_entry["attempts"] += 1
            sub_entry["questions_attempted"] += q_cnt
            sub_entry["correct_count"] += c_cnt
            sub_entry["incorrect_count"] += q_cnt - c_cnt

            tid = att["topic_id"]
            sub_at = att.get("submitted_at")
            sub_iso = sub_at.isoformat() if isinstance(sub_at, datetime) else str(sub_at or "")
            top_entry = by_topic.setdefault(
                tid,
                {
                    "topic_id": tid,
                    "topic_title": att.get("topic_title"),
                    "unit_id": att.get("unit_id"),
                    "subject_id": sid,
                    "subject_code": att.get("subject_code"),
                    "semester": int(att["semester"]),
                    "attempts": 0,
                    "questions_attempted": 0,
                    "correct_count": 0,
                    "incorrect_count": 0,
                    "accuracy_percent": 0.0,
                    "last_attempted_at": sub_iso,
                },
            )
            top_entry["attempts"] += 1
            top_entry["questions_attempted"] += q_cnt
            top_entry["correct_count"] += c_cnt
            top_entry["incorrect_count"] += q_cnt - c_cnt

        for entry in by_subject.values():
            q_a = entry["questions_attempted"]
            entry["accuracy_percent"] = round((entry["correct_count"] / q_a) * 100.0, 1) if q_a > 0 else 0.0
        for entry in by_topic.values():
            q_a = entry["questions_attempted"]
            entry["accuracy_percent"] = round((entry["correct_count"] / q_a) * 100.0, 1) if q_a > 0 else 0.0

        total_incorrect = total_questions - total_correct
        overall_accuracy = (
            round((total_correct / total_questions) * 100.0, 1)
            if total_questions > 0
            else 0.0
        )

        subject_list = sorted(
            by_subject.values(),
            key=lambda x: (x["semester"], x.get("subject_name") or ""),
        )
        topic_list = sorted(
            by_topic.values(),
            key=lambda x: (x["accuracy_percent"], -x["questions_attempted"]),
        )
        recent_attempts = [self._format_attempt_summary(a) for a in attempts[:20]]

        return {
            "curriculum_id": track_id,
            "overall": {
                "total_attempts": total_attempts,
                "questions_attempted": total_questions,
                "correct_count": total_correct,
                "incorrect_count": total_incorrect,
                "accuracy_percent": overall_accuracy,
            },
            "by_subject": subject_list,
            "by_topic": topic_list,
            "recent_attempts": recent_attempts,
        }
