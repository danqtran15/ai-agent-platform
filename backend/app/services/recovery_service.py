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
