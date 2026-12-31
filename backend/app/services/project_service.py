import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import Project, ActivityLog
from backend.app.models.common import generate_id
from backend.app.models.enums import (
    ProjectStatus,
    ActivityLevel,
)
from backend.app.services.agent_service import (
    register_default_agents,
)
from backend.app.services.workspace_service import (
    create_project_workspace,
)


logger = logging.getLogger(__name__)


async def create_project(
    session: AsyncSession,
    name: str,
    description: str = "",
    requirements: str = "",
) -> Project:
    name = name.strip()

    if not name or len(name) > 200:
        raise ValueError(
            "Project name must contain 1-200 characters"
        )

    if session.in_transaction():
        raise ValueError(
            "Project creation requires a fresh session"
        )

    project_id = generate_id()

    workspace = create_project_workspace(
        project_id
    )

    try:
        async with session.begin():
            project = Project(
                id=project_id,
                name=name,
                description=description.strip(),
                requirements=requirements.strip(),
                workspace_path=str(workspace),
                status=ProjectStatus.PLANNING,
            )

            session.add(project)

            await session.flush()

            agents = await register_default_agents(
                session,
                project.id,
            )

            session.add(
                ActivityLog(
                    project_id=project.id,
                    level=ActivityLevel.INFO,
                    event_type="project.created",
                    source="project_service",
                    message="Project created successfully",
                    details={
                        "registered_agents": len(agents),
                    },
                )
            )

            await session.flush()

        return project

    except Exception:
        try:
            workspace.rmdir()
        except OSError:
            logger.warning(
                "Could not remove workspace after "
                "failed project creation: %s",
                workspace,
            )

        raise


async def get_project(
    session: AsyncSession,
    project_id: str,
) -> Project | None:
    return await session.get(
        Project,
        project_id,
    )


async def list_projects(
    session: AsyncSession,
) -> list[Project]:
    statement = (
        select(Project)
        .order_by(Project.created_at.desc())
    )

    result = await session.scalars(statement)

    return list(result.all())
