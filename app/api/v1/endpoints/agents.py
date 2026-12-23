"""Authenticated agent self-service: weekly availability."""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.exceptions import ForbiddenError
from app.database.session import get_db
from app.models.user import User
from app.schemas.agent_availability import (
    AgentAvailabilityPublic,
    AgentAvailabilityUpdate,
    availability_for_agent,
)

router = APIRouter(prefix="/agents", tags=["agents"])


def _require_active_agent(user: User) -> None:
    if user.role != "agent" or user.account_status != "active":
        raise ForbiddenError("Only active agents can manage availability")


@router.get("/me/availability", response_model=AgentAvailabilityPublic)
async def get_my_availability(
    user: User = Depends(get_current_user),
) -> AgentAvailabilityPublic:
    _require_active_agent(user)
    return availability_for_agent(user)


@router.put("/me/availability", response_model=AgentAvailabilityPublic)
async def save_my_availability(
    body: AgentAvailabilityUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> AgentAvailabilityPublic:
    _require_active_agent(user)
    owner = await db.get(User, user.id, with_for_update=True)
    if not owner or owner.role != "agent" or owner.account_status != "active":
        raise ForbiddenError("Only active agents can manage availability")
    owner.agent_availability = body.stored()
    owner.agent_availability_updated_at = datetime.now(timezone.utc)
    if body.service_areas is not None:
        owner.service_areas = body.service_areas
    await db.flush()
    return availability_for_agent(owner)
