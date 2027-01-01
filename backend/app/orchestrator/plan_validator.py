from dataclasses import dataclass
from collections import Counter
from graphlib import TopologicalSorter, CycleError

from backend.app.models.enums import AgentRole

from backend.app.orchestrator.planning_models import (
    ProjectPlan,
    PlanStatus,
)


ALLOWED_DELEGATION_ROLES = frozenset({
    AgentRole.BACKEND,
    AgentRole.FRONTEND,
    AgentRole.TESTER,
    AgentRole.REVIEWER,
})


class PlanValidationError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = tuple(errors)
        super().__init__("; ".join(errors))


@dataclass(frozen=True)
class PlanValidationResult:
    valid: bool
    errors: tuple[str, ...]
    execution_order: tuple[str, ...]


def find_duplicates(values):
    return sorted(
        value
        for value, count in Counter(values).items()
        if count > 1
    )


def validate_text_list(
    values: list[str],
    field_name: str,
    errors: list[str],
    max_length: int = 2000,
):
    for index, value in enumerate(values):
        if not value.strip():
            errors.append(
                f"{field_name}[{index}] cannot be blank"
            )

        elif len(value) > max_length:
            errors.append(
                f"{field_name}[{index}] exceeds "
                f"{max_length} characters"
            )


def validate_project_plan(
    plan: ProjectPlan,
    enabled_roles: set[AgentRole] | None = None,
) -> PlanValidationResult:

    errors = []
    execution_order = ()

    allowed_roles = ALLOWED_DELEGATION_ROLES

    if enabled_roles is not None:
        allowed_roles = (
            allowed_roles & set(enabled_roles)
        )

    # Validate overall planning status.

    if plan.status == PlanStatus.READY:
        if plan.clarifications:
            errors.append(
                "Ready plan cannot contain "
                "unresolved clarifications"
            )

        if not plan.tasks:
            errors.append(
                "Ready plan must contain tasks"
            )

        if not plan.architecture.strip():
            errors.append(
                "Ready plan must define architecture"
            )

        if not plan.success_criteria:
            errors.append(
                "Ready plan must define success criteria"
            )

    elif plan.status == PlanStatus.NEEDS_CLARIFICATION:
        if not plan.clarifications:
            errors.append(
                "Clarification plan must contain questions"
            )

        if plan.tasks:
            errors.append(
                "Clarification plan cannot contain tasks"
            )

    # Validate project-level text.

    validate_text_list(
        plan.objectives,
        "objectives",
        errors,
    )

    validate_text_list(
        plan.success_criteria,
        "success_criteria",
        errors,
    )

    # Validate unique references.

    task_ids = [
        task.reference_id
        for task in plan.tasks
    ]

    clarification_ids = [
        question.reference_id
        for question in plan.clarifications
    ]

    for duplicate in find_duplicates(task_ids):
        errors.append(
            f"Duplicate task reference: {duplicate}"
        )

    for duplicate in find_duplicates(clarification_ids):
        errors.append(
            f"Duplicate clarification reference: {duplicate}"
        )

    known_task_ids = set(task_ids)

    # Validate clarification options.

    for question in plan.clarifications:
        validate_text_list(
            question.options,
            f"{question.reference_id}.options",
            errors,
        )

    # Validate tasks and dependencies.

    for task in plan.tasks:
        reference = task.reference_id

        if task.assigned_role not in allowed_roles:
            errors.append(
                f"{reference}: role "
                f"{task.assigned_role.value} "
                "is not available for delegation"
            )

        validate_text_list(
            task.acceptance_criteria,
            f"{reference}.acceptance_criteria",
            errors,
        )

        for duplicate in find_duplicates(
            task.dependencies
        ):
            errors.append(
                f"{reference}: duplicate dependency "
                f"{duplicate}"
            )

        for dependency in task.dependencies:
            if dependency == reference:
                errors.append(
                    f"{reference}: self-dependency"
                )

            elif dependency not in known_task_ids:
                errors.append(
                    f"{reference}: unknown dependency "
                    f"{dependency}"
                )

    # Calculate a deterministic topological order.

    if not errors:
        graph = {
            task.reference_id: tuple(
                sorted(task.dependencies)
            )
            for task in sorted(
                plan.tasks,
                key=lambda item: item.reference_id,
            )
        }

        try:
            execution_order = tuple(
                TopologicalSorter(graph).static_order()
            )

        except CycleError:
            errors.append(
                "Circular task dependency detected"
            )

    return PlanValidationResult(
        valid=not errors,
        errors=tuple(errors),
        execution_order=execution_order,
    )


def require_valid_plan(
    plan: ProjectPlan,
    enabled_roles: set[AgentRole] | None = None,
) -> PlanValidationResult:

    result = validate_project_plan(
        plan,
        enabled_roles=enabled_roles,
    )

    if not result.valid:
        raise PlanValidationError(
            list(result.errors)
        )

    return result
