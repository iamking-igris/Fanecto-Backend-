"""Inspector availability is self-service, independent of identity approval."""
import json
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
Status = Literal["not_configured", "paused", "open"]


class Slot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=100)
    start: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    end: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")

    @model_validator(mode="after")
    def ordered(self):
        if self.start >= self.end:
            raise ValueError("End time must be after start time")
        return self


class Day(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["unconfigured", "unavailable", "available"]
    slots: list[Slot] = Field(max_length=12)

    @model_validator(mode="after")
    def validate_slots(self):
        if self.mode == "available" and not self.slots:
            raise ValueError("Available days need at least one time slot")
        if self.mode == "unconfigured" and self.slots:
            raise ValueError("Unconfigured days must be empty")
        ordered = sorted(self.slots, key=lambda slot: slot.start)
        if len({s.id for s in ordered}) != len(ordered):
            raise ValueError("Duplicate time slot ID")
        if any(a.end > b.start for a, b in zip(ordered, ordered[1:])):
            raise ValueError("Time slots must not overlap")
        self.slots = ordered
        return self


class AvailabilityUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Status
    week: dict[str, Day]
    service_areas: list[str] = Field(max_length=30)

    @field_validator("service_areas")
    @classmethod
    def normalize_areas(cls, areas):
        result = []
        seen = set()
        for area in areas:
            area = " ".join(area.split())
            if not area or len(area) > 120:
                raise ValueError("Service areas must be 1–120 characters")
            if area.casefold() not in seen:
                result.append(area)
                seen.add(area.casefold())
        return result

    @model_validator(mode="after")
    def validate_week(self):
        if set(self.week) != set(DAYS):
            raise ValueError("Provide all seven days")
        if self.status == "open" and not (self.service_areas and any(d.mode == "available" for d in self.week.values())):
            raise ValueError("Add working hours and a service area before opening availability")
        return self


class AvailabilityPublic(AvailabilityUpdate):
    updated_at: datetime | None = None


def availability_for(user) -> AvailabilityPublic:
    areas = []
    try:
        raw = json.loads(user.inspector_service_areas or "[]")
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, str) and 0 < len(" ".join(item.split())) <= 120:
                    areas.append(item)
    except (TypeError, ValueError):
        pass
    week = user.inspector_weekly_schedule or {day: {"mode": "unconfigured", "slots": []} for day in DAYS}
    status = user.availability_status if user.availability_status in ("open", "paused", "not_configured") else "not_configured"
    if not user.inspector_weekly_schedule:
        status = "not_configured"
    updated_at = user.inspector_availability_updated_at
    if updated_at is not None and updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    return AvailabilityPublic(status=status, week=week, service_areas=areas[:30], updated_at=updated_at)
