import asyncio
from dataclasses import replace

import pytest
from sqlalchemy import select

from backend.app.core.settings import settings
from backend.app.core.task_lifecycle import TaskTransitionError
from backend.app.models import ActivityLog, Agent, AgentSession, Task, TaskRun, WorkerClaim
from backend.app.models.enums import AgentRole, SessionStatus, TaskRunStatus, TaskStatus
from backend.app.services.claim_service import ClaimError, claim_next_task, claim_next_task_for_worker
from backend.app.services.dependency_service import DependencyError, add_dependency
from backend.app.services.execution_service import (
    ExecutionError,
    create_task_run,
    prepare_worker_workspace,
    register_agent_session,
)
from backend.app.services.recovery_service import RecoveryState, recover_interrupted_task
from backend.app.services.result_service import ExecutionOutcome, finalize_execution
from backend.app.services.retry_service import release_due_retries
from backend.app.services.task_service import TaskError, assign_task, create_task, transition_task
from backend.tests.test_claim_service import enable_execution
from backend.tests.test_queue_service import activate_project, create_queued_task
from backend.tests.test_task_service import sessions, setup_project


pytestmark = pytest.mark.asyncio


async def queue_task(sessions, name="Owned task"):
    project_id, agent_id = await setup_project(sessions, name)
    async with sessions() as session:
        await activate_project(session, project_id)
        task = await create_queued_task(session, project_id, agent_id, name)
        await session.commit()
        return task.id


async def claim_task(sessions, worker_id):
    async with sessions() as session:
        return await claim_next_task_for_worker(session, worker_id)


async def register_session(sessions, assignment, thread_id):
    async with sessions() as session:
        workspace = await prepare_worker_workspace(session, assignment)
        record = await register_agent_session(
            session, assignment.project_id, assignment.agent_id, thread_id,
            assignment=replace(assignment, workspace_path=workspace),
        )
        await session.commit()
        return record.id


async def start_run(sessions, assignment, session_id, *, claim_id):
    async with sessions() as session:
        run = await create_task_run(
            session, assignment.project_id, assignment.task_id, session_id,
            "Build the service and run its tests.", claim_id=claim_id,
        )
        await session.commit()
        return run.id


async def test_competing_workers_persist_only_the_winning_claim(sessions, enable_execution):
    task_id = await queue_task(sessions)
    results = await asyncio.gather(claim_task(sessions, "worker-a"), claim_task(sessions, "worker-b"))
    [assignment] = [item for item in results if item is not None]
    assert assignment.task_id == task_id
    assert assignment.claim_id not in repr(assignment)

    await sessions.kw["bind"].dispose()
    async with sessions() as session:
        [claim] = (await session.scalars(select(WorkerClaim))).all()
        assert claim.id == assignment.claim_id
        assert claim.worker_id == assignment.worker_id
        assert claim.project_id == assignment.project_id
        assert claim.agent_id == assignment.agent_id
        assert claim.task_id == task_id and claim.attempt_number == 1
        task = await session.get(Task, task_id)
        assert task.status == TaskStatus.RUNNING and task.started_at == claim.claimed_at
        [event] = (await session.scalars(select(ActivityLog).where(
            ActivityLog.task_id == task_id, ActivityLog.event_type == "task.claimed",
        ))).all()
        assert event.details["worker_id"] == assignment.worker_id
        assert assignment.claim_id not in str(event.details)


@pytest.mark.parametrize("worker_id", ["", " \t", "a" * 101])
async def test_invalid_worker_identity_cannot_reserve_a_task(sessions, enable_execution, worker_id):
    task_id = await queue_task(sessions)
    with pytest.raises(ClaimError, match="Worker ID"):
        await claim_task(sessions, worker_id)
    async with sessions() as session:
        assert (await session.get(Task, task_id)).status == TaskStatus.QUEUED
        assert (await session.scalars(select(WorkerClaim))).all() == []


async def test_claim_and_ownership_roll_back_together(sessions, enable_execution, monkeypatch):
    task_id = await queue_task(sessions)
    async with sessions() as session:
        async def fail_commit():
            assert await session.scalar(select(WorkerClaim.id)) is not None
            raise RuntimeError("Simulated failure after inserting claim")

        monkeypatch.setattr(session, "commit", fail_commit)
        with pytest.raises(RuntimeError, match="Simulated failure"):
            await claim_next_task_for_worker(session, "worker-a")
        assert not session.in_transaction()

    async with sessions() as session:
        task = await session.get(Task, task_id)
        assert task.status == TaskStatus.QUEUED and task.attempt_count == 0
        assert await session.scalar(select(WorkerClaim.id)) is None
        assert await session.scalar(select(ActivityLog.id).where(
            ActivityLog.event_type == "task.claimed",
        )) is None

    assignment = await claim_task(sessions, "worker-b")
    assert assignment.task_id == task_id and assignment.attempt_number == 1


async def test_worker_claim_cannot_be_omitted_or_used_in_another_project(sessions, enable_execution):
    await queue_task(sessions, "Project A")
    await queue_task(sessions, "Project B")
    first = await claim_task(sessions, "worker-a")
    second = await claim_task(sessions, "worker-b")
    assert first.project_id != second.project_id
    session_id = await register_session(sessions, second, "worker-b-thread")

    for claim_id in (None, first.claim_id):
        with pytest.raises(ExecutionError, match="Worker claim does not match"):
            await start_run(sessions, second, session_id, claim_id=claim_id)
    async with sessions() as session:
        assert await session.scalar(select(TaskRun.id)) is None
        assert (await session.get(AgentSession, session_id)).status == SessionStatus.IDLE

    run_id = await start_run(sessions, second, session_id, claim_id=second.claim_id)
    for claim_id in (None, first.claim_id):
        async with sessions() as session:
            with pytest.raises(ExecutionError, match="Worker claim does not match"):
                await finalize_execution(
                    session, second.project_id, run_id, ExecutionOutcome.SUCCESS,
                    execution_stopped=True, claim_id=claim_id,
                )
    async with sessions() as session:
        assert (await session.get(TaskRun, run_id)).status == TaskRunStatus.RUNNING
        assert (await session.get(Task, second.task_id)).status == TaskStatus.RUNNING


async def test_disabling_execution_blocks_a_new_run_and_allows_confirmed_finalization(
    sessions, enable_execution, monkeypatch,
):
    task_id = await queue_task(sessions)
    monkeypatch.setattr(settings, "automatic_execution_enabled", False)
    assert await claim_task(sessions, "worker-a") is None
    monkeypatch.setattr(settings, "automatic_execution_enabled", True)
    assignment = await claim_task(sessions, "worker-a")
    session_id = await register_session(sessions, assignment, "worker-a-thread")
    monkeypatch.setattr(settings, "automatic_execution_enabled", False)
    with pytest.raises(ExecutionError, match="Automatic execution is disabled"):
        await start_run(sessions, assignment, session_id, claim_id=assignment.claim_id)
    monkeypatch.setattr(settings, "automatic_execution_enabled", True)
    run_id = await start_run(sessions, assignment, session_id, claim_id=assignment.claim_id)
    monkeypatch.setattr(settings, "automatic_execution_enabled", False)

    async with sessions() as session:
        with pytest.raises(ExecutionError, match="termination must be confirmed"):
            await finalize_execution(
                session, assignment.project_id, run_id, ExecutionOutcome.SUCCESS,
                execution_stopped=False, claim_id=assignment.claim_id,
            )
        result = await finalize_execution(
            session, assignment.project_id, run_id, ExecutionOutcome.SUCCESS,
            execution_stopped=True, claim_id=assignment.claim_id,
        )
        assert result.status == TaskRunStatus.COMPLETED
        assert (await session.get(Task, task_id)).status == TaskStatus.REVIEW


async def test_competing_starts_with_one_claim_create_only_one_run(sessions, enable_execution):
    await queue_task(sessions)
    assignment = await claim_task(sessions, "worker-a")
    first_session = await register_session(sessions, assignment, "first-start")
    second_session = await register_session(sessions, assignment, "second-start")
    results = await asyncio.gather(
        start_run(sessions, assignment, first_session, claim_id=assignment.claim_id),
        start_run(sessions, assignment, second_session, claim_id=assignment.claim_id),
        return_exceptions=True,
    )
    [run_id] = [result for result in results if isinstance(result, str)]
    [rejected] = [result for result in results if isinstance(result, ExecutionError)]
    assert str(rejected) == "Execution attempt already exists"
    async with sessions() as session:
        [run] = (await session.scalars(select(TaskRun))).all()
        assert run.id == run_id and run.attempt_number == assignment.attempt_number


async def test_recovered_attempt_cannot_start_or_finalize_a_later_attempt(sessions, enable_execution):
    task_id = await queue_task(sessions)
    first = await claim_task(sessions, "worker-a")
    first_session = await register_session(sessions, first, "worker-a-thread")
    first_run = await start_run(sessions, first, first_session, claim_id=first.claim_id)
    async with sessions() as session:
        recovered = await recover_interrupted_task(
            session, first.project_id, task_id, first.attempt_number,
            execution_stopped=True, reason="Independently confirmed worker termination",
        )
        assert recovered == RecoveryState.EXECUTION_STOPPED
        task = await session.get(Task, task_id)
        retry_at = task.next_retry_at
    async with sessions() as session:
        assert await release_due_retries(session, now=retry_at) == [task_id]
    async with sessions() as session:
        with pytest.raises(ClaimError, match="must be claimed by a worker"):
            await claim_next_task(session)

    second = await claim_task(sessions, "worker-b")
    assert second.task_id == task_id and second.attempt_number == 2
    second_session = await register_session(sessions, second, "worker-b-thread")
    with pytest.raises(ExecutionError, match="Worker claim does not match"):
        await start_run(sessions, second, second_session, claim_id=first.claim_id)
    second_run = await start_run(sessions, second, second_session, claim_id=second.claim_id)

    async with sessions() as session:
        with pytest.raises(ExecutionError, match="Worker claim does not match"):
            await finalize_execution(
                session, second.project_id, second_run, ExecutionOutcome.SUCCESS,
                execution_stopped=True, claim_id=first.claim_id,
            )
        assert (await session.get(TaskRun, first_run)).status == TaskRunStatus.INTERRUPTED
        assert (await session.get(TaskRun, second_run)).status == TaskRunStatus.RUNNING
        assert (await session.get(WorkerClaim, first.claim_id)).worker_id == "worker-a"


async def test_cached_task_cannot_start_after_a_competing_recovery(sessions, enable_execution):
    task_id = await queue_task(sessions)
    assignment = await claim_task(sessions, "worker-a")
    session_id = await register_session(sessions, assignment, "worker-a-thread")

    async with sessions() as stale_session:
        cached_task = await stale_session.get(Task, task_id)
        assert cached_task.status == TaskStatus.RUNNING
        async with sessions() as recovery_session:
            state = await recover_interrupted_task(
                recovery_session, assignment.project_id, task_id, assignment.attempt_number,
                execution_stopped=True, reason="Worker stopped before creating a run",
            )
            assert state == RecoveryState.CLAIM_WITHOUT_RUN
        with pytest.raises(ExecutionError, match="must be claimed"):
            await create_task_run(
                stale_session, assignment.project_id, task_id, session_id,
                "Stale task instructions", claim_id=assignment.claim_id,
            )

    async with sessions() as session:
        assert await session.scalar(select(TaskRun.id)) is None
        assert (await session.get(Task, task_id)).status == TaskStatus.FAILED


@pytest.mark.parametrize("operation", ["cancel", "reassign", "dependency"])
async def test_stale_task_changes_cannot_modify_a_claimed_task(sessions, enable_execution, operation):
    project_id, agent_id = await setup_project(sessions)
    async with sessions() as session:
        await activate_project(session, project_id)
        task = await create_task(session, project_id, "Claimed task", assigned_agent_id=agent_id)
        prerequisite = await create_task(session, project_id, "Prerequisite")
        other_agent = await session.scalar(select(Agent.id).where(
            Agent.project_id == project_id, Agent.role == AgentRole.FRONTEND,
        ))
        await session.commit()

    async with sessions() as stale_session:
        cached = await stale_session.get(Task, task.id)
        assert cached.status == TaskStatus.PENDING
        async with sessions() as session:
            await transition_task(session, project_id, task.id, TaskStatus.QUEUED)
            await session.commit()
        assignment = await claim_task(sessions, "worker-a")
        assert assignment.task_id == task.id
        async with sessions() as session:
            updated_at = (await session.get(Task, task.id)).updated_at

        if operation == "cancel":
            with pytest.raises(TaskTransitionError, match="Active execution"):
                await transition_task(stale_session, project_id, task.id, TaskStatus.CANCELLED)
        elif operation == "reassign":
            with pytest.raises(TaskError, match="cannot be reassigned"):
                await assign_task(stale_session, project_id, task.id, other_agent)
        else:
            with pytest.raises(DependencyError, match="pending or blocked"):
                await add_dependency(stale_session, project_id, task.id, prerequisite.id)
        await stale_session.commit()

    async with sessions() as session:
        claimed = await session.get(Task, task.id)
        assert claimed.status == TaskStatus.RUNNING
        assert claimed.assigned_agent_id == agent_id
        assert claimed.updated_at == updated_at
