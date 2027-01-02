import asyncio
import math

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
)

from backend.app.core.settings import settings
from backend.app.models import ProjectPlanRecord

from backend.app.orchestrator.project_intake import (
    PlanningContext,
    build_planning_context,
)

from backend.app.orchestrator.planning_prompt import (
    PlanningPrompt,
    build_planning_prompt,
)

from backend.app.orchestrator.planning_response import (
    PlanningResponse,
    parse_planning_response,
)

from backend.app.orchestrator.planning_models import (
    PlanStatus,
)

from backend.app.orchestrator.plan_persistence import (
    persist_project_plan,
)
from backend.app.orchestrator.plan_clarifications import (
    ClarificationProgress,
    ClarificationServiceError,
    calculate_clarification_progress,
    list_plan_clarifications,
)
from backend.app.orchestrator.plan_records import canonical_json, get_latest_project_plan
from backend.app.orchestrator.planning_history import load_planning_state


PlanningRunner = Callable[
    [PlanningContext, PlanningPrompt],
    Awaitable[str],
]


class PlanningServiceError(RuntimeError):
    pass


@dataclass(frozen=True)
class PlanningResult:
    project_id: str
    plan_id: str
    version: int
    status: PlanStatus
    response: PlanningResponse
    clarification_progress: ClarificationProgress | None = None

    @property
    def waiting_for_human(self) -> bool:
        return self.clarification_progress is not None and not self.clarification_progress.ready_to_replan

    @property
    def requires_user(self) -> bool:
        return self.response.clarification.requires_user

    @property
    def ready_for_delegation(self) -> bool:
        return self.status == PlanStatus.READY

    @property
    def task_count(self) -> int:
        return len(self.response.plan.tasks)


async def generate_project_plan(
    session_factory: async_sessionmaker[AsyncSession],
    project_id: str,
    *,
    runner: PlanningRunner,
    timeout: float | None = None,
) -> PlanningResult:
    """
    Generate and persist a validated project plan.

    This service does not delegate tasks, activate
    projects, start the scheduler, or execute
    specialist agents.
    """

    if timeout is None:
        timeout = settings.codex_task_timeout

    if not math.isfinite(timeout) or timeout <= 0:
        raise PlanningServiceError(
            "Planning timeout must be positive and finite"
        )

    # Capture a consistent snapshot and backfill any legacy missing questions
    # before releasing the database connection for the runner.
    try:
        async with session_factory() as session, session.begin():
            if session.get_bind().dialect.name != "sqlite":
                raise PlanningServiceError("Planning currently requires SQLite")
            await session.execute(text("BEGIN IMMEDIATE"))
            context = await build_planning_context(session, project_id)
            if await session.scalar(select(ProjectPlanRecord.id).where(
                ProjectPlanRecord.project_id == project_id,
                ProjectPlanRecord.delegated_at.is_not(None),
            ).limit(1)) is not None:
                raise PlanningServiceError("Project already has a delegated plan")
            latest = await get_latest_project_plan(session, project_id)
            state = await load_planning_state(session, context, latest, repair_missing=True)
            if state.waiting is not None:
                return PlanningResult(
                    project_id=project_id,
                    plan_id=latest.id,
                    version=latest.version,
                    status=PlanStatus.NEEDS_CLARIFICATION,
                    response=parse_planning_response(canonical_json(latest.content), context),
                    clarification_progress=state.waiting,
                )
    except ClarificationServiceError as exc:
        raise PlanningServiceError(str(exc)) from exc

    prompt = build_planning_prompt(context, clarification_history=state.history)

    # Obtain the agent response without holding
    # an open database session or transaction.

    try:
        async with asyncio.timeout(timeout):
            raw_response = await runner(
                context,
                prompt,
            )

    except TimeoutError as exc:
        raise PlanningServiceError(
            "Project planning timed out"
        ) from exc

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        raise PlanningServiceError(
            "Project Manager runner failed"
        ) from exc

    # Reject invalid JSON, invalid task graphs,
    # unavailable roles, and unresolved contracts.

    response = parse_planning_response(
        raw_response,
        context,
    )

    # Persistence rechecks the current context
    # inside its own atomic transaction.

    async with session_factory() as session:
        record = await persist_project_plan(
            session,
            context,
            response.plan,
            expected_state=state,
        )

        progress = None
        if record.status == PlanStatus.NEEDS_CLARIFICATION:
            approvals = await list_plan_clarifications(session, project_id, record.id)
            progress = calculate_clarification_progress(approvals)

        result = PlanningResult(
            project_id=record.project_id,
            plan_id=record.id,
            version=record.version,
            status=PlanStatus(record.status),
            response=response,
            clarification_progress=progress,
        )

    return result
