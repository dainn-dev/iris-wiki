"""Pydantic request/response models for the backup/restore REST API.

Kept out of :mod:`openkb.api_models` (already 635 lines) so neither module
nears the per-file line gate (``tests/test_file_size.py``). Mirrors the shapes
in the backup/restore API contract exactly.
"""

from __future__ import annotations

from pydantic import BaseModel, Field, SecretStr


class BackupErrorResponse(BaseModel):
    """The JSON body of every error response from the backup/restore API."""

    detail: str
    code: str


class BackupPlanKbItem(BaseModel):
    name: str
    path: str
    has_secrets: bool
    issue: str | None = None


class BackupPlanResponse(BaseModel):
    scope: str  # "kb" | "all"
    kbs: list[BackupPlanKbItem]
    global_has_secrets: bool
    needs_passphrase: bool


class BackupCreateRequest(BaseModel):
    kb: str | None = None
    include_secrets: bool = True
    passphrase: SecretStr | None = None
    allow_partial: bool = False


class BackupSkippedItem(BaseModel):
    name: str | None = None
    path: str
    reason: str


class BackupCreateResponse(BaseModel):
    ticket: str
    filename: str
    size: int
    kind: str  # "kb" | "bundle"
    includes_secrets: bool
    kbs: list[str]
    skipped: list[BackupSkippedItem]
    expires_in: int


class RestoreUploadKbItem(BaseModel):
    name: str
    source_path: str
    includes_secrets: bool
    conflict: str | None = None


class RestoreUploadGlobalInfo(BaseModel):
    settings_keys: list[str]
    has_env: bool
    has_users: bool
    skills: list[str]


class RestoreUploadResponse(BaseModel):
    upload_id: str
    filename: str
    size: int
    kind: str  # "kb" | "bundle"
    created_at: str
    openkb_version: str
    source_platform: str
    includes_secrets: bool
    kbs: list[RestoreUploadKbItem]
    global_: RestoreUploadGlobalInfo | None = Field(default=None, alias="global")
    skipped: list[BackupSkippedItem]
    expires_in: int

    model_config = {"populate_by_name": True}


class RestoreApplyRequest(BaseModel):
    upload_id: str
    passphrase: SecretStr | None = None
    skip_secrets: bool = False
    name: str | None = None
    skip_existing: bool = False
    overwrite_global: bool = False


class RestoredKbItem(BaseModel):
    name: str
    path: str
    includes_secrets: bool
    warnings: list[str]


class RestoreSkippedItem(BaseModel):
    name: str
    reason: str


class RestoreGlobalChanges(BaseModel):
    users_applied: bool
    settings_applied: list[str]
    settings_kept: list[str]
    env_keys_applied: list[str]
    env_keys_kept: list[str]
    skills_applied: list[str]
    skills_kept: list[str]


class RestoreApplyResponse(BaseModel):
    kind: str  # "kb" | "bundle"
    restored: list[RestoredKbItem]
    skipped: list[RestoreSkippedItem]
    global_: RestoreGlobalChanges | None = Field(default=None, alias="global")
    warnings: list[str]

    model_config = {"populate_by_name": True}


class RestoreUploadDeleteResponse(BaseModel):
    deleted: bool
