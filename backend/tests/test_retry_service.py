import asyncio

from datetime import timedelta

import pytest

from sqlalchemy import select

from backend.app.core.settings import settings
from backend.app.core.retry_policy import FailureCategory
from backend.app.models import (
    Task,
    TaskRun,
    Project,
    ActivityLog,
)
from backend.app.models.enums import (
    TaskStatus,
    ProjectStatus,
)
from backend.app.services.result_service import (
    finalize_execution,
    ExecutionOutcome,
)
from backend.app.services.retry_service import (
    schedule_retry,
    release_due_retries,
    normalize_utc,
    RetryError,
)
from backend.app.services.claim_service import (
    claim_next_task,
)
from backend.tests.test_task_service import sessions
from backend.tests.test_execution_service import (
    enable_execution,
)
from backend.tests.test_result_service import (
    prepare_running_execution,
)


async def prepare_failed_execution(sessions):
    (
        project_id,
        agent_id,
        task_id,
        run_id,
        session_id,
    ) = await prepare_running_execution(sessions)

    async with sessions() as session:
        await finalize_execution(
            session,
            project_id,
            run_id,
            ExecutionOutcome.FAILURE,
            reason="Temporary connection failure",
            execution_stopped=True,
        )

    return project_id, agent_id, task_id, run_id


async def schedule_default(
    sessions,
    project_id,
    run_id,
):
    async with sessions() as session:
        return await schedule_retry(
            session,
            project_id,
            run_id,
            FailureCategory.TRANSIENT,
            execution_stopped=True,
        )


@pytest.mark.asyncio
async def test_retry_persistence(
    sessions, enable_execution
):
    project_id, _, task_id, run_id = (
        await prepare_failed_execution(sessions)
    )

    decision = await schedule_default(
        sessions, project_id, run_id
    )

    assert decision.should_retry

    async with sessions() as session:
        task = await session.get(Task, task_id)
        run = await session.get(TaskRun, run_id)

        assert task.status == TaskStatus.FAILED
        assert normalize_utc(
            task.next_retry_at
        ) == decision.retry_at

        assert run.execution_stopped
        assert run.failure_category == "transient"
        assert run.retry_evaluated_at is not None


@pytest.mark.asyncio
async def test_retry_not_due(
    sessions, enable_execution
):
    project_id, _, task_id, run_id = (
        await prepare_failed_execution(sessions)
    )

    decision = await schedule_default(
        sessions, project_id, run_id
    )

    async with sessions() as session:
        released = await release_due_retries(
            session,
            now=decision.retry_at - timedelta(seconds=1),
        )

        assert released == []

    async with sessions() as session:
        task = await session.get(Task, task_id)
        assert task.status == TaskStatus.FAILED


@pytest.mark.asyncio
async def test_retry_released_when_due(
    sessions, enable_execution
):
    project_id, _, task_id, run_id = (
        await prepare_failed_execution(sessions)
    )

    decision = await schedule_default(
        sessions, project_id, run_id
    )

    async with sessions() as session:
        released = await release_due_retries(
            session,
            now=decision.retry_at,
        )

        assert released == [task_id]

    async with sessions() as session:
        task = await session.get(Task, task_id)

        assert task.status == TaskStatus.QUEUED
        assert task.next_retry_at is None
        assert task.attempt_count == 1

    async with sessions() as session:
        claimed = await claim_next_task(session)

        assert claimed.id == task_id
        assert claimed.attempt_count == 2
        assert claimed.status == TaskStatus.RUNNING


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
async def test_non_retryable_failure(
    sessions, enable_execution, category
):
    project_id, _, task_id, run_id = (
        await prepare_failed_execution(sessions)
    )

    async with sessions() as session:
        decision = await schedule_retry(
            session,
            project_id,
            run_id,
            category,
            execution_stopped=True,
        )

        assert not decision.should_retry

    async with sessions() as session:
        task = await session.get(Task, task_id)

        assert task.status == TaskStatus.FAILED
        assert task.next_retry_at is None


@pytest.mark.asyncio
async def test_unconfirmed_termination(
    sessions, enable_execution
):
    project_id, _, task_id, run_id = (
        await prepare_failed_execution(sessions)
    )

    async with sessions() as session:
        with pytest.raises(
            RetryError,
            match="confirmed stopped",
        ):
            await schedule_retry(
                session,
                project_id,
                run_id,
                FailureCategory.TRANSIENT,
                execution_stopped=False,
            )

    async with sessions() as session:
        task = await session.get(Task, task_id)
        run = await session.get(TaskRun, run_id)

        assert task.next_retry_at is None
        assert run.execution_stopped is True
        assert run.retry_evaluated_at is None


@pytest.mark.asyncio
async def test_duplicate_retry_evaluation(
    sessions, enable_execution
):
    project_id, _, _, run_id = (
        await prepare_failed_execution(sessions)
    )

    await schedule_default(
        sessions, project_id, run_id
    )

    with pytest.raises(
        RetryError,
        match="already been evaluated",
    ):
        await schedule_default(
            sessions, project_id, run_id
        )


@pytest.mark.asyncio
async def test_retry_limit(
    sessions, enable_execution
):
    project_id, _, task_id, run_id = (
        await prepare_failed_execution(sessions)
    )

    async with sessions() as session:
        task = await session.get(Task, task_id)
        task.max_retries = 0
        await session.commit()

    decision = await schedule_default(
        sessions, project_id, run_id
    )

    assert not decision.should_retry
    assert decision.reason == "Retry limit reached"


@pytest.mark.asyncio
async def test_automatic_execution_disabled(
    sessions, enable_execution, monkeypatch
):
    project_id, _, task_id, run_id = (
        await prepare_failed_execution(sessions)
    )

    decision = await schedule_default(
        sessions, project_id, run_id
    )

    monkeypatch.setattr(
        settings,
        "automatic_execution_enabled",
        False,
    )

    async with sessions() as session:
        released = await release_due_retries(
            session,
            now=decision.retry_at,
        )

        assert released == []

    async with sessions() as session:
        task = await session.get(Task, task_id)
        assert task.status == TaskStatus.FAILED


@pytest.mark.asyncio
async def test_paused_project(
    sessions, enable_execution
):
    project_id, _, task_id, run_id = (
        await prepare_failed_execution(sessions)
    )

    decision = await schedule_default(
        sessions, project_id, run_id
    )

    async with sessions() as session:
        project = await session.get(
            Project, project_id
        )

        project.status = ProjectStatus.PAUSED
        await session.commit()

    async with sessions() as session:
        released = await release_due_retries(
            session,
            now=decision.retry_at,
        )

        assert released == []


@pytest.mark.asyncio
async def test_concurrent_retry_release(
    sessions, enable_execution
):
    project_id, _, task_id, run_id = (
        await prepare_failed_execution(sessions)
    )

    decision = await schedule_default(
        sessions, project_id, run_id
    )

    async def release():
        async with sessions() as session:
            return await release_due_retries(
                session,
                now=decision.retry_at,
            )

    results = await asyncio.gather(
        release(),
        release(),
    )

    assert sum(
        len(result) for result in results
    ) == 1

    assert any(
        result == [task_id]
        for result in results
    )


@pytest.mark.asyncio
async def test_retry_activity_logging(
    sessions, enable_execution
):
    project_id, _, task_id, run_id = (
        await prepare_failed_execution(sessions)
    )

    decision = await schedule_default(
        sessions, project_id, run_id
    )

    async with sessions() as session:
        await release_due_retries(
            session,
            now=decision.retry_at,
        )

    async with sessions() as session:
        events = await session.scalars(
            select(ActivityLog.event_type).where(
                ActivityLog.task_id == task_id
            )
        )

        event_types = list(events.all())

        assert event_types.count(
            "retry.scheduled"
        ) == 1

        assert event_types.count(
            "retry.requeued"
        ) == 1
