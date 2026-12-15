"""Contained legacy RPG routes preserved for recoverability during Phase 0."""

import asyncio
from datetime import datetime, timezone
import json
import logging
import re
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from app.core.clients import get_firestore_db, get_gemini_client
from app.core.security import get_current_user, rate_limiter
from app.legacy.rpg_data import (
    STREAM_SKILL_TREES,
    determine_rpg_class,
    get_skill_tree_copy,
)

logger = logging.getLogger("uv_edtech.legacy_rpg")

router = APIRouter(tags=["legacy-rpg-contained"])

GENERIC_AGENT_NAMES = {"Recruit Agent", "Unknown Agent", "Unknown Operator", ""}
ITEM_PRICES = {
    "memory_book": 500,
    "energy_drink": 200,
    "brain_booster": 1200,
    "streak_shield": 1500,
}


# --- VALIDATION SCHEMAS ---


class PlayerStatsSchema(BaseModel):
    xp: int
    level: int
    coins: int
    gems: int
    energy: int
    isPremium: bool
    streak: int
    agent_name: str = "Unknown Agent"
    avatar_icon: str = "fa-user-ninja"
    theme_color: str = "#00f0ff"
    last_login: str = ""
    inventory: dict[str, int] = {
        "memory_book": 0,
        "energy_drink": 1,
        "brain_booster": 0,
        "streak_shield": 0,
    }
    stream: str = "10th Standard (Boards Prep)"
    agent_class: str = "Initiate Operator"
    skill_tree: dict | None = None
    completed_missions: list[str] = []


class SafeProfileUpdateSchema(BaseModel):
    """Strict allowlist for client-writable profile display fields only."""

    model_config = ConfigDict(extra="forbid")

    agent_name: str | None = Field(default=None, min_length=2, max_length=50)
    avatar_icon: str | None = Field(
        default=None, min_length=2, max_length=40, pattern=r"^[a-zA-Z0-9_-]+$"
    )
    theme_color: str | None = Field(
        default=None, pattern=r"^#[0-9a-fA-F]{6}$"
    )


class CombatActionSchema(BaseModel):
    enemy_name: str = Field(min_length=1, max_length=120)
    action_submitted: str = Field(min_length=1, max_length=1000)


class StudyTopicSchema(BaseModel):
    topic: str = Field(min_length=1, max_length=200)


class UpdateStreamSchema(BaseModel):
    stream: str = Field(min_length=1, max_length=120)


class EnergyPurchaseSchema(BaseModel):
    pack_id: str = Field(min_length=1, max_length=64)


class FriendRequestSchema(BaseModel):
    target_agent_name: str = Field(min_length=1, max_length=50)


class BuyItemSchema(BaseModel):
    item_id: str = Field(min_length=1, max_length=64)


class UseItemSchema(BaseModel):
    item_id: str = Field(min_length=1, max_length=64)


class UnlockNodeSchema(BaseModel):
    node_id: str = Field(min_length=1, max_length=32, pattern=r"^node_\d+$")


class CompleteMissionSchema(BaseModel):
    mission_id: str = Field(min_length=1, max_length=100)


class StudyMaterialRequestSchema(BaseModel):
    node_id: str = Field(min_length=1, max_length=32, pattern=r"^node_\d+$")


class MCQOption(BaseModel):
    key: str
    text: str


class MCQResponseSchema(BaseModel):
    question: str
    options: list[MCQOption]
    correct_key: str
    cyber_explanation: str


class FlashcardResponseSchema(BaseModel):
    front_prompt: str
    back_codename: str
    operational_summary: str
    is_revealed: bool = False


class MemoryCardPair(BaseModel):
    id: str
    term: str
    definition: str


class MemoryCardResponseSchema(BaseModel):
    pairs: list[MemoryCardPair]


# --- HELPERS ---


def _apply_xp_and_coins(
    player_data: dict, base_score: int, energy_cost: int = 0
) -> tuple[int, int]:
    """Compute streak-multiplied XP/coins and handle multi-level overflow safely."""
    clamped_score = max(0, min(100, base_score))
    streak_tier = max(1, int(player_data.get("streak", 1)))
    multiplier = 1.0 + min((streak_tier - 1) * 0.05, 0.50)
    xp_gained = int((clamped_score * 2) * multiplier)
    coins_gained = int((clamped_score / 2) * multiplier)

    current_xp = max(0, int(player_data.get("xp", 0))) + xp_gained
    current_level = max(1, int(player_data.get("level", 1)))
    while current_xp >= current_level * 1000:
        current_xp -= current_level * 1000
        current_level += 1

    player_data["xp"] = current_xp
    player_data["level"] = current_level
    player_data["coins"] = max(0, int(player_data.get("coins", 0))) + coins_gained
    if energy_cost > 0 and not player_data.get("isPremium", False):
        player_data["energy"] = max(int(player_data.get("energy", 100)) - energy_cost, 0)
    return xp_gained, coins_gained


async def _generate_gemini_text(prompt: str) -> str:
    """Invoke synchronous Gemini SDK safely off the asyncio event loop."""
    client = get_gemini_client()
    response = await asyncio.to_thread(
        client.models.generate_content,
        model="gemini-2.5-flash",
        contents=prompt,
    )
    return (response.text or "").strip()


def _strip_json_fences(raw_text: str) -> str:
    cleaned = raw_text.strip()
    if cleaned.startswith("```json"):
        cleaned = cleaned[7:]
    elif cleaned.startswith("```"):
        cleaned = cleaned[3:]
    if cleaned.endswith("```"):
        cleaned = cleaned[:-3]
    return cleaned.strip()


# --- CONTAINED / DISABLED VULNERABLE ENDPOINTS ---


@router.post("/api/store/activate-premium")
async def activate_premium_license(
    user: Annotated[dict, Depends(get_current_user)],
):
    """CONTAINED: Client requests cannot self-grant premium entitlements."""
    logger.warning("Blocked direct activate-premium attempt by uid=%s", user.get("uid"))
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Direct client premium activation is disabled. Entitlements are granted only via verified payment webhooks.",
    )


@router.post("/api/store/buy-energy")
async def purchase_energy_pack(
    payload: EnergyPurchaseSchema,
    user: Annotated[dict, Depends(get_current_user)],
):
    """CONTAINED: Client requests cannot self-grant unverified energy packs."""
    logger.warning(
        "Blocked direct unverified buy-energy attempt (%s) by uid=%s",
        payload.pack_id,
        user.get("uid"),
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Direct unverified energy grants are disabled. Complete checkout via the verified billing flow.",
    )


@router.post("/api/missions/complete")
async def complete_mission(
    payload: CompleteMissionSchema,
    user: Annotated[dict, Depends(get_current_user)],
):
    """CONTAINED: Arbitrary client mission strings cannot mint rewards."""
    logger.warning(
        "Blocked unverified mission completion (%s) by uid=%s",
        payload.mission_id,
        user.get("uid"),
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Direct client mission completion is disabled. Progress is recorded server-side.",
    )


# --- SECURED PROFILE & GAMEPLAY ENDPOINTS ---


@router.get("/api/player", response_model=PlayerStatsSchema)
async def get_player_stats(user: Annotated[dict, Depends(get_current_user)]):
    db = get_firestore_db()
    uid = user["uid"]
    doc_ref = db.collection("users").document(uid)
    doc_snap = await doc_ref.get()
    current_time_str = datetime.now(timezone.utc).isoformat()

    if doc_snap.exists:
        player_data = doc_snap.to_dict() or {}
        last_login_str = player_data.get("last_login", "")
        current_streak = player_data.get("streak", 1)

        if last_login_str:
            try:
                last_login = datetime.fromisoformat(last_login_str)
                if last_login.tzinfo is None:
                    last_login = last_login.replace(tzinfo=timezone.utc)
                now = datetime.now(timezone.utc)
                hours_passed = (now - last_login).total_seconds() / 3600
                if hours_passed >= 48:
                    current_streak = 1
                elif 24 <= hours_passed < 48:
                    current_streak += 1
            except Exception as time_err:
                logger.warning("Time validation error for uid=%s: %s", uid, time_err)

        player_data.setdefault(
            "inventory",
            {"memory_book": 0, "energy_drink": 1, "brain_booster": 0, "streak_shield": 0},
        )
        player_data.setdefault("stream", "10th Standard (Boards Prep)")
        player_data.setdefault("completed_missions", [])

        user_stream = player_data["stream"]
        current_tree = player_data.get("skill_tree") or {}
        expected_sector = STREAM_SKILL_TREES.get(
            user_stream, STREAM_SKILL_TREES["10th Standard (Boards Prep)"]
        )["sector_name"]

        if "skill_tree" not in player_data or current_tree.get("sector_name") != expected_sector:
            player_data["skill_tree"] = get_skill_tree_copy(user_stream)

        player_data["agent_class"] = determine_rpg_class(user_stream)
        player_data["streak"] = current_streak
        player_data["last_login"] = current_time_str

        await doc_ref.set(player_data, merge=True)
        return player_data

    default_stream = "10th Standard (Boards Prep)"
    default_stats = {
        "xp": 0,
        "level": 1,
        "coins": 0,
        "gems": 0,
        "energy": 100,
        "isPremium": False,
        "streak": 1,
        "agent_name": "Recruit Agent",
        "avatar_icon": "fa-user-ninja",
        "theme_color": "#00f0ff",
        "last_login": current_time_str,
        "inventory": {"memory_book": 0, "energy_drink": 1, "brain_booster": 0, "streak_shield": 0},
        "stream": default_stream,
        "agent_class": "Initiate Operator",
        "skill_tree": get_skill_tree_copy(default_stream),
        "completed_missions": [],
    }
    await doc_ref.set(default_stats)
    return default_stats


@router.post("/api/player/sync")
async def sync_player_stats(
    profile_patch: SafeProfileUpdateSchema,
    user: Annotated[dict, Depends(get_current_user)],
):
    """CONTAINED: Only allows cosmetic profile fields; rejects xp/coins/level/isPremium."""
    db = get_firestore_db()
    uid = user["uid"]
    updates = profile_patch.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No updatable profile fields supplied.",
        )

    doc_ref = db.collection("users").document(uid)
    await doc_ref.set(updates, merge=True)
    return {"message": "Profile display settings updated.", "updated_fields": list(updates.keys())}


@router.post("/api/player/update-stream")
async def update_player_stream(
    payload: UpdateStreamSchema,
    user: Annotated[dict, Depends(get_current_user)],
):
    if payload.stream not in STREAM_SKILL_TREES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported academic stream selection.",
        )
    db = get_firestore_db()
    uid = user["uid"]
    doc_ref = db.collection("users").document(uid)
    calculated_class = determine_rpg_class(payload.stream)
    new_skill_tree = get_skill_tree_copy(payload.stream)

    await doc_ref.set(
        {
            "stream": payload.stream,
            "agent_class": calculated_class,
            "skill_tree": new_skill_tree,
        },
        merge=True,
    )
    return {
        "message": f"Core domain alignment altered to {payload.stream}.",
        "unlocked_class": calculated_class,
    }


@router.post("/api/combat/analyze")
async def process_combat_encounter(
    action_data: CombatActionSchema,
    user: Annotated[dict, Depends(get_current_user)],
):
    rate_limiter.check(f"ai_combat:{user['uid']}", limit=15, window_seconds=60)
    db = get_firestore_db()
    uid = user["uid"]
    doc_ref = db.collection("users").document(uid)
    doc_snap = await doc_ref.get()
    if not doc_snap.exists:
        raise HTTPException(status_code=404, detail="Player data stream missing.")
    player_data = doc_snap.to_dict() or {}

    if not player_data.get("isPremium", False) and player_data.get("energy", 100) < 10:
        raise HTTPException(status_code=400, detail="Insufficient action energy.")

    agent_class_title = player_data.get("agent_class", "Freelance Operator")
    prompt_context = (
        "You are the combat judge for a retro cyberpunk study RPG. "
        f"The player is a subclass layer archetype of '{agent_class_title}' fighting a specialized sector boss threat: '{action_data.enemy_name}'. "
        f"They submitted this action context or academic verification strategy statement: '{action_data.action_submitted}'. "
        "Determine if they succeeded or failed. Provide a dramatic text battle output flavor text packed with high-tech cyberpunk terminology. "
        "End your response with exactly: 'SCORE: <0 to 100>' indicating action efficacy."
    )

    try:
        ai_response_text = await _generate_gemini_text(prompt_context)
    except Exception as gemini_err:
        logger.warning("Gemini combat fallback activated for uid=%s: %s", uid, type(gemini_err).__name__)
        ai_response_text = (
            "NEXUS SAFEGUARD ACTIVE: Due to temporary AI shielding, your terminal "
            f"simulated a tactical maneuver against '{action_data.enemy_name}'.\n"
            "SCORE: 75"
        )

    calculated_score = 50
    match = re.search(r"SCORE:\s*(\d{1,3})", ai_response_text)
    if match:
        calculated_score = max(0, min(100, int(match.group(1))))

    xp_gained, coins_gained = _apply_xp_and_coins(player_data, calculated_score, energy_cost=10)
    await doc_ref.set(player_data)
    return {
        "battle_log": ai_response_text.split("SCORE:")[0].strip(),
        "score": calculated_score,
        "rewards": {"xp": xp_gained, "coins": coins_gained},
        "updated_player": player_data,
    }


@router.post("/api/study/explain")
async def process_study_module(
    payload: StudyTopicSchema,
    user: Annotated[dict, Depends(get_current_user)],
):
    rate_limiter.check(f"ai_study:{user['uid']}", limit=20, window_seconds=60)
    db = get_firestore_db()
    uid = user["uid"]
    doc_ref = db.collection("users").document(uid)
    doc_snap = await doc_ref.get()
    if not doc_snap.exists:
        raise HTTPException(status_code=404, detail="Player data stream missing.")
    player_data = doc_snap.to_dict() or {}

    if not player_data.get("isPremium", False) and player_data.get("energy", 100) < 5:
        raise HTTPException(status_code=400, detail="Insufficient action energy to study.")

    player_stream = player_data.get("stream", "10th Standard (Boards Prep)")
    agent_class_title = player_data.get("agent_class", "Freelance Operator")

    prompt_context = (
        f"You are an expert retro cyberpunk AI mentor tutor coaching a user whose class role is '{agent_class_title}'. "
        f"They are specializing in the Indian education track field of {player_stream}. "
        f"Explain the following study topic thoroughly within the logical framing parameters of {player_stream}: '{payload.topic}'. "
        "Provide a clear, engaging breakdown of the concept using real-world or academic domain problems relative to this field, "
        "and conclude with a quick 1-question check for understanding."
    )

    try:
        ai_explanation = await _generate_gemini_text(prompt_context)
    except Exception as gemini_err:
        logger.warning("Gemini study explanation fallback activated for uid=%s: %s", uid, type(gemini_err).__name__)
        ai_explanation = (
            "### [NEXUS COMPENDIUM ARCHIVE ACTIVE - LOCAL MODULE LOADED]\n\n"
            f"Here is an offline reference outline for: **{payload.topic}** within **{player_stream}**.\n"
            "Live AI uplink is temporarily unavailable. Review your core definitions and key formulas for this topic."
        )

    xp_gained, coins_gained = _apply_xp_and_coins(player_data, base_score=80, energy_cost=5)
    await doc_ref.set(player_data)
    return {
        "explanation": ai_explanation,
        "rewards": {"xp": xp_gained, "coins": coins_gained},
        "updated_player": player_data,
    }


@router.get("/api/leaderboard")
async def get_global_leaderboard(user: Annotated[dict, Depends(get_current_user)]):
    db = get_firestore_db()
    try:
        leaderboard_query = (
            db.collection("users")
            .order_by("level", direction="DESCENDING")
            .order_by("xp", direction="DESCENDING")
            .limit(10)
        )
        docs = await leaderboard_query.get()
        rankings = []
        for index, doc in enumerate(docs):
            data = doc.to_dict() or {}
            rankings.append(
                {
                    "rank": index + 1,
                    "agent_name": data.get("agent_name", "Unknown Operator"),
                    "avatar_icon": data.get("avatar_icon", "fa-user-ninja"),
                    "theme_color": data.get("theme_color", "#00f0ff"),
                    "level": data.get("level", 1),
                    "xp": data.get("xp", 0),
                }
            )
        return rankings
    except Exception as exc:
        logger.exception("Leaderboard query failed for uid=%s: %s", user.get("uid"), exc)
        raise HTTPException(
            status_code=500, detail="Failed to query network scoreboard records."
        )


@router.post("/api/social/request")
async def send_friend_request(
    payload: FriendRequestSchema,
    user: Annotated[dict, Depends(get_current_user)],
):
    db = get_firestore_db()
    sender_uid = user["uid"]
    target_name = payload.target_agent_name.strip()
    if target_name in GENERIC_AGENT_NAMES:
        raise HTTPException(
            status_code=400,
            detail="Cannot send friend request to an unset default agent name.",
        )

    users_ref = db.collection("users")
    target_docs = await users_ref.where("agent_name", "==", target_name).limit(2).get()
    if not target_docs:
        raise HTTPException(status_code=404, detail="Target Agent not found in the network matrix.")
    if len(target_docs) > 1:
        raise HTTPException(
            status_code=409,
            detail="Multiple users share that agent name; unique handle required.",
        )

    target_uid = target_docs[0].id
    if sender_uid == target_uid:
        raise HTTPException(status_code=400, detail="Cannot establish an uplink with your own node.")

    sender_doc = await users_ref.document(sender_uid).get()
    sender_data = (sender_doc.to_dict() or {}) if sender_doc.exists else {}
    target_data = target_docs[0].to_dict() or {}

    await users_ref.document(target_uid).collection("friends").document(sender_uid).set(
        {
            "uid": sender_uid,
            "agent_name": sender_data.get("agent_name", "Unknown Operator"),
            "avatar_icon": sender_data.get("avatar_icon", "fa-user-ninja"),
            "theme_color": sender_data.get("theme_color", "#00f0ff"),
            "status": "pending_incoming",
        }
    )
    await users_ref.document(sender_uid).collection("friends").document(target_uid).set(
        {
            "uid": target_uid,
            "agent_name": target_name,
            "avatar_icon": target_data.get("avatar_icon", "fa-user-ninja"),
            "theme_color": target_data.get("theme_color", "#00f0ff"),
            "status": "pending_outgoing",
        }
    )
    return {"message": f"Uplink request transmitted to {target_name}."}


@router.post("/api/social/accept")
async def accept_friend_request(
    payload: FriendRequestSchema,
    user: Annotated[dict, Depends(get_current_user)],
):
    """CONTAINED: Verifies an authentic pending_incoming request before connecting."""
    db = get_firestore_db()
    current_uid = user["uid"]
    target_name = payload.target_agent_name.strip()
    if target_name in GENERIC_AGENT_NAMES:
        raise HTTPException(status_code=400, detail="Invalid target agent name.")

    users_ref = db.collection("users")
    target_docs = await users_ref.where("agent_name", "==", target_name).limit(2).get()
    if not target_docs:
        raise HTTPException(status_code=404, detail="Target Agent lost to the network.")
    if len(target_docs) > 1:
        raise HTTPException(status_code=409, detail="Ambiguous target agent name.")
    target_uid = target_docs[0].id

    incoming_ref = users_ref.document(current_uid).collection("friends").document(target_uid)
    incoming_snap = await incoming_ref.get()
    if not incoming_snap.exists:
        raise HTTPException(status_code=404, detail="No pending friend request from this user.")

    incoming_data = incoming_snap.to_dict() or {}
    if incoming_data.get("status") != "pending_incoming":
        raise HTTPException(
            status_code=403,
            detail="Cannot accept connection without an incoming pending request.",
        )

    await incoming_ref.update({"status": "connected"})
    await users_ref.document(target_uid).collection("friends").document(current_uid).update(
        {"status": "connected"}
    )
    return {"message": f"Social matrix bridge established with {target_name}!"}


@router.get("/api/social/list")
async def get_friends_list(user: Annotated[dict, Depends(get_current_user)]):
    db = get_firestore_db()
    uid = user["uid"]
    friends_ref = db.collection("users").document(uid).collection("friends")
    docs = await friends_ref.get()
    return [doc.to_dict() for doc in docs]


@router.post("/api/store/buy-item")
async def purchase_inventory_item(
    payload: BuyItemSchema,
    user: Annotated[dict, Depends(get_current_user)],
):
    db = get_firestore_db()
    uid = user["uid"]
    doc_ref = db.collection("users").document(uid)
    doc_snap = await doc_ref.get()
    if not doc_snap.exists:
        raise HTTPException(status_code=404, detail="Player node missing.")
    player_data = doc_snap.to_dict() or {}

    item = payload.item_id
    if item not in ITEM_PRICES:
        raise HTTPException(status_code=400, detail="Item not found in database registry catalog.")

    item_cost = ITEM_PRICES[item]
    if player_data.get("coins", 0) < item_cost:
        raise HTTPException(status_code=400, detail="Insufficient coin reserves for transaction.")

    player_data["coins"] -= item_cost
    inventory = player_data.get("inventory", {})
    inventory[item] = inventory.get(item, 0) + 1
    player_data["inventory"] = inventory

    await doc_ref.set(player_data, merge=True)
    return {
        "message": f"Successfully acquired {item.replace('_', ' ').title()}!",
        "updated_player": player_data,
    }


@router.post("/api/inventory/consume")
async def consume_backpack_item(
    payload: UseItemSchema,
    user: Annotated[dict, Depends(get_current_user)],
):
    db = get_firestore_db()
    uid = user["uid"]
    doc_ref = db.collection("users").document(uid)
    doc_snap = await doc_ref.get()
    if not doc_snap.exists:
        raise HTTPException(status_code=404, detail="Player matrix dropped.")
    player_data = doc_snap.to_dict() or {}
    inventory = player_data.get("inventory", {})
    item = payload.item_id

    if inventory.get(item, 0) <= 0:
        raise HTTPException(status_code=400, detail="Item resource quantity exhausted.")

    if item == "energy_drink":
        player_data["energy"] = min(player_data.get("energy", 100) + 3, 100)
        execution_message = "Energy Drink consumed. Core energy cell boosted by +3 points."
    elif item == "brain_booster":
        execution_message = "Brain Booster initialized. Mental core state overclocked."
    elif item == "streak_shield":
        execution_message = "Streak Shield locked in. Safe-harbor matrix active for next check-in."
    elif item == "memory_book":
        execution_message = "Revision log initialized. Study recall index stabilized."
    else:
        raise HTTPException(status_code=400, detail="Unknown artifact identification sequence.")

    inventory[item] -= 1
    player_data["inventory"] = inventory

    await doc_ref.set(player_data, merge=True)
    return {"message": execution_message, "updated_player": player_data}


@router.post("/api/skills/unlock-node")
async def unlock_skill_tree_node(
    payload: UnlockNodeSchema,
    user: Annotated[dict, Depends(get_current_user)],
):
    db = get_firestore_db()
    uid = user["uid"]
    doc_ref = db.collection("users").document(uid)
    doc_snap = await doc_ref.get()
    if not doc_snap.exists:
        raise HTTPException(status_code=404, detail="Player entry dropped.")

    player_data = doc_snap.to_dict() or {}
    user_stream = player_data.get("stream", "10th Standard (Boards Prep)")
    user_tree = player_data.get("skill_tree") or get_skill_tree_copy(user_stream)
    nodes = user_tree.get("nodes", {})
    target_node = payload.node_id

    if target_node not in nodes:
        raise HTTPException(status_code=404, detail="Target map node coordinate missing.")

    node_data = nodes[target_node]
    if not node_data.get("unlocked", False):
        raise HTTPException(
            status_code=400,
            detail="Target sequence gate locked by parent process conditions.",
        )

    if node_data.get("completed", False):
        return {"message": "Node already fully synthesized.", "updated_player": player_data}

    required_mission = node_data.get("required_mission")
    if required_mission:
        completed_missions = player_data.get("completed_missions", [])
        if required_mission not in completed_missions:
            raise HTTPException(
                status_code=400,
                detail=f"Locked! Clear the mission objective milestone: '{required_mission.replace('_', ' ').title()}' to awaken this node.",
            )

    try:
        current_index = int(target_node.split("_")[-1])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid skill node identifier.") from exc

    nodes[target_node]["completed"] = True
    xp_earned = int(node_data["xp_reward"])

    next_node_id = f"node_{current_index + 1}"
    if next_node_id in nodes:
        nodes[next_node_id]["unlocked"] = True

    player_data["skill_tree"] = user_tree
    new_xp = int(player_data.get("xp", 0)) + xp_earned
    current_level = max(1, int(player_data.get("level", 1)))
    while new_xp >= current_level * 1000:
        new_xp -= current_level * 1000
        current_level += 1
    player_data["xp"] = new_xp
    player_data["level"] = current_level

    await doc_ref.set(player_data, merge=True)
    return {
        "message": f"Successfully completed {node_data['title']}!",
        "xp_earned": xp_earned,
        "updated_player": player_data,
    }


@router.post("/api/study/generate-mcq", response_model=MCQResponseSchema)
async def generate_stream_mcq(
    payload: StudyMaterialRequestSchema,
    user: Annotated[dict, Depends(get_current_user)],
):
    rate_limiter.check(f"ai_mcq:{user['uid']}", limit=20, window_seconds=60)
    db = get_firestore_db()
    uid = user["uid"]
    doc_snap = await db.collection("users").document(uid).get()
    if not doc_snap.exists:
        raise HTTPException(status_code=404, detail="Player entry dropped.")

    player_data = doc_snap.to_dict() or {}
    user_stream = player_data.get("stream", "10th Standard (Boards Prep)")
    nodes = get_skill_tree_copy(user_stream).get("nodes", {})
    topic_title = nodes.get(payload.node_id, {}).get("title", "Core System Operations")

    prompt = (
        "You are a terminal matrix testing engine for a retro-cyberpunk educational game.\n"
        f"Generate exactly one high-quality Multiple Choice Question (MCQ) suited specifically for the academic level of: '{user_stream}'.\n"
        f"The question MUST focus directly on the concept: '{topic_title}'.\n"
        "You MUST respond ONLY with a raw JSON object containing exactly these fields:\n"
        "{\n"
        '  "question": "The question text",\n'
        '  "options": [\n'
        '    {"key": "A", "text": "First option"},\n'
        '    {"key": "B", "text": "Second option"},\n'
        '    {"key": "C", "text": "Third option"},\n'
        '    {"key": "D", "text": "Fourth option"}\n'
        "  ],\n"
        '  "correct_key": "A",\n'
        '  "cyber_explanation": "A concise explanation detailing why the key is correct."\n'
        "}\n"
        "Do not include markdown codeblocks, prefix text, or trailing symbols."
    )

    try:
        raw_text = await _generate_gemini_text(prompt)
        return json.loads(_strip_json_fences(raw_text))
    except Exception as exc:
        logger.warning("MCQ fallback activated for uid=%s: %s", uid, type(exc).__name__)
        return {
            "question": f"In the academic scope of {user_stream}, which core parameter governs '{topic_title}'?",
            "options": [
                {"key": "A", "text": "Alternative operational masking and static structural bounds."},
                {"key": "B", "text": "Functional synthesis alignment parameters regulating core vectors."},
                {"key": "C", "text": "Dynamic buffering modules overriding system compilation lag."},
                {"key": "D", "text": "Isotopic scale metrics and metadata distribution matrices."},
            ],
            "correct_key": "B",
            "cyber_explanation": f"Understanding '{topic_title}' under {user_stream} requires tracking functional component alignment.",
        }


@router.post("/api/study/generate-flashcard", response_model=FlashcardResponseSchema)
async def generate_stream_flashcard(
    payload: StudyMaterialRequestSchema,
    user: Annotated[dict, Depends(get_current_user)],
):
    rate_limiter.check(f"ai_flashcard:{user['uid']}", limit=20, window_seconds=60)
    db = get_firestore_db()
    uid = user["uid"]
    doc_snap = await db.collection("users").document(uid).get()
    if not doc_snap.exists:
        raise HTTPException(status_code=404, detail="Player entry dropped.")

    player_data = doc_snap.to_dict() or {}
    user_stream = player_data.get("stream", "10th Standard (Boards Prep)")
    topic_title = get_skill_tree_copy(user_stream).get("nodes", {}).get(
        payload.node_id, {}
    ).get("title", "Core System Operations")

    prompt = (
        f"Create an educational flashcard for a student studying: '{user_stream}' targeting the specific concept: '{topic_title}'.\n"
        "You MUST respond ONLY with a raw JSON object containing exactly these fields:\n"
        "{\n"
        '  "front_prompt": "The query, term, or question statement on the front of the flashcard",\n'
        '  "back_codename": "The exact direct code name answer or solution core phrase",\n'
        '  "operational_summary": "A short contextual description summarizing the core operation."\n'
        "}\n"
        "Do not include markdown codeblocks or extra symbols."
    )

    try:
        raw_text = await _generate_gemini_text(prompt)
        data = json.loads(_strip_json_fences(raw_text))
        data["is_revealed"] = False
        return data
    except Exception as exc:
        logger.warning("Flashcard fallback activated for uid=%s: %s", uid, type(exc).__name__)
        return {
            "front_prompt": f"What variable regulates core constraints within '{topic_title}'?",
            "back_codename": "Matrix Boundary Parameters",
            "operational_summary": f"Initial baselines inside '{topic_title}' allocate structural parameters consistently.",
            "is_revealed": False,
        }


@router.post("/api/study/generate-memory-cards", response_model=MemoryCardResponseSchema)
async def generate_stream_memory_cards(
    payload: StudyMaterialRequestSchema,
    user: Annotated[dict, Depends(get_current_user)],
):
    rate_limiter.check(f"ai_memory:{user['uid']}", limit=20, window_seconds=60)
    db = get_firestore_db()
    uid = user["uid"]
    doc_snap = await db.collection("users").document(uid).get()
    if not doc_snap.exists:
        raise HTTPException(status_code=404, detail="Player entry dropped.")

    player_data = doc_snap.to_dict() or {}
    user_stream = player_data.get("stream", "10th Standard (Boards Prep)")
    topic_title = get_skill_tree_copy(user_stream).get("nodes", {}).get(
        payload.node_id, {}
    ).get("title", "Core System Operations")

    prompt = (
        "Generate exactly 4 matching pairs of educational technical terms and definitions suitable for a memory/match card game.\n"
        f"Academic Field/Stream: '{user_stream}'. Specific Sub-topic focus: '{topic_title}'.\n"
        "You MUST respond ONLY with a raw JSON object matching this exact shape:\n"
        "{\n"
        '  "pairs": [\n'
        '    {"id": "1", "term": "Term A", "definition": "Definition for A"},\n'
        '    {"id": "2", "term": "Term B", "definition": "Definition for B"},\n'
        '    {"id": "3", "term": "Term C", "definition": "Definition for C"},\n'
        '    {"id": "4", "term": "Term D", "definition": "Definition for D"}\n'
        "  ]\n"
        "}\n"
        "Do not include markdown codeblocks or extra symbols."
    )

    try:
        raw_text = await _generate_gemini_text(prompt)
        return json.loads(_strip_json_fences(raw_text))
    except Exception as exc:
        logger.warning("Memory cards fallback activated for uid=%s: %s", uid, type(exc).__name__)
        return {
            "pairs": [
                {"id": "pair_1", "term": f"{topic_title} Base", "definition": f"Foundational concept regulating '{topic_title}'."},
                {"id": "pair_2", "term": "Vector Alignment", "definition": f"Core relationship within {user_stream}."},
                {"id": "pair_3", "term": "Synthesis Node", "definition": "Active study checkpoint."},
                {"id": "pair_4", "term": "Buffer Reserve", "definition": "Offline fallback study definition."},
            ]
        }
