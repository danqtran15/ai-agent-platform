import pytest

from backend.app.models import Task, TaskRun, AgentSession

from backend.app.models.enums import (
    TaskStatus,
    TaskRunStatus,
    SessionStatus,
)

from backend.app.services.recovery_service import (
    RecoveryState,
    RecoveryError,
    inspect_running_tasks,
)

from backend.tests.test_task_service import (
    sessions,
    setup_project,
)

from backend.tests.test_execution_service import (
    enable_execution,
    prepare_claimed_task,
)

from backend.tests.test_result_service import (
    prepare_running_execution,
)


@pytest.mark.asyncio
async def test_empty_recovery_inspection(sessions):
    async with sessions() as session:
        candidates = await inspect_running_tasks(
            session
        )

        assert candidates == []


@pytest.mark.asyncio
async def test_claim_without_run(
    sessions, enable_execution
):
    project_id, agent_id, task_id = (
        await prepare_claimed_task(sessions)
    )

    async with sessions() as session:
        candidates = await inspect_running_tasks(
            session
        )

        assert len(candidates) == 1

        candidate = candidates[0]

        assert candidate.project_id == project_id
        assert candidate.agent_id == agent_id
        assert candidate.task_id == task_id
        assert candidate.attempt_number == 1
        assert candidate.run_id is None

        assert candidate.state == (
            RecoveryState.CLAIM_WITHOUT_RUN
        )


@pytest.mark.asyncio
async def test_unconfirmed_execution(
    sessions, enable_execution
):
    (
        project_id,
        agent_id,
        task_id,
        run_id,
        session_id,
    ) = await prepare_running_execution(sessions)

    async with sessions() as session:
        candidates = await inspect_running_tasks(
            session
        )

        assert len(candidates) == 1

        candidate = candidates[0]

        assert candidate.task_id == task_id
        assert candidate.run_id == run_id
        assert candidate.session_id == session_id
        assert candidate.codex_thread_id is not None

        assert candidate.state == (
            RecoveryState.EXECUTION_UNCONFIRMED
        )


@pytest.mark.asyncio
async def test_recorded_stopped_execution(
    sessions, enable_execution
):
    _, _, _, run_id, _ = (
        await prepare_running_execution(sessions)
    )

    async with sessions() as session:
        run = await session.get(TaskRun, run_id)

        run.execution_stopped = True

        await session.commit()

    async with sessions() as session:
        candidates = await inspect_running_tasks(
            session
        )

        assert len(candidates) == 1

        assert candidates[0].state == (
            RecoveryState.EXECUTION_STOPPED
        )


@pytest.mark.asyncio
async def test_inconsistent_execution_status(
    sessions, enable_execution
):
    _, _, _, run_id, _ = (
        await prepare_running_execution(sessions)
    )

    async with sessions() as session:
        run = await session.get(TaskRun, run_id)

        run.status = TaskRunStatus.FAILED

        await session.commit()

    async with sessions() as session:
        candidates = await inspect_running_tasks(
            session
        )

        assert len(candidates) == 1

        assert candidates[0].state == (
            RecoveryState.INCONSISTENT
        )


@pytest.mark.asyncio
async def test_inactive_agent_session(
    sessions, enable_execution
):
    _, _, _, _, session_id = (
        await prepare_running_execution(sessions)
    )

    async with sessions() as session:
        agent_session = await session.get(
            AgentSession, session_id
        )

        agent_session.status = SessionStatus.IDLE

        await session.commit()

    async with sessions() as session:
        candidates = await inspect_running_tasks(
            session
        )

        assert candidates[0].state == (
            RecoveryState.INCONSISTENT
        )


@pytest.mark.asyncio
async def test_project_filter(
    sessions, enable_execution
):
    project_id, _, task_id = (
        await prepare_claimed_task(sessions)
    )

    other_project_id, _ = await setup_project(
        sessions,
        name="Other Project",
    )

    async with sessions() as session:
        matching = await inspect_running_tasks(
            session,
            project_id=project_id,
        )

        excluded = await inspect_running_tasks(
            session,
            project_id=other_project_id,
        )

        assert len(matching) == 1
        assert matching[0].task_id == task_id
        assert excluded == []


@pytest.mark.asyncio
async def test_inspection_does_not_modify_execution(
    sessions, enable_execution
):
    _, _, task_id, run_id, session_id = (
        await prepare_running_execution(sessions)
    )

    async with sessions() as session:
        await inspect_running_tasks(session)

        assert not session.new
        assert not session.dirty
        assert not session.deleted

        await session.commit()

    async with sessions() as session:
        task = await session.get(Task, task_id)
        run = await session.get(TaskRun, run_id)

        agent_session = await session.get(
            AgentSession, session_id
        )

        assert task.status == TaskStatus.RUNNING
        assert task.attempt_count == 1
        assert run.status == TaskRunStatus.RUNNING
        assert not run.execution_stopped

        assert agent_session.status == (
            SessionStatus.ACTIVE
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, -1, 1001])
async def test_invalid_inspection_limit(
    sessions, limit
):
    async with sessions() as session:
        with pytest.raises(
            RecoveryError,
            match="Limit must be",
        ):
            await inspect_running_tasks(
                session,
                limit=limit,
            )


from backend.app.services.recovery_service import (
    recover_interrupted_task,
)
from backend.app.services.retry_service import (
    release_due_retries,
    normalize_utc,
)
from backend.app.models import ActivityLog
from sqlalchemy import select
import asyncio


@pytest.mark.asyncio
async def test_recover_claim_without_run(
    sessions, enable_execution
):
    project_id, _, task_id = (
        await prepare_claimed_task(sessions)
    )

    async with sessions() as session:
        state = await recover_interrupted_task(
            session,
            project_id,
            task_id,
            expected_attempt=1,
            execution_stopped=True,
            reason="Scheduler stopped before execution",
        )

        assert state == RecoveryState.CLAIM_WITHOUT_RUN

    async with sessions() as session:
        task = await session.get(Task, task_id)

        assert task.status == TaskStatus.FAILED
        assert task.attempt_count == 1
        assert task.next_retry_at is None
        assert task.completed_at is not None


@pytest.mark.asyncio
async def test_recover_interrupted_execution(
    sessions, enable_execution
):
    project_id, _, task_id, run_id, session_id = (
        await prepare_running_execution(sessions)
    )

    async with sessions() as session:
        state = await recover_interrupted_task(
            session,
            project_id,
            task_id,
            expected_attempt=1,
            execution_stopped=True,
            reason="Worker terminated unexpectedly",
        )

        assert state == RecoveryState.EXECUTION_STOPPED

    async with sessions() as session:
        task = await session.get(Task, task_id)
        run = await session.get(TaskRun, run_id)
        agent_session = await session.get(
            AgentSession, session_id
        )

        assert task.status == TaskStatus.FAILED
        assert task.next_retry_at is not None
        assert task.attempt_count == 1

        assert run.status == TaskRunStatus.INTERRUPTED
        assert run.execution_stopped
        assert run.failure_category == "interrupted"
        assert run.retry_evaluated_at is not None

        assert agent_session.status == SessionStatus.FAILED
        assert agent_session.closed_at is not None

        retry_at = normalize_utc(task.next_retry_at)

    async with sessions() as session:
        released = await release_due_retries(
            session,
            now=retry_at,
        )

        assert released == [task_id]


@pytest.mark.asyncio
async def test_recovery_requires_termination(
    sessions, enable_execution
):
    project_id, _, task_id, run_id, _ = (
        await prepare_running_execution(sessions)
    )

    async with sessions() as session:
        with pytest.raises(
            RecoveryError,
            match="termination must be confirmed",
        ):
            await recover_interrupted_task(
                session,
                project_id,
                task_id,
                expected_attempt=1,
                execution_stopped=False,
                reason="Worker status unknown",
            )

    async with sessions() as session:
        task = await session.get(Task, task_id)
        run = await session.get(TaskRun, run_id)

        assert task.status == TaskStatus.RUNNING
        assert run.status == TaskRunStatus.RUNNING
        assert not run.execution_stopped


@pytest.mark.asyncio
async def test_recovery_rejects_stale_attempt(
    sessions, enable_execution
):
    project_id, _, task_id = (
        await prepare_claimed_task(sessions)
    )

    async with sessions() as session:
        with pytest.raises(
            RecoveryError,
            match="attempt has changed",
        ):
            await recover_interrupted_task(
                session,
                project_id,
                task_id,
                expected_attempt=2,
                execution_stopped=True,
                reason="Stale recovery request",
            )


@pytest.mark.asyncio
async def test_recovery_retry_limit(
    sessions, enable_execution
):
    project_id, _, task_id, _, _ = (
        await prepare_running_execution(sessions)
    )

    async with sessions() as session:
        task = await session.get(Task, task_id)
        task.max_retries = 0
        await session.commit()

    async with sessions() as session:
        await recover_interrupted_task(
            session,
            project_id,
            task_id,
            expected_attempt=1,
            execution_stopped=True,
            reason="Worker stopped",
        )

    async with sessions() as session:
        task = await session.get(Task, task_id)

        assert task.status == TaskStatus.FAILED
        assert task.next_retry_at is None


@pytest.mark.asyncio
async def test_recovery_rejects_inconsistent_session(
    sessions, enable_execution
):
    project_id, _, task_id, run_id, session_id = (
        await prepare_running_execution(sessions)
    )

    async with sessions() as session:
        agent_session = await session.get(
            AgentSession, session_id
        )
        agent_session.status = SessionStatus.IDLE
        await session.commit()

    async with sessions() as session:
        with pytest.raises(
            RecoveryError,
            match="Inconsistent agent session",
        ):
            await recover_interrupted_task(
                session,
                project_id,
                task_id,
                expected_attempt=1,
                execution_stopped=True,
                reason="Worker stopped",
            )

    async with sessions() as session:
        task = await session.get(Task, task_id)
        run = await session.get(TaskRun, run_id)

        assert task.status == TaskStatus.RUNNING
        assert task.completed_at is None
        assert run.status == TaskRunStatus.RUNNING


@pytest.mark.asyncio
async def test_recovery_rejects_cross_project(
    sessions, enable_execution
):
    _, _, task_id = (
        await prepare_claimed_task(sessions)
    )

    other_project_id, _ = await setup_project(
        sessions,
        name="Other Recovery Project",
    )

    async with sessions() as session:
        with pytest.raises(
            RecoveryError,
            match="Task does not exist",
        ):
            await recover_interrupted_task(
                session,
                other_project_id,
                task_id,
                expected_attempt=1,
                execution_stopped=True,
                reason="Worker stopped",
            )


@pytest.mark.asyncio
async def test_concurrent_recovery(
    sessions, enable_execution
):
    project_id, _, task_id, _, _ = (
        await prepare_running_execution(sessions)
    )

    async def recover():
        async with sessions() as session:
            return await recover_interrupted_task(
                session,
                project_id,
                task_id,
                expected_attempt=1,
                execution_stopped=True,
                reason="Worker stopped",
            )

    results = await asyncio.gather(
        recover(),
        recover(),
        return_exceptions=True,
    )

    assert sum(
        result == RecoveryState.EXECUTION_STOPPED
        for result in results
    ) == 1

    assert sum(
        isinstance(result, RecoveryError)
        for result in results
    ) == 1

    async with sessions() as session:
        events = await session.scalars(
            select(ActivityLog).where(
                ActivityLog.task_id == task_id,
                ActivityLog.event_type == "recovery.completed",
            )
        )

        assert len(events.all()) == 1


@pytest.mark.asyncio
async def test_recovery_requires_reason(
    sessions, enable_execution
):
    project_id, _, task_id = (
        await prepare_claimed_task(sessions)
    )

    async with sessions() as session:
        with pytest.raises(
            RecoveryError,
            match="reason is required",
        ):
            await recover_interrupted_task(
                session,
                project_id,
                task_id,
                expected_attempt=1,
                execution_stopped=True,
                reason="",
            )
