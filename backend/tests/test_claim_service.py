import asyncio

import pytest

from sqlalchemy import select

from backend.app.core.settings import settings
from backend.app.models import Agent
from backend.app.models.enums import (
    AgentRole,
    TaskStatus,
    TaskPriority,
)
from backend.app.services.claim_service import (
    claim_next_task,
    count_running_tasks,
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

    monkeypatch.setattr(
        settings,
        "codex_max_concurrent_agents",
        2,
    )


@pytest.mark.asyncio
async def test_execution_disabled(
    sessions, monkeypatch
):
    monkeypatch.setattr(
        settings,
        "automatic_execution_enabled",
        False,
    )

    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        await activate_project(session, project_id)

        await create_queued_task(
            session, project_id, agent_id, "Test task"
        )

        await session.commit()

    async with sessions() as session:
        assert await claim_next_task(session) is None
        assert await count_running_tasks(session) == 0


@pytest.mark.asyncio
async def test_claim_highest_priority(
    sessions, enable_execution
):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        await activate_project(session, project_id)

        await create_queued_task(
            session,
            project_id,
            agent_id,
            "Low priority",
            TaskPriority.LOW,
        )

        critical = await create_queued_task(
            session,
            project_id,
            agent_id,
            "Critical priority",
            TaskPriority.CRITICAL,
        )

        critical_id = critical.id
        await session.commit()

    async with sessions() as session:
        claimed = await claim_next_task(session)

        assert claimed is not None
        assert claimed.id == critical_id
        assert claimed.status == TaskStatus.RUNNING
        assert claimed.attempt_count == 1
        assert claimed.started_at is not None


@pytest.mark.asyncio
async def test_empty_queue(
    sessions, enable_execution
):
    async with sessions() as session:
        assert await claim_next_task(session) is None


@pytest.mark.asyncio
async def test_concurrent_duplicate_claim(
    sessions, enable_execution
):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        await activate_project(session, project_id)

        await create_queued_task(
            session, project_id, agent_id, "Only task"
        )

        await session.commit()

    async def claim():
        async with sessions() as session:
            return await claim_next_task(session)

    results = await asyncio.gather(
        claim(),
        claim(),
    )

    claimed = [
        task for task in results
        if task is not None
    ]

    assert len(claimed) == 1

    async with sessions() as session:
        assert await count_running_tasks(session) == 1


@pytest.mark.asyncio
async def test_same_agent_concurrency(
    sessions, enable_execution
):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        await activate_project(session, project_id)

        for number in range(3):
            await create_queued_task(
                session,
                project_id,
                agent_id,
                f"Task {number}",
            )

        await session.commit()

    async def claim():
        async with sessions() as session:
            return await claim_next_task(session)

    results = await asyncio.gather(
        claim(),
        claim(),
        claim(),
    )

    assert len([
        task for task in results
        if task is not None
    ]) == 1


@pytest.mark.asyncio
async def test_global_concurrency_limit(
    sessions, enable_execution
):
    project_id, _ = await setup_project(sessions)

    async with sessions() as session:
        await activate_project(session, project_id)

        agents = (
            await session.scalars(
                select(Agent).where(
                    Agent.project_id == project_id,
                    Agent.role.in_([
                        AgentRole.BACKEND,
                        AgentRole.FRONTEND,
                        AgentRole.TESTER,
                    ]),
                )
            )
        ).all()

        assert len(agents) == 3

        for agent in agents:
            await create_queued_task(
                session,
                project_id,
                agent.id,
                f"Task for {agent.name}",
            )

        await session.commit()

    async def claim():
        async with sessions() as session:
            return await claim_next_task(session)

    results = await asyncio.gather(
        claim(),
        claim(),
        claim(),
    )

    claimed = [
        task for task in results
        if task is not None
    ]

    assert len(claimed) == 2

    assert len({
        task.assigned_agent_id
        for task in claimed
    }) == 2

    async with sessions() as session:
        assert await count_running_tasks(session) == 2


@pytest.mark.asyncio
async def test_claim_persists(
    sessions, enable_execution
):
    from backend.app.models import Task, ActivityLog

    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        await activate_project(session, project_id)

        task = await create_queued_task(
            session, project_id, agent_id, "Persistent task"
        )

        task_id = task.id
        await session.commit()

    async with sessions() as session:
        claimed = await claim_next_task(session)
        assert claimed.id == task_id

    async with sessions() as session:
        task = await session.get(Task, task_id)

        assert task.status == TaskStatus.RUNNING
        assert task.attempt_count == 1

        log = await session.scalar(
            select(ActivityLog).where(
                ActivityLog.task_id == task_id,
                ActivityLog.event_type == "task.claimed",
            )
        )

        assert log is not None
