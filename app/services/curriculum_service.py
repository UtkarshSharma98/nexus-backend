"""Versioned B.Pharm dual-curriculum architecture, assignment engine, and institution overrides."""

from datetime import datetime, timezone
import logging
import re
from typing import Any, Literal
import uuid

from pydantic import BaseModel, Field
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase

from app.services.db_service import MongoCollectionService

logger = logging.getLogger("uv_edtech.curriculum")

CurriculumTrackId = Literal["bpharm_2016_17", "bpharm_2026_nep2020"]
AssignmentSource = Literal["official_ay_cutoff", "institution_override"]
ReviewStatus = Literal[
    "pending_content_ingestion",
    "draft",
    "in_review",
    "approved",
    "published",
]

LEGACY_CURRICULUM_ID: CurriculumTrackId = "bpharm_2016_17"
NEP2020_CURRICULUM_ID: CurriculumTrackId = "bpharm_2026_nep2020"
VALID_CURRICULUM_IDS = frozenset({LEGACY_CURRICULUM_ID, NEP2020_CURRICULUM_ID})
PUBLISHED_REVIEW_STATUSES = frozenset({"approved", "published"})

# Official PCI academic-year cutoff:
# Admissions up to AY 2025-26 (start_year <= 2025) -> bpharm_2016_17
# Admissions from AY 2026-27 onward (start_year >= 2026) -> bpharm_2026_nep2020
LEGACY_MAX_START_YEAR = 2025
NEP2020_MIN_START_YEAR = 2026
MIN_SUPPORTED_ADMISSION_YEAR = 2015
MAX_SUPPORTED_ADMISSION_YEAR = 2035

_AY_RE = re.compile(r"^(?:AY\s*)?(\d{4})\s*[-–—]\s*(\d{2}|\d{4})$", re.IGNORECASE)


class CurriculumError(Exception):
    """Base error for curriculum assignment and override operations."""


class CurriculumValidationError(CurriculumError):
    """Raised on invalid admission year or override metadata."""


class CurriculumOverrideNotFoundError(CurriculumError):
    """Raised when a requested institution override does not exist."""


class CurriculumConflictError(CurriculumError):
    """Raised when conflicting active institution overrides exist."""


class CurriculumTrackMetadata(BaseModel):
    """Versioned curriculum track metadata separated from content revision status."""

    curriculum_id: CurriculumTrackId
    title: str
    short_label: str
    source: str
    provenance: str
    academic_year_applicability: str
    content_version: str
    review_status: ReviewStatus
    reviewer: str | None = None
    approved_by: str | None = None
    last_reviewed_at: datetime | None = None


CURRICULUM_TRACK_REGISTRY: dict[CurriculumTrackId, CurriculumTrackMetadata] = {
    LEGACY_CURRICULUM_ID: CurriculumTrackMetadata(
        curriculum_id=LEGACY_CURRICULUM_ID,
        title="B.Pharm — Legacy PCI Curriculum (2016–17)",
        short_label="PCI 2016–17",
        source="Pharmacy Council of India (PCI) Bachelor of Pharmacy Syllabus",
        provenance="Awaiting verified official PCI 2016–17 syllabus dataset",
        academic_year_applicability="Admissions up to AY 2025-26",
        content_version="1.0.0-schema",
        review_status="pending_content_ingestion",
        reviewer=None,
        approved_by=None,
        last_reviewed_at=None,
    ),
    NEP2020_CURRICULUM_ID: CurriculumTrackMetadata(
        curriculum_id=NEP2020_CURRICULUM_ID,
        title="B.Pharm — Revised PCI Curriculum (NEP 2020)",
        short_label="NEP 2020 (2026)",
        source="Pharmacy Council of India (PCI) NEP 2020 Revised B.Pharm Syllabus",
        provenance="Awaiting verified official PCI NEP 2020 syllabus dataset",
        academic_year_applicability="Admissions from AY 2026-27 onward",
        content_version="1.0.0-schema",
        review_status="pending_content_ingestion",
        reviewer=None,
        approved_by=None,
        last_reviewed_at=None,
    ),
}


class VersionedCurriculumNode(BaseModel):
    """Base schema ensuring content revision and review gate cannot bypass verification."""

    curriculum_id: CurriculumTrackId
    source: str
    provenance: str
    academic_year_applicability: str
    content_version: str = "1.0.0"
    review_status: ReviewStatus = "draft"
    reviewer: str | None = None
    approved_by: str | None = None
    last_reviewed_at: datetime | None = None


class InstitutionOverrideRecord(BaseModel):
    """Persisted institution-specific curriculum override rule."""

    override_id: str
    institution_name: str
    normalized_institution_name: str
    institution_type: Literal["university", "college", "any"] = "any"
    from_academic_year: str
    from_start_year: int
    to_academic_year: str
    to_start_year: int
    assigned_curriculum: CurriculumTrackId
    reason: str
    approval_reference: str
    active: bool = True
    created_by_uid: str
    created_by_role: str
    created_at: datetime
    updated_by_uid: str
    updated_by_role: str
    updated_at: datetime


class ResolvedCurriculumAssignment(BaseModel):
    """Authoritative backend result returned during academic profile persistence."""

    admission_academic_year: str
    admission_start_year: int
    assigned_curriculum: CurriculumTrackId
    assignment_source: AssignmentSource
    override_id: str | None = None
    assigned_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


def normalize_institution_key(name: str | None) -> str | None:
    """Normalize institution name consistently for deterministic override lookup."""
    if not isinstance(name, str):
        return None
    collapsed = " ".join(name.split()).lower()
    return collapsed or None


def parse_admission_academic_year(value: Any) -> tuple[str, int]:
    """
    Validate and normalize admission academic year into canonical 'YYYY-YY'
    (for example '2025-26' or '2026-27') plus integer start year.
    """
    if not isinstance(value, str):
        raise ValueError("Admission academic year must be a string (e.g. '2025-26').")
    cleaned = " ".join(value.split())
    match = _AY_RE.fullmatch(cleaned)
    if not match:
        raise ValueError(
            "Admission academic year must use YYYY-YY format (e.g. '2025-26')."
        )
    start_year = int(match.group(1))
    end_raw = match.group(2)
    if start_year < MIN_SUPPORTED_ADMISSION_YEAR or start_year > MAX_SUPPORTED_ADMISSION_YEAR:
        raise ValueError(
            f"Admission academic year must begin between {MIN_SUPPORTED_ADMISSION_YEAR} and {MAX_SUPPORTED_ADMISSION_YEAR}."
        )
    expected_full_end = start_year + 1
    expected_two_digit = expected_full_end % 100
    if len(end_raw) == 4:
        if int(end_raw) != expected_full_end:
            raise ValueError("Admission academic year end must be consecutive (YYYY-YY).")
    else:
        if int(end_raw) != expected_two_digit:
            raise ValueError("Admission academic year end must be consecutive (YYYY-YY).")

    canonical = f"{start_year}-{expected_two_digit:02d}"
    return canonical, start_year


def assign_default_curriculum_by_start_year(start_year: int) -> CurriculumTrackId:
    """Apply the official PCI cutoff strictly by admission academic year."""
    if start_year <= LEGACY_MAX_START_YEAR:
        return LEGACY_CURRICULUM_ID
    return NEP2020_CURRICULUM_ID


def is_content_verified_for_student(
    node: VersionedCurriculumNode,
    expected_curriculum_id: CurriculumTrackId,
) -> bool:
    """
    Fail closed: unreviewed content or content from a different curriculum track
    must never be published as verified academic material to a student.
    """
    if node.curriculum_id != expected_curriculum_id:
        return False
    if node.review_status not in PUBLISHED_REVIEW_STATUSES:
        return False
    if not (node.reviewer and node.reviewer.strip()) and not (
        node.approved_by and node.approved_by.strip()
    ):
        return False
    if node.last_reviewed_at is None:
        return False
    return True


def get_track_metadata(curriculum_id: str | None) -> CurriculumTrackMetadata | None:
    if curriculum_id not in VALID_CURRICULUM_IDS:
        return None
    return CURRICULUM_TRACK_REGISTRY[curriculum_id]  # type: ignore[index]


class CurriculumService:
    """Manages curriculum assignment resolution and admin-only institution overrides."""

    def __init__(self, database: AsyncDatabase | None = None) -> None:
        self._overrides = MongoCollectionService(
            "curriculum_overrides", database=database
        )
        self._audits = MongoCollectionService(
            "curriculum_override_audits", database=database
        )

    async def resolve_assignment(
        self,
        *,
        admission_academic_year: str,
        university: str | None,
        college: str | None,
    ) -> ResolvedCurriculumAssignment:
        """
        Resolve authoritative curriculum track for a student using active
        institution overrides first, falling back to the official AY 2025-26 cutoff.
        """
        canonical_ay, start_year = parse_admission_academic_year(
            admission_academic_year
        )
        uni_key = normalize_institution_key(university)
        col_key = normalize_institution_key(college)

        matched_override: dict[str, Any] | None = None

        # Check college-scoped override first, then university-scoped override.
        lookup_order: list[tuple[str, tuple[str, ...]]] = []
        if col_key:
            lookup_order.append((col_key, ("college", "any")))
        if uni_key:
            lookup_order.append((uni_key, ("university", "any")))

        for inst_key, allowed_types in lookup_order:
            if (
                isinstance(self._overrides._database, dict)
                and "curriculum_overrides" not in self._overrides._database
            ):
                candidates = []
            else:
                candidates = await self._overrides.find_many(
                    {"normalized_institution_name": inst_key, "active": True},
                    limit=20,
                )
            applicable = [
                ov
                for ov in candidates
                if ov.get("institution_type", "any") in allowed_types
                and int(ov.get("from_start_year", 9999))
                <= start_year
                <= int(ov.get("to_start_year", -1))
            ]
            if len(applicable) > 1:
                distinct_tracks = {ov.get("assigned_curriculum") for ov in applicable}
                if len(distinct_tracks) > 1:
                    raise CurriculumConflictError(
                        "Conflicting active institution curriculum overrides detected; manual reconciliation required."
                    )
            if applicable:
                matched_override = applicable[0]
                break

        now = datetime.now(timezone.utc)
        if matched_override is not None:
            assigned_track = matched_override.get("assigned_curriculum")
            if assigned_track not in VALID_CURRICULUM_IDS:
                raise CurriculumConflictError(
                    "Matched curriculum override references an invalid track."
                )
            return ResolvedCurriculumAssignment(
                admission_academic_year=canonical_ay,
                admission_start_year=start_year,
                assigned_curriculum=assigned_track,
                assignment_source="institution_override",
                override_id=str(
                    matched_override.get("override_id")
                    or matched_override.get("_id")
                ),
                assigned_at=now,
            )

        return ResolvedCurriculumAssignment(
            admission_academic_year=canonical_ay,
            admission_start_year=start_year,
            assigned_curriculum=assign_default_curriculum_by_start_year(start_year),
            assignment_source="official_ay_cutoff",
            override_id=None,
            assigned_at=now,
        )

    async def create_override(
        self,
        *,
        institution_name: str,
        institution_type: Literal["university", "college", "any"],
        from_academic_year: str,
        to_academic_year: str,
        assigned_curriculum: CurriculumTrackId,
        reason: str,
        approval_reference: str,
        admin_uid: str,
        admin_role: str,
    ) -> InstitutionOverrideRecord:
        """Create an institution curriculum override and append an audit trail record."""
        clean_name = " ".join(institution_name.split())
        norm_name = normalize_institution_key(clean_name)
        if not norm_name or len(clean_name) < 2 or len(clean_name) > 150:
            raise CurriculumValidationError(
                "Institution name must be between 2 and 150 characters."
            )

        from_ay, from_year = parse_admission_academic_year(from_academic_year)
        to_ay, to_year = parse_admission_academic_year(to_academic_year)
        if to_year < from_year:
            raise CurriculumValidationError(
                "to_academic_year must be greater than or equal to from_academic_year."
            )

        if assigned_curriculum not in VALID_CURRICULUM_IDS:
            raise CurriculumValidationError("Invalid assigned_curriculum identifier.")

        clean_reason = " ".join(reason.split())
        clean_ref = " ".join(approval_reference.split())
        if len(clean_reason) < 5 or len(clean_ref) < 3:
            raise CurriculumValidationError(
                "Override requires a valid reason and approval/source reference."
            )

        now = datetime.now(timezone.utc)
        override_id = f"ov_{uuid.uuid4().hex[:16]}"
        doc: dict[str, Any] = {
            "override_id": override_id,
            "institution_name": clean_name,
            "normalized_institution_name": norm_name,
            "institution_type": institution_type,
            "from_academic_year": from_ay,
            "from_start_year": from_year,
            "to_academic_year": to_ay,
            "to_start_year": to_year,
            "assigned_curriculum": assigned_curriculum,
            "reason": clean_reason,
            "approval_reference": clean_ref,
            "active": True,
            "created_by_uid": admin_uid,
            "created_by_role": admin_role,
            "created_at": now,
            "updated_by_uid": admin_uid,
            "updated_by_role": admin_role,
            "updated_at": now,
        }
        await self._overrides.insert_one(doc)
        await self._audits.insert_one(
            {
                "audit_id": f"aud_{uuid.uuid4().hex[:16]}",
                "action": "override_created",
                "override_id": override_id,
                "institution_name": clean_name,
                "normalized_institution_name": norm_name,
                "institution_type": institution_type,
                "from_academic_year": from_ay,
                "to_academic_year": to_ay,
                "assigned_curriculum": assigned_curriculum,
                "reason": clean_reason,
                "approval_reference": clean_ref,
                "active": True,
                "admin_uid": admin_uid,
                "admin_role": admin_role,
                "recorded_at": now,
            }
        )
        return InstitutionOverrideRecord(**doc)

    async def update_override(
        self,
        *,
        override_id: str,
        assigned_curriculum: CurriculumTrackId | None = None,
        from_academic_year: str | None = None,
        to_academic_year: str | None = None,
        active: bool | None = None,
        reason: str,
        approval_reference: str,
        admin_uid: str,
        admin_role: str,
    ) -> InstitutionOverrideRecord:
        """Modify an existing override cleanly and append an immutable audit log."""
        existing = await self._overrides.find_one({"override_id": override_id})
        if existing is None:
            raise CurriculumOverrideNotFoundError("Curriculum override not found.")

        clean_reason = " ".join(reason.split())
        clean_ref = " ".join(approval_reference.split())
        if len(clean_reason) < 5 or len(clean_ref) < 3:
            raise CurriculumValidationError(
                "Override update requires a valid reason and approval/source reference."
            )

        from_ay = existing["from_academic_year"]
        from_year = int(existing["from_start_year"])
        if from_academic_year is not None:
            from_ay, from_year = parse_admission_academic_year(from_academic_year)

        to_ay = existing["to_academic_year"]
        to_year = int(existing["to_start_year"])
        if to_academic_year is not None:
            to_ay, to_year = parse_admission_academic_year(to_academic_year)

        if to_year < from_year:
            raise CurriculumValidationError(
                "to_academic_year must be greater than or equal to from_academic_year."
            )

        track = assigned_curriculum or existing["assigned_curriculum"]
        if track not in VALID_CURRICULUM_IDS:
            raise CurriculumValidationError("Invalid assigned_curriculum identifier.")

        next_active = existing["active"] if active is None else bool(active)
        now = datetime.now(timezone.utc)
        updated_doc = await self._overrides.find_one_and_update(
            {"override_id": override_id},
            {
                "$set": {
                    "assigned_curriculum": track,
                    "from_academic_year": from_ay,
                    "from_start_year": from_year,
                    "to_academic_year": to_ay,
                    "to_start_year": to_year,
                    "active": next_active,
                    "reason": clean_reason,
                    "approval_reference": clean_ref,
                    "updated_by_uid": admin_uid,
                    "updated_by_role": admin_role,
                    "updated_at": now,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if updated_doc is None:
            raise CurriculumOverrideNotFoundError("Curriculum override not found.")

        await self._audits.insert_one(
            {
                "audit_id": f"aud_{uuid.uuid4().hex[:16]}",
                "action": "override_deactivated" if active is False else "override_updated",
                "override_id": override_id,
                "institution_name": updated_doc["institution_name"],
                "normalized_institution_name": updated_doc["normalized_institution_name"],
                "institution_type": updated_doc["institution_type"],
                "from_academic_year": from_ay,
                "to_academic_year": to_ay,
                "assigned_curriculum": track,
                "reason": clean_reason,
                "approval_reference": clean_ref,
                "active": next_active,
                "admin_uid": admin_uid,
                "admin_role": admin_role,
                "recorded_at": now,
            }
        )
        return InstitutionOverrideRecord(**updated_doc)

    async def list_overrides_and_audits(
        self, limit: int = 50
    ) -> dict[str, list[dict[str, Any]]]:
        overrides = await self._overrides.find_many({}, limit=limit)
        audits = await self._audits.find_many(
            {}, sort=[("recorded_at", -1)], limit=limit
        )
        for item in overrides:
            item.pop("_id", None)
        for item in audits:
            item.pop("_id", None)
        return {"overrides": overrides, "audits": audits}
