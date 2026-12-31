from sqlalchemy import select, func, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.settings import settings
from backend.app.models import Task, ActivityLog
from backend.app.models.common import utc_now
from backend.app.models.enums import (
    TaskStatus,
    ActivityLevel,
)
from backend.app.services.queue_service import (
    list_eligible_tasks,
)


class ClaimError(RuntimeError):
    pass


async def count_running_tasks(
    session: AsyncSession,
) -> int:
    statement = (
        select(func.count())
        .select_from(Task)
        .where(Task.status == TaskStatus.RUNNING)
    )

    result = await session.scalar(statement)

    return int(result or 0)


async def claim_next_task(
    session: AsyncSession,
) -> Task | None:
    if not settings.automatic_execution_enabled:
        return None

    if session.in_transaction():
        raise ClaimError(
            "Task claiming requires a fresh session"
        )

    if session.get_bind().dialect.name != "sqlite":
        raise ClaimError(
            "Current claim service requires SQLite"
        )

    try:
        # Serialize competing SQLite writers.
        await session.execute(
            text("BEGIN IMMEDIATE")
        )

        running_count = await count_running_tasks(
            session
        )

        if running_count >= (
            settings.codex_max_concurrent_agents
        ):
            await session.rollback()
            return None

        eligible = await list_eligible_tasks(
            session,
            limit=1,
        )

        if not eligible:
            await session.rollback()
            return None

        task = eligible[0]

        task.status = TaskStatus.RUNNING
        task.attempt_count += 1
        task.started_at = utc_now()
        task.completed_at = None
        task.error_message = None
        task.blocked_reason = None

        session.add(
            ActivityLog(
                project_id=task.project_id,
                task_id=task.id,
                agent_id=task.assigned_agent_id,
                level=ActivityLevel.INFO,
                event_type="task.claimed",
                source="claim_service",
                message="Task reserved by scheduler",
                details={
                    "attempt": task.attempt_count,
                    "concurrency_limit": (
                        settings.codex_max_concurrent_agents
                    ),
                },
            )
        )

        await session.flush()
        await session.commit()

        return task

    except BaseException:
        await session.rollback()
        raise
