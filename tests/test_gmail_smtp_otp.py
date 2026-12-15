"""Focused tests for Gmail SMTP OTP email delivery and router preservation."""

import logging
import smtplib
import socket
import ssl
import sys
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import main  # noqa: E402
from app.core import config, security  # noqa: E402
from app.routers import auth_otp  # noqa: E402
from app.services import email_service  # noqa: E402


class _FakeSnapshot:
    def __init__(self, doc_id: str, data: dict | None):
        self.id = doc_id
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class _FakeDocRef:
    def __init__(self, store: dict, key: str):
        self._store = store
        self._key = key
        self.id = key.split("/", 1)[-1]

    async def get(self):
        return _FakeSnapshot(self.id, self._store.get(self._key))

    async def set(self, data: dict, merge: bool = False):
        if merge and self._key in self._store:
            merged = dict(self._store[self._key])
            merged.update(data)
            self._store[self._key] = merged
        else:
            self._store[self._key] = dict(data)

    async def update(self, updates: dict):
        current = dict(self._store.get(self._key, {}))
        current.update(updates)
        self._store[self._key] = current

    async def delete(self):
        self._store.pop(self._key, None)


class _FakeCollection:
    def __init__(self, store: dict, name: str):
        self._store = store
        self._name = name

    def document(self, doc_id: str):
        return _FakeDocRef(self._store, f"{self._name}/{doc_id}")


class _FakeFirestoreDB:
    def __init__(self):
        self.store: dict[str, dict] = {}

    def collection(self, name: str):
        return _FakeCollection(self.store, name)


@pytest.fixture()
def otp_env(monkeypatch):
    fake_db = _FakeFirestoreDB()
    monkeypatch.setattr(auth_otp, "get_firestore_db", lambda: fake_db)
    auth_otp.rate_limiter.reset()

    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("EMAIL_PROVIDER", "gmail_smtp")
    monkeypatch.setenv("SMTP_HOST", "smtp.gmail.com")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_USERNAME", "uv.edtech.otp@gmail.com")
    monkeypatch.setenv("SMTP_PASSWORD", "super-secret-app-password-xyz")
    monkeypatch.setenv("SMTP_FROM_EMAIL", "UV Labs <uv.edtech.otp@gmail.com>")
    monkeypatch.setenv("SMTP_TIMEOUT_SECONDS", "12")
    monkeypatch.setenv("OTP_HMAC_SECRET", "test_otp_hmac_secret_32bytes_min")
    config.reload_settings()
    yield fake_db
    auth_otp.rate_limiter.reset()
    config.reload_settings()


def _make_smtp_recorder(
    calls: list[dict],
    *,
    fail_on: str | None = None,
    exc: Exception | None = None,
):
    class _RecordedSMTP:
        def __init__(self, host, port, timeout=None):
            self.record = {
                "host": host,
                "port": port,
                "timeout": timeout,
                "events": [],
                "tls_context": None,
                "login_args": None,
                "from_addr": None,
                "to_addrs": None,
                "message": None,
                "closed": False,
            }
            calls.append(self.record)
            if fail_on == "connect" and exc is not None:
                raise exc

        def ehlo(self):
            self.record["events"].append("ehlo")
            return (250, b"smtp.gmail.com at your service")

        def starttls(self, context=None):
            self.record["events"].append("starttls")
            self.record["tls_context"] = context
            if fail_on == "starttls" and exc is not None:
                raise exc
            return (220, b"2.0.0 Ready to start TLS")

        def login(self, username, password):
            self.record["events"].append("login")
            self.record["login_args"] = (username, password)
            if fail_on == "login" and exc is not None:
                raise exc
            return (235, b"2.7.0 Accepted")

        def send_message(self, msg, from_addr=None, to_addrs=None):
            self.record["events"].append("send_message")
            self.record["from_addr"] = from_addr
            self.record["to_addrs"] = to_addrs
            self.record["message"] = msg
            if fail_on == "send_message" and exc is not None:
                raise exc
            return {}

        def quit(self):
            self.record["events"].append("quit")
            self.record["closed"] = True
            return (221, b"2.0.0 closing connection")

        def close(self):
            self.record["events"].append("close")
            self.record["closed"] = True

    return _RecordedSMTP


def test_gmail_smtp_otp_delivery_starttls_firestore_and_verify(otp_env, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="uv_edtech")
    smtp_calls: list[dict] = []
    monkeypatch.setattr(email_service.smtplib, "SMTP", _make_smtp_recorder(smtp_calls))
    monkeypatch.setattr(auth_otp.secrets, "randbelow", lambda n: 654321)

    client = TestClient(main.app)
    resp = client.post("/api/send-otp", json={"email": "Student@Example.com"})
    assert resp.status_code == 200
    assert resp.json() == {"message": "Verification code sent."}

    assert len(smtp_calls) == 1
    call = smtp_calls[0]
    assert call["host"] == "smtp.gmail.com"
    assert call["port"] == 587
    assert call["timeout"] == 12.0
    assert call["events"] == [
        "ehlo",
        "starttls",
        "ehlo",
        "login",
        "send_message",
        "quit",
        "close",
    ]
    assert isinstance(call["tls_context"], ssl.SSLContext)
    assert call["login_args"] == ("uv.edtech.otp@gmail.com", "super-secret-app-password-xyz")
    assert call["from_addr"] == "uv.edtech.otp@gmail.com"
    assert call["to_addrs"] == ["student@example.com"]
    assert call["closed"] is True

    msg = call["message"]
    assert msg["From"] == "UV Labs <uv.edtech.otp@gmail.com>"
    assert msg["To"] == "student@example.com"
    assert msg["Subject"] == "Your UV EdTech verification code"
    html_parts = [
        part.get_content()
        for part in msg.walk()
        if part.get_content_type() == "text/html"
    ]
    assert len(html_parts) == 1
    assert "654321" in html_parts[0]
    assert "Verify your UV EdTech email" in html_parts[0]

    # Verify Firestore record and HMAC-SHA256 hash remain intact
    stored = otp_env.store["email_otps/student@example.com"]
    expected_hmac = security.hash_otp_code(
        "654321",
        "student@example.com",
        "test_otp_hmac_secret_32bytes_min",
    )
    assert stored["otp_hash"] == expected_hmac
    assert stored["attempts"] == 0

    # Verify /api/verify-otp preserves existing response contract
    verify_resp = client.post(
        "/api/verify-otp",
        json={"email": "student@example.com", "code": "654321"},
    )
    assert verify_resp.status_code == 200
    body = verify_resp.json()
    assert body["message"] == "Email verified successfully."
    assert body["email"] == "student@example.com"
    assert body["verification_token"]

    # Confirm no OTP or SMTP credentials appear in logs
    log_text = caplog.text
    assert "654321" not in log_text
    assert "super-secret-app-password-xyz" not in log_text
    assert "uv.edtech.otp@gmail.com" not in log_text


def test_gmail_smtp_from_email_mismatch_falls_back_to_authenticated_gmail(otp_env, monkeypatch):
    monkeypatch.setenv("SMTP_FROM_EMAIL", "spoofed@otherdomain.com")
    config.reload_settings()

    smtp_calls: list[dict] = []
    monkeypatch.setattr(email_service.smtplib, "SMTP", _make_smtp_recorder(smtp_calls))

    client = TestClient(main.app)
    resp = client.post("/api/send-otp", json={"email": "bpharm@example.com"})
    assert resp.status_code == 200
    assert smtp_calls[0]["from_addr"] == "uv.edtech.otp@gmail.com"
    assert smtp_calls[0]["message"]["From"] == "uv.edtech.otp@gmail.com"


def test_gmail_smtp_auth_failure_returns_safe_502_and_redacts_logs(otp_env, monkeypatch, caplog):
    caplog.set_level(logging.ERROR, logger="uv_edtech")
    smtp_calls: list[dict] = []
    monkeypatch.setattr(
        email_service.smtplib,
        "SMTP",
        _make_smtp_recorder(
            smtp_calls,
            fail_on="login",
            exc=smtplib.SMTPAuthenticationError(
                535,
                b"5.7.8 Username and Password not accepted for uv.edtech.otp@gmail.com",
            ),
        ),
    )
    monkeypatch.setattr(auth_otp.secrets, "randbelow", lambda n: 222333)

    client = TestClient(main.app)
    resp = client.post("/api/send-otp", json={"email": "bpharm@example.com"})
    assert resp.status_code == 502
    assert resp.json() == {"detail": "We could not send the verification email. Please try again."}
    assert smtp_calls[0]["closed"] is True

    log_text = caplog.text
    assert "smtp_auth_failed" in log_text
    assert "222333" not in log_text
    assert "super-secret-app-password-xyz" not in log_text
    assert "uv.edtech.otp@gmail.com" not in log_text


def test_gmail_smtp_timeout_returns_safe_502_and_closes_connection(otp_env, monkeypatch, caplog):
    caplog.set_level(logging.ERROR, logger="uv_edtech")
    smtp_calls: list[dict] = []
    monkeypatch.setattr(
        email_service.smtplib,
        "SMTP",
        _make_smtp_recorder(
            smtp_calls,
            fail_on="starttls",
            exc=socket.timeout("timed out during STARTTLS"),
        ),
    )
    monkeypatch.setattr(auth_otp.secrets, "randbelow", lambda n: 444555)

    client = TestClient(main.app)
    resp = client.post("/api/send-otp", json={"email": "bpharm@example.com"})
    assert resp.status_code == 502
    assert resp.json() == {"detail": "We could not send the verification email. Please try again."}
    assert smtp_calls[0]["closed"] is True

    log_text = caplog.text
    assert "smtp_timeout" in log_text
    assert "444555" not in log_text
    assert "super-secret-app-password-xyz" not in log_text


def test_gmail_smtp_provider_rejection_returns_502_with_no_resend_fallback(otp_env, monkeypatch, caplog):
    caplog.set_level(logging.ERROR, logger="uv_edtech")
    assert not hasattr(auth_otp, "resend")
    smtp_calls: list[dict] = []
    monkeypatch.setattr(
        email_service.smtplib,
        "SMTP",
        _make_smtp_recorder(
            smtp_calls,
            fail_on="send_message",
            exc=smtplib.SMTPRecipientsRefused({"bpharm@example.com": (550, b"5.1.1 User Unknown")}),
        ),
    )
    monkeypatch.setattr(auth_otp.secrets, "randbelow", lambda n: 777888)

    client = TestClient(main.app)
    resp = client.post("/api/send-otp", json={"email": "bpharm@example.com"})
    assert resp.status_code == 502
    assert resp.json() == {"detail": "We could not send the verification email. Please try again."}
    assert len(smtp_calls) == 1
    assert smtp_calls[0]["closed"] is True

    log_text = caplog.text
    assert "smtp_provider_rejected" in log_text
    assert "777888" not in log_text
    assert "super-secret-app-password-xyz" not in log_text


@pytest.mark.parametrize(
    "env_override",
    [
        {"SMTP_USERNAME": "", "SMTP_PASSWORD": ""},
        {"SMTP_PASSWORD": ""},
        {"EMAIL_PROVIDER": "resend"},
    ],
)
def test_missing_or_unsupported_smtp_config_returns_503(otp_env, monkeypatch, env_override):
    for key, val in env_override.items():
        monkeypatch.setenv(key, val)
    config.reload_settings()

    smtp_calls: list[dict] = []
    monkeypatch.setattr(email_service.smtplib, "SMTP", _make_smtp_recorder(smtp_calls))

    client = TestClient(main.app)
    resp = client.post("/api/send-otp", json={"email": "bpharm@example.com"})
    assert resp.status_code == 503
    assert resp.json() == {"detail": "Email verification is not configured on the server."}
    assert smtp_calls == []
    # Configuration failure before OTP dispatch must not write an unused OTP doc
    assert "email_otps/bpharm@example.com" not in otp_env.store
