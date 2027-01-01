import pytest

from backend.app.orchestrator.decision_policy import (
    DecisionCategory,
    DecisionAction,
    DecisionRequest,
    evaluate_decision,
    AUTONOMOUS_CATEGORIES,
)


@pytest.mark.parametrize(
    "category",
    sorted(AUTONOMOUS_CATEGORIES),
)
def test_routine_decisions_proceed(category):
    result = evaluate_decision(
        DecisionRequest(
            category=category,
            description="Routine project decision",
        )
    )

    assert result.action == DecisionAction.PROCEED
    assert not result.requires_user
    assert result.reasons


@pytest.mark.parametrize(
    "category",
    sorted(
        set(DecisionCategory)
        - AUTONOMOUS_CATEGORIES
    ),
)
def test_sensitive_decisions_require_user(category):
    result = evaluate_decision(
        DecisionRequest(
            category=category,
            description="Sensitive project decision",
        )
    )

    assert result.action == DecisionAction.ASK_USER
    assert result.requires_user
    assert result.reasons


@pytest.mark.parametrize(
    "field,value",
    [
        ("reversible", False),
        ("within_project_scope", False),
        ("has_safe_default", False),
        ("introduces_cost", True),
        ("requires_credentials", True),
        ("requires_elevated_permissions", True),
        ("affects_external_systems", True),
        ("changes_requirements", True),
        ("destructive", True),
    ],
)
def test_risk_overrides_routine_category(
    field,
    value,
):
    result = evaluate_decision(
        DecisionRequest(
            category=DecisionCategory.IMPLEMENTATION,
            description="Implementation decision",
            **{field: value},
        )
    )

    assert result.requires_user
    assert result.action == DecisionAction.ASK_USER


def test_multiple_risks_are_reported():
    result = evaluate_decision(
        DecisionRequest(
            category=DecisionCategory.IMPLEMENTATION,
            description="Install external service",
            introduces_cost=True,
            requires_credentials=True,
            affects_external_systems=True,
        )
    )

    assert result.requires_user
    assert len(result.reasons) == 3


def test_blank_description_rejected():
    with pytest.raises(
        ValueError,
        match="cannot be empty",
    ):
        evaluate_decision(
            DecisionRequest(
                category=DecisionCategory.TESTING,
                description="   ",
            )
        )


def test_invalid_category_rejected():
    with pytest.raises(ValueError):
        evaluate_decision(
            DecisionRequest(
                category="invalid_category",
                description="Invalid decision",
            )
        )
