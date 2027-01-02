import hashlib
import json
from dataclasses import asdict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import ProjectPlanRecord
from backend.app.orchestrator.planning_models import ProjectPlan
from backend.app.orchestrator.project_intake import PlanningContext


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
