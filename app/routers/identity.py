"""Authenticated user identity synchronization, legacy linking, and profile routes."""

import asyncio
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from firebase_admin import auth as firebase_auth
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.config import get_settings
from app.core.database import DatabaseError
from app.core.security import (
    OTPVerificationTokenError,
    VerifiedEmailTokenClaims,
    decode_email_verification_token,
    get_authenticated_user,
    get_identity_service,
    verify_firebase_identity,
)
from app.services.curriculum_service import (
    CurriculumConflictError,
    parse_admission_academic_year,
)
from app.services.identity_service import (
    AuthenticatedUser,
    EmailOwnershipMismatchError,
    FirebaseIdentity,
    IdentityConflictError,
    IdentityInvalidRoleError,
    IdentityNotFoundError,
    IdentityService,
    IdentitySuspendedError,
    IdentityValidationError,
    LegacyAccountNotFoundError,
    LegacyLinkingRequiredError,
    OTPVerificationTokenAlreadyUsedError,
    SafeUserProfile,
    normalize_and_validate_full_name,
    normalize_optional_institution,
    validate_beta_semester,
    validate_learning_goal,
)

logger = logging.getLogger("uv_edtech.identity_router")

router = APIRouter(tags=["identity"])


class AuthSyncResponse(BaseModel):
    """Safe response payload returned by POST /api/auth/sync."""

    created: bool
    user: SafeUserProfile


class AcademicOnboardingRequest(BaseModel):
    """Strict schema for B.Pharm Semesters 1-4 academic onboarding."""

    model_config = ConfigDict(extra="forbid")

    full_name: str
    semester: int
    university: str | None = None
    college: str | None = None
    learning_goal: str
    admission_academic_year: str

    @field_validator("full_name", mode="before")
    @classmethod
    def _validate_full_name(cls, value: object) -> str:
        return normalize_and_validate_full_name(value)

    @field_validator("semester", mode="before")
    @classmethod
    def _validate_semester(cls, value: object) -> int:
        return validate_beta_semester(value)

    @field_validator("university", mode="before")
    @classmethod
    def _validate_university(cls, value: object) -> str | None:
        return normalize_optional_institution(value, "University")

    @field_validator("college", mode="before")
    @classmethod
    def _validate_college(cls, value: object) -> str | None:
        return normalize_optional_institution(value, "College")

    @field_validator("learning_goal", mode="before")
    @classmethod
    def _validate_learning_goal(cls, value: object) -> str:
        return validate_learning_goal(value)

    @field_validator("admission_academic_year", mode="before")
    @classmethod
    def _validate_admission_academic_year(cls, value: object) -> str:
        canonical, _ = parse_admission_academic_year(value)
        return canonical

    @model_validator(mode="after")
    def _require_institution(self) -> "AcademicOnboardingRequest":
        if self.university is None and self.college is None:
            raise ValueError("At least one of university or college must be provided.")
        return self


class AdmissionYearRequest(BaseModel):
    """Strict schema for setting admission_academic_year on an existing profile."""

    model_config = ConfigDict(extra="forbid")

    admission_academic_year: str

    @field_validator("admission_academic_year", mode="before")
    @classmethod
    def _validate_admission_academic_year(cls, value: object) -> str:
        canonical, _ = parse_admission_academic_year(value)
        return canonical


class OnboardingUpdateResponse(BaseModel):
    """Safe response payload returned by PUT /api/me/onboarding."""

    user: SafeUserProfile


class VerificationTokenRequest(BaseModel):
    """Strict schema carrying an OTP email verification JWT."""

    model_config = ConfigDict(extra="forbid")

    verification_token: str = Field(min_length=1)


class LegacyLinkResponse(BaseModel):
    """Safe response payload returned by POST /api/auth/link-legacy."""

    linked: bool = True
    user: SafeUserProfile


class EmailVerificationBridgeResponse(BaseModel):
    """Safe response payload returned by POST /api/auth/verify-email."""

    verified: bool = True
    user: SafeUserProfile


def _decode_otp_token_or_401(verification_token: str) -> VerifiedEmailTokenClaims:
    settings = get_settings()
    try:
        return decode_email_verification_token(
            verification_token,
            settings.effective_otp_hmac_secret,
            expected_purpose="email_verified",
        )
    except OTPVerificationTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": "INVALID_OTP_TOKEN",
                "message": str(exc),
            },
        ) from exc


async def _update_firebase_email_verified_or_502(
    firebase_uid: str,
    *,
    already_linked: bool,
) -> None:
    try:
        await asyncio.to_thread(
            firebase_auth.update_user,
            firebase_uid,
            email_verified=True,
        )
    except Exception as exc:
        logger.error(
            "Firebase Admin email_verified update failed (linked=%s): %s",
            already_linked,
            type(exc).__name__,
        )
        message = (
            "Your account is now linked, but email verification could not be confirmed with the authentication provider. Please request a fresh verification code to verify your email."
            if already_linked
            else "Email verification could not be confirmed with the authentication provider. Please request a fresh verification code and try again."
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "code": "FIREBASE_EMAIL_VERIFICATION_FAILED",
                "message": message,
            },
        ) from exc


@router.post("/api/auth/sync", response_model=AuthSyncResponse)
async def sync_authenticated_account(
    identity: Annotated[FirebaseIdentity, Depends(verify_firebase_identity)],
    identity_service: Annotated[IdentityService, Depends(get_identity_service)],
):
    """
    Synchronize a verified Firebase identity with MongoDB users.
    Provisions a first-login student account atomically, preserves existing
    roles/status/profile fields, and fails closed on conflicts or suspensions.
    """
    try:
        doc, created = await identity_service.provision_first_login_user(identity)
        validated_user = identity_service.validate_user_record(doc)
    except IdentityValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except IdentitySuspendedError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is suspended or disabled.",
        ) from exc
    except IdentityInvalidRoleError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User role is missing or invalid.",
        ) from exc
    except LegacyLinkingRequiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": exc.code,
                "message": "An existing account with this email requires legacy account linking.",
            },
        ) from exc
    except IdentityConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": exc.code,
                "message": "Account identity conflict; manual reconciliation required.",
            },
        ) from exc
    except DatabaseError as exc:
        logger.error("Auth sync DB failure: %s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Identity database is unavailable.",
        ) from exc

    return AuthSyncResponse(
        created=created,
        user=SafeUserProfile.from_user(validated_user),
    )


@router.get("/api/me", response_model=SafeUserProfile)
async def get_my_profile(
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
):
    """Return safe profile details for the authenticated MongoDB-backed user."""
    return SafeUserProfile.from_user(current_user)


@router.put("/api/me/onboarding", response_model=OnboardingUpdateResponse)
async def save_academic_onboarding(
    payload: AcademicOnboardingRequest,
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
    identity_service: Annotated[IdentityService, Depends(get_identity_service)],
):
    """Persist validated B.Pharm beta academic onboarding and backend-assigned curriculum."""
    try:
        updated_user = await identity_service.complete_academic_onboarding(
            current_user.firebase_uid,
            full_name=payload.full_name,
            semester=payload.semester,
            university=payload.university,
            college=payload.college,
            learning_goal=payload.learning_goal,
            admission_academic_year=payload.admission_academic_year,
        )
    except IdentityValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except (IdentityNotFoundError, IdentitySuspendedError, IdentityInvalidRoleError) as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from exc
    except (IdentityConflictError, CurriculumConflictError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": getattr(exc, "code", "CURRICULUM_CONFLICT"),
                "message": str(exc),
            },
        ) from exc
    except DatabaseError as exc:
        logger.error("Onboarding persistence DB failure: %s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Identity database is unavailable.",
        ) from exc

    return OnboardingUpdateResponse(user=SafeUserProfile.from_user(updated_user))


@router.put("/api/me/admission-year", response_model=OnboardingUpdateResponse)
async def save_admission_academic_year(
    payload: AdmissionYearRequest,
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
    identity_service: Annotated[IdentityService, Depends(get_identity_service)],
):
    """
    Capture admission academic year for an existing student profile and assign the
    authoritative curriculum track on the backend.
    """
    try:
        updated_user = await identity_service.assign_admission_year_curriculum(
            current_user.firebase_uid,
            admission_academic_year=payload.admission_academic_year,
        )
    except IdentityValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except (IdentityNotFoundError, IdentitySuspendedError, IdentityInvalidRoleError) as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from exc
    except (IdentityConflictError, CurriculumConflictError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": getattr(exc, "code", "CURRICULUM_CONFLICT"),
                "message": str(exc),
            },
        ) from exc
    except DatabaseError as exc:
        logger.error("Admission year DB failure: %s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Identity database is unavailable.",
        ) from exc

    return OnboardingUpdateResponse(user=SafeUserProfile.from_user(updated_user))


@router.post("/api/auth/link-legacy", response_model=LegacyLinkResponse)
async def link_legacy_account_endpoint(
    payload: VerificationTokenRequest,
    identity: Annotated[FirebaseIdentity, Depends(verify_firebase_identity)],
    identity_service: Annotated[IdentityService, Depends(get_identity_service)],
):
    """
    Attach an authenticated Firebase identity to an unlinked active MongoDB legacy user
    using an atomic single-use OTP verification token.
    """
    claims = _decode_otp_token_or_401(payload.verification_token)
    try:
        linked_user = await identity_service.link_legacy_account(
            firebase_identity=identity,
            jti=claims.jti,
            purpose=claims.purpose,
            token_email=claims.email,
            expires_at=claims.expires_at,
        )
    except EmailOwnershipMismatchError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": exc.code,
                "message": str(exc),
            },
        ) from exc
    except IdentityValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except LegacyAccountNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": exc.code,
                "message": str(exc),
            },
        ) from exc
    except IdentitySuspendedError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "ACCOUNT_SUSPENDED",
                "message": str(exc),
            },
        ) from exc
    except IdentityInvalidRoleError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "MANUAL_RECONCILIATION_REQUIRED",
                "message": str(exc),
            },
        ) from exc
    except OTPVerificationTokenAlreadyUsedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": exc.code,
                "message": str(exc),
            },
        ) from exc
    except IdentityConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": exc.code,
                "message": str(exc),
            },
        ) from exc
    except DatabaseError as exc:
        logger.error("Legacy account link DB failure: %s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Identity database is unavailable.",
        ) from exc

    # MongoDB link + token consumption are already persisted; update Firebase verification last.
    await _update_firebase_email_verified_or_502(
        linked_user.firebase_uid,
        already_linked=True,
    )
    return LegacyLinkResponse(
        linked=True,
        user=SafeUserProfile.from_user(linked_user),
    )


@router.post("/api/auth/verify-email", response_model=EmailVerificationBridgeResponse)
async def verify_authenticated_email_endpoint(
    payload: VerificationTokenRequest,
    identity: Annotated[FirebaseIdentity, Depends(verify_firebase_identity)],
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
    identity_service: Annotated[IdentityService, Depends(get_identity_service)],
):
    """
    Consume a single-use OTP verification token bound to the authenticated Firebase email
    and mark email_verified=True in Firebase Authentication via Firebase Admin.
    """
    if identity.uid != current_user.firebase_uid:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "IDENTITY_CONFLICT",
                "message": "Authenticated identity conflict.",
            },
        )

    claims = _decode_otp_token_or_401(payload.verification_token)
    try:
        await identity_service.consume_email_verification_token(
            jti=claims.jti,
            purpose=claims.purpose,
            token_email=claims.email,
            expires_at=claims.expires_at,
            firebase_identity=identity,
        )
    except EmailOwnershipMismatchError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": exc.code,
                "message": str(exc),
            },
        ) from exc
    except IdentityValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except OTPVerificationTokenAlreadyUsedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": exc.code,
                "message": str(exc),
            },
        ) from exc
    except DatabaseError as exc:
        logger.error("Email verification token consume DB failure: %s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Identity database is unavailable.",
        ) from exc

    # Token jti is now consumed before external Firebase Admin call.
    await _update_firebase_email_verified_or_502(
        current_user.firebase_uid,
        already_linked=False,
    )

    try:
        updated_user = await identity_service.mark_email_verified_metadata(
            current_user.firebase_uid
        )
    except DatabaseError as exc:
        logger.warning(
            "Informational MongoDB email_verified metadata update failed: %s",
            type(exc).__name__,
        )
        updated_user = current_user.model_copy(update={"email_verified": True})

    return EmailVerificationBridgeResponse(
        verified=True,
        user=SafeUserProfile.from_user(updated_user),
    )
