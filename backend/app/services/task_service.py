from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.task_lifecycle import (
    validate_transition,
    TaskTransitionError,
)
from backend.app.models import (
    Project,
    Agent,
    Task,
    ActivityLog,
)
from backend.app.models.common import utc_now
from backend.app.models.enums import (
    TaskStatus,
    TaskPriority,
    ActivityLevel,
)


from backend.app.services.retry_guard import (
    RetryGuardError,
    validate_previous_execution,
    validate_manual_retry,
)


class TaskError(ValueError):
    pass


async def get_task(
    session: AsyncSession,
    project_id: str,
    task_id: str,
) -> Task | None:
    statement = select(Task).where(
        Task.project_id == project_id,
        Task.id == task_id,
    )

    return await session.scalar(statement)


async def get_task_for_update(
    session: AsyncSession,
    project_id: str,
    task_id: str,
) -> Task | None:
    """Reserve the SQLite write transaction before checking mutable task state."""
    await session.flush()
    await session.execute(
        update(Task)
        .where(Task.project_id == project_id, Task.id == task_id)
        .values(attempt_count=Task.attempt_count, updated_at=Task.updated_at)
        .execution_options(synchronize_session=False)
    )
    return await session.scalar(
        select(Task)
        .where(Task.project_id == project_id, Task.id == task_id)
        .execution_options(populate_existing=True)
    )


async def list_project_tasks(
    session: AsyncSession,
    project_id: str,
) -> list[Task]:
    statement = (
        select(Task)
        .where(Task.project_id == project_id)
        .order_by(Task.created_at, Task.id)
    )

    result = await session.scalars(statement)

    return list(result.all())


async def validate_agent_assignment(
    session: AsyncSession,
    project_id: str,
    agent_id: str,
) -> Agent:
    statement = select(Agent).where(
        Agent.project_id == project_id,
        Agent.id == agent_id,
    )

    agent = await session.scalar(statement)

    if agent is None:
        raise TaskError(
            "Agent does not belong to this project"
        )

    if not agent.enabled:
        raise TaskError("Agent is disabled")

    return agent


async def create_task(
    session: AsyncSession,
    project_id: str,
    title: str,
    description: str = "",
    instructions: str = "",
    acceptance_criteria: str = "",
    assigned_agent_id: str | None = None,
    priority: TaskPriority = TaskPriority.NORMAL,
    max_retries: int = 2,
) -> Task:
    title = title.strip()

    if not title or len(title) > 250:
        raise TaskError(
            "Task title must contain 1-250 characters"
        )

    if max_retries < 0:
        raise TaskError(
            "Maximum retries cannot be negative"
        )

    project = await session.get(Project, project_id)

    if project is None:
        raise TaskError("Project does not exist")

    if assigned_agent_id is not None:
        await validate_agent_assignment(
            session,
            project_id,
            assigned_agent_id,
        )

    task = Task(
        project_id=project_id,
        assigned_agent_id=assigned_agent_id,
        title=title,
        description=description.strip(),
        instructions=instructions.strip(),
        acceptance_criteria=acceptance_criteria.strip(),
        priority=TaskPriority(priority),
        status=TaskStatus.PENDING,
        max_retries=max_retries,
    )

    session.add(task)
    await session.flush()

    session.add(
        ActivityLog(
            project_id=project_id,
            task_id=task.id,
            level=ActivityLevel.INFO,
            event_type="task.created",
            source="task_service",
            message="Task created",
            details={
                "title": task.title,
                "priority": task.priority.value,
            },
        )
    )

    await session.flush()

    return task


async def assign_task(
    session: AsyncSession,
    project_id: str,
    task_id: str,
    agent_id: str,
) -> Task:
    task = await get_task_for_update(
        session,
        project_id,
        task_id,
    )

    if task is None:
        raise TaskError("Task does not exist")

    if task.status not in {
        TaskStatus.PENDING,
        TaskStatus.BLOCKED,
        TaskStatus.FAILED,
    }:
        raise TaskError(
            "Task cannot be reassigned in its current status"
        )

    await validate_agent_assignment(
        session,
        project_id,
        agent_id,
    )

    try:
        await validate_previous_execution(
            session,
            task,
        )
    except RetryGuardError as exc:
        raise TaskError(str(exc)) from exc

    if task.next_retry_at is not None:
        raise TaskError(
            "Cannot reassign a task with a scheduled retry"
        )

    task.assigned_agent_id = agent_id

    session.add(
        ActivityLog(
            project_id=project_id,
            task_id=task.id,
            agent_id=agent_id,
            event_type="task.assigned",
            source="task_service",
            message="Task assigned to agent",
        )
    )

    await session.flush()

    return task


async def transition_task(
    session: AsyncSession,
    project_id: str,
    task_id: str,
    target: TaskStatus,
    reason: str | None = None,
) -> Task:
    task = await get_task_for_update(
        session,
        project_id,
        task_id,
    )

    if task is None:
        raise TaskError("Task does not exist")

    target = TaskStatus(target)
    previous = task.status

    validate_transition(previous, target)

    if target == TaskStatus.QUEUED:
        if task.assigned_agent_id is None:
            raise TaskError(
                "Task must have an assigned agent"
            )

        await validate_agent_assignment(
            session,
            project_id,
            task.assigned_agent_id,
        )

        try:
            await validate_manual_retry(
                session,
                task,
            )
        except RetryGuardError as exc:
            raise TaskError(str(exc)) from exc

    if target == TaskStatus.RUNNING:
        raise TaskTransitionError(
            "Running tasks must be claimed by the scheduler"
        )

    if previous == TaskStatus.RUNNING:
        raise TaskTransitionError(
            "Active execution must be finalized "
            "by the execution service"
        )

    if target in {
        TaskStatus.BLOCKED,
        TaskStatus.FAILED,
    } and not (reason and reason.strip()):
        raise TaskError(
            "A reason is required for this status"
        )

    task.status = target
    task.next_retry_at = None

    task.blocked_reason = (
        reason if target == TaskStatus.BLOCKED else None
    )

    task.error_message = (
        reason if target == TaskStatus.FAILED else None
    )

    if target in {
        TaskStatus.COMPLETED,
        TaskStatus.CANCELLED,
        TaskStatus.FAILED,
    }:
        task.completed_at = utc_now()

    elif target == TaskStatus.QUEUED:
        task.completed_at = None
        task.started_at = None

    session.add(
        ActivityLog(
            project_id=project_id,
            task_id=task.id,
            level=ActivityLevel.INFO,
            event_type="task.status_changed",
            source="task_service",
            message=(
                f"Task changed from {previous.value} "
                f"to {target.value}"
            ),
            details={
                "previous_status": previous.value,
                "new_status": target.value,
            },
        )
    )

    await session.flush()

    return task
