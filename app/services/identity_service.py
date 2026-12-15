"""MongoDB identity repository/service (sole authorization authority for UV EdTech)."""

from datetime import datetime, timedelta, timezone
import logging
import re
from typing import Any

from pydantic import BaseModel, Field
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase

from app.core.database import DatabaseDuplicateKeyError
from app.services.curriculum_service import (
    VALID_CURRICULUM_IDS,
    CurriculumService,
    parse_admission_academic_year,
)
from app.services.db_service import MongoCollectionService

logger = logging.getLogger("uv_edtech.identity")

VALID_ROLES = frozenset({"student", "moderator", "admin"})
ACTIVE_STATUS = "active"
ALLOWED_BETA_SEMESTERS = frozenset({1, 2, 3, 4})
ALLOWED_LEARNING_GOALS = frozenset({"exam", "skills", "career", "revision"})
_PLACEHOLDER_NAMES = frozenset(
    {
        "n/a",
        "na",
        "none",
        "null",
        "nil",
        "undefined",
        "test",
        "testing",
        "user",
        "student",
        "learner",
        "unknown",
        "anonymous",
        "placeholder",
        "your name",
        "full name",
        "sample",
        "demo",
        "asdf",
        "qwerty",
    }
)
_EMAIL_FORMAT_RE = re.compile(r"^[^@\s]+@(?:[^@\s.]+\.)+[^@\s.]+$")


class IdentityError(Exception):
    """Base error for identity resolution and provisioning."""


class IdentityValidationError(IdentityError):
    """Raised when required identity attributes (UID/email) are missing or invalid."""


class IdentityNotFoundError(IdentityError):
    """Raised when no MongoDB user exists for a verified Firebase UID."""


class IdentitySuspendedError(IdentityError):
    """Raised when a user's MongoDB account status is not active."""


class IdentityInvalidRoleError(IdentityError):
    """Raised when a user's MongoDB role is missing or unrecognized (fail closed)."""


class IdentityConflictError(IdentityError):
    """Raised on duplicate Firebase UID or email conflict without automatic merging."""

    code: str = "IDENTITY_CONFLICT"


class LegacyLinkingRequiredError(IdentityConflictError):
    """Raised when an unlinked legacy MongoDB record already owns the email."""

    code: str = "LEGACY_LINKING_REQUIRED"


class OTPVerificationTokenAlreadyUsedError(IdentityError):
    """Raised when an OTP verification token jti has already been consumed."""

    code: str = "OTP_TOKEN_ALREADY_USED"


class LegacyAccountNotFoundError(IdentityError):
    """Raised when no matching unlinked legacy user exists for linking."""

    code: str = "LEGACY_ACCOUNT_NOT_FOUND"


class EmailOwnershipMismatchError(IdentityError):
    """Raised when OTP JWT email does not match the authenticated Firebase email."""

    code: str = "EMAIL_OWNERSHIP_MISMATCH"


class FirebaseIdentity(BaseModel):
    """Verified Firebase identity attributes (custom role claims intentionally excluded)."""

    uid: str = Field(min_length=1)
    email: str | None = None
    email_verified: bool = False
    display_name: str | None = None
    photo_url: str | None = None


class AuthenticatedUser(BaseModel):
    """Canonical MongoDB-backed user identity and authorization context."""

    id: str
    firebase_uid: str
    email: str | None = None
    display_name: str | None = None
    photo_url: str | None = None
    role: str
    status: str
    email_verified: bool = False
    full_name: str | None = None
    semester: int | None = None
    university: str | None = None
    college: str | None = None
    learning_goal: str | None = None
    admission_academic_year: str | None = None
    assigned_curriculum: str | None = None
    curriculum_assignment_source: str | None = None
    curriculum_assigned_at: datetime | None = None
    curriculum_override_id: str | None = None
    onboarding_completed: bool = False
    onboarding_completed_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class SafeUserProfile(BaseModel):
    """Safe public/self profile returned by /api/me endpoints (never exposes internal secrets)."""

    id: str
    firebase_uid: str
    email: str | None = None
    display_name: str | None = None
    photo_url: str | None = None
    role: str
    status: str
    email_verified: bool = False
    full_name: str | None = None
    semester: int | None = None
    university: str | None = None
    college: str | None = None
    learning_goal: str | None = None
    admission_academic_year: str | None = None
    assigned_curriculum: str | None = None
    curriculum_assignment_source: str | None = None
    curriculum_assigned_at: datetime | None = None
    curriculum_override_id: str | None = None
    onboarding_completed: bool = False
    onboarding_completed_at: datetime | None = None
    created_at: datetime | None = None

    @classmethod
    def from_user(cls, user: AuthenticatedUser) -> "SafeUserProfile":
        return cls(
            id=user.id,
            firebase_uid=user.firebase_uid,
            email=user.email,
            display_name=user.display_name,
            photo_url=user.photo_url,
            role=user.role,
            status=user.status,
            email_verified=user.email_verified,
            full_name=user.full_name,
            semester=user.semester,
            university=user.university,
            college=user.college,
            learning_goal=user.learning_goal,
            admission_academic_year=user.admission_academic_year,
            assigned_curriculum=user.assigned_curriculum,
            curriculum_assignment_source=user.curriculum_assignment_source,
            curriculum_assigned_at=user.curriculum_assigned_at,
            curriculum_override_id=user.curriculum_override_id,
            onboarding_completed=user.onboarding_completed,
            onboarding_completed_at=user.onboarding_completed_at,
            created_at=user.created_at,
        )


def normalize_and_validate_full_name(value: Any) -> str:
    """Normalize whitespace and enforce strict academic full-name rules."""
    if not isinstance(value, str):
        raise ValueError("Full name must be a string.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError("Full name contains invalid characters.")
    collapsed = " ".join(value.split())
    if len(collapsed) < 2 or len(collapsed) > 100:
        raise ValueError("Full name must be between 2 and 100 characters.")
    if collapsed.lower() in _PLACEHOLDER_NAMES:
        raise ValueError("Please enter your real full name.")
    alpha_count = sum(1 for ch in collapsed if ch.isalpha())
    if alpha_count < 2:
        raise ValueError("Full name must contain alphabetic characters.")
    return collapsed


def normalize_optional_institution(value: Any, field_label: str) -> str | None:
    """Normalize optional university/college input; return None if blank."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_label} must be a string.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{field_label} contains invalid characters.")
    collapsed = " ".join(value.split())
    if not collapsed:
        return None
    if len(collapsed) < 2 or len(collapsed) > 150:
        raise ValueError(f"{field_label} must be between 2 and 150 characters.")
    if not any(ch.isalnum() for ch in collapsed):
        raise ValueError(f"{field_label} must contain letters or numbers.")
    return collapsed


def validate_beta_semester(value: Any) -> int:
    """Validate strict integer semester in B.Pharm beta range (1-4)."""
    if type(value) is not int or value not in ALLOWED_BETA_SEMESTERS:
        raise ValueError("Semester must be an integer between 1 and 4.")
    return value


def validate_learning_goal(value: Any) -> str:
    """Validate learning goal against the strict onboarding allowlist."""
    if not isinstance(value, str) or value not in ALLOWED_LEARNING_GOALS:
        raise ValueError(
            "Learning goal must be one of: exam, skills, career, revision."
        )
    return value


def _try_parse_full_name(value: Any) -> str | None:
    try:
        return normalize_and_validate_full_name(value)
    except ValueError:
        return None


def _try_parse_institution(value: Any, label: str) -> str | None:
    try:
        return normalize_optional_institution(value, label)
    except ValueError:
        return None


def has_complete_academic_profile(user: AuthenticatedUser) -> bool:
    """Verify all required B.Pharm beta onboarding invariants on an AuthenticatedUser."""
    if user.onboarding_completed is not True:
        return False
    if _try_parse_full_name(user.full_name) is None:
        return False
    if type(user.semester) is not int or user.semester not in ALLOWED_BETA_SEMESTERS:
        return False
    if (
        _try_parse_institution(user.university, "University") is None
        and _try_parse_institution(user.college, "College") is None
    ):
        return False
    if not isinstance(user.learning_goal, str) or user.learning_goal not in ALLOWED_LEARNING_GOALS:
        return False
    return True


def normalize_email(email: str | None) -> str | None:
    """Normalize an email address consistently via strip().lower()."""
    if not isinstance(email, str):
        return None
    normalized = email.strip().lower()
    return normalized or None


def _require_valid_stored_email(existing_doc: dict[str, Any], expected_email: str) -> None:
    """
    Fail closed if an existing UID record has missing, null, empty, invalid,
    or mismatched email. Never backfills or repairs existing records.
    """
    raw_email = existing_doc.get("email")
    if not isinstance(raw_email, str):
        raise IdentityConflictError(
            "Existing UID record has missing or non-string email; manual reconciliation required."
        )
    normalized = raw_email.strip().lower()
    if not normalized or not _EMAIL_FORMAT_RE.fullmatch(normalized):
        raise IdentityConflictError(
            "Existing UID record has empty or invalid email; manual reconciliation required."
        )
    if normalized != expected_email:
        raise IdentityConflictError(
            "Firebase UID is already linked to a different email address."
        )


class IdentityService:
    """Manages Firebase-to-MongoDB user resolution and explicit first-login provisioning."""

    def __init__(self, database: AsyncDatabase | None = None) -> None:
        self._database = database
        self._users = MongoCollectionService("users", database=database)
        self._otp_tokens = MongoCollectionService(
            "otp_verification_tokens", database=database
        )

    async def find_by_firebase_uid(self, firebase_uid: str) -> dict[str, Any] | None:
        uid = firebase_uid.strip()
        if not uid:
            raise IdentityValidationError("Firebase UID is required.")
        return await self._users.find_one({"firebase_uid": uid})

    async def find_by_email(self, email: str) -> dict[str, Any] | None:
        normalized = normalize_email(email)
        if not normalized:
            raise IdentityValidationError("Email is required.")
        return await self._users.find_one({"email": normalized})

    async def provision_first_login_user(
        self, identity: FirebaseIdentity
    ) -> tuple[dict[str, Any], bool]:
        """
        Explicitly provision a first-login user record using atomic $setOnInsert upsert.

        - Preserves all established fields on existing users (never overwrites role,
          status, email, or profile fields).
        - Does not backfill missing roles on existing corrupted/legacy documents.
        - Rejects duplicate UID/email conflicts without automatic account merging.
        Returns (user_document, created).
        """
        uid = identity.uid.strip()
        if not uid:
            raise IdentityValidationError("Firebase UID is required for provisioning.")

        normalized_email = normalize_email(identity.email)
        if not normalized_email:
            raise IdentityValidationError("A valid email is required for provisioning.")

        # Check existing UID first so existing records are preserved without blind conflict.
        existing_by_uid = await self.find_by_firebase_uid(uid)
        if existing_by_uid is not None:
            _require_valid_stored_email(existing_by_uid, normalized_email)
            return existing_by_uid, False

        # Check if another UID or an unlinked legacy record already owns this normalized email.
        existing_by_email = await self.find_by_email(normalized_email)
        if existing_by_email is not None:
            existing_uid = existing_by_email.get("firebase_uid")
            if not isinstance(existing_uid, str) or not existing_uid.strip():
                raise LegacyLinkingRequiredError(
                    "An existing account with this email requires legacy account linking."
                )
            raise IdentityConflictError(
                "An account with this email already exists under a different identity."
            )

        now = datetime.now(timezone.utc)
        insert_doc: dict[str, Any] = {
            "firebase_uid": uid,
            "email": normalized_email,
            "email_verified": identity.email_verified is True,
            "display_name": (identity.display_name or "").strip() or None,
            "photo_url": (identity.photo_url or "").strip() or None,
            "role": "student",
            "status": ACTIVE_STATUS,
            "full_name": None,
            "semester": None,
            "university": None,
            "college": None,
            "learning_goal": None,
            "admission_academic_year": None,
            "assigned_curriculum": None,
            "curriculum_assignment_source": None,
            "curriculum_assigned_at": None,
            "curriculum_override_id": None,
            "onboarding_completed": False,
            "onboarding_completed_at": None,
            "created_at": now,
            "updated_at": now,
        }

        try:
            upsert_res = await self._users.update_one_result(
                {"firebase_uid": uid},
                {"$setOnInsert": insert_doc},
                upsert=True,
            )
            created = upsert_res.upserted_id is not None
            doc = await self.find_by_firebase_uid(uid)
            if doc is None:
                raise IdentityError("Failed to provision user record.")
            _require_valid_stored_email(doc, normalized_email)
            return doc, created
        except DatabaseDuplicateKeyError as exc:
            # Handle concurrent first login race vs email ownership conflict.
            raced_by_uid = await self.find_by_firebase_uid(uid)
            if raced_by_uid is not None:
                _require_valid_stored_email(raced_by_uid, normalized_email)
                return raced_by_uid, False

            raced_by_email = await self.find_by_email(normalized_email)
            if raced_by_email is not None:
                raced_uid = raced_by_email.get("firebase_uid")
                if not isinstance(raced_uid, str) or not raced_uid.strip():
                    raise LegacyLinkingRequiredError(
                        "An existing account with this email requires legacy account linking."
                    ) from exc

            raise IdentityConflictError(
                "Duplicate identity conflict detected during provisioning."
            ) from exc

    def validate_role_and_status(self, doc: dict[str, Any]) -> tuple[str, str]:
        """Validate status == active and role in VALID_ROLES without requiring firebase_uid."""
        status_value = str(doc.get("status", "")).strip().lower()
        if status_value != ACTIVE_STATUS:
            raise IdentitySuspendedError("User account is suspended or disabled.")

        role_raw = doc.get("role")
        if not isinstance(role_raw, str):
            raise IdentityInvalidRoleError(
                "User role is missing; manual reconciliation required."
            )
        role_value = role_raw.strip().lower()
        if role_value not in VALID_ROLES:
            raise IdentityInvalidRoleError(
                "User role is invalid; manual reconciliation required."
            )
        return status_value, role_value

    def validate_user_record(self, doc: dict[str, Any]) -> AuthenticatedUser:
        """
        Validate a MongoDB user document and fail closed on suspended/disabled status
        or missing/invalid roles.
        """
        status_value, role_value = self.validate_role_and_status(doc)

        doc_id = str(doc.get("_id") or doc.get("id") or doc["firebase_uid"])
        parsed_full_name = _try_parse_full_name(doc.get("full_name"))
        raw_semester = doc.get("semester")
        parsed_semester = (
            raw_semester
            if type(raw_semester) is int and raw_semester in ALLOWED_BETA_SEMESTERS
            else None
        )
        parsed_university = _try_parse_institution(doc.get("university"), "University")
        parsed_college = _try_parse_institution(doc.get("college"), "College")
        raw_goal = doc.get("learning_goal")
        parsed_goal = (
            raw_goal
            if isinstance(raw_goal, str) and raw_goal in ALLOWED_LEARNING_GOALS
            else None
        )
        raw_completed_at = doc.get("onboarding_completed_at")
        parsed_completed_at = (
            raw_completed_at if isinstance(raw_completed_at, datetime) else None
        )
        raw_ay = doc.get("admission_academic_year")
        parsed_ay: str | None = None
        if isinstance(raw_ay, str) and raw_ay.strip():
            try:
                parsed_ay, _ = parse_admission_academic_year(raw_ay)
            except ValueError:
                parsed_ay = None

        raw_curriculum = doc.get("assigned_curriculum")
        parsed_curriculum = (
            raw_curriculum
            if isinstance(raw_curriculum, str) and raw_curriculum in VALID_CURRICULUM_IDS
            else None
        )
        # Never expose an assigned curriculum when admission_academic_year is absent.
        if parsed_ay is None:
            parsed_curriculum = None

        raw_source = doc.get("curriculum_assignment_source")
        parsed_source = (
            raw_source
            if parsed_curriculum is not None
            and isinstance(raw_source, str)
            and raw_source in {"official_ay_cutoff", "institution_override"}
            else None
        )
        raw_assigned_at = doc.get("curriculum_assigned_at")
        parsed_assigned_at = (
            raw_assigned_at
            if parsed_curriculum is not None and isinstance(raw_assigned_at, datetime)
            else None
        )
        raw_override_id = doc.get("curriculum_override_id")
        parsed_override_id = (
            str(raw_override_id)
            if parsed_curriculum is not None and raw_override_id
            else None
        )

        invariants_satisfied = (
            doc.get("onboarding_completed") is True
            and parsed_full_name is not None
            and parsed_semester is not None
            and (parsed_university is not None or parsed_college is not None)
            and parsed_goal is not None
        )

        return AuthenticatedUser(
            id=doc_id,
            firebase_uid=str(doc["firebase_uid"]),
            email=normalize_email(doc.get("email")),
            display_name=doc.get("display_name"),
            photo_url=doc.get("photo_url"),
            role=role_value,
            status=status_value,
            email_verified=doc.get("email_verified") is True,
            full_name=parsed_full_name,
            semester=parsed_semester,
            university=parsed_university,
            college=parsed_college,
            learning_goal=parsed_goal,
            admission_academic_year=parsed_ay,
            assigned_curriculum=parsed_curriculum,
            curriculum_assignment_source=parsed_source,
            curriculum_assigned_at=parsed_assigned_at,
            curriculum_override_id=parsed_override_id,
            onboarding_completed=invariants_satisfied,
            onboarding_completed_at=parsed_completed_at if invariants_satisfied else None,
            created_at=doc.get("created_at"),
            updated_at=doc.get("updated_at"),
        )

    async def complete_academic_onboarding(
        self,
        firebase_uid: str,
        *,
        full_name: str,
        semester: int,
        university: str | None,
        college: str | None,
        learning_goal: str,
        admission_academic_year: str,
    ) -> AuthenticatedUser:
        """
        Atomically persist validated academic onboarding fields and backend-determined
        curriculum assignment for an active MongoDB user.
        Preserves role, status, email, identity fields, created_at, and initial
        onboarding_completed_at timestamp.
        """
        uid = firebase_uid.strip()
        if not uid:
            raise IdentityValidationError("Firebase UID is required.")

        existing_doc = await self.find_by_firebase_uid(uid)
        if existing_doc is None:
            raise IdentityNotFoundError("User account is not provisioned in MongoDB.")
        # Fail closed on suspended/disabled accounts or missing/invalid roles before writing.
        self.validate_user_record(existing_doc)

        validated_name = normalize_and_validate_full_name(full_name)
        validated_semester = validate_beta_semester(semester)
        validated_university = normalize_optional_institution(university, "University")
        validated_college = normalize_optional_institution(college, "College")
        if validated_university is None and validated_college is None:
            raise IdentityValidationError(
                "At least one of university or college must be provided."
            )
        validated_goal = validate_learning_goal(learning_goal)
        try:
            canonical_ay, _ = parse_admission_academic_year(admission_academic_year)
        except ValueError as exc:
            raise IdentityValidationError(str(exc)) from exc

        curriculum_svc = CurriculumService(database=self._database)
        assignment = await curriculum_svc.resolve_assignment(
            admission_academic_year=canonical_ay,
            university=validated_university,
            college=validated_college,
        )

        now = datetime.now(timezone.utc)
        update_fields: dict[str, Any] = {
            "full_name": validated_name,
            "semester": validated_semester,
            "university": validated_university,
            "college": validated_college,
            "learning_goal": validated_goal,
            "admission_academic_year": assignment.admission_academic_year,
            "assigned_curriculum": assignment.assigned_curriculum,
            "curriculum_assignment_source": assignment.assignment_source,
            "curriculum_assigned_at": assignment.assigned_at,
            "curriculum_override_id": assignment.override_id,
            "onboarding_completed": True,
            "updated_at": now,
        }
        if not isinstance(existing_doc.get("onboarding_completed_at"), datetime):
            update_fields["onboarding_completed_at"] = now

        updated_doc = await self._users.find_one_and_update(
            {"firebase_uid": uid, "status": ACTIVE_STATUS},
            {"$set": update_fields},
            return_document=ReturnDocument.AFTER,
        )
        if updated_doc is None:
            raise IdentityNotFoundError(
                "Active MongoDB user record could not be updated."
            )
        return self.validate_user_record(updated_doc)

    async def assign_admission_year_curriculum(
        self,
        firebase_uid: str,
        *,
        admission_academic_year: str,
    ) -> AuthenticatedUser:
        """
        Capture admission_academic_year for an existing student profile and assign
        the authoritative curriculum track on the backend using their stored institution.
        """
        uid = firebase_uid.strip()
        if not uid:
            raise IdentityValidationError("Firebase UID is required.")

        existing_doc = await self.find_by_firebase_uid(uid)
        if existing_doc is None:
            raise IdentityNotFoundError("User account is not provisioned in MongoDB.")
        validated_user = self.validate_user_record(existing_doc)

        try:
            canonical_ay, _ = parse_admission_academic_year(admission_academic_year)
        except ValueError as exc:
            raise IdentityValidationError(str(exc)) from exc

        curriculum_svc = CurriculumService(database=self._database)
        assignment = await curriculum_svc.resolve_assignment(
            admission_academic_year=canonical_ay,
            university=validated_user.university,
            college=validated_user.college,
        )

        now = datetime.now(timezone.utc)
        updated_doc = await self._users.find_one_and_update(
            {"firebase_uid": uid, "status": ACTIVE_STATUS},
            {
                "$set": {
                    "admission_academic_year": assignment.admission_academic_year,
                    "assigned_curriculum": assignment.assigned_curriculum,
                    "curriculum_assignment_source": assignment.assignment_source,
                    "curriculum_assigned_at": assignment.assigned_at,
                    "curriculum_override_id": assignment.override_id,
                    "updated_at": now,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if updated_doc is None:
            raise IdentityNotFoundError(
                "Active MongoDB user record could not be updated."
            )
        return self.validate_user_record(updated_doc)

    async def consume_email_verification_token(
        self,
        *,
        jti: str,
        purpose: str,
        token_email: str,
        expires_at: datetime,
        firebase_identity: FirebaseIdentity,
    ) -> None:
        """
        Atomically consume a single-use OTP verification token in MongoDB
        (`otp_verification_tokens` unique `jti` index) bound to the authenticated Firebase email.
        Must execute before any external Firebase Admin update.
        """
        uid = firebase_identity.uid.strip()
        if not uid:
            raise IdentityValidationError("Authenticated Firebase UID is required.")

        firebase_email = normalize_email(firebase_identity.email)
        if not firebase_email:
            raise IdentityValidationError(
                "Authenticated Firebase account must include a valid email."
            )

        normalized_token_email = normalize_email(token_email)
        if not normalized_token_email or normalized_token_email != firebase_email:
            raise EmailOwnershipMismatchError(
                "Verification token email does not match the authenticated Firebase account."
            )

        clean_jti = jti.strip()
        if not clean_jti:
            raise IdentityValidationError("Verification token jti is required.")

        now = datetime.now(timezone.utc)
        exp_utc = (
            expires_at.replace(tzinfo=timezone.utc)
            if expires_at.tzinfo is None
            else expires_at.astimezone(timezone.utc)
        )
        tombstone = {
            "jti": clean_jti,
            "purpose": purpose,
            "email": normalized_token_email,
            "firebase_uid": uid,
            "consumed_at": now,
            "expires_at": exp_utc + timedelta(seconds=60),
        }
        try:
            await self._otp_tokens.insert_one(tombstone)
        except DatabaseDuplicateKeyError as exc:
            raise OTPVerificationTokenAlreadyUsedError(
                "This verification code has already been used. Please request a new code."
            ) from exc

    async def link_legacy_account(
        self,
        *,
        firebase_identity: FirebaseIdentity,
        jti: str,
        purpose: str,
        token_email: str,
        expires_at: datetime,
    ) -> AuthenticatedUser:
        """
        Safely link an unlinked active MongoDB legacy user to an authenticated Firebase UID
        using single-use OTP ownership proof. Preserves all existing roles, status,
        academic profile, onboarding state, and creation timestamps.
        """
        uid = firebase_identity.uid.strip()
        if not uid:
            raise IdentityValidationError("Authenticated Firebase UID is required.")

        normalized_email = normalize_email(firebase_identity.email)
        if not normalized_email:
            raise IdentityValidationError(
                "Authenticated Firebase account must include a valid email."
            )

        normalized_token_email = normalize_email(token_email)
        if not normalized_token_email or normalized_token_email != normalized_email:
            raise EmailOwnershipMismatchError(
                "Verification token email does not match the authenticated Firebase account."
            )

        existing_by_uid = await self.find_by_firebase_uid(uid)
        if existing_by_uid is not None:
            raise IdentityConflictError(
                "Authenticated Firebase identity is already linked to an account."
            )

        matches = await self._users.find_many({"email": normalized_email}, limit=2)
        if not matches:
            raise LegacyAccountNotFoundError(
                "No unlinked legacy account exists for this email address."
            )
        if len(matches) > 1:
            raise IdentityConflictError(
                "Multiple accounts share this email; manual reconciliation required."
            )

        candidate = matches[0]
        candidate_uid = candidate.get("firebase_uid")
        if isinstance(candidate_uid, str) and candidate_uid.strip():
            raise IdentityConflictError(
                "An account with this email is already linked to a different Firebase identity."
            )

        # Validate active status and existing role before consuming token or writing.
        self.validate_role_and_status(candidate)

        candidate_id = candidate.get("_id")
        if candidate_id is None:
            raise IdentityConflictError(
                "Legacy user record lacks an internal identifier; manual reconciliation required."
            )

        # Consume single-use token atomically BEFORE modifying the user record or Firebase.
        await self.consume_email_verification_token(
            jti=jti,
            purpose=purpose,
            token_email=normalized_token_email,
            expires_at=expires_at,
            firebase_identity=firebase_identity,
        )

        unlinked_clauses: list[dict[str, Any]] = [
            {"firebase_uid": None},
            {"firebase_uid": {"$exists": False}},
            {"firebase_uid": ""},
        ]
        if (
            isinstance(candidate_uid, str)
            and not candidate_uid.strip()
            and candidate_uid != ""
        ):
            unlinked_clauses.append({"firebase_uid": candidate_uid})

        now = datetime.now(timezone.utc)
        try:
            updated_doc = await self._users.find_one_and_update(
                {
                    "_id": candidate_id,
                    "email": normalized_email,
                    "status": ACTIVE_STATUS,
                    "$or": unlinked_clauses,
                },
                {
                    "$set": {
                        "firebase_uid": uid,
                        "email_verified": True,
                        "updated_at": now,
                    }
                },
                return_document=ReturnDocument.AFTER,
            )
        except DatabaseDuplicateKeyError as exc:
            raise IdentityConflictError(
                "Concurrent identity conflict while linking legacy account."
            ) from exc

        if updated_doc is None:
            raise IdentityConflictError(
                "Legacy account could not be linked due to a concurrent update."
            )
        return self.validate_user_record(updated_doc)

    async def mark_email_verified_metadata(
        self, firebase_uid: str
    ) -> AuthenticatedUser:
        """
        Update informational email_verified metadata on an active linked MongoDB user
        after Firebase Admin confirms email verification.
        """
        uid = firebase_uid.strip()
        if not uid:
            raise IdentityValidationError("Firebase UID is required.")
        now = datetime.now(timezone.utc)
        updated_doc = await self._users.find_one_and_update(
            {"firebase_uid": uid, "status": ACTIVE_STATUS},
            {"$set": {"email_verified": True, "updated_at": now}},
            return_document=ReturnDocument.AFTER,
        )
        if updated_doc is None:
            raise IdentityNotFoundError("User account is not provisioned in MongoDB.")
        return self.validate_user_record(updated_doc)

    async def resolve_authenticated_user(
        self, identity: FirebaseIdentity
    ) -> AuthenticatedUser:
        """
        Resolve an existing MongoDB user from a verified Firebase identity and fail closed
        on missing records, suspended/disabled status, or missing/invalid roles.
        """
        doc = await self.find_by_firebase_uid(identity.uid)
        if doc is None:
            raise IdentityNotFoundError("User account is not provisioned in MongoDB.")
        return self.validate_user_record(doc)
