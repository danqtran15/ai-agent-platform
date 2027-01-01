import pytest

from pydantic import ValidationError

from backend.app.models.enums import AgentRole

from backend.app.orchestrator.planning_models import (
    ProjectPlan,
    get_project_plan_schema,
)

from backend.app.orchestrator.plan_validator import (
    validate_project_plan,
    require_valid_plan,
    PlanValidationError,
)


def make_task(
    reference,
    role="backend",
    dependencies=None,
):
    return {
        "reference_id": reference,
        "title": f"Implement {reference}",
        "description": "Implement assigned functionality.",
        "instructions": "Write implementation and tests.",
        "assigned_role": role,
        "priority": "normal",
        "acceptance_criteria": [
            "Implementation tests pass."
        ],
        "dependencies": (
            dependencies
            if dependencies is not None
            else []
        ),
    }


def make_question():
    return {
        "reference_id": "QUESTION-001",
        "category": "requirement",
        "question": "Which external service is required?",
        "reason": "The choice affects implementation.",
        "recommendation": "Use the existing service.",
        "options": [
            "Existing service",
            "New service",
        ],
    }


def make_plan():
    return {
        "schema_version": "1.0",
        "status": "ready",
        "summary": "Build an expense tracker.",
        "objectives": [
            "Track expenses."
        ],
        "assumptions": [],
        "architecture": "FastAPI and React.",
        "clarifications": [],
        "tasks": [
            make_task("BACKEND"),
            make_task(
                "FRONTEND",
                role="frontend",
                dependencies=["BACKEND"],
            ),
            make_task(
                "TEST",
                role="tester",
                dependencies=["FRONTEND"],
            ),
            make_task(
                "REVIEW",
                role="reviewer",
                dependencies=["TEST"],
            ),
        ],
        "success_criteria": [
            "Users can manage expenses."
        ],
    }


def check_plan(data):
    plan = ProjectPlan.model_validate(data)
    return validate_project_plan(plan)


def assert_invalid(data, expected_error):
    result = check_plan(data)

    assert not result.valid
    assert result.execution_order == ()

    assert any(
        expected_error.lower() in error.lower()
        for error in result.errors
    ), result.errors


def test_valid_project_plan():
    result = check_plan(make_plan())

    assert result.valid
    assert result.errors == ()


def test_execution_order():
    result = check_plan(make_plan())

    assert result.execution_order == (
        "BACKEND",
        "FRONTEND",
        "TEST",
        "REVIEW",
    )


def test_parallel_dependencies():
    data = make_plan()

    data["tasks"][1]["dependencies"] = []
    data["tasks"][2]["dependencies"] = [
        "BACKEND",
        "FRONTEND",
    ]

    result = check_plan(data)

    assert result.valid

    order = result.execution_order

    assert order.index("BACKEND") < order.index("TEST")
    assert order.index("FRONTEND") < order.index("TEST")
    assert order.index("TEST") < order.index("REVIEW")


def test_order_is_deterministic():
    data = make_plan()

    first = check_plan(data)

    data["tasks"].reverse()

    second = check_plan(data)

    assert first.execution_order == second.execution_order


def test_duplicate_task_reference():
    data = make_plan()

    data["tasks"].append(
        make_task("BACKEND")
    )

    assert_invalid(
        data,
        "Duplicate task reference",
    )


def test_unknown_dependency():
    data = make_plan()

    data["tasks"][0]["dependencies"] = [
        "NONEXISTENT"
    ]

    assert_invalid(
        data,
        "unknown dependency",
    )


def test_self_dependency():
    data = make_plan()

    data["tasks"][0]["dependencies"] = [
        "BACKEND"
    ]

    assert_invalid(
        data,
        "self-dependency",
    )


def test_circular_dependency():
    data = make_plan()

    data["tasks"][0]["dependencies"] = [
        "REVIEW"
    ]

    assert_invalid(
        data,
        "Circular task dependency",
    )


def test_duplicate_dependency():
    data = make_plan()

    data["tasks"][1]["dependencies"] = [
        "BACKEND",
        "BACKEND",
    ]

    assert_invalid(
        data,
        "duplicate dependency",
    )


def test_project_manager_cannot_delegate_to_itself():
    data = make_plan()

    data["tasks"][0]["assigned_role"] = (
        "project_manager"
    )

    assert_invalid(
        data,
        "not available for delegation",
    )


def test_disabled_agent_role():
    plan = ProjectPlan.model_validate(
        make_plan()
    )

    result = validate_project_plan(
        plan,
        enabled_roles={
            AgentRole.BACKEND,
            AgentRole.TESTER,
            AgentRole.REVIEWER,
        },
    )

    assert not result.valid

    assert any(
        "frontend" in error
        for error in result.errors
    )


def test_ready_plan_requires_tasks():
    data = make_plan()
    data["tasks"] = []

    assert_invalid(
        data,
        "must contain tasks",
    )


def test_ready_plan_requires_architecture():
    data = make_plan()
    data["architecture"] = ""

    assert_invalid(
        data,
        "must define architecture",
    )


def test_ready_plan_requires_success_criteria():
    data = make_plan()
    data["success_criteria"] = []

    assert_invalid(
        data,
        "must define success criteria",
    )


def test_ready_plan_cannot_have_questions():
    data = make_plan()

    data["clarifications"] = [
        make_question()
    ]

    assert_invalid(
        data,
        "unresolved clarifications",
    )


def test_valid_clarification_plan():
    data = make_plan()

    data["status"] = "needs_clarification"
    data["tasks"] = []
    data["clarifications"] = [
        make_question()
    ]

    result = check_plan(data)

    assert result.valid
    assert result.execution_order == ()


def test_clarification_plan_requires_questions():
    data = make_plan()

    data["status"] = "needs_clarification"
    data["tasks"] = []

    assert_invalid(
        data,
        "must contain questions",
    )


def test_clarification_plan_cannot_have_tasks():
    data = make_plan()

    data["status"] = "needs_clarification"
    data["clarifications"] = [
        make_question()
    ]

    assert_invalid(
        data,
        "cannot contain tasks",
    )


def test_duplicate_clarification_reference():
    data = make_plan()

    data["status"] = "needs_clarification"
    data["tasks"] = []

    data["clarifications"] = [
        make_question(),
        make_question(),
    ]

    assert_invalid(
        data,
        "Duplicate clarification reference",
    )


@pytest.mark.parametrize(
    "field",
    ["objectives", "success_criteria"],
)
def test_blank_project_text(field):
    data = make_plan()

    data[field] = ["   "]

    assert_invalid(
        data,
        "cannot be blank",
    )


def test_blank_acceptance_criteria():
    data = make_plan()

    data["tasks"][0]["acceptance_criteria"] = [
        "   "
    ]

    assert_invalid(
        data,
        "cannot be blank",
    )


def test_oversized_acceptance_criteria():
    data = make_plan()

    data["tasks"][0]["acceptance_criteria"] = [
        "x" * 2001
    ]

    assert_invalid(
        data,
        "exceeds 2000 characters",
    )


def test_blank_clarification_option():
    data = make_plan()

    data["status"] = "needs_clarification"
    data["tasks"] = []

    question = make_question()
    question["options"] = [" "]

    data["clarifications"] = [question]

    assert_invalid(
        data,
        "cannot be blank",
    )


def test_require_valid_plan():
    plan = ProjectPlan.model_validate(
        make_plan()
    )

    result = require_valid_plan(plan)

    assert result.valid


def test_require_invalid_plan_raises():
    data = make_plan()
    data["tasks"] = []

    plan = ProjectPlan.model_validate(data)

    with pytest.raises(PlanValidationError):
        require_valid_plan(plan)


def test_unknown_field_rejected():
    data = make_plan()

    data["unauthorized"] = True

    with pytest.raises(ValidationError):
        ProjectPlan.model_validate(data)


def test_invalid_agent_role_rejected():
    data = make_plan()

    data["tasks"][0]["assigned_role"] = (
        "administrator"
    )

    with pytest.raises(ValidationError):
        ProjectPlan.model_validate(data)


def test_invalid_schema_version_rejected():
    data = make_plan()

    data["schema_version"] = "2.0"

    with pytest.raises(ValidationError):
        ProjectPlan.model_validate(data)


def test_plan_serialization():
    plan = ProjectPlan.model_validate(
        make_plan()
    )

    restored = ProjectPlan.model_validate_json(
        plan.model_dump_json()
    )

    assert restored == plan


def test_schema_generation():
    schema = get_project_plan_schema()

    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False

    assert "tasks" in schema["properties"]
    assert "clarifications" in schema["properties"]
