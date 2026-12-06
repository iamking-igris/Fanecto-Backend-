from __future__ import annotations

from enum import StrEnum


class Role(StrEnum):
    STUDENT = "student"
    SEEKER = "seeker"
    LANDLORD = "landlord"
    AGENT = "agent"
    INSPECTOR = "inspector"
    ADMIN = "admin"


SEEKER_ROLES = frozenset({Role.STUDENT, Role.SEEKER})
SUPPLY_ROLES = frozenset({Role.LANDLORD, Role.AGENT})
INSPECTOR_ROLES = frozenset({Role.INSPECTOR})
ADMIN_ROLES = frozenset({Role.ADMIN})


def is_seeker_role(role: str | Role) -> bool:
    return Role(role) in SEEKER_ROLES


def is_admin(role: str | Role) -> bool:
    return Role(role) == Role.ADMIN


def can_manage_property(*, role: str, owner_id: str, agent_id: str | None, user_id: str) -> bool:
    r = Role(role)
    if r == Role.ADMIN:
        return True
    if r == Role.LANDLORD and str(owner_id) == str(user_id):
        return True
    if r == Role.AGENT and agent_id and str(agent_id) == str(user_id):
        return True
    return False


def can_act_on_inspection_as_client(*, role: str, seeker_id: str, user_id: str) -> bool:
    return is_seeker_role(role) and str(seeker_id) == str(user_id)


def can_act_on_inspection_as_inspector(*, role: str, inspector_id: str, user_id: str) -> bool:
    return Role(role) == Role.INSPECTOR and str(inspector_id) == str(user_id)
