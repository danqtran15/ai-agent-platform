import hashlib
import json

from dataclasses import asdict

from sqlalchemy import select, func, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import (
    ProjectPlanRecord,
    ActivityLog,
)

from backend.app.orchestrator.project_intake import (
    PlanningContext,
    build_planning_context,
)

from backend.app.orchestrator.planning_models import (
    ProjectPlan,
)

from backend.app.orchestrator.plan_validator import (
    require_valid_plan,
)


class PlanPersistenceError(ValueError):
    pass


def canonical_json(value) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def calculate_hash(value) -> str:
    return hashlib.sha256(
        canonical_json(value).encode("utf-8")
    ).hexdigest()


def calculate_context_hash(
    context: PlanningContext,
) -> str:

    data = asdict(context)

    data["available_agents"] = sorted(
        data["available_agents"],
        key=lambda agent: agent["role"],
    )

    return calculate_hash(data)


def calculate_plan_hash(
    plan: ProjectPlan,
) -> str:

    return calculate_hash(
        plan.model_dump(mode="json")
    )


async def list_project_plans(
    session: AsyncSession,
    project_id: str,
) -> list[ProjectPlanRecord]:

    result = await session.scalars(
        select(ProjectPlanRecord)
        .where(
            ProjectPlanRecord.project_id == project_id
        )
        .order_by(
            ProjectPlanRecord.version.desc()
        )
    )

    return list(result.all())


async def get_project_plan(
    session: AsyncSession,
    project_id: str,
    plan_id: str,
) -> ProjectPlanRecord | None:

    return await session.scalar(
        select(ProjectPlanRecord).where(
            ProjectPlanRecord.project_id == project_id,
            ProjectPlanRecord.id == plan_id,
        )
    )


async def get_latest_project_plan(
    session: AsyncSession,
    project_id: str,
) -> ProjectPlanRecord | None:

    return await session.scalar(
        select(ProjectPlanRecord)
        .where(
            ProjectPlanRecord.project_id == project_id
        )
        .order_by(
            ProjectPlanRecord.version.desc()
        )
        .limit(1)
    )


async def persist_project_plan(
    session: AsyncSession,
    context: PlanningContext,
    plan: ProjectPlan,
) -> ProjectPlanRecord:

    if session.in_transaction():
        raise PlanPersistenceError(
            "Plan persistence requires a fresh session"
        )

    if session.get_bind().dialect.name != "sqlite":
        raise PlanPersistenceError(
            "Plan persistence currently requires SQLite"
        )

    # Reconstruct the plan to validate its current content.
    plan = ProjectPlan.model_validate(
        plan.model_dump(mode="json")
    )

    require_valid_plan(
        plan,
        enabled_roles=context.enabled_roles,
    )

    content = plan.model_dump(mode="json")
    content_hash = calculate_plan_hash(plan)
    context_hash = calculate_context_hash(context)

    try:
        await session.execute(
            text("BEGIN IMMEDIATE")
        )

        current_context = await build_planning_context(
            session,
            context.project_id,
        )

        if (
            calculate_context_hash(current_context)
            != context_hash
        ):
            raise PlanPersistenceError(
                "Planning context changed; regenerate plan"
            )

        require_valid_plan(
            plan,
            enabled_roles=current_context.enabled_roles,
        )

        existing = await session.scalar(
            select(ProjectPlanRecord).where(
                ProjectPlanRecord.project_id
                == context.project_id,
                ProjectPlanRecord.content_hash
                == content_hash,
                ProjectPlanRecord.context_hash
                == context_hash,
            )
        )

        if existing is not None:
            await session.commit()
            return existing

        previous_version = await session.scalar(
            select(
                func.max(ProjectPlanRecord.version)
            ).where(
                ProjectPlanRecord.project_id
                == context.project_id
            )
        )

        record = ProjectPlanRecord(
            project_id=context.project_id,
            manager_agent_id=(
                current_context.project_manager.agent_id
            ),
            version=(previous_version or 0) + 1,
            status=plan.status.value,
            schema_version=plan.schema_version,
            content=content,
            content_hash=content_hash,
            context_hash=context_hash,
        )

        session.add(record)
        await session.flush()

        session.add(
            ActivityLog(
                project_id=context.project_id,
                agent_id=record.manager_agent_id,
                event_type="plan.persisted",
                source="plan_persistence",
                message="Project plan saved",
                details={
                    "plan_id": record.id,
                    "version": record.version,
                    "status": record.status,
                    "task_count": len(plan.tasks),
                    "clarification_count": len(
                        plan.clarifications
                    ),
                },
            )
        )

        await session.flush()
        await session.commit()

        return record

    except BaseException:
        await session.rollback()
        raise
