from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import (
    ActivityLog,
    Approval,
)

from backend.app.models.common import utc_now
from backend.app.models.enums import ApprovalStatus

from backend.app.orchestrator.clarification_service import (
    ClarificationServiceError,
    list_plan_clarifications,
    load_current_clarification_plan,
    validate_clarification_mapping,
)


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


@dataclass(frozen=True)
class ClarificationResponseResult:
    project_id: str
    plan_id: str
    approval_id: str
    question_reference: str
    response: str
    resolved_by: str
    recorded: bool
    progress: ClarificationProgress

    @property
    def ready_to_replan(self) -> bool:
        return self.progress.ready_to_replan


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


async def record_clarification_response(
    session: AsyncSession,
    project_id: str,
    plan_id: str,
    approval_id: str,
    *,
    response: str,
    resolved_by: str,
) -> ClarificationResponseResult:

    if session.in_transaction():
        raise ClarificationServiceError(
            "Recording a response requires a fresh session"
        )

    if session.get_bind().dialect.name != "sqlite":
        raise ClarificationServiceError(
            "Clarification responses currently require SQLite"
        )

    response, resolved_by = validate_response_text(
        response,
        resolved_by,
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

        approvals = await list_plan_clarifications(
            session,
            project_id,
            plan_id,
        )

        by_reference = validate_clarification_mapping(
            record,
            questions,
            approvals,
        )

        calculate_clarification_progress(approvals)

        by_id = {
            approval.id: approval
            for approval in by_reference.values()
        }

        approval = by_id.get(approval_id)

        if approval is None:
            raise ClarificationServiceError(
                "Clarification does not exist for this project plan"
            )

        if approval.status == ApprovalStatus.CANCELLED:
            raise ClarificationServiceError(
                "Cancelled clarification cannot be answered"
            )

        recorded = False

        if approval.status == ApprovalStatus.ANSWERED:

            if (
                approval.response != response
                or approval.resolved_by != resolved_by
            ):
                raise ClarificationServiceError(
                    "Clarification already has a recorded answer"
                )

        elif approval.status == ApprovalStatus.PENDING:

            approval.status = ApprovalStatus.ANSWERED
            approval.response = response
            approval.resolved_by = resolved_by
            approval.resolved_at = utc_now()

            recorded = True

        progress = calculate_clarification_progress(
            approvals
        )

        if recorded:
            session.add(
                ActivityLog(
                    project_id=project_id,
                    event_type="clarification.answered",
                    source="clarification_response_service",
                    message="Human clarification response recorded",
                    details={
                        "plan_id": plan_id,
                        "plan_version": record.version,
                        "approval_id": approval.id,
                        "question_reference":
                            approval.plan_question_reference,
                        "resolved_by": resolved_by,
                        "answered_count":
                            progress.answered_count,
                        "pending_count":
                            progress.pending_count,
                        "cancelled_count":
                            progress.cancelled_count,
                        "ready_to_replan":
                            progress.ready_to_replan,
                    },
                )
            )

        result = ClarificationResponseResult(
            project_id=project_id,
            plan_id=plan_id,
            approval_id=approval.id,
            question_reference=(
                approval.plan_question_reference
            ),
            response=response,
            resolved_by=resolved_by,
            recorded=recorded,
            progress=progress,
        )

        await session.flush()
        await session.commit()

        return result

    except BaseException:
        await session.rollback()
        raise
