"""Agent weekly availability: enquiry signal plus optional time windows."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DAY_LABELS = {
    "mon": "Mon",
    "tue": "Tue",
    "wed": "Wed",
    "thu": "Thu",
    "fri": "Fri",
    "sat": "Sat",
    "sun": "Sun",
}
DAY_ALIASES = {
    "mon": "mon",
    "monday": "mon",
    "tue": "tue",
    "tues": "tue",
    "tuesday": "tue",
    "wed": "wed",
    "wednesday": "wed",
    "thu": "thu",
    "thur": "thu",
    "thurs": "thu",
    "thursday": "thu",
    "fri": "fri",
    "friday": "fri",
    "sat": "sat",
    "saturday": "sat",
    "sun": "sun",
    "sunday": "sun",
}
Status = Literal["not_configured", "paused", "open"]
TIME_PATTERN = r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"


def normalize_service_areas(areas: list[str] | None) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for area in areas or []:
        if not isinstance(area, str):
            raise ValueError("Service areas must be strings")
        cleaned = " ".join(area.split())
        if not cleaned or len(cleaned) > 120:
            raise ValueError("Service areas must be 1–120 characters")
        key = cleaned.casefold()
        if key not in seen:
            result.append(cleaned)
            seen.add(key)
    if len(result) > 30:
        raise ValueError("At most 30 service areas")
    return result


def stored_service_areas(user) -> list[str]:
    raw = getattr(user, "service_areas", None)
    if isinstance(raw, list):
        try:
            return normalize_service_areas([item for item in raw if isinstance(item, str)])
        except ValueError:
            return []
    return []


def canonical_day(value: str) -> str:
    key = DAY_ALIASES.get(str(value).strip().casefold())
    if not key:
        raise ValueError("Day must be one of mon–sun")
    return key


class AgentSlot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(default="", max_length=100)
    start: str = Field(pattern=TIME_PATTERN)
    end: str = Field(pattern=TIME_PATTERN)

    @model_validator(mode="after")
    def ordered(self):
        if self.start >= self.end:
            raise ValueError("End time must be after start time")
        if not self.id:
            self.id = f"{self.start}-{self.end}"
        return self


class AgentDay(BaseModel):
    model_config = ConfigDict(extra="ignore")
    day: str
    enabled: bool = False
    slots: list[AgentSlot] = Field(default_factory=list, max_length=12)
    notes: str = Field(default="", max_length=500)

    @field_validator("day")
    @classmethod
    def normalize_day(cls, value: str) -> str:
        return canonical_day(value)

    @field_validator("notes", mode="before")
    @classmethod
    def clean_notes(cls, value: object) -> object:
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        return value

    @model_validator(mode="after")
    def validate_slots(self):
        ordered = sorted(self.slots, key=lambda slot: slot.start)
        if len({slot.id for slot in ordered}) != len(ordered):
            raise ValueError("Duplicate time slot ID")
        if any(a.end > b.start for a, b in zip(ordered, ordered[1:])):
            raise ValueError("Time slots must not overlap")
        self.slots = ordered
        if self.slots:
            self.enabled = True
        return self


def default_days() -> list[dict]:
    return [
        {"day": day, "enabled": False, "slots": [], "notes": ""}
        for day in DAYS
    ]


def _slot_list(raw: Any) -> list[dict]:
    if not raw:
        return []
    if not isinstance(raw, list):
        raise ValueError("Time windows must be a list")
    slots = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("Each time window must be an object")
        slots.append(item)
    return slots


def coerce_days(payload: dict) -> list[dict]:
    """Accept the frontend toggle map, a day array, or an inspector-like week."""
    if payload.get("days") is not None:
        raw_days = payload["days"]
        if isinstance(raw_days, dict):
            by_day = {day: {"day": day, "enabled": False, "slots": [], "notes": ""} for day in DAYS}
            for key, value in raw_days.items():
                day = canonical_day(key)
                if isinstance(value, bool):
                    by_day[day]["enabled"] = value
                elif isinstance(value, dict):
                    by_day[day] = {
                        "day": day,
                        "enabled": bool(value.get("enabled", value.get("available", value.get("on", False)))),
                        "slots": _slot_list(value.get("slots") or value.get("windows") or value.get("time_windows")),
                        "notes": value.get("notes") or value.get("note") or "",
                    }
                else:
                    raise ValueError("Each day toggle must be a boolean or object")
            return [by_day[day] for day in DAYS]
        if isinstance(raw_days, list):
            found: dict[str, dict] = {}
            for item in raw_days:
                if not isinstance(item, dict):
                    raise ValueError("Each day must be an object")
                day = canonical_day(item.get("day") or item.get("name") or item.get("id") or "")
                found[day] = {
                    "day": day,
                    "enabled": bool(item.get("enabled", item.get("available", item.get("on", False)))),
                    "slots": _slot_list(item.get("slots") or item.get("windows") or item.get("time_windows")),
                    "notes": item.get("notes") or item.get("note") or "",
                }
            if set(found) != set(DAYS):
                raise ValueError("Provide all seven days")
            return [found[day] for day in DAYS]
        raise ValueError("days must be an object or a list")
    week = payload.get("week")
    if isinstance(week, dict):
        rows = []
        for day in DAYS:
            item = week.get(day) or week.get(DAY_LABELS[day]) or {}
            if not isinstance(item, dict):
                raise ValueError("Each week day must be an object")
            mode = item.get("mode")
            enabled = bool(item.get("enabled", mode == "available"))
            rows.append(
                {
                    "day": day,
                    "enabled": enabled,
                    "slots": _slot_list(item.get("slots") or item.get("windows")),
                    "notes": item.get("notes") or item.get("note") or "",
                }
            )
        return rows
    return default_days()


class AgentAvailabilityUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")
    status: Status | None = None
    accepting_enquiries: bool | None = None
    on: bool | None = None
    days: list[AgentDay] | dict[str, Any] | None = None
    week: dict[str, Any] | None = None
    notes: str = Field(default="", max_length=1000)
    service_areas: list[str] | None = None

    @model_validator(mode="before")
    @classmethod
    def coerce(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        payload = dict(data)
        payload["days"] = coerce_days(payload)
        if payload.get("notes") is None:
            payload["notes"] = ""
        elif isinstance(payload.get("notes"), str):
            payload["notes"] = payload["notes"].strip()
        return payload

    @field_validator("service_areas")
    @classmethod
    def areas(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return normalize_service_areas(value)

    @model_validator(mode="after")
    def validate_week(self):
        days = self.days if isinstance(self.days, list) else []
        if {day.day for day in days} != set(DAYS) or len(days) != 7:
            raise ValueError("Provide all seven days")
        self.days = sorted(days, key=lambda day: DAYS.index(day.day))
        accepting = self.accepting_enquiries
        if accepting is None:
            accepting = self.on
        if self.status is None:
            if accepting is True:
                self.status = "open"
            elif accepting is False:
                self.status = "paused"
            else:
                self.status = "open" if any(day.enabled for day in self.days) else "paused"
        if accepting is None:
            accepting = self.status == "open"
        self.accepting_enquiries = accepting
        self.on = accepting
        if self.status == "open" and not any(day.enabled for day in self.days):
            raise ValueError("Enable at least one day before accepting enquiries")
        if self.status == "open":
            self.accepting_enquiries = True
            self.on = True
        elif self.status in {"paused", "not_configured"}:
            self.accepting_enquiries = False
            self.on = False
        return self

    def stored(self) -> dict:
        return {
            "status": self.status,
            "accepting_enquiries": bool(self.accepting_enquiries),
            "days": [day.model_dump() for day in self.days],
            "notes": self.notes,
        }


class AgentAvailabilityPublic(BaseModel):
    status: Status
    accepting_enquiries: bool
    on: bool
    days: list[AgentDay]
    week: dict[str, dict]
    day_toggles: dict[str, bool]
    notes: str
    service_areas: list[str]
    updated_at: datetime | None = None


def availability_for_agent(user) -> AgentAvailabilityPublic:
    stored = user.agent_availability if isinstance(getattr(user, "agent_availability", None), dict) else None
    areas = stored_service_areas(user)
    if not stored:
        days = [AgentDay.model_validate(row) for row in default_days()]
        return AgentAvailabilityPublic(
            status="not_configured",
            accepting_enquiries=False,
            on=False,
            days=days,
            week={day.day: {"enabled": day.enabled, "slots": [], "notes": ""} for day in days},
            day_toggles={DAY_LABELS[day.day]: day.enabled for day in days},
            notes="",
            service_areas=areas,
            updated_at=None,
        )
    parsed = AgentAvailabilityUpdate.model_validate(
        {
            "status": stored.get("status") or "paused",
            "accepting_enquiries": stored.get("accepting_enquiries"),
            "days": stored.get("days") or default_days(),
            "notes": stored.get("notes") or "",
            "service_areas": areas,
        }
    )
    updated_at = user.agent_availability_updated_at
    if updated_at is not None and updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    days = parsed.days if isinstance(parsed.days, list) else []
    return AgentAvailabilityPublic(
        status=parsed.status or "paused",
        accepting_enquiries=bool(parsed.accepting_enquiries),
        on=bool(parsed.on),
        days=days,
        week={
            day.day: {
                "enabled": day.enabled,
                "slots": [slot.model_dump() for slot in day.slots],
                "notes": day.notes,
            }
            for day in days
        },
        day_toggles={DAY_LABELS[day.day]: day.enabled for day in days},
        notes=parsed.notes,
        service_areas=areas,
        updated_at=updated_at,
    )
