from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import SystemConfig
from app.money import to_cents
from app.services.audit import write_audit_log

# Design §4.9 system config defaults
DEFAULT_SYSTEM_CONFIG: dict[str, Any] = {
    "billing_timezone": "UTC",
    "default_min_fee": "0.00",
    "default_rpm_limit": None,
    "default_tpm_limit": None,
    "max_parallel_requests": 2,
    "safety_reserve_mode": "auto",  # auto | fixed
    "safety_reserve_fixed": "0.00",
    "reminder_days_before_end": [7, 1],
}

ALLOWED_CONFIG_KEYS = frozenset(DEFAULT_SYSTEM_CONFIG.keys())


def validate_config_value(key: str, value: Any) -> Any:
    if key not in ALLOWED_CONFIG_KEYS:
        raise ValueError(f"Unknown config key: {key}")

    if key == "billing_timezone":
        if not isinstance(value, str):
            raise ValueError("billing_timezone must be an IANA timezone string.")
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Invalid IANA timezone: {value}") from exc
        return value

    if key in ("default_min_fee", "safety_reserve_fixed"):
        amount = to_cents(value)
        if amount < 0:
            raise ValueError(f"{key} must be non-negative.")
        return f"{amount:.2f}"

    if key == "max_parallel_requests":
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ValueError("max_parallel_requests must be a positive integer.")
        return value

    if key in ("default_rpm_limit", "default_tpm_limit"):
        if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 1):
            raise ValueError(f"{key} must be a positive integer or null.")
        return value

    if key == "safety_reserve_mode":
        if value not in ("auto", "fixed"):
            raise ValueError("safety_reserve_mode must be 'auto' or 'fixed'.")
        return value

    if key == "reminder_days_before_end":
        if (
            not isinstance(value, list)
            or not all(isinstance(x, int) and not isinstance(x, bool) and x >= 1 for x in value)
        ):
            raise ValueError("reminder_days_before_end must be a list of positive integers.")
        return sorted(set(value), reverse=True)

    return value


async def get_all_config(session: AsyncSession) -> dict[str, Any]:
    rows = (await session.execute(select(SystemConfig))).scalars().all()
    merged = dict(DEFAULT_SYSTEM_CONFIG)
    for row in rows:
        merged[row.key] = row.value_json
    return merged


async def get_config_value(session: AsyncSession, key: str) -> Any:
    if key not in ALLOWED_CONFIG_KEYS:
        raise ValueError(f"Unknown config key: {key}")
    row = await session.get(SystemConfig, key)
    if row is None:
        return DEFAULT_SYSTEM_CONFIG[key]
    return row.value_json


async def set_config_value(
    session: AsyncSession,
    *,
    key: str,
    value: Any,
    actor: str,
) -> SystemConfig:
    validated = validate_config_value(key, value)
    now = datetime.now(UTC)
    stmt = (
        insert(SystemConfig)
        .values(key=key, value_json=validated, updated_by=actor, updated_at=now)
        .on_conflict_do_update(
            index_elements=[SystemConfig.key],
            set_={"value_json": validated, "updated_by": actor, "updated_at": now},
        )
        .returning(SystemConfig)
    )
    row = (await session.execute(stmt)).scalar_one()
    await write_audit_log(
        session,
        actor=actor,
        action="system_config.update",
        ref_type="system_config",
        ref_id=key,
        detail={"key": key, "value": validated},
    )
    return row


def get_effective_min_fee(user_min_fee: Decimal | None, config: dict[str, Any]) -> Decimal:
    if user_min_fee is not None:
        return to_cents(user_min_fee)
    return to_cents(config.get("default_min_fee", "0.00"))
