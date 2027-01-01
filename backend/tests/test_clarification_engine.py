import pytest

from backend.app.models.enums import ApprovalType

from backend.app.orchestrator.planning_models import (
    ProjectPlan,
)

from backend.app.orchestrator.plan_validator import (
    PlanValidationError,
)

from backend.app.orchestrator.clarification_engine import (
    prepare_clarifications,
)

from backend.tests.test_plan_validator import (
    make_plan,
    make_question,
)


def make_clarification_plan():
    data = make_plan()

    data["status"] = "needs_clarification"
    data["tasks"] = []
    data["clarifications"] = [
        make_question()
    ]

    return data


def test_ready_plan_requires_no_clarification():
    plan = ProjectPlan.model_validate(
        make_plan()
    )

    result = prepare_clarifications(plan)

    assert result.ready_to_plan_tasks
    assert not result.requires_user
    assert result.questions == ()


def test_clarification_blocks_task_planning():
    plan = ProjectPlan.model_validate(
        make_clarification_plan()
    )

    result = prepare_clarifications(plan)

    assert not result.ready_to_plan_tasks
    assert result.requires_user
    assert len(result.questions) == 1


@pytest.mark.parametrize(
    "category,expected",
    [
        ("requirement", ApprovalType.REQUIREMENT),
        ("architecture", ApprovalType.ARCHITECTURE),
        ("security", ApprovalType.SECURITY),
        ("permission", ApprovalType.PERMISSION),
        ("cost", ApprovalType.DECISION),
        ("external_dependency", ApprovalType.OTHER),
    ],
)
def test_approval_category_mapping(
    category,
    expected,
):
    data = make_clarification_plan()

    data["clarifications"][0]["category"] = category

    plan = ProjectPlan.model_validate(data)

    result = prepare_clarifications(plan)

    assert result.questions[0].approval_type == expected


def test_question_content_preserved():
    data = make_clarification_plan()

    plan = ProjectPlan.model_validate(data)

    result = prepare_clarifications(plan)

    question = result.questions[0]
    original = data["clarifications"][0]

    assert question.reference_id == original["reference_id"]
    assert question.question == original["question"]
    assert question.reason == original["reason"]
    assert question.recommendation == original["recommendation"]
    assert question.options == tuple(original["options"])


def test_multiple_questions_preserved():
    data = make_clarification_plan()

    second = make_question()
    second["reference_id"] = "QUESTION-002"
    second["category"] = "security"

    data["clarifications"].append(second)

    plan = ProjectPlan.model_validate(data)

    result = prepare_clarifications(plan)

    assert len(result.questions) == 2

    assert result.questions[0].reference_id == "QUESTION-001"
    assert result.questions[1].reference_id == "QUESTION-002"


def test_approval_title_length():
    data = make_clarification_plan()

    data["clarifications"][0]["question"] = (
        "x" * 1000
    )

    plan = ProjectPlan.model_validate(data)

    result = prepare_clarifications(plan)

    assert len(result.questions[0].title) == 250
    assert len(result.questions[0].question) == 1000


def test_invalid_plan_rejected():
    data = make_plan()

    data["clarifications"] = [
        make_question()
    ]

    plan = ProjectPlan.model_validate(data)

    with pytest.raises(PlanValidationError):
        prepare_clarifications(plan)


def test_missing_questions_rejected():
    data = make_clarification_plan()

    data["clarifications"] = []

    plan = ProjectPlan.model_validate(data)

    with pytest.raises(PlanValidationError):
        prepare_clarifications(plan)
