"""Server-authoritative guide progression. Acknowledgement is educational, not a transaction."""
from datetime import datetime, timezone

from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, ForbiddenError, ValidationAppError
from app.models.user import JourneyGuideProgress, User

GUIDE_VERSION = 1
STEP_COUNTS = {"student": 8, "seeker": 8, "landlord": 6, "agent": 10}


class GuideStatus(BaseModel):
    role: str
    version: int
    required: bool
    total_steps: int
    completed_steps: int
    completed: bool
    completed_at: datetime | None = None


class GuideAdvance(BaseModel):
    version: int = Field(strict=True, ge=1)
    step: int = Field(strict=True, ge=1)
    acknowledge: bool = Field(default=False, strict=True)


def status_for(user: User, row: JourneyGuideProgress | None) -> GuideStatus:
    count = STEP_COUNTS.get(user.role, 0)
    steps = min(count, max(0, row.completed_steps)) if row else 0
    completed_at = row.completed_at if row and steps == count and count else None
    if completed_at is not None and completed_at.tzinfo is None:
        completed_at = completed_at.replace(tzinfo=timezone.utc)
    return GuideStatus(
        role=user.role, version=GUIDE_VERSION, required=bool(count), total_steps=count,
        completed_steps=steps, completed=(not count or completed_at is not None),
        completed_at=completed_at,
    )


async def get_status(db: AsyncSession, user: User) -> GuideStatus:
    if user.role not in STEP_COUNTS:
        return status_for(user, None)
    row = await db.get(JourneyGuideProgress, (user.id, user.role, GUIDE_VERSION))
    return status_for(user, row)


async def advance(db: AsyncSession, user: User, body: GuideAdvance) -> GuideStatus:
    # Lock the existing account row, including when the progress row has not yet
    # been created. This serializes concurrent tabs and retries in PostgreSQL.
    user = await db.get(User, user.id, with_for_update=True, populate_existing=True)
    if user is None:
        raise ForbiddenError("Account is not available")
    count = STEP_COUNTS.get(user.role)
    if not count:
        raise ForbiddenError("No mandatory journey guide for this role")
    if body.version != GUIDE_VERSION:
        raise ConflictError("The guide has been updated. Refresh and try again.")
    if body.step > count or body.acknowledge != (body.step == count):
        raise ValidationAppError("Acknowledge only the final stage of the guide")
    key = (user.id, user.role, GUIDE_VERSION)
    row = await db.get(JourneyGuideProgress, key)
    previous = status_for(user, row)
    if previous.completed or body.step <= previous.completed_steps:
        return previous  # Replaying an already saved step is safe.
    if body.step != previous.completed_steps + 1:
        raise ConflictError("Complete the previous guide stages first")
    if row is None:
        row = JourneyGuideProgress(user_id=user.id, role=user.role, version=GUIDE_VERSION, completed_steps=0)
        db.add(row)
    row.completed_steps = body.step
    if body.step == count:
        row.completed_at = datetime.now(timezone.utc)
    await db.flush()
    return status_for(user, row)
