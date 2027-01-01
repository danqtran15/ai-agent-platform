import pytest

from sqlalchemy import select

from backend.app.models import (
    Task,
    TaskRun,
    AgentSession,
    ActivityLog,
)

from backend.app.models.enums import (
    TaskStatus,
    TaskRunStatus,
    SessionStatus,
)

from backend.app.services.execution_service import (
    ExecutionError,
)

from backend.app.services.result_service import (
    finalize_execution,
    ExecutionOutcome,
)

from backend.app.services.claim_service import (
    count_running_tasks,
)

from backend.app.services.queue_service import (
    list_eligible_tasks,
)

from backend.tests.test_task_service import sessions

from backend.tests.test_execution_service import (
    enable_execution,
)

from backend.tests.test_result_service import (
    prepare_running_execution,
)

from backend.tests.test_queue_service import (
    create_queued_task,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    list(ExecutionOutcome),
)
async def test_unconfirmed_execution_remains_running(
    sessions, enable_execution, outcome
):
    (
        project_id,
        agent_id,
        task_id,
        run_id,
        session_id,
    ) = await prepare_running_execution(sessions)

    async with sessions() as session:
        with pytest.raises(
            ExecutionError,
            match="termination must be confirmed",
        ):
            await finalize_execution(
                session,
                project_id,
                run_id,
                outcome,
                reason="Simulated outcome",
                execution_stopped=False,
            )

    async with sessions() as session:
        task = await session.get(Task, task_id)
        run = await session.get(TaskRun, run_id)

        agent_session = await session.get(
            AgentSession, session_id
        )

        assert task.status == TaskStatus.RUNNING
        assert task.completed_at is None

        assert run.status == TaskRunStatus.RUNNING
        assert run.finished_at is None
        assert not run.execution_stopped

        assert agent_session.status == SessionStatus.ACTIVE

        assert await count_running_tasks(session) == 1

        events = await session.scalars(
            select(ActivityLog).where(
                ActivityLog.task_id == task_id,
                ActivityLog.event_type == "execution.finalized",
            )
        )

        assert not events.all()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    list(ExecutionOutcome),
)
async def test_confirmed_termination_is_persisted(
    sessions, enable_execution, outcome
):
    project_id, _, task_id, run_id, _ = (
        await prepare_running_execution(sessions)
    )

    async with sessions() as session:
        await finalize_execution(
            session,
            project_id,
            run_id,
            outcome,
            reason="Simulated outcome",
            execution_stopped=True,
        )

    async with sessions() as session:
        task = await session.get(Task, task_id)
        run = await session.get(TaskRun, run_id)

        assert run.execution_stopped is True
        assert run.finished_at is not None

        assert task.status != TaskStatus.RUNNING
        assert await count_running_tasks(session) == 0

        log = await session.scalar(
            select(ActivityLog).where(
                ActivityLog.task_id == task_id,
                ActivityLog.event_type == "execution.finalized",
            )
        )

        assert log is not None
        assert log.details["execution_stopped"] is True


@pytest.mark.asyncio
async def test_unconfirmed_worker_blocks_next_assignment(
    sessions, enable_execution
):
    project_id, agent_id, _, run_id, _ = (
        await prepare_running_execution(sessions)
    )

    async with sessions() as session:
        next_task = await create_queued_task(
            session,
            project_id,
            agent_id,
            "Next assignment",
        )

        next_task_id = next_task.id

        await session.commit()

    async with sessions() as session:
        with pytest.raises(ExecutionError):
            await finalize_execution(
                session,
                project_id,
                run_id,
                ExecutionOutcome.SUCCESS,
                execution_stopped=False,
            )

    async with sessions() as session:
        assert await list_eligible_tasks(session) == []

    async with sessions() as session:
        await finalize_execution(
            session,
            project_id,
            run_id,
            ExecutionOutcome.SUCCESS,
            execution_stopped=True,
        )

    async with sessions() as session:
        eligible = await list_eligible_tasks(session)

        assert len(eligible) == 1
        assert eligible[0].id == next_task_id


@pytest.mark.asyncio
async def test_termination_confirmation_is_required(
    sessions, enable_execution
):
    project_id, _, _, run_id, _ = (
        await prepare_running_execution(sessions)
    )

    async with sessions() as session:
        with pytest.raises(TypeError):
            await finalize_execution(
                session,
                project_id,
                run_id,
                ExecutionOutcome.SUCCESS,
            )
