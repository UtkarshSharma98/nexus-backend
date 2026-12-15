"""Managed lazy/singleton clients for Firebase/Firestore and Gemini SDK."""

import logging
from typing import Any

import firebase_admin
from firebase_admin import credentials, firestore_async
from google import genai

from app.core.config import get_settings

logger = logging.getLogger("uv_edtech.clients")

_firestore_client: Any = None
_gemini_client: genai.Client | None = None


def init_firebase() -> None:
    """Initialize Firebase Admin SDK once if credentials exist."""
    if firebase_admin._apps:
        return
    settings = get_settings()
    cred_path = settings.resolved_firebase_credentials_path
    if not cred_path.exists():
        logger.warning(
            "Firebase credentials file not found at %s; Firebase Admin not initialized.",
            cred_path.name,
        )
        return
    cred = credentials.Certificate(str(cred_path))
    firebase_admin.initialize_app(cred)


def get_firestore_db() -> Any:
    """Return initialized async Firestore client (lazy-initializing Firebase if needed)."""
    global _firestore_client
    if _firestore_client is None:
        init_firebase()
        _firestore_client = firestore_async.client()
    return _firestore_client


def get_gemini_client() -> genai.Client:
    """Return cached Google GenAI client configured with GEMINI_API_KEY."""
    global _gemini_client
    if _gemini_client is None:
        settings = get_settings()
        if settings.gemini_api_key:
            _gemini_client = genai.Client(api_key=settings.gemini_api_key)
        else:
            _gemini_client = genai.Client()
    return _gemini_client
