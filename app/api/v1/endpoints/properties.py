import json
import math
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator
from sqlalchemy import case, func, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_roles
from app.core.config import get_settings
from app.core.exceptions import ForbiddenError, NotFoundError, ValidationAppError
from app.database.session import get_db
from app.models.property import Property, PropertyImage, SavedProperty
from app.models.inspection import Inspection
from app.models.user import User

router = APIRouter(prefix="/properties", tags=["properties"])

# Mean Earth radius. Same constant the haversine filter uses.
_EARTH_RADIUS_KM = 6371.0
# Slightly under 111 km/degree so the index prefilter never drops a point
# the haversine circle would have kept.
_KM_PER_DEGREE = 110.0
_MAX_RADIUS_KM = 20_000.0


def _blank_to_none(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _finite_coordinate(value: float | None, info: ValidationInfo) -> float | None:
    if value is None:
        return None
    if not math.isfinite(value):
        raise ValueError(f"{info.field_name} must be a finite number")
    return value


def _require_coordinate_pair(latitude: float | None, longitude: float | None) -> None:
    if (latitude is None) != (longitude is None):
        raise ValueError("latitude and longitude must both be set or both be null")


class PropertyCreate(BaseModel):
    title: str = Field(min_length=3, max_length=300)
    description: str | None = None
    property_type: str
    state: str
    city: str | None = Field(default=None, max_length=128)
    area: str
    address_line: str | None = None
    formatted_address: str | None = Field(default=None, max_length=500)
    google_place_id: str | None = Field(default=None, max_length=512)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    rent_amount: int = Field(gt=0)
    rent_frequency: str = "annually"
    bedrooms: int | None = None
    bathrooms: int | None = None
    # Additive: same field PropertyUpdate already accepted, so a listing can be
    # created with its amenities in one round-trip (no schema change).
    amenities: list[str] | None = None

    @field_validator("latitude", "longitude")
    @classmethod
    def _finite_lat_lng(cls, value: float | None, info: ValidationInfo) -> float | None:
        return _finite_coordinate(value, info)

    @field_validator("city", "formatted_address", "google_place_id")
    @classmethod
    def _strip_location_text(cls, value: str | None) -> str | None:
        return _blank_to_none(value)

    @model_validator(mode="after")
    def _coordinates_both_or_neither(self) -> "PropertyCreate":
        _require_coordinate_pair(self.latitude, self.longitude)
        return self


class PropertyUpdate(BaseModel):
    """Partial update payload — only fields present in the request are applied."""

    title: str | None = Field(default=None, min_length=3, max_length=300)
    description: str | None = None
    property_type: str | None = None
    state: str | None = None
    city: str | None = Field(default=None, max_length=128)
    area: str | None = None
    address_line: str | None = None
    formatted_address: str | None = Field(default=None, max_length=500)
    google_place_id: str | None = Field(default=None, max_length=512)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    rent_amount: int | None = Field(default=None, gt=0)
    rent_frequency: str | None = None
    bedrooms: int | None = None
    bathrooms: int | None = None
    amenities: list[str] | None = None

    @field_validator("latitude", "longitude")
    @classmethod
    def _finite_lat_lng(cls, value: float | None, info: ValidationInfo) -> float | None:
        return _finite_coordinate(value, info)

    @field_validator("city", "formatted_address", "google_place_id")
    @classmethod
    def _strip_location_text(cls, value: str | None) -> str | None:
        return _blank_to_none(value)

    @model_validator(mode="after")
    def _coordinates_both_or_neither_when_both_sent(self) -> "PropertyUpdate":
        # A patch may change one side when the stored row already has the other.
        # The endpoint checks the merged pair. If both keys are in this payload,
        # they still have to be a pair (two numbers, or two nulls).
        if "latitude" in self.model_fields_set and "longitude" in self.model_fields_set:
            _require_coordinate_pair(self.latitude, self.longitude)
        return self


class PropertyImageOut(BaseModel):
    id: str
    url: str
    is_cover: bool
    sort_order: int


class PropertyPublic(BaseModel):
    id: str
    owner_user_id: str
    agent_user_id: str | None
    title: str
    property_type: str
    status: str
    state: str
    city: str | None = None
    area: str
    rent_amount: int
    rent_frequency: str
    latitude: float | None
    longitude: float | None
    formatted_address: str | None = None
    google_place_id: str | None = None
    # Set only when the list was filtered with lat, lng, and radius_km.
    distance_km: float | None = None
    verification_status: str
    description: str | None = None
    address_line: str | None = None
    bedrooms: int | None = None
    bathrooms: int | None = None
    amenities: list[str] | None = None
    images: list[PropertyImageOut] = []
    # Computed from inspections with a ready report (additive — no schema change)
    inspected: bool = False
    last_inspected_at: str | None = None
    created_at: str
    published_at: str | None = None

    model_config = {"from_attributes": True}

    @field_validator("created_at", "published_at", mode="before")
    @classmethod
    def _isoformat_datetimes(cls, v: object) -> object:
        if isinstance(v, datetime):
            return v.isoformat()
        return v


def _json_coord(value: Decimal | float | None) -> float | None:
    if value is None:
        return None
    return round(float(value), 7)


def _parse_bbox(
    min_lat: float | None,
    max_lat: float | None,
    min_lng: float | None,
    max_lng: float | None,
) -> tuple[float, float, float, float] | None:
    values = (min_lat, max_lat, min_lng, max_lng)
    if all(value is None for value in values):
        return None
    if any(value is None for value in values):
        raise ValidationAppError(
            "min_lat, max_lat, min_lng, and max_lng must be provided together"
        )
    assert min_lat is not None and max_lat is not None
    assert min_lng is not None and max_lng is not None
    if min_lat > max_lat:
        raise ValidationAppError("min_lat must be less than or equal to max_lat")
    if min_lng > max_lng:
        raise ValidationAppError("min_lng must be less than or equal to max_lng")
    return (min_lat, max_lat, min_lng, max_lng)


def _parse_near(
    lat: float | None,
    lng: float | None,
    radius_km: float | None,
) -> tuple[float, float, float] | None:
    values = (lat, lng, radius_km)
    if all(value is None for value in values):
        return None
    if any(value is None for value in values):
        raise ValidationAppError("lat, lng, and radius_km must be provided together")
    assert lat is not None and lng is not None and radius_km is not None
    return (lat, lng, radius_km)


def _haversine_km(lat: float, lng: float):
    """Great-circle distance in kilometres from (lat, lng) to each row.

    Plain SQL (sin/cos/asin/sqrt/radians). No PostGIS. The argument of asin is
    clamped to [0, 1] so float rounding cannot throw a domain error.
    """
    lat1 = func.radians(literal(lat))
    lng1 = func.radians(literal(lng))
    lat2 = func.radians(Property.latitude)
    lng2 = func.radians(Property.longitude)
    dlat = lat2 - lat1
    dlng = lng2 - lng1
    half_chord = (
        func.sin(dlat / 2) * func.sin(dlat / 2)
        + func.cos(lat1) * func.cos(lat2) * func.sin(dlng / 2) * func.sin(dlng / 2)
    )
    clamped = case(
        (half_chord > 1, literal(1.0)),
        (half_chord < 0, literal(0.0)),
        else_=half_chord,
    )
    return literal(_EARTH_RADIUS_KM * 2) * func.asin(func.sqrt(clamped))


def _radius_prefilter(lat: float, lng: float, radius_km: float) -> list:
    """Latitude/longitude window that contains the search circle.

    Lets the (latitude, longitude) index discard distant rows before the
    haversine expression runs. Skips the longitude window when it would cross
    the antimeridian; the haversine predicate still applies.
    """
    lat_pad = (radius_km / _KM_PER_DEGREE) * 1.01
    cos_lat = math.cos(math.radians(lat))
    lng_pad = (radius_km / (_KM_PER_DEGREE * max(abs(cos_lat), 0.01))) * 1.01
    clauses = [
        Property.latitude >= max(-90.0, lat - lat_pad),
        Property.latitude <= min(90.0, lat + lat_pad),
    ]
    lng_min = lng - lng_pad
    lng_max = lng + lng_pad
    if lng_min >= -180.0 and lng_max <= 180.0:
        clauses.append(Property.longitude >= lng_min)
        clauses.append(Property.longitude <= lng_max)
    return clauses


def _ensure_stored_coordinate_pair(prop: Property, data: dict) -> None:
    """Reject a patch that would leave exactly one of lat/lng set."""
    if "latitude" not in data and "longitude" not in data:
        return
    lat = data["latitude"] if "latitude" in data else prop.latitude
    lng = data["longitude"] if "longitude" in data else prop.longitude
    if (lat is None) != (lng is None):
        raise ValidationAppError(
            "latitude and longitude must both be set or both be null"
        )


def _parse_amenities(raw: str | None) -> list[str] | None:
    """Parse amenities_json tolerantly: null/invalid/non-list → None."""
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, list):
        return None
    return [item if isinstance(item, str) else str(item) for item in parsed]


async def serialize_property(
    db: AsyncSession,
    prop: Property,
    *,
    distance_km: float | None = None,
) -> dict:
    """Build the PropertyPublic dict for a property (incl. computed fields)."""
    settings = get_settings()
    images_result = await db.execute(
        select(PropertyImage)
        .where(PropertyImage.property_id == prop.id)
        .order_by(PropertyImage.sort_order)
    )
    images = [
        {
            "id": img.id,
            "url": f"{settings.backend_url}/api/v1/files/{img.object_key}",
            "is_cover": img.is_cover,
            "sort_order": img.sort_order,
        }
        for img in images_result.scalars().all()
    ]
    if prop.created_at is None:
        # freshly flushed row: server default not fetched yet
        await db.refresh(prop, attribute_names=["created_at"])
    created_at = prop.created_at or datetime.now(timezone.utc)
    # Computed: a property counts as inspected once an inspection report is ready.
    inspected_row = (
        await db.execute(
            select(Inspection.completed_at)
            .where(
                Inspection.property_id == prop.id,
                Inspection.report_status == "ready",
            )
            .order_by(Inspection.completed_at.desc().nulls_last())
            .limit(1)
        )
    ).first()
    inspected_at = inspected_row[0] if inspected_row else None
    return {
        "id": prop.id,
        "owner_user_id": prop.owner_user_id,
        "agent_user_id": prop.agent_user_id,
        "title": prop.title,
        "property_type": prop.property_type,
        "status": prop.status,
        "state": prop.state,
        "city": prop.city,
        "area": prop.area,
        "rent_amount": prop.rent_amount,
        "rent_frequency": prop.rent_frequency,
        "latitude": _json_coord(prop.latitude),
        "longitude": _json_coord(prop.longitude),
        "formatted_address": prop.formatted_address,
        "google_place_id": prop.google_place_id,
        "distance_km": None if distance_km is None else round(float(distance_km), 3),
        "verification_status": prop.verification_status,
        "description": prop.description,
        "address_line": prop.address_line,
        "bedrooms": prop.bedrooms,
        "bathrooms": prop.bathrooms,
        "amenities": _parse_amenities(prop.amenities_json),
        "images": images,
        "inspected": inspected_at is not None,
        "last_inspected_at": inspected_at.isoformat() if inspected_at else None,
        "created_at": created_at.isoformat(),
        "published_at": prop.published_at.isoformat() if prop.published_at else None,
    }


@router.get("", response_model=list[PropertyPublic])
async def list_properties(
    db: AsyncSession = Depends(get_db),
    state: str | None = None,
    area: str | None = None,
    status: str = "published",
    limit: int = Query(default=50, le=100),
    mine: bool = False,
    min_lat: float | None = Query(default=None, ge=-90, le=90),
    max_lat: float | None = Query(default=None, ge=-90, le=90),
    min_lng: float | None = Query(default=None, ge=-180, le=180),
    max_lng: float | None = Query(default=None, ge=-180, le=180),
    lat: float | None = Query(
        default=None,
        ge=-90,
        le=90,
        description="Near-search latitude. Provide together with lng and radius_km.",
    ),
    lng: float | None = Query(
        default=None,
        ge=-180,
        le=180,
        description="Near-search longitude. Provide together with lat and radius_km.",
    ),
    radius_km: float | None = Query(
        default=None,
        gt=0,
        le=_MAX_RADIUS_KM,
        description="Near-search radius in kilometres. Provide together with lat and lng.",
    ),
    authorization: str | None = Header(default=None),
) -> list[dict]:
    bbox = _parse_bbox(min_lat, max_lat, min_lng, max_lng)
    near = _parse_near(lat, lng, radius_km)
    distance = _haversine_km(near[0], near[1]) if near is not None else None
    if distance is not None:
        q = select(Property, distance.label("distance_km"))
    else:
        q = select(Property)
    q = q.where(Property.status == status)
    if state:
        q = q.where(Property.state == state)
    if area:
        q = q.where(Property.area == area)
    if mine:
        user = await get_current_user(authorization=authorization, db=db)
        q = q.where(
            (Property.owner_user_id == user.id) | (Property.agent_user_id == user.id)
        )
    if bbox is not None:
        south, north, west, east = bbox
        q = q.where(
            Property.latitude.is_not(None),
            Property.longitude.is_not(None),
            Property.latitude >= south,
            Property.latitude <= north,
            Property.longitude >= west,
            Property.longitude <= east,
        )
    if near is not None and distance is not None:
        origin_lat, origin_lng, radius = near
        q = q.where(
            Property.latitude.is_not(None),
            Property.longitude.is_not(None),
            *_radius_prefilter(origin_lat, origin_lng, radius),
            distance <= radius,
        )
        q = q.order_by(distance.asc(), Property.created_at.desc())
    else:
        q = q.order_by(Property.created_at.desc())
    result = await db.execute(q.limit(limit))
    if near is not None:
        return [
            await serialize_property(db, prop, distance_km=float(dist))
            for prop, dist in result.all()
        ]
    props = list(result.scalars().all())
    return [await serialize_property(db, prop) for prop in props]


@router.get("/saved", response_model=list[PropertyPublic])
async def list_saved_properties(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[dict]:
    result = await db.execute(
        select(Property)
        .join(SavedProperty, SavedProperty.property_id == Property.id)
        .where(SavedProperty.user_id == user.id)
        .order_by(SavedProperty.created_at.desc())
    )
    props = list(result.scalars().all())
    return [await serialize_property(db, prop) for prop in props]


@router.get("/{property_id}", response_model=PropertyPublic)
async def get_property(property_id: str, db: AsyncSession = Depends(get_db)) -> dict:
    prop = await db.get(Property, property_id)
    if not prop:
        raise NotFoundError("Property not found")
    return await serialize_property(db, prop)


@router.post("", response_model=PropertyPublic)
async def create_property(
    body: PropertyCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("landlord", "agent")),
) -> dict:
    prop = Property(
        owner_user_id=user.id if user.role == "landlord" else user.id,
        agent_user_id=user.id if user.role == "agent" else None,
        title=body.title,
        description=body.description,
        property_type=body.property_type,
        status="draft",
        state=body.state,
        city=body.city,
        area=body.area,
        address_line=body.address_line,
        formatted_address=body.formatted_address,
        google_place_id=body.google_place_id,
        latitude=body.latitude,
        longitude=body.longitude,
        rent_amount=body.rent_amount,
        rent_frequency=body.rent_frequency,
        bedrooms=body.bedrooms,
        bathrooms=body.bathrooms,
        amenities_json=json.dumps(body.amenities) if body.amenities is not None else None,
        verification_status="unverified",
    )
    if user.role == "agent":
        # Agent-created listings still need an owner; require owner assignment later
        prop.owner_user_id = user.id
    db.add(prop)
    await db.flush()
    return await serialize_property(db, prop)


@router.patch("/{property_id}", response_model=PropertyPublic)
async def update_property(
    property_id: str,
    body: PropertyUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("landlord", "agent")),
) -> dict:
    prop = await db.get(Property, property_id)
    if not prop:
        raise NotFoundError("Property not found")
    if user.role != "admin" and prop.owner_user_id != user.id and prop.agent_user_id != user.id:
        raise ForbiddenError("Not your property")
    data = body.model_dump(exclude_unset=True)
    # Columns that must never be null if provided
    for name in ("title", "property_type", "state", "area", "rent_amount"):
        if name in data and data[name] is None:
            raise ValidationAppError(f"{name} cannot be null")
    if "amenities" in data:
        amenities = data.pop("amenities")
        prop.amenities_json = json.dumps(amenities) if amenities is not None else None
    _ensure_stored_coordinate_pair(prop, data)
    # Note: status / verification_status / published_at are never editable here —
    # editing a listing must not restart verification.
    for name, value in data.items():
        setattr(prop, name, value)
    await db.flush()
    return await serialize_property(db, prop)


@router.post("/{property_id}/publish", response_model=PropertyPublic)
async def publish_property(
    property_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("landlord", "agent", "admin")),
) -> dict:
    prop = await db.get(Property, property_id)
    if not prop:
        raise NotFoundError("Property not found")
    if user.role != "admin" and prop.owner_user_id != user.id and prop.agent_user_id != user.id:
        raise ForbiddenError("Not your property")
    # Product rule: verification required for initial publication — enforce when verification workflow live
    if prop.verification_status not in {"verified", "unverified"} and user.role != "admin":
        raise ValidationAppError("Property not eligible for publication")
    prop.status = "published"
    prop.published_at = datetime.now(timezone.utc)
    await db.flush()
    return await serialize_property(db, prop)


@router.post("/{property_id}/save")
async def save_property(
    property_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("student", "seeker")),
) -> dict:
    prop = await db.get(Property, property_id)
    if not prop:
        raise NotFoundError("Property not found")
    existing = await db.execute(
        select(SavedProperty).where(
            SavedProperty.user_id == user.id, SavedProperty.property_id == property_id
        )
    )
    if existing.scalar_one_or_none():
        return {"saved": True}
    db.add(SavedProperty(user_id=user.id, property_id=property_id))
    await db.flush()
    return {"saved": True}


@router.delete("/{property_id}/save")
async def unsave_property(
    property_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    prop = await db.get(Property, property_id)
    if not prop:
        raise NotFoundError("Property not found")
    result = await db.execute(
        select(SavedProperty).where(
            SavedProperty.user_id == user.id, SavedProperty.property_id == property_id
        )
    )
    existing = result.scalar_one_or_none()
    if existing is not None:
        await db.delete(existing)
        await db.flush()
    return {"saved": False}


# --- Listing images ---------------------------------------------------------
# Uploaded bytes live under /uploads/presign → PUT upload_url; these endpoints
# link a caller-owned property_image object_key to a listing (PropertyImage
# rows were previously only ever read, never written).


class PropertyImageAttach(BaseModel):
    object_key: str = Field(min_length=3, max_length=512)
    is_cover: bool = False
    sort_order: int | None = Field(default=None, ge=0, le=1000)


def _check_property_image_key(object_key: str, user_id: str) -> None:
    parts = object_key.split("/")
    if len(parts) != 3 or any(part in ("", ".", "..") for part in parts):
        raise ValidationAppError("Invalid object key")
    purpose, owner_id, _ = parts
    if purpose != "property_image":
        raise ValidationAppError("Object key must be a property_image upload")
    if owner_id != user_id:
        raise ForbiddenError("Cannot attach another user's upload")


def _can_edit_property(prop: Property, user: User) -> bool:
    return (
        user.role == "admin"
        or prop.owner_user_id == user.id
        or prop.agent_user_id == user.id
    )


@router.post("/{property_id}/images", response_model=PropertyImageOut)
async def attach_property_image(
    property_id: str,
    body: PropertyImageAttach,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("landlord", "agent")),
) -> dict:
    prop = await db.get(Property, property_id)
    if not prop:
        raise NotFoundError("Property not found")
    if not _can_edit_property(prop, user):
        raise ForbiddenError("Not your property")
    _check_property_image_key(body.object_key, user.id)

    existing = await db.execute(
        select(PropertyImage).where(
            PropertyImage.property_id == property_id,
            PropertyImage.object_key == body.object_key,
        )
    )
    if existing.scalar_one_or_none():
        raise ValidationAppError("Image already attached")

    if body.is_cover:
        await db.execute(
            update(PropertyImage)
            .where(PropertyImage.property_id == property_id)
            .values(is_cover=False)
        )
    if body.sort_order is None:
        max_row = (
            await db.execute(
                select(func.coalesce(func.max(PropertyImage.sort_order), -1)).where(
                    PropertyImage.property_id == property_id
                )
            )
        ).scalar()
        sort_order = int(max_row or -1) + 1
    else:
        sort_order = body.sort_order

    image = PropertyImage(
        property_id=property_id,
        object_key=body.object_key,
        is_cover=body.is_cover,
        sort_order=sort_order,
    )
    db.add(image)
    await db.flush()
    settings = get_settings()
    return {
        "id": image.id,
        "url": f"{settings.backend_url}/api/v1/files/{body.object_key}",
        "is_cover": image.is_cover,
        "sort_order": image.sort_order,
    }


@router.delete("/{property_id}/images/{image_id}")
async def detach_property_image(
    property_id: str,
    image_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("landlord", "agent")),
) -> dict:
    prop = await db.get(Property, property_id)
    if not prop:
        raise NotFoundError("Property not found")
    if not _can_edit_property(prop, user):
        raise ForbiddenError("Not your property")
    image = await db.get(PropertyImage, image_id)
    if image is None or image.property_id != property_id:
        raise NotFoundError("Image not found")
    await db.delete(image)
    await db.flush()
    return {"ok": True}
