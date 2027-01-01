import pytest

from sqlalchemy import select, func

from backend.app.models import (
    Agent,
    Project,
    Task,
    ActivityLog,
)

from backend.app.models.enums import (
    AgentRole,
    ProjectStatus,
    SandboxMode,
)

from backend.app.services.project_service import (
    create_project,
)

from backend.app.orchestrator.project_intake import (
    build_planning_context,
    ProjectIntakeError,
)

from backend.tests.test_task_service import sessions


async def prepare_project(
    sessions,
    requirements="Build an expense tracking application.",
):
    async with sessions() as session:
        project = await create_project(
            session,
            name="Expense Tracker",
            description="Household expense management.",
            requirements=requirements,
        )

        return project.id


async def change_agent(
    sessions,
    project_id,
    role,
    **changes,
):
    async with sessions() as session:
        agent = await session.scalar(
            select(Agent).where(
                Agent.project_id == project_id,
                Agent.role == role,
            )
        )

        assert agent is not None

        for name, value in changes.items():
            setattr(agent, name, value)

        await session.commit()


@pytest.mark.asyncio
async def test_valid_planning_context(sessions):
    project_id = await prepare_project(sessions)

    async with sessions() as session:
        context = await build_planning_context(
            session,
            project_id,
        )

    assert context.project_id == project_id
    assert context.project_name == "Expense Tracker"

    assert context.requirements == (
        "Build an expense tracking application."
    )

    assert context.project_status == ProjectStatus.PLANNING

    assert context.project_manager.role == (
        AgentRole.PROJECT_MANAGER
    )

    assert len(context.available_agents) == 4


@pytest.mark.asyncio
async def test_enabled_roles(sessions):
    project_id = await prepare_project(sessions)

    async with sessions() as session:
        context = await build_planning_context(
            session,
            project_id,
        )

    assert context.enabled_roles == {
        AgentRole.BACKEND,
        AgentRole.FRONTEND,
        AgentRole.TESTER,
        AgentRole.REVIEWER,
    }


@pytest.mark.asyncio
async def test_project_not_found(sessions):
    async with sessions() as session:
        with pytest.raises(
            ProjectIntakeError,
            match="does not exist",
        ):
            await build_planning_context(
                session,
                "missing-project",
            )


@pytest.mark.asyncio
async def test_empty_requirements(sessions):
    project_id = await prepare_project(
        sessions,
        requirements="   ",
    )

    async with sessions() as session:
        with pytest.raises(
            ProjectIntakeError,
            match="requirements cannot be empty",
        ):
            await build_planning_context(
                session,
                project_id,
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        ProjectStatus.ACTIVE,
        ProjectStatus.PAUSED,
        ProjectStatus.COMPLETED,
        ProjectStatus.FAILED,
        ProjectStatus.ARCHIVED,
    ],
)
async def test_invalid_project_status(
    sessions,
    status,
):
    project_id = await prepare_project(sessions)

    async with sessions() as session:
        project = await session.get(
            Project,
            project_id,
        )

        project.status = status

        await session.commit()

    async with sessions() as session:
        with pytest.raises(
            ProjectIntakeError,
            match="planning status",
        ):
            await build_planning_context(
                session,
                project_id,
            )


@pytest.mark.asyncio
async def test_disabled_specialist_excluded(sessions):
    project_id = await prepare_project(sessions)

    await change_agent(
        sessions,
        project_id,
        AgentRole.FRONTEND,
        enabled=False,
    )

    async with sessions() as session:
        context = await build_planning_context(
            session,
            project_id,
        )

    assert len(context.available_agents) == 3

    assert AgentRole.FRONTEND not in context.enabled_roles


@pytest.mark.asyncio
async def test_disabled_project_manager(sessions):
    project_id = await prepare_project(sessions)

    await change_agent(
        sessions,
        project_id,
        AgentRole.PROJECT_MANAGER,
        enabled=False,
    )

    async with sessions() as session:
        with pytest.raises(
            ProjectIntakeError,
            match="enabled Project Manager",
        ):
            await build_planning_context(
                session,
                project_id,
            )


@pytest.mark.asyncio
async def test_no_available_specialists(sessions):
    project_id = await prepare_project(sessions)

    for role in (
        AgentRole.BACKEND,
        AgentRole.FRONTEND,
        AgentRole.TESTER,
        AgentRole.REVIEWER,
    ):
        await change_agent(
            sessions,
            project_id,
            role,
            enabled=False,
        )

    async with sessions() as session:
        with pytest.raises(
            ProjectIntakeError,
            match="No specialist agents",
        ):
            await build_planning_context(
                session,
                project_id,
            )


@pytest.mark.asyncio
async def test_project_manager_requires_read_only(sessions):
    project_id = await prepare_project(sessions)

    await change_agent(
        sessions,
        project_id,
        AgentRole.PROJECT_MANAGER,
        sandbox_mode=SandboxMode.WORKSPACE_WRITE,
    )

    async with sessions() as session:
        with pytest.raises(
            ProjectIntakeError,
            match="Project Manager must use read-only",
        ):
            await build_planning_context(
                session,
                project_id,
            )


@pytest.mark.asyncio
async def test_reviewer_requires_read_only(sessions):
    project_id = await prepare_project(sessions)

    await change_agent(
        sessions,
        project_id,
        AgentRole.REVIEWER,
        sandbox_mode=SandboxMode.WORKSPACE_WRITE,
    )

    async with sessions() as session:
        with pytest.raises(
            ProjectIntakeError,
            match="Reviewer must use read-only",
        ):
            await build_planning_context(
                session,
                project_id,
            )


@pytest.mark.asyncio
async def test_invalid_workspace(sessions):
    project_id = await prepare_project(sessions)

    async with sessions() as session:
        project = await session.get(
            Project,
            project_id,
        )

        project.workspace_path = "/tmp"

        await session.commit()

    async with sessions() as session:
        with pytest.raises(
            ProjectIntakeError,
            match="workspace validation failed",
        ):
            await build_planning_context(
                session,
                project_id,
            )


@pytest.mark.asyncio
async def test_project_isolation(sessions):
    first_id = await prepare_project(sessions)
    second_id = await prepare_project(sessions)

    async with sessions() as session:
        first = await build_planning_context(
            session,
            first_id,
        )

        second = await build_planning_context(
            session,
            second_id,
        )

    first_agents = {
        agent.agent_id
        for agent in first.available_agents
    }

    second_agents = {
        agent.agent_id
        for agent in second.available_agents
    }

    assert first_agents.isdisjoint(second_agents)

    assert (
        first.project_manager.agent_id
        != second.project_manager.agent_id
    )

    assert first.workspace_path != second.workspace_path


@pytest.mark.asyncio
async def test_deterministic_agent_order(sessions):
    project_id = await prepare_project(sessions)

    async with sessions() as session:
        context = await build_planning_context(
            session,
            project_id,
        )

    roles = [
        agent.role.value
        for agent in context.available_agents
    ]

    assert roles == sorted(roles)


@pytest.mark.asyncio
async def test_intake_does_not_modify_database(sessions):
    project_id = await prepare_project(sessions)

    async with sessions() as session:
        before_logs = await session.scalar(
            select(func.count()).select_from(ActivityLog)
        )

        await build_planning_context(
            session,
            project_id,
        )

        assert not session.new
        assert not session.dirty
        assert not session.deleted

        await session.commit()

    async with sessions() as session:
        after_logs = await session.scalar(
            select(func.count()).select_from(ActivityLog)
        )

        task_count = await session.scalar(
            select(func.count()).select_from(Task)
        )

        project = await session.get(
            Project,
            project_id,
        )

        assert before_logs == after_logs
        assert task_count == 0
        assert project.status == ProjectStatus.PLANNING
