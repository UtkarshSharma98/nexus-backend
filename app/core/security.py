"""Security primitives: authentication, RBAC, rate limiting, OTP & webhook verification."""

import asyncio
import base64
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import secrets
import threading
import time
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from firebase_admin import auth as firebase_auth
import jwt
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.config import get_settings
from app.core.database import DatabaseError, get_mongo_database
from app.services.cms_service import CMSService
from app.services.curriculum_service import CurriculumService
from app.services.practice_service import PracticeService
from app.services.identity_service import (
    _EMAIL_FORMAT_RE,
    AuthenticatedUser,
    FirebaseIdentity,
    IdentityInvalidRoleError,
    IdentityNotFoundError,
    IdentityService,
    IdentitySuspendedError,
    has_complete_academic_profile,
    normalize_email,
)

logger = logging.getLogger("uv_edtech.security")
security_bearer = HTTPBearer(auto_error=True)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Attach defensive security headers to all HTTP responses."""

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault(
            "Referrer-Policy", "strict-origin-when-cross-origin"
        )
        response.headers.setdefault(
            "Permissions-Policy", "geolocation=(), microphone=(), camera=()"
        )
        return response


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter."""

    def __init__(self) -> None:
        self._buckets: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str, limit: int, window_seconds: int) -> None:
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            entries = self._buckets[key]
            while entries and entries[0] <= cutoff:
                entries.popleft()
            if len(entries) >= limit:
                retry_after = max(1, int(window_seconds - (now - entries[0])))
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Rate limit exceeded. Please retry later.",
                    headers={"Retry-After": str(retry_after)},
                )
            entries.append(now)

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


rate_limiter = SlidingWindowRateLimiter()


def get_client_ip(request: Request) -> str:
    """Extract client IP address safely."""
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        first_hop = forwarded.split(",")[0].strip()
        if first_hop:
            return first_hop
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


async def verify_firebase_identity(
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(security_bearer)],
) -> FirebaseIdentity:
    """
    Validate Firebase Bearer ID token without requiring an existing MongoDB user.
    Custom role claims in the Firebase token are intentionally ignored.
    """
    settings = get_settings()
    token = credentials.credentials
    try:
        decoded_token = await asyncio.to_thread(
            firebase_auth.verify_id_token,
            token,
            check_revoked=settings.firebase_check_revoked,
        )
    except ValueError as exc:
        if "default Firebase app does not exist" in str(exc):
            logger.error("Firebase Admin SDK is not initialized.")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Authentication service is not configured.",
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired authentication token.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired authentication token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    uid = str(decoded_token.get("uid") or decoded_token.get("sub") or "").strip()
    if not uid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token payload.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return FirebaseIdentity(
        uid=uid,
        email=normalize_email(decoded_token.get("email")),
        email_verified=decoded_token.get("email_verified") is True,
        display_name=decoded_token.get("name"),
        photo_url=decoded_token.get("picture"),
    )


def get_identity_service() -> IdentityService:
    """Provide an IdentityService backed by the configured MongoDB database."""
    try:
        db = get_mongo_database()
    except DatabaseError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Identity database is unavailable.",
        ) from exc
    return IdentityService(database=db)


def get_curriculum_service() -> CurriculumService:
    """Provide a CurriculumService backed by the configured MongoDB database."""
    try:
        db = get_mongo_database()
    except DatabaseError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Curriculum database is unavailable.",
        ) from exc
    return CurriculumService(database=db)


def get_cms_service() -> CMSService:
    """Provide a CMSService backed by the configured MongoDB database."""
    try:
        db = get_mongo_database()
    except DatabaseError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="CMS database is unavailable.",
        ) from exc
    return CMSService(database=db)


def get_optional_cms_service(request: Request) -> CMSService | None:
    """
    Resolve CMSService when database or test dependency override is configured.
    Allows isolated identity/curriculum mock tests to still inspect track metadata cleanly.
    """
    override = request.app.dependency_overrides.get(get_cms_service)
    if override is not None:
        return override()
    try:
        db = get_mongo_database()
    except DatabaseError:
        return None
    return CMSService(database=db)


def get_practice_service() -> PracticeService:
    """Provide a PracticeService backed by the configured MongoDB database."""
    try:
        db = get_mongo_database()
    except DatabaseError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Practice database is unavailable.",
        ) from exc
    return PracticeService(database=db)


async def get_authenticated_user(
    identity: Annotated[FirebaseIdentity, Depends(verify_firebase_identity)],
    identity_service: Annotated[IdentityService, Depends(get_identity_service)],
) -> AuthenticatedUser:
    """
    Resolve the authenticated MongoDB user from a verified Firebase identity.
    Fails closed on missing records, suspended/disabled accounts, or missing/invalid roles.
    """
    try:
        return await identity_service.resolve_authenticated_user(identity)
    except IdentityNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is not provisioned.",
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
    except DatabaseError as exc:
        logger.error("Identity resolution DB failure: %s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Identity database is unavailable.",
        ) from exc


async def require_admin_user(
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
) -> AuthenticatedUser:
    """
    MongoDB-backed administrator guard. Never trusts Firebase custom claims;
    rejects students and restricted beta moderators with HTTP 403.
    """
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "ADMIN_REQUIRED",
                "message": "Administrator privileges are required.",
            },
        )
    return current_user


async def require_completed_onboarding(
    current_user: Annotated[AuthenticatedUser, Depends(get_authenticated_user)],
) -> AuthenticatedUser:
    """
    Fail-closed authorization guard for endpoints requiring completed beta onboarding.
    """
    if not has_complete_academic_profile(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "ONBOARDING_REQUIRED",
                "message": "Complete academic onboarding before accessing this resource.",
            },
        )
    return current_user


async def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(security_bearer)],
) -> dict:
    """Verify Firebase Bearer ID token and return decoded claims."""
    settings = get_settings()
    token = credentials.credentials
    try:
        decoded_token = firebase_auth.verify_id_token(
            token, check_revoked=settings.firebase_check_revoked
        )
        return decoded_token
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired authentication token.",
        )


async def require_admin(
    user: Annotated[dict, Depends(get_current_user)],
) -> dict:
    """Enforce admin RBAC via Firebase custom claims or configured bootstrap UIDs."""
    settings = get_settings()
    is_claim_admin = (
        user.get("admin") is True or str(user.get("role", "")).lower() == "admin"
    )
    is_bootstrap_admin = user.get("uid") in settings.admin_bootstrap_uids
    if not (is_claim_admin or is_bootstrap_admin):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator privileges required.",
        )
    return user


def hash_otp_code(code: str, email: str, hmac_secret: str) -> str:
    """Hash an OTP code using HMAC-SHA256. Requires a non-empty HMAC secret."""
    if not hmac_secret or not hmac_secret.strip():
        raise ValueError("OTP_HMAC_SECRET is required for OTP hashing.")
    payload = f"{email}:{code}".encode("utf-8")
    return hmac.new(hmac_secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


class OTPVerificationTokenError(Exception):
    """Raised when an OTP email verification JWT fails validation."""


@dataclass(frozen=True, slots=True)
class VerifiedEmailTokenClaims:
    """Validated claims extracted from a signed OTP verification JWT."""

    email: str
    purpose: str
    jti: str
    issued_at: datetime
    expires_at: datetime


def create_email_verification_token(
    email: str, secret: str, ttl_minutes: int = 15
) -> str | None:
    """Create a short-lived signed JWT with unique jti proving OTP email verification."""
    if not secret:
        return None
    normalized_email = normalize_email(email)
    if not normalized_email or not _EMAIL_FORMAT_RE.fullmatch(normalized_email):
        raise ValueError("A valid email is required for OTP verification token.")
    now = datetime.now(timezone.utc)
    claims = {
        "sub": normalized_email,
        "purpose": "email_verified",
        "jti": secrets.token_urlsafe(24),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=ttl_minutes)).timestamp()),
    }
    return jwt.encode(claims, secret, algorithm="HS256")


def decode_email_verification_token(
    token: str,
    secret: str,
    *,
    expected_purpose: str = "email_verified",
) -> VerifiedEmailTokenClaims:
    """Decode and strictly validate an HS256 OTP verification JWT without logging it."""
    if not isinstance(secret, str) or not secret.strip():
        raise OTPVerificationTokenError("OTP verification secret is not configured.")
    if not isinstance(token, str) or not token.strip():
        raise OTPVerificationTokenError("Missing email verification token.")

    try:
        payload = jwt.decode(
            token.strip(),
            secret,
            algorithms=["HS256"],
            options={"require": ["sub", "purpose", "jti", "iat", "exp"]},
        )
    except jwt.PyJWTError as exc:
        raise OTPVerificationTokenError(
            "Invalid or expired email verification token."
        ) from exc

    raw_sub = payload.get("sub")
    normalized_email = normalize_email(raw_sub) if isinstance(raw_sub, str) else None
    if not normalized_email or not _EMAIL_FORMAT_RE.fullmatch(normalized_email):
        raise OTPVerificationTokenError("Verification token contains an invalid email.")

    raw_purpose = payload.get("purpose")
    if not isinstance(raw_purpose, str) or not hmac.compare_digest(
        raw_purpose, expected_purpose
    ):
        raise OTPVerificationTokenError("Verification token has an invalid purpose.")

    raw_jti = payload.get("jti")
    if (
        not isinstance(raw_jti, str)
        or not raw_jti.strip()
        or raw_jti != raw_jti.strip()
        or len(raw_jti) > 256
    ):
        raise OTPVerificationTokenError("Verification token is missing a valid jti.")

    raw_iat = payload.get("iat")
    raw_exp = payload.get("exp")
    if type(raw_iat) is not int or type(raw_exp) is not int:
        raise OTPVerificationTokenError("Verification token timestamps are invalid.")

    return VerifiedEmailTokenClaims(
        email=normalized_email,
        purpose=raw_purpose,
        jti=raw_jti,
        issued_at=datetime.fromtimestamp(raw_iat, tz=timezone.utc),
        expires_at=datetime.fromtimestamp(raw_exp, tz=timezone.utc),
    )


class WebhookVerificationError(Exception):
    """Raised when a payment webhook fails signature or replay validation."""


def verify_polar_webhook_payload(
    raw_body: bytes,
    headers,
    webhook_secret: str,
    max_age_seconds: int = 300,
) -> tuple[dict, str]:
    """
    Verify a Polar.sh Standard Webhooks signature and timestamp freshness.
    Returns (parsed_payload, webhook_id).
    """
    if not webhook_secret:
        raise WebhookVerificationError("Webhook secret is not configured.")

    webhook_id = headers.get("webhook-id")
    webhook_timestamp = headers.get("webhook-timestamp")
    webhook_signature = headers.get("webhook-signature")

    if not (webhook_id and webhook_timestamp and webhook_signature):
        raise WebhookVerificationError("Missing required webhook signature headers.")

    try:
        ts_int = int(webhook_timestamp)
    except ValueError as exc:
        raise WebhookVerificationError("Invalid webhook timestamp header.") from exc

    now_ts = int(datetime.now(timezone.utc).timestamp())
    if abs(now_ts - ts_int) > max_age_seconds:
        raise WebhookVerificationError("Webhook timestamp outside allowed replay window.")

    try:
        body_text = raw_body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WebhookVerificationError("Invalid UTF-8 webhook body.") from exc

    secret_bytes = webhook_secret.encode("utf-8")
    signed_content = f"{webhook_id}.{webhook_timestamp}.{body_text}".encode("utf-8")
    expected_signature = base64.b64encode(
        hmac.new(secret_bytes, signed_content, hashlib.sha256).digest()
    ).decode("ascii")

    provided_signatures = [
        part.split(",", 1)[-1] for part in webhook_signature.split(" ") if part
    ]

    if not any(
        hmac.compare_digest(expected_signature, sig) for sig in provided_signatures
    ):
        raise WebhookVerificationError("Webhook signature verification failed.")

    try:
        payload = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise WebhookVerificationError("Invalid JSON webhook payload.") from exc

    return payload, webhook_id


def verify_razorpay_webhook_payload(
    raw_body: bytes, signature: str | None, webhook_secret: str
) -> dict:
    """Verify a Razorpay webhook X-Razorpay-Signature header using HMAC-SHA256."""
    if not webhook_secret:
        raise WebhookVerificationError("Razorpay webhook secret is not configured.")
    if not signature:
        raise WebhookVerificationError("Missing X-Razorpay-Signature header.")

    expected = hmac.new(
        webhook_secret.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, signature.strip()):
        raise WebhookVerificationError("Razorpay webhook signature verification failed.")

    try:
        return json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise WebhookVerificationError("Invalid JSON Razorpay webhook payload.") from exc
