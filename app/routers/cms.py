"""Protected Admin CMS & Content Ingestion Pipeline API routes."""

import base64
import binascii
import json
import logging
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field

from app.core.database import DatabaseError
from app.core.security import get_cms_service, require_admin_user
from app.services.cms_service import (
    CMSConflictError,
    CMSExtractionStatus,
    CMSNotFoundError,
    CMSReviewAction,
    CMSReviewStatus,
    CMSSelfApprovalForbiddenError,
    CMSService,
    CMSValidationError,
    CMSVerificationStatus,
    CMSWorkflowError,
    MAX_PDF_UPLOAD_BYTES,
    TopicContentPayload,
)
from app.services.curriculum_service import CurriculumTrackId
from app.services.identity_service import AuthenticatedUser

logger = logging.getLogger("uv_edtech.cms_router")

router = APIRouter(prefix="/api/admin/cms", tags=["admin-cms"])


_OFFICIAL_PCI_DATASETS: dict[str, tuple[str, str]] = {
    "bpharm_2016_17": (
        "pci_bpharm_2016_17_sem1_4.json",
        "Pharmacy Council of India (PCI) — Rules & Syllabus for B.Pharm Course (2016–17) | Semesters 1–4",
    ),
    "bpharm_2026_nep2020": (
        "pci_bpharm_2026_nep2020_sem1_4.json",
        "Pharmacy Council of India (PCI) — Syllabus Bachelor of Pharmacy (B.Pharm) 2026 as per NEP 2020 | Semesters 1–4",
    ),
}
_DATA_DIR = Path(__file__).resolve().parents[1] / "data"


class CreateSubjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    curriculum_id: CurriculumTrackId
    semester: Literal[1, 2, 3, 4]
    name: str = Field(min_length=2, max_length=200)
    code: str | None = Field(default=None, max_length=40)
    slug: str | None = Field(default=None, max_length=90)
    description: str | None = Field(default=None, max_length=5000)
    order: int = Field(default=1, ge=1, le=500)
    source_attribution: str | None = Field(default=None, max_length=500)
    course_type: str | None = Field(default=None, max_length=120)
    credits: int | float | None = Field(default=None, ge=0, le=100)
    teaching_hours: str | None = Field(default=None, max_length=120)
    practical_hours: str | None = Field(default=None, max_length=120)
    assessment_details: str | None = Field(default=None, max_length=2000)
    prerequisites_notes: str | None = Field(default=None, max_length=2000)
    scope: str | None = Field(default=None, max_length=5000)
    objectives: list[str] | None = Field(default=None, max_length=40)
    source_document: str | None = Field(default=None, max_length=300)
    source_page: str | int | None = None
    source_url: str | None = Field(default=None, max_length=500)
    extraction_status: CMSExtractionStatus | None = None
    verification_status: CMSVerificationStatus | None = None
    verification_notes: str | None = Field(default=None, max_length=3000)


class UpdateSubjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=2, max_length=200)
    code: str | None = Field(default=None, max_length=40)
    description: str | None = Field(default=None, max_length=5000)
    order: int | None = Field(default=None, ge=1, le=500)
    archived: bool | None = None
    course_type: str | None = Field(default=None, max_length=120)
    credits: int | float | None = Field(default=None, ge=0, le=100)
    teaching_hours: str | None = Field(default=None, max_length=120)
    practical_hours: str | None = Field(default=None, max_length=120)
    assessment_details: str | None = Field(default=None, max_length=2000)
    prerequisites_notes: str | None = Field(default=None, max_length=2000)
    scope: str | None = Field(default=None, max_length=5000)
    objectives: list[str] | None = Field(default=None, max_length=40)
    verification_status: CMSVerificationStatus | None = None
    verification_notes: str | None = Field(default=None, max_length=3000)


class CreateUnitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    curriculum_id: CurriculumTrackId
    subject_id: str = Field(min_length=3, max_length=120)
    title: str = Field(min_length=2, max_length=200)
    slug: str | None = Field(default=None, max_length=90)
    summary: str | None = Field(default=None, max_length=2000)
    order: int = Field(default=1, ge=1, le=500)
    unit_number: str | None = Field(default=None, max_length=60)
    unit_hours: str | None = Field(default=None, max_length=120)
    source_document: str | None = Field(default=None, max_length=300)
    source_page: str | int | None = None
    source_url: str | None = Field(default=None, max_length=500)
    extraction_status: CMSExtractionStatus | None = None
    verification_status: CMSVerificationStatus | None = None
    verification_notes: str | None = Field(default=None, max_length=3000)


class UpdateUnitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=2, max_length=200)
    summary: str | None = Field(default=None, max_length=2000)
    order: int | None = Field(default=None, ge=1, le=500)
    archived: bool | None = None
    unit_number: str | None = Field(default=None, max_length=60)
    unit_hours: str | None = Field(default=None, max_length=120)


class CreateTopicRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    curriculum_id: CurriculumTrackId
    subject_id: str = Field(min_length=3, max_length=120)
    unit_id: str = Field(min_length=3, max_length=120)
    title: str = Field(min_length=2, max_length=250)
    slug: str | None = Field(default=None, max_length=90)
    description: str | None = Field(default=None, max_length=2000)
    order: int = Field(default=1, ge=1, le=500)
    content: TopicContentPayload | None = None
    source_attribution: str | None = Field(default=None, max_length=500)
    syllabus_topics: list[str] | None = Field(default=None, max_length=250)
    is_official_syllabus: bool = False
    source_document: str | None = Field(default=None, max_length=300)
    source_page: str | int | None = None
    source_url: str | None = Field(default=None, max_length=500)
    extraction_status: CMSExtractionStatus | None = None
    verification_status: CMSVerificationStatus | None = None
    verification_notes: str | None = Field(default=None, max_length=3000)


class UpdateTopicRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=2, max_length=250)
    description: str | None = Field(default=None, max_length=2000)
    order: int | None = Field(default=None, ge=1, le=500)
    archived: bool | None = None
    syllabus_topics: list[str] | None = Field(default=None, max_length=250)
    is_official_syllabus: bool | None = None
    verification_status: CMSVerificationStatus | None = None
    verification_notes: str | None = Field(default=None, max_length=3000)


class SaveTopicContentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: TopicContentPayload
    change_summary: str | None = Field(default=None, max_length=300)


class WorkflowCommentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    comment: str | None = Field(default=None, max_length=1000)


class ReviewVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: CMSReviewAction
    comment: str | None = Field(default=None, max_length=1000)


class JsonImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    curriculum_id: CurriculumTrackId
    mode: Literal["preview", "commit"] = "preview"
    on_duplicate: Literal["reject", "skip"] = "reject"
    source_attribution: str | None = Field(default=None, max_length=500)
    payload: dict[str, Any]


class OfficialPciImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    curriculum_id: CurriculumTrackId
    semester: Literal[1, 2, 3, 4] | None = None
    mode: Literal["preview", "commit"] = "preview"
    on_duplicate: Literal["reject", "skip"] = "skip"


class CsvImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    curriculum_id: CurriculumTrackId
    mode: Literal["preview", "commit"] = "preview"
    filename: str = Field(default="import.csv", max_length=160)
    source_attribution: str | None = Field(default=None, max_length=500)
    csv_text: str = Field(min_length=1, max_length=2_000_000)


def _map_cms_exception(exc: Exception) -> HTTPException:
    if isinstance(exc, CMSSelfApprovalForbiddenError):
        return HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": exc.code, "message": str(exc)},
        )
    if isinstance(exc, CMSNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, CMSConflictError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, CMSWorkflowError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        )
    if isinstance(exc, (CMSValidationError, ValueError)):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        )
    if isinstance(exc, DatabaseError):
        logger.error("CMS DB failure: %s", type(exc).__name__)
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="CMS database is unavailable.",
        )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="CMS operation failed.",
    )


@router.get("/catalog")
async def get_cms_catalog(
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    cms_service: Annotated[CMSService, Depends(get_cms_service)],
    curriculum_id: CurriculumTrackId | None = None,
    semester: Literal[1, 2, 3, 4] | None = None,
    subject_id: str | None = None,
    review_status: CMSReviewStatus | None = None,
    search: str | None = None,
    include_archived: bool = False,
):
    """List hierarchical CMS subjects, units, and topics with filters (MongoDB admin only)."""
    _ = admin_user
    try:
        return await cms_service.list_cms_catalog(
            curriculum_id=curriculum_id,
            semester=semester,
            subject_id=subject_id,
            review_status=review_status,
            search=search,
            include_archived=include_archived,
        )
    except Exception as exc:
        raise _map_cms_exception(exc) from exc


@router.post("/subjects", status_code=status.HTTP_201_CREATED)
async def create_cms_subject(
    payload: CreateSubjectRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    cms_service: Annotated[CMSService, Depends(get_cms_service)],
):
    try:
        subject = await cms_service.create_subject(
            curriculum_id=payload.curriculum_id,
            semester=payload.semester,
            name=payload.name,
            code=payload.code,
            slug=payload.slug,
            description=payload.description,
            order=payload.order,
            actor_uid=admin_user.firebase_uid,
            source_attribution=payload.source_attribution,
            course_type=payload.course_type,
            credits=payload.credits,
            teaching_hours=payload.teaching_hours,
            practical_hours=payload.practical_hours,
            assessment_details=payload.assessment_details,
            prerequisites_notes=payload.prerequisites_notes,
            scope=payload.scope,
            objectives=payload.objectives,
            source_document=payload.source_document,
            source_page=payload.source_page,
            source_url=payload.source_url,
            extraction_status=payload.extraction_status,
            verification_status=payload.verification_status,
            verification_notes=payload.verification_notes,
        )
        return {"subject": subject}
    except Exception as exc:
        raise _map_cms_exception(exc) from exc


@router.patch("/subjects/{subject_id}")
async def update_cms_subject(
    subject_id: str,
    payload: UpdateSubjectRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    cms_service: Annotated[CMSService, Depends(get_cms_service)],
):
    try:
        subject = await cms_service.update_subject(
            subject_id,
            name=payload.name,
            code=payload.code,
            description=payload.description,
            order=payload.order,
            archived=payload.archived,
            course_type=payload.course_type,
            credits=payload.credits,
            teaching_hours=payload.teaching_hours,
            practical_hours=payload.practical_hours,
            assessment_details=payload.assessment_details,
            prerequisites_notes=payload.prerequisites_notes,
            scope=payload.scope,
            objectives=payload.objectives,
            verification_status=payload.verification_status,
            verification_notes=payload.verification_notes,
            actor_uid=admin_user.firebase_uid,
        )
        return {"subject": subject}
    except Exception as exc:
        raise _map_cms_exception(exc) from exc


@router.post("/units", status_code=status.HTTP_201_CREATED)
async def create_cms_unit(
    payload: CreateUnitRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    cms_service: Annotated[CMSService, Depends(get_cms_service)],
):
    try:
        unit = await cms_service.create_unit(
            curriculum_id=payload.curriculum_id,
            subject_id=payload.subject_id,
            title=payload.title,
            slug=payload.slug,
            summary=payload.summary,
            order=payload.order,
            actor_uid=admin_user.firebase_uid,
            unit_number=payload.unit_number,
            unit_hours=payload.unit_hours,
            source_document=payload.source_document,
            source_page=payload.source_page,
            source_url=payload.source_url,
            extraction_status=payload.extraction_status,
            verification_status=payload.verification_status,
            verification_notes=payload.verification_notes,
        )
        return {"unit": unit}
    except Exception as exc:
        raise _map_cms_exception(exc) from exc


@router.patch("/units/{unit_id}")
async def update_cms_unit(
    unit_id: str,
    payload: UpdateUnitRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    cms_service: Annotated[CMSService, Depends(get_cms_service)],
):
    try:
        unit = await cms_service.update_unit(
            unit_id,
            title=payload.title,
            summary=payload.summary,
            order=payload.order,
            archived=payload.archived,
            unit_number=payload.unit_number,
            unit_hours=payload.unit_hours,
            actor_uid=admin_user.firebase_uid,
        )
        return {"unit": unit}
    except Exception as exc:
        raise _map_cms_exception(exc) from exc


@router.post("/topics", status_code=status.HTTP_201_CREATED)
async def create_cms_topic(
    payload: CreateTopicRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    cms_service: Annotated[CMSService, Depends(get_cms_service)],
):
    try:
        return await cms_service.create_topic(
            curriculum_id=payload.curriculum_id,
            subject_id=payload.subject_id,
            unit_id=payload.unit_id,
            title=payload.title,
            slug=payload.slug,
            description=payload.description,
            order=payload.order,
            content=payload.content,
            actor_uid=admin_user.firebase_uid,
            source_attribution=payload.source_attribution,
            syllabus_topics=payload.syllabus_topics,
            is_official_syllabus=payload.is_official_syllabus,
            source_document=payload.source_document,
            source_page=payload.source_page,
            source_url=payload.source_url,
            extraction_status=payload.extraction_status,
            verification_status=payload.verification_status,
            verification_notes=payload.verification_notes,
        )
    except Exception as exc:
        raise _map_cms_exception(exc) from exc


@router.patch("/topics/{topic_id}")
async def update_cms_topic(
    topic_id: str,
    payload: UpdateTopicRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    cms_service: Annotated[CMSService, Depends(get_cms_service)],
):
    try:
        topic = await cms_service.update_topic_metadata(
            topic_id,
            title=payload.title,
            description=payload.description,
            order=payload.order,
            archived=payload.archived,
            syllabus_topics=payload.syllabus_topics,
            is_official_syllabus=payload.is_official_syllabus,
            verification_status=payload.verification_status,
            verification_notes=payload.verification_notes,
            actor_uid=admin_user.firebase_uid,
        )
        return {"topic": topic}
    except Exception as exc:
        raise _map_cms_exception(exc) from exc


@router.get("/topics/{topic_id}")
async def get_cms_topic_workspace(
    topic_id: str,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    cms_service: Annotated[CMSService, Depends(get_cms_service)],
):
    """Fetch complete topic editor workspace: metadata, version history, reviews, and sources."""
    _ = admin_user
    try:
        return await cms_service.get_topic_workspace(topic_id)
    except Exception as exc:
        raise _map_cms_exception(exc) from exc


@router.put("/topics/{topic_id}/content")
async def save_cms_topic_content(
    topic_id: str,
    payload: SaveTopicContentRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    cms_service: Annotated[CMSService, Depends(get_cms_service)],
):
    """Save content to working draft or spin off a new draft version if latest is immutable."""
    try:
        return await cms_service.save_topic_content(
            topic_id,
            content=payload.content,
            actor_uid=admin_user.firebase_uid,
            change_summary=payload.change_summary,
        )
    except Exception as exc:
        raise _map_cms_exception(exc) from exc


@router.post("/topics/{topic_id}/versions/{version_id}/submit")
async def submit_cms_version_for_review(
    topic_id: str,
    version_id: str,
    payload: WorkflowCommentRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    cms_service: Annotated[CMSService, Depends(get_cms_service)],
):
    try:
        return await cms_service.submit_for_review(
            topic_id,
            version_id=version_id,
            actor_uid=admin_user.firebase_uid,
            actor_role=admin_user.role,
            comment=payload.comment,
        )
    except Exception as exc:
        raise _map_cms_exception(exc) from exc


@router.post("/topics/{topic_id}/versions/{version_id}/review")
async def review_cms_version(
    topic_id: str,
    version_id: str,
    payload: ReviewVersionRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    cms_service: Annotated[CMSService, Depends(get_cms_service)],
):
    try:
        return await cms_service.review_version(
            topic_id,
            version_id=version_id,
            action=payload.action,
            actor_uid=admin_user.firebase_uid,
            actor_role=admin_user.role,
            comment=payload.comment,
        )
    except Exception as exc:
        raise _map_cms_exception(exc) from exc


@router.post("/topics/{topic_id}/versions/{version_id}/publish")
async def publish_cms_version(
    topic_id: str,
    version_id: str,
    payload: WorkflowCommentRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    cms_service: Annotated[CMSService, Depends(get_cms_service)],
):
    try:
        return await cms_service.publish_version(
            topic_id,
            version_id=version_id,
            actor_uid=admin_user.firebase_uid,
            actor_role=admin_user.role,
            comment=payload.comment,
        )
    except Exception as exc:
        raise _map_cms_exception(exc) from exc


@router.post("/topics/{topic_id}/unpublish")
async def unpublish_cms_topic(
    topic_id: str,
    payload: WorkflowCommentRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    cms_service: Annotated[CMSService, Depends(get_cms_service)],
):
    try:
        return await cms_service.unpublish_topic(
            topic_id,
            actor_uid=admin_user.firebase_uid,
            actor_role=admin_user.role,
            comment=payload.comment,
        )
    except Exception as exc:
        raise _map_cms_exception(exc) from exc


@router.post("/topics/{topic_id}/archive")
async def archive_cms_topic(
    topic_id: str,
    payload: WorkflowCommentRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    cms_service: Annotated[CMSService, Depends(get_cms_service)],
):
    try:
        return await cms_service.archive_topic(
            topic_id,
            actor_uid=admin_user.firebase_uid,
            actor_role=admin_user.role,
            comment=payload.comment,
        )
    except Exception as exc:
        raise _map_cms_exception(exc) from exc


@router.post("/import/json")
async def import_cms_json(
    payload: JsonImportRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    cms_service: Annotated[CMSService, Depends(get_cms_service)],
):
    """Preview or commit structured JSON academic content strictly as unreviewed drafts."""
    try:
        result = await cms_service.ingest_json(
            curriculum_id=payload.curriculum_id,
            payload=payload.payload,
            mode=payload.mode,
            source_attribution=payload.source_attribution,
            actor_uid=admin_user.firebase_uid,
            on_duplicate=payload.on_duplicate,
        )
        if payload.mode == "commit" and not result["committed"]:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "code": "IMPORT_VALIDATION_FAILED",
                    "message": "Import contains validation errors or duplicates.",
                    "report": result,
                },
            )
        return result
    except HTTPException:
        raise
    except Exception as exc:
        raise _map_cms_exception(exc) from exc


@router.post("/import/official-pci")
async def import_official_pci_syllabus(
    payload: OfficialPciImportRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    cms_service: Annotated[CMSService, Depends(get_cms_service)],
):
    """
    Preview or idempotently import verified official PCI Semesters 1-4 syllabus drafts
    for a curriculum track without overwriting existing CMS records or auto-publishing.
    """
    dataset_entry = _OFFICIAL_PCI_DATASETS.get(payload.curriculum_id)
    if dataset_entry is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Unsupported curriculum_id for official PCI syllabus dataset.",
        )
    filename, default_source = dataset_entry
    dataset_path = _DATA_DIR / filename
    if not dataset_path.is_file():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Official PCI syllabus dataset file is not available.",
        )

    try:
        raw_dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
        subjects = raw_dataset.get("subjects") or []
        if payload.semester is not None:
            subjects = [s for s in subjects if s.get("semester") == payload.semester]
        filtered_payload = {
            "subjects": subjects,
            "metadata": raw_dataset.get("metadata"),
        }
        result = await cms_service.ingest_json(
            curriculum_id=payload.curriculum_id,
            payload=filtered_payload,
            mode=payload.mode,
            source_attribution=default_source,
            actor_uid=admin_user.firebase_uid,
            on_duplicate=payload.on_duplicate,
            filename=filename,
        )
        if payload.mode == "commit" and not result["committed"]:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "code": "IMPORT_VALIDATION_FAILED",
                    "message": "Official PCI syllabus import contains validation errors or duplicates.",
                    "report": result,
                },
            )
        return result
    except HTTPException:
        raise
    except Exception as exc:
        raise _map_cms_exception(exc) from exc


@router.post("/import/csv")
async def import_cms_csv(
    payload: CsvImportRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    cms_service: Annotated[CMSService, Depends(get_cms_service)],
):
    """Preview or commit CSV hierarchy and metadata strictly as unreviewed drafts."""
    try:
        result = await cms_service.ingest_csv(
            curriculum_id=payload.curriculum_id,
            csv_text=payload.csv_text,
            filename=payload.filename,
            mode=payload.mode,
            source_attribution=payload.source_attribution,
            actor_uid=admin_user.firebase_uid,
        )
        if payload.mode == "commit" and not result["committed"]:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "code": "IMPORT_VALIDATION_FAILED",
                    "message": "CSV import contains validation errors or duplicates.",
                    "report": result,
                },
            )
        return result
    except HTTPException:
        raise
    except Exception as exc:
        raise _map_cms_exception(exc) from exc


@router.get("/import/jobs")
async def list_cms_import_jobs(
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    cms_service: Annotated[CMSService, Depends(get_cms_service)],
    curriculum_id: CurriculumTrackId | None = None,
    limit: int = Query(default=30, ge=1, le=100),
):
    _ = admin_user
    try:
        return {"jobs": await cms_service.list_import_jobs(curriculum_id=curriculum_id, limit=limit)}
    except Exception as exc:
        raise _map_cms_exception(exc) from exc


class PdfSourceUploadJsonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    curriculum_id: CurriculumTrackId
    filename: str = Field(default="source.pdf", min_length=1, max_length=200)
    content_type: str = Field(default="application/pdf", max_length=100)
    pdf_base64: str = Field(min_length=4, max_length=28_000_000)
    title: str = Field(min_length=2, max_length=300)
    citation: str = Field(default="", max_length=1000)
    provenance: str = Field(
        default="Official uploaded syllabus/reference PDF", max_length=500
    )
    topic_id: str | None = Field(default=None, max_length=120)


@router.post("/sources/upload", status_code=status.HTTP_201_CREATED)
async def upload_cms_source_pdf(
    request: Request,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    cms_service: Annotated[CMSService, Depends(get_cms_service)],
):
    """
    Safely validate and store source PDFs + provenance metadata without claiming extraction.
    Supports both base64 JSON payloads (zero-extra-dependency path) and multipart/form-data.
    """
    content_type = (request.headers.get("content-type") or "").lower()
    try:
        if "multipart/form-data" in content_type:
            try:
                form = await request.form()
            except RuntimeError as exc:
                raise HTTPException(
                    status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                    detail="Multipart parser unavailable; upload PDF using application/json base64 payload.",
                ) from exc
            upload = form.get("file")
            if upload is None or not hasattr(upload, "read"):
                raise CMSValidationError("Multipart field 'file' is required.")
            data_bytes = await upload.read(MAX_PDF_UPLOAD_BYTES + 1)  # type: ignore[union-attr]
            curriculum_id = str(form.get("curriculum_id") or "")
            title = str(form.get("title") or "")
            citation = str(form.get("citation") or "")
            provenance = str(
                form.get("provenance") or "Official uploaded syllabus/reference PDF"
            )
            topic_id_raw = form.get("topic_id")
            topic_id = str(topic_id_raw) if topic_id_raw else None
            filename = getattr(upload, "filename", None) or "source.pdf"
            file_ctype = getattr(upload, "content_type", None) or "application/pdf"
        else:
            raw_json = await request.json()
            parsed = PdfSourceUploadJsonRequest(**raw_json)
            try:
                data_bytes = base64.b64decode(parsed.pdf_base64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise CMSValidationError("Invalid base64 PDF payload.") from exc
            curriculum_id = parsed.curriculum_id
            title = parsed.title
            citation = parsed.citation
            provenance = parsed.provenance
            topic_id = parsed.topic_id
            filename = parsed.filename
            file_ctype = parsed.content_type

        source = await cms_service.upload_source_pdf(
            curriculum_id=curriculum_id,
            filename=filename,
            content_type=file_ctype,
            data_bytes=data_bytes,
            title=title,
            citation=citation,
            provenance=provenance,
            topic_id=topic_id,
            actor_uid=admin_user.firebase_uid,
        )
        return {"source": source}
    except HTTPException:
        raise
    except Exception as exc:
        raise _map_cms_exception(exc) from exc


@router.get("/sources")
async def list_cms_sources(
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    cms_service: Annotated[CMSService, Depends(get_cms_service)],
    curriculum_id: CurriculumTrackId | None = None,
    topic_id: str | None = None,
):
    _ = admin_user
    try:
        return {"sources": await cms_service.list_sources(curriculum_id=curriculum_id, topic_id=topic_id)}
    except Exception as exc:
        raise _map_cms_exception(exc) from exc
