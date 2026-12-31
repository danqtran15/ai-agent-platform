import pytest

from sqlalchemy import select

from backend.app.core.settings import settings
from backend.app.models import (
    Agent,
    AgentSession,
    TaskRun,
    ActivityLog,
)
from backend.app.models.enums import (
    AgentRole,
    TaskStatus,
    TaskRunStatus,
    SessionStatus,
)
from backend.app.services.task_service import create_task
from backend.app.services.claim_service import claim_next_task
from backend.app.services.execution_service import (
    register_agent_session,
    create_task_run,
    get_task_runs,
    ExecutionError,
)
from backend.tests.test_task_service import (
    sessions,
    setup_project,
)
from backend.tests.test_queue_service import (
    activate_project,
    create_queued_task,
)


@pytest.fixture
def enable_execution(monkeypatch):
    monkeypatch.setattr(
        settings,
        "automatic_execution_enabled",
        True,
    )


async def prepare_claimed_task(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        await activate_project(session, project_id)

        task = await create_queued_task(
            session,
            project_id,
            agent_id,
            "Build API",
        )

        task_id = task.id
        await session.commit()

    async with sessions() as session:
        claimed = await claim_next_task(session)

        assert claimed is not None
        assert claimed.id == task_id

    return project_id, agent_id, task_id


@pytest.mark.asyncio
async def test_register_session(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        agent_session = await register_agent_session(
            session,
            project_id,
            agent_id,
            "test-thread-001",
        )

        assert agent_session.project_id == project_id
        assert agent_session.agent_id == agent_id
        assert agent_session.status == SessionStatus.IDLE

        session_id = agent_session.id
        await session.commit()

    async with sessions() as session:
        saved = await session.get(
            AgentSession, session_id
        )

        assert saved is not None
        assert saved.codex_thread_id == "test-thread-001"


@pytest.mark.asyncio
async def test_reuse_session(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        first = await register_agent_session(
            session,
            project_id,
            agent_id,
            "test-thread-002",
        )

        second = await register_agent_session(
            session,
            project_id,
            agent_id,
            "test-thread-002",
        )

        assert first.id == second.id

        records = (
            await session.scalars(
                select(AgentSession)
            )
        ).all()

        assert len(records) == 1


@pytest.mark.asyncio
async def test_cross_project_session(sessions):
    project_a, agent_a = await setup_project(
        sessions, "Project A"
    )

    project_b, agent_b = await setup_project(
        sessions, "Project B"
    )

    async with sessions() as session:
        with pytest.raises(ExecutionError):
            await register_agent_session(
                session,
                project_a,
                agent_b,
                "test-thread-003",
            )


@pytest.mark.asyncio
async def test_thread_ownership(sessions):
    project_a, agent_a = await setup_project(
        sessions, "Project A"
    )

    project_b, agent_b = await setup_project(
        sessions, "Project B"
    )

    async with sessions() as session:
        await register_agent_session(
            session,
            project_a,
            agent_a,
            "shared-thread",
        )

        with pytest.raises(ExecutionError):
            await register_agent_session(
                session,
                project_b,
                agent_b,
                "shared-thread",
            )


@pytest.mark.asyncio
async def test_disabled_agent(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        agent = await session.get(Agent, agent_id)
        agent.enabled = False
        await session.flush()

        with pytest.raises(ExecutionError):
            await register_agent_session(
                session,
                project_id,
                agent_id,
                "disabled-thread",
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        SessionStatus.CLOSED,
        SessionStatus.FAILED,
    ],
)
async def test_unavailable_session(sessions, status):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        agent_session = await register_agent_session(
            session,
            project_id,
            agent_id,
            "unavailable-thread",
        )

        agent_session.status = status
        await session.flush()

        with pytest.raises(ExecutionError):
            await register_agent_session(
                session,
                project_id,
                agent_id,
                "unavailable-thread",
            )


@pytest.mark.asyncio
async def test_create_execution_run(
    sessions, enable_execution
):
    project_id, agent_id, task_id = (
        await prepare_claimed_task(sessions)
    )

    async with sessions() as session:
        agent_session = await register_agent_session(
            session,
            project_id,
            agent_id,
            "execution-thread",
        )

        run = await create_task_run(
            session,
            project_id,
            task_id,
            agent_session.id,
            "Build the API and run tests.",
        )

        assert run.task_id == task_id
        assert run.agent_id == agent_id
        assert run.attempt_number == 1
        assert run.status == TaskRunStatus.RUNNING
        assert agent_session.status == SessionStatus.ACTIVE

        run_id = run.id
        await session.commit()

    async with sessions() as session:
        saved = await session.get(TaskRun, run_id)

        assert saved is not None
        assert saved.prompt == "Build the API and run tests."

        runs = await get_task_runs(
            session, project_id, task_id
        )

        assert len(runs) == 1
        assert runs[0].id == run_id


@pytest.mark.asyncio
async def test_unclaimed_task_rejected(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        task = await create_task(
            session,
            project_id,
            "Pending task",
            assigned_agent_id=agent_id,
        )

        agent_session = await register_agent_session(
            session,
            project_id,
            agent_id,
            "pending-thread",
        )

        with pytest.raises(ExecutionError):
            await create_task_run(
                session,
                project_id,
                task.id,
                agent_session.id,
                "Execute task",
            )


@pytest.mark.asyncio
async def test_wrong_agent_session(
    sessions, enable_execution
):
    project_id, agent_id, task_id = (
        await prepare_claimed_task(sessions)
    )

    async with sessions() as session:
        frontend = await session.scalar(
            select(Agent).where(
                Agent.project_id == project_id,
                Agent.role == AgentRole.FRONTEND,
            )
        )

        agent_session = await register_agent_session(
            session,
            project_id,
            frontend.id,
            "wrong-agent-thread",
        )

        with pytest.raises(ExecutionError):
            await create_task_run(
                session,
                project_id,
                task_id,
                agent_session.id,
                "Execute task",
            )


@pytest.mark.asyncio
async def test_duplicate_execution_attempt(
    sessions, enable_execution
):
    project_id, agent_id, task_id = (
        await prepare_claimed_task(sessions)
    )

    async with sessions() as session:
        first_session = await register_agent_session(
            session,
            project_id,
            agent_id,
            "first-thread",
        )

        await create_task_run(
            session,
            project_id,
            task_id,
            first_session.id,
            "First execution",
        )

        second_session = await register_agent_session(
            session,
            project_id,
            agent_id,
            "second-thread",
        )

        with pytest.raises(
            ExecutionError,
            match="Execution attempt already exists",
        ):
            await create_task_run(
                session,
                project_id,
                task_id,
                second_session.id,
                "Duplicate execution",
            )


@pytest.mark.asyncio
async def test_execution_activity_logging(
    sessions, enable_execution
):
    project_id, agent_id, task_id = (
        await prepare_claimed_task(sessions)
    )

    async with sessions() as session:
        agent_session = await register_agent_session(
            session,
            project_id,
            agent_id,
            "activity-thread",
        )

        run = await create_task_run(
            session,
            project_id,
            task_id,
            agent_session.id,
            "Execute and log",
        )

        log = await session.scalar(
            select(ActivityLog).where(
                ActivityLog.task_id == task_id,
                ActivityLog.event_type == "execution.started",
            )
        )

        assert log is not None
        assert log.details["run_id"] == run.id
        assert log.details["attempt"] == 1
