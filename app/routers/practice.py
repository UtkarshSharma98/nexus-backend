"""Practice Hub Phase 1 student practice engine & Admin Question Bank CMS API routes."""

import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field

from app.core.database import DatabaseError
from app.core.security import (
    get_authenticated_user,
    get_practice_service,
    require_admin_user,
    verify_firebase_identity,
)
from app.services.cms_service import (
    CMSConflictError,
    CMSNotFoundError,
    CMSReviewAction,
    CMSReviewStatus,
    CMSSelfApprovalForbiddenError,
    CMSValidationError,
    CMSWorkflowError,
)
from app.services.curriculum_service import (
    CurriculumTrackId,
    CurriculumTrackMetadata,
    get_track_metadata,
)
from app.services.identity_service import AuthenticatedUser, FirebaseIdentity
from app.services.ai_question_generator import (
    AIConfigurationError,
    AIProviderError,
    AIRateLimitError,
)
from app.services.practice_service import (
    PracticeDifficulty,
    PracticeDuplicateSubmissionError,
    PracticeOptionKey,
    PracticeQuestionSource,
    PracticeService,
    PracticeSessionMode,
    QuestionContentPayload,
)

logger = logging.getLogger("uv_edtech.practice_router")

router = APIRouter(tags=["practice"])


# ------------------------------------------------------------------
# Request Schemas (Strict extra="forbid")
# ------------------------------------------------------------------


class CreatePracticeSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic_id: str = Field(min_length=3, max_length=120)
    question_count: int = Field(default=10, ge=1, le=50)
    mode: PracticeSessionMode = "exam"
    difficulty: Literal["all", "easy", "medium", "hard"] = "all"


class SavePracticeAnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question_id: str = Field(min_length=3, max_length=120)
    selected_option: PracticeOptionKey | None = None
    reveal_feedback: bool = False


class SubmitPracticeSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answers: dict[str, PracticeOptionKey | None] | None = None


class CreateQuestionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    curriculum_id: CurriculumTrackId
    topic_id: str = Field(min_length=3, max_length=120)
    semester: Literal[1, 2, 3, 4] | None = None
    subject_id: str | None = Field(default=None, max_length=120)
    unit_id: str | None = Field(default=None, max_length=120)
    content: QuestionContentPayload
    difficulty: PracticeDifficulty = "medium"
    source_type: PracticeQuestionSource = "faculty"
    source_document: str | None = Field(default=None, max_length=300)
    source_page: str | int | None = None
    source_url: str | None = Field(default=None, max_length=500)
    source_attribution: str | None = Field(default=None, max_length=500)
    ai_model: str | None = Field(default=None, max_length=120)
    tags: list[str] | None = Field(default=None, max_length=10)


class UpdateQuestionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: QuestionContentPayload | None = None
    difficulty: PracticeDifficulty | None = None
    source_document: str | None = Field(default=None, max_length=300)
    source_page: str | int | None = None
    source_url: str | None = Field(default=None, max_length=500)
    source_attribution: str | None = Field(default=None, max_length=500)
    tags: list[str] | None = Field(default=None, max_length=10)
    change_summary: str | None = Field(default=None, max_length=300)


class QuestionWorkflowCommentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    comment: str | None = Field(default=None, max_length=2000)


class ReviewQuestionVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: CMSReviewAction
    comment: str | None = Field(default=None, max_length=2000)


class BulkImportQuestionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    curriculum_id: CurriculumTrackId
    mode: Literal["preview", "commit"] = "preview"
    source_attribution: str | None = Field(default=None, max_length=500)
    questions: list[dict[str, Any]] = Field(min_length=1, max_length=250)


class TopicPracticeTargetsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    curriculum_id: CurriculumTrackId
    easy_target: int = Field(default=10, ge=0, le=50)
    medium_target: int = Field(default=10, ge=0, le=50)
    hard_target: int = Field(default=5, ge=0, le=50)


class AIGenerateQuestionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    curriculum_id: CurriculumTrackId
    topic_id: str = Field(min_length=3, max_length=120)
    easy_count: int | None = Field(default=None, ge=0, le=50)
    medium_count: int | None = Field(default=None, ge=0, le=50)
    hard_count: int | None = Field(default=None, ge=0, le=50)
    respect_targets: bool = True
    save_as_drafts: bool = False
    reference_material: str | None = Field(default=None, max_length=8000)
    source_citation: str | None = Field(default=None, max_length=500)
    idempotency_key: str | None = Field(default=None, max_length=120)


class AISaveDraftsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    curriculum_id: CurriculumTrackId
    topic_id: str = Field(min_length=3, max_length=120)
    job_id: str | None = Field(default=None, max_length=120)
    questions: list[dict[str, Any]] = Field(min_length=1, max_length=50)


# ------------------------------------------------------------------
# Helpers & Error Mapping
# ------------------------------------------------------------------


def _require_verified_student_with_track(
    current_user: AuthenticatedUser,
    identity: FirebaseIdentity,
) -> CurriculumTrackMetadata:
    if identity.email_verified is not True:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "EMAIL_VERIFICATION_REQUIRED",
                "message": "Verify your email address before accessing Practice Hub.",
            },
        )
    track = get_track_metadata(current_user.assigned_curriculum)
    if track is None or not current_user.admission_academic_year:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "CURRICULUM_ASSIGNMENT_REQUIRED",
                "message": (
                    "Admission academic year and curriculum assignment are required "
                    "before accessing Practice Hub."
                ),
            },
        )
    return track


def _map_practice_exception(exc: Exception) -> HTTPException:
    if isinstance(exc, AIConfigurationError):
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": exc.code, "message": str(exc)},
        )
    if isinstance(exc, AIRateLimitError):
        return HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"code": exc.code, "message": str(exc)},
        )
    if isinstance(exc, AIProviderError):
        return HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={"code": exc.code, "message": str(exc)},
        )
    if isinstance(exc, CMSSelfApprovalForbiddenError):
        return HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": exc.code, "message": str(exc)},
        )
    if isinstance(exc, PracticeDuplicateSubmissionError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        )
    if isinstance(exc, CMSConflictError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "CONFLICT", "message": str(exc)},
        )
    if isinstance(exc, CMSNotFoundError):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "NOT_FOUND", "message": str(exc)},
        )
    if isinstance(exc, CMSWorkflowError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": exc.code, "message": str(exc)},
        )
    if isinstance(exc, (CMSValidationError, ValueError)):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "VALIDATION_ERROR", "message": str(exc)},
        )
    if isinstance(exc, DatabaseError):
        logger.error("Practice Hub DB failure: %s", type(exc).__name__)
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "DB_UNAVAILABLE", "message": "Practice database is unavailable."},
        )
    logger.exception("Unexpected Practice Hub error")
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail={"code": "INTERNAL_ERROR", "message": "Internal practice service error."},
    )


# ------------------------------------------------------------------
# Student Practice Engine Endpoints
# ------------------------------------------------------------------


@router.get("/api/practice/catalog")
async def get_student_practice_catalog(
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
    identity: Annotated[FirebaseIdentity, Depends(verify_firebase_identity)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
):
    """Return Semesters 1-4 catalog with published MCQ question counts inside the student's track."""
    track = _require_verified_student_with_track(current_user, identity)
    try:
        return await practice_service.get_student_practice_catalog(
            curriculum_id=track.curriculum_id
        )
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


@router.post("/api/practice/sessions", status_code=status.HTTP_201_CREATED)
async def create_practice_session(
    payload: CreatePracticeSessionRequest,
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
    identity: Annotated[FirebaseIdentity, Depends(verify_firebase_identity)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
):
    """Create a track-isolated practice session from approved & published MCQs."""
    track = _require_verified_student_with_track(current_user, identity)
    try:
        return await practice_service.create_session(
            firebase_uid=current_user.firebase_uid,
            curriculum_id=track.curriculum_id,
            topic_id=payload.topic_id,
            question_count=payload.question_count,
            mode=payload.mode,
            difficulty=payload.difficulty,
        )
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


@router.get("/api/practice/sessions/{session_id}")
async def get_practice_session(
    session_id: str,
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
    identity: Annotated[FirebaseIdentity, Depends(verify_firebase_identity)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
):
    """Retrieve an active or submitted practice session belonging to the authenticated student."""
    track = _require_verified_student_with_track(current_user, identity)
    try:
        return await practice_service.get_session(
            firebase_uid=current_user.firebase_uid,
            curriculum_id=track.curriculum_id,
            session_id=session_id,
        )
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


@router.put("/api/practice/sessions/{session_id}/answer")
async def save_practice_answer(
    session_id: str,
    payload: SavePracticeAnswerRequest,
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
    identity: Annotated[FirebaseIdentity, Depends(verify_firebase_identity)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
):
    """Select or change an answer before submission (with optional immediate feedback)."""
    track = _require_verified_student_with_track(current_user, identity)
    try:
        return await practice_service.save_answer(
            firebase_uid=current_user.firebase_uid,
            curriculum_id=track.curriculum_id,
            session_id=session_id,
            question_id=payload.question_id,
            selected_option=payload.selected_option,
            reveal_feedback=payload.reveal_feedback,
        )
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


@router.post("/api/practice/sessions/{session_id}/submit")
async def submit_practice_session(
    session_id: str,
    payload: SubmitPracticeSessionRequest,
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
    identity: Annotated[FirebaseIdentity, Depends(verify_firebase_identity)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
):
    """Atomically score, persist, and close a practice session (rejects duplicate submissions)."""
    track = _require_verified_student_with_track(current_user, identity)
    try:
        return await practice_service.submit_session(
            firebase_uid=current_user.firebase_uid,
            curriculum_id=track.curriculum_id,
            session_id=session_id,
            answers=payload.answers,
        )
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


@router.get("/api/practice/attempts/{attempt_id}")
async def get_practice_attempt(
    attempt_id: str,
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
    identity: Annotated[FirebaseIdentity, Depends(verify_firebase_identity)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
):
    """Return full scored attempt results and question explanations for review."""
    track = _require_verified_student_with_track(current_user, identity)
    try:
        return await practice_service.get_attempt_result(
            firebase_uid=current_user.firebase_uid,
            curriculum_id=track.curriculum_id,
            attempt_id=attempt_id,
        )
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


@router.get("/api/practice/progress")
async def get_student_practice_progress(
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
    identity: Annotated[FirebaseIdentity, Depends(verify_firebase_identity)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
):
    """Return student practice accuracy, subject/topic breakdown, and attempt history."""
    track = _require_verified_student_with_track(current_user, identity)
    try:
        return await practice_service.get_student_progress(
            firebase_uid=current_user.firebase_uid,
            curriculum_id=track.curriculum_id,
        )
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


# ------------------------------------------------------------------
# Admin Question Bank CMS Endpoints (MongoDB admin only)
# ------------------------------------------------------------------


@router.get("/api/admin/cms/questions")
async def list_admin_questions(
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
    curriculum_id: CurriculumTrackId | None = Query(default=None),
    semester: Literal[1, 2, 3, 4] | None = Query(default=None),
    subject_id: str | None = Query(default=None),
    unit_id: str | None = Query(default=None),
    topic_id: str | None = Query(default=None),
    review_status: CMSReviewStatus | None = Query(default=None),
    source_type: PracticeQuestionSource | None = Query(default=None),
    difficulty: PracticeDifficulty | None = Query(default=None),
    search: str | None = Query(default=None, max_length=120),
    include_archived: bool = Query(default=False),
):
    """List questions across CMS filters for authorized MongoDB administrators."""
    try:
        return await practice_service.list_admin_questions(
            curriculum_id=curriculum_id,
            semester=semester,
            subject_id=subject_id,
            unit_id=unit_id,
            topic_id=topic_id,
            review_status=review_status,
            source_type=source_type,
            difficulty=difficulty,
            search=search,
            include_archived=include_archived,
        )
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


@router.post("/api/admin/cms/questions", status_code=status.HTTP_201_CREATED)
async def create_admin_question(
    payload: CreateQuestionRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
):
    """Create a faculty or AI-generated MCQ strictly as an unreviewed draft."""
    try:
        return await practice_service.create_question(
            curriculum_id=payload.curriculum_id,
            topic_id=payload.topic_id,
            semester=payload.semester,
            subject_id=payload.subject_id,
            unit_id=payload.unit_id,
            content=payload.content,
            difficulty=payload.difficulty,
            source_type=payload.source_type,
            source_document=payload.source_document,
            source_page=payload.source_page,
            source_url=payload.source_url,
            source_attribution=payload.source_attribution,
            ai_model=payload.ai_model,
            tags=payload.tags,
            actor_uid=admin_user.firebase_uid,
        )
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


@router.get("/api/admin/cms/questions/overview")
async def get_admin_topic_question_overview(
    curriculum_id: CurriculumTrackId,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
    semester: Literal[1, 2, 3, 4] | None = Query(default=None),
    subject_id: str | None = Query(default=None),
    topic_id: str | None = Query(default=None),
):
    """Return topic-level AI draft, faculty draft, published, and target counts."""
    try:
        return await practice_service.get_topic_question_overview(
            curriculum_id=curriculum_id,
            semester=semester,
            subject_id=subject_id,
            topic_id=topic_id,
        )
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


@router.get("/api/admin/cms/questions/ai/jobs")
async def list_admin_ai_generation_jobs(
    curriculum_id: CurriculumTrackId,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
    topic_id: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=50),
):
    """List recent AI question generation job runs for audit and retry tracking."""
    try:
        jobs = await practice_service.list_ai_generation_jobs(
            curriculum_id=curriculum_id,
            topic_id=topic_id,
            limit=limit,
        )
        return {"curriculum_id": curriculum_id, "jobs": jobs}
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


@router.get("/api/admin/cms/questions/{question_id}")
async def get_admin_question_workspace(
    question_id: str,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
):
    """Return full question workspace with versions and review history (admin only)."""
    try:
        return await practice_service.get_question_workspace(question_id)
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


@router.put("/api/admin/cms/questions/{question_id}")
async def update_admin_question(
    question_id: str,
    payload: UpdateQuestionRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
):
    """Edit working draft or create a new draft version without disturbing published question text."""
    try:
        return await practice_service.update_question_content(
            question_id,
            content=payload.content,
            difficulty=payload.difficulty,
            source_document=payload.source_document,
            source_page=payload.source_page,
            source_url=payload.source_url,
            source_attribution=payload.source_attribution,
            tags=payload.tags,
            change_summary=payload.change_summary,
            actor_uid=admin_user.firebase_uid,
        )
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


@router.post("/api/admin/cms/questions/{question_id}/versions/{version_id}/submit")
async def submit_admin_question_for_review(
    question_id: str,
    version_id: str,
    payload: QuestionWorkflowCommentRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
):
    try:
        return await practice_service.submit_question_for_review(
            question_id,
            version_id=version_id,
            actor_uid=admin_user.firebase_uid,
            actor_role=admin_user.role,
            comment=payload.comment,
        )
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


@router.post("/api/admin/cms/questions/{question_id}/versions/{version_id}/review")
async def review_admin_question_version(
    question_id: str,
    version_id: str,
    payload: ReviewQuestionVersionRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
):
    try:
        return await practice_service.review_question_version(
            question_id,
            version_id=version_id,
            action=payload.action,
            actor_uid=admin_user.firebase_uid,
            actor_role=admin_user.role,
            comment=payload.comment,
        )
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


@router.post("/api/admin/cms/questions/{question_id}/versions/{version_id}/publish")
async def publish_admin_question_version(
    question_id: str,
    version_id: str,
    payload: QuestionWorkflowCommentRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
):
    try:
        return await practice_service.publish_question_version(
            question_id,
            version_id=version_id,
            actor_uid=admin_user.firebase_uid,
            actor_role=admin_user.role,
            comment=payload.comment,
        )
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


@router.post("/api/admin/cms/questions/{question_id}/unpublish")
async def unpublish_admin_question(
    question_id: str,
    payload: QuestionWorkflowCommentRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
):
    try:
        return await practice_service.unpublish_question(
            question_id,
            actor_uid=admin_user.firebase_uid,
            actor_role=admin_user.role,
            comment=payload.comment,
        )
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


@router.post("/api/admin/cms/questions/{question_id}/archive")
async def archive_admin_question(
    question_id: str,
    payload: QuestionWorkflowCommentRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
):
    try:
        return await practice_service.archive_question(
            question_id,
            actor_uid=admin_user.firebase_uid,
            actor_role=admin_user.role,
            comment=payload.comment,
        )
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


@router.post("/api/admin/cms/questions/import/json")
async def import_admin_questions_json(
    payload: BulkImportQuestionsRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
):
    """Preview or commit bulk MCQ JSON import strictly as unreviewed drafts."""
    try:
        result = await practice_service.ingest_questions_json(
            curriculum_id=payload.curriculum_id,
            items=payload.questions,
            mode=payload.mode,
            source_attribution=payload.source_attribution,
            actor_uid=admin_user.firebase_uid,
        )
        if payload.mode == "commit" and not result["committed"]:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "code": "IMPORT_VALIDATION_FAILED",
                    "message": "Question import contains validation errors.",
                    "report": result,
                },
            )
        return result
    except HTTPException:
        raise
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


# ------------------------------------------------------------------
# Admin AI-First Question Generation & Topic Targets (Admin only)
# ------------------------------------------------------------------


@router.put("/api/admin/cms/topics/{topic_id}/practice-targets")
async def update_admin_topic_practice_targets(
    topic_id: str,
    payload: TopicPracticeTargetsRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
):
    """Configure per-topic Easy/Medium/Hard MCQ generation targets."""
    try:
        return await practice_service.update_topic_generation_targets(
            curriculum_id=payload.curriculum_id,
            topic_id=topic_id,
            easy_target=payload.easy_target,
            medium_target=payload.medium_target,
            hard_target=payload.hard_target,
            actor_uid=admin_user.firebase_uid,
        )
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


@router.post("/api/admin/cms/questions/ai/generate")
async def generate_admin_ai_questions(
    payload: AIGenerateQuestionsRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
):
    """Generate missing B.Pharm MCQs for a topic via Gemini strictly as drafts or preview."""
    try:
        return await practice_service.generate_ai_questions_for_topic(
            curriculum_id=payload.curriculum_id,
            topic_id=payload.topic_id,
            actor_uid=admin_user.firebase_uid,
            easy_count=payload.easy_count,
            medium_count=payload.medium_count,
            hard_count=payload.hard_count,
            respect_targets=payload.respect_targets,
            save_as_drafts=payload.save_as_drafts,
            reference_material=payload.reference_material,
            source_citation=payload.source_citation,
            idempotency_key=payload.idempotency_key,
        )
    except Exception as exc:
        raise _map_practice_exception(exc) from exc


@router.post("/api/admin/cms/questions/ai/save-drafts")
async def save_admin_ai_question_drafts(
    payload: AISaveDraftsRequest,
    admin_user: Annotated[AuthenticatedUser, Depends(require_admin_user)],
    practice_service: Annotated[PracticeService, Depends(get_practice_service)],
):
    """Idempotently save previewed AI-generated questions strictly as unreviewed drafts."""
    try:
        return await practice_service.save_ai_generated_drafts(
            curriculum_id=payload.curriculum_id,
            topic_id=payload.topic_id,
            questions=payload.questions,
            actor_uid=admin_user.firebase_uid,
            job_id=payload.job_id,
        )
    except Exception as exc:
        raise _map_practice_exception(exc) from exc
