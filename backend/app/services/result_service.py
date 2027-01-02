from enum import StrEnum

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import (
    Task,
    TaskRun,
    AgentSession,
    ActivityLog,
)
from backend.app.models.common import utc_now
from backend.app.models.enums import (
    TaskStatus,
    TaskRunStatus,
    SessionStatus,
    ActivityLevel,
)
from backend.app.services.execution_service import (
    ExecutionError,
    require_execution_claim,
)


class ExecutionOutcome(StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    BLOCKED = "blocked"


OUTCOME_MAPPING = {
    ExecutionOutcome.SUCCESS: (
        TaskRunStatus.COMPLETED,
        TaskStatus.REVIEW,
    ),
    ExecutionOutcome.FAILURE: (
        TaskRunStatus.FAILED,
        TaskStatus.FAILED,
    ),
    ExecutionOutcome.TIMEOUT: (
        TaskRunStatus.TIMED_OUT,
        TaskStatus.FAILED,
    ),
    ExecutionOutcome.CANCELLED: (
        TaskRunStatus.INTERRUPTED,
        TaskStatus.CANCELLED,
    ),
    ExecutionOutcome.INTERRUPTED: (
        TaskRunStatus.INTERRUPTED,
        TaskStatus.FAILED,
    ),
    ExecutionOutcome.BLOCKED: (
        TaskRunStatus.COMPLETED,
        TaskStatus.BLOCKED,
    ),
}


async def finalize_execution(
    session: AsyncSession,
    project_id: str,
    run_id: str,
    outcome: ExecutionOutcome,
    response: str = "",
    reason: str | None = None,
    codex_turn_id: str | None = None,
    *,
    execution_stopped: bool,
    claim_id: str | None = None,
) -> TaskRun:
    outcome = ExecutionOutcome(outcome)

    if execution_stopped is not True:
        raise ExecutionError(
            "Execution termination must be confirmed"
        )

    if session.in_transaction():
        raise ExecutionError(
            "Finalization requires a fresh session"
        )

    if session.get_bind().dialect.name != "sqlite":
        raise ExecutionError(
            "Current result service requires SQLite"
        )

    if outcome != ExecutionOutcome.SUCCESS:
        if not reason or not reason.strip():
            raise ExecutionError(
                "A reason is required for this outcome"
            )

    try:
        await session.execute(
            text("BEGIN IMMEDIATE")
        )

        run = await session.get(TaskRun, run_id)

        if run is None or run.project_id != project_id:
            raise ExecutionError(
                "Execution record does not exist"
            )

        if run.status != TaskRunStatus.RUNNING:
            raise ExecutionError(
                "Execution has already been finalized"
            )

        task = await session.get(Task, run.task_id)

        agent_session = await session.get(
            AgentSession, run.session_id
        )

        if task is None or agent_session is None:
            raise ExecutionError(
                "Execution references missing records"
            )

        if task.status != TaskStatus.RUNNING:
            raise ExecutionError("Task is not running")

        if task.attempt_count != run.attempt_number:
            raise ExecutionError(
                "Execution attempt is no longer current"
            )

        if task.assigned_agent_id != run.agent_id:
            raise ExecutionError(
                "Task assignment has changed"
            )

        claim = await require_execution_claim(session, task, claim_id)

        if agent_session.status != SessionStatus.ACTIVE:
            raise ExecutionError(
                "Agent session is not active"
            )

        if (
            codex_turn_id
            and run.codex_turn_id
            and run.codex_turn_id != codex_turn_id
        ):
            raise ExecutionError(
                "Codex turn ID does not match"
            )

        run_status, task_status = OUTCOME_MAPPING[outcome]
        now = utc_now()

        run.execution_stopped = True
        run.status = run_status
        run.response = response
        run.finished_at = now

        run.error_message = (
            reason
            if outcome in {
                ExecutionOutcome.FAILURE,
                ExecutionOutcome.TIMEOUT,
                ExecutionOutcome.INTERRUPTED,
            }
            else None
        )

        if codex_turn_id:
            run.codex_turn_id = codex_turn_id

        task.status = task_status
        task.next_retry_at = None
        task.result = response

        task.error_message = (
            reason
            if task_status == TaskStatus.FAILED
            else None
        )

        task.blocked_reason = (
            reason
            if task_status == TaskStatus.BLOCKED
            else None
        )

        task.completed_at = (
            now
            if task_status in {
                TaskStatus.FAILED,
                TaskStatus.CANCELLED,
            }
            else None
        )

        # Unsuccessful sessions must not be reused
        # until recovery has been evaluated.
        if outcome in {
            ExecutionOutcome.SUCCESS,
            ExecutionOutcome.BLOCKED,
        }:
            agent_session.status = SessionStatus.IDLE
        else:
            agent_session.status = SessionStatus.FAILED
            agent_session.closed_at = now

        agent_session.last_active_at = now

        level = (
            ActivityLevel.ERROR
            if task_status == TaskStatus.FAILED
            else ActivityLevel.WARNING
            if task_status == TaskStatus.BLOCKED
            else ActivityLevel.INFO
        )

        session.add(
            ActivityLog(
                project_id=project_id,
                task_id=task.id,
                agent_id=run.agent_id,
                level=level,
                event_type="execution.finalized",
                source="result_service",
                message="Agent execution finalized",
                details={
                    "run_id": run.id,
                    "attempt": run.attempt_number,
                    "outcome": outcome.value,
                    "execution_stopped": True,
                    "run_status": run_status.value,
                    "task_status": task_status.value,
                    **({"worker_id": claim.worker_id} if claim is not None else {}),
                },
            )
        )

        await session.flush()
        await session.commit()

        return run

    except BaseException:
        await session.rollback()
        raise
