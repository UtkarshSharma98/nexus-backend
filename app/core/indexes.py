"""Explicit, testable MongoDB index definitions for the identity & OTP subsystems."""

from pymongo import ASCENDING, DESCENDING, IndexModel
from pymongo.asynchronous.database import AsyncDatabase

from app.services.db_service import MongoCollectionService


def get_identity_index_definitions() -> dict[str, list[IndexModel]]:
    """
    Return index definitions keyed by collection name.

    - users: unique normalized firebase_uid and normalized email using
      partialFilterExpression ($type: "string") to exclude missing, null,
      and invalid non-string values while enforcing uniqueness on valid strings.
      Stage 1B note: centralized email normalization (strip().lower()) must be
      enforced in identity/OTP schemas and repositories before writes/queries.
    - email_otps / otp_verification_tokens: unique lookup keys + TTL expiry
      on collections whose expiration semantics are already defined.
    """
    return {
        "users": [
            IndexModel(
                [("firebase_uid", ASCENDING)],
                unique=True,
                partialFilterExpression={"firebase_uid": {"$type": "string", "$gt": ""}},
                name="uniq_users_firebase_uid",
            ),
            IndexModel(
                [("email", ASCENDING)],
                unique=True,
                partialFilterExpression={"email": {"$type": "string"}},
                name="uniq_users_email",
            ),
        ],
        "email_otps": [
            IndexModel(
                [("email", ASCENDING)],
                unique=True,
                name="uniq_email_otps_email",
            ),
            IndexModel(
                [("expires_at", ASCENDING)],
                expireAfterSeconds=0,
                name="ttl_email_otps_expires_at",
            ),
        ],
        "otp_verification_tokens": [
            IndexModel(
                [("jti", ASCENDING)],
                unique=True,
                name="uniq_otp_tokens_jti",
            ),
            IndexModel(
                [("expires_at", ASCENDING)],
                expireAfterSeconds=0,
                name="ttl_otp_tokens_expires_at",
            ),
        ],
    }


async def ensure_identity_indexes(
    database: AsyncDatabase | None = None,
) -> dict[str, list[str]]:
    """
    Explicitly apply identity & OTP index definitions to the target database.

    Must be invoked explicitly (never run implicitly as a hidden migration).
    """
    created: dict[str, list[str]] = {}
    for collection_name, index_models in get_identity_index_definitions().items():
        service = MongoCollectionService(collection_name, database=database)
        created[collection_name] = await service.ensure_indexes(index_models)
    return created


def get_cms_index_definitions() -> dict[str, list[IndexModel]]:
    """
    Return explicit MongoDB index definitions for the Study Hub CMS and content pipeline.
    Maintains uniqueness within each curriculum track while permitting matching slugs/codes
    across distinct tracks (bpharm_2016_17 vs bpharm_2026_nep2020).
    """
    return {
        "curriculum_subjects": [
            IndexModel(
                [("subject_id", ASCENDING)],
                unique=True,
                name="uniq_cms_subjects_id",
            ),
            IndexModel(
                [("curriculum_id", ASCENDING), ("slug", ASCENDING)],
                unique=True,
                name="uniq_cms_subjects_track_slug",
            ),
            IndexModel(
                [
                    ("curriculum_id", ASCENDING),
                    ("semester", ASCENDING),
                    ("code", ASCENDING),
                ],
                unique=True,
                partialFilterExpression={"code": {"$type": "string", "$gt": ""}},
                name="uniq_cms_subjects_track_sem_code",
            ),
        ],
        "curriculum_units": [
            IndexModel(
                [("unit_id", ASCENDING)],
                unique=True,
                name="uniq_cms_units_id",
            ),
            IndexModel(
                [
                    ("curriculum_id", ASCENDING),
                    ("subject_id", ASCENDING),
                    ("slug", ASCENDING),
                ],
                unique=True,
                name="uniq_cms_units_track_subject_slug",
            ),
        ],
        "curriculum_topics": [
            IndexModel(
                [("topic_id", ASCENDING)],
                unique=True,
                name="uniq_cms_topics_id",
            ),
            IndexModel(
                [
                    ("curriculum_id", ASCENDING),
                    ("unit_id", ASCENDING),
                    ("slug", ASCENDING),
                ],
                unique=True,
                name="uniq_cms_topics_track_unit_slug",
            ),
            IndexModel(
                [
                    ("curriculum_id", ASCENDING),
                    ("semester", ASCENDING),
                    ("published_version_id", ASCENDING),
                ],
                name="idx_cms_topics_track_sem_published",
            ),
        ],
        "curriculum_content_versions": [
            IndexModel(
                [("version_id", ASCENDING)],
                unique=True,
                name="uniq_cms_versions_id",
            ),
            IndexModel(
                [("topic_id", ASCENDING), ("version_number", ASCENDING)],
                unique=True,
                name="uniq_cms_versions_topic_number",
            ),
            IndexModel(
                [("curriculum_id", ASCENDING), ("review_status", ASCENDING)],
                name="idx_cms_versions_track_status",
            ),
        ],
        "curriculum_review_records": [
            IndexModel(
                [("topic_id", ASCENDING), ("created_at", ASCENDING)],
                name="idx_cms_reviews_topic_created",
            ),
        ],
        "curriculum_source_references": [
            IndexModel(
                [("source_id", ASCENDING)],
                unique=True,
                name="uniq_cms_sources_id",
            ),
            IndexModel(
                [("curriculum_id", ASCENDING), ("topic_id", ASCENDING)],
                name="idx_cms_sources_track_topic",
            ),
        ],
        "curriculum_import_jobs": [
            IndexModel(
                [("job_id", ASCENDING)],
                unique=True,
                name="uniq_cms_import_jobs_id",
            ),
            IndexModel(
                [("curriculum_id", ASCENDING), ("created_at", ASCENDING)],
                name="idx_cms_import_jobs_track_created",
            ),
        ],
    }


async def ensure_cms_indexes(
    database: AsyncDatabase | None = None,
) -> dict[str, list[str]]:
    """Explicitly apply Study Hub CMS indexes (never called implicitly on startup)."""
    created: dict[str, list[str]] = {}
    for collection_name, index_models in get_cms_index_definitions().items():
        service = MongoCollectionService(collection_name, database=database)
        created[collection_name] = await service.ensure_indexes(index_models)
    return created


def get_practice_index_definitions() -> dict[str, list[IndexModel]]:
    """
    Return explicit MongoDB index definitions for Practice Hub Phase 1:
    - practice_questions
    - question_versions
    - practice_sessions
    - practice_attempts
    - practice_responses
    """
    return {
        "practice_questions": [
            IndexModel(
                [("question_id", ASCENDING)],
                unique=True,
                name="uniq_practice_questions_id",
            ),
            IndexModel(
                [
                    ("curriculum_id", ASCENDING),
                    ("topic_id", ASCENDING),
                    ("current_review_status", ASCENDING),
                    ("archived", ASCENDING),
                ],
                name="idx_practice_questions_track_topic_status",
            ),
            IndexModel(
                [
                    ("curriculum_id", ASCENDING),
                    ("semester", ASCENDING),
                    ("subject_id", ASCENDING),
                    ("unit_id", ASCENDING),
                ],
                name="idx_practice_questions_track_sem_sub",
            ),
            IndexModel(
                [
                    ("curriculum_id", ASCENDING),
                    ("source_type", ASCENDING),
                    ("current_review_status", ASCENDING),
                ],
                name="idx_practice_questions_source",
            ),
        ],
        "question_versions": [
            IndexModel(
                [("version_id", ASCENDING)],
                unique=True,
                name="uniq_question_versions_id",
            ),
            IndexModel(
                [("question_id", ASCENDING), ("version_number", ASCENDING)],
                unique=True,
                name="uniq_question_versions_num",
            ),
            IndexModel(
                [("curriculum_id", ASCENDING), ("review_status", ASCENDING)],
                name="idx_question_versions_track_status",
            ),
            IndexModel(
                [
                    ("curriculum_id", ASCENDING),
                    ("topic_id", ASCENDING),
                    ("review_status", ASCENDING),
                ],
                name="idx_question_versions_track_topic_status",
            ),
        ],
        "practice_sessions": [
            IndexModel(
                [("session_id", ASCENDING)],
                unique=True,
                name="uniq_practice_sessions_id",
            ),
            IndexModel(
                [
                    ("firebase_uid", ASCENDING),
                    ("curriculum_id", ASCENDING),
                    ("created_at", DESCENDING),
                ],
                name="idx_practice_sessions_user_track_created",
            ),
        ],
        "practice_attempts": [
            IndexModel(
                [("attempt_id", ASCENDING)],
                unique=True,
                name="uniq_practice_attempts_id",
            ),
            IndexModel(
                [("session_id", ASCENDING)],
                unique=True,
                name="uniq_practice_attempts_session",
            ),
            IndexModel(
                [
                    ("firebase_uid", ASCENDING),
                    ("curriculum_id", ASCENDING),
                    ("submitted_at", DESCENDING),
                ],
                name="idx_practice_attempts_user_track_submitted",
            ),
        ],
        "practice_responses": [
            IndexModel(
                [("response_id", ASCENDING)],
                unique=True,
                name="uniq_practice_responses_id",
            ),
            IndexModel(
                [("attempt_id", ASCENDING), ("question_id", ASCENDING)],
                unique=True,
                name="uniq_practice_responses_attempt_q",
            ),
            IndexModel(
                [
                    ("firebase_uid", ASCENDING),
                    ("curriculum_id", ASCENDING),
                    ("subject_id", ASCENDING),
                    ("topic_id", ASCENDING),
                    ("answered_at", DESCENDING),
                ],
                name="idx_practice_responses_user_topic",
            ),
        ],
    }


async def ensure_practice_indexes(
    database: AsyncDatabase | None = None,
) -> dict[str, list[str]]:
    """Explicitly apply Practice Hub index definitions (never called implicitly on startup)."""
    created: dict[str, list[str]] = {}
    for collection_name, index_models in get_practice_index_definitions().items():
        service = MongoCollectionService(collection_name, database=database)
        created[collection_name] = await service.ensure_indexes(index_models)
    return created
