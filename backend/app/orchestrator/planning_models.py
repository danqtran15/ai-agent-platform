from enum import StrEnum

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
)

from backend.app.models.enums import (
    AgentRole,
    TaskPriority,
)


class PlanStatus(StrEnum):
    READY = "ready"
    NEEDS_CLARIFICATION = "needs_clarification"


class ClarificationCategory(StrEnum):
    REQUIREMENT = "requirement"
    ARCHITECTURE = "architecture"
    SECURITY = "security"
    PERMISSION = "permission"
    COST = "cost"
    EXTERNAL_DEPENDENCY = "external_dependency"


class PlanningModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
    )


class PlanAssumption(PlanningModel):
    assumption: str = Field(
        min_length=1,
        max_length=2000,
    )

    rationale: str = Field(
        min_length=1,
        max_length=2000,
    )


class ClarificationRequest(PlanningModel):
    reference_id: str = Field(
        min_length=1,
        max_length=50,
        pattern=r"^[a-zA-Z0-9_-]+$",
    )

    category: ClarificationCategory

    question: str = Field(
        min_length=1,
        max_length=2000,
    )

    reason: str = Field(
        min_length=1,
        max_length=2000,
    )

    recommendation: str = Field(
        max_length=2000,
    )

    options: list[str] = Field(
        max_length=10,
    )


class PlannedTask(PlanningModel):
    reference_id: str = Field(
        min_length=1,
        max_length=50,
        pattern=r"^[a-zA-Z0-9_-]+$",
    )

    title: str = Field(
        min_length=1,
        max_length=250,
    )

    description: str = Field(
        min_length=1,
        max_length=5000,
    )

    instructions: str = Field(
        min_length=1,
        max_length=15000,
    )

    assigned_role: AgentRole

    priority: TaskPriority

    acceptance_criteria: list[str] = Field(
        min_length=1,
        max_length=30,
    )

    dependencies: list[str] = Field(
        max_length=100,
    )


class ProjectPlan(PlanningModel):
    schema_version: str = Field(
        pattern=r"^1\.0$",
    )

    status: PlanStatus

    summary: str = Field(
        min_length=1,
        max_length=5000,
    )

    objectives: list[str] = Field(
        min_length=1,
        max_length=30,
    )

    assumptions: list[PlanAssumption] = Field(
        max_length=30,
    )

    architecture: str = Field(
        max_length=10000,
    )

    clarifications: list[ClarificationRequest] = Field(
        max_length=20,
    )

    tasks: list[PlannedTask] = Field(
        max_length=100,
    )

    success_criteria: list[str] = Field(
        max_length=30,
    )


def get_project_plan_schema() -> dict:
    return ProjectPlan.model_json_schema()
