"""Double-submit protection for POST /properties.

A landlord or agent can retry the same create (double click, client timeout,
or a retried publish flow). Returning the listing that was just created keeps
the inventory from growing a second identical row. Distinct listings, later
reposts, and updates stay unchanged.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, ValidationAppError
from app.models.property import Property, PropertyCreateIdempotency
from app.models.user import User

# Long enough to absorb a double click or a 15s client timeout retry, short
# enough that a landlord can list a second identical unit a minute later.
RAPID_DUPLICATE_WINDOW = timedelta(seconds=20)
IDEMPOTENCY_KEY_MAX_LENGTH = 128


def normalize_idempotency_key(raw: str | None) -> str | None:
    if raw is None:
        return None
    key = raw.strip()
    if not key:
        raise ValidationAppError("Idempotency-Key cannot be blank")
    if len(key) > IDEMPOTENCY_KEY_MAX_LENGTH:
        raise ValidationAppError(
            f"Idempotency-Key must be at most {IDEMPOTENCY_KEY_MAX_LENGTH} characters"
        )
    return key


def _coord(value: Decimal | float | None) -> float | None:
    if value is None:
        return None
    return round(float(value), 7)


def _amenities(raw: str | list[str] | None) -> list[str] | None:
    if raw is None:
        return None
    if isinstance(raw, list):
        return [item if isinstance(item, str) else str(item) for item in raw]
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, list):
        return None
    return [item if isinstance(item, str) else str(item) for item in parsed]


def listing_fingerprint(
    *,
    title: str,
    description: str | None,
    property_type: str,
    state: str,
    city: str | None,
    area: str,
    address_line: str | None,
    formatted_address: str | None,
    google_place_id: str | None,
    latitude: Decimal | float | None,
    longitude: Decimal | float | None,
    rent_amount: int,
    rent_frequency: str,
    bedrooms: int | None,
    bathrooms: int | None,
    toilets: int | None,
    total_units: int,
    available_units: int,
    service_charge: int | None,
    available_from: str | None,
    furnished: str | None,
    video_url: str | None,
    amenities: str | list[str] | None,
) -> str:
    """Stable hash of the create payload that identifies an exact listing."""
    payload = {
        "title": title.strip(),
        "description": description,
        "property_type": property_type,
        "state": state,
        "city": city,
        "area": area,
        "address_line": address_line,
        "formatted_address": formatted_address,
        "google_place_id": google_place_id,
        "latitude": _coord(latitude),
        "longitude": _coord(longitude),
        "rent_amount": rent_amount,
        "rent_frequency": rent_frequency,
        "bedrooms": bedrooms,
        "bathrooms": bathrooms,
        "toilets": toilets,
        "total_units": total_units,
        "available_units": available_units,
        "service_charge": service_charge,
        "available_from": available_from,
        "furnished": furnished,
        "video_url": video_url,
        "amenities": _amenities(amenities),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


def fingerprint_from_create(body: object) -> str:
    available_units = getattr(body, "available_units")
    total_units = getattr(body, "total_units")
    if available_units is None:
        available_units = total_units
    return listing_fingerprint(
        title=getattr(body, "title"),
        description=getattr(body, "description"),
        property_type=getattr(body, "property_type"),
        state=getattr(body, "state"),
        city=getattr(body, "city"),
        area=getattr(body, "area"),
        address_line=getattr(body, "address_line"),
        formatted_address=getattr(body, "formatted_address"),
        google_place_id=getattr(body, "google_place_id"),
        latitude=getattr(body, "latitude"),
        longitude=getattr(body, "longitude"),
        rent_amount=getattr(body, "rent_amount"),
        rent_frequency=getattr(body, "rent_frequency"),
        bedrooms=getattr(body, "bedrooms"),
        bathrooms=getattr(body, "bathrooms"),
        toilets=getattr(body, "toilets"),
        total_units=total_units,
        available_units=available_units,
        service_charge=getattr(body, "service_charge"),
        available_from=getattr(body, "available_from"),
        furnished=getattr(body, "furnished"),
        video_url=getattr(body, "video_url"),
        amenities=getattr(body, "amenities"),
    )


def fingerprint_from_property(prop: Property) -> str:
    return listing_fingerprint(
        title=prop.title,
        description=prop.description,
        property_type=prop.property_type,
        state=prop.state,
        city=prop.city,
        area=prop.area,
        address_line=prop.address_line,
        formatted_address=prop.formatted_address,
        google_place_id=prop.google_place_id,
        latitude=prop.latitude,
        longitude=prop.longitude,
        rent_amount=prop.rent_amount,
        rent_frequency=prop.rent_frequency,
        bedrooms=prop.bedrooms,
        bathrooms=prop.bathrooms,
        toilets=prop.toilets,
        total_units=prop.total_units,
        available_units=prop.available_units,
        service_charge=prop.service_charge,
        available_from=prop.available_from,
        furnished=prop.furnished,
        video_url=prop.video_url,
        amenities=prop.amenities_json,
    )


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


async def lock_creator(db: AsyncSession, user: User) -> None:
    """Serialize creates for one landlord or agent so two retries cannot both insert."""
    await db.get(User, user.id, with_for_update=True)


async def property_for_idempotency_key(
    db: AsyncSession, user_id: str, key: str
) -> tuple[PropertyCreateIdempotency | None, Property | None]:
    mapping = await db.scalar(
        select(PropertyCreateIdempotency).where(
            PropertyCreateIdempotency.user_id == user_id,
            PropertyCreateIdempotency.idempotency_key == key,
        )
    )
    if mapping is None:
        return None, None
    prop = await db.get(Property, mapping.property_id)
    return mapping, prop


async def recent_duplicate(
    db: AsyncSession,
    user_id: str,
    fingerprint: str,
    *,
    now: datetime | None = None,
) -> Property | None:
    """Return a just-created identical listing by this creator, if one exists."""
    current = now or datetime.now(timezone.utc)
    from app.services.platform_settings import setting

    window = timedelta(seconds=int(setting("listings.rapid_duplicate_window_seconds", 20) or 0))
    cutoff = current - window
    rows = await db.scalars(
        select(Property)
        .where(
            Property.owner_user_id == user_id,
            Property.deleted_at.is_(None),
            Property.status != "deleted",
        )
        .order_by(Property.created_at.desc())
        .limit(25)
    )
    for prop in rows:
        created = _as_utc(prop.created_at)
        # A missing timestamp means the row was just flushed; treat it as current.
        if created is not None and created < cutoff:
            continue
        if fingerprint_from_property(prop) == fingerprint:
            return prop
    return None


async def remember_idempotency_key(
    db: AsyncSession,
    *,
    user_id: str,
    key: str,
    property_id: str,
    fingerprint: str,
    existing: PropertyCreateIdempotency | None = None,
) -> None:
    if existing is not None:
        existing.property_id = property_id
        existing.request_fingerprint = fingerprint
        await db.flush()
        return
    db.add(
        PropertyCreateIdempotency(
            user_id=user_id,
            idempotency_key=key,
            property_id=property_id,
            request_fingerprint=fingerprint,
        )
    )
    await db.flush()


def ensure_idempotent_replay(
    mapping: PropertyCreateIdempotency, fingerprint: str
) -> None:
    if mapping.request_fingerprint != fingerprint:
        raise ConflictError(
            "Idempotency-Key was already used with a different listing payload",
            details={"property_id": mapping.property_id},
        )
