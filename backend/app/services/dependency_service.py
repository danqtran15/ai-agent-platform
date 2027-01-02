from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import Task, TaskDependency
from backend.app.models.enums import TaskStatus
from backend.app.services.task_service import get_task, get_task_for_update


class DependencyError(ValueError):
    pass


async def list_dependencies(
    session: AsyncSession,
    project_id: str,
    task_id: str,
) -> list[TaskDependency]:
    statement = select(TaskDependency).where(
        TaskDependency.project_id == project_id,
        TaskDependency.task_id == task_id,
    )

    result = await session.scalars(statement)

    return list(result.all())


async def would_create_cycle(
    session: AsyncSession,
    project_id: str,
    task_id: str,
    depends_on_task_id: str,
) -> bool:
    statement = select(TaskDependency).where(
        TaskDependency.project_id == project_id
    )

    dependencies = (
        await session.scalars(statement)
    ).all()

    graph = {}

    for dependency in dependencies:
        graph.setdefault(
            dependency.task_id, set()
        ).add(dependency.depends_on_task_id)

    visited = set()
    stack = [depends_on_task_id]

    while stack:
        current = stack.pop()

        if current == task_id:
            return True

        if current in visited:
            continue

        visited.add(current)

        stack.extend(
            graph.get(current, set())
        )

    return False


async def add_dependency(
    session: AsyncSession,
    project_id: str,
    task_id: str,
    depends_on_task_id: str,
) -> TaskDependency:
    if task_id == depends_on_task_id:
        raise DependencyError(
            "A task cannot depend on itself"
        )

    task = await get_task_for_update(
        session, project_id, task_id
    )

    prerequisite = await get_task(
        session, project_id, depends_on_task_id
    )

    if task is None or prerequisite is None:
        raise DependencyError(
            "Both tasks must belong to the project"
        )

    if task.status not in {
        TaskStatus.PENDING,
        TaskStatus.BLOCKED,
    }:
        raise DependencyError(
            "Dependencies can only be changed "
            "for pending or blocked tasks"
        )

    existing = await session.get(
        TaskDependency,
        (
            project_id,
            task_id,
            depends_on_task_id,
        ),
    )

    if existing is not None:
        return existing

    if await would_create_cycle(
        session,
        project_id,
        task_id,
        depends_on_task_id,
    ):
        raise DependencyError(
            "Dependency would create a circular dependency"
        )

    dependency = TaskDependency(
        project_id=project_id,
        task_id=task_id,
        depends_on_task_id=depends_on_task_id,
    )

    session.add(dependency)

    await session.flush()

    return dependency


async def remove_dependency(
    session: AsyncSession,
    project_id: str,
    task_id: str,
    depends_on_task_id: str,
) -> bool:
    task = await get_task_for_update(
        session, project_id, task_id
    )

    if task is None:
        raise DependencyError("Task does not exist")

    if task.status not in {
        TaskStatus.PENDING,
        TaskStatus.BLOCKED,
    }:
        raise DependencyError(
            "Dependencies cannot be changed "
            "in the current task status"
        )

    dependency = await session.get(
        TaskDependency,
        (
            project_id,
            task_id,
            depends_on_task_id,
        ),
    )

    if dependency is None:
        return False

    await session.delete(dependency)
    await session.flush()

    return True


async def get_unfinished_dependencies(
    session: AsyncSession,
    project_id: str,
    task_id: str,
) -> list[Task]:
    statement = (
        select(Task)
        .join(
            TaskDependency,
            (
                Task.id
                == TaskDependency.depends_on_task_id
            )
            & (
                Task.project_id
                == TaskDependency.project_id
            ),
        )
        .where(
            TaskDependency.project_id == project_id,
            TaskDependency.task_id == task_id,
            Task.status != TaskStatus.COMPLETED,
        )
    )

    result = await session.scalars(statement)

    return list(result.all())


async def dependencies_satisfied(
    session: AsyncSession,
    project_id: str,
    task_id: str,
) -> bool:
    task = await get_task(
        session, project_id, task_id
    )

    if task is None:
        raise DependencyError("Task does not exist")

    unfinished = await get_unfinished_dependencies(
        session, project_id, task_id
    )

    return not unfinished
