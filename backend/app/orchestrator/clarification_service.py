from dataclasses import dataclass

from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import (
    ActivityLog,
    Approval,
    ProjectPlanRecord,
)

from backend.app.models.enums import ApprovalStatus

from backend.app.orchestrator.clarification_engine import (
    PendingClarification,
    prepare_clarifications,
)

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

from backend.app.orchestrator.plan_persistence import (
    calculate_context_hash,
    calculate_hash,
    calculate_plan_hash,
    canonical_json,
    get_latest_project_plan,
    get_project_plan,
)


class ClarificationServiceError(ValueError):
    pass


@dataclass(frozen=True)
class ClarificationCreationResult:
    project_id: str
    plan_id: str
    approval_ids: dict[str, str]
    created: bool

    @property
    def question_count(self) -> int:
        return len(self.approval_ids)


def clarification_context(
    record: ProjectPlanRecord,
    question: PendingClarification,
) -> str:

    return canonical_json(
        {
            "plan_version": record.version,
            "plan_content_hash": record.content_hash,
            "plan_context_hash": record.context_hash,
            "reference_id": question.reference_id,
            "category": question.category.value,
            "reason": question.reason,
            "options": list(question.options),
        }
    )


async def list_plan_clarifications(
    session: AsyncSession,
    project_id: str,
    plan_id: str,
) -> list[Approval]:

    record = await get_project_plan(
        session,
        project_id,
        plan_id,
    )

    if record is None:
        raise ClarificationServiceError(
            "Project plan does not exist"
        )

    result = await session.scalars(
        select(Approval)
        .where(
            Approval.project_id == project_id,
            Approval.plan_id == plan_id,
        )
        .order_by(
            Approval.plan_question_reference
        )
    )

    return list(result.all())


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

    if calculate_context_hash(context) != record.context_hash:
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


def validate_clarification_mapping(
    record: ProjectPlanRecord,
    questions: tuple[PendingClarification, ...],
    existing: list[Approval],
) -> dict[str, Approval]:

    by_reference = {
        item.plan_question_reference: item
        for item in existing
    }

    expected_references = {
        question.reference_id
        for question in questions
    }

    if (
        len(existing) != len(questions)
        or set(by_reference) != expected_references
    ):
        raise ClarificationServiceError(
            "Existing clarification mapping is inconsistent"
        )

    for question in questions:
        item = by_reference[question.reference_id]

        if (
            item.project_id != record.project_id
            or item.plan_id != record.id
            or item.requested_by_agent_id
            != record.manager_agent_id
            or item.task_id is not None
            or item.approval_type != question.approval_type
            or item.title != question.title
            or item.question != question.question
            or item.recommendation != question.recommendation
            or item.context
            != clarification_context(record, question)
        ):
            raise ClarificationServiceError(
                "Existing clarification content is inconsistent"
            )

    return by_reference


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

        existing = await list_plan_clarifications(
            session,
            project_id,
            plan_id,
        )

        if existing:
            by_reference = validate_clarification_mapping(
                record,
                questions,
                existing,
            )

            result = ClarificationCreationResult(
                project_id=project_id,
                plan_id=plan_id,
                approval_ids={
                    question.reference_id:
                        by_reference[
                            question.reference_id
                        ].id
                    for question in questions
                },
                created=False,
            )

            await session.commit()

            return result

        approvals = []

        for question in questions:

            approval = Approval(
                project_id=project_id,
                requested_by_agent_id=record.manager_agent_id,
                task_id=None,
                plan_id=plan_id,
                plan_question_reference=question.reference_id,
                approval_type=question.approval_type,
                status=ApprovalStatus.PENDING,
                title=question.title,
                question=question.question,
                recommendation=question.recommendation,
                context=clarification_context(
                    record,
                    question,
                ),
            )

            session.add(approval)
            approvals.append(approval)

        await session.flush()

        approval_ids = {
            item.plan_question_reference: item.id
            for item in approvals
        }

        session.add(
            ActivityLog(
                project_id=project_id,
                agent_id=record.manager_agent_id,
                event_type="clarifications.created",
                source="clarification_service",
                message="Project clarification questions saved",
                details={
                    "plan_id": plan_id,
                    "plan_version": record.version,
                    "question_count": len(approvals),
                    "approval_ids": approval_ids,
                },
            )
        )

        await session.flush()

        result = ClarificationCreationResult(
            project_id=project_id,
            plan_id=plan_id,
            approval_ids=approval_ids,
            created=True,
        )

        await session.commit()

        return result

    except BaseException:
        await session.rollback()
        raise
