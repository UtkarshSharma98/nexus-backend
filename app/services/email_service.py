"""Gmail SMTP email delivery service using Python standard-library smtplib and ssl."""

import asyncio
from email.message import EmailMessage
import logging
import smtplib
import socket
import ssl

from app.core.config import Settings, get_settings

logger = logging.getLogger("uv_edtech.email")

SUPPORTED_EMAIL_PROVIDER = "gmail_smtp"


class EmailServiceError(Exception):
    """Base error for email delivery failures."""


class EmailConfigurationError(EmailServiceError):
    """Raised when Gmail SMTP settings are missing or unsupported."""


class EmailDeliveryError(EmailServiceError):
    """Raised on SMTP delivery errors with sanitized provider category."""

    def __init__(self, category: str, smtp_code: int | None = None) -> None:
        self.category = category
        self.smtp_code = smtp_code
        super().__init__(f"Email delivery failed ({category}).")


def validate_smtp_settings(settings: Settings) -> tuple[str, int, str, str, str]:
    """
    Validate Gmail SMTP settings without exposing credentials.
    Returns (host, port, username, password, from_header).
    """
    provider = settings.email_provider.strip().lower()
    if provider != SUPPORTED_EMAIL_PROVIDER:
        raise EmailConfigurationError(
            f"Unsupported EMAIL_PROVIDER '{provider}'."
        )

    host = settings.smtp_host.strip()
    port = int(settings.smtp_port)
    username = settings.smtp_username.strip()
    password = settings.smtp_password.strip()

    if not host or port <= 0 or not username or not password:
        raise EmailConfigurationError(
            "Gmail SMTP configuration is incomplete on the server."
        )

    configured_from = settings.smtp_from_email.strip()
    if configured_from and "@" in configured_from:
        from_header = (
            configured_from
            if username.lower() in configured_from.lower()
            else username
        )
    else:
        from_header = username

    return host, port, username, password, from_header


def _send_via_gmail_smtp_sync(
    *,
    host: str,
    port: int,
    username: str,
    password: str,
    from_header: str,
    to_email: str,
    subject: str,
    html_body: str,
    timeout_seconds: float,
) -> None:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_header
    msg["To"] = to_email
    msg.set_content("Please view this message in an HTML-capable email client.")
    msg.add_alternative(html_body, subtype="html")

    tls_context = ssl.create_default_context()
    server: smtplib.SMTP | None = None
    try:
        server = smtplib.SMTP(host=host, port=port, timeout=timeout_seconds)
        server.ehlo()
        server.starttls(context=tls_context)
        server.ehlo()
        server.login(username, password)
        server.send_message(msg, from_addr=username, to_addrs=[to_email])
    except smtplib.SMTPAuthenticationError as exc:
        raise EmailDeliveryError("smtp_auth_failed", getattr(exc, "smtp_code", None)) from exc
    except (TimeoutError, socket.timeout) as exc:
        raise EmailDeliveryError("smtp_timeout") from exc
    except (
        smtplib.SMTPRecipientsRefused,
        smtplib.SMTPSenderRefused,
        smtplib.SMTPDataError,
        smtplib.SMTPResponseException,
    ) as exc:
        raise EmailDeliveryError(
            "smtp_provider_rejected", getattr(exc, "smtp_code", None)
        ) from exc
    except (smtplib.SMTPException, ssl.SSLError, OSError) as exc:
        raise EmailDeliveryError("smtp_connection_error") from exc
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:
                pass
            try:
                server.close()
            except Exception:
                pass


async def send_otp_email(
    *,
    to_email: str,
    subject: str,
    html_body: str,
    settings: Settings | None = None,
) -> None:
    """Validate Gmail SMTP configuration and send an email asynchronously via asyncio.to_thread."""
    active_settings = settings or get_settings()
    host, port, username, password, from_header = validate_smtp_settings(active_settings)
    timeout_seconds = max(1.0, float(active_settings.smtp_timeout_seconds))

    try:
        await asyncio.to_thread(
            _send_via_gmail_smtp_sync,
            host=host,
            port=port,
            username=username,
            password=password,
            from_header=from_header,
            to_email=to_email,
            subject=subject,
            html_body=html_body,
            timeout_seconds=timeout_seconds,
        )
    except EmailDeliveryError as exc:
        logger.error(
            "Email delivery failed: provider=%s category=%s smtp_code=%s",
            SUPPORTED_EMAIL_PROVIDER,
            exc.category,
            exc.smtp_code,
        )
        raise
