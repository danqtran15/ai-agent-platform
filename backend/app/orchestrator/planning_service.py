import asyncio
import math

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
)

from backend.app.core.settings import settings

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

    # Read the project and its current capabilities.

    async with session_factory() as session:
        context = await build_planning_context(
            session,
            project_id,
        )

    prompt = build_planning_prompt(context)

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
        )

        result = PlanningResult(
            project_id=record.project_id,
            plan_id=record.id,
            version=record.version,
            status=PlanStatus(record.status),
            response=response,
        )

    return result
