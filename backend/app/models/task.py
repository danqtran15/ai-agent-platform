from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.database.connection import Base
from backend.app.models.common import (
    generate_id,
    utc_now,
    enum_type,
)
from backend.app.models.enums import (
    TaskStatus,
    TaskPriority,
)


class Task(Base):
    __tablename__ = "tasks"

    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "plan_id"],
            ["project_plans.project_id", "project_plans.id"],
            name="fk_task_project_plan",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "plan_id",
            "plan_task_reference",
            name="uq_task_plan_reference",
        ),
        CheckConstraint(
            "(plan_id IS NULL AND plan_task_reference IS NULL) "
            "OR (plan_id IS NOT NULL "
            "AND plan_task_reference IS NOT NULL "
            "AND length(plan_task_reference) BETWEEN 1 AND 50)",
            name="ck_task_plan_reference_pair",
        ),
        ForeignKeyConstraint(
            ["project_id", "assigned_agent_id"],
            ["agents.project_id", "agents.id"],
            name="fk_task_project_agent",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "project_id",
            "id",
            name="uq_task_project_id",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="ck_task_attempt_count",
        ),
        CheckConstraint(
            "max_retries >= 0",
            name="ck_task_max_retries",
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=generate_id,
    )

    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )

    assigned_agent_id: Mapped[str | None] = mapped_column(
        String(36),
        nullable=True,
        index=True,
    )

    title: Mapped[str] = mapped_column(
        String(250),
        nullable=False,
    )

    description: Mapped[str] = mapped_column(
        Text,
        default="",
    )

    instructions: Mapped[str] = mapped_column(
        Text,
        default="",
    )

    acceptance_criteria: Mapped[str] = mapped_column(
        Text,
        default="",
    )

    status: Mapped[TaskStatus] = mapped_column(
        enum_type(TaskStatus),
        default=TaskStatus.PENDING,
        nullable=False,
        index=True,
    )

    priority: Mapped[TaskPriority] = mapped_column(
        enum_type(TaskPriority),
        default=TaskPriority.NORMAL,
        nullable=False,
        index=True,
    )

    attempt_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )

    max_retries: Mapped[int] = mapped_column(
        Integer,
        default=2,
        nullable=False,
    )

    result: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    error_message: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    blocked_reason: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        nullable=False,
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
        nullable=False,
    )


    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )

    plan_id: Mapped[str | None] = mapped_column(
        String(36),
        nullable=True,
        index=True,
    )

    plan_task_reference: Mapped[str | None] = mapped_column(
        String(50),
        nullable=True,
    )
