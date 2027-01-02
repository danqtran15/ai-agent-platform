from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import ActivityLog, Approval, ProjectPlanRecord
from backend.app.models.enums import ApprovalStatus
from backend.app.orchestrator.clarification_engine import PendingClarification
from backend.app.orchestrator.plan_records import canonical_json, get_project_plan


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


MAX_RESPONSE_LENGTH = 10000
MAX_RESPONDER_LENGTH = 100


@dataclass(frozen=True)
class ClarificationProgress:
    question_count: int
    pending_count: int
    answered_count: int
    cancelled_count: int

    @property
    def ready_to_replan(self) -> bool:
        return (
            self.question_count > 0
            and self.answered_count == self.question_count
            and self.pending_count == 0
            and self.cancelled_count == 0
        )


def validate_response_text(
    response: str,
    resolved_by: str,
) -> tuple[str, str]:

    if not isinstance(response, str):
        raise ClarificationServiceError(
            "Clarification response must be text"
        )

    if not isinstance(resolved_by, str):
        raise ClarificationServiceError(
            "Responder identity must be text"
        )

    response = response.strip()
    resolved_by = resolved_by.strip()

    if not response:
        raise ClarificationServiceError(
            "Clarification response cannot be empty"
        )

    if len(response) > MAX_RESPONSE_LENGTH:
        raise ClarificationServiceError(
            "Clarification response exceeds maximum length"
        )

    if not resolved_by:
        raise ClarificationServiceError(
            "Responder identity cannot be empty"
        )

    if len(resolved_by) > MAX_RESPONDER_LENGTH:
        raise ClarificationServiceError(
            "Responder identity exceeds maximum length"
        )

    return response, resolved_by


def calculate_clarification_progress(
    approvals: list[Approval],
) -> ClarificationProgress:

    pending = 0
    answered = 0
    cancelled = 0

    for approval in approvals:

        if approval.status == ApprovalStatus.PENDING:

            if (
                approval.response is not None
                or approval.resolved_by is not None
                or approval.resolved_at is not None
            ):
                raise ClarificationServiceError(
                    "Pending clarification has resolution data"
                )

            pending += 1

        elif approval.status == ApprovalStatus.ANSWERED:

            if (
                approval.response is None
                or approval.resolved_by is None
                or approval.resolved_at is None
            ):
                raise ClarificationServiceError(
                    "Answered clarification has incomplete resolution data"
                )

            validate_response_text(
                approval.response,
                approval.resolved_by,
            )

            answered += 1

        elif approval.status == ApprovalStatus.CANCELLED:

            cancelled += 1

        else:
            raise ClarificationServiceError(
                "Invalid planning clarification status"
            )

    return ClarificationProgress(
        question_count=len(approvals),
        pending_count=pending,
        answered_count=answered,
        cancelled_count=cancelled,
    )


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


async def ensure_plan_clarifications(
    session: AsyncSession,
    record: ProjectPlanRecord,
    questions: tuple[PendingClarification, ...],
) -> ClarificationCreationResult:
    """Ensure the mapping for a validated plan inside the caller's write transaction."""
    existing = await list_plan_clarifications(session, record.project_id, record.id)
    if existing:
        by_reference = validate_clarification_mapping(record, questions, existing)
        calculate_clarification_progress(existing)
        return ClarificationCreationResult(
            project_id=record.project_id,
            plan_id=record.id,
            approval_ids={
                question.reference_id: by_reference[question.reference_id].id
                for question in questions
            },
            created=False,
        )

    approvals = [
        Approval(
            project_id=record.project_id,
            requested_by_agent_id=record.manager_agent_id,
            plan_id=record.id,
            plan_question_reference=question.reference_id,
            approval_type=question.approval_type,
            status=ApprovalStatus.PENDING,
            title=question.title,
            question=question.question,
            recommendation=question.recommendation,
            context=clarification_context(record, question),
        )
        for question in questions
    ]
    session.add_all(approvals)
    await session.flush()
    approval_ids = {item.plan_question_reference: item.id for item in approvals}
    session.add(
        ActivityLog(
            project_id=record.project_id,
            agent_id=record.manager_agent_id,
            event_type="clarifications.created",
            source="clarification_service",
            message="Project clarification questions saved",
            details={
                "plan_id": record.id,
                "plan_version": record.version,
                "question_count": len(approvals),
                "approval_ids": approval_ids,
            },
        )
    )
    await session.flush()
    return ClarificationCreationResult(
        project_id=record.project_id,
        plan_id=record.id,
        approval_ids=approval_ids,
        created=True,
    )
