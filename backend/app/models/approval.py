from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    UniqueConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.database.connection import Base
from backend.app.models.common import (
    generate_id,
    utc_now,
    enum_type,
)
from backend.app.models.enums import (
    ApprovalType,
    ApprovalStatus,
)


class Approval(Base):
    __tablename__ = "approvals"

    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "plan_id"],
            ["project_plans.project_id", "project_plans.id"],
            name="fk_approval_project_plan",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "plan_id",
            "plan_question_reference",
            name="uq_approval_plan_question",
        ),
        CheckConstraint(
            "(plan_id IS NULL AND plan_question_reference IS NULL) "
            "OR (plan_id IS NOT NULL "
            "AND plan_question_reference IS NOT NULL "
            "AND length(plan_question_reference) BETWEEN 1 AND 50)",
            name="ck_approval_plan_reference_pair",
        ),
        CheckConstraint(
            "plan_id IS NULL OR task_id IS NULL",
            name="ck_approval_plan_task_isolation",
        ),
        CheckConstraint(
            "plan_id IS NULL "
            "OR status IN ('pending', 'answered', 'cancelled')",
            name="ck_approval_plan_status",
        ),
        ForeignKeyConstraint(
            ["project_id", "requested_by_agent_id"],
            ["agents.project_id", "agents.id"],
            name="fk_approval_agent",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["project_id", "task_id"],
            ["tasks.project_id", "tasks.id"],
            name="fk_approval_task",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True,
        default=generate_id,
    )

    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="RESTRICT"),
        nullable=False, index=True,
    )

    requested_by_agent_id: Mapped[str] = mapped_column(
        String(36), nullable=False,
    )

    task_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True,
    )

    plan_id: Mapped[str | None] = mapped_column(
        String(36),
        nullable=True,
    )

    plan_question_reference: Mapped[str | None] = mapped_column(
        String(50),
        nullable=True,
    )

    approval_type: Mapped[ApprovalType] = mapped_column(
        enum_type(ApprovalType), nullable=False,
    )

    status: Mapped[ApprovalStatus] = mapped_column(
        enum_type(ApprovalStatus),
        default=ApprovalStatus.PENDING,
        nullable=False, index=True,
    )

    title: Mapped[str] = mapped_column(
        String(250), nullable=False,
    )

    question: Mapped[str] = mapped_column(
        Text, nullable=False,
    )

    recommendation: Mapped[str] = mapped_column(
        Text, default="",
    )

    context: Mapped[str] = mapped_column(
        Text, default="",
    )

    response: Mapped[str | None] = mapped_column(
        Text, nullable=True,
    )

    resolved_by: Mapped[str | None] = mapped_column(
        String(100), nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now, nullable=False,
    )

    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
