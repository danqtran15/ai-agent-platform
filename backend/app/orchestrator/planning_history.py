from dataclasses import asdict, dataclass

from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import ActivityLog, Approval, ProjectPlanRecord
from backend.app.orchestrator.clarification_engine import PendingClarification, prepare_clarifications
from backend.app.orchestrator.plan_clarifications import (
    ClarificationProgress,
    ClarificationServiceError,
    calculate_clarification_progress,
    ensure_plan_clarifications,
    list_plan_clarifications,
    validate_clarification_mapping,
    validate_response_text,
)
from backend.app.orchestrator.plan_records import (
    calculate_context_hash,
    calculate_hash,
    calculate_plan_hash,
    get_latest_project_plan,
)
from backend.app.orchestrator.plan_validator import PlanValidationError, require_valid_plan
from backend.app.orchestrator.planning_models import PlanStatus, ProjectPlan
from backend.app.orchestrator.project_intake import PlanningContext, build_planning_context


SUPERSESSION_EVENT = "clarification.supersession_authorized"


@dataclass(frozen=True)
class PlanVersion:
    id: str
    version: int
    content_hash: str
    context_hash: str

    @classmethod
    def from_record(cls, record: ProjectPlanRecord) -> "PlanVersion":
        return cls(record.id, record.version, record.content_hash, record.context_hash)


@dataclass(frozen=True)
class VerifiedDecision:
    approval_id: str
    question_reference: str
    question: str
    category: str
    reason: str
    recommendation: str
    options: tuple[str, ...]
    response: str
    resolved_by: str
    resolved_at: str


@dataclass(frozen=True)
class ClarificationRound:
    source: PlanVersion
    decisions: tuple[VerifiedDecision, ...] = ()
    supersession_event_id: str | None = None
    supersession_hash: str | None = None


@dataclass(frozen=True)
class PlanningState:
    latest: PlanVersion | None
    history: tuple[ClarificationRound, ...]
    waiting: ClarificationProgress | None = None


def calculate_planning_context_hash(
    context: PlanningContext,
    history: tuple[ClarificationRound, ...],
) -> str:
    return bind_clarification_history(calculate_context_hash(context), history)


def bind_clarification_history(base_hash: str, history: tuple[ClarificationRound, ...]) -> str:
    if not history:
        return base_hash
    return calculate_hash({
        "planning_context_hash": base_hash,
        "clarification_history": [asdict(round_) for round_ in history],
    })


def load_verified_plan(record: ProjectPlanRecord) -> ProjectPlan:
    try:
        plan = ProjectPlan.model_validate(record.content)
        require_valid_plan(plan)
    except (ValidationError, PlanValidationError) as exc:
        raise ClarificationServiceError("Stored project plan is invalid") from exc

    if (
        plan.status.value != record.status
        or plan.schema_version != record.schema_version
        or calculate_hash(record.content) != record.content_hash
        or calculate_plan_hash(plan) != record.content_hash
    ):
        raise ClarificationServiceError("Stored project plan integrity check failed")
    return plan


async def get_supersession_event(
    session: AsyncSession,
    record: ProjectPlanRecord,
) -> ActivityLog | None:
    events = (await session.scalars(select(ActivityLog).where(
        ActivityLog.project_id == record.project_id,
        ActivityLog.event_type == SUPERSESSION_EVENT,
        ActivityLog.details["plan_id"].as_string() == record.id,
    ))).all()
    if not events:
        return None
    event = events[0]
    if (
        len(events) != 1
        or event.source != "planning_history"
        or event.details.get("plan_version") != record.version
        or event.details.get("plan_content_hash") != record.content_hash
        or event.details.get("plan_context_hash") != record.context_hash
    ):
        raise ClarificationServiceError("Clarification supersession history is inconsistent")
    validate_response_text(event.details.get("reason"), event.details.get("authorized_by"))
    return event


def verified_decisions(
    approvals: dict[str, Approval],
    questions: tuple[PendingClarification, ...],
) -> tuple[VerifiedDecision, ...]:
    decisions = []
    for question in questions:
        approval = approvals[question.reference_id]
        response, resolved_by = validate_response_text(approval.response, approval.resolved_by)
        if (
            approval.resolved_at is None
            or response != approval.response
            or resolved_by != approval.resolved_by
        ):
            raise ClarificationServiceError("Answered clarification has inconsistent resolution data")
        decisions.append(
            VerifiedDecision(
                approval_id=approval.id,
                question_reference=question.reference_id,
                question=question.question,
                category=question.category.value,
                reason=question.reason,
                recommendation=question.recommendation,
                options=question.options,
                response=response,
                resolved_by=resolved_by,
                resolved_at=approval.resolved_at.isoformat(),
            )
        )
    return tuple(decisions)


async def load_clarification_round(
    session: AsyncSession,
    record: ProjectPlanRecord,
    questions: tuple[PendingClarification, ...],
) -> tuple[ClarificationRound | None, ClarificationProgress]:
    approvals = await list_plan_clarifications(session, record.project_id, record.id)
    progress = calculate_clarification_progress(approvals)
    by_reference = validate_clarification_mapping(record, questions, approvals) if approvals else {}
    supersession = await get_supersession_event(session, record)
    source = PlanVersion.from_record(record)
    if supersession is not None:
        return ClarificationRound(
            source,
            supersession_event_id=supersession.id,
            supersession_hash=calculate_hash(supersession.details),
        ), progress
    if progress.ready_to_replan:
        return ClarificationRound(source, verified_decisions(by_reference, questions)), progress
    return None, progress


async def load_clarification_history(
    session: AsyncSession,
    project_id: str,
    *,
    before_version: int,
) -> tuple[ClarificationRound, ...]:
    records = (await session.scalars(select(ProjectPlanRecord).where(
        ProjectPlanRecord.project_id == project_id,
        ProjectPlanRecord.version < before_version,
        ProjectPlanRecord.status == PlanStatus.NEEDS_CLARIFICATION.value,
    ).order_by(ProjectPlanRecord.version))).all()
    history = []
    for record in records:
        questions = prepare_clarifications(load_verified_plan(record)).questions
        round_, _ = await load_clarification_round(session, record, questions)
        if round_ is None:
            raise ClarificationServiceError("Historical plan has unresolved clarification questions")
        history.append(round_)
    return tuple(history)


async def load_planning_state(
    session: AsyncSession,
    context: PlanningContext,
    latest: ProjectPlanRecord | None,
    *,
    repair_missing: bool = False,
) -> PlanningState:
    if latest is None:
        return PlanningState(None, ())
    plan = load_verified_plan(latest)
    version = PlanVersion.from_record(latest)
    history = await load_clarification_history(
        session, context.project_id, before_version=latest.version,
    )
    if plan.status == PlanStatus.READY:
        if history:
            events = (await session.scalars(select(ActivityLog).where(
                ActivityLog.project_id == latest.project_id,
                ActivityLog.event_type == "plan.persisted",
                ActivityLog.source == "plan_persistence",
                ActivityLog.details["plan_id"].as_string() == latest.id,
            ))).all()
            base_hash = events[0].details.get("base_context_hash") if len(events) == 1 else None
            if not isinstance(base_hash, str) or (
                bind_clarification_history(base_hash, history) != latest.context_hash
            ):
                raise ClarificationServiceError("Stored plan clarification history changed")
        return PlanningState(version, history)

    questions = prepare_clarifications(plan).questions
    round_, progress = await load_clarification_round(session, latest, questions)
    if round_ is not None and round_.supersession_event_id is not None:
        return PlanningState(version, (*history, round_))

    if calculate_planning_context_hash(context, history) != latest.context_hash:
        raise ClarificationServiceError("Planning context changed; authorize supersession to replan")
    if context.project_manager.agent_id != latest.manager_agent_id:
        raise ClarificationServiceError("Project Manager ownership changed")
    if round_ is not None:
        return PlanningState(version, (*history, round_))
    if not progress.question_count:
        if not repair_missing:
            raise ClarificationServiceError("Latest plan is missing its clarification questions")
        await ensure_plan_clarifications(session, latest, questions)
        progress = ClarificationProgress(len(questions), len(questions), 0, 0)
    return PlanningState(version, history, waiting=progress)


async def authorize_clarification_supersession(
    session: AsyncSession,
    project_id: str,
    plan_id: str,
    *,
    authorized_by: str,
    reason: str,
) -> str:
    """Record an explicit authorization from a trusted administrative caller."""
    if session.in_transaction() or session.get_bind().dialect.name != "sqlite":
        raise ClarificationServiceError("Supersession requires a fresh SQLite session")
    reason, authorized_by = validate_response_text(reason, authorized_by)
    try:
        await session.execute(text("BEGIN IMMEDIATE"))
        await build_planning_context(session, project_id)
        latest = await get_latest_project_plan(session, project_id)
        if latest is None or latest.id != plan_id or latest.status != PlanStatus.NEEDS_CLARIFICATION:
            raise ClarificationServiceError("Only the latest clarification plan can be superseded")
        if await session.scalar(select(ProjectPlanRecord.id).where(
            ProjectPlanRecord.project_id == project_id,
            ProjectPlanRecord.delegated_at.is_not(None),
        ).limit(1)) is not None:
            raise ClarificationServiceError("Project already has a delegated plan")
        load_verified_plan(latest)
        event = await get_supersession_event(session, latest)
        if event is None:
            event = ActivityLog(
                project_id=project_id,
                event_type=SUPERSESSION_EVENT,
                source="planning_history",
                message="Administrative supersession of clarification plan authorized",
                details={
                    "plan_id": latest.id,
                    "plan_version": latest.version,
                    "plan_content_hash": latest.content_hash,
                    "plan_context_hash": latest.context_hash,
                    "authorized_by": authorized_by,
                    "reason": reason,
                },
            )
            session.add(event)
            await session.flush()
        elif (event.details["authorized_by"], event.details["reason"]) != (authorized_by, reason):
            raise ClarificationServiceError("Supersession authorization already recorded")
        event_id = event.id
        await session.commit()
        return event_id
    except BaseException:
        await session.rollback()
        raise
