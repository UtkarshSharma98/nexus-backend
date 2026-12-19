"""Study Hub CMS, content versioning, review workflow, ingestion pipeline, and student delivery."""

import csv
from datetime import datetime, timezone
import hashlib
import io
import logging
from pathlib import Path
import re
from typing import Any, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import get_settings
from app.services.curriculum_service import (
    CURRICULUM_TRACK_REGISTRY,
    CurriculumTrackId,
    VALID_CURRICULUM_IDS,
)
from app.services.db_service import DatabaseDuplicateKeyError, MongoCollectionService

logger = logging.getLogger("uv_edtech.cms")

CMSReviewStatus = Literal[
    "draft",
    "in_review",
    "approved",
    "published",
    "rejected",
    "revision_requested",
    "archived",
]
CMSReviewAction = Literal["approve", "reject", "request_revision"]
CMSBetaSemester = Literal[1, 2, 3, 4]
CMSExtractionStatus = Literal["extracted", "partial", "flagged"]
CMSVerificationStatus = Literal["source_verified", "flagged_for_review", "unverified"]

MAX_PDF_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MB
_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_VALID_EXTRACTION_STATUSES = {"extracted", "partial", "flagged"}
_VALID_VERIFICATION_STATUSES = {"source_verified", "flagged_for_review", "unverified"}
_OFFICIAL_SYLLABUS_VERIFICATION_STATUSES = frozenset(
    {"source_verified", "flagged_for_review"}
)


class CMSError(Exception):
    """Base error for Study Hub CMS operations."""


class CMSValidationError(CMSError):
    """Raised when hierarchy, content, or ingestion payloads violate schema rules."""


class CMSNotFoundError(CMSError):
    """Raised when a subject, unit, topic, version, or source record is missing."""


class CMSConflictError(CMSError):
    """Raised on duplicate slugs/codes or conflicting curriculum operations."""


class CMSWorkflowError(CMSError):
    """Raised on invalid review/publish state transitions."""

    def __init__(self, message: str, *, code: str = "WORKFLOW_INVALID") -> None:
        super().__init__(message)
        self.code = code


class CMSSelfApprovalForbiddenError(CMSWorkflowError):
    """Raised when an author attempts to approve their own submission without authorization."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="SELF_APPROVAL_FORBIDDEN")


def _clean_text(value: str | None) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())


def _clean_multiline(value: str | None) -> str:
    if not isinstance(value, str):
        return ""
    return "\n".join(line.rstrip() for line in value.strip().splitlines()).strip()


def _clean_optional_text(value: str | None) -> str | None:
    cleaned = _clean_text(value)
    return cleaned or None


def _clean_string_list(items: list[str] | None) -> list[str]:
    if not items:
        return []
    out: list[str] = []
    for item in items:
        cleaned = _clean_multiline(item)
        if cleaned:
            out.append(cleaned)
    return out


def _validate_safe_url(url: str | None) -> str | None:
    cleaned = _clean_text(url)
    if not cleaned:
        return None
    lower = cleaned.lower()
    if lower.startswith(("https://", "http://", "/api/")):
        return cleaned
    raise ValueError("URLs must start with https://, http://, or /api/.")


def _normalize_credits(credits: int | float | None) -> int | float | None:
    if credits is None:
        return None
    if isinstance(credits, bool) or not isinstance(credits, (int, float)):
        raise CMSValidationError("Credits must be a non-negative number.")
    if credits < 0 or credits > 100:
        raise CMSValidationError("Credits must be between 0 and 100.")
    return int(credits) if float(credits).is_integer() else round(float(credits), 2)


def _normalize_provenance_fields(
    *,
    source_document: str | None = None,
    source_page: str | int | None = None,
    source_url: str | None = None,
    extraction_status: str | None = None,
    verification_status: str | None = None,
    verification_notes: str | None = None,
) -> dict[str, Any]:
    clean_doc = _clean_optional_text(source_document)
    if source_page is None:
        clean_page = None
    elif isinstance(source_page, int) and not isinstance(source_page, bool):
        clean_page = str(source_page)
    else:
        clean_page = _clean_optional_text(str(source_page))

    try:
        clean_url = _validate_safe_url(source_url)
    except ValueError as exc:
        raise CMSValidationError(str(exc)) from exc

    clean_ext = _clean_optional_text(extraction_status)
    if clean_ext is not None and clean_ext not in _VALID_EXTRACTION_STATUSES:
        raise CMSValidationError(
            f"Unsupported extraction_status '{clean_ext}'. Allowed: {sorted(_VALID_EXTRACTION_STATUSES)}."
        )
    clean_ver = _clean_optional_text(verification_status)
    if clean_ver is not None and clean_ver not in _VALID_VERIFICATION_STATUSES:
        raise CMSValidationError(
            f"Unsupported verification_status '{clean_ver}'. Allowed: {sorted(_VALID_VERIFICATION_STATUSES)}."
        )
    clean_notes = _clean_multiline(verification_notes) or None

    return {
        "source_document": clean_doc,
        "source_page": clean_page,
        "source_url": clean_url,
        "extraction_status": clean_ext,
        "verification_status": clean_ver,
        "verification_notes": clean_notes,
    }


def slugify(text: str, *, fallback_prefix: str = "item") -> str:
    base = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    base = re.sub(r"-{2,}", "-", base)
    if not base:
        return f"{fallback_prefix}-{uuid.uuid4().hex[:6]}"
    return base[:80]


def normalize_slug(raw_slug: str | None, fallback_title: str, *, prefix: str) -> str:
    if raw_slug is not None and raw_slug.strip():
        candidate = raw_slug.strip().lower()
        if not _SLUG_RE.fullmatch(candidate) or len(candidate) > 90:
            raise CMSValidationError(
                "Slug must contain lowercase letters, numbers, and hyphens only."
            )
        return candidate
    return slugify(fallback_title, fallback_prefix=prefix)


def validate_curriculum_track(curriculum_id: str) -> CurriculumTrackId:
    if curriculum_id not in VALID_CURRICULUM_IDS:
        raise CMSValidationError(
            f"Unsupported curriculum track '{curriculum_id}'. Allowed tracks: {sorted(VALID_CURRICULUM_IDS)}."
        )
    return curriculum_id  # type: ignore[return-value]


def validate_semester_number(semester: int) -> CMSBetaSemester:
    if isinstance(semester, bool) or semester not in (1, 2, 3, 4):
        raise CMSValidationError("Semester must be an integer between 1 and 4.")
    return int(semester)  # type: ignore[return-value]


class DefinitionItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    term: str = Field(min_length=1, max_length=200)
    definition: str = Field(min_length=1, max_length=2000)

    @field_validator("term", "definition")
    @classmethod
    def _clean(cls, v: str) -> str:
        cleaned = _clean_multiline(v)
        if not cleaned:
            raise ValueError("Definition term and explanation are required.")
        return cleaned


class TableItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    caption: str = Field(min_length=1, max_length=300)
    headers: list[str] = Field(min_length=1, max_length=20)
    rows: list[list[str]] = Field(default_factory=list, max_length=200)

    @field_validator("caption")
    @classmethod
    def _clean_caption(cls, v: str) -> str:
        cleaned = _clean_text(v)
        if not cleaned:
            raise ValueError("Table caption is required.")
        return cleaned

    @field_validator("headers")
    @classmethod
    def _clean_headers(cls, v: list[str]) -> list[str]:
        cleaned = [_clean_text(col) for col in v if _clean_text(col)]
        if not cleaned:
            raise ValueError("At least one table header is required.")
        return cleaned

    @field_validator("rows")
    @classmethod
    def _clean_rows(cls, v: list[list[str]]) -> list[list[str]]:
        return [[_clean_text(cell) for cell in row] for row in v]


class ExampleItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    explanation: str = Field(min_length=1, max_length=3000)

    @field_validator("title", "explanation")
    @classmethod
    def _clean_example(cls, v: str) -> str:
        cleaned = _clean_multiline(v)
        if not cleaned:
            raise ValueError("Example title and explanation are required.")
        return cleaned


class DiagramItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    caption: str = Field(min_length=1, max_length=1000)
    image_url: str | None = Field(default=None, max_length=500)
    source_file_id: str | None = Field(default=None, max_length=120)

    @field_validator("title", "caption")
    @classmethod
    def _clean_diag(cls, v: str) -> str:
        cleaned = _clean_multiline(v)
        if not cleaned:
            raise ValueError("Diagram title and caption are required.")
        return cleaned

    @field_validator("image_url")
    @classmethod
    def _check_url(cls, v: str | None) -> str | None:
        return _validate_safe_url(v)

    @field_validator("source_file_id")
    @classmethod
    def _clean_source_id(cls, v: str | None) -> str | None:
        return _clean_optional_text(v)


class SourceAttributionItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=300)
    citation: str = Field(default="", max_length=1000)
    url: str | None = Field(default=None, max_length=500)
    source_file_id: str | None = Field(default=None, max_length=120)
    provenance: str = Field(default="", max_length=500)

    @field_validator("title", "citation", "provenance")
    @classmethod
    def _clean_fields(cls, v: str) -> str:
        return _clean_multiline(v)

    @field_validator("title")
    @classmethod
    def _require_title(cls, v: str) -> str:
        if not v:
            raise ValueError("Reference title is required.")
        return v

    @field_validator("url")
    @classmethod
    def _check_url(cls, v: str | None) -> str | None:
        return _validate_safe_url(v)

    @field_validator("source_file_id")
    @classmethod
    def _clean_source_id(cls, v: str | None) -> str | None:
        return _clean_optional_text(v)


class TopicContentPayload(BaseModel):
    """Structured learning material sections edited and versioned in the CMS."""

    model_config = ConfigDict(extra="forbid")

    topic_introduction: str = Field(default="", max_length=5000)
    learning_objectives: list[str] = Field(default_factory=list, max_length=50)
    detailed_explanation: list[str] = Field(default_factory=list, max_length=100)
    definitions: list[DefinitionItem] = Field(default_factory=list, max_length=100)
    key_points: list[str] = Field(default_factory=list, max_length=100)
    tables: list[TableItem] = Field(default_factory=list, max_length=30)
    examples: list[ExampleItem] = Field(default_factory=list, max_length=50)
    diagrams: list[DiagramItem] = Field(default_factory=list, max_length=30)
    exam_highlights: list[str] = Field(default_factory=list, max_length=50)
    revision_summary: list[str] = Field(default_factory=list, max_length=50)
    related_topic_ids: list[str] = Field(default_factory=list, max_length=30)
    references: list[SourceAttributionItem] = Field(default_factory=list, max_length=50)

    @field_validator("topic_introduction")
    @classmethod
    def _clean_intro(cls, v: str) -> str:
        return _clean_multiline(v)

    @field_validator(
        "learning_objectives",
        "detailed_explanation",
        "key_points",
        "exam_highlights",
        "revision_summary",
    )
    @classmethod
    def _clean_lists(cls, v: list[str]) -> list[str]:
        return _clean_string_list(v)

    @field_validator("related_topic_ids")
    @classmethod
    def _clean_related(cls, v: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for raw in v:
            cleaned = _clean_text(raw)
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                out.append(cleaned)
        return out


class IngestionValidationErrorItem(BaseModel):
    location: str
    field: str | None = None
    message: str


class IngestionDuplicateItem(BaseModel):
    entity_type: Literal["subject", "unit", "topic"]
    key: str
    message: str


class CMSService:
    """Manages curriculum CMS hierarchy, content versions, review workflow, ingestion, and student delivery."""

    def __init__(
        self,
        database: AsyncDatabase | None = None,
        *,
        upload_dir: Path | None = None,
        allow_self_approval: bool | None = None,
    ) -> None:
        self._database = database
        settings = get_settings()
        self._upload_dir = upload_dir or settings.resolved_cms_upload_dir
        self._allow_self_approval = (
            settings.cms_allow_self_approval
            if allow_self_approval is None
            else bool(allow_self_approval)
        )
        self._subjects = MongoCollectionService("curriculum_subjects", database=database)
        self._units = MongoCollectionService("curriculum_units", database=database)
        self._topics = MongoCollectionService("curriculum_topics", database=database)
        self._versions = MongoCollectionService(
            "curriculum_content_versions", database=database
        )
        self._reviews = MongoCollectionService(
            "curriculum_review_records", database=database
        )
        self._sources = MongoCollectionService(
            "curriculum_source_references", database=database
        )
        self._import_jobs = MongoCollectionService(
            "curriculum_import_jobs", database=database
        )
        self._progress = MongoCollectionService(
            "user_study_progress", database=database
        )

    def _has_collection(self, collection_name: str) -> bool:
        if isinstance(self._database, dict):
            return collection_name in self._database
        return True

    @staticmethod
    def _strip_mongo_id(doc: dict[str, Any] | None) -> dict[str, Any] | None:
        if doc is None:
            return None
        cleaned = dict(doc)
        cleaned.pop("_id", None)
        return cleaned

    @staticmethod
    def _strip_mongo_list(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {k: v for k, v in doc.items() if k != "_id"}
            for doc in docs
        ]

    # ------------------------------------------------------------------
    # Hierarchy CRUD (Subject -> Unit -> Topic)
    # ------------------------------------------------------------------

    async def create_subject(
        self,
        *,
        curriculum_id: str,
        semester: int,
        name: str,
        code: str | None = None,
        slug: str | None = None,
        description: str | None = None,
        order: int = 1,
        actor_uid: str,
        source_attribution: str | None = None,
        course_type: str | None = None,
        credits: int | float | None = None,
        teaching_hours: str | None = None,
        practical_hours: str | None = None,
        assessment_details: str | None = None,
        prerequisites_notes: str | None = None,
        scope: str | None = None,
        objectives: list[str] | None = None,
        source_document: str | None = None,
        source_page: str | int | None = None,
        source_url: str | None = None,
        extraction_status: str | None = None,
        verification_status: str | None = None,
        verification_notes: str | None = None,
    ) -> dict[str, Any]:
        track_id = validate_curriculum_track(curriculum_id)
        sem_num = validate_semester_number(semester)
        clean_name = _clean_text(name)
        if len(clean_name) < 2 or len(clean_name) > 200:
            raise CMSValidationError("Subject name must be between 2 and 200 characters.")
        clean_code = _clean_optional_text(code)
        if clean_code and len(clean_code) > 40:
            raise CMSValidationError("Subject code cannot exceed 40 characters.")
        clean_slug = normalize_slug(slug, clean_name, prefix="subject")
        clean_desc = _clean_multiline(description) or None
        provenance = _normalize_provenance_fields(
            source_document=source_document,
            source_page=source_page,
            source_url=source_url,
            extraction_status=extraction_status,
            verification_status=verification_status,
            verification_notes=verification_notes,
        )

        existing_slug = await self._subjects.find_one(
            {"curriculum_id": track_id, "slug": clean_slug}
        )
        if existing_slug is not None:
            raise CMSConflictError(
                f"Subject slug '{clean_slug}' already exists in track '{track_id}'."
            )
        if clean_code:
            existing_code = await self._subjects.find_one(
                {"curriculum_id": track_id, "semester": sem_num, "code": clean_code}
            )
            if existing_code is not None:
                raise CMSConflictError(
                    f"Subject code '{clean_code}' already exists in '{track_id}' Semester {sem_num}."
                )

        now = datetime.now(timezone.utc)
        doc = {
            "subject_id": f"sub_{uuid.uuid4().hex[:12]}",
            "curriculum_id": track_id,
            "semester": sem_num,
            "code": clean_code,
            "name": clean_name,
            "slug": clean_slug,
            "description": clean_desc,
            "order": max(1, int(order)),
            "source_attribution": _clean_optional_text(source_attribution),
            "course_type": _clean_optional_text(course_type),
            "credits": _normalize_credits(credits),
            "teaching_hours": _clean_optional_text(teaching_hours),
            "practical_hours": _clean_optional_text(practical_hours),
            "assessment_details": _clean_multiline(assessment_details) or None,
            "prerequisites_notes": _clean_multiline(prerequisites_notes) or None,
            "scope": _clean_multiline(scope) or None,
            "objectives": _clean_string_list(objectives),
            **provenance,
            "archived": False,
            "created_by_uid": actor_uid,
            "updated_by_uid": actor_uid,
            "created_at": now,
            "updated_at": now,
        }
        try:
            await self._subjects.insert_one(doc)
        except DatabaseDuplicateKeyError as exc:
            raise CMSConflictError("Duplicate subject in curriculum track.") from exc
        return self._strip_mongo_id(doc) or doc

    async def update_subject(
        self,
        subject_id: str,
        *,
        name: str | None = None,
        code: str | None = None,
        description: str | None = None,
        order: int | None = None,
        archived: bool | None = None,
        course_type: str | None = None,
        credits: int | float | None = None,
        teaching_hours: str | None = None,
        practical_hours: str | None = None,
        assessment_details: str | None = None,
        prerequisites_notes: str | None = None,
        scope: str | None = None,
        objectives: list[str] | None = None,
        verification_status: str | None = None,
        verification_notes: str | None = None,
        actor_uid: str,
    ) -> dict[str, Any]:
        existing = await self._subjects.find_one({"subject_id": subject_id})
        if existing is None:
            raise CMSNotFoundError("Subject not found.")

        updates: dict[str, Any] = {
            "updated_by_uid": actor_uid,
            "updated_at": datetime.now(timezone.utc),
        }
        if name is not None:
            clean_name = _clean_text(name)
            if len(clean_name) < 2 or len(clean_name) > 200:
                raise CMSValidationError(
                    "Subject name must be between 2 and 200 characters."
                )
            updates["name"] = clean_name
        if code is not None:
            clean_code = _clean_optional_text(code)
            if clean_code and clean_code != existing.get("code"):
                dup = await self._subjects.find_one(
                    {
                        "curriculum_id": existing["curriculum_id"],
                        "semester": existing["semester"],
                        "code": clean_code,
                    }
                )
                if dup is not None and dup.get("subject_id") != subject_id:
                    raise CMSConflictError(
                        f"Subject code '{clean_code}' already exists in this track and semester."
                    )
            updates["code"] = clean_code
        if description is not None:
            updates["description"] = _clean_multiline(description) or None
        if order is not None:
            updates["order"] = max(1, int(order))
        if archived is not None:
            updates["archived"] = bool(archived)
        if course_type is not None:
            updates["course_type"] = _clean_optional_text(course_type)
        if credits is not None:
            updates["credits"] = _normalize_credits(credits)
        if teaching_hours is not None:
            updates["teaching_hours"] = _clean_optional_text(teaching_hours)
        if practical_hours is not None:
            updates["practical_hours"] = _clean_optional_text(practical_hours)
        if assessment_details is not None:
            updates["assessment_details"] = _clean_multiline(assessment_details) or None
        if prerequisites_notes is not None:
            updates["prerequisites_notes"] = _clean_multiline(prerequisites_notes) or None
        if scope is not None:
            updates["scope"] = _clean_multiline(scope) or None
        if objectives is not None:
            updates["objectives"] = _clean_string_list(objectives)
        if verification_status is not None or verification_notes is not None:
            prov = _normalize_provenance_fields(
                verification_status=verification_status,
                verification_notes=verification_notes,
            )
            if verification_status is not None:
                updates["verification_status"] = prov["verification_status"]
            if verification_notes is not None:
                updates["verification_notes"] = prov["verification_notes"]

        updated = await self._subjects.find_one_and_update(
            {"subject_id": subject_id},
            {"$set": updates},
            return_document=ReturnDocument.AFTER,
        )
        if updated is None:
            raise CMSNotFoundError("Subject not found.")
        return self._strip_mongo_id(updated) or updated

    async def create_unit(
        self,
        *,
        curriculum_id: str,
        subject_id: str,
        title: str,
        slug: str | None = None,
        summary: str | None = None,
        order: int = 1,
        actor_uid: str,
        unit_number: str | None = None,
        unit_hours: str | None = None,
        source_document: str | None = None,
        source_page: str | int | None = None,
        source_url: str | None = None,
        extraction_status: str | None = None,
        verification_status: str | None = None,
        verification_notes: str | None = None,
    ) -> dict[str, Any]:
        track_id = validate_curriculum_track(curriculum_id)
        subject = await self._subjects.find_one({"subject_id": subject_id})
        if subject is None:
            raise CMSNotFoundError("Parent subject not found.")
        if subject.get("curriculum_id") != track_id:
            raise CMSValidationError(
                "Cross-track reference forbidden: unit curriculum_id must match parent subject."
            )

        clean_title = _clean_text(title)
        if len(clean_title) < 2 or len(clean_title) > 200:
            raise CMSValidationError("Unit title must be between 2 and 200 characters.")
        clean_slug = normalize_slug(slug, clean_title, prefix="unit")
        provenance = _normalize_provenance_fields(
            source_document=source_document,
            source_page=source_page,
            source_url=source_url,
            extraction_status=extraction_status,
            verification_status=verification_status,
            verification_notes=verification_notes,
        )
        existing = await self._units.find_one(
            {"curriculum_id": track_id, "subject_id": subject_id, "slug": clean_slug}
        )
        if existing is not None:
            raise CMSConflictError(
                f"Unit slug '{clean_slug}' already exists in this subject."
            )

        now = datetime.now(timezone.utc)
        doc = {
            "unit_id": f"unit_{uuid.uuid4().hex[:12]}",
            "curriculum_id": track_id,
            "semester": int(subject["semester"]),
            "subject_id": subject_id,
            "slug": clean_slug,
            "order": max(1, int(order)),
            "title": clean_title,
            "summary": _clean_multiline(summary) or None,
            "unit_number": _clean_optional_text(unit_number),
            "unit_hours": _clean_optional_text(unit_hours),
            **provenance,
            "archived": False,
            "created_by_uid": actor_uid,
            "updated_by_uid": actor_uid,
            "created_at": now,
            "updated_at": now,
        }
        try:
            await self._units.insert_one(doc)
        except DatabaseDuplicateKeyError as exc:
            raise CMSConflictError("Duplicate unit in subject.") from exc
        return self._strip_mongo_id(doc) or doc

    async def update_unit(
        self,
        unit_id: str,
        *,
        title: str | None = None,
        summary: str | None = None,
        order: int | None = None,
        archived: bool | None = None,
        unit_number: str | None = None,
        unit_hours: str | None = None,
        actor_uid: str,
    ) -> dict[str, Any]:
        existing = await self._units.find_one({"unit_id": unit_id})
        if existing is None:
            raise CMSNotFoundError("Unit not found.")
        updates: dict[str, Any] = {
            "updated_by_uid": actor_uid,
            "updated_at": datetime.now(timezone.utc),
        }
        if title is not None:
            clean_title = _clean_text(title)
            if len(clean_title) < 2 or len(clean_title) > 200:
                raise CMSValidationError(
                    "Unit title must be between 2 and 200 characters."
                )
            updates["title"] = clean_title
        if summary is not None:
            updates["summary"] = _clean_multiline(summary) or None
        if order is not None:
            updates["order"] = max(1, int(order))
        if archived is not None:
            updates["archived"] = bool(archived)
        if unit_number is not None:
            updates["unit_number"] = _clean_optional_text(unit_number)
        if unit_hours is not None:
            updates["unit_hours"] = _clean_optional_text(unit_hours)
        updated = await self._units.find_one_and_update(
            {"unit_id": unit_id},
            {"$set": updates},
            return_document=ReturnDocument.AFTER,
        )
        if updated is None:
            raise CMSNotFoundError("Unit not found.")
        return self._strip_mongo_id(updated) or updated

    async def create_topic(
        self,
        *,
        curriculum_id: str,
        subject_id: str,
        unit_id: str,
        title: str,
        slug: str | None = None,
        description: str | None = None,
        order: int = 1,
        content: TopicContentPayload | None = None,
        actor_uid: str,
        source_attribution: str | None = None,
        syllabus_topics: list[str] | None = None,
        is_official_syllabus: bool = False,
        source_document: str | None = None,
        source_page: str | int | None = None,
        source_url: str | None = None,
        extraction_status: str | None = None,
        verification_status: str | None = None,
        verification_notes: str | None = None,
    ) -> dict[str, Any]:
        track_id = validate_curriculum_track(curriculum_id)
        subject = await self._subjects.find_one({"subject_id": subject_id})
        if subject is None:
            raise CMSNotFoundError("Parent subject not found.")
        unit = await self._units.find_one({"unit_id": unit_id})
        if unit is None:
            raise CMSNotFoundError("Parent unit not found.")
        if subject.get("curriculum_id") != track_id or unit.get("curriculum_id") != track_id:
            raise CMSValidationError(
                "Cross-track reference forbidden: subject, unit, and topic must belong to the same curriculum track."
            )
        if unit.get("subject_id") != subject_id:
            raise CMSValidationError(
                "Invalid hierarchy: unit does not belong to the specified subject."
            )

        clean_title = _clean_text(title)
        if len(clean_title) < 2 or len(clean_title) > 250:
            raise CMSValidationError("Topic title must be between 2 and 250 characters.")
        clean_slug = normalize_slug(slug, clean_title, prefix="topic")
        provenance = _normalize_provenance_fields(
            source_document=source_document,
            source_page=source_page,
            source_url=source_url,
            extraction_status=extraction_status,
            verification_status=verification_status,
            verification_notes=verification_notes,
        )

        existing = await self._topics.find_one(
            {"curriculum_id": track_id, "unit_id": unit_id, "slug": clean_slug}
        )
        if existing is not None:
            raise CMSConflictError(
                f"Topic slug '{clean_slug}' already exists in this unit."
            )

        topic_id = f"top_{uuid.uuid4().hex[:12]}"
        payload = content or TopicContentPayload()
        await self._validate_related_topics_same_track(
            payload.related_topic_ids,
            expected_curriculum_id=track_id,
            self_topic_id=topic_id,
        )

        now = datetime.now(timezone.utc)
        version_id = f"ver_{uuid.uuid4().hex[:12]}"
        version_doc = self._build_version_doc(
            version_id=version_id,
            topic_id=topic_id,
            curriculum_id=track_id,
            semester=int(subject["semester"]),
            subject_id=subject_id,
            unit_id=unit_id,
            version_number=1,
            content=payload,
            author_uid=actor_uid,
            change_summary="Initial draft created",
            now=now,
        )
        topic_doc = {
            "topic_id": topic_id,
            "curriculum_id": track_id,
            "semester": int(subject["semester"]),
            "subject_id": subject_id,
            "unit_id": unit_id,
            "slug": clean_slug,
            "order": max(1, int(order)),
            "title": clean_title,
            "description": _clean_multiline(description) or None,
            "source_attribution": _clean_optional_text(source_attribution),
            "syllabus_topics": _clean_string_list(syllabus_topics),
            "is_official_syllabus": bool(is_official_syllabus),
            **provenance,
            "archived": False,
            "current_version_id": version_id,
            "published_version_id": None,
            "current_review_status": "draft",
            "created_by_uid": actor_uid,
            "updated_by_uid": actor_uid,
            "created_at": now,
            "updated_at": now,
        }

        try:
            await self._topics.insert_one(topic_doc)
            await self._versions.insert_one(version_doc)
        except DatabaseDuplicateKeyError as exc:
            raise CMSConflictError("Duplicate topic in unit.") from exc

        return {
            "topic": self._strip_mongo_id(topic_doc),
            "current_version": self._strip_mongo_id(version_doc),
        }

    async def update_topic_metadata(
        self,
        topic_id: str,
        *,
        title: str | None = None,
        description: str | None = None,
        order: int | None = None,
        archived: bool | None = None,
        syllabus_topics: list[str] | None = None,
        is_official_syllabus: bool | None = None,
        verification_status: str | None = None,
        verification_notes: str | None = None,
        actor_uid: str,
    ) -> dict[str, Any]:
        topic = await self._topics.find_one({"topic_id": topic_id})
        if topic is None:
            raise CMSNotFoundError("Topic not found.")
        updates: dict[str, Any] = {
            "updated_by_uid": actor_uid,
            "updated_at": datetime.now(timezone.utc),
        }
        if title is not None:
            clean_title = _clean_text(title)
            if len(clean_title) < 2 or len(clean_title) > 250:
                raise CMSValidationError(
                    "Topic title must be between 2 and 250 characters."
                )
            updates["title"] = clean_title
        if description is not None:
            updates["description"] = _clean_multiline(description) or None
        if order is not None:
            updates["order"] = max(1, int(order))
        if syllabus_topics is not None:
            updates["syllabus_topics"] = _clean_string_list(syllabus_topics)
        if is_official_syllabus is not None:
            updates["is_official_syllabus"] = bool(is_official_syllabus)
        if verification_status is not None or verification_notes is not None:
            prov = _normalize_provenance_fields(
                verification_status=verification_status,
                verification_notes=verification_notes,
            )
            if verification_status is not None:
                updates["verification_status"] = prov["verification_status"]
            if verification_notes is not None:
                updates["verification_notes"] = prov["verification_notes"]
        if archived is not None:
            updates["archived"] = bool(archived)
            if archived:
                updates["published_version_id"] = None
                updates["current_review_status"] = "archived"

        updated = await self._topics.find_one_and_update(
            {"topic_id": topic_id},
            {"$set": updates},
            return_document=ReturnDocument.AFTER,
        )
        if updated is None:
            raise CMSNotFoundError("Topic not found.")
        return self._strip_mongo_id(updated) or updated

    # ------------------------------------------------------------------
    # Content Editing & Versioning
    # ------------------------------------------------------------------

    @staticmethod
    def _build_version_doc(
        *,
        version_id: str,
        topic_id: str,
        curriculum_id: CurriculumTrackId,
        semester: int,
        subject_id: str,
        unit_id: str,
        version_number: int,
        content: TopicContentPayload,
        author_uid: str,
        change_summary: str,
        now: datetime,
    ) -> dict[str, Any]:
        return {
            "version_id": version_id,
            "topic_id": topic_id,
            "curriculum_id": curriculum_id,
            "semester": semester,
            "subject_id": subject_id,
            "unit_id": unit_id,
            "version_number": version_number,
            "version_label": f"{version_number}.0",
            "review_status": "draft",
            "content": content.model_dump(),
            "change_summary": change_summary,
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

    async def _validate_related_topics_same_track(
        self,
        related_topic_ids: list[str],
        *,
        expected_curriculum_id: CurriculumTrackId,
        self_topic_id: str,
    ) -> None:
        for rel_id in related_topic_ids:
            if rel_id == self_topic_id:
                raise CMSValidationError("A topic cannot reference itself as a related topic.")
            rel_topic = await self._topics.find_one({"topic_id": rel_id})
            if rel_topic is None:
                raise CMSValidationError(
                    f"Related topic '{rel_id}' was not found."
                )
            if rel_topic.get("curriculum_id") != expected_curriculum_id:
                raise CMSValidationError(
                    f"Cross-track related topic forbidden: '{rel_id}' belongs to '{rel_topic.get('curriculum_id')}'."
                )

    async def save_topic_content(
        self,
        topic_id: str,
        *,
        content: TopicContentPayload,
        actor_uid: str,
        change_summary: str | None = None,
    ) -> dict[str, Any]:
        """
        Save structured content for a topic.
        Editing a published, approved, in_review, rejected, or archived version
        creates a brand-new draft version (preserving published_version_id intact).
        """
        topic = await self._topics.find_one({"topic_id": topic_id})
        if topic is None:
            raise CMSNotFoundError("Topic not found.")

        track_id = validate_curriculum_track(topic["curriculum_id"])
        await self._validate_related_topics_same_track(
            content.related_topic_ids,
            expected_curriculum_id=track_id,
            self_topic_id=topic_id,
        )

        versions = await self._versions.find_many(
            {"topic_id": topic_id},
            sort=[("version_number", -1)],
            limit=200,
        )
        latest = versions[0] if versions else None
        now = datetime.now(timezone.utc)
        summary_text = _clean_text(change_summary) or "Updated structured topic content"

        if latest is not None and latest.get("review_status") in (
            "draft",
            "revision_requested",
        ):
            next_status = (
                "draft"
                if latest.get("review_status") == "revision_requested"
                else "draft"
            )
            updated_version = await self._versions.find_one_and_update(
                {"version_id": latest["version_id"]},
                {
                    "$set": {
                        "content": content.model_dump(),
                        "change_summary": summary_text,
                        "review_status": next_status,
                        "author_uid": actor_uid,
                        "updated_at": now,
                    }
                },
                return_document=ReturnDocument.AFTER,
            )
            await self._topics.update_one(
                {"topic_id": topic_id},
                {
                    "$set": {
                        "current_version_id": latest["version_id"],
                        "current_review_status": next_status,
                        "updated_by_uid": actor_uid,
                        "updated_at": now,
                    }
                },
            )
            return {
                "created_new_version": False,
                "version": self._strip_mongo_id(updated_version),
                "published_version_id": topic.get("published_version_id"),
            }

        next_number = (
            max(int(v.get("version_number", 0)) for v in versions) + 1
            if versions
            else 1
        )
        new_version_id = f"ver_{uuid.uuid4().hex[:12]}"
        new_version_doc = self._build_version_doc(
            version_id=new_version_id,
            topic_id=topic_id,
            curriculum_id=track_id,
            semester=int(topic["semester"]),
            subject_id=topic["subject_id"],
            unit_id=topic["unit_id"],
            version_number=next_number,
            content=content,
            author_uid=actor_uid,
            change_summary=summary_text,
            now=now,
        )
        await self._versions.insert_one(new_version_doc)
        await self._topics.update_one(
            {"topic_id": topic_id},
            {
                "$set": {
                    "current_version_id": new_version_id,
                    "current_review_status": "draft",
                    "updated_by_uid": actor_uid,
                    "updated_at": now,
                }
            },
        )
        return {
            "created_new_version": True,
            "version": self._strip_mongo_id(new_version_doc),
            "published_version_id": topic.get("published_version_id"),
        }

    # ------------------------------------------------------------------
    # Review, Approval, Publishing & Archiving Workflow
    # ------------------------------------------------------------------

    async def _append_review_record(
        self,
        *,
        topic_id: str,
        version_id: str,
        curriculum_id: str,
        action: str,
        from_status: str,
        to_status: str,
        actor_uid: str,
        actor_role: str,
        comment: str | None,
        created_at: datetime,
    ) -> dict[str, Any]:
        record = {
            "review_id": f"rev_{uuid.uuid4().hex[:12]}",
            "topic_id": topic_id,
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

    async def submit_for_review(
        self,
        topic_id: str,
        *,
        version_id: str,
        actor_uid: str,
        actor_role: str,
        comment: str | None = None,
    ) -> dict[str, Any]:
        topic = await self._topics.find_one({"topic_id": topic_id})
        if topic is None:
            raise CMSNotFoundError("Topic not found.")
        version = await self._versions.find_one(
            {"version_id": version_id, "topic_id": topic_id}
        )
        if version is None:
            raise CMSNotFoundError("Content version not found for this topic.")

        current_status = version.get("review_status")
        if current_status not in ("draft", "revision_requested"):
            raise CMSWorkflowError(
                f"Cannot submit version in '{current_status}' state for review."
            )

        now = datetime.now(timezone.utc)
        updated_version = await self._versions.find_one_and_update(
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
        await self._topics.update_one(
            {"topic_id": topic_id},
            {
                "$set": {
                    "current_version_id": version_id,
                    "current_review_status": "in_review",
                    "updated_by_uid": actor_uid,
                    "updated_at": now,
                }
            },
        )
        review_record = await self._append_review_record(
            topic_id=topic_id,
            version_id=version_id,
            curriculum_id=topic["curriculum_id"],
            action="submit_for_review",
            from_status=str(current_status),
            to_status="in_review",
            actor_uid=actor_uid,
            actor_role=actor_role,
            comment=comment,
            created_at=now,
        )
        return {
            "version": self._strip_mongo_id(updated_version),
            "review": review_record,
        }

    async def review_version(
        self,
        topic_id: str,
        *,
        version_id: str,
        action: CMSReviewAction,
        actor_uid: str,
        actor_role: str,
        comment: str | None = None,
    ) -> dict[str, Any]:
        topic = await self._topics.find_one({"topic_id": topic_id})
        if topic is None:
            raise CMSNotFoundError("Topic not found.")
        version = await self._versions.find_one(
            {"version_id": version_id, "topic_id": topic_id}
        )
        if version is None:
            raise CMSNotFoundError("Content version not found for this topic.")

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
            if actor_uid in (
                version.get("author_uid"),
                version.get("submitted_by_uid"),
            ):
                raise CMSSelfApprovalForbiddenError(
                    "Authors and submitters cannot approve their own content under current review policy."
                )

        next_status_map: dict[str, CMSReviewStatus] = {
            "approve": "approved",
            "reject": "rejected",
            "request_revision": "revision_requested",
        }
        next_status = next_status_map[action]
        now = datetime.now(timezone.utc)

        version_updates: dict[str, Any] = {
            "review_status": next_status,
            "reviewer_uid": actor_uid,
            "reviewed_at": now,
            "review_comment": clean_comment or None,
            "updated_at": now,
        }
        if action == "approve":
            version_updates["approved_by_uid"] = actor_uid

        updated_version = await self._versions.find_one_and_update(
            {"version_id": version_id},
            {"$set": version_updates},
            return_document=ReturnDocument.AFTER,
        )
        await self._topics.update_one(
            {"topic_id": topic_id},
            {
                "$set": {
                    "current_version_id": version_id,
                    "current_review_status": next_status,
                    "updated_by_uid": actor_uid,
                    "updated_at": now,
                }
            },
        )
        review_record = await self._append_review_record(
            topic_id=topic_id,
            version_id=version_id,
            curriculum_id=topic["curriculum_id"],
            action=action,
            from_status="in_review",
            to_status=next_status,
            actor_uid=actor_uid,
            actor_role=actor_role,
            comment=clean_comment or None,
            created_at=now,
        )
        return {
            "version": self._strip_mongo_id(updated_version),
            "review": review_record,
        }

    async def publish_version(
        self,
        topic_id: str,
        *,
        version_id: str,
        actor_uid: str,
        actor_role: str,
        comment: str | None = None,
    ) -> dict[str, Any]:
        topic = await self._topics.find_one({"topic_id": topic_id})
        if topic is None:
            raise CMSNotFoundError("Topic not found.")
        if topic.get("archived"):
            raise CMSWorkflowError("Archived topics cannot be published.")
        version = await self._versions.find_one(
            {"version_id": version_id, "topic_id": topic_id}
        )
        if version is None:
            raise CMSNotFoundError("Content version not found for this topic.")
        if version.get("review_status") != "approved":
            raise CMSWorkflowError(
                f"Publishing requires 'approved' content (version is '{version.get('review_status')}').",
                code="APPROVAL_REQUIRED",
            )
        if version.get("curriculum_id") != topic.get("curriculum_id"):
            raise CMSValidationError(
                "Cross-track publish blocked: version curriculum track mismatch."
            )

        related_ids = list(version.get("content", {}).get("related_topic_ids") or [])
        await self._validate_related_topics_same_track(
            related_ids,
            expected_curriculum_id=topic["curriculum_id"],
            self_topic_id=topic_id,
        )

        now = datetime.now(timezone.utc)
        prev_published_id = topic.get("published_version_id")
        if prev_published_id and prev_published_id != version_id:
            await self._versions.update_one(
                {"version_id": prev_published_id},
                {"$set": {"review_status": "archived", "updated_at": now}},
            )

        updated_version = await self._versions.find_one_and_update(
            {"version_id": version_id},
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
        updated_topic = await self._topics.find_one_and_update(
            {"topic_id": topic_id},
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
        review_record = await self._append_review_record(
            topic_id=topic_id,
            version_id=version_id,
            curriculum_id=topic["curriculum_id"],
            action="publish",
            from_status="approved",
            to_status="published",
            actor_uid=actor_uid,
            actor_role=actor_role,
            comment=comment,
            created_at=now,
        )
        return {
            "topic": self._strip_mongo_id(updated_topic),
            "version": self._strip_mongo_id(updated_version),
            "review": review_record,
        }

    async def unpublish_topic(
        self,
        topic_id: str,
        *,
        actor_uid: str,
        actor_role: str,
        comment: str | None = None,
    ) -> dict[str, Any]:
        topic = await self._topics.find_one({"topic_id": topic_id})
        if topic is None:
            raise CMSNotFoundError("Topic not found.")
        published_id = topic.get("published_version_id")
        if not published_id:
            raise CMSWorkflowError("Topic does not have a published version.")

        now = datetime.now(timezone.utc)
        await self._versions.update_one(
            {"version_id": published_id},
            {"$set": {"review_status": "approved", "updated_at": now}},
        )
        next_current_status = topic.get("current_review_status")
        if topic.get("current_version_id") == published_id:
            next_current_status = "approved"

        updated_topic = await self._topics.find_one_and_update(
            {"topic_id": topic_id},
            {
                "$set": {
                    "published_version_id": None,
                    "current_review_status": next_current_status,
                    "updated_by_uid": actor_uid,
                    "updated_at": now,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        review_record = await self._append_review_record(
            topic_id=topic_id,
            version_id=published_id,
            curriculum_id=topic["curriculum_id"],
            action="unpublish",
            from_status="published",
            to_status="approved",
            actor_uid=actor_uid,
            actor_role=actor_role,
            comment=comment or "Unpublished from student Study Hub",
            created_at=now,
        )
        return {
            "topic": self._strip_mongo_id(updated_topic),
            "review": review_record,
        }

    async def archive_topic(
        self,
        topic_id: str,
        *,
        actor_uid: str,
        actor_role: str,
        comment: str | None = None,
    ) -> dict[str, Any]:
        topic = await self._topics.find_one({"topic_id": topic_id})
        if topic is None:
            raise CMSNotFoundError("Topic not found.")
        now = datetime.now(timezone.utc)
        target_version_id = topic.get("published_version_id") or topic.get("current_version_id")
        prev_status = topic.get("current_review_status") or "draft"

        if target_version_id:
            await self._versions.update_one(
                {"version_id": target_version_id},
                {"$set": {"review_status": "archived", "updated_at": now}},
            )
        updated_topic = await self._topics.find_one_and_update(
            {"topic_id": topic_id},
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
        review_record = None
        if target_version_id:
            review_record = await self._append_review_record(
                topic_id=topic_id,
                version_id=target_version_id,
                curriculum_id=topic["curriculum_id"],
                action="archive",
                from_status=str(prev_status),
                to_status="archived",
                actor_uid=actor_uid,
                actor_role=actor_role,
                comment=comment or "Archived in CMS",
                created_at=now,
            )
        return {
            "topic": self._strip_mongo_id(updated_topic),
            "review": review_record,
        }

    # ------------------------------------------------------------------
    # CMS Workspace Queries
    # ------------------------------------------------------------------

    async def list_cms_catalog(
        self,
        *,
        curriculum_id: str | None = None,
        semester: int | None = None,
        subject_id: str | None = None,
        review_status: str | None = None,
        search: str | None = None,
        include_archived: bool = False,
    ) -> dict[str, Any]:
        filter_q: dict[str, Any] = {}
        if curriculum_id:
            filter_q["curriculum_id"] = validate_curriculum_track(curriculum_id)
        if semester is not None:
            filter_q["semester"] = validate_semester_number(semester)

        subjects = await self._subjects.find_many(filter_q, limit=1000)
        units = await self._units.find_many(filter_q, limit=2000)
        topics = await self._topics.find_many(filter_q, limit=5000)

        if not include_archived:
            subjects = [s for s in subjects if not s.get("archived")]
            units = [u for u in units if not u.get("archived")]
            topics = [t for t in topics if not t.get("archived")]

        if subject_id:
            subjects = [s for s in subjects if s.get("subject_id") == subject_id]
            units = [u for u in units if u.get("subject_id") == subject_id]
            topics = [t for t in topics if t.get("subject_id") == subject_id]

        if review_status:
            topics = [
                t for t in topics if t.get("current_review_status") == review_status
            ]

        needle = _clean_text(search).lower()
        if needle:
            matching_subject_ids: set[str] = set()
            for s in subjects:
                if (
                    needle in (s.get("name") or "").lower()
                    or needle in (s.get("code") or "").lower()
                ):
                    matching_subject_ids.add(s["subject_id"])
            filtered_topics = []
            for t in topics:
                if (
                    needle in (t.get("title") or "").lower()
                    or needle in (t.get("description") or "").lower()
                    or t.get("subject_id") in matching_subject_ids
                ):
                    filtered_topics.append(t)
            topics = filtered_topics
            if not matching_subject_ids:
                topic_sub_ids = {t.get("subject_id") for t in topics}
                subjects = [
                    s
                    for s in subjects
                    if s.get("subject_id") in topic_sub_ids
                    or needle in (s.get("name") or "").lower()
                    or needle in (s.get("code") or "").lower()
                ]

        subjects.sort(key=lambda d: (d.get("semester", 1), d.get("order", 1), d.get("name", "")))
        units.sort(key=lambda d: (d.get("order", 1), d.get("title", "")))
        topics.sort(key=lambda d: (d.get("order", 1), d.get("title", "")))

        return {
            "tracks": [meta.model_dump() for meta in CURRICULUM_TRACK_REGISTRY.values()],
            "subjects": self._strip_mongo_list(subjects),
            "units": self._strip_mongo_list(units),
            "topics": self._strip_mongo_list(topics),
        }

    async def get_topic_workspace(self, topic_id: str) -> dict[str, Any]:
        topic = await self._topics.find_one({"topic_id": topic_id})
        if topic is None:
            raise CMSNotFoundError("Topic not found.")
        subject = await self._subjects.find_one({"subject_id": topic["subject_id"]})
        unit = await self._units.find_one({"unit_id": topic["unit_id"]})
        versions = await self._versions.find_many(
            {"topic_id": topic_id},
            sort=[("version_number", -1)],
            limit=200,
        )
        reviews = await self._reviews.find_many(
            {"topic_id": topic_id},
            sort=[("created_at", -1)],
            limit=200,
        )
        sources = await self._sources.find_many(
            {"curriculum_id": topic["curriculum_id"]},
            sort=[("created_at", -1)],
            limit=100,
        )
        topic_sources = [
            s
            for s in sources
            if s.get("topic_id") in (topic_id, None)
        ]

        return {
            "topic": self._strip_mongo_id(topic),
            "subject": self._strip_mongo_id(subject),
            "unit": self._strip_mongo_id(unit),
            "versions": self._strip_mongo_list(versions),
            "reviews": self._strip_mongo_list(reviews),
            "sources": self._strip_mongo_list(topic_sources),
        }

    # ------------------------------------------------------------------
    # Ingestion Pipeline (JSON, CSV, PDF Source Storage)
    # ------------------------------------------------------------------

    async def _record_import_job(self, job_doc: dict[str, Any]) -> dict[str, Any]:
        await self._import_jobs.insert_one(job_doc)
        return self._strip_mongo_id(job_doc) or job_doc

    async def list_import_jobs(
        self, *, curriculum_id: str | None = None, limit: int = 30
    ) -> list[dict[str, Any]]:
        fq: dict[str, Any] = {}
        if curriculum_id:
            fq["curriculum_id"] = validate_curriculum_track(curriculum_id)
        jobs = await self._import_jobs.find_many(
            fq, sort=[("created_at", -1)], limit=limit
        )
        return self._strip_mongo_list(jobs)

    async def ingest_json(
        self,
        *,
        curriculum_id: str,
        payload: dict[str, Any],
        mode: Literal["preview", "commit"],
        source_attribution: str | None,
        actor_uid: str,
        on_duplicate: Literal["reject", "skip"] = "reject",
        filename: str = "payload.json",
    ) -> dict[str, Any]:
        track_id = validate_curriculum_track(curriculum_id)
        if on_duplicate not in ("reject", "skip"):
            raise CMSValidationError("on_duplicate must be 'reject' or 'skip'.")
        clean_source = _clean_optional_text(source_attribution) or "Structured JSON import"
        errors: list[dict[str, Any]] = []
        duplicates: list[dict[str, Any]] = []
        skipped_counts = {"subjects": 0, "units": 0, "topics": 0}
        normalized_subjects: list[dict[str, Any]] = []

        raw_subjects = payload.get("subjects")
        if not isinstance(raw_subjects, list) or len(raw_subjects) == 0:
            errors.append(
                {
                    "location": "subjects",
                    "field": "subjects",
                    "message": "Payload must include a non-empty 'subjects' list.",
                }
            )
            raw_subjects = []

        existing_subjects = await self._subjects.find_many(
            {"curriculum_id": track_id}, limit=2000
        )
        existing_subject_by_slug = {s["slug"]: s for s in existing_subjects}
        existing_subject_by_code = {
            (int(s["semester"]), s["code"]): s
            for s in existing_subjects
            if s.get("code")
        }
        existing_units_by_subject: dict[str, dict[str, dict[str, Any]]] = {}
        existing_topics_by_unit: dict[str, dict[str, dict[str, Any]]] = {}
        if on_duplicate == "skip" and existing_subjects:
            all_existing_units = await self._units.find_many(
                {"curriculum_id": track_id}, limit=5000
            )
            all_existing_topics = await self._topics.find_many(
                {"curriculum_id": track_id}, limit=10000
            )
            for u in all_existing_units:
                existing_units_by_subject.setdefault(u["subject_id"], {})[u["slug"]] = u
            for t in all_existing_topics:
                existing_topics_by_unit.setdefault(t["unit_id"], {})[t["slug"]] = t

        seen_batch_subject_slugs: set[str] = set()
        seen_batch_subject_codes: set[tuple[int, str]] = set()

        for s_idx, raw_sub in enumerate(raw_subjects):
            loc = f"subjects[{s_idx}]"
            if not isinstance(raw_sub, dict):
                errors.append({"location": loc, "field": None, "message": "Subject entry must be an object."})
                continue
            item_track = raw_sub.get("curriculum_id")
            if item_track and item_track != track_id:
                errors.append(
                    {
                        "location": f"{loc}.curriculum_id",
                        "field": "curriculum_id",
                        "message": f"Cross-track entry '{item_track}' blocked for target track '{track_id}'.",
                    }
                )
                continue
            try:
                sem = validate_semester_number(raw_sub.get("semester"))
            except (CMSValidationError, TypeError, ValueError):
                errors.append(
                    {
                        "location": f"{loc}.semester",
                        "field": "semester",
                        "message": "Semester must be an integer 1..4.",
                    }
                )
                continue

            sub_name = _clean_text(raw_sub.get("name"))
            if len(sub_name) < 2:
                errors.append(
                    {
                        "location": f"{loc}.name",
                        "field": "name",
                        "message": "Subject name must be at least 2 characters.",
                    }
                )
                continue
            sub_code = _clean_optional_text(raw_sub.get("code"))
            try:
                sub_slug = normalize_slug(raw_sub.get("slug"), sub_name, prefix="subject")
            except CMSValidationError as exc:
                errors.append({"location": f"{loc}.slug", "field": "slug", "message": str(exc)})
                continue

            try:
                sub_credits = _normalize_credits(raw_sub.get("credits"))
                sub_provenance = _normalize_provenance_fields(
                    source_document=raw_sub.get("source_document"),
                    source_page=raw_sub.get("source_page"),
                    source_url=raw_sub.get("source_url"),
                    extraction_status=raw_sub.get("extraction_status"),
                    verification_status=raw_sub.get("verification_status"),
                    verification_notes=raw_sub.get("verification_notes"),
                )
            except CMSValidationError as exc:
                errors.append({"location": loc, "field": "metadata", "message": str(exc)})
                continue

            matched_existing_sub = existing_subject_by_slug.get(sub_slug) or (
                existing_subject_by_code.get((sem, sub_code)) if sub_code else None
            )
            if sub_slug in seen_batch_subject_slugs or (
                matched_existing_sub is not None and on_duplicate == "reject"
            ):
                duplicates.append(
                    {
                        "entity_type": "subject",
                        "key": f"{track_id}:{sub_slug}",
                        "message": f"Duplicate subject slug '{sub_slug}' in '{track_id}'.",
                    }
                )
            seen_batch_subject_slugs.add(sub_slug)

            if sub_code and (
                (sem, sub_code) in seen_batch_subject_codes
                or (
                    (sem, sub_code) in existing_subject_by_code
                    and on_duplicate == "reject"
                )
            ):
                duplicates.append(
                    {
                        "entity_type": "subject",
                        "key": f"{track_id}:S{sem}:{sub_code}",
                        "message": f"Duplicate subject code '{sub_code}' in '{track_id}' Semester {sem}.",
                    }
                )
            if sub_code:
                seen_batch_subject_codes.add((sem, sub_code))

            existing_sub_id = matched_existing_sub["subject_id"] if matched_existing_sub else None
            if existing_sub_id and on_duplicate == "skip":
                skipped_counts["subjects"] += 1

            raw_units = raw_sub.get("units", [])
            if not isinstance(raw_units, list):
                errors.append({"location": f"{loc}.units", "field": "units", "message": "Units must be a list."})
                raw_units = []

            seen_unit_slugs: set[str] = set()
            norm_units: list[dict[str, Any]] = []
            existing_units_map = (
                existing_units_by_subject.get(existing_sub_id, {})
                if existing_sub_id
                else {}
            )
            for u_idx, raw_unit in enumerate(raw_units):
                uloc = f"{loc}.units[{u_idx}]"
                if not isinstance(raw_unit, dict):
                    errors.append({"location": uloc, "field": None, "message": "Unit must be an object."})
                    continue
                unit_title = _clean_text(raw_unit.get("title"))
                if len(unit_title) < 2:
                    errors.append({"location": f"{uloc}.title", "field": "title", "message": "Unit title required."})
                    continue
                try:
                    unit_slug = normalize_slug(raw_unit.get("slug"), unit_title, prefix="unit")
                except CMSValidationError as exc:
                    errors.append({"location": f"{uloc}.slug", "field": "slug", "message": str(exc)})
                    continue
                try:
                    unit_provenance = _normalize_provenance_fields(
                        source_document=raw_unit.get("source_document") or sub_provenance["source_document"],
                        source_page=raw_unit.get("source_page") or sub_provenance["source_page"],
                        source_url=raw_unit.get("source_url") or sub_provenance["source_url"],
                        extraction_status=raw_unit.get("extraction_status") or sub_provenance["extraction_status"],
                        verification_status=raw_unit.get("verification_status") or sub_provenance["verification_status"],
                        verification_notes=raw_unit.get("verification_notes"),
                    )
                except CMSValidationError as exc:
                    errors.append({"location": uloc, "field": "metadata", "message": str(exc)})
                    continue

                if unit_slug in seen_unit_slugs:
                    duplicates.append(
                        {
                            "entity_type": "unit",
                            "key": f"{sub_slug}:{unit_slug}",
                            "message": f"Duplicate unit slug '{unit_slug}' inside subject '{sub_name}'.",
                        }
                    )
                seen_unit_slugs.add(unit_slug)

                matched_existing_unit = existing_units_map.get(unit_slug)
                existing_unit_id = matched_existing_unit["unit_id"] if matched_existing_unit else None
                if existing_unit_id and on_duplicate == "skip":
                    skipped_counts["units"] += 1

                raw_topics = raw_unit.get("topics", [])
                if not isinstance(raw_topics, list):
                    errors.append({"location": f"{uloc}.topics", "field": "topics", "message": "Topics must be a list."})
                    raw_topics = []

                seen_topic_slugs: set[str] = set()
                norm_topics: list[dict[str, Any]] = []
                existing_topics_map = (
                    existing_topics_by_unit.get(existing_unit_id, {})
                    if existing_unit_id
                    else {}
                )
                for t_idx, raw_topic in enumerate(raw_topics):
                    tloc = f"{uloc}.topics[{t_idx}]"
                    if not isinstance(raw_topic, dict):
                        errors.append({"location": tloc, "field": None, "message": "Topic must be an object."})
                        continue
                    topic_title = _clean_text(raw_topic.get("title"))
                    if len(topic_title) < 2:
                        errors.append({"location": f"{tloc}.title", "field": "title", "message": "Topic title required."})
                        continue
                    try:
                        topic_slug = normalize_slug(raw_topic.get("slug"), topic_title, prefix="topic")
                    except CMSValidationError as exc:
                        errors.append({"location": f"{tloc}.slug", "field": "slug", "message": str(exc)})
                        continue
                    try:
                        topic_provenance = _normalize_provenance_fields(
                            source_document=raw_topic.get("source_document") or unit_provenance["source_document"],
                            source_page=raw_topic.get("source_page") or unit_provenance["source_page"],
                            source_url=raw_topic.get("source_url") or unit_provenance["source_url"],
                            extraction_status=raw_topic.get("extraction_status") or unit_provenance["extraction_status"],
                            verification_status=raw_topic.get("verification_status") or unit_provenance["verification_status"],
                            verification_notes=raw_topic.get("verification_notes"),
                        )
                    except CMSValidationError as exc:
                        errors.append({"location": tloc, "field": "metadata", "message": str(exc)})
                        continue

                    if topic_slug in seen_topic_slugs:
                        duplicates.append(
                            {
                                "entity_type": "topic",
                                "key": f"{unit_slug}:{topic_slug}",
                                "message": f"Duplicate topic slug '{topic_slug}' in unit '{unit_title}'.",
                            }
                        )
                    seen_topic_slugs.add(topic_slug)

                    matched_existing_topic = existing_topics_map.get(topic_slug)
                    if matched_existing_topic and on_duplicate == "skip":
                        skipped_counts["topics"] += 1

                    try:
                        raw_content = raw_topic.get("content") or {}
                        validated_content = TopicContentPayload(**raw_content)
                    except Exception as exc:
                        errors.append(
                            {
                                "location": f"{tloc}.content",
                                "field": "content",
                                "message": f"Invalid structured content: {exc}",
                            }
                        )
                        continue

                    raw_syl_topics = raw_topic.get("syllabus_topics")
                    if raw_syl_topics is not None and not isinstance(raw_syl_topics, list):
                        errors.append(
                            {
                                "location": f"{tloc}.syllabus_topics",
                                "field": "syllabus_topics",
                                "message": "syllabus_topics must be a list of strings.",
                            }
                        )
                        continue

                    norm_topics.append(
                        {
                            "title": topic_title,
                            "slug": topic_slug,
                            "order": max(1, int(raw_topic.get("order") or (t_idx + 1))),
                            "description": _clean_multiline(raw_topic.get("description")) or None,
                            "content": validated_content,
                            "syllabus_topics": _clean_string_list(raw_syl_topics),
                            "is_official_syllabus": bool(raw_topic.get("is_official_syllabus", False)),
                            "existing_topic_id": matched_existing_topic["topic_id"] if matched_existing_topic else None,
                            **topic_provenance,
                        }
                    )

                norm_units.append(
                    {
                        "title": unit_title,
                        "slug": unit_slug,
                        "order": max(1, int(raw_unit.get("order") or (u_idx + 1))),
                        "summary": _clean_multiline(raw_unit.get("summary")) or None,
                        "unit_number": _clean_optional_text(raw_unit.get("unit_number")),
                        "unit_hours": _clean_optional_text(raw_unit.get("unit_hours")),
                        "existing_unit_id": existing_unit_id,
                        **unit_provenance,
                        "topics": norm_topics,
                    }
                )

            raw_objectives = raw_sub.get("objectives")
            if raw_objectives is not None and not isinstance(raw_objectives, list):
                errors.append(
                    {
                        "location": f"{loc}.objectives",
                        "field": "objectives",
                        "message": "objectives must be a list of strings.",
                    }
                )
                raw_objectives = None

            normalized_subjects.append(
                {
                    "semester": sem,
                    "code": sub_code,
                    "name": sub_name,
                    "slug": sub_slug,
                    "description": _clean_multiline(raw_sub.get("description")) or None,
                    "order": max(1, int(raw_sub.get("order") or (s_idx + 1))),
                    "source_attribution": _clean_optional_text(raw_sub.get("source_attribution")) or clean_source,
                    "course_type": _clean_optional_text(raw_sub.get("course_type")),
                    "credits": sub_credits,
                    "teaching_hours": _clean_optional_text(raw_sub.get("teaching_hours")),
                    "practical_hours": _clean_optional_text(raw_sub.get("practical_hours")),
                    "assessment_details": _clean_multiline(raw_sub.get("assessment_details")) or None,
                    "prerequisites_notes": _clean_multiline(raw_sub.get("prerequisites_notes")) or None,
                    "scope": _clean_multiline(raw_sub.get("scope")) or None,
                    "objectives": _clean_string_list(raw_objectives),
                    "existing_subject_id": existing_sub_id,
                    **sub_provenance,
                    "units": norm_units,
                }
            )

        topic_total = sum(
            len(u["topics"]) for s in normalized_subjects for u in s["units"]
        )
        now = datetime.now(timezone.utc)
        job_id = f"job_{uuid.uuid4().hex[:12]}"
        can_commit = len(errors) == 0 and len(duplicates) == 0 and len(normalized_subjects) > 0

        if mode == "commit" and not can_commit:
            await self._record_import_job(
                {
                    "job_id": job_id,
                    "import_type": "json",
                    "curriculum_id": track_id,
                    "filename": filename,
                    "source_attribution": clean_source,
                    "status": "failed",
                    "subject_count": len(normalized_subjects),
                    "topic_count": topic_total,
                    "error_count": len(errors),
                    "duplicate_count": len(duplicates),
                    "errors": errors,
                    "duplicates": duplicates,
                    "actor_uid": actor_uid,
                    "created_at": now,
                    "committed_at": None,
                }
            )
            return {
                "job_id": job_id,
                "committed": False,
                "curriculum_id": track_id,
                "review_status_on_import": "draft",
                "summary": {
                    "subjects": len(normalized_subjects),
                    "units": sum(len(s["units"]) for s in normalized_subjects),
                    "topics": topic_total,
                    "skipped": skipped_counts,
                },
                "errors": errors,
                "duplicates": duplicates,
                "preview": [
                    {
                        "semester": s["semester"],
                        "code": s["code"],
                        "name": s["name"],
                        "unit_count": len(s["units"]),
                        "topic_count": sum(len(u["topics"]) for u in s["units"]),
                        "already_exists": bool(s["existing_subject_id"]),
                    }
                    for s in normalized_subjects
                ],
            }

        created_ids = {"subjects": 0, "units": 0, "topics": 0}
        if mode == "commit":
            for sub in normalized_subjects:
                if sub["existing_subject_id"] and on_duplicate == "skip":
                    target_sub_id = sub["existing_subject_id"]
                else:
                    created_sub = await self.create_subject(
                        curriculum_id=track_id,
                        semester=sub["semester"],
                        name=sub["name"],
                        code=sub["code"],
                        slug=sub["slug"],
                        description=sub["description"],
                        order=sub["order"],
                        actor_uid=actor_uid,
                        source_attribution=sub["source_attribution"],
                        course_type=sub["course_type"],
                        credits=sub["credits"],
                        teaching_hours=sub["teaching_hours"],
                        practical_hours=sub["practical_hours"],
                        assessment_details=sub["assessment_details"],
                        prerequisites_notes=sub["prerequisites_notes"],
                        scope=sub["scope"],
                        objectives=sub["objectives"],
                        source_document=sub["source_document"],
                        source_page=sub["source_page"],
                        source_url=sub["source_url"],
                        extraction_status=sub["extraction_status"],
                        verification_status=sub["verification_status"],
                        verification_notes=sub["verification_notes"],
                    )
                    target_sub_id = created_sub["subject_id"]
                    created_ids["subjects"] += 1

                for unit in sub["units"]:
                    if unit["existing_unit_id"] and on_duplicate == "skip":
                        target_unit_id = unit["existing_unit_id"]
                    else:
                        created_unit = await self.create_unit(
                            curriculum_id=track_id,
                            subject_id=target_sub_id,
                            title=unit["title"],
                            slug=unit["slug"],
                            summary=unit["summary"],
                            order=unit["order"],
                            actor_uid=actor_uid,
                            unit_number=unit["unit_number"],
                            unit_hours=unit["unit_hours"],
                            source_document=unit["source_document"],
                            source_page=unit["source_page"],
                            source_url=unit["source_url"],
                            extraction_status=unit["extraction_status"],
                            verification_status=unit["verification_status"],
                            verification_notes=unit["verification_notes"],
                        )
                        target_unit_id = created_unit["unit_id"]
                        created_ids["units"] += 1

                    for topic in unit["topics"]:
                        if topic["existing_topic_id"] and on_duplicate == "skip":
                            continue
                        await self.create_topic(
                            curriculum_id=track_id,
                            subject_id=target_sub_id,
                            unit_id=target_unit_id,
                            title=topic["title"],
                            slug=topic["slug"],
                            description=topic["description"],
                            order=topic["order"],
                            content=topic["content"],
                            actor_uid=actor_uid,
                            source_attribution=sub["source_attribution"],
                            syllabus_topics=topic["syllabus_topics"],
                            is_official_syllabus=topic["is_official_syllabus"],
                            source_document=topic["source_document"],
                            source_page=topic["source_page"],
                            source_url=topic["source_url"],
                            extraction_status=topic["extraction_status"],
                            verification_status=topic["verification_status"],
                            verification_notes=topic["verification_notes"],
                        )
                        created_ids["topics"] += 1

        job_status = "committed" if mode == "commit" else "previewed"
        await self._record_import_job(
            {
                "job_id": job_id,
                "import_type": "json",
                "curriculum_id": track_id,
                "filename": filename,
                "source_attribution": clean_source,
                "status": job_status,
                "subject_count": len(normalized_subjects),
                "topic_count": topic_total,
                "error_count": len(errors),
                "duplicate_count": len(duplicates),
                "errors": errors,
                "duplicates": duplicates,
                "actor_uid": actor_uid,
                "created_at": now,
                "committed_at": now if mode == "commit" else None,
            }
        )
        return {
            "job_id": job_id,
            "committed": mode == "commit",
            "curriculum_id": track_id,
            "review_status_on_import": "draft",
            "summary": {
                "subjects": len(normalized_subjects),
                "units": sum(len(s["units"]) for s in normalized_subjects),
                "topics": topic_total,
                "created": created_ids,
                "skipped": skipped_counts,
            },
            "errors": errors,
            "duplicates": duplicates,
            "preview": [
                {
                    "semester": s["semester"],
                    "code": s["code"],
                    "name": s["name"],
                    "unit_count": len(s["units"]),
                    "topic_count": sum(len(u["topics"]) for u in s["units"]),
                    "already_exists": bool(s["existing_subject_id"]),
                }
                for s in normalized_subjects
            ],
        }

    async def ingest_csv(
        self,
        *,
        curriculum_id: str,
        csv_text: str,
        filename: str,
        mode: Literal["preview", "commit"],
        source_attribution: str | None,
        actor_uid: str,
    ) -> dict[str, Any]:
        track_id = validate_curriculum_track(curriculum_id)
        if not csv_text or not csv_text.strip():
            raise CMSValidationError("CSV content cannot be empty.")

        reader = csv.DictReader(io.StringIO(csv_text.strip()))
        required_cols = {"semester", "subject_name", "unit_title", "topic_title"}
        fieldnames = {c.strip() for c in (reader.fieldnames or []) if c}
        missing_cols = sorted(required_cols - fieldnames)
        if missing_cols:
            raise CMSValidationError(
                f"CSV missing required columns: {', '.join(missing_cols)}."
            )

        subjects_map: dict[str, dict[str, Any]] = {}
        csv_errors: list[dict[str, Any]] = []

        for row_num, row in enumerate(reader, start=2):
            row_clean = {
                (k.strip() if k else ""): (v or "").strip()
                for k, v in row.items()
            }
            row_track = row_clean.get("curriculum_id")
            if row_track and row_track != track_id:
                csv_errors.append(
                    {
                        "location": f"row {row_num}",
                        "field": "curriculum_id",
                        "message": f"Row curriculum '{row_track}' does not match '{track_id}'.",
                    }
                )
                continue
            try:
                sem = validate_semester_number(int(row_clean.get("semester", "0")))
            except Exception:
                csv_errors.append(
                    {
                        "location": f"row {row_num}",
                        "field": "semester",
                        "message": "Semester must be 1, 2, 3, or 4.",
                    }
                )
                continue

            sub_name = _clean_text(row_clean.get("subject_name"))
            unit_title = _clean_text(row_clean.get("unit_title"))
            topic_title = _clean_text(row_clean.get("topic_title"))
            if len(sub_name) < 2 or len(unit_title) < 2 or len(topic_title) < 2:
                csv_errors.append(
                    {
                        "location": f"row {row_num}",
                        "field": None,
                        "message": "subject_name, unit_title, and topic_title are required.",
                    }
                )
                continue

            sub_code = _clean_optional_text(row_clean.get("subject_code"))
            sub_slug = normalize_slug(row_clean.get("subject_slug"), sub_name, prefix="subject")
            unit_slug = normalize_slug(row_clean.get("unit_slug"), unit_title, prefix="unit")
            topic_slug = normalize_slug(row_clean.get("topic_slug"), topic_title, prefix="topic")

            sub_entry = subjects_map.setdefault(
                sub_slug,
                {
                    "semester": sem,
                    "code": sub_code,
                    "name": sub_name,
                    "slug": sub_slug,
                    "description": _clean_multiline(row_clean.get("subject_description")) or None,
                    "order": len(subjects_map) + 1,
                    "_units": {},
                },
            )
            if sub_entry["semester"] != sem:
                csv_errors.append(
                    {
                        "location": f"row {row_num}",
                        "field": "semester",
                        "message": f"Conflicting semester for subject '{sub_name}'.",
                    }
                )
                continue

            unit_entry = sub_entry["_units"].setdefault(
                unit_slug,
                {
                    "title": unit_title,
                    "slug": unit_slug,
                    "order": int(row_clean.get("unit_order") or (len(sub_entry["_units"]) + 1)),
                    "summary": _clean_multiline(row_clean.get("unit_summary")) or None,
                    "topics": [],
                },
            )
            objectives_raw = row_clean.get("learning_objectives", "")
            objectives = [
                part.strip()
                for part in re.split(r"[|;]", objectives_raw)
                if part.strip()
            ]
            ref_text = row_clean.get("references", "")
            refs = (
                [{"title": ref_text, "citation": clean_src} for clean_src in [source_attribution or "CSV Import"]]
                if ref_text
                else []
            )
            unit_entry["topics"].append(
                {
                    "title": topic_title,
                    "slug": topic_slug,
                    "order": int(row_clean.get("topic_order") or (len(unit_entry["topics"]) + 1)),
                    "description": _clean_multiline(row_clean.get("topic_description")) or None,
                    "content": {
                        "topic_introduction": _clean_multiline(row_clean.get("topic_introduction")),
                        "learning_objectives": objectives,
                        "references": refs,
                    },
                }
            )

        if csv_errors:
            job_id = f"job_{uuid.uuid4().hex[:12]}"
            await self._record_import_job(
                {
                    "job_id": job_id,
                    "import_type": "csv",
                    "curriculum_id": track_id,
                    "filename": _clean_text(filename) or "import.csv",
                    "source_attribution": _clean_optional_text(source_attribution) or "CSV import",
                    "status": "failed",
                    "subject_count": len(subjects_map),
                    "topic_count": 0,
                    "error_count": len(csv_errors),
                    "duplicate_count": 0,
                    "errors": csv_errors,
                    "duplicates": [],
                    "actor_uid": actor_uid,
                    "created_at": datetime.now(timezone.utc),
                    "committed_at": None,
                }
            )
            return {
                "job_id": job_id,
                "committed": False,
                "curriculum_id": track_id,
                "review_status_on_import": "draft",
                "summary": {"subjects": len(subjects_map), "units": 0, "topics": 0},
                "errors": csv_errors,
                "duplicates": [],
                "preview": [],
            }

        structured_payload = {
            "subjects": [
                {
                    **{k: v for k, v in s.items() if k != "_units"},
                    "units": list(s["_units"].values()),
                }
                for s in subjects_map.values()
            ]
        }
        return await self.ingest_json(
            curriculum_id=track_id,
            payload=structured_payload,
            mode=mode,
            source_attribution=source_attribution or f"CSV import ({_clean_text(filename) or 'import.csv'})",
            actor_uid=actor_uid,
        )

    async def upload_source_pdf(
        self,
        *,
        curriculum_id: str,
        filename: str,
        content_type: str | None,
        data_bytes: bytes,
        title: str,
        citation: str,
        provenance: str,
        topic_id: str | None,
        actor_uid: str,
    ) -> dict[str, Any]:
        track_id = validate_curriculum_track(curriculum_id)
        if not data_bytes:
            raise CMSValidationError("Uploaded PDF file is empty.")
        if len(data_bytes) > MAX_PDF_UPLOAD_BYTES:
            raise CMSValidationError("PDF exceeds 15 MB maximum upload size.")
        if not data_bytes.startswith(b"%PDF-"):
            raise CMSValidationError("Only valid PDF binaries (%PDF- header) are accepted.")

        safe_leaf = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(filename or "source.pdf").name).strip("._")
        if not safe_leaf.lower().endswith(".pdf"):
            safe_leaf = f"{safe_leaf or 'source'}.pdf"

        clean_title = _clean_text(title)
        if len(clean_title) < 2:
            raise CMSValidationError("Source title is required.")

        if topic_id:
            topic = await self._topics.find_one({"topic_id": topic_id})
            if topic is None:
                raise CMSNotFoundError("Target topic not found.")
            if topic.get("curriculum_id") != track_id:
                raise CMSValidationError(
                    "Cross-track attachment forbidden: topic belongs to another curriculum."
                )

        source_id = f"src_{uuid.uuid4().hex[:12]}"
        sha256_hex = hashlib.sha256(data_bytes).hexdigest()
        self._upload_dir.mkdir(parents=True, exist_ok=True)
        storage_key = f"{source_id}_{safe_leaf}"
        target_path = self._upload_dir / storage_key
        target_path.write_bytes(data_bytes)

        now = datetime.now(timezone.utc)
        doc = {
            "source_id": source_id,
            "curriculum_id": track_id,
            "topic_id": _clean_optional_text(topic_id),
            "title": clean_title,
            "citation": _clean_multiline(citation),
            "provenance": _clean_multiline(provenance) or "Uploaded official source PDF",
            "original_filename": safe_leaf,
            "content_type": content_type or "application/pdf",
            "size_bytes": len(data_bytes),
            "sha256": sha256_hex,
            "storage_key": storage_key,
            "extraction_status": "stored_unextracted",
            "extraction_note": (
                "PDF binary stored safely with SHA-256 checksum; automated PDF text "
                "extraction is not enabled on this stack."
            ),
            "uploaded_by_uid": actor_uid,
            "created_at": now,
        }
        await self._sources.insert_one(doc)
        safe = self._strip_mongo_id(doc) or doc
        safe.pop("storage_key", None)
        return safe

    async def list_sources(
        self, *, curriculum_id: str | None = None, topic_id: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        fq: dict[str, Any] = {}
        if curriculum_id:
            fq["curriculum_id"] = validate_curriculum_track(curriculum_id)
        if topic_id:
            fq["topic_id"] = topic_id
        rows = await self._sources.find_many(fq, sort=[("created_at", -1)], limit=limit)
        cleaned = self._strip_mongo_list(rows)
        for item in cleaned:
            item.pop("storage_key", None)
        return cleaned

    # ------------------------------------------------------------------
    # Student Delivery (Published + Track-Isolated Only)
    # ------------------------------------------------------------------

    async def get_published_curriculum_semesters(
        self,
        *,
        curriculum_id: CurriculumTrackId,
        include_material: bool = True,
    ) -> list[dict[str, Any]]:
        """
        Return Semesters 1-4 populated strictly with approved & published topics
        belonging exclusively to `curriculum_id`. Never leaks drafts or cross-track content.
        """
        track_id = validate_curriculum_track(curriculum_id)
        if not (
            self._has_collection("curriculum_subjects")
            and self._has_collection("curriculum_units")
            and self._has_collection("curriculum_topics")
            and self._has_collection("curriculum_content_versions")
        ):
            return [
                {"semester": sem, "curriculum_id": track_id, "subjects": []}
                for sem in (1, 2, 3, 4)
            ]

        subjects = await self._subjects.find_many({"curriculum_id": track_id}, limit=1000)
        units = await self._units.find_many({"curriculum_id": track_id}, limit=2000)
        topics = await self._topics.find_many({"curriculum_id": track_id}, limit=5000)
        versions = await self._versions.find_many(
            {"curriculum_id": track_id, "review_status": "published"},
            limit=5000,
        )

        published_version_by_id = self._index_published_versions(versions, track_id)

        topics_by_unit: dict[str, list[dict[str, Any]]] = {}
        for t in topics:
            visible, ver = self._resolve_student_topic_visibility(
                t, published_version_by_id, track_id
            )
            if not visible:
                continue
            topic_node = self._format_published_topic_node(
                t, ver, track_id, include_material=include_material
            )
            topics_by_unit.setdefault(t["unit_id"], []).append(topic_node)

        units_by_subject: dict[str, list[dict[str, Any]]] = {}
        for u in units:
            if u.get("archived") or u.get("curriculum_id") != track_id:
                continue
            unit_topics = topics_by_unit.get(u["unit_id"], [])
            if not unit_topics:
                continue
            unit_topics.sort(key=lambda item: (item["order"], item["title"]))
            units_by_subject.setdefault(u["subject_id"], []).append(
                self._format_published_unit_node(u, unit_topics)
            )

        subjects_by_semester: dict[int, list[dict[str, Any]]] = {1: [], 2: [], 3: [], 4: []}
        for s in subjects:
            if s.get("archived") or s.get("curriculum_id") != track_id:
                continue
            sub_units = units_by_subject.get(s["subject_id"], [])
            if not sub_units:
                continue
            sub_units.sort(key=lambda item: (item["order"], item["title"]))
            sem_num = int(s["semester"])
            if sem_num not in subjects_by_semester:
                continue
            subjects_by_semester[sem_num].append(
                self._format_published_subject_node(s, track_id, sub_units)
            )

        for sem_num in (1, 2, 3, 4):
            subjects_by_semester[sem_num].sort(
                key=lambda item: (item["order"], item["name"])
            )

        return [
            {
                "semester": sem_num,
                "curriculum_id": track_id,
                "subjects": subjects_by_semester[sem_num],
            }
            for sem_num in (1, 2, 3, 4)
        ]

    @staticmethod
    def _is_verified_official_syllabus_topic(
        topic: dict[str, Any],
        track_id: str,
    ) -> bool:
        """
        Explicit visibility rule for regulatory PCI syllabus records.
        Verified official PCI syllabus structure and verbatim topic text are
        student-visible within the assigned curriculum track without implying
        faculty approval or exposing unpublished authored/AI material.
        """
        if topic.get("archived") or topic.get("curriculum_id") != track_id:
            return False
        if topic.get("current_review_status") in ("archived", "rejected"):
            return False
        if topic.get("is_official_syllabus") is not True:
            return False
        syllabus_items = topic.get("syllabus_topics")
        if not isinstance(syllabus_items, list) or not any(
            isinstance(item, str) and item.strip() for item in syllabus_items
        ):
            return False
        if not _clean_optional_text(topic.get("source_document")):
            return False
        if not _clean_optional_text(topic.get("source_page")):
            return False
        if topic.get("verification_status") not in _OFFICIAL_SYLLABUS_VERIFICATION_STATUSES:
            return False
        return True

    def _resolve_student_topic_visibility(
        self,
        topic: dict[str, Any],
        published_version_by_id: dict[str, dict[str, Any]],
        track_id: str,
    ) -> tuple[bool, dict[str, Any] | None]:
        if (
            topic.get("archived")
            or topic.get("curriculum_id") != track_id
            or topic.get("current_review_status") == "archived"
        ):
            return False, None
        ver = self._resolve_published_version(topic, published_version_by_id)
        if ver is not None:
            return True, ver
        if self._is_verified_official_syllabus_topic(topic, track_id):
            return True, None
        return False, None

    @staticmethod
    def _index_published_versions(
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
    def _resolve_published_version(
        topic: dict[str, Any],
        published_version_by_id: dict[str, dict[str, Any]],
    ) -> dict[str, Any] | None:
        pub_ver_id = topic.get("published_version_id")
        if not pub_ver_id:
            return None
        ver = published_version_by_id.get(pub_ver_id)
        if ver is None or ver.get("topic_id") != topic.get("topic_id"):
            return None
        return ver

    @staticmethod
    def _format_published_material(raw_content: dict[str, Any] | None) -> dict[str, Any]:
        content = raw_content or {}
        return {
            "topicIntroduction": content.get("topic_introduction") or "",
            "learningObjectives": content.get("learning_objectives") or [],
            "mainExplanation": content.get("detailed_explanation") or [],
            "importantDefinitions": content.get("definitions") or [],
            "keyPoints": content.get("key_points") or [],
            "tables": content.get("tables") or [],
            "diagrams": [
                {
                    "title": d.get("title", ""),
                    "caption": d.get("caption", ""),
                    "imageUrl": d.get("image_url"),
                }
                for d in (content.get("diagrams") or [])
            ],
            "examples": content.get("examples") or [],
            "examHighlights": content.get("exam_highlights") or [],
            "revisionSummary": content.get("revision_summary") or [],
            "relatedTopicIds": content.get("related_topic_ids") or [],
            "references": content.get("references") or [],
        }

    def _format_published_topic_node(
        self,
        t: dict[str, Any],
        ver: dict[str, Any] | None,
        track_id: str,
        *,
        include_material: bool,
    ) -> dict[str, Any]:
        if ver is None:
            return {
                "id": t["topic_id"],
                "slug": t["slug"],
                "curriculumId": track_id,
                "order": int(t.get("order", 1)),
                "title": t["title"],
                "description": t.get("description"),
                "syllabusTopics": t.get("syllabus_topics") or [],
                "isOfficialSyllabus": bool(t.get("is_official_syllabus", False)),
                "sourceDocument": t.get("source_document"),
                "sourcePage": t.get("source_page"),
                "sourceUrl": t.get("source_url"),
                "extractionStatus": t.get("extraction_status"),
                "verificationStatus": t.get("verification_status"),
                "contentVersion": None,
                "reviewStatus": None,
                "reviewer": None,
                "lastReviewedAt": None,
                "contentStatus": "official_syllabus",
                "hasPublishedMaterial": False,
                "material": None,
            }

        reviewed_at = ver.get("reviewed_at")
        return {
            "id": t["topic_id"],
            "slug": t["slug"],
            "curriculumId": track_id,
            "order": int(t.get("order", 1)),
            "title": t["title"],
            "description": t.get("description"),
            "syllabusTopics": t.get("syllabus_topics") or [],
            "isOfficialSyllabus": bool(t.get("is_official_syllabus", False)),
            "sourceDocument": t.get("source_document"),
            "sourcePage": t.get("source_page"),
            "sourceUrl": t.get("source_url"),
            "extractionStatus": t.get("extraction_status"),
            "verificationStatus": t.get("verification_status"),
            "contentVersion": ver.get("version_label") or str(ver.get("version_number", "1.0")),
            "reviewStatus": "published",
            "reviewer": ver.get("reviewer_uid"),
            "lastReviewedAt": (
                reviewed_at.isoformat() if isinstance(reviewed_at, datetime) else reviewed_at
            ),
            "contentStatus": "verified",
            "hasPublishedMaterial": True,
            "material": (
                self._format_published_material(ver.get("content"))
                if include_material
                else None
            ),
        }

    @staticmethod
    def _format_published_unit_node(
        u: dict[str, Any],
        unit_topics: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        node: dict[str, Any] = {
            "id": u["unit_id"],
            "slug": u["slug"],
            "order": int(u.get("order", 1)),
            "title": u["title"],
            "summary": u.get("summary"),
            "unitNumber": u.get("unit_number"),
            "unitHours": u.get("unit_hours"),
            "sourceDocument": u.get("source_document"),
            "sourcePage": u.get("source_page"),
            "sourceUrl": u.get("source_url"),
            "extractionStatus": u.get("extraction_status"),
            "verificationStatus": u.get("verification_status"),
        }
        if unit_topics is not None:
            node["topics"] = unit_topics
        return node

    @staticmethod
    def _format_published_subject_node(
        s: dict[str, Any],
        track_id: str,
        sub_units: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        node: dict[str, Any] = {
            "id": s["subject_id"],
            "slug": s["slug"],
            "curriculumId": track_id,
            "semester": int(s["semester"]),
            "code": s.get("code"),
            "name": s["name"],
            "description": s.get("description"),
            "order": int(s.get("order", 1)),
            "courseType": s.get("course_type"),
            "credits": s.get("credits"),
            "teachingHours": s.get("teaching_hours"),
            "practicalHours": s.get("practical_hours"),
            "assessmentDetails": s.get("assessment_details"),
            "prerequisitesNotes": s.get("prerequisites_notes"),
            "scope": s.get("scope"),
            "objectives": s.get("objectives") or [],
            "sourceDocument": s.get("source_document"),
            "sourcePage": s.get("source_page"),
            "sourceUrl": s.get("source_url"),
            "extractionStatus": s.get("extraction_status"),
            "verificationStatus": s.get("verification_status"),
            "isVerifiedCatalog": True,
        }
        if sub_units is not None:
            node["units"] = sub_units
        return node

    async def list_published_semester_subjects(
        self,
        curriculum_id: str,
        semester: int,
        *,
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        track_id = validate_curriculum_track(curriculum_id)
        if semester not in (1, 2, 3, 4):
            raise CMSValidationError("Semester must be between 1 and 4 for the beta track.")

        subjects = await self._subjects.find_many(
            {"curriculum_id": track_id, "semester": semester},
            limit=500,
        )
        units = await self._units.find_many(
            {"curriculum_id": track_id, "semester": semester},
            limit=1000,
        )
        topics = await self._topics.find_many(
            {"curriculum_id": track_id, "semester": semester},
            limit=3000,
        )
        versions = await self._versions.find_many(
            {"curriculum_id": track_id, "review_status": "published"},
            limit=5000,
        )

        published_version_by_id = self._index_published_versions(versions, track_id)

        active_unit_ids = {
            u["unit_id"]: u["subject_id"]
            for u in units
            if not u.get("archived") and u.get("curriculum_id") == track_id
        }
        published_unit_topic_counts: dict[str, int] = {}
        for t in topics:
            unit_id = t.get("unit_id")
            if unit_id not in active_unit_ids:
                continue
            visible, _ver = self._resolve_student_topic_visibility(
                t, published_version_by_id, track_id
            )
            if not visible:
                continue
            published_unit_topic_counts[unit_id] = (
                published_unit_topic_counts.get(unit_id, 0) + 1
            )

        units_per_subject: dict[str, int] = {}
        topics_per_subject: dict[str, int] = {}
        for unit_id, count in published_unit_topic_counts.items():
            sub_id = active_unit_ids[unit_id]
            units_per_subject[sub_id] = units_per_subject.get(sub_id, 0) + 1
            topics_per_subject[sub_id] = topics_per_subject.get(sub_id, 0) + count

        query_norm = (search or "").strip().lower()
        catalog: list[dict[str, Any]] = []
        for s in subjects:
            if s.get("archived") or s.get("curriculum_id") != track_id:
                continue
            sub_id = s["subject_id"]
            unit_count = units_per_subject.get(sub_id, 0)
            topic_count = topics_per_subject.get(sub_id, 0)
            if unit_count == 0 or topic_count == 0:
                continue
            if query_norm:
                haystack = " ".join(
                    str(part or "")
                    for part in (s.get("name"), s.get("code"), s.get("description"))
                ).lower()
                if query_norm not in haystack:
                    continue
            node = self._format_published_subject_node(s, track_id)
            node["unitCount"] = unit_count
            node["topicCount"] = topic_count
            catalog.append(node)

        catalog.sort(key=lambda item: (item["order"], item["name"]))
        total = len(catalog)
        sliced = catalog[offset : offset + limit]
        return {
            "curriculum_id": track_id,
            "semester": semester,
            "total": total,
            "limit": limit,
            "offset": offset,
            "subjects": sliced,
        }

    async def get_published_subject_detail(
        self,
        curriculum_id: str,
        subject_slug: str,
        *,
        semester: int | None = None,
        include_material: bool = False,
    ) -> dict[str, Any]:
        track_id = validate_curriculum_track(curriculum_id)
        query: dict[str, Any] = {"curriculum_id": track_id, "slug": subject_slug.strip()}
        if semester is not None:
            query["semester"] = semester
        subject_docs = await self._subjects.find_many(query, limit=5)
        subject_doc = next(
            (
                s
                for s in subject_docs
                if not s.get("archived") and s.get("curriculum_id") == track_id
            ),
            None,
        )
        if subject_doc is None:
            raise CMSNotFoundError("Published subject was not found in the assigned curriculum.")

        units = await self._units.find_many(
            {"curriculum_id": track_id, "subject_id": subject_doc["subject_id"]},
            limit=500,
        )
        topics = await self._topics.find_many(
            {"curriculum_id": track_id, "subject_id": subject_doc["subject_id"]},
            limit=2000,
        )
        versions = await self._versions.find_many(
            {"curriculum_id": track_id, "review_status": "published"},
            limit=5000,
        )
        published_version_by_id = self._index_published_versions(versions, track_id)

        topics_by_unit: dict[str, list[dict[str, Any]]] = {}
        for t in topics:
            visible, ver = self._resolve_student_topic_visibility(
                t, published_version_by_id, track_id
            )
            if not visible:
                continue
            topics_by_unit.setdefault(t["unit_id"], []).append(
                self._format_published_topic_node(
                    t, ver, track_id, include_material=include_material
                )
            )

        unit_nodes: list[dict[str, Any]] = []
        for u in units:
            if u.get("archived") or u.get("curriculum_id") != track_id:
                continue
            unit_topics = topics_by_unit.get(u["unit_id"], [])
            if not unit_topics:
                continue
            unit_topics.sort(key=lambda item: (item["order"], item["title"]))
            unit_nodes.append(self._format_published_unit_node(u, unit_topics))

        unit_nodes.sort(key=lambda item: (item["order"], item["title"]))
        if not unit_nodes:
            raise CMSNotFoundError("Published subject has no published units.")

        subject_node = self._format_published_subject_node(subject_doc, track_id, unit_nodes)
        subject_node["unitCount"] = len(unit_nodes)
        subject_node["topicCount"] = sum(len(u["topics"]) for u in unit_nodes)
        return {
            "curriculum_id": track_id,
            "subject": subject_node,
            "units": unit_nodes,
        }

    async def get_published_unit_topics(
        self,
        curriculum_id: str,
        unit_slug: str,
        *,
        subject_slug: str | None = None,
        include_material: bool = False,
    ) -> dict[str, Any]:
        track_id = validate_curriculum_track(curriculum_id)
        unit_docs = await self._units.find_many(
            {"curriculum_id": track_id, "slug": unit_slug.strip()},
            limit=10,
        )
        active_units = [
            u
            for u in unit_docs
            if not u.get("archived") and u.get("curriculum_id") == track_id
        ]
        if not active_units:
            raise CMSNotFoundError("Published unit was not found in the assigned curriculum.")

        selected_unit: dict[str, Any] | None = None
        selected_subject: dict[str, Any] | None = None
        for u in active_units:
            sub = await self._subjects.find_one(
                {"curriculum_id": track_id, "subject_id": u["subject_id"]}
            )
            if sub is None or sub.get("archived") or sub.get("curriculum_id") != track_id:
                continue
            if subject_slug and sub.get("slug") != subject_slug.strip():
                continue
            selected_unit = u
            selected_subject = sub
            break

        if selected_unit is None or selected_subject is None:
            raise CMSNotFoundError("Published unit was not found in the assigned curriculum.")

        topics = await self._topics.find_many(
            {"curriculum_id": track_id, "unit_id": selected_unit["unit_id"]},
            limit=1000,
        )
        versions = await self._versions.find_many(
            {"curriculum_id": track_id, "review_status": "published"},
            limit=5000,
        )
        published_version_by_id = self._index_published_versions(versions, track_id)

        topic_nodes: list[dict[str, Any]] = []
        for t in topics:
            visible, ver = self._resolve_student_topic_visibility(
                t, published_version_by_id, track_id
            )
            if not visible:
                continue
            topic_nodes.append(
                self._format_published_topic_node(
                    t, ver, track_id, include_material=include_material
                )
            )
        topic_nodes.sort(key=lambda item: (item["order"], item["title"]))
        if not topic_nodes:
            raise CMSNotFoundError("Published unit has no published topics.")

        return {
            "curriculum_id": track_id,
            "subject": self._format_published_subject_node(selected_subject, track_id),
            "unit": self._format_published_unit_node(selected_unit),
            "topics": topic_nodes,
        }

    async def get_published_topic_detail(
        self,
        curriculum_id: str,
        topic_slug: str,
        *,
        unit_slug: str | None = None,
        subject_slug: str | None = None,
        include_material: bool = True,
    ) -> dict[str, Any]:
        track_id = validate_curriculum_track(curriculum_id)
        topic_docs = await self._topics.find_many(
            {"curriculum_id": track_id, "slug": topic_slug.strip()},
            limit=20,
        )
        versions = await self._versions.find_many(
            {"curriculum_id": track_id, "review_status": "published"},
            limit=5000,
        )
        published_version_by_id = self._index_published_versions(versions, track_id)

        for t in topic_docs:
            visible, ver = self._resolve_student_topic_visibility(
                t, published_version_by_id, track_id
            )
            if not visible:
                continue
            unit = await self._subjects_or_unit_lookup(self._units, track_id, "unit_id", t["unit_id"])
            if unit is None or (unit_slug and unit.get("slug") != unit_slug.strip()):
                continue
            subject = await self._subjects_or_unit_lookup(
                self._subjects, track_id, "subject_id", t["subject_id"]
            )
            if subject is None or (subject_slug and subject.get("slug") != subject_slug.strip()):
                continue
            return {
                "curriculum_id": track_id,
                "subject": self._format_published_subject_node(subject, track_id),
                "unit": self._format_published_unit_node(unit),
                "topic": self._format_published_topic_node(
                    t, ver, track_id, include_material=include_material
                ),
            }

        raise CMSNotFoundError("Published topic was not found in the assigned curriculum.")

    async def _subjects_or_unit_lookup(
        self,
        collection: MongoCollectionService,
        track_id: str,
        id_field: str,
        entity_id: str,
    ) -> dict[str, Any] | None:
        doc = await collection.find_one({"curriculum_id": track_id, id_field: entity_id})
        if doc is None or doc.get("archived") or doc.get("curriculum_id") != track_id:
            return None
        return doc

    async def list_user_progress(
        self,
        firebase_uid: str,
        curriculum_id: str,
    ) -> dict[str, dict[str, Any]]:
        track_id = validate_curriculum_track(curriculum_id)
        docs = await self._progress.find_many(
            {"firebase_uid": firebase_uid, "curriculum_id": track_id},
            limit=2000,
        )
        topics_map: dict[str, dict[str, Any]] = {}
        for doc in docs:
            topic_id = doc.get("topic_id")
            if not topic_id:
                continue
            updated_at = doc.get("updated_at")
            topics_map[topic_id] = {
                "bookmarked": bool(doc.get("bookmarked", False)),
                "completed": bool(doc.get("completed", False)),
                "updatedAt": (
                    updated_at.isoformat()
                    if isinstance(updated_at, datetime)
                    else str(updated_at)
                    if updated_at
                    else ""
                ),
            }
        return topics_map

    async def upsert_user_progress(
        self,
        firebase_uid: str,
        curriculum_id: str,
        topic_id: str,
        *,
        bookmarked: bool | None = None,
        completed: bool | None = None,
    ) -> dict[str, Any]:
        track_id = validate_curriculum_track(curriculum_id)
        if bookmarked is None and completed is None:
            raise CMSValidationError("At least one of bookmarked or completed must be supplied.")

        topic_doc = await self._topics.find_one(
            {"curriculum_id": track_id, "topic_id": topic_id.strip()}
        )
        if (
            topic_doc is None
            or topic_doc.get("archived")
            or topic_doc.get("curriculum_id") != track_id
            or topic_doc.get("current_review_status") == "archived"
        ):
            raise CMSNotFoundError("Published topic was not found in the assigned curriculum.")

        ver_doc: dict[str, Any] | None = None
        pub_ver_id = topic_doc.get("published_version_id")
        if pub_ver_id:
            candidate_ver = await self._versions.find_one(
                {"curriculum_id": track_id, "version_id": pub_ver_id}
            )
            if (
                candidate_ver is not None
                and candidate_ver.get("topic_id") == topic_doc.get("topic_id")
                and candidate_ver.get("review_status") == "published"
                and candidate_ver.get("published_at") is not None
                and (candidate_ver.get("approved_by_uid") or candidate_ver.get("reviewer_uid"))
            ):
                ver_doc = candidate_ver

        if ver_doc is None and not self._is_verified_official_syllabus_topic(
            topic_doc, track_id
        ):
            raise CMSNotFoundError("Published topic was not found in the assigned curriculum.")

        unit_doc = await self._subjects_or_unit_lookup(
            self._units, track_id, "unit_id", topic_doc["unit_id"]
        )
        subject_doc = await self._subjects_or_unit_lookup(
            self._subjects, track_id, "subject_id", topic_doc["subject_id"]
        )
        if unit_doc is None or subject_doc is None:
            raise CMSNotFoundError("Published topic was not found in the assigned curriculum.")

        now = datetime.now(timezone.utc)
        existing = await self._progress.find_one(
            {
                "firebase_uid": firebase_uid,
                "curriculum_id": track_id,
                "topic_id": topic_doc["topic_id"],
            }
        )
        next_bookmarked = (
            bool(bookmarked)
            if bookmarked is not None
            else bool((existing or {}).get("bookmarked", False))
        )
        next_completed = (
            bool(completed)
            if completed is not None
            else bool((existing or {}).get("completed", False))
        )

        saved = await self._progress.find_one_and_update(
            {
                "firebase_uid": firebase_uid,
                "curriculum_id": track_id,
                "topic_id": topic_doc["topic_id"],
            },
            {
                "$set": {
                    "bookmarked": next_bookmarked,
                    "completed": next_completed,
                    "updated_at": now,
                },
                "$setOnInsert": {
                    "firebase_uid": firebase_uid,
                    "curriculum_id": track_id,
                    "topic_id": topic_doc["topic_id"],
                    "created_at": now,
                },
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        doc = saved or {
            "topic_id": topic_doc["topic_id"],
            "bookmarked": next_bookmarked,
            "completed": next_completed,
            "updated_at": now,
        }
        updated_at = doc.get("updated_at")
        return {
            "topic_id": doc["topic_id"],
            "curriculum_id": track_id,
            "bookmarked": bool(doc.get("bookmarked", False)),
            "completed": bool(doc.get("completed", False)),
            "updatedAt": (
                updated_at.isoformat()
                if isinstance(updated_at, datetime)
                else str(updated_at)
                if updated_at
                else now.isoformat()
            ),
        }
