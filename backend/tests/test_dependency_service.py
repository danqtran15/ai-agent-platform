import pytest

from backend.app.models.enums import TaskStatus
from backend.app.services.task_service import (
    create_task,
    transition_task,
)
from backend.app.services.dependency_service import (
    add_dependency,
    remove_dependency,
    list_dependencies,
    dependencies_satisfied,
    get_unfinished_dependencies,
    DependencyError,
)
from backend.tests.test_task_service import sessions, setup_project


@pytest.mark.asyncio
async def test_create_dependency(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        first = await create_task(
            session, project_id, "Build API"
        )
        second = await create_task(
            session, project_id, "Test API"
        )

        dependency = await add_dependency(
            session, project_id, second.id, first.id
        )

        assert dependency.task_id == second.id
        assert dependency.depends_on_task_id == first.id

        dependencies = await list_dependencies(
            session, project_id, second.id
        )

        assert len(dependencies) == 1

        task_id = second.id
        await session.commit()

    async with sessions() as session:
        dependencies = await list_dependencies(
            session, project_id, task_id
        )

        assert len(dependencies) == 1


@pytest.mark.asyncio
async def test_duplicate_dependency(sessions):
    project_id, _ = await setup_project(sessions)

    async with sessions() as session:
        first = await create_task(
            session, project_id, "Task A"
        )
        second = await create_task(
            session, project_id, "Task B"
        )

        for _ in range(2):
            await add_dependency(
                session, project_id, second.id, first.id
            )

        dependencies = await list_dependencies(
            session, project_id, second.id
        )

        assert len(dependencies) == 1


@pytest.mark.asyncio
async def test_self_dependency(sessions):
    project_id, _ = await setup_project(sessions)

    async with sessions() as session:
        task = await create_task(
            session, project_id, "Task A"
        )

        with pytest.raises(DependencyError):
            await add_dependency(
                session, project_id, task.id, task.id
            )


@pytest.mark.asyncio
async def test_direct_circular_dependency(sessions):
    project_id, _ = await setup_project(sessions)

    async with sessions() as session:
        first = await create_task(
            session, project_id, "Task A"
        )
        second = await create_task(
            session, project_id, "Task B"
        )

        await add_dependency(
            session, project_id, second.id, first.id
        )

        with pytest.raises(DependencyError):
            await add_dependency(
                session, project_id, first.id, second.id
            )


@pytest.mark.asyncio
async def test_indirect_circular_dependency(sessions):
    project_id, _ = await setup_project(sessions)

    async with sessions() as session:
        a = await create_task(
            session, project_id, "Task A"
        )
        b = await create_task(
            session, project_id, "Task B"
        )
        c = await create_task(
            session, project_id, "Task C"
        )

        await add_dependency(
            session, project_id, b.id, a.id
        )

        await add_dependency(
            session, project_id, c.id, b.id
        )

        with pytest.raises(DependencyError):
            await add_dependency(
                session, project_id, a.id, c.id
            )


@pytest.mark.asyncio
async def test_cross_project_dependency(sessions):
    project_a, _ = await setup_project(
        sessions, "Project A"
    )
    project_b, _ = await setup_project(
        sessions, "Project B"
    )

    async with sessions() as session:
        a = await create_task(
            session, project_a, "Task A"
        )
        b = await create_task(
            session, project_b, "Task B"
        )

        with pytest.raises(DependencyError):
            await add_dependency(
                session, project_a, a.id, b.id
            )


@pytest.mark.asyncio
async def test_remove_dependency(sessions):
    project_id, _ = await setup_project(sessions)

    async with sessions() as session:
        a = await create_task(
            session, project_id, "Task A"
        )
        b = await create_task(
            session, project_id, "Task B"
        )

        await add_dependency(
            session, project_id, b.id, a.id
        )

        assert await remove_dependency(
            session, project_id, b.id, a.id
        )

        assert not await remove_dependency(
            session, project_id, b.id, a.id
        )

        assert await list_dependencies(
            session, project_id, b.id
        ) == []


@pytest.mark.asyncio
async def test_dependencies_satisfied(sessions):
    project_id, _ = await setup_project(sessions)

    async with sessions() as session:
        a = await create_task(
            session, project_id, "Backend"
        )
        b = await create_task(
            session, project_id, "Frontend"
        )
        c = await create_task(
            session, project_id, "Integration tests"
        )

        await add_dependency(
            session, project_id, c.id, a.id
        )
        await add_dependency(
            session, project_id, c.id, b.id
        )

        assert not await dependencies_satisfied(
            session, project_id, c.id
        )

        # Simulate completed execution.
        a.status = TaskStatus.COMPLETED
        await session.flush()

        unfinished = await get_unfinished_dependencies(
            session, project_id, c.id
        )

        assert len(unfinished) == 1
        assert unfinished[0].id == b.id

        b.status = TaskStatus.COMPLETED
        await session.flush()

        assert await dependencies_satisfied(
            session, project_id, c.id
        )


@pytest.mark.asyncio
async def test_no_dependencies(sessions):
    project_id, _ = await setup_project(sessions)

    async with sessions() as session:
        task = await create_task(
            session, project_id, "Independent task"
        )

        assert await dependencies_satisfied(
            session, project_id, task.id
        )


@pytest.mark.asyncio
async def test_queued_dependency_modification(sessions):
    project_id, agent_id = await setup_project(sessions)

    async with sessions() as session:
        a = await create_task(
            session, project_id, "Task A"
        )
        b = await create_task(
            session,
            project_id,
            "Task B",
            assigned_agent_id=agent_id,
        )

        await add_dependency(
            session, project_id, b.id, a.id
        )

        await transition_task(
            session, project_id, b.id, TaskStatus.QUEUED
        )

        with pytest.raises(DependencyError):
            await remove_dependency(
                session, project_id, b.id, a.id
            )

        with pytest.raises(DependencyError):
            await add_dependency(
                session, project_id, b.id, a.id
            )
