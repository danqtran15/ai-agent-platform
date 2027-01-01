import asyncio
import logging

from dataclasses import dataclass
from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
)

from backend.app.core.settings import settings
from backend.app.database.connection import AsyncSessionLocal
from backend.app.models import Task

from backend.app.services.claim_service import (
    claim_next_task,
)

from backend.app.services.retry_service import (
    release_due_retries,
)


logger = logging.getLogger(__name__)


class SchedulerError(RuntimeError):
    pass


@dataclass(frozen=True)
class TaskAssignment:
    project_id: str
    task_id: str
    agent_id: str
    attempt_number: int
    title: str

    @classmethod
    def from_task(cls, task: Task):
        if not task.assigned_agent_id:
            raise SchedulerError(
                "Claimed task has no assigned agent"
            )

        return cls(
            project_id=task.project_id,
            task_id=task.id,
            agent_id=task.assigned_agent_id,
            attempt_number=task.attempt_count,
            title=task.title,
        )


@dataclass(frozen=True)
class SchedulerCycle:
    released_retries: int = 0
    claimed_tasks: int = 0
    active_workers: int = 0


Worker = Callable[
    [TaskAssignment],
    Awaitable[None],
]


class Scheduler:
    def __init__(
        self,
        worker: Worker,
        session_factory: async_sessionmaker[
            AsyncSession
        ] = AsyncSessionLocal,
    ):
        self.worker = worker
        self.session_factory = session_factory

        self._workers: dict[
            str, asyncio.Task
        ] = {}

        self._stop_event = asyncio.Event()
        self._cycle_lock = asyncio.Lock()
        self._running = False

    @property
    def running(self) -> bool:
        return self._running

    @property
    def active_worker_count(self) -> int:
        return sum(
            not worker.done()
            for worker in self._workers.values()
        )

    @property
    def active_task_ids(self) -> tuple[str, ...]:
        return tuple(
            task_id
            for task_id, worker
            in self._workers.items()
            if not worker.done()
        )

    def request_stop(self):
        self._stop_event.set()

    def _reap_workers(self):
        for task_id, worker in list(
            self._workers.items()
        ):
            if not worker.done():
                continue

            del self._workers[task_id]

            try:
                worker.result()

            except asyncio.CancelledError:
                logger.warning(
                    "Worker cancelled: %s",
                    task_id,
                )

            except Exception:
                logger.exception(
                    "Worker failed: %s",
                    task_id,
                )

    async def _execute_worker(
        self,
        assignment: TaskAssignment,
    ):
        logger.info(
            "Worker started: %s attempt %s",
            assignment.task_id,
            assignment.attempt_number,
        )

        await self.worker(assignment)

        logger.info(
            "Worker returned: %s",
            assignment.task_id,
        )

    async def run_once(self) -> SchedulerCycle:
        async with self._cycle_lock:
            self._reap_workers()

            if (
                self._stop_event.is_set()
                or not settings.automatic_execution_enabled
            ):
                return SchedulerCycle(
                    active_workers=self.active_worker_count,
                )

            async with self.session_factory() as session:
                released = await release_due_retries(
                    session,
                    limit=settings.scheduler_retry_batch_size,
                )

            claimed = 0

            capacity = max(
                0,
                settings.codex_max_concurrent_agents
                - self.active_worker_count,
            )

            for _ in range(capacity):
                if (
                    self._stop_event.is_set()
                    or not settings.automatic_execution_enabled
                ):
                    break

                async with self.session_factory() as session:
                    task = await claim_next_task(session)

                    if task is None:
                        break

                    assignment = TaskAssignment.from_task(
                        task
                    )

                if assignment.task_id in self._workers:
                    raise SchedulerError(
                        "Task already has a local worker"
                    )

                # If shutdown was requested during claiming,
                # retain the database reservation for recovery.
                if (
                    self._stop_event.is_set()
                    or not settings.automatic_execution_enabled
                ):
                    logger.warning(
                        "Claim retained for recovery: %s",
                        assignment.task_id,
                    )
                    break

                self._workers[assignment.task_id] = (
                    asyncio.create_task(
                        self._execute_worker(assignment),
                        name=f"worker-{assignment.task_id}",
                    )
                )

                claimed += 1

            return SchedulerCycle(
                released_retries=len(released),
                claimed_tasks=claimed,
                active_workers=self.active_worker_count,
            )

    async def run(self):
        if self._running:
            raise SchedulerError(
                "Scheduler is already running"
            )

        if self._stop_event.is_set():
            raise SchedulerError(
                "Stopped scheduler cannot be restarted"
            )

        self._running = True

        logger.info("Scheduler started")

        try:
            while not self._stop_event.is_set():
                try:
                    await self.run_once()

                except Exception:
                    logger.exception(
                        "Scheduler cycle failed"
                    )

                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=settings.scheduler_poll_interval,
                    )

                except TimeoutError:
                    pass

        finally:
            self.request_stop()

            try:
                await self.shutdown_workers()

            finally:
                self._running = False
                logger.info("Scheduler stopped")

    async def shutdown_workers(self) -> tuple[str, ...]:
        self.request_stop()

        async with self._cycle_lock:
            self._reap_workers()

            pending = [
                worker
                for worker in self._workers.values()
                if not worker.done()
            ]

            if pending:
                await asyncio.wait(
                    pending,
                    timeout=settings.scheduler_shutdown_timeout,
                )

            self._reap_workers()

            remaining = self.active_task_ids

            if remaining:
                logger.warning(
                    "Workers still active after shutdown "
                    "timeout: %s",
                    remaining,
                )

            # Do not release database reservations or
            # assume external processes have terminated.
            return remaining
