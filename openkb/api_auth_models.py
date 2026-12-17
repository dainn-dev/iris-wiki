"""Request and response schemas for the Workbench identity API."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, SecretStr, StrictBool, model_validator

from openkb.auth_store import Mode, Role
from openkb.permissions import Permission


class AuthErrorResponse(BaseModel):
    detail: str
    code: str


class StatusResponse(BaseModel):
    mode: Mode
    login_required: bool


class EmailRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str


class StartResponse(BaseModel):
    next: Literal["set_password", "password"]


class PasswordRequest(EmailRequest):
    password: SecretStr


class LoginUser(BaseModel):
    email: str
    role: Role


class LoginResponse(BaseModel):
    token: str
    expires_at: str
    user: LoginUser


class OkResponse(BaseModel):
    ok: Literal[True] = True


class MeResponse(BaseModel):
    id: str
    email: str | None
    role: Role
    kind: Literal["user", "token", "local"]
    mode: Mode
    permissions: list[Permission]


class AuditEntry(BaseModel):
    timestamp: str
    action: str
    actor: str | None = None
    target: str | None = None
    kb: str | None = None
    ip: str | None = None
    outcome: str = "ok"


class AuditListResponse(BaseModel):
    entries: list[AuditEntry]


class ChangePasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: SecretStr
    new_password: SecretStr


class MediaTokenResponse(BaseModel):
    token: str
    expires_in: int


class AdminUserItem(LoginUser):
    status: Literal["pending", "active", "disabled"]
    created_at: str | None
    created_by: str
    password_set_at: str | None
    source: Literal["file", "env"]


class AdminUserListResponse(BaseModel):
    users: list[AdminUserItem]


class AdminCreateUserRequest(EmailRequest):
    role: Role


class AdminUpdateUserRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Role | None = None
    disabled: StrictBool | None = None

    @model_validator(mode="after")
    def check_update(self) -> AdminUpdateUserRequest:
        if not self.model_fields_set or any(
            getattr(self, field) is None for field in self.model_fields_set
        ):
            raise ValueError("Provide a role or a disabled flag.")
        return self


class AdminDeleteResponse(BaseModel):
    deleted: Literal[True] = True
