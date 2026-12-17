"""Declarative permission table for the Workbench REST API.

Single source of truth for "what does each role allow": the FastAPI route
dependency (:func:`require_permission`), the plain check used inside a route
body (:func:`has_permission`), the ownership helper for per-document removal
(:func:`can_remove_document`), and ``/auth/me``'s ``permissions`` list (via
:func:`permissions_for`) all derive from the same ``_MINIMUM_ROLE`` table.

Role ordering is ``viewer < editor < admin`` (``openkb.auth_store.ROLE_RANK``).
A permission's minimum role is the lowest role that may use it; ``admin``
always satisfies every permission. Default minimums, chosen to keep
day-to-day knowledge-base work (reading, chatting, adding/editing/generating
content) available to ``editor`` while reserving installation-level actions
(KB lifecycle, global/KB settings, connector credentials, backup/restore,
user management) for ``admin``. Adjust this one table to change the policy —
no route needs to change.
"""

from __future__ import annotations

from typing import Annotated, Callable, Literal, get_args

from fastapi import Depends

from openkb.auth import Principal, get_principal
from openkb.auth_store import ROLE_RANK, AuthError, Role

Permission = Literal[
    "kb.read",
    "chat",
    "doc.add",
    "doc.remove_own",
    "doc.remove_any",
    "doc.recompile_all",
    "page.edit",
    "page.delete",
    "generate",
    "lint",
    "lint.fix",
    "kb.create",
    "kb.delete",
    "kb.config",
    "settings",
    "connectors",
    "watch",
    "backup",
    "users.manage",
]

ALL_PERMISSIONS: tuple[Permission, ...] = get_args(Permission)

_MINIMUM_ROLE: dict[Permission, Role] = {
    "kb.read": "viewer",
    "chat": "viewer",
    "doc.add": "editor",
    "doc.remove_own": "editor",
    "page.edit": "editor",
    "page.delete": "editor",
    "generate": "editor",
    "lint": "editor",
    "lint.fix": "editor",
    "watch": "editor",
    "doc.remove_any": "admin",
    "doc.recompile_all": "admin",
    "kb.create": "admin",
    "kb.delete": "admin",
    "kb.config": "admin",
    "settings": "admin",
    "connectors": "admin",
    "backup": "admin",
    "users.manage": "admin",
}

assert set(_MINIMUM_ROLE) == set(ALL_PERMISSIONS), "every Permission needs a minimum role"

# Upload/registry "owner" values that are never a real user identity (CLI,
# connectors, pre-RBAC registry entries). A document stamped with one of
# these is treated the same as an unowned legacy document: removable only by
# someone with doc.remove_any (i.e. an admin), never by doc.remove_own alone.
SYSTEM_UPLOADERS = frozenset({"legacy", "cli", "gdrive", "watcher", "local", "api-token", "cloud"})


def has_permission(principal: Principal, permission: Permission) -> bool:
    return ROLE_RANK[principal.role] >= ROLE_RANK[_MINIMUM_ROLE[permission]]


def permissions_for(role: Role) -> list[Permission]:
    """Permissions available to ``role``, in ``ALL_PERMISSIONS`` order."""
    return [p for p in ALL_PERMISSIONS if ROLE_RANK[role] >= ROLE_RANK[_MINIMUM_ROLE[p]]]


def can_remove_document(principal: Principal, uploaded_by: str | None) -> bool:
    """Whether ``principal`` may remove/recompile a document stamped ``uploaded_by``.

    ``uploaded_by`` is ``None`` for registry entries written before this field
    existed; such legacy entries and anything stamped with a
    :data:`SYSTEM_UPLOADERS` label are never "owned" by a specific editor, so
    only ``doc.remove_any`` (admin) can touch them.
    """
    if has_permission(principal, "doc.remove_any"):
        return True
    if not has_permission(principal, "doc.remove_own"):
        return False
    return bool(uploaded_by) and uploaded_by not in SYSTEM_UPLOADERS and uploaded_by == principal.id


def enforce_permission(principal: Principal, permission: Permission) -> None:
    if not has_permission(principal, permission):
        raise AuthError("forbidden", "Your role does not allow this action.", 403)


def require_permission(permission: Permission) -> Callable[..., Principal]:
    """FastAPI dependency: require ``permission`` to be present on the caller."""

    def dependency(principal: Annotated[Principal, Depends(get_principal)]) -> Principal:
        enforce_permission(principal, permission)
        return principal

    return dependency
