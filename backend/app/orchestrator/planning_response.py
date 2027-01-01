import json
from dataclasses import dataclass

from pydantic import ValidationError

from backend.app.orchestrator.planning_models import (
    ProjectPlan,
)

from backend.app.orchestrator.project_intake import (
    PlanningContext,
)

from backend.app.orchestrator.plan_validator import (
    PlanValidationResult,
    PlanValidationError,
    require_valid_plan,
)

from backend.app.orchestrator.clarification_engine import (
    ClarificationResult,
    prepare_clarifications,
)


MAX_RESPONSE_CHARACTERS = 2_000_000


class PlanningResponseError(ValueError):
    pass


@dataclass(frozen=True)
class PlanningResponse:
    plan: ProjectPlan
    validation: PlanValidationResult
    clarification: ClarificationResult


def reject_duplicate_keys(pairs):
    result = {}

    for key, value in pairs:
        if key in result:
            raise PlanningResponseError(
                "Duplicate JSON object key"
            )

        result[key] = value

    return result


def reject_invalid_constant(value):
    raise PlanningResponseError(
        "Invalid JSON numeric constant"
    )


def parse_planning_response(
    response: str,
    context: PlanningContext,
) -> PlanningResponse:

    if not isinstance(response, str):
        raise PlanningResponseError(
            "Planning response must be text"
        )

    if not response.strip():
        raise PlanningResponseError(
            "Planning response is empty"
        )

    if len(response) > MAX_RESPONSE_CHARACTERS:
        raise PlanningResponseError(
            "Planning response exceeds size limit"
        )

    try:
        data = json.loads(
            response,
            object_pairs_hook=reject_duplicate_keys,
            parse_constant=reject_invalid_constant,
        )

    except (json.JSONDecodeError, RecursionError):
        raise PlanningResponseError(
            "Planning response is not valid JSON"
        ) from None

    try:
        plan = ProjectPlan.model_validate(data)

    except ValidationError:
        raise PlanningResponseError(
            "Planning response violates project plan schema"
        ) from None

    try:
        validation = require_valid_plan(
            plan,
            enabled_roles=context.enabled_roles,
        )

        clarification = prepare_clarifications(plan)

    except PlanValidationError:
        raise PlanningResponseError(
            "Project plan failed logical validation"
        ) from None

    return PlanningResponse(
        plan=plan,
        validation=validation,
        clarification=clarification,
    )
