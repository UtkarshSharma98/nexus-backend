"""Email OTP verification routes with rate limiting and HMAC verification tokens."""

from datetime import datetime, timedelta, timezone
import hmac
import logging
import secrets

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, EmailStr, Field

from app.core.clients import get_firestore_db
from app.core.config import get_settings
from app.core.security import (
    create_email_verification_token,
    get_client_ip,
    hash_otp_code,
    rate_limiter,
)
from app.services.email_service import (
    EmailConfigurationError,
    EmailDeliveryError,
    send_otp_email,
    validate_smtp_settings,
)

logger = logging.getLogger("uv_edtech.auth_otp")

router = APIRouter(tags=["authentication-otp"])


class SendOTPRequest(BaseModel):
    email: EmailStr


class VerifyOTPRequest(BaseModel):
    email: EmailStr
    code: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")


def _normalize_email(email: str) -> str:
    return email.strip().lower()


def _otp_email_html(code: str, expire_minutes: int) -> str:
    return f"""
    <div style="font-family:Arial,sans-serif;max-width:560px;margin:0 auto;padding:32px;color:#111827">
      <h2 style="margin:0 0 16px">Verify your UV EdTech email</h2>
      <p style="font-size:16px;line-height:1.6">Use the verification code below to continue creating your account.</p>
      <div style="margin:28px 0;padding:18px;text-align:center;background:#f3f4f6;border-radius:12px;font-size:34px;font-weight:700;letter-spacing:10px">{code}</div>
      <p style="font-size:14px;color:#6b7280;line-height:1.6">This code expires in {expire_minutes} minutes. If you did not request it, you can safely ignore this email.</p>
      <p style="font-size:13px;color:#9ca3af;margin-top:28px">UV EdTech</p>
    </div>
    """


@router.post("/api/send-otp")
async def send_email_otp(payload: SendOTPRequest, request: Request):
    settings = get_settings()
    try:
        validate_smtp_settings(settings)
    except EmailConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Email verification is not configured on the server.",
        ) from exc

    client_ip = get_client_ip(request)
    rate_limiter.check(f"otp_send_ip:{client_ip}", limit=5, window_seconds=600)

    email = _normalize_email(str(payload.email))
    db = get_firestore_db()
    otp_ref = db.collection("email_otps").document(email)
    existing = await otp_ref.get()
    now = datetime.now(timezone.utc)

    if existing.exists:
        existing_data = existing.to_dict() or {}
        resend_available_at = existing_data.get("resend_available_at")
        if resend_available_at:
            if resend_available_at.tzinfo is None:
                resend_available_at = resend_available_at.replace(tzinfo=timezone.utc)
            if now < resend_available_at:
                remaining = max(1, int((resend_available_at - now).total_seconds()))
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"Please wait {remaining} seconds before requesting another code.",
                )

    code = f"{secrets.randbelow(1_000_000):06d}"
    expires_at = now + timedelta(minutes=settings.otp_expire_minutes)
    resend_available_at = now + timedelta(seconds=settings.otp_resend_cooldown_seconds)

    try:
        await send_otp_email(
            to_email=email,
            subject="Your UV EdTech verification code",
            html_body=_otp_email_html(code, settings.otp_expire_minutes),
            settings=settings,
        )
    except EmailConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Email verification is not configured on the server.",
        ) from exc
    except EmailDeliveryError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="We could not send the verification email. Please try again.",
        ) from exc

    await otp_ref.set(
        {
            "otp_hash": hash_otp_code(code, email, settings.effective_otp_hmac_secret),
            "expires_at": expires_at,
            "resend_available_at": resend_available_at,
            "attempts": 0,
            "verified": False,
            "created_at": now,
        }
    )

    return {"message": "Verification code sent."}


@router.post("/api/verify-otp")
async def verify_email_otp(payload: VerifyOTPRequest, request: Request):
    settings = get_settings()
    client_ip = get_client_ip(request)
    rate_limiter.check(f"otp_verify_ip:{client_ip}", limit=15, window_seconds=600)

    email = _normalize_email(str(payload.email))
    code = payload.code.strip()

    db = get_firestore_db()
    otp_ref = db.collection("email_otps").document(email)
    snapshot = await otp_ref.get()
    if not snapshot.exists:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="That verification code is invalid or has expired.",
        )

    data = snapshot.to_dict() or {}
    now = datetime.now(timezone.utc)
    expires_at = data.get("expires_at")
    if expires_at and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)

    if expires_at and now >= expires_at:
        await otp_ref.delete()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="That verification code has expired. Please request a new one.",
        )

    attempts = int(data.get("attempts", 0))
    if attempts >= settings.otp_max_attempts:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many incorrect attempts. Please request a new code.",
        )

    expected_hash = str(data.get("otp_hash", ""))
    candidate_hash = hash_otp_code(code, email, settings.effective_otp_hmac_secret)
    if not hmac.compare_digest(expected_hash, candidate_hash):
        await otp_ref.update({"attempts": attempts + 1})
        remaining = max(0, settings.otp_max_attempts - (attempts + 1))
        if remaining == 0:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many incorrect attempts. Please request a new code.",
            )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Incorrect verification code. {remaining} attempts remaining.",
        )

    await otp_ref.update({"verified": True, "verified_at": now})

    verification_token = create_email_verification_token(
        email=email, secret=settings.effective_otp_hmac_secret
    )
    response_body = {
        "message": "Email verified successfully.",
        "email": email,
    }
    if verification_token:
        response_body["verification_token"] = verification_token
    return response_body
