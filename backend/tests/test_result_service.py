import asyncio

import pytest

from sqlalchemy import select

from backend.app.models import (
    Task,
    TaskRun,
    AgentSession,
    ActivityLog,
)
from backend.app.models.enums import (
    TaskStatus,
    TaskRunStatus,
    SessionStatus,
)
from backend.app.services.execution_service import (
    register_agent_session,
    create_task_run,
    ExecutionError,
)
from backend.app.services.result_service import (
    finalize_execution,
    ExecutionOutcome,
)
from backend.app.services.queue_service import (
    list_eligible_tasks,
)
from backend.tests.test_task_service import (
    sessions,
    setup_project,
)
from backend.tests.test_queue_service import (
    create_queued_task,
)
from backend.tests.test_execution_service import (
    enable_execution,
    prepare_claimed_task,
)


async def prepare_running_execution(sessions):
    project_id, agent_id, task_id = (
        await prepare_claimed_task(sessions)
    )

    async with sessions() as session:
        agent_session = await register_agent_session(
            session,
            project_id,
            agent_id,
            "result-test-thread",
        )

        run = await create_task_run(
            session,
            project_id,
            task_id,
            agent_session.id,
            "Build and test the API.",
        )

        run_id = run.id
        session_id = agent_session.id

        await session.commit()

    return (
        project_id,
        agent_id,
        task_id,
        run_id,
        session_id,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome,expected_run,expected_task,expected_session",
    [
        (
            ExecutionOutcome.SUCCESS,
            TaskRunStatus.COMPLETED,
            TaskStatus.REVIEW,
            SessionStatus.IDLE,
        ),
        (
            ExecutionOutcome.FAILURE,
            TaskRunStatus.FAILED,
            TaskStatus.FAILED,
            SessionStatus.FAILED,
        ),
        (
            ExecutionOutcome.TIMEOUT,
            TaskRunStatus.TIMED_OUT,
            TaskStatus.FAILED,
            SessionStatus.FAILED,
        ),
        (
            ExecutionOutcome.CANCELLED,
            TaskRunStatus.INTERRUPTED,
            TaskStatus.CANCELLED,
            SessionStatus.FAILED,
        ),
        (
            ExecutionOutcome.INTERRUPTED,
            TaskRunStatus.INTERRUPTED,
            TaskStatus.FAILED,
            SessionStatus.FAILED,
        ),
        (
            ExecutionOutcome.BLOCKED,
            TaskRunStatus.COMPLETED,
            TaskStatus.BLOCKED,
            SessionStatus.IDLE,
        ),
    ],
)
async def test_execution_outcomes(
    sessions,
    enable_execution,
    outcome,
    expected_run,
    expected_task,
    expected_session,
):
    (
        project_id,
        agent_id,
        task_id,
        run_id,
        session_id,
    ) = await prepare_running_execution(sessions)

    async with sessions() as session:
        result = await finalize_execution(
            session,
            project_id,
            run_id,
            outcome,
            response="Agent response",
            reason=(
                None
                if outcome == ExecutionOutcome.SUCCESS
                else "Test outcome reason"
            ),
            codex_turn_id="test-turn-001",
            execution_stopped=True,
        )

        assert result.status == expected_run
        assert result.finished_at is not None

    async with sessions() as session:
        task = await session.get(Task, task_id)
        run = await session.get(TaskRun, run_id)
        agent_session = await session.get(
            AgentSession, session_id
        )

        assert task.status == expected_task
        assert run.status == expected_run
        assert agent_session.status == expected_session

        assert task.result == "Agent response"
        assert run.response == "Agent response"
        assert run.codex_turn_id == "test-turn-001"

        if expected_task == TaskStatus.FAILED:
            assert task.error_message == "Test outcome reason"
            assert run.error_message == "Test outcome reason"

        if expected_task == TaskStatus.BLOCKED:
            assert task.blocked_reason == "Test outcome reason"

        if expected_session == SessionStatus.FAILED:
            assert agent_session.closed_at is not None

        log = await session.scalar(
            select(ActivityLog).where(
                ActivityLog.task_id == task_id,
                ActivityLog.event_type == "execution.finalized",
            )
        )

        assert log is not None
        assert log.details["outcome"] == outcome.value


@pytest.mark.asyncio
async def test_duplicate_finalization(
    sessions, enable_execution
):
    project_id, _, _, run_id, _ = (
        await prepare_running_execution(sessions)
    )

    async with sessions() as session:
        await finalize_execution(
            session,
            project_id,
            run_id,
            ExecutionOutcome.SUCCESS,
            execution_stopped=True,
        )

    async with sessions() as session:
        with pytest.raises(
            ExecutionError,
            match="already been finalized",
        ):
            await finalize_execution(
                session,
                project_id,
                run_id,
                ExecutionOutcome.SUCCESS,
                execution_stopped=True,
            )


@pytest.mark.asyncio
async def test_missing_failure_reason(
    sessions, enable_execution
):
    project_id, _, task_id, run_id, _ = (
        await prepare_running_execution(sessions)
    )

    async with sessions() as session:
        with pytest.raises(ExecutionError):
            await finalize_execution(
                session,
                project_id,
                run_id,
                ExecutionOutcome.FAILURE,
                execution_stopped=True,
            )

    async with sessions() as session:
        task = await session.get(Task, task_id)
        run = await session.get(TaskRun, run_id)

        assert task.status == TaskStatus.RUNNING
        assert run.status == TaskRunStatus.RUNNING


@pytest.mark.asyncio
async def test_cross_project_finalization(
    sessions, enable_execution
):
    project_id, _, _, run_id, _ = (
        await prepare_running_execution(sessions)
    )

    other_project, _ = await setup_project(
        sessions, "Other project"
    )

    async with sessions() as session:
        with pytest.raises(ExecutionError):
            await finalize_execution(
                session,
                other_project,
                run_id,
                ExecutionOutcome.SUCCESS,
                execution_stopped=True,
            )

    async with sessions() as session:
        run = await session.get(TaskRun, run_id)
        assert run.status == TaskRunStatus.RUNNING


@pytest.mark.asyncio
async def test_agent_available_after_execution(
    sessions, enable_execution
):
    project_id, agent_id, _, run_id, _ = (
        await prepare_running_execution(sessions)
    )

    async with sessions() as session:
        next_task = await create_queued_task(
            session,
            project_id,
            agent_id,
            "Next assignment",
        )

        next_task_id = next_task.id
        await session.commit()

    async with sessions() as session:
        assert await list_eligible_tasks(session) == []

    async with sessions() as session:
        await finalize_execution(
            session,
            project_id,
            run_id,
            ExecutionOutcome.SUCCESS,
            execution_stopped=True,
        )

    async with sessions() as session:
        eligible = await list_eligible_tasks(session)

        assert len(eligible) == 1
        assert eligible[0].id == next_task_id


@pytest.mark.asyncio
async def test_concurrent_finalization(
    sessions, enable_execution
):
    project_id, _, _, run_id, _ = (
        await prepare_running_execution(sessions)
    )

    async def finish():
        async with sessions() as session:
            try:
                await finalize_execution(
                    session,
                    project_id,
                    run_id,
                    ExecutionOutcome.SUCCESS,
                    execution_stopped=True,
                )
                return True
            except ExecutionError:
                return False

    results = await asyncio.gather(
        finish(),
        finish(),
    )

    assert results.count(True) == 1
    assert results.count(False) == 1


@pytest.mark.asyncio
async def test_stale_attempt_rejected(
    sessions, enable_execution
):
    project_id, _, task_id, run_id, _ = (
        await prepare_running_execution(sessions)
    )

    async with sessions() as session:
        task = await session.get(Task, task_id)
        task.attempt_count += 1
        await session.commit()

    async with sessions() as session:
        with pytest.raises(
            ExecutionError,
            match="no longer current",
        ):
            await finalize_execution(
                session,
                project_id,
                run_id,
                ExecutionOutcome.SUCCESS,
                execution_stopped=True,
            )
