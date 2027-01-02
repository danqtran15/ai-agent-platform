from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import ActivityLog
from backend.app.models.common import utc_now
from backend.app.models.enums import ApprovalStatus
from backend.app.orchestrator.clarification_service import load_current_clarification_plan
from backend.app.orchestrator.plan_clarifications import (
    MAX_RESPONSE_LENGTH as MAX_RESPONSE_LENGTH,
    MAX_RESPONDER_LENGTH as MAX_RESPONDER_LENGTH,
    ClarificationProgress as ClarificationProgress,
    ClarificationServiceError,
    calculate_clarification_progress as calculate_clarification_progress,
    list_plan_clarifications,
    validate_clarification_mapping,
    validate_response_text as validate_response_text,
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
