import asyncio
from dataclasses import replace
from pathlib import Path
import stat
from uuid import uuid4

import pytest
from sqlalchemy import select

from backend.app.orchestrator import scheduler as scheduler_module
from backend.app.core.settings import settings
from backend.app.models import AgentSession, Project, Task, TaskRun, WorkerClaim
from backend.app.models.enums import ProjectStatus, SessionStatus, TaskStatus
from backend.app.orchestrator.scheduler import Scheduler
from backend.app.services.execution_service import (
    ExecutionError,
    create_task_run,
    prepare_worker_workspace,
    register_agent_session,
)
from backend.app.services.workspace_service import (
    WorkspaceError,
    create_attempt_workspace,
    validate_attempt_workspace,
)
from backend.tests.test_claim_service import enable_execution
from backend.tests.test_scheduler import wait_until
from backend.tests.test_task_service import sessions
from backend.tests.test_worker_claims import claim_task, queue_task


pytestmark = pytest.mark.asyncio


async def test_concurrent_workspace_preparation_reuses_only_the_same_claim(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_root", tmp_path / "workspaces")
    project_id, first_claim, second_claim = (str(uuid4()) for _ in range(3))
    first, duplicate, second = await asyncio.gather(
        asyncio.to_thread(create_attempt_workspace, project_id, first_claim),
        asyncio.to_thread(create_attempt_workspace, project_id, first_claim),
        asyncio.to_thread(create_attempt_workspace, project_id, second_claim),
    )
    assert first == duplicate and first != second
    assert first.relative_to(settings.workspace_root).parts[:2] == (".worker-attempts", project_id)
    assert first_claim not in str(first) and first_claim.replace("-", "") not in str(first)
    assert stat.S_IMODE(first.stat().st_mode) == 0o700
    assert stat.S_IMODE(first.parent.stat().st_mode) == 0o700
    assert not (settings.workspace_root / project_id).exists()
    assert validate_attempt_workspace(project_id, first_claim, first) == first
    with pytest.raises(WorkspaceError, match="does not match"):
        validate_attempt_workspace(project_id, first_claim, second)


@pytest.mark.parametrize("link_level", ["namespace", "project", "claim"])
async def test_workspace_preparation_rejects_links_at_each_level(tmp_path, monkeypatch, link_level):
    root = tmp_path / "workspaces"
    root.mkdir()
    monkeypatch.setattr(settings, "workspace_root", root)
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "sentinel"
    marker.write_text("outside")
    project_id, claim_id = str(uuid4()), str(uuid4())
    namespace = root / ".worker-attempts"
    project = namespace / project_id
    if link_level == "namespace":
        link = namespace
    else:
        if link_level == "project":
            namespace.mkdir(mode=0o700)
            link = project
        else:
            link = create_attempt_workspace(project_id, claim_id)
            link.rmdir()
    link.symlink_to(outside, target_is_directory=True)

    with pytest.raises(WorkspaceError, match="opened safely"):
        create_attempt_workspace(project_id, claim_id)
    assert list(outside.iterdir()) == [marker]


async def test_workspace_validation_rejects_relaxed_directory_permissions(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_root", tmp_path / "workspaces")
    project_id, claim_id = str(uuid4()), str(uuid4())
    path = create_attempt_workspace(project_id, claim_id)
    path.chmod(0o750)
    with pytest.raises(WorkspaceError, match="private and service-owned"):
        validate_attempt_workspace(project_id, claim_id, path)


async def test_workspace_preparation_rejects_a_different_worker(sessions, enable_execution):
    await queue_task(sessions)
    assignment = await claim_task(sessions, "worker-a")
    async with sessions() as session:
        with pytest.raises(ExecutionError, match="Worker identity does not match"):
            await prepare_worker_workspace(session, replace(assignment, worker_id="worker-b"))
    assert not (settings.workspace_root / ".worker-attempts").exists()


async def test_session_and_run_require_the_claim_workspace(sessions, enable_execution):
    await queue_task(sessions)
    assignment = await claim_task(sessions, "worker-a")
    async with sessions() as session:
        legacy = await register_agent_session(
            session, assignment.project_id, assignment.agent_id, "legacy-thread",
        )
        workspace = await prepare_worker_workspace(session, assignment)
        prepared = replace(assignment, workspace_path=workspace)

        with pytest.raises(WorkspaceError, match="does not match"):
            await register_agent_session(
                session, assignment.project_id, assignment.agent_id, "incorrect-path",
                assignment=replace(prepared, workspace_path=Path(legacy.workspace_path)),
            )
        with pytest.raises(ExecutionError, match="another workspace"):
            await register_agent_session(
                session, assignment.project_id, assignment.agent_id, "legacy-thread", assignment=prepared,
            )
        with pytest.raises(WorkspaceError, match="does not match"):
            await create_task_run(
                session, assignment.project_id, assignment.task_id, legacy.id,
                "Build the project", claim_id=assignment.claim_id,
            )
        assert legacy.status == SessionStatus.IDLE

        owned = await register_agent_session(
            session, assignment.project_id, assignment.agent_id, "owned-thread", assignment=prepared,
        )
        run = await create_task_run(
            session, assignment.project_id, assignment.task_id, owned.id,
            "Build the project", claim_id=assignment.claim_id,
        )
        run_id = run.id
        await session.commit()

    async with sessions() as session:
        run = await session.get(TaskRun, run_id)
        assert (await session.get(AgentSession, run.session_id)).workspace_path == str(workspace)


async def test_pausing_project_rejects_start_after_workspace_preparation(sessions, enable_execution):
    await queue_task(sessions)
    assignment = await claim_task(sessions, "worker-a")
    async with sessions() as session:
        workspace = await prepare_worker_workspace(session, assignment)
        registered = await register_agent_session(
            session, assignment.project_id, assignment.agent_id, "prepared-thread",
            assignment=replace(assignment, workspace_path=workspace),
        )
        await session.commit()
    async with sessions() as session:
        project = await session.get(Project, assignment.project_id)
        project.status = ProjectStatus.PAUSED
        await session.commit()

    async with sessions() as session:
        with pytest.raises(ExecutionError, match="project or assigned agent is inactive"):
            await create_task_run(
                session, assignment.project_id, assignment.task_id, registered.id,
                "Build the project", claim_id=assignment.claim_id,
            )
        assert await session.scalar(select(TaskRun.id)) is None
    assert workspace.is_dir()


async def test_scheduler_never_dispatches_an_assignment_with_an_unsafe_workspace(
    sessions, enable_execution, tmp_path,
):
    task_id = await queue_task(sessions)
    outside = tmp_path / "outside"
    outside.mkdir()
    namespace = settings.workspace_root / ".worker-attempts"
    namespace.symlink_to(outside, target_is_directory=True)
    dispatches = []

    async def worker(assignment):
        dispatches.append(assignment)

    scheduler = Scheduler(worker, session_factory=sessions)
    assert (await scheduler.run_once()).claimed_tasks == 1
    await wait_until(lambda: scheduler.active_worker_count == 0)
    assert await scheduler.shutdown_workers() == ()
    assert dispatches == []
    assert list(outside.iterdir()) == []
    async with sessions() as session:
        assert (await session.get(Task, task_id)).status == TaskStatus.RUNNING
        assert await session.scalar(select(WorkerClaim.id)) is not None
        assert await session.scalar(select(TaskRun.id)) is None


async def test_stop_during_workspace_preparation_prevents_dispatch(sessions, enable_execution, monkeypatch):
    task_id = await queue_task(sessions)
    preparing = asyncio.Event()
    resume = asyncio.Event()
    original_prepare = scheduler_module.prepare_worker_workspace
    dispatches = []

    async def prepare(session, assignment):
        workspace = await original_prepare(session, assignment)
        preparing.set()
        await resume.wait()
        return workspace

    async def worker(assignment):
        dispatches.append(assignment)

    monkeypatch.setattr(scheduler_module, "prepare_worker_workspace", prepare)
    scheduler = Scheduler(worker, session_factory=sessions)
    try:
        assert (await scheduler.run_once()).claimed_tasks == 1
        await asyncio.wait_for(preparing.wait(), timeout=10)
        scheduler.request_stop()
    finally:
        resume.set()
        assert await scheduler.shutdown_workers() == ()

    assert dispatches == []
    async with sessions() as session:
        assert (await session.get(Task, task_id)).status == TaskStatus.RUNNING
        assert await session.scalar(select(TaskRun.id)) is None
