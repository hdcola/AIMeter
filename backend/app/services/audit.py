from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AuditLog


async def write_audit_log(
    session: AsyncSession,
    *,
    actor: str,
    action: str,
    target_user: str | None = None,
    ref_type: str | None = None,
    ref_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> AuditLog:
    entry = AuditLog(
        actor=actor,
        action=action,
        target_user=target_user,
        ref_type=ref_type,
        ref_id=ref_id,
        detail_json=detail or {},
    )
    session.add(entry)
    await session.flush()
    return entry
