from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AuditLog
from app.security.redaction import redact


async def audit(
    db: AsyncSession,
    team_id: UUID,
    actor: Any,  # None for something an API key did to itself
    action: str,
    target_type: str,
    target_id: Any = "",
    ip: str = "",
    **details: Any,
) -> None:
    """Written in the same transaction as the change it describes."""
    await db.execute(
        insert(AuditLog).values(
            id=uuid4(),
            team_id=team_id,
            actor_user_id=actor.id if actor else None,
            actor_email=actor.email if actor else "",
            action=action,
            target_type=target_type,
            target_id=str(target_id),
            details=redact(details),
            ip=ip,
        )
    )
