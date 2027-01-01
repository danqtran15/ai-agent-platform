from dataclasses import dataclass
from enum import StrEnum


class DecisionCategory(StrEnum):
    IMPLEMENTATION = "implementation"
    CODE_ORGANIZATION = "code_organization"
    DATABASE_DESIGN = "database_design"
    UI_DESIGN = "ui_design"
    TESTING = "testing"
    BUG_FIX = "bug_fix"
    ROUTINE_ARCHITECTURE = "routine_architecture"
    MINOR_AMBIGUITY = "minor_ambiguity"

    REQUIREMENT_CHANGE = "requirement_change"
    MAJOR_ARCHITECTURE = "major_architecture"
    SECURITY = "security"
    PERMISSION = "permission"
    COST = "cost"
    CREDENTIALS = "credentials"
    HOST_INFRASTRUCTURE = "host_infrastructure"
    DESTRUCTIVE_OPERATION = "destructive_operation"
    PRODUCTION_DEPLOYMENT = "production_deployment"
    EXTERNAL_DEPENDENCY = "external_dependency"
    UNKNOWN = "unknown"


class DecisionAction(StrEnum):
    PROCEED = "proceed"
    ASK_USER = "ask_user"


AUTONOMOUS_CATEGORIES = frozenset({
    DecisionCategory.IMPLEMENTATION,
    DecisionCategory.CODE_ORGANIZATION,
    DecisionCategory.DATABASE_DESIGN,
    DecisionCategory.UI_DESIGN,
    DecisionCategory.TESTING,
    DecisionCategory.BUG_FIX,
    DecisionCategory.ROUTINE_ARCHITECTURE,
    DecisionCategory.MINOR_AMBIGUITY,
})


@dataclass(frozen=True)
class DecisionRequest:
    category: DecisionCategory
    description: str
    reversible: bool = True
    within_project_scope: bool = True
    has_safe_default: bool = True
    introduces_cost: bool = False
    requires_credentials: bool = False
    requires_elevated_permissions: bool = False
    affects_external_systems: bool = False
    changes_requirements: bool = False
    destructive: bool = False


@dataclass(frozen=True)
class DecisionResult:
    action: DecisionAction
    reasons: tuple[str, ...]

    @property
    def requires_user(self) -> bool:
        return self.action == DecisionAction.ASK_USER


def evaluate_decision(
    request: DecisionRequest,
) -> DecisionResult:

    if not request.description.strip():
        raise ValueError(
            "Decision description cannot be empty"
        )

    category = DecisionCategory(request.category)

    reasons = []

    if category not in AUTONOMOUS_CATEGORIES:
        reasons.append(
            f"Category requires user review: "
            f"{category.value}"
        )

    if not request.reversible:
        reasons.append(
            "Decision is not readily reversible"
        )

    if not request.within_project_scope:
        reasons.append(
            "Decision exceeds project scope"
        )

    if not request.has_safe_default:
        reasons.append(
            "No safe default is available"
        )

    if request.introduces_cost:
        reasons.append(
            "Decision introduces financial cost"
        )

    if request.requires_credentials:
        reasons.append(
            "Decision requires credentials"
        )

    if request.requires_elevated_permissions:
        reasons.append(
            "Decision requires elevated permissions"
        )

    if request.affects_external_systems:
        reasons.append(
            "Decision affects external systems"
        )

    if request.changes_requirements:
        reasons.append(
            "Decision changes project requirements"
        )

    if request.destructive:
        reasons.append(
            "Decision involves destructive operations"
        )

    if reasons:
        return DecisionResult(
            action=DecisionAction.ASK_USER,
            reasons=tuple(reasons),
        )

    return DecisionResult(
        action=DecisionAction.PROCEED,
        reasons=(
            "Routine, reversible decision "
            "within delegated project scope",
        ),
    )
