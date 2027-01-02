from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import ProjectPlanRecord
from backend.app.orchestrator.clarification_engine import PendingClarification, prepare_clarifications
from backend.app.orchestrator.plan_clarifications import (
    ClarificationCreationResult as ClarificationCreationResult,
    ClarificationServiceError as ClarificationServiceError,
    clarification_context as clarification_context,
    ensure_plan_clarifications,
    list_plan_clarifications as list_plan_clarifications,
    validate_clarification_mapping as validate_clarification_mapping,
)
from backend.app.orchestrator.plan_records import (
    calculate_hash,
    calculate_plan_hash,
    get_latest_project_plan,
    get_project_plan,
)
from backend.app.orchestrator.plan_validator import PlanValidationError, require_valid_plan
from backend.app.orchestrator.planning_models import PlanStatus, ProjectPlan
from backend.app.orchestrator.planning_history import (
    calculate_planning_context_hash,
    get_supersession_event,
    load_clarification_history,
)
from backend.app.orchestrator.project_intake import ProjectIntakeError, build_planning_context


async def load_current_clarification_plan(
    session: AsyncSession,
    project_id: str,
    plan_id: str,
) -> tuple[
    ProjectPlanRecord,
    tuple[PendingClarification, ...],
]:

    record = await get_project_plan(
        session,
        project_id,
        plan_id,
    )

    if record is None:
        raise ClarificationServiceError(
            "Project plan does not exist"
        )

    if record.status != PlanStatus.NEEDS_CLARIFICATION.value:
        raise ClarificationServiceError(
            "Plan does not require clarification"
        )

    latest = await get_latest_project_plan(
        session,
        project_id,
    )

    if latest is None or latest.id != plan_id:
        raise ClarificationServiceError(
            "Only the latest project plan can request clarification"
        )

    if await get_supersession_event(session, record) is not None:
        raise ClarificationServiceError("Clarification plan has been authorized for supersession")

    delegated = await session.scalar(
        select(ProjectPlanRecord.id)
        .where(
            ProjectPlanRecord.project_id == project_id,
            ProjectPlanRecord.delegated_at.is_not(None),
        )
        .limit(1)
    )

    if delegated is not None:
        raise ClarificationServiceError(
            "Project already has a delegated plan"
        )

    try:
        plan = ProjectPlan.model_validate(
            record.content
        )

        require_valid_plan(plan)

        context = await build_planning_context(
            session,
            project_id,
        )

        require_valid_plan(
            plan,
            enabled_roles=context.enabled_roles,
        )

    except (
        ValidationError,
        PlanValidationError,
        ProjectIntakeError,
    ) as exc:
        raise ClarificationServiceError(
            "Stored plan or planning context is invalid"
        ) from exc

    if (
        plan.status != PlanStatus.NEEDS_CLARIFICATION
        or record.schema_version != plan.schema_version
        or calculate_hash(record.content)
        != record.content_hash
        or calculate_plan_hash(plan)
        != record.content_hash
    ):
        raise ClarificationServiceError(
            "Stored project plan integrity check failed"
        )

    history = await load_clarification_history(session, project_id, before_version=record.version)
    if calculate_planning_context_hash(context, history) != record.context_hash:
        raise ClarificationServiceError(
            "Planning context changed; regenerate plan"
        )

    if (
        context.project_manager.agent_id
        != record.manager_agent_id
    ):
        raise ClarificationServiceError(
            "Project Manager ownership changed"
        )

    clarification = prepare_clarifications(plan)

    if not clarification.questions:
        raise ClarificationServiceError(
            "No clarification questions are available"
        )

    return record, clarification.questions


async def persist_plan_clarifications(
    session: AsyncSession,
    project_id: str,
    plan_id: str,
) -> ClarificationCreationResult:

    if session.in_transaction():
        raise ClarificationServiceError(
            "Clarification persistence requires a fresh session"
        )

    if session.get_bind().dialect.name != "sqlite":
        raise ClarificationServiceError(
            "Clarification persistence currently requires SQLite"
        )

    try:
        await session.execute(
            text("BEGIN IMMEDIATE")
        )

        record, questions = (
            await load_current_clarification_plan(
                session,
                project_id,
                plan_id,
            )
        )

        result = await ensure_plan_clarifications(session, record, questions)
        await session.commit()
        return result

    except BaseException:
        await session.rollback()
        raise
