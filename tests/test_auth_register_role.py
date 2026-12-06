import pytest
from app.core.exceptions import ForbiddenError, ValidationAppError
from app.services.auth_service import PUBLIC_REGISTER_ROLES


def test_admin_not_in_public_roles():
    assert "admin" not in PUBLIC_REGISTER_ROLES


def test_core_roles_allowed():
    for r in ("student", "seeker", "landlord", "agent", "inspector"):
        assert r in PUBLIC_REGISTER_ROLES
