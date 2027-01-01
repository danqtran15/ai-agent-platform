import asyncio

from datetime import timedelta

import pytest

from backend.app.core.settings import settings
from backend.app.core.retry_policy import FailureCategory

from backend.app.models import Task
from backend.app.models.common import utc_now

from backend.app.models.enums import (
    AgentRole,
    TaskStatus,
)

from backend.app.orchestrator.scheduler import (
    Scheduler,
    SchedulerError,
)

from backend.app.services.retry_service import (
    schedule_retry,
)

from backend.tests.test_task_service import sessions

from backend.tests.test_execution_service import (
    enable_execution,
)

from backend.tests.test_retry_service import (
    prepare_failed_execution,
)

from backend.tests.test_scheduler import (
    SimulatedWorker,
    prepare_scheduler_tasks,
    wait_until,
)


@pytest.fixture
def fast_scheduler(monkeypatch):
    monkeypatch.setattr(
        settings,
        "scheduler_poll_interval",
        0.1,
    )

    monkeypatch.setattr(
        settings,
        "scheduler_shutdown_timeout",
        5,
    )


async def stop_scheduler(
    scheduler,
    worker,
    loop_task,
):
    worker.release.set()
    scheduler.request_stop()

    await asyncio.wait_for(
        loop_task,
        timeout=15,
    )

    assert scheduler.running is False
    assert scheduler.active_worker_count == 0


@pytest.mark.asyncio
async def test_continuous_scheduler_dispatch(
    sessions,
    enable_execution,
    fast_scheduler,
):
    _, task_ids = await prepare_scheduler_tasks(
        sessions,
        [AgentRole.BACKEND],
    )

    worker = SimulatedWorker(sessions)
    worker.release.set()

    scheduler = Scheduler(
        worker=worker,
        session_factory=sessions,
    )

    loop_task = asyncio.create_task(
        scheduler.run()
    )

    try:
        await wait_until(
            lambda: len(worker.finished) == 1
        )

        assert scheduler.running is True
        assert worker.finished == task_ids

        async with sessions() as session:
            task = await session.get(
                Task, task_ids[0]
            )

            assert task.status == TaskStatus.REVIEW

    finally:
        await stop_scheduler(
            scheduler,
            worker,
            loop_task,
        )


@pytest.mark.asyncio
async def test_scheduler_detects_new_tasks(
    sessions,
    enable_execution,
    fast_scheduler,
):
    worker = SimulatedWorker(sessions)
    worker.release.set()

    scheduler = Scheduler(
        worker=worker,
        session_factory=sessions,
    )

    loop_task = asyncio.create_task(
        scheduler.run()
    )

    try:
        await wait_until(
            lambda: scheduler.running
        )

        await asyncio.sleep(0.3)

        assert worker.assignments == []

        _, task_ids = await prepare_scheduler_tasks(
            sessions,
            [AgentRole.FRONTEND],
        )

        await wait_until(
            lambda: len(worker.finished) == 1
        )

        assert worker.finished == task_ids

    finally:
        await stop_scheduler(
            scheduler,
            worker,
            loop_task,
        )


async def prepare_retry(
    sessions,
    due,
):
    project_id, _, task_id, run_id = (
        await prepare_failed_execution(sessions)
    )

    async with sessions() as session:
        decision = await schedule_retry(
            session,
            project_id,
            run_id,
            FailureCategory.TRANSIENT,
            execution_stopped=True,
        )

        assert decision.should_retry

    # Control retry timing inside the isolated
    # test database without waiting 30 seconds.
    async with sessions() as session:
        task = await session.get(Task, task_id)

        task.next_retry_at = (
            utc_now() - timedelta(seconds=1)
            if due
            else utc_now() + timedelta(hours=1)
        )

        await session.commit()

    return task_id


@pytest.mark.asyncio
async def test_scheduler_dispatches_due_retry(
    sessions,
    enable_execution,
    fast_scheduler,
):
    task_id = await prepare_retry(
        sessions,
        due=True,
    )

    worker = SimulatedWorker(sessions)
    worker.release.set()

    scheduler = Scheduler(
        worker=worker,
        session_factory=sessions,
    )

    loop_task = asyncio.create_task(
        scheduler.run()
    )

    try:
        await wait_until(
            lambda: len(worker.finished) == 1
        )

        assignment = worker.assignments[0]

        assert assignment.task_id == task_id
        assert assignment.attempt_number == 2

        async with sessions() as session:
            task = await session.get(Task, task_id)

            assert task.status == TaskStatus.REVIEW
            assert task.attempt_count == 2
            assert task.next_retry_at is None

    finally:
        await stop_scheduler(
            scheduler,
            worker,
            loop_task,
        )


@pytest.mark.asyncio
async def test_scheduler_respects_future_retry(
    sessions,
    enable_execution,
):
    task_id = await prepare_retry(
        sessions,
        due=False,
    )

    worker = SimulatedWorker(sessions)

    scheduler = Scheduler(
        worker=worker,
        session_factory=sessions,
    )

    try:
        result = await scheduler.run_once()

        assert result.released_retries == 0
        assert result.claimed_tasks == 0
        assert worker.assignments == []

        async with sessions() as session:
            task = await session.get(Task, task_id)

            assert task.status == TaskStatus.FAILED
            assert task.next_retry_at is not None
            assert task.attempt_count == 1

    finally:
        worker.release.set()
        await scheduler.shutdown_workers()


@pytest.mark.asyncio
async def test_scheduler_disable_during_execution(
    sessions,
    enable_execution,
    fast_scheduler,
    monkeypatch,
):
    monkeypatch.setattr(
        settings,
        "codex_max_concurrent_agents",
        1,
    )

    _, task_ids = await prepare_scheduler_tasks(
        sessions,
        [
            AgentRole.BACKEND,
            AgentRole.FRONTEND,
        ],
    )

    worker = SimulatedWorker(sessions)

    scheduler = Scheduler(
        worker=worker,
        session_factory=sessions,
    )

    loop_task = asyncio.create_task(
        scheduler.run()
    )

    try:
        await wait_until(
            lambda: worker.active_count == 1
        )

        monkeypatch.setattr(
            settings,
            "automatic_execution_enabled",
            False,
        )

        worker.release.set()

        await wait_until(
            lambda: len(worker.finished) == 1
        )

        await asyncio.sleep(0.3)

        assert len(worker.assignments) == 1

        remaining_id = next(
            task_id
            for task_id in task_ids
            if task_id not in worker.finished
        )

        async with sessions() as session:
            task = await session.get(
                Task, remaining_id
            )

            assert task.status == TaskStatus.QUEUED

        monkeypatch.setattr(
            settings,
            "automatic_execution_enabled",
            True,
        )

        await wait_until(
            lambda: len(worker.finished) == 2
        )

        assert set(worker.finished) == set(task_ids)

    finally:
        await stop_scheduler(
            scheduler,
            worker,
            loop_task,
        )


@pytest.mark.asyncio
async def test_scheduler_recovers_from_cycle_error(
    sessions,
    enable_execution,
    fast_scheduler,
):
    _, task_ids = await prepare_scheduler_tasks(
        sessions,
        [AgentRole.BACKEND],
    )

    worker = SimulatedWorker(sessions)
    worker.release.set()

    calls = 0

    def unstable_session_factory():
        nonlocal calls

        calls += 1

        if calls == 1:
            raise RuntimeError(
                "Simulated database connection error"
            )

        return sessions()

    scheduler = Scheduler(
        worker=worker,
        session_factory=unstable_session_factory,
    )

    loop_task = asyncio.create_task(
        scheduler.run()
    )

    try:
        await wait_until(
            lambda: len(worker.finished) == 1
        )

        assert calls > 1
        assert scheduler.running is True
        assert worker.finished == task_ids

    finally:
        await stop_scheduler(
            scheduler,
            worker,
            loop_task,
        )


@pytest.mark.asyncio
async def test_scheduler_graceful_shutdown(
    sessions,
    enable_execution,
    fast_scheduler,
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

    loop_task = asyncio.create_task(
        scheduler.run()
    )

    try:
        await wait_until(
            lambda: worker.active_count == 1
        )

        scheduler.request_stop()

        await asyncio.sleep(0.2)

        assert not loop_task.done()
        assert scheduler.active_worker_count == 1

        worker.release.set()

        await asyncio.wait_for(
            loop_task,
            timeout=15,
        )

        assert scheduler.running is False
        assert scheduler.active_worker_count == 0
        assert worker.finished == task_ids

    finally:
        await stop_scheduler(
            scheduler,
            worker,
            loop_task,
        )


@pytest.mark.asyncio
async def test_scheduler_rejects_duplicate_loop(
    sessions,
    enable_execution,
    fast_scheduler,
):
    worker = SimulatedWorker(sessions)

    scheduler = Scheduler(
        worker=worker,
        session_factory=sessions,
    )

    loop_task = asyncio.create_task(
        scheduler.run()
    )

    try:
        await wait_until(
            lambda: scheduler.running
        )

        with pytest.raises(
            SchedulerError,
            match="already running",
        ):
            await scheduler.run()

    finally:
        await stop_scheduler(
            scheduler,
            worker,
            loop_task,
        )


@pytest.mark.asyncio
async def test_multiple_scheduler_instances(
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

    first = Scheduler(
        worker=worker,
        session_factory=sessions,
    )

    second = Scheduler(
        worker=worker,
        session_factory=sessions,
    )

    try:
        results = await asyncio.gather(
            first.run_once(),
            second.run_once(),
        )

        assert sum(
            result.claimed_tasks
            for result in results
        ) == 2

        await wait_until(
            lambda: worker.active_count == 2
        )

        worker.release.set()

        await wait_until(
            lambda: len(worker.finished) == 2
        )

        results = await asyncio.gather(
            first.run_once(),
            second.run_once(),
        )

        assert sum(
            result.claimed_tasks
            for result in results
        ) == 1

        await wait_until(
            lambda: len(worker.finished) == 3
        )

        assigned_ids = [
            assignment.task_id
            for assignment in worker.assignments
        ]

        assert len(assigned_ids) == 3
        assert set(assigned_ids) == set(task_ids)
        assert worker.peak_concurrency <= 2

    finally:
        worker.release.set()

        await asyncio.gather(
            first.shutdown_workers(),
            second.shutdown_workers(),
        )
