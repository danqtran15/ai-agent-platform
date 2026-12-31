from sqlalchemy import case, select, exists
from sqlalchemy.orm import aliased
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import (
    Task,
    Agent,
    Project,
    TaskDependency,
)
from backend.app.models.enums import (
    TaskStatus,
    TaskPriority,
    ProjectStatus,
)


PRIORITY_ORDER = {
    TaskPriority.CRITICAL: 0,
    TaskPriority.HIGH: 1,
    TaskPriority.NORMAL: 2,
    TaskPriority.LOW: 3,
}


async def list_eligible_tasks(
    session: AsyncSession,
    project_id: str | None = None,
    limit: int = 100,
) -> list[Task]:
    if not 1 <= limit <= 1000:
        raise ValueError(
            "Limit must be between 1 and 1000"
        )

    prerequisite = aliased(Task)
    active_task = aliased(Task)

    unfinished_dependency = (
        select(TaskDependency.task_id)
        .join(
            prerequisite,
            (
                prerequisite.id
                == TaskDependency.depends_on_task_id
            )
            & (
                prerequisite.project_id
                == TaskDependency.project_id
            ),
        )
        .where(
            TaskDependency.project_id
            == Task.project_id,
            TaskDependency.task_id == Task.id,
            prerequisite.status
            != TaskStatus.COMPLETED,
        )
        .correlate(Task)
    )

    agent_busy = (
        select(active_task.id)
        .where(
            active_task.assigned_agent_id
            == Task.assigned_agent_id,
            active_task.project_id
            == Task.project_id,
            active_task.status
            == TaskStatus.RUNNING,
        )
        .correlate(Task)
    )

    priority_rank = case(
        PRIORITY_ORDER,
        value=Task.priority,
        else_=99,
    )

    statement = (
        select(Task)
        .join(
            Agent,
            (Agent.id == Task.assigned_agent_id)
            & (Agent.project_id == Task.project_id),
        )
        .join(
            Project,
            Project.id == Task.project_id,
        )
        .where(
            Task.status == TaskStatus.QUEUED,
            Agent.enabled.is_(True),
            Project.status == ProjectStatus.ACTIVE,
            Task.attempt_count < Task.max_retries + 1,
            ~exists(unfinished_dependency),
            ~exists(agent_busy),
        )
        .order_by(
            priority_rank,
            Task.created_at,
            Task.id,
        )
        .limit(limit)
    )

    if project_id is not None:
        statement = statement.where(
            Task.project_id == project_id
        )

    result = await session.scalars(statement)

    return list(result.all())
