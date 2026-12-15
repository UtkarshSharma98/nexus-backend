"""Regression tests for Phase 0 Milestone 1 Security Containment."""

import base64
from datetime import datetime, timezone
import hashlib
import hmac
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import main  # noqa: E402
from app.core import config, security  # noqa: E402
from app.legacy import rpg_data, rpg_router  # noqa: E402
from app.routers import auth_otp, billing  # noqa: E402
from app.services import email_service  # noqa: E402


class _FakeSnapshot:
    def __init__(self, doc_id: str, data: dict | None):
        self.id = doc_id
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        if self._data is None:
            return None
        return dict(self._data)


class _FakeQuery:
    def __init__(self, store: dict, prefix: str, field: str, value: str, limit_n: int = 10):
        self._store = store
        self._prefix = prefix
        self._field = field
        self._value = value
        self._limit = limit_n

    def limit(self, n: int):
        return _FakeQuery(self._store, self._prefix, self._field, self._value, n)

    async def get(self):
        matches = []
        for path, doc in self._store.items():
            if path.startswith(self._prefix) and path.count("/") == self._prefix.count("/"):
                if doc.get(self._field) == self._value:
                    doc_id = path.split("/")[-1]
                    matches.append(_FakeSnapshot(doc_id, doc))
                    if len(matches) >= self._limit:
                        break
        return matches


class _FakeDocRef:
    def __init__(self, store: dict, path: str):
        self._store = store
        self._path = path
        self.id = path.split("/")[-1]

    def collection(self, sub_name: str):
        return _FakeCollection(self._store, f"{self._path}/{sub_name}")

    async def get(self):
        return _FakeSnapshot(self.id, self._store.get(self._path))

    async def set(self, data: dict, merge: bool = False):
        if merge and self._path in self._store:
            merged = dict(self._store[self._path])
            merged.update(data)
            self._store[self._path] = merged
        else:
            self._store[self._path] = dict(data)

    async def update(self, data: dict):
        if self._path not in self._store:
            raise KeyError(self._path)
        self._store[self._path].update(data)

    async def delete(self):
        self._store.pop(self._path, None)


class _FakeCollection:
    def __init__(self, store: dict, prefix: str):
        self._store = store
        self._prefix = prefix

    def document(self, doc_id: str):
        return _FakeDocRef(self._store, f"{self._prefix}/{doc_id}")

    def where(self, field: str, op: str, value: str):
        assert op == "=="
        return _FakeQuery(self._store, f"{self._prefix}/", field, value)

    async def get(self):
        results = []
        prefix = f"{self._prefix}/"
        for path, doc in self._store.items():
            if path.startswith(prefix) and "/" not in path[len(prefix):]:
                results.append(_FakeSnapshot(path.split("/")[-1], doc))
        return results


class _FakeFirestore:
    def __init__(self):
        self.store: dict[str, dict] = {}

    def collection(self, name: str):
        return _FakeCollection(self.store, name)


@pytest.fixture
def fake_env(monkeypatch):
    security.rate_limiter.reset()
    fake_db = _FakeFirestore()
    fake_db.store["users/user-1"] = {
        "xp": 100,
        "level": 1,
        "coins": 50,
        "gems": 0,
        "energy": 40,
        "isPremium": False,
        "streak": 1,
        "agent_name": "AlphaStudent",
    }
    fake_db.store["users/user-2"] = {
        "xp": 0,
        "level": 1,
        "coins": 0,
        "gems": 0,
        "energy": 100,
        "isPremium": False,
        "streak": 1,
        "agent_name": "BetaStudent",
    }

    monkeypatch.setattr(auth_otp, "get_firestore_db", lambda: fake_db)
    monkeypatch.setattr(billing, "get_firestore_db", lambda: fake_db)
    monkeypatch.setattr(rpg_router, "get_firestore_db", lambda: fake_db)

    monkeypatch.setenv("EMAIL_PROVIDER", "gmail_smtp")
    monkeypatch.setenv("SMTP_HOST", "smtp.gmail.com")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_USERNAME", "uv-otp@gmail.com")
    monkeypatch.setenv("SMTP_PASSWORD", "test-gmail-app-password")
    monkeypatch.setenv("SMTP_FROM_EMAIL", "UV Labs <uv-otp@gmail.com>")
    monkeypatch.setenv("OTP_HMAC_SECRET", "test_otp_hmac_secret_32bytes_min")
    monkeypatch.setenv("POLAR_WEBHOOK_SECRET", "polar_whs_test_secret")
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", "rzp_whs_test_secret")
    config.reload_settings()

    main.app.dependency_overrides[security.get_current_user] = lambda: {
        "uid": "user-1",
        "email": "student@example.com",
    }
    yield fake_db
    main.app.dependency_overrides.clear()
    security.rate_limiter.reset()


def test_unauthenticated_access_rejected(fake_env):
    main.app.dependency_overrides.clear()
    client = TestClient(main.app)
    resp = client.get("/api/player")
    assert resp.status_code in (401, 403)


def test_free_premium_activation_is_blocked(fake_env):
    client = TestClient(main.app)
    resp = client.post("/api/store/activate-premium")
    assert resp.status_code == 403
    assert fake_env.store["users/user-1"]["isPremium"] is False


def test_unverified_buy_energy_is_blocked(fake_env):
    client = TestClient(main.app)
    resp = client.post("/api/store/buy-energy", json={"pack_id": "energy_pack_100"})
    assert resp.status_code == 403
    assert fake_env.store["users/user-1"]["energy"] == 40


def test_arbitrary_mission_complete_is_blocked(fake_env):
    client = TestClient(main.app)
    resp = client.post("/api/missions/complete", json={"mission_id": "free_coins_exploit"})
    assert resp.status_code == 403
    assert fake_env.store["users/user-1"]["coins"] == 50


def test_player_sync_rejects_privileged_fields_and_allows_display_fields(fake_env):
    client = TestClient(main.app)
    exploit_resp = client.post(
        "/api/player/sync",
        json={
            "agent_name": "AlphaStudent",
            "isPremium": True,
            "xp": 999999,
            "coins": 999999,
        },
    )
    assert exploit_resp.status_code == 422
    assert fake_env.store["users/user-1"]["isPremium"] is False
    assert fake_env.store["users/user-1"]["xp"] == 100

    safe_resp = client.post(
        "/api/player/sync",
        json={"agent_name": "PharmaScholar", "theme_color": "#112233"},
    )
    assert safe_resp.status_code == 200
    assert fake_env.store["users/user-1"]["agent_name"] == "PharmaScholar"
    assert fake_env.store["users/user-1"]["theme_color"] == "#112233"


def test_social_accept_requires_pending_incoming_request(fake_env):
    client = TestClient(main.app)
    # No pending request exists -> must be rejected
    resp = client.post("/api/social/accept", json={"target_agent_name": "BetaStudent"})
    assert resp.status_code == 404

    # Outgoing request only -> still cannot self-accept
    fake_env.store["users/user-1/friends/user-2"] = {
        "uid": "user-2",
        "agent_name": "BetaStudent",
        "status": "pending_outgoing",
    }
    resp2 = client.post("/api/social/accept", json={"target_agent_name": "BetaStudent"})
    assert resp2.status_code == 403

    # Authentic incoming request -> allowed
    fake_env.store["users/user-1/friends/user-2"]["status"] = "pending_incoming"
    fake_env.store["users/user-2/friends/user-1"] = {
        "uid": "user-1",
        "agent_name": "AlphaStudent",
        "status": "pending_outgoing",
    }
    resp3 = client.post("/api/social/accept", json={"target_agent_name": "BetaStudent"})
    assert resp3.status_code == 200
    assert fake_env.store["users/user-1/friends/user-2"]["status"] == "connected"
    assert fake_env.store["users/user-2/friends/user-1"]["status"] == "connected"


def test_social_request_rejects_generic_default_name(fake_env):
    client = TestClient(main.app)
    resp = client.post("/api/social/request", json={"target_agent_name": "Recruit Agent"})
    assert resp.status_code == 400


def _sign_polar_webhook(webhook_id: str, ts: str, body: bytes, secret: str) -> str:
    signed = f"{webhook_id}.{ts}.{body.decode('utf-8')}".encode("utf-8")
    sig = base64.b64encode(hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).digest()).decode("ascii")
    return f"v1,{sig}"


def test_polar_webhook_replay_window_and_idempotency(fake_env):
    client = TestClient(main.app)
    payload = {
        "type": "order.paid",
        "data": {"metadata": {"player_uid": "user-1", "purchased_item": "energy_pack_50"}},
    }
    raw_body = json.dumps(payload).encode("utf-8")

    # Stale timestamp (1 hour old) -> rejected
    stale_ts = str(int(datetime.now(timezone.utc).timestamp()) - 3600)
    stale_sig = _sign_polar_webhook("wh_stale", stale_ts, raw_body, "polar_whs_test_secret")
    stale_resp = client.post(
        "/api/billing/webhook",
        content=raw_body,
        headers={
            "webhook-id": "wh_stale",
            "webhook-timestamp": stale_ts,
            "webhook-signature": stale_sig,
        },
    )
    assert stale_resp.status_code == 403

    # Fresh valid webhook -> fulfilled once, duplicate ignored
    fresh_ts = str(int(datetime.now(timezone.utc).timestamp()))
    fresh_sig = _sign_polar_webhook("wh_123", fresh_ts, raw_body, "polar_whs_test_secret")
    headers = {
        "webhook-id": "wh_123",
        "webhook-timestamp": fresh_ts,
        "webhook-signature": fresh_sig,
    }
    first_resp = client.post("/api/billing/webhook", content=raw_body, headers=headers)
    assert first_resp.status_code == 200
    assert fake_env.store["users/user-1"]["energy"] == 90

    dup_resp = client.post("/api/billing/webhook", content=raw_body, headers=headers)
    assert dup_resp.status_code == 200
    assert dup_resp.json()["duplicate"] is True
    assert fake_env.store["users/user-1"]["energy"] == 90


def test_razorpay_webhook_signature_validation(fake_env):
    client = TestClient(main.app)
    body = json.dumps({"payload": {"payment": {"entity": {"id": "pay_001"}}}}).encode("utf-8")

    bad_resp = client.post(
        "/api/billing/razorpay/webhook",
        content=body,
        headers={"X-Razorpay-Signature": "invalid"},
    )
    assert bad_resp.status_code == 403

    good_sig = hmac.new(b"rzp_whs_test_secret", body, hashlib.sha256).hexdigest()
    good_resp = client.post(
        "/api/billing/razorpay/webhook",
        content=body,
        headers={"X-Razorpay-Signature": good_sig},
    )
    assert good_resp.status_code == 200
    assert good_resp.json()["event_id"] == "pay_001"


def test_send_and_verify_otp_works_and_rate_limits(fake_env, monkeypatch):
    sent_codes = []

    class _FakeSMTP:
        def __init__(self, host, port, timeout=None):
            self.host = host
            self.port = port
            self.timeout = timeout

        def ehlo(self):
            return (250, b"ok")

        def starttls(self, context=None):
            return (220, b"ready")

        def login(self, username, password):
            return (235, b"auth ok")

        def send_message(self, msg, from_addr=None, to_addrs=None):
            for part in msg.walk():
                if part.get_content_type() == "text/html":
                    sent_codes.append(part.get_content())
            return {}

        def quit(self):
            return (221, b"bye")

        def close(self):
            return None

    monkeypatch.setattr(email_service.smtplib, "SMTP", _FakeSMTP)
    monkeypatch.setattr(
        auth_otp.secrets,
        "randbelow",
        lambda n: 123456,
    )

    client = TestClient(main.app)
    resp = client.post("/api/send-otp", json={"email": "bpharm@example.com"})
    assert resp.status_code == 200
    assert len(sent_codes) == 1

    # Wrong OTP increments attempts
    wrong = client.post(
        "/api/verify-otp", json={"email": "bpharm@example.com", "code": "000000"}
    )
    assert wrong.status_code == 400

    # Correct OTP returns verification_token
    ok = client.post(
        "/api/verify-otp", json={"email": "bpharm@example.com", "code": "123456"}
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["email"] == "bpharm@example.com"
    assert "verification_token" in body

    # IP rate limit triggers after 5 send-otp requests within 10 minutes
    for idx in range(4):
        r = client.post("/api/send-otp", json={"email": f"user{idx}@example.com"})
        assert r.status_code == 200
    blocked = client.post("/api/send-otp", json={"email": "user99@example.com"})
    assert blocked.status_code == 429


def test_cors_and_security_headers(fake_env):
    client = TestClient(main.app)
    allowed_resp = client.get("/", headers={"Origin": "http://localhost:5173"})
    assert allowed_resp.status_code == 200
    assert allowed_resp.headers.get("access-control-allow-origin") == "http://localhost:5173"
    assert allowed_resp.headers.get("x-content-type-options") == "nosniff"
    assert allowed_resp.headers.get("x-frame-options") == "DENY"

    evil_resp = client.get("/", headers={"Origin": "https://evil.example.com"})
    assert evil_resp.headers.get("access-control-allow-origin") is None


def test_skill_tree_copy_does_not_mutate_global_and_xp_rolls_over():
    tree_a = rpg_data.get_skill_tree_copy("B.Pharm (Bachelor of Pharmacy)")
    tree_a["nodes"]["node_1"]["completed"] = True
    assert (
        rpg_data.STREAM_SKILL_TREES["B.Pharm (Bachelor of Pharmacy)"]["nodes"]["node_1"]["completed"]
        is False
    )

    player = {"xp": 950, "level": 1, "coins": 0, "streak": 1, "isPremium": False, "energy": 50}
    xp_gained, _ = rpg_router._apply_xp_and_coins(player, base_score=9999, energy_cost=10)
    # Score clamped to 100 -> max 200 XP -> 950 + 200 = 1150 -> level 2 with 150 XP
    assert xp_gained == 200
    assert player["level"] == 2
    assert player["xp"] == 150
    assert player["energy"] == 40
