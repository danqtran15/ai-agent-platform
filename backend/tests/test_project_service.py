from pathlib import Path

import pytest

from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import (
    create_async_engine,
    async_sessionmaker,
)

from backend.app.core.settings import settings
from backend.app.database.connection import Base
from backend.app.models import (
    Project,
    Agent,
    ActivityLog,
)
from backend.app.models.enums import (
    AgentRole,
    ProjectStatus,
)
from backend.app.services.project_service import (
    create_project,
    get_project,
    list_projects,
)
from backend.app.services.workspace_service import (
    get_project_workspace,
    validate_project_workspace,
    WorkspaceError,
)


@pytest.mark.asyncio
async def test_project_creation(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(
        settings,
        "workspace_root",
        tmp_path / "workspaces",
    )

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
    )

    sessions = async_sessionmaker(
        engine,
        expire_on_commit=False,
    )

    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql(
                "PRAGMA foreign_keys=ON"
            )

            await connection.run_sync(
                Base.metadata.create_all
            )

        async with sessions() as session:
            project = await create_project(
                session,
                name="Test Application",
                description="Temporary test project",
                requirements="Build a calculator",
            )

            project_id = project.id

            assert project.status == (
                ProjectStatus.PLANNING
            )

            workspace = Path(
                project.workspace_path
            )

            assert workspace.is_dir()

            assert validate_project_workspace(
                project.id,
                workspace,
            ) == workspace

        async with sessions() as session:
            project = await get_project(
                session,
                project_id,
            )

            assert project is not None
            assert project.name == "Test Application"

            agents = (
                await session.scalars(
                    select(Agent).where(
                        Agent.project_id == project_id
                    )
                )
            ).all()

            assert len(agents) == 5

            assert {
                agent.role for agent in agents
            } == set(AgentRole)

            logs = await session.scalar(
                select(func.count())
                .select_from(ActivityLog)
                .where(
                    ActivityLog.project_id == project_id
                )
            )

            assert logs == 1

            projects = await list_projects(session)

            assert len(projects) == 1

    finally:
        await engine.dispose()


def test_invalid_workspace_id():
    with pytest.raises(WorkspaceError):
        get_project_workspace("../../etc")


def test_workspace_mismatch(
    tmp_path,
    monkeypatch,
):
    from uuid import uuid4

    monkeypatch.setattr(
        settings,
        "workspace_root",
        tmp_path / "workspaces",
    )

    with pytest.raises(WorkspaceError):
        validate_project_workspace(
            str(uuid4()),
            tmp_path,
        )


def test_workspace_symlink(
    tmp_path,
    monkeypatch,
):
    from uuid import uuid4

    root = tmp_path / "workspaces"
    root.mkdir()

    outside = tmp_path / "outside"
    outside.mkdir()

    monkeypatch.setattr(
        settings,
        "workspace_root",
        root,
    )

    project_id = str(uuid4())

    (root / project_id).symlink_to(
        outside,
        target_is_directory=True,
    )

    with pytest.raises(WorkspaceError):
        get_project_workspace(project_id)
