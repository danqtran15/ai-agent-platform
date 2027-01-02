from dataclasses import dataclass

from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import (
    ActivityLog,
    ProjectPlanRecord,
    Task,
)
from backend.app.models.common import utc_now

from backend.app.orchestrator.planning_models import (
    PlanStatus,
    ProjectPlan,
)
from backend.app.orchestrator.plan_validator import (
    PlanValidationError,
    require_valid_plan,
)
from backend.app.orchestrator.project_intake import (
    ProjectIntakeError,
    build_planning_context,
)
from backend.app.orchestrator.plan_records import (
    calculate_hash,
    calculate_plan_hash,
    get_latest_project_plan,
    get_project_plan,
)
from backend.app.orchestrator.plan_clarifications import ClarificationServiceError
from backend.app.orchestrator.planning_history import (
    calculate_planning_context_hash,
    load_clarification_history,
)
from backend.app.services.task_service import create_task
from backend.app.services.dependency_service import (
    add_dependency,
)


class PlanDelegationError(ValueError):
    pass


@dataclass(frozen=True)
class DelegationResult:
    project_id: str
    plan_id: str
    task_ids: dict[str, str]
    created: bool

    @property
    def task_count(self) -> int:
        return len(self.task_ids)


async def delegate_project_plan(
    session: AsyncSession,
    project_id: str,
    plan_id: str,
) -> DelegationResult:

    if session.in_transaction():
        raise PlanDelegationError(
            "Plan delegation requires a fresh session"
        )

    if session.get_bind().dialect.name != "sqlite":
        raise PlanDelegationError(
            "Plan delegation currently requires SQLite"
        )

    try:
        await session.execute(text("BEGIN IMMEDIATE"))

        record = await get_project_plan(
            session,
            project_id,
            plan_id,
        )

        if record is None:
            raise PlanDelegationError(
                "Project plan does not exist"
            )

        if record.status != PlanStatus.READY.value:
            raise PlanDelegationError(
                "Only ready plans can be delegated"
            )

        try:
            plan = ProjectPlan.model_validate(
                record.content
            )
            valid = require_valid_plan(plan)
        except (ValidationError, PlanValidationError) as exc:
            raise PlanDelegationError(
                "Stored project plan is invalid"
            ) from exc

        if (
            plan.status != PlanStatus.READY
            or record.schema_version != plan.schema_version
            or calculate_hash(record.content)
            != record.content_hash
            or calculate_plan_hash(plan)
            != record.content_hash
        ):
            raise PlanDelegationError(
                "Stored project plan integrity check failed"
            )

        existing_tasks = (
            await session.scalars(
                select(Task).where(
                    Task.project_id == project_id,
                    Task.plan_id == plan_id,
                )
            )
        ).all()

        if record.delegated_at is not None:
            existing_mapping = {
                task.plan_task_reference: task.id
                for task in existing_tasks
            }

            if (
                len(existing_tasks) != len(plan.tasks)
                or set(existing_mapping)
                != set(valid.execution_order)
            ):
                raise PlanDelegationError(
                    "Existing delegated task mapping is inconsistent"
                )

            result = DelegationResult(
                project_id=project_id,
                plan_id=plan_id,
                task_ids={
                    reference: existing_mapping[reference]
                    for reference in valid.execution_order
                },
                created=False,
            )

            await session.commit()
            return result

        if existing_tasks:
            raise PlanDelegationError(
                "Undelegated plan already contains linked tasks"
            )

        delegated_plan = await session.scalar(
            select(ProjectPlanRecord).where(
                ProjectPlanRecord.project_id == project_id,
                ProjectPlanRecord.delegated_at.is_not(None),
            )
        )

        if delegated_plan is not None:
            raise PlanDelegationError(
                "A different plan has already been delegated"
            )

        latest = await get_latest_project_plan(
            session,
            project_id,
        )

        if latest is None or latest.id != plan_id:
            raise PlanDelegationError(
                "Only the latest project plan can be delegated"
            )

        try:
            context = await build_planning_context(
                session,
                project_id,
            )
        except ProjectIntakeError as exc:
            raise PlanDelegationError(str(exc)) from exc

        try:
            history = await load_clarification_history(session, project_id, before_version=record.version)
        except ClarificationServiceError as exc:
            raise PlanDelegationError(str(exc)) from exc
        if calculate_planning_context_hash(context, history) != record.context_hash:
            raise PlanDelegationError(
                "Planning context changed; regenerate plan"
            )

        if (
            context.project_manager.agent_id
            != record.manager_agent_id
        ):
            raise PlanDelegationError(
                "Project Manager ownership changed"
            )

        try:
            valid = require_valid_plan(
                plan,
                enabled_roles=context.enabled_roles,
            )
        except PlanValidationError as exc:
            raise PlanDelegationError(
                "Plan is invalid for the current agents"
            ) from exc

        agents_by_role = {
            agent.role: agent.agent_id
            for agent in context.available_agents
        }

        tasks_by_reference = {
            task.reference_id: task
            for task in plan.tasks
        }

        task_ids = {}

        for reference in valid.execution_order:
            planned = tasks_by_reference[reference]

            task = await create_task(
                session,
                project_id=project_id,
                title=planned.title,
                description=planned.description,
                instructions=planned.instructions,
                acceptance_criteria="\n".join(
                    planned.acceptance_criteria
                ),
                assigned_agent_id=agents_by_role[
                    planned.assigned_role
                ],
                priority=planned.priority,
            )

            task.plan_id = plan_id
            task.plan_task_reference = reference

            task_ids[reference] = task.id

        await session.flush()

        dependency_count = 0

        for reference in valid.execution_order:
            planned = tasks_by_reference[reference]

            for dependency in planned.dependencies:
                await add_dependency(
                    session,
                    project_id,
                    task_ids[reference],
                    task_ids[dependency],
                )

                dependency_count += 1

        record.delegated_at = utc_now()

        session.add(
            ActivityLog(
                project_id=project_id,
                agent_id=record.manager_agent_id,
                event_type="plan.delegated",
                source="plan_delegation",
                message="Project plan delegated successfully",
                details={
                    "plan_id": plan_id,
                    "version": record.version,
                    "task_count": len(task_ids),
                    "dependency_count": dependency_count,
                    "task_ids": task_ids,
                },
            )
        )

        await session.flush()
        await session.commit()

        return DelegationResult(
            project_id=project_id,
            plan_id=plan_id,
            task_ids=task_ids,
            created=True,
        )

    except BaseException:
        await session.rollback()
        raise
