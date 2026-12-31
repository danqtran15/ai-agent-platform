from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.agents.registry import (
    load_agent_definitions,
)
from backend.app.models import Agent, Project


async def list_project_agents(
    session: AsyncSession,
    project_id: str,
) -> list[Agent]:
    statement = (
        select(Agent)
        .where(Agent.project_id == project_id)
        .order_by(Agent.role)
    )

    result = await session.scalars(statement)

    return list(result.all())


async def register_default_agents(
    session: AsyncSession,
    project_id: str,
) -> list[Agent]:
    project = await session.get(Project, project_id)

    if project is None:
        raise ValueError(
            f"Project does not exist: {project_id}"
        )

    definitions = load_agent_definitions()

    existing_agents = await list_project_agents(
        session,
        project_id,
    )

    existing_roles = {
        agent.role for agent in existing_agents
    }

    for definition in definitions:
        if definition["role"] in existing_roles:
            continue

        agent = Agent(
            project_id=project_id,
            **definition,
        )

        session.add(agent)

    await session.flush()

    return await list_project_agents(
        session,
        project_id,
    )


async def get_agent(
    session: AsyncSession,
    project_id: str,
    agent_id: str,
) -> Agent | None:
    statement = select(Agent).where(
        Agent.project_id == project_id,
        Agent.id == agent_id,
    )

    return await session.scalar(statement)
