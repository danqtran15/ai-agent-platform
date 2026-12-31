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
