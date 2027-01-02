from dataclasses import asdict

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import (
    ProjectPlanRecord,
    ActivityLog,
)
from backend.app.orchestrator.clarification_engine import prepare_clarifications
from backend.app.orchestrator.plan_clarifications import ClarificationServiceError, ensure_plan_clarifications
from backend.app.orchestrator.planning_history import (
    PlanningState,
    PlanVersion,
    calculate_planning_context_hash,
    load_clarification_history,
    load_planning_state,
    load_verified_plan,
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


from backend.app.orchestrator.plan_records import (
    calculate_context_hash as calculate_context_hash,
    calculate_hash as calculate_hash,
    calculate_plan_hash as calculate_plan_hash,
    canonical_json as canonical_json,
    get_latest_project_plan as get_latest_project_plan,
    get_project_plan as get_project_plan,
    list_project_plans as list_project_plans,
)


class PlanPersistenceError(ValueError):
    pass


async def persist_project_plan(
    session: AsyncSession,
    context: PlanningContext,
    plan: ProjectPlan,
    *,
    expected_state: PlanningState | None = None,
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
    base_hash = calculate_context_hash(context)
    questions = prepare_clarifications(plan).questions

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
            != base_hash
        ):
            raise PlanPersistenceError(
                "Planning context changed; regenerate plan"
            )

        require_valid_plan(
            plan,
            enabled_roles=current_context.enabled_roles,
        )

        latest = await get_latest_project_plan(session, context.project_id)
        latest_version = PlanVersion.from_record(latest) if latest is not None else None
        if expected_state is not None and expected_state.latest != latest_version:
            # Distinct model results may never overwrite a result published
            # while they were running. An identical immediate successor is a retry.
            next_version = 1 if expected_state.latest is None else expected_state.latest.version + 1
            if (
                latest is None
                or latest.version != next_version
                or latest.delegated_at is not None
                or latest.content_hash != content_hash
                or latest.context_hash != calculate_planning_context_hash(context, expected_state.history)
                or await load_clarification_history(
                    session, context.project_id, before_version=latest.version,
                ) != expected_state.history
            ):
                raise PlanPersistenceError("Planning state changed; discard stale model result")
            load_verified_plan(latest)
            if questions:
                await ensure_plan_clarifications(session, latest, questions)
            await session.commit()
            return latest

        if expected_state is not None and await session.scalar(select(ProjectPlanRecord.id).where(
            ProjectPlanRecord.project_id == context.project_id,
            ProjectPlanRecord.delegated_at.is_not(None),
        ).limit(1)) is not None:
            raise PlanPersistenceError("Project already has a delegated plan")

        state = await load_planning_state(session, current_context, latest, repair_missing=True)
        if expected_state is not None and state != expected_state:
            raise PlanPersistenceError("Planning state changed; discard stale model result")

        context_hash = calculate_planning_context_hash(current_context, state.history)
        if (
            latest is not None
            and latest.content_hash == content_hash
            and latest.context_hash == context_hash
        ):
            await session.commit()
            return latest

        if state.waiting is not None:
            raise PlanPersistenceError("Latest project plan has unresolved clarification questions")
        if state.history and expected_state is None:
            raise PlanPersistenceError("Replanning requires a verified planning state")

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
            raise PlanPersistenceError("Cannot reuse a historical project plan as the latest version")

        record = ProjectPlanRecord(
            project_id=context.project_id,
            manager_agent_id=(
                current_context.project_manager.agent_id
            ),
            version=1 if latest is None else latest.version + 1,
            status=plan.status.value,
            schema_version=plan.schema_version,
            content=content,
            content_hash=content_hash,
            context_hash=context_hash,
        )

        session.add(record)
        await session.flush()

        if questions:
            await ensure_plan_clarifications(session, record, questions)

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
                    "base_context_hash": base_hash,
                    "task_count": len(plan.tasks),
                    "clarification_count": len(
                        plan.clarifications
                    ),
                    "clarification_sources": [
                        {
                            **asdict(round_.source),
                            "approval_ids": [decision.approval_id for decision in round_.decisions],
                            "supersession_event_id": round_.supersession_event_id,
                        }
                        for round_ in state.history
                    ],
                },
            )
        )

        await session.flush()
        await session.commit()

        return record

    except ClarificationServiceError as exc:
        await session.rollback()
        raise PlanPersistenceError(str(exc)) from exc
    except BaseException:
        await session.rollback()
        raise
