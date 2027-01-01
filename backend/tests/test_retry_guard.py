from datetime import timedelta

import pytest

from backend.app.models import Task, TaskRun
from backend.app.models.common import utc_now
from backend.app.models.enums import TaskStatus
from backend.app.core.retry_policy import FailureCategory
from backend.app.services.task_service import (
    transition_task,
    assign_task,
    TaskError,
)
from backend.app.services.retry_guard import (
    validate_previous_execution,
    RetryGuardError,
)
from backend.app.services.retry_service import (
    schedule_retry,
)
from backend.app.services.recovery_service import (
    recover_interrupted_task,
)

from backend.tests.test_task_service import sessions
from backend.tests.test_execution_service import (
    enable_execution,
    prepare_claimed_task,
)
from backend.tests.test_result_service import (
    prepare_running_execution,
)
from backend.tests.test_retry_service import (
    prepare_failed_execution,
    schedule_default,
)


@pytest.mark.asyncio
async def test_manual_retry_requires_stopped_execution(
    sessions, enable_execution
):
    project_id, _, task_id, run_id = (
        await prepare_failed_execution(sessions)
    )

    # Simulate a legacy execution without recorded
    # termination confirmation.
    async with sessions() as session:
        run = await session.get(TaskRun, run_id)
        run.execution_stopped = False
        await session.commit()

    async with sessions() as session:
        with pytest.raises(
            TaskError,
            match="termination has not been confirmed",
        ):
            await transition_task(
                session,
                project_id,
                task_id,
                TaskStatus.QUEUED,
            )


@pytest.mark.asyncio
async def test_guard_rejects_active_execution(
    sessions, enable_execution
):
    _, _, task_id, _, _ = (
        await prepare_running_execution(sessions)
    )

    async with sessions() as session:
        task = await session.get(Task, task_id)

        with pytest.raises(
            RetryGuardError,
            match="still active",
        ):
            await validate_previous_execution(
                session,
                task,
            )


@pytest.mark.asyncio
async def test_manual_retry_missing_execution_record(
    sessions, enable_execution
):
    project_id, _, task_id = (
        await prepare_claimed_task(sessions)
    )

    async with sessions() as session:
        await recover_interrupted_task(
            session,
            project_id,
            task_id,
            expected_attempt=1,
            execution_stopped=True,
            reason="Scheduler stopped before execution",
        )

    async with sessions() as session:
        with pytest.raises(
            TaskError,
            match="execution record is missing",
        ):
            await transition_task(
                session,
                project_id,
                task_id,
                TaskStatus.QUEUED,
            )


@pytest.mark.asyncio
async def test_manual_retry_waiting_period(
    sessions, enable_execution
):
    project_id, _, task_id, run_id = (
        await prepare_failed_execution(sessions)
    )

    await schedule_default(
        sessions,
        project_id,
        run_id,
    )

    async with sessions() as session:
        task = await session.get(Task, task_id)
        task.next_retry_at = (
            utc_now() + timedelta(hours=1)
        )
        await session.commit()

    async with sessions() as session:
        with pytest.raises(
            TaskError,
            match="waiting period has not expired",
        ):
            await transition_task(
                session,
                project_id,
                task_id,
                TaskStatus.QUEUED,
            )


@pytest.mark.asyncio
async def test_manual_retry_after_waiting_period(
    sessions, enable_execution
):
    project_id, _, task_id, run_id = (
        await prepare_failed_execution(sessions)
    )

    await schedule_default(
        sessions,
        project_id,
        run_id,
    )

    async with sessions() as session:
        task = await session.get(Task, task_id)
        task.next_retry_at = (
            utc_now() - timedelta(seconds=1)
        )
        await session.commit()

    async with sessions() as session:
        task = await transition_task(
            session,
            project_id,
            task_id,
            TaskStatus.QUEUED,
        )

        assert task.status == TaskStatus.QUEUED
        assert task.next_retry_at is None
        assert task.attempt_count == 1

        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "category",
    [
        FailureCategory.SECURITY,
        FailureCategory.PERMISSION,
        FailureCategory.PERMANENT,
        FailureCategory.UNKNOWN,
    ],
)
async def test_manual_retry_rejects_unsafe_failure(
    sessions, enable_execution, category
):
    project_id, _, task_id, run_id = (
        await prepare_failed_execution(sessions)
    )

    async with sessions() as session:
        await schedule_retry(
            session,
            project_id,
            run_id,
            category,
            execution_stopped=True,
        )

    async with sessions() as session:
        with pytest.raises(
            TaskError,
            match="requires investigation",
        ):
            await transition_task(
                session,
                project_id,
                task_id,
                TaskStatus.QUEUED,
            )


@pytest.mark.asyncio
async def test_reassignment_requires_termination(
    sessions, enable_execution
):
    project_id, agent_id, task_id, run_id = (
        await prepare_failed_execution(sessions)
    )

    # Simulate a legacy execution without recorded
    # termination confirmation.
    async with sessions() as session:
        run = await session.get(TaskRun, run_id)
        run.execution_stopped = False
        await session.commit()

    async with sessions() as session:
        with pytest.raises(
            TaskError,
            match="termination has not been confirmed",
        ):
            await assign_task(
                session,
                project_id,
                task_id,
                agent_id,
            )


@pytest.mark.asyncio
async def test_reassignment_rejects_scheduled_retry(
    sessions, enable_execution
):
    project_id, agent_id, task_id, run_id = (
        await prepare_failed_execution(sessions)
    )

    await schedule_default(
        sessions,
        project_id,
        run_id,
    )

    async with sessions() as session:
        with pytest.raises(
            TaskError,
            match="scheduled retry",
        ):
            await assign_task(
                session,
                project_id,
                task_id,
                agent_id,
            )


@pytest.mark.asyncio
async def test_cancellation_clears_retry_timestamp(
    sessions, enable_execution
):
    project_id, _, task_id, run_id = (
        await prepare_failed_execution(sessions)
    )

    await schedule_default(
        sessions,
        project_id,
        run_id,
    )

    async with sessions() as session:
        task = await transition_task(
            session,
            project_id,
            task_id,
            TaskStatus.CANCELLED,
        )

        assert task.next_retry_at is None

        await session.commit()

    async with sessions() as session:
        run = await session.get(TaskRun, run_id)

        assert run.execution_stopped
        assert run.retry_evaluated_at is not None


@pytest.mark.asyncio
async def test_retry_requires_persisted_termination(
    sessions, enable_execution
):
    from backend.app.services.retry_service import (
        RetryError,
    )

    project_id, _, task_id, run_id = (
        await prepare_failed_execution(sessions)
    )

    async with sessions() as session:
        run = await session.get(TaskRun, run_id)
        run.execution_stopped = False
        await session.commit()

    async with sessions() as session:
        with pytest.raises(
            RetryError,
            match="termination is not recorded",
        ):
            await schedule_retry(
                session,
                project_id,
                run_id,
                FailureCategory.TRANSIENT,
                execution_stopped=True,
            )

    async with sessions() as session:
        task = await session.get(Task, task_id)
        run = await session.get(TaskRun, run_id)

        assert task.status == TaskStatus.FAILED
        assert task.next_retry_at is None
        assert run.execution_stopped is False
        assert run.retry_evaluated_at is None


@pytest.mark.asyncio
async def test_manual_retry_requires_failure_evaluation(
    sessions, enable_execution
):
    project_id, _, task_id, run_id = (
        await prepare_failed_execution(sessions)
    )

    async with sessions() as session:
        run = await session.get(TaskRun, run_id)

        assert run.execution_stopped is True
        assert run.retry_evaluated_at is None

    async with sessions() as session:
        with pytest.raises(
            TaskError,
            match="failure has not been evaluated",
        ):
            await transition_task(
                session,
                project_id,
                task_id,
                TaskStatus.QUEUED,
            )

    async with sessions() as session:
        task = await session.get(Task, task_id)

        assert task.status == TaskStatus.FAILED
        assert task.next_retry_at is None
