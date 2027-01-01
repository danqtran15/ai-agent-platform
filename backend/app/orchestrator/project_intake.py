from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.enums import (
    AgentRole,
    ProjectStatus,
    SandboxMode,
)

from backend.app.services.project_service import (
    get_project,
)

from backend.app.services.agent_service import (
    list_project_agents,
)

from backend.app.services.workspace_service import (
    validate_project_workspace,
    WorkspaceError,
)

from backend.app.orchestrator.plan_validator import (
    ALLOWED_DELEGATION_ROLES,
)


class ProjectIntakeError(ValueError):
    pass


@dataclass(frozen=True)
class AgentCapability:
    agent_id: str
    name: str
    role: AgentRole
    instructions: str
    sandbox_mode: SandboxMode
    model: str | None


@dataclass(frozen=True)
class PlanningContext:
    project_id: str
    project_name: str
    description: str
    requirements: str
    project_status: ProjectStatus
    workspace_path: str
    project_manager: AgentCapability
    available_agents: tuple[AgentCapability, ...]

    @property
    def enabled_roles(self) -> frozenset[AgentRole]:
        return frozenset(
            agent.role
            for agent in self.available_agents
        )


def build_agent_capability(agent) -> AgentCapability:
    return AgentCapability(
        agent_id=agent.id,
        name=agent.name,
        role=agent.role,
        instructions=agent.instructions,
        sandbox_mode=agent.sandbox_mode,
        model=agent.model,
    )


async def build_planning_context(
    session: AsyncSession,
    project_id: str,
) -> PlanningContext:

    project = await get_project(
        session,
        project_id,
    )

    if project is None:
        raise ProjectIntakeError(
            "Project does not exist"
        )

    if project.status != ProjectStatus.PLANNING:
        raise ProjectIntakeError(
            "Initial planning requires a project "
            "in planning status"
        )

    if not project.requirements.strip():
        raise ProjectIntakeError(
            "Project requirements cannot be empty"
        )

    try:
        workspace = validate_project_workspace(
            project.id,
            project.workspace_path,
        )

    except WorkspaceError as exc:
        raise ProjectIntakeError(
            "Project workspace validation failed"
        ) from exc

    agents = await list_project_agents(
        session,
        project.id,
    )

    enabled_agents = [
        agent
        for agent in agents
        if agent.enabled
    ]

    project_managers = [
        agent
        for agent in enabled_agents
        if agent.role == AgentRole.PROJECT_MANAGER
    ]

    if len(project_managers) != 1:
        raise ProjectIntakeError(
            "Exactly one enabled Project Manager "
            "is required"
        )

    manager = project_managers[0]

    if manager.sandbox_mode != SandboxMode.READ_ONLY:
        raise ProjectIntakeError(
            "Project Manager must use read-only sandbox"
        )

    available_agents = tuple(
        build_agent_capability(agent)
        for agent in sorted(
            enabled_agents,
            key=lambda item: item.role.value,
        )
        if agent.role in ALLOWED_DELEGATION_ROLES
    )

    if not available_agents:
        raise ProjectIntakeError(
            "No specialist agents are available"
        )

    for agent in available_agents:
        if (
            agent.role == AgentRole.REVIEWER
            and agent.sandbox_mode != SandboxMode.READ_ONLY
        ):
            raise ProjectIntakeError(
                "Reviewer must use read-only sandbox"
            )

    return PlanningContext(
        project_id=project.id,
        project_name=project.name,
        description=project.description,
        requirements=project.requirements,
        project_status=project.status,
        workspace_path=str(workspace),
        project_manager=build_agent_capability(manager),
        available_agents=available_agents,
    )
