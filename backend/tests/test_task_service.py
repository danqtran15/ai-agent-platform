import pytest
import pytest_asyncio

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import (
    create_async_engine,
    async_sessionmaker,
)

from backend.app.core.settings import settings
from backend.app.database.connection import Base
from backend.app.core.task_lifecycle import (
    TaskTransitionError,
)
from backend.app.models import Agent, ActivityLog
from backend.app.models.enums import (
    AgentRole,
    TaskStatus,
    TaskPriority,
)
from backend.app.services.project_service import (
    create_project,
)
from backend.app.services.task_service import (
    create_task,
    assign_task,
    get_task,
    list_project_tasks,
    transition_task,
    TaskError,
)


@pytest_asyncio.fixture
async def sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(
        settings,
        "workspace_root",
        tmp_path / "workspaces",
    )

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
    )

    @event.listens_for(engine.sync_engine, "connect")
    def enable_foreign_keys(connection, record):
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with engine.begin() as connection:
        await connection.run_sync(
            Base.metadata.create_all
        )

    factory = async_sessionmaker(
        engine,
        expire_on_commit=False,
    )

    try:
        yield factory
    finally:
        await engine.dispose()


async def setup_project(sessions, name="Test Project"):
    async with sessions() as session:
        project = await create_project(
            session,
            name=name,
        )

        agent = await session.scalar(
            select(Agent).where(
                Agent.project_id == project.id,
                Agent.role == AgentRole.BACKEND,
            )
        )

        return project.id, agent.id


@pytest.mark.asyncio
async def test_create_task(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        task = await create_task(
            session,
            project_id=project_id,
            title="Build API",
            description="Create backend endpoints",
            acceptance_criteria="All API tests pass",
            assigned_agent_id=agent_id,
            priority=TaskPriority.HIGH,
        )

        assert task.status == TaskStatus.PENDING
        assert task.priority == TaskPriority.HIGH
        assert task.assigned_agent_id == agent_id
        assert task.attempt_count == 0
        assert task.max_retries == 2

        task_id = task.id

        await session.commit()

    async with sessions() as session:
        task = await get_task(
            session, project_id, task_id
        )

        assert task is not None
        assert task.title == "Build API"

        tasks = await list_project_tasks(
            session, project_id
        )

        assert len(tasks) == 1


@pytest.mark.asyncio
async def test_assign_and_queue_task(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        task = await create_task(
            session, project_id, "Build API"
        )

        assert task.assigned_agent_id is None

        await assign_task(
            session, project_id, task.id, agent_id
        )

        await transition_task(
            session,
            project_id,
            task.id,
            TaskStatus.QUEUED,
        )

        assert task.assigned_agent_id == agent_id
        assert task.status == TaskStatus.QUEUED

        await session.commit()


@pytest.mark.asyncio
async def test_queue_without_agent(sessions):
    project_id, _ = await setup_project(sessions)

    async with sessions() as session:
        task = await create_task(
            session, project_id, "Unassigned task"
        )

        with pytest.raises(TaskError):
            await transition_task(
                session,
                project_id,
                task.id,
                TaskStatus.QUEUED,
            )

        assert task.status == TaskStatus.PENDING


@pytest.mark.asyncio
async def test_cross_project_assignment(sessions):
    project_a, _ = await setup_project(
        sessions, "Project A"
    )

    _, agent_b = await setup_project(
        sessions, "Project B"
    )

    async with sessions() as session:
        with pytest.raises(TaskError):
            await create_task(
                session,
                project_a,
                "Invalid assignment",
                assigned_agent_id=agent_b,
            )


@pytest.mark.asyncio
async def test_cross_project_task_access(sessions):
    project_a, _ = await setup_project(
        sessions, "Project A"
    )

    project_b, _ = await setup_project(
        sessions, "Project B"
    )

    async with sessions() as session:
        task = await create_task(
            session, project_a, "Private task"
        )

        assert await get_task(
            session, project_b, task.id
        ) is None

        assert await list_project_tasks(
            session, project_b
        ) == []


@pytest.mark.asyncio
async def test_disabled_agent(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        agent = await session.get(Agent, agent_id)
        agent.enabled = False
        await session.flush()

        with pytest.raises(TaskError):
            await create_task(
                session,
                project_id,
                "Disabled assignment",
                assigned_agent_id=agent_id,
            )


@pytest.mark.asyncio
async def test_invalid_status_transition(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        task = await create_task(
            session,
            project_id,
            "Test transition",
            assigned_agent_id=agent_id,
        )

        with pytest.raises(TaskTransitionError):
            await transition_task(
                session,
                project_id,
                task.id,
                TaskStatus.COMPLETED,
            )

        assert task.status == TaskStatus.PENDING


@pytest.mark.asyncio
async def test_scheduler_only_running(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        task = await create_task(
            session,
            project_id,
            "Scheduler test",
            assigned_agent_id=agent_id,
        )

        await transition_task(
            session,
            project_id,
            task.id,
            TaskStatus.QUEUED,
        )

        with pytest.raises(TaskTransitionError):
            await transition_task(
                session,
                project_id,
                task.id,
                TaskStatus.RUNNING,
            )

        assert task.status == TaskStatus.QUEUED


@pytest.mark.asyncio
async def test_block_and_unblock(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        task = await create_task(
            session,
            project_id,
            "Blocked task",
            assigned_agent_id=agent_id,
        )

        await transition_task(
            session,
            project_id,
            task.id,
            TaskStatus.BLOCKED,
            reason="Waiting for requirements",
        )

        assert task.status == TaskStatus.BLOCKED
        assert task.blocked_reason == (
            "Waiting for requirements"
        )

        await transition_task(
            session,
            project_id,
            task.id,
            TaskStatus.QUEUED,
        )

        assert task.status == TaskStatus.QUEUED
        assert task.blocked_reason is None


@pytest.mark.asyncio
async def test_block_requires_reason(sessions):
    project_id, _ = await setup_project(sessions)

    async with sessions() as session:
        task = await create_task(
            session, project_id, "Blocked task"
        )

        with pytest.raises(TaskError):
            await transition_task(
                session,
                project_id,
                task.id,
                TaskStatus.BLOCKED,
            )


@pytest.mark.asyncio
async def test_cancel_task(sessions):
    project_id, _ = await setup_project(sessions)

    async with sessions() as session:
        task = await create_task(
            session, project_id, "Cancelled task"
        )

        await transition_task(
            session,
            project_id,
            task.id,
            TaskStatus.CANCELLED,
        )

        assert task.status == TaskStatus.CANCELLED
        assert task.completed_at is not None

        with pytest.raises(TaskTransitionError):
            await transition_task(
                session,
                project_id,
                task.id,
                TaskStatus.QUEUED,
            )


@pytest.mark.asyncio
async def test_retry_limit(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        task = await create_task(
            session,
            project_id,
            "Retry test",
            assigned_agent_id=agent_id,
            max_retries=2,
        )

        # Simulate a task that exhausted its attempts.
        task.status = TaskStatus.FAILED
        task.attempt_count = 3
        await session.flush()

        with pytest.raises(TaskError):
            await transition_task(
                session,
                project_id,
                task.id,
                TaskStatus.QUEUED,
            )


@pytest.mark.asyncio
async def test_task_activity_logging(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        task = await create_task(
            session, project_id, "Activity test"
        )

        await assign_task(
            session, project_id, task.id, agent_id
        )

        await transition_task(
            session,
            project_id,
            task.id,
            TaskStatus.QUEUED,
        )

        logs = (
            await session.scalars(
                select(ActivityLog).where(
                    ActivityLog.task_id == task.id
                )
            )
        ).all()

        assert len(logs) == 3

        assert {log.event_type for log in logs} == {
            "task.created",
            "task.assigned",
            "task.status_changed",
        }
