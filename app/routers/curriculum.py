"""Dual-curriculum student delivery & admin institution-override routes."""

import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field

from app.core.database import DatabaseError
from app.core.security import (
    get_authenticated_user,
    get_curriculum_service,
    get_optional_cms_service,
    require_admin_user,
    verify_firebase_identity,
)
from app.services.cms_service import CMSNotFoundError, CMSService, CMSValidationError
from app.services.curriculum_service import (
    CurriculumConflictError,
    CurriculumOverrideNotFoundError,
    CurriculumService,
    CurriculumTrackId,
    CurriculumTrackMetadata,
    CurriculumValidationError,
    InstitutionOverrideRecord,
    get_track_metadata,
)
from app.services.identity_service import AuthenticatedUser, FirebaseIdentity

logger = logging.getLogger("uv_edtech.curriculum_router")

router = APIRouter(tags=["curriculum"])


class CurriculumSemesterSummary(BaseModel):
    semester: Literal[1, 2, 3, 4]
    curriculum_id: CurriculumTrackId
    subjects: list[dict] = Field(default_factory=list)


class MyCurriculumResponse(BaseModel):
    assigned: bool
    curriculum: CurriculumTrackMetadata | None = None
    admission_academic_year: str | None = None
    assignment_source: str | None = None
    override_id: str | None = None
    reason: str | None = None
    semesters: list[CurriculumSemesterSummary] = Field(default_factory=list)


class CreateOverrideRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    institution_name: str = Field(min_length=2, max_length=150)
    institution_type: Literal["university", "college", "any"] = "any"
    from_academic_year: str
    to_academic_year: str
    assigned_curriculum: CurriculumTrackId
    reason: str = Field(min_length=5, max_length=500)
    approval_reference: str = Field(min_length=3, max_length=200)


class UpdateOverrideRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assigned_curriculum: CurriculumTrackId | None = None
    from_academic_year: str | None = None
    to_academic_year: str | None = None
    active: bool | None = None
    reason: str = Field(min_length=5, max_length=500)
    approval_reference: str = Field(min_length=3, max_length=200)


@router.get("/api/curriculum/my", response_model=MyCurriculumResponse)
async def get_my_curriculum(
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
    identity: Annotated[FirebaseIdentity, Depends(verify_firebase_identity)],
    cms_service: Annotated[CMSService | None, Depends(get_optional_cms_service)],
):
    """
    Return the authenticated student's backend-assigned B.Pharm curriculum track
    and Semesters 1-4 populated from verified official PCI syllabus records
    and approved & published CMS material.
    Safely indicates missing admission year instead of guessing a curriculum.
    """
    track = get_track_metadata(current_user.assigned_curriculum)
    if track is None or not current_user.admission_academic_year:
        return MyCurriculumResponse(
            assigned=False,
            curriculum=None,
            admission_academic_year=current_user.admission_academic_year,
            assignment_source=None,
            override_id=None,
            reason="missing_admission_year",
            semesters=[],
        )

    if cms_service is not None:
        raw_semesters = await cms_service.get_published_curriculum_semesters(
            curriculum_id=track.curriculum_id,
            include_material=(identity.email_verified is True),
        )
        semesters = [
            CurriculumSemesterSummary(
                semester=sem_item["semester"],
                curriculum_id=track.curriculum_id,
                subjects=sem_item.get("subjects", []),
            )
            for sem_item in raw_semesters
        ]
    else:
        semesters = [
            CurriculumSemesterSummary(
                semester=sem,
                curriculum_id=track.curriculum_id,
                subjects=[],
            )
            for sem in (1, 2, 3, 4)
        ]

    return MyCurriculumResponse(
        assigned=True,
        curriculum=track,
        admission_academic_year=current_user.admission_academic_year,
        assignment_source=current_user.curriculum_assignment_source,
        override_id=current_user.curriculum_override_id,
        reason=None,
        semesters=semesters,
    )


class UpdateTopicProgressRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bookmarked: bool | None = None
    completed: bool | None = None


def _require_assigned_track(current_user: AuthenticatedUser) -> CurriculumTrackMetadata:
    track = get_track_metadata(current_user.assigned_curriculum)
    if track is None or not current_user.admission_academic_year:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "CURRICULUM_ASSIGNMENT_REQUIRED",
                "message": (
                    "Admission academic year and curriculum assignment are required "
                    "before accessing Study Hub curriculum content."
                ),
            },
        )
    return track


def _require_cms_service(cms_service: CMSService | None) -> CMSService:
    if cms_service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Curriculum catalog service is unavailable.",
        )
    return cms_service


def _raise_for_cms_error(exc: Exception) -> None:
    if isinstance(exc, CMSNotFoundError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if isinstance(exc, CMSValidationError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    if isinstance(exc, DatabaseError):
        logger.error("Student curriculum DB failure: %s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Curriculum database is unavailable.",
        ) from exc
    raise exc


@router.get("/api/curriculum/semesters/{semester}/subjects")
async def get_semester_subjects(
    semester: int,
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
    cms_service: Annotated[CMSService | None, Depends(get_optional_cms_service)],
    search: str | None = Query(default=None, max_length=120),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    """Return student-visible subjects for one beta semester inside the student's assigned track."""
    track = _require_assigned_track(current_user)
    service = _require_cms_service(cms_service)
    try:
        return await service.list_published_semester_subjects(
            curriculum_id=track.curriculum_id,
            semester=semester,
            search=search,
            limit=limit,
            offset=offset,
        )
    except Exception as exc:
        _raise_for_cms_error(exc)


@router.get("/api/curriculum/subjects/{subject_slug}")
async def get_subject_detail(
    subject_slug: str,
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
    identity: Annotated[FirebaseIdentity, Depends(verify_firebase_identity)],
    cms_service: Annotated[CMSService | None, Depends(get_optional_cms_service)],
    semester: int | None = Query(default=None, ge=1, le=4),
):
    """Return a student-visible subject and its ordered units/topics in the assigned track."""
    track = _require_assigned_track(current_user)
    service = _require_cms_service(cms_service)
    try:
        return await service.get_published_subject_detail(
            curriculum_id=track.curriculum_id,
            subject_slug=subject_slug,
            semester=semester,
            include_material=(identity.email_verified is True),
        )
    except Exception as exc:
        _raise_for_cms_error(exc)


@router.get("/api/curriculum/subjects/{subject_slug}/units")
async def get_subject_units(
    subject_slug: str,
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
    cms_service: Annotated[CMSService | None, Depends(get_optional_cms_service)],
    semester: int | None = Query(default=None, ge=1, le=4),
):
    """Return ordered student-visible units and official syllabus topic outlines for a subject."""
    track = _require_assigned_track(current_user)
    service = _require_cms_service(cms_service)
    try:
        return await service.get_published_subject_detail(
            curriculum_id=track.curriculum_id,
            subject_slug=subject_slug,
            semester=semester,
            include_material=False,
        )
    except Exception as exc:
        _raise_for_cms_error(exc)


@router.get("/api/curriculum/units/{unit_slug}/topics")
async def get_unit_topics(
    unit_slug: str,
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
    identity: Annotated[FirebaseIdentity, Depends(verify_firebase_identity)],
    cms_service: Annotated[CMSService | None, Depends(get_optional_cms_service)],
    subject_slug: str | None = Query(default=None),
):
    """Return student-visible topics and official syllabus metadata inside a unit."""
    track = _require_assigned_track(current_user)
    service = _require_cms_service(cms_service)
    try:
        return await service.get_published_unit_topics(
            curriculum_id=track.curriculum_id,
            unit_slug=unit_slug,
            subject_slug=subject_slug,
            include_material=(identity.email_verified is True),
        )
    except Exception as exc:
        _raise_for_cms_error(exc)


@router.get("/api/curriculum/topics/{topic_slug}")
async def get_topic_detail(
    topic_slug: str,
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
    identity: Annotated[FirebaseIdentity, Depends(verify_firebase_identity)],
    cms_service: Annotated[CMSService | None, Depends(get_optional_cms_service)],
    unit_slug: str | None = Query(default=None),
    subject_slug: str | None = Query(default=None),
):
    """Return official syllabus, provenance, and published authored material if email-verified."""
    track = _require_assigned_track(current_user)
    service = _require_cms_service(cms_service)
    try:
        return await service.get_published_topic_detail(
            curriculum_id=track.curriculum_id,
            topic_slug=topic_slug,
            unit_slug=unit_slug,
            subject_slug=subject_slug,
            include_material=(identity.email_verified is True),
        )
    except Exception as exc:
        _raise_for_cms_error(exc)


@router.get("/api/curriculum/progress")
async def get_study_progress(
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
    identity: Annotated[FirebaseIdentity, Depends(verify_firebase_identity)],
    cms_service: Annotated[CMSService | None, Depends(get_optional_cms_service)],
):
    """Return persisted bookmark and topic-completion records for the student's track."""
    track = _require_assigned_track(current_user)
    if identity.email_verified is not True:
        return {
            "persisted": False,
            "curriculum_id": track.curriculum_id,
            "topics": {},
        }
    service = _require_cms_service(cms_service)
    try:
        topics_map = await service.list_user_progress(
            firebase_uid=current_user.firebase_uid,
            curriculum_id=track.curriculum_id,
        )
        return {
            "persisted": True,
            "curriculum_id": track.curriculum_id,
            "topics": topics_map,
        }
    except Exception as exc:
        _raise_for_cms_error(exc)


@router.put("/api/curriculum/progress/{topic_id}")
async def update_study_progress(
    topic_id: str,
    payload: UpdateTopicProgressRequest,
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
    identity: Annotated[FirebaseIdentity, Depends(verify_firebase_identity)],
    cms_service: Annotated[CMSService | None, Depends(get_optional_cms_service)],
):
    """Persist bookmark/completion state for a visible topic in the student's assigned track."""
    if identity.email_verified is not True:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "EMAIL_VERIFICATION_REQUIRED",
                "message": "Verify your email address before saving Study Hub bookmarks or completion progress.",
            },
        )
    track = _require_assigned_track(current_user)
    service = _require_cms_service(cms_service)
    try:
        saved = await service.upsert_user_progress(
            firebase_uid=current_user.firebase_uid,
            curriculum_id=track.curriculum_id,
            topic_id=topic_id,
            bookmarked=payload.bookmarked,
            completed=payload.completed,
        )
        return {"persisted": True, **saved}
    except Exception as exc:
        _raise_for_cms_error(exc)


@router.post(
    "/api/admin/curriculum-overrides",
    response_model=InstitutionOverrideRecord,
    status_code=status.HTTP_201_CREATED,
)
async def create_curriculum_override(
    payload: CreateOverrideRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    curriculum_service: Annotated[CurriculumService, Depends(get_curriculum_service)],
):
    """Create an approved institution-specific curriculum override (MongoDB admin only)."""
    try:
        return await curriculum_service.create_override(
            institution_name=payload.institution_name,
            institution_type=payload.institution_type,
            from_academic_year=payload.from_academic_year,
            to_academic_year=payload.to_academic_year,
            assigned_curriculum=payload.assigned_curriculum,
            reason=payload.reason,
            approval_reference=payload.approval_reference,
            admin_uid=admin_user.firebase_uid,
            admin_role=admin_user.role,
        )
    except (CurriculumValidationError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    except DatabaseError as exc:
        logger.error("Curriculum override create DB failure: %s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Curriculum database is unavailable.",
        ) from exc


@router.patch(
    "/api/admin/curriculum-overrides/{override_id}",
    response_model=InstitutionOverrideRecord,
)
async def update_curriculum_override(
    override_id: str,
    payload: UpdateOverrideRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    curriculum_service: Annotated[CurriculumService, Depends(get_curriculum_service)],
):
    """Modify or deactivate an institution override with immutable audit trail (admin only)."""
    try:
        return await curriculum_service.update_override(
            override_id=override_id,
            assigned_curriculum=payload.assigned_curriculum,
            from_academic_year=payload.from_academic_year,
            to_academic_year=payload.to_academic_year,
            active=payload.active,
            reason=payload.reason,
            approval_reference=payload.approval_reference,
            admin_uid=admin_user.firebase_uid,
            admin_role=admin_user.role,
        )
    except CurriculumOverrideNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except (CurriculumValidationError, CurriculumConflictError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    except DatabaseError as exc:
        logger.error("Curriculum override update DB failure: %s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Curriculum database is unavailable.",
        ) from exc


@router.get("/api/admin/curriculum-overrides")
async def list_curriculum_overrides(
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    curriculum_service: Annotated[CurriculumService, Depends(get_curriculum_service)],
):
    """List institution curriculum overrides and audit trail entries (MongoDB admin only)."""
    try:
        return await curriculum_service.list_overrides_and_audits()
    except DatabaseError as exc:
        logger.error("Curriculum override list DB failure: %s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Curriculum database is unavailable.",
        ) from exc
