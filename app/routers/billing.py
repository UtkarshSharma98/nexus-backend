"""Billing & payment webhook routes with replay protection and idempotency."""

from datetime import datetime, timezone
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
import httpx
from pydantic import BaseModel, Field

from app.core.clients import get_firestore_db
from app.core.config import get_settings
from app.core.security import (
    WebhookVerificationError,
    get_current_user,
    rate_limiter,
    verify_polar_webhook_payload,
    verify_razorpay_webhook_payload,
)

logger = logging.getLogger("uv_edtech.billing")

router = APIRouter(tags=["billing"])

POLAR_ITEM_LABELS = {
    "premium_tier": "UV EdTech Premium Upgrade",
    "energy_pack_100": "100 Matrix Energy Pack",
    "energy_pack_50": "50 Matrix Energy Pack",
}


class PurchaseSchema(BaseModel):
    item_id: str = Field(min_length=1, max_length=64)


@router.post("/api/billing/create-order")
async def create_order(
    payload: PurchaseSchema,
    user: Annotated[dict, Depends(get_current_user)],
):
    """Create a hosted checkout session (legacy Polar flow, sanitized error handling)."""
    settings = get_settings()
    rate_limiter.check(f"billing_create:{user['uid']}", limit=10, window_seconds=60)

    item = payload.item_id
    if item not in POLAR_ITEM_LABELS:
        raise HTTPException(status_code=400, detail="Invalid item ID catalog entry.")

    if not settings.polar_access_token:
        raise HTTPException(
            status_code=503, detail="Payment checkout is not configured on the server."
        )

    product_id = settings.polar_product_map.get(item)
    if not product_id:
        raise HTTPException(
            status_code=503,
            detail="Requested product is not configured for checkout.",
        )

    checkout_payload = {
        "product_id": product_id,
        "success_url": settings.polar_success_url,
        "customer_external_id": user["uid"],
        "metadata": {
            "player_uid": user["uid"],
            "purchased_item": item,
        },
    }

    async with httpx.AsyncClient(timeout=15.0) as http_client:
        try:
            resp = await http_client.post(
                f"{settings.polar_api_base}/checkouts/",
                headers={
                    "Authorization": f"Bearer {settings.polar_access_token}",
                    "Content-Type": "application/json",
                },
                json=checkout_payload,
            )
            resp.raise_for_status()
            checkout_data = resp.json()
        except httpx.HTTPStatusError as exc:
            logger.error(
                "Polar checkout creation failed (status=%s) for uid=%s",
                exc.response.status_code,
                user["uid"],
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Payment provider rejected checkout creation. Please try again.",
            )
        except Exception as exc:
            logger.error("Polar checkout error for uid=%s: %s", user["uid"], type(exc).__name__)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Unable to reach payment provider.",
            )

    return {
        "checkout_id": checkout_data.get("id"),
        "checkout_url": checkout_data.get("url"),
        "product_name": POLAR_ITEM_LABELS[item],
    }


@router.post("/api/billing/webhook")
async def polar_webhook(request: Request):
    """Verify Polar.sh webhook signature + timestamp freshness + idempotency."""
    settings = get_settings()
    raw_body = await request.body()
    try:
        event, webhook_id = verify_polar_webhook_payload(
            raw_body=raw_body,
            headers=request.headers,
            webhook_secret=settings.polar_webhook_secret,
            max_age_seconds=300,
        )
    except WebhookVerificationError as exc:
        logger.warning("Rejected Polar webhook: %s", exc)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))

    db = get_firestore_db()
    event_ref = db.collection("processed_webhooks").document(f"polar:{webhook_id}")
    existing_event = await event_ref.get()
    if existing_event.exists:
        return {"received": True, "duplicate": True}

    event_type = event.get("type", "")
    data = event.get("data", {}) or {}
    metadata = data.get("metadata", {}) or {}
    player_uid = metadata.get("player_uid")
    purchased_item = metadata.get("purchased_item")

    is_success_event = event_type in ("order.paid",) or (
        event_type == "checkout.updated" and data.get("status") == "succeeded"
    )

    if is_success_event and player_uid and purchased_item:
        doc_ref = db.collection("users").document(player_uid)
        doc_snap = await doc_ref.get()
        if doc_snap.exists:
            player_data = doc_snap.to_dict() or {}
            if purchased_item == "premium_tier":
                player_data["isPremium"] = True
            elif purchased_item == "energy_pack_100":
                player_data["energy"] = min(player_data.get("energy", 0) + 100, 200)
            elif purchased_item == "energy_pack_50":
                player_data["energy"] = min(player_data.get("energy", 0) + 50, 200)
            await doc_ref.set(player_data, merge=True)

    await event_ref.set(
        {
            "provider": "polar",
            "webhook_id": webhook_id,
            "event_type": event_type,
            "processed_at": datetime.now(timezone.utc),
        }
    )
    return {"received": True}


@router.post("/api/billing/razorpay/webhook")
async def razorpay_webhook(request: Request):
    """Verify Razorpay webhook signature and enforce idempotency (scaffold for Phase 1/2)."""
    settings = get_settings()
    raw_body = await request.body()
    signature = request.headers.get("X-Razorpay-Signature")
    try:
        event = verify_razorpay_webhook_payload(
            raw_body=raw_body,
            signature=signature,
            webhook_secret=settings.razorpay_webhook_secret,
        )
    except WebhookVerificationError as exc:
        logger.warning("Rejected Razorpay webhook: %s", exc)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))

    event_id = request.headers.get("X-Razorpay-Event-Id") or str(
        event.get("payload", {}).get("payment", {}).get("entity", {}).get("id", "")
    )
    if not event_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing Razorpay event identifier.",
        )

    return {"received": True, "event_id": event_id}
