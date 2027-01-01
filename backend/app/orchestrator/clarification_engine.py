from dataclasses import dataclass

from backend.app.models.enums import ApprovalType

from backend.app.orchestrator.planning_models import (
    ProjectPlan,
    PlanStatus,
    ClarificationCategory,
)

from backend.app.orchestrator.plan_validator import (
    require_valid_plan,
)


CATEGORY_MAPPING = {
    ClarificationCategory.REQUIREMENT:
        ApprovalType.REQUIREMENT,

    ClarificationCategory.ARCHITECTURE:
        ApprovalType.ARCHITECTURE,

    ClarificationCategory.SECURITY:
        ApprovalType.SECURITY,

    ClarificationCategory.PERMISSION:
        ApprovalType.PERMISSION,

    ClarificationCategory.COST:
        ApprovalType.DECISION,

    ClarificationCategory.EXTERNAL_DEPENDENCY:
        ApprovalType.OTHER,
}


@dataclass(frozen=True)
class PendingClarification:
    reference_id: str
    category: ClarificationCategory
    approval_type: ApprovalType
    title: str
    question: str
    reason: str
    recommendation: str
    options: tuple[str, ...]


@dataclass(frozen=True)
class ClarificationResult:
    ready_to_plan_tasks: bool
    questions: tuple[PendingClarification, ...]

    @property
    def requires_user(self) -> bool:
        return bool(self.questions)


def prepare_clarifications(
    plan: ProjectPlan,
) -> ClarificationResult:

    require_valid_plan(plan)

    if plan.status == PlanStatus.READY:
        return ClarificationResult(
            ready_to_plan_tasks=True,
            questions=(),
        )

    questions = tuple(
        PendingClarification(
            reference_id=item.reference_id,
            category=item.category,
            approval_type=CATEGORY_MAPPING[
                item.category
            ],
            title=item.question[:250],
            question=item.question,
            reason=item.reason,
            recommendation=item.recommendation,
            options=tuple(item.options),
        )
        for item in plan.clarifications
    )

    return ClarificationResult(
        ready_to_plan_tasks=False,
        questions=questions,
    )
