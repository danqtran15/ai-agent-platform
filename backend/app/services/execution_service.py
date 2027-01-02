from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.settings import settings
from backend.app.models import (
    Project,
    Agent,
    Task,
    AgentSession,
    TaskRun,
    ActivityLog,
    WorkerClaim,
)
from backend.app.models.common import utc_now
from backend.app.models.enums import (
    TaskStatus,
    TaskRunStatus,
    SessionStatus,
    ActivityLevel,
)
from backend.app.services.workspace_service import (
    validate_project_workspace,
)
from backend.app.services.task_service import get_task_for_update


class ExecutionError(RuntimeError):
    pass


async def require_execution_claim(
    session: AsyncSession,
    task: Task,
    claim_id: str | None,
) -> WorkerClaim | None:
    """Verify the claim while the caller holds the execution write transaction."""
    claim = await session.scalar(
        select(WorkerClaim)
        .where(WorkerClaim.project_id == task.project_id, WorkerClaim.task_id == task.id)
        .order_by(WorkerClaim.attempt_number.desc())
        .limit(1)
    )
    if claim is None and claim_id is None:
        return None
    if (
        claim is None
        or claim.attempt_number != task.attempt_count
        or claim.id != claim_id
        or claim.agent_id != task.assigned_agent_id
    ):
        raise ExecutionError("Worker claim does not match the current task attempt")
    return claim


async def register_agent_session(
    session: AsyncSession,
    project_id: str,
    agent_id: str,
    codex_thread_id: str,
) -> AgentSession:
    project = await session.get(Project, project_id)
    agent = await session.get(Agent, agent_id)

    if project is None:
        raise ExecutionError("Project does not exist")

    if agent is None or agent.project_id != project_id:
        raise ExecutionError(
            "Agent does not belong to this project"
        )

    if not agent.enabled:
        raise ExecutionError("Agent is disabled")

    if not codex_thread_id.strip():
        raise ExecutionError("Codex thread ID is required")

    validate_project_workspace(
        project_id,
        project.workspace_path,
    )

    existing = await session.scalar(
        select(AgentSession).where(
            AgentSession.codex_thread_id == codex_thread_id
        )
    )

    if existing is not None:
        if (
            existing.project_id != project_id
            or existing.agent_id != agent_id
        ):
            raise ExecutionError(
                "Codex thread belongs to another agent"
            )

        if existing.status in {
            SessionStatus.CLOSED,
            SessionStatus.FAILED,
        }:
            raise ExecutionError(
                "Session is no longer available"
            )

        return existing

    agent_session = AgentSession(
        project_id=project_id,
        agent_id=agent_id,
        codex_thread_id=codex_thread_id,
        workspace_path=project.workspace_path,
        status=SessionStatus.IDLE,
    )

    session.add(agent_session)
    await session.flush()

    return agent_session


async def create_task_run(
    session: AsyncSession,
    project_id: str,
    task_id: str,
    session_id: str,
    prompt: str,
    *,
    claim_id: str | None = None,
) -> TaskRun:
    if not prompt.strip():
        raise ExecutionError("Execution prompt is required")

    task = await get_task_for_update(session, project_id, task_id)
    if task is None:
        raise ExecutionError("Task does not exist")

    if task.status != TaskStatus.RUNNING:
        raise ExecutionError(
            "Task must be claimed before execution"
        )

    if task.attempt_count < 1:
        raise ExecutionError("Invalid attempt number")

    claim = await require_execution_claim(session, task, claim_id)
    if claim is not None and not settings.automatic_execution_enabled:
        raise ExecutionError("Automatic execution is disabled")

    agent_session = await session.get(
        AgentSession, session_id, populate_existing=True,
    )

    if agent_session is None:
        raise ExecutionError("Agent session does not exist")

    if (
        agent_session.project_id != project_id
        or agent_session.agent_id != task.assigned_agent_id
    ):
        raise ExecutionError(
            "Session does not match assigned agent"
        )

    if agent_session.status != SessionStatus.IDLE:
        raise ExecutionError("Agent session is not idle")

    existing = await session.scalar(
        select(TaskRun).where(
            TaskRun.task_id == task.id,
            TaskRun.attempt_number == task.attempt_count,
        )
    )

    if existing is not None:
        raise ExecutionError(
            "Execution attempt already exists"
        )

    run = TaskRun(
        project_id=project_id,
        task_id=task.id,
        agent_id=task.assigned_agent_id,
        session_id=session_id,
        attempt_number=task.attempt_count,
        status=TaskRunStatus.RUNNING,
        prompt=prompt,
    )

    agent_session.status = SessionStatus.ACTIVE
    agent_session.last_active_at = utc_now()

    session.add(run)
    await session.flush()

    session.add(
        ActivityLog(
            project_id=project_id,
            task_id=task.id,
            agent_id=task.assigned_agent_id,
            level=ActivityLevel.INFO,
            event_type="execution.started",
            source="execution_service",
            message="Agent execution record created",
            details={
                "run_id": run.id,
                "attempt": run.attempt_number,
                **({"worker_id": claim.worker_id} if claim is not None else {}),
            },
        )
    )

    await session.flush()

    return run


async def get_task_runs(
    session: AsyncSession,
    project_id: str,
    task_id: str,
) -> list[TaskRun]:
    statement = (
        select(TaskRun)
        .where(
            TaskRun.project_id == project_id,
            TaskRun.task_id == task_id,
        )
        .order_by(TaskRun.attempt_number)
    )

    result = await session.scalars(statement)

    return list(result.all())
