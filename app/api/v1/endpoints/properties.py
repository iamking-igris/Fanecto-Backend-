import json
import logging
import math
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Query
from pydantic import (
    BaseModel,
    BeforeValidator,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)
from sqlalchemy import case, func, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_roles
from app.core.exceptions import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    UnauthorizedError,
    ValidationAppError,
)
from app.database.session import get_db
from app.integrations.storage.factory import get_storage_provider
from app.integrations.storage.purposes import PUBLIC_PURPOSES
from app.services.image_variants import (
    apply_variants_to_property_image,
    delete_variants_for_key,
    property_image_payload,
)
from app.models.property import Property, PropertyImage, SavedProperty
from app.models.inspection import Inspection
from app.models.user import User
from app.services.agent_listing_policy import can_publish_agent
from app.services.property_create import (
    ensure_idempotent_replay,
    fingerprint_from_create,
    lock_creator,
    normalize_idempotency_key,
    property_for_idempotency_key,
    recent_duplicate,
    remember_idempotency_key,
)
from app.services.property_management import (
    agreements_by_property,
    inquiry_recipient,
    managed_property_ids,
    management_fields,
    mine_filter,
    users_by_id,
)
from app.services.property_status import (
    PUBLIC_LISTING_STATUS,
    has_active_paid_rental,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/properties", tags=["properties"])

# Mean Earth radius. Same constant the haversine filter uses.
_EARTH_RADIUS_KM = 6371.0
# Slightly under 111 km/degree so the index prefilter never drops a point
# the haversine circle would have kept.
_KM_PER_DEGREE = 110.0
_MAX_RADIUS_KM = 20_000.0


def _queue_property_updated(db: AsyncSession, prop: Property, action: str) -> None:
    from app.services.realtime import queue_event

    audience = {prop.owner_user_id}
    if prop.agent_user_id:
        audience.add(prop.agent_user_id)
    queue_event(
        db,
        audience,
        "property.updated",
        {"id": prop.id, "status": prop.status, "action": action},
    )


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


FurnishedStatus = Literal["furnished", "semi-furnished", "unfurnished"]


def _normalize_furnished(value: object) -> object:
    """Accept the wizard's three strings, and bools from older clients.

    True becomes "furnished" and False becomes "unfurnished". Anything else
    is left for the Literal check, which rejects it with 422.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return "furnished" if value else "unfurnished"
    if isinstance(value, str):
        cleaned = value.strip().lower()
        return cleaned or None
    return value


FurnishedValue = Annotated[FurnishedStatus | None, BeforeValidator(_normalize_furnished)]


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
    toilets: int | None = Field(default=None, ge=0)
    total_units: int = Field(default=1, ge=1)
    # Omitted (or null) means "all units are available".
    available_units: int | None = Field(default=None, ge=0)
    service_charge: int | None = Field(default=None, ge=0)
    available_from: str | None = Field(default=None, max_length=32)
    furnished: FurnishedValue = None
    video_url: str | None = Field(default=None, max_length=2048)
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

    @field_validator("available_from", "video_url")
    @classmethod
    def _strip_listing_text(cls, value: str | None) -> str | None:
        return _blank_to_none(value)

    @model_validator(mode="after")
    def _coordinates_both_or_neither(self) -> "PropertyCreate":
        _require_coordinate_pair(self.latitude, self.longitude)
        return self

    @model_validator(mode="after")
    def _default_available_units(self) -> "PropertyCreate":
        # A listing that names a unit count but not how many are free is
        # fully available. Both omitted stays at the single-unit default.
        if self.available_units is None:
            self.available_units = self.total_units
        if self.available_units > self.total_units:
            raise ValueError("available_units cannot exceed total_units")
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
    toilets: int | None = Field(default=None, ge=0)
    total_units: int | None = Field(default=None, ge=1)
    available_units: int | None = Field(default=None, ge=0)
    service_charge: int | None = Field(default=None, ge=0)
    available_from: str | None = Field(default=None, max_length=32)
    furnished: FurnishedValue = None
    video_url: str | None = Field(default=None, max_length=2048)
    amenities: list[str] | None = None

    @field_validator("latitude", "longitude")
    @classmethod
    def _finite_lat_lng(cls, value: float | None, info: ValidationInfo) -> float | None:
        return _finite_coordinate(value, info)

    @field_validator("city", "formatted_address", "google_place_id")
    @classmethod
    def _strip_location_text(cls, value: str | None) -> str | None:
        return _blank_to_none(value)

    @field_validator("available_from", "video_url")
    @classmethod
    def _strip_listing_text(cls, value: str | None) -> str | None:
        return _blank_to_none(value)

    @model_validator(mode="after")
    def _coordinates_both_or_neither_when_both_sent(self) -> "PropertyUpdate":
        # A patch may change one side when the stored row already has the other.
        # The endpoint checks the merged pair. If both keys are in this payload,
        # they still have to be a pair (two numbers, or two nulls).
        if "latitude" in self.model_fields_set and "longitude" in self.model_fields_set:
            _require_coordinate_pair(self.latitude, self.longitude)
        return self

    @model_validator(mode="after")
    def _units_fit_when_both_sent(self) -> "PropertyUpdate":
        if (
            "total_units" in self.model_fields_set
            and "available_units" in self.model_fields_set
            and self.total_units is not None
            and self.available_units is not None
            and self.available_units > self.total_units
        ):
            raise ValueError("available_units cannot exceed total_units")
        return self


class PropertyImageOut(BaseModel):
    id: str
    url: str
    thumb_url: str | None = None
    medium_url: str | None = None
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
    owner_authority_approved: bool | None = None
    description: str | None = None
    address_line: str | None = None
    bedrooms: int | None = None
    bathrooms: int | None = None
    toilets: int | None = None
    total_units: int = 1
    available_units: int = 1
    service_charge: int | None = None
    available_from: str | None = None
    furnished: FurnishedStatus | None = None
    video_url: str | None = None
    amenities: list[str] | None = None
    images: list[PropertyImageOut] = []
    # Computed from inspections with a ready report (additive — no schema change)
    inspected: bool = False
    last_inspected_at: str | None = None
    created_at: str
    published_at: str | None = None
    # Current tenancy. Null once the landlord relists, and on listings that
    # have never been rented. deleted_at is null on every listing this schema
    # returns; a deleted row is not serialized.
    rented_by_user_id: str | None = None
    rented_at: str | None = None
    deleted_at: str | None = None
    # Agent-management cards. Existing clients can ignore these additive fields.
    agent_managed: bool = False
    managing_agent: dict | None = None
    inquiry_recipient: str = "landlord"
    inquiry_user_id: str | None = None
    inquiry_contact: dict | None = None
    listing_kind: str = "listed"
    can_propose_agreement: bool = False
    management: dict | None = None
    landlord: dict | None = None

    model_config = {"from_attributes": True}

    @field_validator("created_at", "published_at", "rented_at", "deleted_at", mode="before")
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


def _is_deleted(prop: Property) -> bool:
    return prop.status == "deleted" or prop.deleted_at is not None


def unique_properties(props: list[Property]) -> list[Property]:
    """Keep the first occurrence of each listing id.

    Inventory queries filter with OR rather than a join, so a row should
    already appear once. Deduplicating here keeps GET /properties,
    GET /properties?mine=true, and GET /properties/mine stable if a later
    join or overlapping owner/agent/managed match ever fans a row out.
    """
    seen: set[str] = set()
    unique: list[Property] = []
    for prop in props:
        if prop.id in seen:
            continue
        seen.add(prop.id)
        unique.append(prop)
    return unique


def _can_edit_property(prop: Property, user: User) -> bool:
    return (
        user.role == "admin"
        or prop.owner_user_id == user.id
        or prop.agent_user_id == user.id
    )


async def _manages_property(db: AsyncSession, prop: Property, user: User) -> bool:
    if _can_edit_property(prop, user):
        return True
    if user.role != "agent":
        return False
    from app.services.property_management import active_agreement

    agreement = await active_agreement(db, prop.id, agent_id=user.id)
    return agreement is not None


def _can_view_property(prop: Property, user: User) -> bool:
    """Owner, listing agent, admin, and the student who rented it."""
    if _can_edit_property(prop, user):
        return True
    return prop.status == "rented" and prop.rented_by_user_id == user.id


async def _property_for_edit(
    db: AsyncSession, property_id: str, user: User
) -> Property:
    """Owner, listing agent, or admin. Deleted rows are hidden (404)."""
    prop = await db.get(Property, property_id, with_for_update=True)
    if prop is None or _is_deleted(prop):
        raise NotFoundError("Property not found")
    if not await _manages_property(db, prop, user):
        raise ForbiddenError("Not your property")
    return prop


def _ensure_unit_counts(prop: Property, data: dict) -> None:
    """Reject a patch that would leave available_units outside 0..total_units.

    A patch may send only one side. Compare it with the stored row. Creating
    a listing defaults a missing available_units to total_units instead.
    """
    if "total_units" not in data and "available_units" not in data:
        return
    total = data["total_units"] if "total_units" in data else prop.total_units
    available = data["available_units"] if "available_units" in data else prop.available_units
    if total is None or total < 1:
        raise ValidationAppError("total_units must be at least 1")
    if available is None or available < 0 or available > total:
        raise ValidationAppError("available_units must be between 0 and total_units")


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
    viewer: User | None = None,
    agreement=None,
    people: dict | None = None,
    images: list[dict] | None = None,
    inspected_at=None,
    inspected_loaded: bool = False,
) -> dict:
    """Build the PropertyPublic dict for a property (incl. computed fields)."""
    if images is None:
        images_result = await db.execute(
            select(PropertyImage)
            .where(PropertyImage.property_id == prop.id)
            .order_by(PropertyImage.sort_order)
        )
        images = [property_image_payload(img) for img in images_result.scalars().all()]
    if prop.created_at is None:
        # freshly flushed row: server default not fetched yet
        await db.refresh(prop, attribute_names=["created_at"])
    created_at = prop.created_at or datetime.now(timezone.utc)
    # Computed: a property counts as inspected once an inspection report is ready.
    if not inspected_loaded:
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
    owner_authority_approved = None
    if viewer and (viewer.role == "admin" or viewer.id in {prop.owner_user_id, prop.agent_user_id}):
        from app.models.trust import TrustReview
        owner_authority_approved = bool(await db.scalar(select(TrustReview.id).join(
            User, User.id == TrustReview.user_id).where(TrustReview.user_id == prop.owner_user_id,
            TrustReview.role == User.role, TrustReview.scope == prop.id, TrustReview.status == "approved")))
    return {
        "id": prop.id,
        "owner_authority_approved": owner_authority_approved,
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
        "toilets": prop.toilets,
        "total_units": prop.total_units,
        "available_units": prop.available_units,
        "service_charge": prop.service_charge,
        "available_from": prop.available_from,
        "furnished": prop.furnished,
        "video_url": prop.video_url,
        "amenities": _parse_amenities(prop.amenities_json),
        "images": images,
        "inspected": inspected_at is not None,
        "last_inspected_at": inspected_at.isoformat() if inspected_at else None,
        "created_at": created_at.isoformat(),
        "published_at": prop.published_at.isoformat() if prop.published_at else None,
        "rented_by_user_id": prop.rented_by_user_id,
        "rented_at": prop.rented_at.isoformat() if prop.rented_at else None,
        "deleted_at": prop.deleted_at.isoformat() if prop.deleted_at else None,
        **(
            await management_fields(
                db, prop, viewer=viewer, agreement=agreement, people=people
            )
        ),
    }


async def serialize_properties(
    db: AsyncSession,
    props: list[Property],
    *,
    viewer: User | None = None,
    distances: dict[str, float] | None = None,
) -> list[dict]:
    agreements = await agreements_by_property(db, [prop.id for prop in props])
    people_ids: set[str] = set()
    for prop in props:
        people_ids.add(prop.owner_user_id)
        if prop.agent_user_id:
            people_ids.add(prop.agent_user_id)
        agreement = agreements.get(prop.id)
        if agreement:
            people_ids.add(agreement.landlord_id)
            people_ids.add(agreement.agent_id)
    people = await users_by_id(db, people_ids)
    from app.services.property_management import inquiry_recipient_from_cache

    missing_recipients = []
    for prop in props:
        cached = inquiry_recipient_from_cache(
            prop, people=people, agreement=agreements.get(prop.id)
        )
        if cached:
            people_ids.add(cached[0])
        else:
            missing_recipients.append(prop)
    if missing_recipients:
        for prop in missing_recipients:
            recipient_id, _ = await inquiry_recipient(db, prop)
            people_ids.add(recipient_id)
        people = await users_by_id(db, people_ids)
    property_ids = [prop.id for prop in props]
    images_by_property: dict[str, list[dict]] = {pid: [] for pid in property_ids}
    if property_ids:
        image_rows = (
            await db.scalars(
                select(PropertyImage)
                .where(PropertyImage.property_id.in_(property_ids))
                .order_by(PropertyImage.sort_order, PropertyImage.id)
            )
        ).all()
        for img in image_rows:
            images_by_property[img.property_id].append(property_image_payload(img))
        inspected_rows = (
            await db.execute(
                select(Inspection.property_id, Inspection.completed_at)
                .where(
                    Inspection.property_id.in_(property_ids),
                    Inspection.report_status == "ready",
                )
                .order_by(Inspection.completed_at.desc().nulls_last())
            )
        ).all()
    else:
        inspected_rows = []
    inspected_at: dict[str, object] = {}
    for property_id, completed_at in inspected_rows:
        inspected_at.setdefault(property_id, completed_at)
    return [
        await serialize_property(
            db,
            prop,
            distance_km=None if distances is None else distances.get(prop.id),
            viewer=viewer,
            agreement=agreements.get(prop.id),
            people=people,
            images=images_by_property.get(prop.id, []),
            inspected_at=inspected_at.get(prop.id),
            inspected_loaded=True,
        )
        for prop in props
    ]


@router.get("", response_model=list[PropertyPublic])
async def list_properties(
    db: AsyncSession = Depends(get_db),
    state: str | None = None,
    area: str | None = None,
    status: str | None = Query(
        default=None,
        description=(
            "With mine=true, limit to this status. Deleted is never returned. "
            "Public lists ignore this and only return published listings."
        ),
    ),
    limit: int | None = Query(default=None, le=200),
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
    # Draft, unpublished, rented, and deleted never appear in public search,
    # including geo. Asking for another status returns an empty page rather
    # than those rows.
    if not mine and status not in (None, PUBLIC_LISTING_STATUS):
        return []
    # Public search stays at 50. The caller's inventory (`mine=true`) returns
    # every owned or managed listing unless the client asks for a smaller page.
    page_size = limit if limit is not None else (200 if mine else 50)
    distance = _haversine_km(near[0], near[1]) if near is not None else None
    if distance is not None:
        q = select(Property, distance.label("distance_km"))
    else:
        q = select(Property)
    viewer = None
    if mine:
        viewer = await get_current_user(authorization=authorization, db=db)
        managed_ids = await managed_property_ids(db, viewer.id) if viewer.role == "agent" else []
        q = q.where(mine_filter(viewer, managed_ids))
        q = q.where(Property.deleted_at.is_(None), Property.status != "deleted")
        if status is not None:
            q = q.where(Property.status == status)
    else:
        from app.services.trust import public_property_clause
        q = q.where(
            Property.status == PUBLIC_LISTING_STATUS,
            Property.deleted_at.is_(None), public_property_clause(),
        )
        if authorization:
            try:
                viewer = await get_current_user(authorization=authorization, db=db)
            except (UnauthorizedError, ForbiddenError):
                viewer = None
    if state:
        q = q.where(Property.state == state)
    if area:
        q = q.where(Property.area == area)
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
    result = await db.execute(q.limit(page_size))
    if near is not None:
        rows = result.all()
        props = unique_properties([prop for prop, _dist in rows])
        distances = {prop.id: float(dist) for prop, dist in rows}
        return await serialize_properties(db, props, viewer=viewer, distances=distances)
    props = unique_properties(list(result.scalars().all()))
    return await serialize_properties(db, props, viewer=viewer)


@router.get("/saved", response_model=list[PropertyPublic])
async def list_saved_properties(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[dict]:
    result = await db.execute(
        select(Property)
        .join(SavedProperty, SavedProperty.property_id == Property.id)
        .where(
            SavedProperty.user_id == user.id,
            Property.deleted_at.is_(None),
            Property.status != "deleted",
        )
        .order_by(SavedProperty.created_at.desc())
    )
    props = unique_properties(list(result.scalars().all()))
    return await serialize_properties(db, props, viewer=user)


@router.get("/mine", response_model=list[PropertyPublic])
async def list_my_properties(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
    status: str | None = Query(default=None),
    limit: int | None = Query(default=None, le=200),
) -> list[dict]:
    """Inventory alias for GET /properties?mine=true.

    Returns listings the caller owns and, for agents, listings they posted
    plus properties under an active management agreement.
    """
    managed_ids = await managed_property_ids(db, user.id) if user.role == "agent" else []
    q = (
        select(Property)
        .where(
            mine_filter(user, managed_ids),
            Property.deleted_at.is_(None),
            Property.status != "deleted",
        )
        .order_by(Property.created_at.desc())
        .limit(limit if limit is not None else 200)
    )
    if status is not None:
        q = q.where(Property.status == status)
    props = unique_properties(list((await db.scalars(q)).all()))
    return await serialize_properties(db, props, viewer=user)


@router.get("/{property_id}", response_model=PropertyPublic)
async def get_property(
    property_id: str,
    db: AsyncSession = Depends(get_db),
    authorization: str | None = Header(default=None),
) -> dict:
    prop = await db.get(Property, property_id)
    if not prop or _is_deleted(prop):
        raise NotFoundError("Property not found")
    viewer = None
    if authorization:
        try:
            viewer = await get_current_user(authorization=authorization, db=db)
        except (UnauthorizedError, ForbiddenError):
            viewer = None
    from app.services.trust import public_property_clause, paid_tenant
    publicly_approved = prop.status == PUBLIC_LISTING_STATUS and bool(await db.scalar(
        select(Property.id).where(Property.id == property_id, public_property_clause())))
    if not publicly_approved:
        # Drafts and unpublished listings are visible to the owner, the
        # listing agent, and an admin. A rented listing is also visible to
        # the student who paid. It still stays out of public search.
        if viewer is None:
            raise NotFoundError("Property not found")
        if not _can_view_property(prop, viewer) and not await _manages_property(db, prop, viewer) and not await paid_tenant(db, viewer, prop.id):
            raise NotFoundError("Property not found")
    return await serialize_property(db, prop, viewer=viewer)


@router.post("", response_model=PropertyPublic)
async def create_property(
    body: PropertyCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("landlord", "agent")),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict:
    key = normalize_idempotency_key(idempotency_key)
    fingerprint = fingerprint_from_create(body)
    # One create at a time per caller so a double click cannot insert twice.
    await lock_creator(db, user)

    mapping = None
    if key is not None:
        mapping, replay = await property_for_idempotency_key(db, user.id, key)
        if mapping is not None and replay is not None and not _is_deleted(replay):
            ensure_idempotent_replay(mapping, fingerprint)
            return await serialize_property(db, replay, viewer=user)

    duplicate = await recent_duplicate(db, user.id, fingerprint)
    if duplicate is not None:
        if key is not None:
            await remember_idempotency_key(
                db,
                user_id=user.id,
                key=key,
                property_id=duplicate.id,
                fingerprint=fingerprint,
                existing=mapping,
            )
        return await serialize_property(db, duplicate, viewer=user)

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
        toilets=body.toilets,
        total_units=body.total_units,
        available_units=(
            body.total_units if body.available_units is None else body.available_units
        ),
        service_charge=body.service_charge,
        available_from=body.available_from,
        furnished=body.furnished,
        video_url=body.video_url,
        amenities_json=json.dumps(body.amenities) if body.amenities is not None else None,
        verification_status="unverified",
    )
    if user.role == "agent":
        # Agent-posted listings are owned by the agent until a landlord
        # assigns management of a landlord-owned home. Both columns stay set
        # so ?mine=true and GET /properties/mine keep returning the row.
        prop.owner_user_id = user.id
        prop.agent_user_id = user.id
    db.add(prop)
    await db.flush()
    if key is not None:
        await remember_idempotency_key(
            db,
            user_id=user.id,
            key=key,
            property_id=prop.id,
            fingerprint=fingerprint,
            existing=mapping,
        )
    _queue_property_updated(db, prop, "created")
    return await serialize_property(db, prop, viewer=user)


@router.patch("/{property_id}", response_model=PropertyPublic)
async def update_property(
    property_id: str,
    body: PropertyUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("landlord", "agent")),
) -> dict:
    prop = await _property_for_edit(db, property_id, user)
    data = body.model_dump(exclude_unset=True)
    # Columns that must never be null if provided
    for name in (
        "title",
        "property_type",
        "state",
        "area",
        "rent_amount",
        "total_units",
        "available_units",
    ):
        if name in data and data[name] is None:
            raise ValidationAppError(f"{name} cannot be null")
    if "amenities" in data:
        amenities = data.pop("amenities")
        prop.amenities_json = json.dumps(amenities) if amenities is not None else None
    _ensure_unit_counts(prop, data)
    _ensure_stored_coordinate_pair(prop, data)
    # Note: status / verification_status / published_at are never editable here —
    # editing a listing must not restart verification.
    for name, value in data.items():
        setattr(prop, name, value)
    await db.flush()
    _queue_property_updated(db, prop, "updated")
    return await serialize_property(db, prop, viewer=user)


@router.post("/{property_id}/publish", response_model=PropertyPublic)
async def publish_property(
    property_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("landlord", "agent", "admin")),
) -> dict:
    prop = await _property_for_edit(db, property_id, user)
    from app.services.trust import require_identity, require_property
    await require_identity(db, user)
    await require_property(db, prop.id)
    # Property verification is separate from account verification.
    if prop.verification_status not in {"verified", "unverified"} and user.role != "admin":
        raise ValidationAppError("Property not eligible for publication")
    if prop.status not in {"draft", "unpublished", "rented", "published"}:
        raise ConflictError("This listing cannot be published")
    previous = prop.status
    # Relisting ends the active tenancy. The paid rent request stays in the ledger.
    if previous == "rented":
        prop.rented_by_user_id = None
        prop.rented_at = None
        # The last rent payment set available_units to 0. Putting the listing
        # back on the market offers every unit again unless the landlord
        # already chose a positive count.
        if prop.available_units <= 0:
            prop.available_units = prop.total_units if prop.total_units >= 1 else 1
    prop.status = "published"
    if previous != "published":
        prop.published_at = datetime.now(timezone.utc)
    await db.flush()
    _queue_property_updated(db, prop, "published")
    return await serialize_property(db, prop, viewer=user)


@router.post("/{property_id}/unpublish", response_model=PropertyPublic)
async def unpublish_property(
    property_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("landlord", "agent", "admin")),
) -> dict:
    """Take a published listing off the public market. Idempotent."""
    prop = await _property_for_edit(db, property_id, user)
    if prop.status == "unpublished":
        return await serialize_property(db, prop, viewer=user)
    if prop.status == "rented":
        raise ConflictError("A rented listing stays off the market until you relist it")
    if prop.status != "published":
        raise ConflictError("Only a published listing can be unpublished")
    prop.status = "unpublished"
    await db.flush()
    _queue_property_updated(db, prop, "updated")
    return await serialize_property(db, prop, viewer=user)


class PropertyDeleted(BaseModel):
    id: str
    status: str
    deleted_at: str


@router.delete("/{property_id}", response_model=PropertyDeleted)
async def delete_property(
    property_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("landlord", "agent", "admin")),
) -> dict:
    """Soft-delete a listing. Hidden everywhere, including ?mine=true.

    Refused while a rent payment still has the listing marked rented.
    """
    prop = await _property_for_edit(db, property_id, user)
    if user.role != "admin" and prop.owner_user_id != user.id:
        raise ForbiddenError("Only the owner can delete a listing")
    if has_active_paid_rental(prop):
        raise ConflictError(
            "Cannot delete this listing while it has an active paid rental",
            details={"property_id": prop.id, "status": prop.status},
        )
    deleted_at = datetime.now(timezone.utc)
    prop.status = "deleted"
    prop.deleted_at = deleted_at
    await db.flush()
    _queue_property_updated(db, prop, "deleted")
    return {
        "id": prop.id,
        "status": prop.status,
        "deleted_at": deleted_at.isoformat(),
    }


@router.post("/{property_id}/save")
async def save_property(
    property_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("student", "seeker")),
) -> dict:
    prop = await db.get(Property, property_id)
    if not prop or _is_deleted(prop):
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
    if not prop or _is_deleted(prop):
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


async def _delete_stored_image(object_key: str) -> None:
    """Remove the object from R2 or local storage. Failure does not fail the request."""
    purpose = object_key.split("/", 1)[0] if object_key else ""
    try:
        await get_storage_provider().delete_object(
            object_key=object_key,
            public=purpose in PUBLIC_PURPOSES,
        )
    except Exception as exc:
        logger.warning(
            "Property image object delete failed: exception_type=%s",
            type(exc).__name__,
        )


@router.post("/{property_id}/images", response_model=PropertyImageOut)
async def attach_property_image(
    property_id: str,
    body: PropertyImageAttach,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("landlord", "agent")),
) -> dict:
    prop = await _property_for_edit(db, property_id, user)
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
        # 0 is a real sort order. `or -1` would treat it as missing and
        # assign the next image the same position.
        sort_order = int(-1 if max_row is None else max_row) + 1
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
    await apply_variants_to_property_image(image)
    await db.flush()
    return property_image_payload(image)


@router.delete("/{property_id}/images/{image_id}")
async def detach_property_image(
    property_id: str,
    image_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("landlord", "agent")),
) -> dict:
    await _property_for_edit(db, property_id, user)
    image = await db.get(PropertyImage, image_id)
    if image is None or image.property_id != property_id:
        raise NotFoundError("Image not found")
    was_cover = image.is_cover
    object_key = image.object_key
    await db.delete(image)
    await db.flush()
    if was_cover:
        nxt = (
            await db.execute(
                select(PropertyImage)
                .where(PropertyImage.property_id == property_id)
                .order_by(PropertyImage.sort_order, PropertyImage.created_at)
                .limit(1)
            )
        ).scalar_one_or_none()
        if nxt is not None:
            nxt.is_cover = True
            await db.flush()
    await _delete_stored_image(object_key)
    await delete_variants_for_key(object_key)
    return {"ok": True}


@router.post("/{property_id}/images/{image_id}/cover", response_model=PropertyImageOut)
async def set_cover_image(
    property_id: str,
    image_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("landlord", "agent")),
) -> dict:
    await _property_for_edit(db, property_id, user)
    image = await db.get(PropertyImage, image_id)
    if image is None or image.property_id != property_id:
        raise NotFoundError("Image not found")
    await db.execute(
        update(PropertyImage)
        .where(PropertyImage.property_id == property_id)
        .values(is_cover=False)
        .execution_options(synchronize_session=False)
    )
    # Reload so the committed flag is false, then mark this row the cover.
    # Setting true on the pre-update value would look like a no-op to the ORM
    # and the bulk update would leave the listing with no cover.
    await db.refresh(image)
    image.is_cover = True
    await db.flush()
    return property_image_payload(image)


class PropertyImageOrder(BaseModel):
    image_ids: list[str] = Field(min_length=0, max_length=100)


@router.put("/{property_id}/images/order", response_model=list[PropertyImageOut])
async def reorder_property_images(
    property_id: str,
    body: PropertyImageOrder,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("landlord", "agent")),
) -> list[dict]:
    """Set sort_order from the given id list. The list must be every image once."""
    await _property_for_edit(db, property_id, user)
    rows = (
        await db.execute(
            select(PropertyImage)
            .where(PropertyImage.property_id == property_id)
            .order_by(PropertyImage.sort_order, PropertyImage.created_at)
        )
    ).scalars().all()
    current = {row.id: row for row in rows}
    if len(body.image_ids) != len(current) or set(body.image_ids) != set(current):
        raise ValidationAppError(
            "image_ids must list every image on this property exactly once"
        )
    ordered: list[dict] = []
    for index, image_id in enumerate(body.image_ids):
        image = current[image_id]
        image.sort_order = index
        ordered.append(property_image_payload(image))
    await db.flush()
    return ordered
