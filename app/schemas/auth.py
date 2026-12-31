from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, EmailStr, Field, computed_field, field_validator, model_validator

from app.integrations.storage.factory import stored_object_url
from app.schemas.agent_availability import normalize_service_areas, stored_service_areas
from app.schemas.availability import AvailabilityPublic, availability_for
from app.services.agent_listing_policy import agent_listing_test_enabled


def _avatar_url(object_key: str | None) -> str | None:
    if not object_key:
        return None
    return stored_object_url(object_key)


def _optional_object_url(object_key: str | None) -> str | None:
    if not object_key:
        return None
    return stored_object_url(object_key)


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=6, max_length=128)
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    phone: str | None = None
    role: str = Field(description="student|seeker|landlord|agent|inspector — never admin via public register")


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(max_length=128)


class ProfileUpdate(BaseModel):
    """Self-service profile edits. Only these fields are accepted — role, email,
    account_status, verification_status, fanecto_verified and inspector_activated
    are intentionally absent so they can never be set through this endpoint."""

    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)
    phone: str | None = None
    display_name: str | None = Field(default=None, min_length=1, max_length=200)
    avatar_object_key: str | None = None
    bio: str | None = Field(default=None, max_length=1000)
    school: str | None = Field(default=None, max_length=200)
    campus: str | None = Field(default=None, max_length=200)
    area: str | None = Field(default=None, max_length=128)
    city: str | None = Field(default=None, max_length=128)
    inspector_fee_min: int | None = Field(default=None, ge=0)
    inspector_fee_max: int | None = Field(default=None, ge=0)
    service_areas: list[str] | None = Field(default=None, max_length=30)

    @field_validator("service_areas")
    @classmethod
    def _normalize_service_areas(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return []
        return normalize_service_areas(value)

    @field_validator("bio", "school", "campus", "area", "city", mode="before")
    @classmethod
    def _blank_profile_text_to_none(cls, value: object) -> object:
        """Explicit null or a blank string clears the column. Omitted fields stay unset."""
        if value is None:
            return None
        if isinstance(value, str) and value.strip() == "":
            return None
        return value


class IdentityVerificationRequest(BaseModel):
    document_label: str | None = Field(default=None, max_length=200)
    document_object_key: str | None = Field(default=None, max_length=512)

    @field_validator("document_label", "document_object_key", mode="before")
    @classmethod
    def _blank_to_none(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str) and value.strip() == "":
            return None
        return value


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=6, max_length=128)


class PasswordChangeResponse(BaseModel):
    ok: bool = True


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: "UserPublic"


class UserPublic(BaseModel):
    id: str
    email: str
    role: str
    display_name: str
    account_status: str
    verification_status: str
    fanecto_verified: bool = False
    first_name: str | None = None
    last_name: str | None = None
    phone: str | None = None
    bio: str | None = None
    school: str | None = None
    campus: str | None = None
    area: str | None = None
    city: str | None = None
    avatar_url: str | None = None
    avatar_thumb_url: str | None = None
    avatar_medium_url: str | None = None
    inspector_activated: bool = False
    inspector_availability: AvailabilityPublic | None = None
    inspector_fee_min: int | None = None
    inspector_fee_max: int | None = None
    service_areas: list[str] = []
    identity_document_label: str | None = None
    identity_document_on_file: bool = False
    created_at: datetime

    model_config = {"from_attributes": True}

    @computed_field
    @property
    def agent_listing_test_mode(self) -> bool:
        return self.role == "agent" and self.account_status == "active" and agent_listing_test_enabled()

    @model_validator(mode="before")
    @classmethod
    def _compute_avatar_url(cls, data: object) -> object:
        """avatar_url and identity_document_on_file are derived (no public columns).

        identity_document_object_key is copied onto the payload so AdminUserPublic
        can expose it. UserPublic does not declare that field, so public responses
        drop it.
        """
        if isinstance(data, cls):
            return data
        if isinstance(data, dict):
            payload = dict(data)
            if payload.get("avatar_url") is None:
                payload["avatar_url"] = _avatar_url(payload.get("avatar_object_key"))
            if payload.get("avatar_thumb_url") is None:
                payload["avatar_thumb_url"] = _optional_object_url(
                    payload.get("avatar_thumb_object_key")
                )
            if payload.get("avatar_medium_url") is None:
                payload["avatar_medium_url"] = _optional_object_url(
                    payload.get("avatar_medium_object_key")
                )
            # Recompute from the key when the caller still has it. A public dump
            # has already dropped the key and carries identity_document_on_file.
            if "identity_document_object_key" in payload:
                payload["identity_document_on_file"] = bool(
                    payload.get("identity_document_object_key")
                )
            elif "identity_document_on_file" not in payload:
                payload["identity_document_on_file"] = False
            if "service_areas" not in payload or payload.get("service_areas") is None:
                payload["service_areas"] = []
            return payload
        computed = {
            "avatar_url",
            "avatar_thumb_url",
            "avatar_medium_url",
            "identity_document_on_file",
        }
        payload = {
            name: getattr(data, name)
            for name in cls.model_fields
            if name not in computed and hasattr(data, name)
        }
        if getattr(data, "role", None) == "inspector":
            payload["inspector_availability"] = availability_for(data)
            payload["service_areas"] = availability_for(data).service_areas
        elif getattr(data, "role", None) == "agent":
            payload["service_areas"] = stored_service_areas(data)
        else:
            payload["service_areas"] = stored_service_areas(data)
        payload["avatar_url"] = _avatar_url(getattr(data, "avatar_object_key", None))
        payload["avatar_thumb_url"] = _optional_object_url(
            getattr(data, "avatar_thumb_object_key", None)
        )
        payload["avatar_medium_url"] = _optional_object_url(
            getattr(data, "avatar_medium_object_key", None)
        )
        document_key = getattr(data, "identity_document_object_key", None)
        payload["identity_document_on_file"] = bool(document_key)
        if hasattr(data, "identity_document_object_key"):
            payload["identity_document_object_key"] = document_key
        return payload


class AdminUserPublic(UserPublic):
    """Admin user payloads include the stored identity-document object key."""

    identity_document_object_key: str | None = None
    suspended_until: datetime | None = None
    status_reason: str | None = None


TokenResponse.model_rebuild()


class PasswordForgotRequest(BaseModel):
    email: EmailStr

class PasswordResetRequest(BaseModel):
    token: str = Field(min_length=1, max_length=160)
    new_password: str = Field(min_length=8, max_length=128)

class EmailVerifyRequest(BaseModel):
    token: str = Field(min_length=1, max_length=160)

class EmailPreferencesRequest(BaseModel):
    enabled: bool
