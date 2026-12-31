from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import (
    Task,
    TaskRun,
    AgentSession,
)
from backend.app.models.enums import (
    TaskStatus,
    TaskRunStatus,
    SessionStatus,
)


class RecoveryError(RuntimeError):
    pass


class RecoveryState(StrEnum):
    CLAIM_WITHOUT_RUN = "claim_without_run"
    EXECUTION_UNCONFIRMED = "execution_unconfirmed"
    EXECUTION_STOPPED = "execution_stopped"
    INCONSISTENT = "inconsistent"


@dataclass(frozen=True)
class RecoveryCandidate:
    project_id: str
    task_id: str
    agent_id: str | None
    task_title: str
    attempt_number: int
    state: RecoveryState
    reason: str
    started_at: datetime | None
    run_id: str | None = None
    session_id: str | None = None
    codex_thread_id: str | None = None
    codex_turn_id: str | None = None


async def inspect_running_tasks(
    session: AsyncSession,
    project_id: str | None = None,
    limit: int = 100,
) -> list[RecoveryCandidate]:
    if limit < 1 or limit > 1000:
        raise RecoveryError(
            "Limit must be between 1 and 1000"
        )

    statement = (
        select(Task, TaskRun, AgentSession)
        .outerjoin(
            TaskRun,
            (TaskRun.task_id == Task.id)
            & (TaskRun.project_id == Task.project_id)
            & (
                TaskRun.attempt_number
                == Task.attempt_count
            ),
        )
        .outerjoin(
            AgentSession,
            AgentSession.id == TaskRun.session_id,
        )
        .where(Task.status == TaskStatus.RUNNING)
        .order_by(Task.started_at, Task.id)
        .limit(limit)
    )

    if project_id is not None:
        statement = statement.where(
            Task.project_id == project_id
        )

    result = await session.execute(statement)

    candidates = []

    for task, run, agent_session in result.all():
        if (
            task.attempt_count < 1
            or task.assigned_agent_id is None
            or task.started_at is None
        ):
            state = RecoveryState.INCONSISTENT
            reason = "Invalid task claim metadata"

        elif run is None:
            state = RecoveryState.CLAIM_WITHOUT_RUN
            reason = (
                "Task claimed without a recorded "
                "execution attempt"
            )

        elif (
            run.agent_id != task.assigned_agent_id
            or agent_session is None
            or agent_session.agent_id != run.agent_id
            or agent_session.project_id != task.project_id
        ):
            state = RecoveryState.INCONSISTENT
            reason = (
                "Execution and agent session "
                "metadata do not match"
            )

        elif run.status != TaskRunStatus.RUNNING:
            state = RecoveryState.INCONSISTENT
            reason = (
                "Task is running but its execution "
                "record is already finalized"
            )

        elif agent_session.status != SessionStatus.ACTIVE:
            state = RecoveryState.INCONSISTENT
            reason = (
                "Running execution has an inactive "
                "agent session"
            )

        elif run.execution_stopped:
            state = RecoveryState.EXECUTION_STOPPED
            reason = (
                "Execution is recorded as stopped "
                "but has not been finalized"
            )

        else:
            state = RecoveryState.EXECUTION_UNCONFIRMED
            reason = (
                "Worker termination has not "
                "been confirmed"
            )

        candidates.append(
            RecoveryCandidate(
                project_id=task.project_id,
                task_id=task.id,
                agent_id=task.assigned_agent_id,
                task_title=task.title,
                attempt_number=task.attempt_count,
                state=state,
                reason=reason,
                started_at=task.started_at,
                run_id=run.id if run else None,
                session_id=(
                    agent_session.id
                    if agent_session
                    else None
                ),
                codex_thread_id=(
                    agent_session.codex_thread_id
                    if agent_session
                    else None
                ),
                codex_turn_id=(
                    run.codex_turn_id
                    if run
                    else None
                ),
            )
        )

    return candidates


async def recover_interrupted_task(
    session: AsyncSession,
    project_id: str,
    task_id: str,
    expected_attempt: int,
    *,
    execution_stopped: bool,
    reason: str,
) -> RecoveryState:
    from sqlalchemy import text

    from backend.app.models import ActivityLog
    from backend.app.models.common import utc_now
    from backend.app.models.enums import ActivityLevel
    from backend.app.core.retry_policy import (
        FailureCategory,
        evaluate_retry,
    )

    if execution_stopped is not True:
        raise RecoveryError(
            "Worker termination must be confirmed"
        )

    if not reason.strip():
        raise RecoveryError(
            "Recovery reason is required"
        )

    if expected_attempt < 1:
        raise RecoveryError(
            "Invalid expected attempt number"
        )

    if session.in_transaction():
        raise RecoveryError(
            "Recovery requires a fresh session"
        )

    if session.get_bind().dialect.name != "sqlite":
        raise RecoveryError(
            "Current recovery service requires SQLite"
        )

    try:
        await session.execute(
            text("BEGIN IMMEDIATE")
        )

        task = await session.get(Task, task_id)

        if task is None or task.project_id != project_id:
            raise RecoveryError("Task does not exist")

        if task.status != TaskStatus.RUNNING:
            raise RecoveryError("Task is not running")

        if task.attempt_count != expected_attempt:
            raise RecoveryError(
                "Execution attempt has changed"
            )

        if (
            task.assigned_agent_id is None
            or task.started_at is None
        ):
            raise RecoveryError(
                "Invalid task claim metadata"
            )

        runs = list(
            (
                await session.scalars(
                    select(TaskRun).where(
                        TaskRun.project_id == project_id,
                        TaskRun.task_id == task_id,
                        TaskRun.status == TaskRunStatus.RUNNING,
                    )
                )
            ).all()
        )

        run = await session.scalar(
            select(TaskRun).where(
                TaskRun.project_id == project_id,
                TaskRun.task_id == task_id,
                TaskRun.attempt_number == expected_attempt,
            )
        )

        if any(
            item.attempt_number != expected_attempt
            for item in runs
        ):
            raise RecoveryError(
                "Another execution attempt remains active"
            )

        now = utc_now()

        task.status = TaskStatus.FAILED
        task.error_message = reason
        task.blocked_reason = None
        task.completed_at = now
        task.next_retry_at = None
        task.result = None

        if run is None:
            state = RecoveryState.CLAIM_WITHOUT_RUN

            # No execution record exists. Preserve the
            # consumed attempt and require investigation.
            retry_scheduled = False

        else:
            if run.status != TaskRunStatus.RUNNING:
                raise RecoveryError(
                    "Execution is already finalized"
                )

            if run.agent_id != task.assigned_agent_id:
                raise RecoveryError(
                    "Execution assignment does not match"
                )

            agent_session = await session.get(
                AgentSession,
                run.session_id,
            )

            if (
                agent_session is None
                or agent_session.project_id != project_id
                or agent_session.agent_id != run.agent_id
                or agent_session.status != SessionStatus.ACTIVE
            ):
                raise RecoveryError(
                    "Inconsistent agent session"
                )

            run.status = TaskRunStatus.INTERRUPTED
            run.execution_stopped = True
            run.failure_category = (
                FailureCategory.INTERRUPTED.value
            )
            run.finished_at = now
            run.error_message = reason
            run.retry_evaluated_at = now

            agent_session.status = SessionStatus.FAILED
            agent_session.last_active_at = now
            agent_session.closed_at = now

            decision = evaluate_retry(
                status=task.status,
                attempt_count=task.attempt_count,
                max_retries=task.max_retries,
                failure_category=FailureCategory.INTERRUPTED,
                execution_stopped=True,
                finished_at=now,
            )

            task.next_retry_at = decision.retry_at
            retry_scheduled = decision.should_retry

            state = RecoveryState.EXECUTION_STOPPED

        session.add(
            ActivityLog(
                project_id=project_id,
                task_id=task.id,
                agent_id=task.assigned_agent_id,
                level=ActivityLevel.WARNING,
                event_type="recovery.completed",
                source="recovery_service",
                message="Interrupted task recovered",
                details={
                    "attempt": expected_attempt,
                    "recovery_state": state.value,
                    "run_id": run.id if run else None,
                    "execution_stopped": True,
                    "reason": reason,
                    "retry_scheduled": retry_scheduled,
                    "next_retry_at": (
                        task.next_retry_at.isoformat()
                        if task.next_retry_at
                        else None
                    ),
                },
            )
        )

        await session.flush()
        await session.commit()

        return state

    except BaseException:
        await session.rollback()
        raise
