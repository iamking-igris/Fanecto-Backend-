from __future__ import annotations

from pydantic import BaseModel, EmailStr, Field, model_validator

from app.core.config import get_settings


def _avatar_url(object_key: str | None) -> str | None:
    if not object_key:
        return None
    return f"{get_settings().backend_url}/api/v1/files/{object_key}"


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=6, max_length=128)
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    phone: str | None = None
    role: str = Field(description="student|seeker|landlord|agent|inspector — never admin via public register")


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class ProfileUpdate(BaseModel):
    """Self-service profile edits. Only these fields are accepted — role, email,
    account_status, verification_status, fanecto_verified and inspector_activated
    are intentionally absent so they can never be set through this endpoint."""

    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)
    phone: str | None = None
    display_name: str | None = Field(default=None, min_length=1, max_length=200)
    avatar_object_key: str | None = None


class IdentityVerificationRequest(BaseModel):
    document_label: str | None = None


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
    avatar_url: str | None = None
    inspector_activated: bool = False

    model_config = {"from_attributes": True}

    @model_validator(mode="before")
    @classmethod
    def _compute_avatar_url(cls, data: object) -> object:
        """avatar_url is derived from avatar_object_key (no DB column), so it must
        be computed here for both ORM User objects and plain dicts."""
        if isinstance(data, cls):
            return data
        if isinstance(data, dict):
            payload = dict(data)
            if payload.get("avatar_url") is None:
                payload["avatar_url"] = _avatar_url(payload.get("avatar_object_key"))
            return payload
        payload = {
            name: getattr(data, name)
            for name in cls.model_fields
            if name != "avatar_url" and hasattr(data, name)
        }
        payload["avatar_url"] = _avatar_url(getattr(data, "avatar_object_key", None))
        return payload


TokenResponse.model_rebuild()
