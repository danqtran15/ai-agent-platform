import pytest

from sqlalchemy import select

from backend.app.models import Project, Agent
from backend.app.models.enums import (
    AgentRole,
    ProjectStatus,
    TaskStatus,
    TaskPriority,
)
from backend.app.services.task_service import (
    create_task,
    transition_task,
)
from backend.app.services.dependency_service import (
    add_dependency,
)
from backend.app.services.queue_service import (
    list_eligible_tasks,
)
from backend.tests.test_task_service import (
    sessions,
    setup_project,
)


async def activate_project(session, project_id):
    project = await session.get(Project, project_id)
    project.status = ProjectStatus.ACTIVE
    await session.flush()


async def create_queued_task(
    session,
    project_id,
    agent_id,
    title,
    priority=TaskPriority.NORMAL,
):
    task = await create_task(
        session,
        project_id,
        title,
        assigned_agent_id=agent_id,
        priority=priority,
    )

    await transition_task(
        session, project_id, task.id, TaskStatus.QUEUED
    )

    return task


@pytest.mark.asyncio
async def test_eligible_task(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        await activate_project(session, project_id)

        task = await create_queued_task(
            session, project_id, agent_id, "Build API"
        )

        eligible = await list_eligible_tasks(session)

        assert len(eligible) == 1
        assert eligible[0].id == task.id


@pytest.mark.asyncio
async def test_priority_ordering(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        await activate_project(session, project_id)

        for priority in [
            TaskPriority.LOW,
            TaskPriority.NORMAL,
            TaskPriority.CRITICAL,
            TaskPriority.HIGH,
        ]:
            await create_queued_task(
                session,
                project_id,
                agent_id,
                priority.value,
                priority,
            )

        eligible = await list_eligible_tasks(session)

        assert [task.priority for task in eligible] == [
            TaskPriority.CRITICAL,
            TaskPriority.HIGH,
            TaskPriority.NORMAL,
            TaskPriority.LOW,
        ]


@pytest.mark.asyncio
async def test_unfinished_dependency(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        await activate_project(session, project_id)

        prerequisite = await create_task(
            session, project_id, "Build API"
        )

        task = await create_task(
            session,
            project_id,
            "Test API",
            assigned_agent_id=agent_id,
            priority=TaskPriority.CRITICAL,
        )

        await add_dependency(
            session,
            project_id,
            task.id,
            prerequisite.id,
        )

        await transition_task(
            session,
            project_id,
            task.id,
            TaskStatus.QUEUED,
        )

        assert await list_eligible_tasks(session) == []

        prerequisite.status = TaskStatus.COMPLETED
        await session.flush()

        eligible = await list_eligible_tasks(session)

        assert len(eligible) == 1
        assert eligible[0].id == task.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        ProjectStatus.PLANNING,
        ProjectStatus.PAUSED,
        ProjectStatus.COMPLETED,
        ProjectStatus.FAILED,
        ProjectStatus.ARCHIVED,
    ],
)
async def test_inactive_project(sessions, status):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        project = await session.get(Project, project_id)
        project.status = status
        await session.flush()

        await create_queued_task(
            session, project_id, agent_id, "Build API"
        )

        assert await list_eligible_tasks(session) == []


@pytest.mark.asyncio
async def test_disabled_agent_excluded(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        await activate_project(session, project_id)

        await create_queued_task(
            session, project_id, agent_id, "Build API"
        )

        agent = await session.get(Agent, agent_id)
        agent.enabled = False
        await session.flush()

        assert await list_eligible_tasks(session) == []


@pytest.mark.asyncio
async def test_busy_agent_excluded(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        await activate_project(session, project_id)

        running = await create_queued_task(
            session, project_id, agent_id, "First task"
        )

        running.status = TaskStatus.RUNNING
        await session.flush()

        await create_queued_task(
            session, project_id, agent_id, "Second task"
        )

        assert await list_eligible_tasks(session) == []


@pytest.mark.asyncio
async def test_retry_exhaustion(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        await activate_project(session, project_id)

        task = await create_queued_task(
            session, project_id, agent_id, "Retry test"
        )

        task.attempt_count = task.max_retries + 1
        await session.flush()

        assert await list_eligible_tasks(session) == []


@pytest.mark.asyncio
async def test_parallel_agent_eligibility(sessions):
    project_id, backend_id = await setup_project(sessions)

    async with sessions() as session:
        await activate_project(session, project_id)

        frontend = await session.scalar(
            select(Agent).where(
                Agent.project_id == project_id,
                Agent.role == AgentRole.FRONTEND,
            )
        )

        await create_queued_task(
            session, project_id, backend_id, "Build API"
        )

        await create_queued_task(
            session, project_id, frontend.id, "Build UI"
        )

        eligible = await list_eligible_tasks(session)

        assert len(eligible) == 2
        assert len({
            task.assigned_agent_id for task in eligible
        }) == 2


@pytest.mark.asyncio
async def test_project_filter(sessions):
    project_a, agent_a = await setup_project(
        sessions, "Project A"
    )
    project_b, agent_b = await setup_project(
        sessions, "Project B"
    )

    async with sessions() as session:
        await activate_project(session, project_a)
        await activate_project(session, project_b)

        await create_queued_task(
            session, project_a, agent_a, "Task A"
        )
        await create_queued_task(
            session, project_b, agent_b, "Task B"
        )

        assert len(
            await list_eligible_tasks(session)
        ) == 2

        eligible = await list_eligible_tasks(
            session, project_id=project_a
        )

        assert len(eligible) == 1
        assert eligible[0].project_id == project_a


@pytest.mark.asyncio
async def test_queue_limit(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        await activate_project(session, project_id)

        for number in range(5):
            await create_queued_task(
                session,
                project_id,
                agent_id,
                f"Task {number}",
            )

        eligible = await list_eligible_tasks(
            session, limit=2
        )

        assert len(eligible) == 2

        with pytest.raises(ValueError):
            await list_eligible_tasks(session, limit=0)
