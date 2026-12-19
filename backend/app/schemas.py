from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field


class LoginRequest(BaseModel):
    email: str
    password: str


class PasswordSetRequest(BaseModel):
    token: str
    password: str


class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str


class UserOut(BaseModel):
    id: str
    email: str
    role: str
    status: str
    manual_hold: bool
    min_fee: str | None = None
    created_at: datetime


class LoginResponse(BaseModel):
    user: UserOut
    csrf_token: str


class CreateKeyRequest(BaseModel):
    key_alias: str | None = Field(default=None, max_length=120)
    max_parallel_requests: int | None = Field(default=None, ge=1)


class UserKeyOut(BaseModel):
    id: str
    key_alias: str | None
    key_last4: str
    max_parallel_requests: int
    created_at: datetime
    revoked_at: datetime | None = None


class CreateKeyResponse(BaseModel):
    key: str
    item: UserKeyOut
    safety_reserve: str


class CreateApiTokenRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    password: str
    expires_in_days: int = Field(default=90, ge=1, le=365)


class ApiTokenOut(BaseModel):
    id: str
    name: str
    prefix: str
    scopes: list[str]
    expires_at: datetime
    last_used_at: datetime | None = None
    last_used_ip: str | None = None
    created_at: datetime
    revoked_at: datetime | None = None


class CreateApiTokenResponse(BaseModel):
    token: str
    item: ApiTokenOut


class SessionOut(BaseModel):
    id: str
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    ip: str | None = None
    user_agent: str | None = None
    is_current: bool = False


class TopupOut(BaseModel):
    id: str
    order_id: str
    amount: str
    currency: str
    status: str
    source: str
    cycle_month: str | None = None
    created_at: datetime
    applied_at: datetime | None = None


class StatementOut(BaseModel):
    month: str
    spend_start: str
    spend_end: str | None = None
    min_fee: str
    min_fee_cycle: str
    activated_at: datetime | None = None
    wallet_start: str
    topups_total: str
    usage: str | None = None
    charge: str | None = None
    wallet_end: str | None = None
    overdraft: str | None = None
    status: str
    closed_at: datetime | None = None
    synced_at: datetime | None = None
    last_max_budget: str | None = None
    last_sync_run_id: str | None = None


class NotificationOut(BaseModel):
    id: str
    type: str
    channel: str
    cycle_month: str
    variant: str
    payload: dict[str, Any]
    created_at: datetime
    read_at: datetime | None = None


class AdminCreateUserRequest(BaseModel):
    email: str
    role: Literal["user", "admin"] = "user"
    min_fee: Decimal | None = Field(default=None, ge=0)


class AdminCreateUserResponse(BaseModel):
    user: UserOut
    invite_token: str
    cycle_month: str


class AdminMinFeeRequest(BaseModel):
    min_fee: Decimal | None = Field(default=None, ge=0)


class AdminTopupRequest(BaseModel):
    order_id: str = Field(min_length=1, max_length=128)
    amount: Decimal = Field(gt=0)
    admin_password: str


class AdminResetLinkResponse(BaseModel):
    reset_token: str
    expires_in_hours: int


class AdminConfigUpdateRequest(BaseModel):
    value: Any


class AlertOut(BaseModel):
    id: str
    type: str
    user_id: str | None = None
    dedupe_key: str
    detail: dict[str, Any]
    status: str
    created_at: datetime
    resolved_at: datetime | None = None
    resolved_by: str | None = None
