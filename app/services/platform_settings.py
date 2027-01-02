"""Live platform settings: defaults match the previously hard-coded constants."""
from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ValidationAppError
from app.models.ops import PlatformSetting, PlatformSettingChange
from app.models.platform import AuditLog
from app.models.user import User

DEFAULTS: dict[str, Any] = {
    "fees": {
        "platform_fee_pct": 5.0,
        "inspector_fee_pct": 20.0,
        "agent_commission_min_pct": 0,
        "agent_commission_max_pct": 99,
        "agent_commission_default_pct": 10,
        "roommate_connection_fee_ngn": 3000,
    },
    "inspections": {
        "min_price": 1000,
        "max_price": 0,
        "cancellation_full_refund_before_authorization": True,
        "reschedule_allowed": True,
    },
    "refunds": {
        "auto_refund_on_preauth_cancel": True,
        "refund_window_hours": 0,
    },
    "listings": {
        "rapid_duplicate_window_seconds": 20,
    },
    "uploads": {
        "property_image_max_mb": 10,
        "property_video_max_mb": 100,
        "avatar_max_mb": 10,
        "roommate_photo_max_mb": 10,
        "id_document_max_mb": 20,
        "inspection_photo_max_mb": 10,
        "inspection_video_max_mb": 100,
        "chat_attachment_max_mb": 25,
    },
    "rent": {
        "max_rent_months": 120,
    },
    "platform": {
        "maintenance_mode": False,
        "maintenance_message": "",
        "signups_enabled": True,
        "seeker_signups_enabled": False,
        "support_email": "",
        "support_whatsapp": "",
    },
    "moderation": {
        "auto_hide_review_reports_threshold": 3,
    },
}

SCHEMA: list[dict[str, Any]] = [
    {"key": "fees.platform_fee_pct", "label": "Fanecto platform fee", "type": "percent", "min": 0, "max": 50, "help": "Charged on each rent payment", "group": "Fees"},
    {"key": "fees.inspector_fee_pct", "label": "Inspector fee deduction", "type": "percent", "min": 0, "max": 50, "help": "Deducted from the inspector share of an inspection payment", "group": "Fees"},
    {"key": "fees.agent_commission_min_pct", "label": "Minimum agent commission", "type": "percent", "min": 0, "max": 99, "help": "Lowest commission an agreement may set", "group": "Fees"},
    {"key": "fees.agent_commission_max_pct", "label": "Maximum agent commission", "type": "percent", "min": 0, "max": 99, "help": "Highest commission an agreement may set", "group": "Fees"},
    {"key": "fees.agent_commission_default_pct", "label": "Default agent commission", "type": "percent", "min": 0, "max": 99, "help": "Suggested commission on a new agreement", "group": "Fees"},
    {"key": "fees.roommate_connection_fee_ngn", "label": "Roommate connection fee", "type": "money", "min": 0, "max": 1_000_000, "help": "Platform fee to connect with a roommate listing", "group": "Fees"},
    {"key": "inspections.min_price", "label": "Minimum inspection price", "type": "money", "min": 0, "max": 10_000_000, "help": "Lowest inspection fee an inspector may quote", "group": "Inspections"},
    {"key": "inspections.max_price", "label": "Maximum inspection price", "type": "money", "min": 0, "max": 100_000_000, "help": "Highest inspection fee; 0 means no upper limit", "group": "Inspections"},
    {"key": "inspections.cancellation_full_refund_before_authorization", "label": "Full refund before authorization", "type": "boolean", "help": "Paid inspections cancelled before property authorization are fully refunded", "group": "Inspections"},
    {"key": "inspections.reschedule_allowed", "label": "Allow inspection reschedule", "type": "boolean", "help": "Parties may suggest a new inspection time", "group": "Inspections"},
    {"key": "refunds.auto_refund_on_preauth_cancel", "label": "Auto-refund on pre-authorization cancel", "type": "boolean", "help": "Record the refund automatically when a paid inspection is cancelled before authorization", "group": "Refunds"},
    {"key": "refunds.refund_window_hours", "label": "Refund window (hours)", "type": "number", "min": 0, "max": 720, "help": "Hours after payment during which a refund may be requested; 0 means no extra window", "group": "Refunds"},
    {"key": "listings.rapid_duplicate_window_seconds", "label": "Duplicate listing window", "type": "number", "min": 0, "max": 600, "help": "Seconds in which an identical listing create is treated as a retry", "group": "Listings"},
    {"key": "uploads.property_image_max_mb", "label": "Listing photo max size", "type": "number", "min": 1, "max": 100, "help": "Maximum listing photo size in mebibytes", "group": "Uploads"},
    {"key": "uploads.property_video_max_mb", "label": "Listing video max size", "type": "number", "min": 1, "max": 500, "help": "Maximum listing video size in mebibytes", "group": "Uploads"},
    {"key": "uploads.avatar_max_mb", "label": "Avatar max size", "type": "number", "min": 1, "max": 50, "help": "Maximum avatar size in mebibytes", "group": "Uploads"},
    {"key": "uploads.roommate_photo_max_mb", "label": "Roommate photo max size", "type": "number", "min": 1, "max": 50, "help": "Maximum roommate photo size in mebibytes", "group": "Uploads"},
    {"key": "uploads.id_document_max_mb", "label": "ID document max size", "type": "number", "min": 1, "max": 50, "help": "Maximum identity document size in mebibytes", "group": "Uploads"},
    {"key": "uploads.inspection_photo_max_mb", "label": "Inspection photo max size", "type": "number", "min": 1, "max": 50, "help": "Maximum inspection photo size in mebibytes", "group": "Uploads"},
    {"key": "uploads.inspection_video_max_mb", "label": "Inspection video max size", "type": "number", "min": 1, "max": 500, "help": "Maximum inspection video size in mebibytes", "group": "Uploads"},
    {"key": "uploads.chat_attachment_max_mb", "label": "Chat attachment max size", "type": "number", "min": 1, "max": 100, "help": "Maximum chat attachment size in mebibytes", "group": "Uploads"},
    {"key": "rent.max_rent_months", "label": "Maximum rent term (months)", "type": "number", "min": 1, "max": 240, "help": "Longest rent term a payment request may cover", "group": "Rent"},
    {"key": "platform.maintenance_mode", "label": "Maintenance mode", "type": "boolean", "help": "When on, non-admin writes are blocked", "group": "Platform"},
    {"key": "platform.maintenance_message", "label": "Maintenance message", "type": "text", "help": "Shown to users while maintenance mode is on", "group": "Platform"},
    {"key": "platform.signups_enabled", "label": "Signups enabled", "type": "boolean", "help": "When off, new account registration is blocked", "group": "Platform"},
    {"key": "platform.seeker_signups_enabled", "label": "Apartment seeker registration", "type": "boolean", "help": "When off, hide the apartment seeker account type and pause new registrations for it. Existing accounts can still sign in.", "group": "Platform"},
    {"key": "platform.support_email", "label": "Support email", "type": "text", "help": "Public support email address", "group": "Platform"},
    {"key": "platform.support_whatsapp", "label": "Support WhatsApp", "type": "text", "help": "Public support WhatsApp number", "group": "Platform"},
    {"key": "moderation.auto_hide_review_reports_threshold", "label": "Auto-hide review after reports", "type": "number", "min": 1, "max": 50, "help": "Hide a review once this many reports are filed against it", "group": "Moderation"},
]

_SCHEMA_BY_KEY = {row["key"]: row for row in SCHEMA}
_CACHE: dict[str, Any] | None = None
_META: dict[str, Any] = {"updated_at": None, "updated_by_id": None}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def defaults() -> dict[str, Any]:
    return copy.deepcopy(DEFAULTS)


def cached() -> dict[str, Any]:
    return copy.deepcopy(_CACHE) if _CACHE is not None else defaults()


def cached_meta() -> dict[str, Any]:
    return dict(_META)


def invalidate_cache() -> None:
    global _CACHE
    _CACHE = None
    _META["updated_at"] = None
    _META["updated_by_id"] = None


def _set_cache(values: dict[str, Any], *, updated_at=None, updated_by_id=None) -> None:
    global _CACHE
    _CACHE = copy.deepcopy(values)
    _META["updated_at"] = updated_at
    _META["updated_by_id"] = updated_by_id


def get_path(values: dict[str, Any], key: str) -> Any:
    current: Any = values
    for part in key.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def set_path(values: dict[str, Any], key: str, value: Any) -> None:
    parts = key.split(".")
    current = values
    for part in parts[:-1]:
        current = current.setdefault(part, {})
    current[parts[-1]] = value


def setting(key: str, fallback: Any = None) -> Any:
    value = get_path(cached(), key)
    return fallback if value is None else value


def platform_fee_pct() -> float:
    return float(setting("fees.platform_fee_pct", 5.0))


def inspector_fee_pct() -> float:
    return float(setting("fees.inspector_fee_pct", 20.0))


def roommate_connection_fee_ngn() -> int:
    return int(setting("fees.roommate_connection_fee_ngn", 3000))


def default_commission() -> int:
    return int(setting("fees.agent_commission_default_pct", 10))


def validate_commission(value: int) -> int:
    low = int(setting("fees.agent_commission_min_pct", 0))
    high = int(setting("fees.agent_commission_max_pct", 99))
    if value < low or value > high:
        raise ValidationAppError(f"commission must be between {low} and {high}")
    return value


def merge_defaults(stored: dict[str, Any] | None) -> dict[str, Any]:
    merged = defaults()
    if not stored:
        return merged
    for group, values in stored.items():
        if group not in merged or not isinstance(values, dict):
            continue
        merged[group].update(values)
    return merged


def _coerce(spec: dict[str, Any], value: Any) -> Any:
    kind = spec["type"]
    key = spec["key"]
    if kind == "boolean":
        if isinstance(value, bool):
            return value
        raise ValidationAppError(f"{key} must be a boolean")
    if kind == "text":
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValidationAppError(f"{key} must be text")
        if len(value) > 500:
            raise ValidationAppError(f"{key} is too long")
        return value
    if kind in {"percent", "number", "money"}:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValidationAppError(f"{key} must be a number")
        number = float(value) if kind == "percent" else (int(value) if float(value).is_integer() else None)
        if kind != "percent" and number is None:
            raise ValidationAppError(f"{key} must be a whole number")
        if kind == "percent":
            number = float(value)
        minimum = spec.get("min")
        maximum = spec.get("max")
        if minimum is not None and number < minimum:
            raise ValidationAppError(f"{key} must be at least {minimum}")
        if maximum is not None and number > maximum:
            raise ValidationAppError(f"{key} must be at most {maximum}")
        return number
    raise ValidationAppError(f"{key} has an unknown type")


def flatten_patch(patch: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for key, value in patch.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            flat.update(flatten_patch(value, path))
        else:
            flat[path] = value
    return flat


def validate_patch(patch: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(patch, dict):
        raise ValidationAppError("Settings patch must be an object")
    body = {k: v for k, v in patch.items() if k != "reason"}
    flat = flatten_patch(body)
    if not flat:
        raise ValidationAppError("No settings changes submitted")
    coerced: dict[str, Any] = {}
    for key, value in flat.items():
        spec = _SCHEMA_BY_KEY.get(key)
        if spec is None:
            raise ValidationAppError(f"Unknown setting: {key}")
        coerced[key] = _coerce(spec, value)
    min_c = coerced.get("fees.agent_commission_min_pct")
    max_c = coerced.get("fees.agent_commission_max_pct")
    current = cached()
    low = min_c if min_c is not None else get_path(current, "fees.agent_commission_min_pct")
    high = max_c if max_c is not None else get_path(current, "fees.agent_commission_max_pct")
    if low is not None and high is not None and low > high:
        raise ValidationAppError("agent_commission_min_pct cannot exceed agent_commission_max_pct")
    min_p = coerced.get("inspections.min_price")
    max_p = coerced.get("inspections.max_price")
    low_p = min_p if min_p is not None else get_path(current, "inspections.min_price")
    high_p = max_p if max_p is not None else get_path(current, "inspections.max_price")
    if high_p not in (None, 0) and low_p is not None and low_p > high_p:
        raise ValidationAppError("inspections.min_price cannot exceed inspections.max_price")
    return coerced


async def load_settings(db: AsyncSession) -> dict[str, Any]:
    row = await db.get(PlatformSetting, "default", populate_existing=True)
    if row is None:
        row = PlatformSetting(id="default", values_json=json.dumps(defaults()))
        db.add(row)
        await db.flush()
    try:
        stored = json.loads(row.values_json or "{}")
    except json.JSONDecodeError:
        stored = {}
    values = merge_defaults(stored if isinstance(stored, dict) else {})
    _set_cache(values, updated_at=row.updated_at, updated_by_id=row.updated_by_id)
    return values


async def registration_block(db: AsyncSession, role: str | None) -> str | None:
    """Read the shared setting on each registration, not a worker's stale cache."""
    values = await load_settings(db)
    if not get_path(values, "platform.signups_enabled"):
        return "signups_closed"
    if role == "seeker" and not get_path(values, "platform.seeker_signups_enabled"):
        return "role_signups_closed"
    return None


async def ensure_loaded(db: AsyncSession) -> dict[str, Any]:
    if _CACHE is None:
        return await load_settings(db)
    return cached()


async def settings_payload(db: AsyncSession) -> dict[str, Any]:
    values = await load_settings(db)
    actor = None
    if _META.get("updated_by_id"):
        user = await db.get(User, _META["updated_by_id"])
        if user:
            actor = {"id": user.id, "name": user.display_name}
    updated = _META.get("updated_at")
    return {
        "settings": values,
        "schema": SCHEMA,
        "updated_at": updated.isoformat() if updated else None,
        "updated_by": actor,
    }


async def patch_settings(db: AsyncSession, *, admin: User, patch: dict[str, Any]) -> dict[str, Any]:
    reason = str(patch.get("reason") or "").strip()
    if not reason:
        raise ValidationAppError("reason is required")
    coerced = validate_patch(patch)
    current = await load_settings(db)
    changes = []
    for key, after in coerced.items():
        before = get_path(current, key)
        if before != after:
            changes.append({"key": key, "before": before, "after": after})
            set_path(current, key, after)
    stamp = utcnow()
    row = await db.get(PlatformSetting, "default")
    if row is None:
        row = PlatformSetting(id="default", values_json=json.dumps(current))
        db.add(row)
    row.values_json = json.dumps(current)
    row.updated_at = stamp
    row.updated_by_id = admin.id
    db.add(
        PlatformSettingChange(
            actor_id=admin.id,
            reason=reason,
            changes_json=json.dumps(changes),
            changed_at=stamp,
        )
    )
    db.add(
        AuditLog(
            actor_id=admin.id,
            action="settings.update",
            target="platform_settings",
            reason=json.dumps({"reason": reason, "changes": changes}),
        )
    )
    await db.flush()
    _set_cache(current, updated_at=stamp, updated_by_id=admin.id)
    return await settings_payload(db)


async def settings_history(db: AsyncSession, *, limit: int = 20) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit or 20), 100))
    rows = list(
        (
            await db.scalars(
                select(PlatformSettingChange)
                .order_by(PlatformSettingChange.changed_at.desc(), PlatformSettingChange.id.desc())
                .limit(limit)
            )
        ).all()
    )
    actor_ids = {row.actor_id for row in rows if row.actor_id}
    actors = {}
    if actor_ids:
        actors = {user.id: user for user in (await db.scalars(select(User).where(User.id.in_(actor_ids)))).all()}
    items = []
    for row in rows:
        actor = actors.get(row.actor_id) if row.actor_id else None
        try:
            changes = json.loads(row.changes_json or "[]")
        except json.JSONDecodeError:
            changes = []
        items.append(
            {
                "id": row.id,
                "changed_at": row.changed_at.isoformat() if row.changed_at else None,
                "actor": {"id": actor.id, "name": actor.display_name} if actor else None,
                "reason": row.reason,
                "changes": changes,
            }
        )
    return items


def public_config() -> dict[str, Any]:
    values = cached()
    return {
        "maintenance_mode": bool(get_path(values, "platform.maintenance_mode")),
        "maintenance_message": get_path(values, "platform.maintenance_message") or "",
        "signups_enabled": bool(get_path(values, "platform.signups_enabled")),
        "seeker_signups_enabled": bool(get_path(values, "platform.seeker_signups_enabled")),
        "platform_fee_pct": float(get_path(values, "fees.platform_fee_pct") or 5.0),
        "support_email": get_path(values, "platform.support_email") or "",
        "support_whatsapp": get_path(values, "platform.support_whatsapp") or "",
    }


def maintenance_blocks(method: str, path: str, role: str | None) -> str | None:
    if not setting("platform.maintenance_mode", False):
        return None
    if method in {"GET", "HEAD", "OPTIONS"}:
        return None
    if role == "admin":
        return None
    allowed = (
        path.endswith("/auth/login"),
        path.endswith(("/auth/password/forgot", "/auth/password/reset", "/auth/email/verify", "/auth/email/resend")),
        path.endswith("/auth/refresh"),
        "/admin/" in path,
        path.endswith("/platform/config"),
        path in {"/health", "/health/database", "/ready"},
    )
    if any(allowed):
        return None
    message = setting("platform.maintenance_message", "") or "Fanecto is under maintenance. Please try again later."
    return str(message)
