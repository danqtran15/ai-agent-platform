import asyncio

import pytest

from uuid import uuid4

from sqlalchemy import select

from backend.app.core.settings import settings

from backend.app.models import (
    Agent,
    Task,
    TaskRun,
)

from backend.app.models.enums import (
    AgentRole,
    TaskStatus,
    TaskRunStatus,
)

from backend.app.orchestrator.scheduler import (
    Scheduler,
    SchedulerCycle,
    SchedulerError,
)

from backend.app.services.execution_service import (
    register_agent_session,
    create_task_run,
)

from backend.app.services.result_service import (
    finalize_execution,
    ExecutionOutcome,
)

from backend.app.services.claim_service import (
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

from backend.tests.test_execution_service import (
    enable_execution,
)


async def prepare_scheduler_tasks(
    sessions,
    roles,
):
    project_id, _ = await setup_project(sessions)

    task_ids = []

    async with sessions() as session:
        await activate_project(
            session,
            project_id,
        )

        for index, role in enumerate(roles):
            agent = await session.scalar(
                select(Agent).where(
                    Agent.project_id == project_id,
                    Agent.role == role,
                )
            )

            assert agent is not None

            task = await create_queued_task(
                session,
                project_id,
                agent.id,
                f"Scheduler task {index + 1}",
            )

            task_ids.append(task.id)

        await session.commit()

    return project_id, task_ids


class SimulatedWorker:
    def __init__(self, sessions):
        self.sessions = sessions

        self.assignments = []
        self.started = []
        self.finished = []

        self.active_count = 0
        self.peak_concurrency = 0

        self.release = asyncio.Event()

    async def __call__(self, assignment):
        self.assignments.append(assignment)

        self.active_count += 1

        self.peak_concurrency = max(
            self.peak_concurrency,
            self.active_count,
        )

        try:
            async with self.sessions() as session:
                agent_session = (
                    await register_agent_session(
                        session,
                        assignment.project_id,
                        assignment.agent_id,
                        f"simulated-{uuid4()}",
                        assignment=assignment,
                    )
                )

                run = await create_task_run(
                    session,
                    assignment.project_id,
                    assignment.task_id,
                    agent_session.id,
                    "Simulated worker assignment",
                    claim_id=assignment.claim_id,
                )

                run_id = run.id

                await session.commit()

            self.started.append(assignment.task_id)
            await self.release.wait()

            # No external process exists in this
            # simulated worker.
            async with self.sessions() as session:
                await finalize_execution(
                    session,
                    assignment.project_id,
                    run_id,
                    ExecutionOutcome.SUCCESS,
                    response="Simulated task completed",
                    execution_stopped=True,
                    claim_id=assignment.claim_id,
                )

            self.finished.append(
                assignment.task_id
            )

        finally:
            self.active_count -= 1


async def wait_until(
    condition,
    timeout=10,
):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_scheduler_disabled(
    sessions,
    monkeypatch,
):
    monkeypatch.setattr(
        settings,
        "automatic_execution_enabled",
        False,
    )

    async def forbidden_worker(assignment):
        pytest.fail("Disabled worker executed")

    def forbidden_database():
        pytest.fail("Disabled scheduler accessed database")

    scheduler = Scheduler(
        worker=forbidden_worker,
        session_factory=forbidden_database,
    )

    assert await scheduler.run_once() == SchedulerCycle()

    assert scheduler.active_worker_count == 0

    assert await scheduler.shutdown_workers() == ()


@pytest.mark.asyncio
async def test_scheduler_empty_queue(
    sessions,
    enable_execution,
):
    worker = SimulatedWorker(sessions)

    scheduler = Scheduler(
        worker=worker,
        session_factory=sessions,
    )

    result = await scheduler.run_once()

    assert result.claimed_tasks == 0
    assert result.active_workers == 0
    assert result.released_retries == 0

    assert worker.assignments == []

    assert await scheduler.shutdown_workers() == ()


@pytest.mark.asyncio
async def test_scheduler_dispatches_task(
    sessions,
    enable_execution,
):
    _, task_ids = await prepare_scheduler_tasks(
        sessions,
        [AgentRole.BACKEND],
    )

    worker = SimulatedWorker(sessions)

    scheduler = Scheduler(
        worker=worker,
        session_factory=sessions,
    )

    try:
        result = await scheduler.run_once()

        assert result.claimed_tasks == 1

        await wait_until(
            lambda: len(worker.assignments) == 1
        )

        assignment = worker.assignments[0]

        assert assignment.task_id == task_ids[0]
        assert assignment.attempt_number == 1
        assert assignment.workspace_path.is_dir()
        assert assignment.claim_id not in str(assignment.workspace_path)
        assert assignment.claim_id.replace("-", "") not in str(assignment.workspace_path)
        assert assignment.workspace_path.parent.name == assignment.project_id

        assert scheduler.active_worker_count == 1

        async with sessions() as session:
            task = await session.get(
                Task, task_ids[0]
            )

            assert task.status == TaskStatus.RUNNING

        worker.release.set()

        await wait_until(
            lambda: len(worker.finished) == 1
        )

        await scheduler.run_once()

        assert scheduler.active_worker_count == 0

        async with sessions() as session:
            task = await session.get(
                Task, task_ids[0]
            )

            assert task.status == TaskStatus.REVIEW

            run = await session.scalar(
                select(TaskRun).where(
                    TaskRun.task_id == task.id
                )
            )

            assert run.status == TaskRunStatus.COMPLETED
            assert run.execution_stopped is True

    finally:
        worker.release.set()
        await scheduler.shutdown_workers()


@pytest.mark.asyncio
async def test_scheduler_concurrency_limit(
    sessions,
    enable_execution,
    monkeypatch,
):
    monkeypatch.setattr(
        settings,
        "codex_max_concurrent_agents",
        2,
    )

    _, task_ids = await prepare_scheduler_tasks(
        sessions,
        [
            AgentRole.BACKEND,
            AgentRole.FRONTEND,
            AgentRole.TESTER,
        ],
    )

    worker = SimulatedWorker(sessions)

    scheduler = Scheduler(
        worker=worker,
        session_factory=sessions,
    )

    try:
        first = await scheduler.run_once()

        assert first.claimed_tasks == 2

        await wait_until(
            lambda: worker.active_count == 2
        )

        assert worker.peak_concurrency == 2

        second = await scheduler.run_once()

        assert second.claimed_tasks == 0

        async with sessions() as session:
            assert await count_running_tasks(session) == 2

            queued = await session.scalars(
                select(Task).where(
                    Task.status == TaskStatus.QUEUED
                )
            )

            assert len(queued.all()) == 1

        worker.release.set()

        await wait_until(
            lambda: len(worker.finished) == 2
        )

        third = await scheduler.run_once()

        assert third.claimed_tasks == 1

        await wait_until(
            lambda: len(worker.finished) == 3
        )

        assert worker.peak_concurrency == 2

        assert set(worker.finished) == set(task_ids)

    finally:
        worker.release.set()
        await scheduler.shutdown_workers()


@pytest.mark.asyncio
async def test_scheduler_same_agent_serialized(
    sessions,
    enable_execution,
):
    _, task_ids = await prepare_scheduler_tasks(
        sessions,
        [
            AgentRole.BACKEND,
            AgentRole.BACKEND,
        ],
    )

    worker = SimulatedWorker(sessions)

    scheduler = Scheduler(
        worker=worker,
        session_factory=sessions,
    )

    try:
        first = await scheduler.run_once()

        assert first.claimed_tasks == 1

        await wait_until(
            lambda: worker.active_count == 1
        )

        second = await scheduler.run_once()

        assert second.claimed_tasks == 0

        worker.release.set()

        await wait_until(
            lambda: len(worker.finished) == 1
        )

        third = await scheduler.run_once()

        assert third.claimed_tasks == 1

        await wait_until(
            lambda: len(worker.finished) == 2
        )

        assert worker.peak_concurrency == 1

        assert set(worker.finished) == set(task_ids)

    finally:
        worker.release.set()
        await scheduler.shutdown_workers()


@pytest.mark.asyncio
async def test_scheduler_worker_crash(
    sessions,
    enable_execution,
):
    _, task_ids = await prepare_scheduler_tasks(
        sessions,
        [
            AgentRole.BACKEND,
            AgentRole.BACKEND,
        ],
    )

    async def crashing_worker(assignment):
        raise RuntimeError(
            "Simulated worker crash"
        )

    scheduler = Scheduler(
        worker=crashing_worker,
        session_factory=sessions,
    )

    try:
        result = await scheduler.run_once()

        assert result.claimed_tasks == 1

        await wait_until(
            lambda: scheduler.active_worker_count == 0
        )

        result = await scheduler.run_once()

        assert result.claimed_tasks == 0

        async with sessions() as session:
            assert await count_running_tasks(session) == 1

            tasks = await session.scalars(
                select(Task).where(
                    Task.id.in_(task_ids)
                )
            )

            statuses = [
                task.status
                for task in tasks.all()
            ]

            assert statuses.count(
                TaskStatus.RUNNING
            ) == 1

            assert statuses.count(
                TaskStatus.QUEUED
            ) == 1

    finally:
        await scheduler.shutdown_workers()


@pytest.mark.asyncio
async def test_scheduler_concurrent_cycles(
    sessions,
    enable_execution,
):
    _, task_ids = await prepare_scheduler_tasks(
        sessions,
        [AgentRole.BACKEND],
    )

    worker = SimulatedWorker(sessions)

    scheduler = Scheduler(
        worker=worker,
        session_factory=sessions,
    )

    try:
        results = await asyncio.gather(
            scheduler.run_once(),
            scheduler.run_once(),
            scheduler.run_once(),
        )

        assert sum(
            result.claimed_tasks
            for result in results
        ) == 1

        await wait_until(
            lambda: len(worker.assignments) == 1
        )

        assert worker.assignments[0].task_id == task_ids[0]

    finally:
        worker.release.set()
        await scheduler.shutdown_workers()


@pytest.mark.asyncio
async def test_scheduler_stop_prevents_claiming(
    sessions,
    enable_execution,
):
    _, task_ids = await prepare_scheduler_tasks(
        sessions,
        [AgentRole.BACKEND],
    )

    worker = SimulatedWorker(sessions)

    scheduler = Scheduler(
        worker=worker,
        session_factory=sessions,
    )

    scheduler.request_stop()

    result = await scheduler.run_once()

    assert result.claimed_tasks == 0
    assert worker.assignments == []

    async with sessions() as session:
        task = await session.get(
            Task, task_ids[0]
        )

        assert task.status == TaskStatus.QUEUED

    assert await scheduler.shutdown_workers() == ()


@pytest.mark.asyncio
async def test_scheduler_shutdown_timeout(
    sessions,
    enable_execution,
    monkeypatch,
):
    monkeypatch.setattr(
        settings,
        "scheduler_shutdown_timeout",
        1,
    )

    _, task_ids = await prepare_scheduler_tasks(
        sessions,
        [AgentRole.BACKEND],
    )

    worker = SimulatedWorker(sessions)

    scheduler = Scheduler(
        worker=worker,
        session_factory=sessions,
    )

    try:
        await scheduler.run_once()

        await wait_until(
            lambda: worker.active_count == 1
        )

        remaining = await scheduler.shutdown_workers()

        assert remaining == (task_ids[0],)

        assert scheduler.active_worker_count == 1

        async with sessions() as session:
            task = await session.get(
                Task, task_ids[0]
            )

            assert task.status == TaskStatus.RUNNING

        worker.release.set()

        await wait_until(
            lambda: len(worker.finished) == 1
        )

        assert await scheduler.shutdown_workers() == ()

    finally:
        worker.release.set()
        await scheduler.shutdown_workers()


@pytest.mark.asyncio
async def test_stopped_scheduler_cannot_restart(
    sessions,
    enable_execution,
):
    worker = SimulatedWorker(sessions)

    scheduler = Scheduler(
        worker=worker,
        session_factory=sessions,
    )

    scheduler.request_stop()

    with pytest.raises(
        SchedulerError,
        match="cannot be restarted",
    ):
        await scheduler.run()
