from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select, func, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.settings import settings
from backend.app.models import ActivityLog, Task, WorkerClaim
from backend.app.models.common import generate_id, utc_now
from backend.app.models.enums import (
    TaskStatus,
    ActivityLevel,
)
from backend.app.services.queue_service import (
    list_eligible_tasks,
)


class ClaimError(RuntimeError):
    pass


@dataclass(frozen=True)
class TaskAssignment:
    project_id: str
    task_id: str
    agent_id: str
    attempt_number: int
    title: str
    worker_id: str
    claim_id: str = field(repr=False)
    workspace_path: Path | None = field(default=None, repr=False)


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
    """Reserve a task for an existing caller without scheduler worker ownership."""
    result = await _claim_next_task(session)
    return result[0] if result is not None else None


async def claim_next_task_for_worker(
    session: AsyncSession,
    worker_id: str,
) -> TaskAssignment | None:
    if not isinstance(worker_id, str) or not 1 <= len(worker_id.strip()) <= 100:
        raise ClaimError("Worker ID must contain 1–100 characters")

    result = await _claim_next_task(session, worker_id=worker_id.strip())
    return result[1] if result is not None else None


async def _claim_next_task(
    session: AsyncSession,
    *,
    worker_id: str | None = None,
) -> tuple[Task, TaskAssignment | None] | None:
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
        if worker_id is None and await session.scalar(
            select(WorkerClaim.id).where(WorkerClaim.task_id == task.id).limit(1)
        ) is not None:
            raise ClaimError("A scheduler-owned task must be claimed by a worker")

        now = utc_now()
        task.status = TaskStatus.RUNNING
        task.attempt_count += 1
        task.started_at = now
        task.completed_at = None
        task.error_message = None
        task.blocked_reason = None

        details: dict[str, int | str] = {
            "attempt": task.attempt_count,
            "concurrency_limit": settings.codex_max_concurrent_agents,
        }
        assignment = None
        if worker_id is not None:
            if task.assigned_agent_id is None:
                raise ClaimError("Claimed task has no assigned agent")
            assignment = TaskAssignment(
                project_id=task.project_id,
                task_id=task.id,
                agent_id=task.assigned_agent_id,
                attempt_number=task.attempt_count,
                title=task.title,
                worker_id=worker_id,
                claim_id=generate_id(),
            )
            session.add(WorkerClaim(
                id=assignment.claim_id,
                project_id=assignment.project_id,
                task_id=assignment.task_id,
                agent_id=assignment.agent_id,
                attempt_number=assignment.attempt_number,
                worker_id=assignment.worker_id,
                claimed_at=now,
            ))
            details["worker_id"] = assignment.worker_id

        session.add(
            ActivityLog(
                project_id=task.project_id,
                task_id=task.id,
                agent_id=task.assigned_agent_id,
                level=ActivityLevel.INFO,
                event_type="task.claimed",
                source="claim_service",
                message="Task reserved by scheduler",
                details=details,
            )
        )

        await session.flush()
        await session.commit()

        return task, assignment

    except BaseException:
        await session.rollback()
        raise
