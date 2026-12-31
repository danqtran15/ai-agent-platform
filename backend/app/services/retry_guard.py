from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.retry_policy import (
    RETRYABLE_FAILURES,
)
from backend.app.models import Task, TaskRun
from backend.app.models.common import utc_now
from backend.app.models.enums import (
    TaskRunStatus,
)
from backend.app.services.retry_service import (
    normalize_utc,
)


class RetryGuardError(ValueError):
    pass


async def validate_previous_execution(
    session: AsyncSession,
    task: Task,
) -> TaskRun | None:
    if task.attempt_count == 0:
        return None

    active_run = await session.scalar(
        select(TaskRun.id)
        .where(
            TaskRun.project_id == task.project_id,
            TaskRun.task_id == task.id,
            TaskRun.status == TaskRunStatus.RUNNING,
        )
        .limit(1)
    )

    if active_run is not None:
        raise RetryGuardError(
            "Previous execution is still active"
        )

    run = await session.scalar(
        select(TaskRun).where(
            TaskRun.project_id == task.project_id,
            TaskRun.task_id == task.id,
            TaskRun.attempt_number == task.attempt_count,
        )
    )

    if run is None:
        raise RetryGuardError(
            "Previous execution record is missing; "
            "investigation required"
        )

    if not run.execution_stopped:
        raise RetryGuardError(
            "Previous execution termination "
            "has not been confirmed"
        )

    return run


async def validate_manual_retry(
    session: AsyncSession,
    task: Task,
) -> None:
    if task.attempt_count >= task.max_retries + 1:
        raise RetryGuardError("Retry limit reached")

    run = await validate_previous_execution(
        session,
        task,
    )

    if run is None:
        return

    if run.status in {
        TaskRunStatus.FAILED,
        TaskRunStatus.TIMED_OUT,
        TaskRunStatus.INTERRUPTED,
    }:
        if run.retry_evaluated_at is None:
            raise RetryGuardError(
                "Previous failure has not been evaluated"
            )

        allowed_categories = {
            category.value
            for category in RETRYABLE_FAILURES
        }

        if run.failure_category not in allowed_categories:
            raise RetryGuardError(
                "Previous failure requires investigation"
            )

        if task.next_retry_at is None:
            raise RetryGuardError(
                "No authorized retry is scheduled"
            )

    if task.next_retry_at is not None:
        retry_at = normalize_utc(task.next_retry_at)

        if retry_at > utc_now():
            raise RetryGuardError(
                "Retry waiting period has not expired"
            )
