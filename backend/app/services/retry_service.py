from datetime import datetime, timezone

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.settings import settings
from backend.app.core.retry_policy import (
    FailureCategory,
    RetryDecision,
    evaluate_retry,
)
from backend.app.models import (
    Task,
    TaskRun,
    Project,
    Agent,
    ActivityLog,
)
from backend.app.models.common import utc_now
from backend.app.models.enums import (
    TaskStatus,
    TaskRunStatus,
    ProjectStatus,
    ActivityLevel,
)


class RetryError(RuntimeError):
    pass


def normalize_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)

    return value.astimezone(timezone.utc)


async def begin_retry_transaction(
    session: AsyncSession,
):
    if session.in_transaction():
        raise RetryError(
            "Retry operations require a fresh session"
        )

    if session.get_bind().dialect.name != "sqlite":
        raise RetryError(
            "Current retry service requires SQLite"
        )

    await session.execute(text("BEGIN IMMEDIATE"))


async def schedule_retry(
    session: AsyncSession,
    project_id: str,
    run_id: str,
    failure_category: FailureCategory,
    execution_stopped: bool,
) -> RetryDecision:
    failure_category = FailureCategory(
        failure_category
    )

    if execution_stopped is not True:
        raise RetryError(
            "Previous execution must be confirmed stopped"
        )

    try:
        await begin_retry_transaction(session)

        run = await session.get(TaskRun, run_id)

        if run is None or run.project_id != project_id:
            raise RetryError(
                "Execution record does not exist"
            )

        task = await session.get(Task, run.task_id)

        if task is None:
            raise RetryError("Task does not exist")

        if task.status != TaskStatus.FAILED:
            raise RetryError("Task is not failed")

        if run.attempt_number != task.attempt_count:
            raise RetryError(
                "Execution attempt is no longer current"
            )

        if run.agent_id != task.assigned_agent_id:
            raise RetryError(
                "Task assignment has changed"
            )

        if run.status not in {
            TaskRunStatus.FAILED,
            TaskRunStatus.TIMED_OUT,
            TaskRunStatus.INTERRUPTED,
        }:
            raise RetryError(
                "Execution outcome is not eligible"
            )

        if not run.execution_stopped:
            raise RetryError(
                "Execution termination is not recorded"
            )

        if run.retry_evaluated_at is not None:
            raise RetryError(
                "Retry has already been evaluated"
            )

        if task.next_retry_at is not None:
            raise RetryError(
                "Task already has a scheduled retry"
            )

        decision = evaluate_retry(
            status=task.status,
            attempt_count=task.attempt_count,
            max_retries=task.max_retries,
            failure_category=failure_category,
            execution_stopped=execution_stopped,
            finished_at=run.finished_at,
        )

        run.failure_category = failure_category.value
        run.retry_evaluated_at = utc_now()

        task.next_retry_at = decision.retry_at

        session.add(
            ActivityLog(
                project_id=project_id,
                task_id=task.id,
                agent_id=run.agent_id,
                level=(
                    ActivityLevel.INFO
                    if decision.should_retry
                    else ActivityLevel.WARNING
                ),
                event_type=(
                    "retry.scheduled"
                    if decision.should_retry
                    else "retry.rejected"
                ),
                source="retry_service",
                message=decision.reason,
                details={
                    "run_id": run.id,
                    "attempt": run.attempt_number,
                    "failure_category": (
                        failure_category.value
                    ),
                    "delay_seconds": (
                        decision.delay_seconds
                    ),
                    "retry_at": (
                        decision.retry_at.isoformat()
                        if decision.retry_at
                        else None
                    ),
                },
            )
        )

        await session.flush()
        await session.commit()

        return decision

    except BaseException:
        await session.rollback()
        raise


async def release_due_retries(
    session: AsyncSession,
    now: datetime | None = None,
    limit: int = 100,
) -> list[str]:
    if not settings.automatic_execution_enabled:
        return []

    if limit < 1 or limit > 1000:
        raise RetryError(
            "Limit must be between 1 and 1000"
        )

    now = normalize_utc(now or utc_now())

    try:
        await begin_retry_transaction(session)

        statement = (
            select(Task, TaskRun)
            .join(
                TaskRun,
                (TaskRun.task_id == Task.id)
                & (TaskRun.project_id == Task.project_id)
                & (
                    TaskRun.attempt_number
                    == Task.attempt_count
                )
                & (
                    TaskRun.agent_id
                    == Task.assigned_agent_id
                ),
            )
            .join(
                Project,
                Project.id == Task.project_id,
            )
            .join(
                Agent,
                (Agent.id == Task.assigned_agent_id)
                & (Agent.project_id == Task.project_id),
            )
            .where(
                Task.status == TaskStatus.FAILED,
                Task.next_retry_at.is_not(None),
                Task.next_retry_at <= now,
                Task.attempt_count < Task.max_retries + 1,
                Project.status == ProjectStatus.ACTIVE,
                Agent.enabled.is_(True),
                TaskRun.execution_stopped.is_(True),
                TaskRun.retry_evaluated_at.is_not(None),
                TaskRun.failure_category.in_(
                    [
                        FailureCategory.TRANSIENT.value,
                        FailureCategory.TIMEOUT.value,
                        FailureCategory.INTERRUPTED.value,
                    ]
                ),
                TaskRun.status.in_(
                    [
                        TaskRunStatus.FAILED,
                        TaskRunStatus.TIMED_OUT,
                        TaskRunStatus.INTERRUPTED,
                    ]
                ),
            )
            .order_by(
                Task.next_retry_at,
                Task.id,
            )
            .limit(limit)
        )

        result = await session.execute(statement)
        released = []

        for task, run in result.all():
            task.status = TaskStatus.QUEUED
            task.next_retry_at = None
            task.started_at = None
            task.completed_at = None
            task.error_message = None
            task.blocked_reason = None
            task.result = None

            released.append(task.id)

            session.add(
                ActivityLog(
                    project_id=task.project_id,
                    task_id=task.id,
                    agent_id=task.assigned_agent_id,
                    level=ActivityLevel.INFO,
                    event_type="retry.requeued",
                    source="retry_service",
                    message="Scheduled retry returned to queue",
                    details={
                        "previous_run_id": run.id,
                        "previous_attempt": (
                            task.attempt_count
                        ),
                        "next_attempt": (
                            task.attempt_count + 1
                        ),
                    },
                )
            )

        await session.flush()
        await session.commit()

        return released

    except BaseException:
        await session.rollback()
        raise
