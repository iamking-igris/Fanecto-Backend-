import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_roles
from app.core.config import get_settings
from app.core.exceptions import ForbiddenError, NotFoundError, ValidationAppError
from app.database.session import get_db
from app.models.property import Property, PropertyImage, SavedProperty
from app.models.inspection import Inspection
from app.models.user import User

router = APIRouter(prefix="/properties", tags=["properties"])


class PropertyCreate(BaseModel):
    title: str = Field(min_length=3, max_length=300)
    description: str | None = None
    property_type: str
    state: str
    area: str
    address_line: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    rent_amount: int = Field(gt=0)
    rent_frequency: str = "annually"
    bedrooms: int | None = None
    bathrooms: int | None = None
    # Additive: same field PropertyUpdate already accepted, so a listing can be
    # created with its amenities in one round-trip (no schema change).
    amenities: list[str] | None = None


class PropertyUpdate(BaseModel):
    """Partial update payload — only fields present in the request are applied."""

    title: str | None = Field(default=None, min_length=3, max_length=300)
    description: str | None = None
    property_type: str | None = None
    state: str | None = None
    area: str | None = None
    address_line: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    rent_amount: int | None = Field(default=None, gt=0)
    rent_frequency: str | None = None
    bedrooms: int | None = None
    bathrooms: int | None = None
    amenities: list[str] | None = None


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
    area: str
    rent_amount: int
    rent_frequency: str
    latitude: float | None
    longitude: float | None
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


async def serialize_property(db: AsyncSession, prop: Property) -> dict:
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
        "area": prop.area,
        "rent_amount": prop.rent_amount,
        "rent_frequency": prop.rent_frequency,
        "latitude": prop.latitude,
        "longitude": prop.longitude,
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
    authorization: str | None = Header(default=None),
) -> list[dict]:
    q = select(Property).where(Property.status == status)
    if state:
        q = q.where(Property.state == state)
    if area:
        q = q.where(Property.area == area)
    if mine:
        user = await get_current_user(authorization=authorization, db=db)
        q = q.where(
            (Property.owner_user_id == user.id) | (Property.agent_user_id == user.id)
        )
    result = await db.execute(q.order_by(Property.created_at.desc()).limit(limit))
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
        area=body.area,
        address_line=body.address_line,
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
