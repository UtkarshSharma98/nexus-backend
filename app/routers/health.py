"""Liveness and MongoDB readiness health-check endpoints."""

from fastapi import APIRouter, HTTPException, status

from app.core.database import (
    DatabaseNotConfiguredError,
    DatabaseError,
    ping_mongo,
)

router = APIRouter(tags=["health"])


@router.get("/")
async def root_status():
    return {"status": "online", "system": "UV EdTech Core"}


@router.get("/health/live")
async def health_live():
    return {"status": "alive", "service": "UV EdTech Core"}


@router.get("/health/ready")
async def health_ready():
    try:
        db_status = await ping_mongo()
        return {"status": "ready", "database": db_status}
    except DatabaseNotConfiguredError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"status": "not_ready", "database": {"status": "not_configured"}},
        )
    except DatabaseError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"status": "not_ready", "database": {"status": "unavailable"}},
        )
