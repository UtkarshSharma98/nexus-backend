"""UV EdTech FastAPI Application Entry Point (Phase 0 Foundation)."""

from contextlib import asynccontextmanager
import logging
import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

from app.core.clients import init_firebase
from app.core.config import get_settings
from app.core.database import close_mongo_connection, connect_to_mongo
from app.core.security import SecurityHeadersMiddleware
from app.legacy.rpg_router import router as legacy_rpg_router
from app.routers.auth_otp import router as auth_otp_router
from app.routers.billing import router as billing_router
from app.routers.cms import router as cms_router
from app.routers.curriculum import router as curriculum_router
from app.routers.health import router as health_router
from app.routers.identity import router as identity_router
from app.routers.practice import router as practice_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("uv_edtech.main")

settings = get_settings()
init_firebase()


@asynccontextmanager
async def lifespan(application: FastAPI):
    try:
        await connect_to_mongo(verify_ping=False)
    except Exception as exc:
        logger.warning("MongoDB startup connection deferred: %s", type(exc).__name__)
    yield
    await close_mongo_connection()


app = FastAPI(title=settings.app_name, lifespan=lifespan)

app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

app.include_router(health_router)
app.include_router(auth_otp_router)
app.include_router(identity_router)
app.include_router(curriculum_router)
app.include_router(cms_router)
app.include_router(practice_router)
app.include_router(billing_router)
if settings.legacy_rpg_routes_enabled:
    app.include_router(legacy_rpg_router)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
