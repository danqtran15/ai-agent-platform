from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    String,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.database.connection import Base
from backend.app.models.common import utc_now


class TaskDependency(Base):
    __tablename__ = "task_dependencies"

    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "task_id"],
            ["tasks.project_id", "tasks.id"],
            name="fk_dependency_task",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["project_id", "depends_on_task_id"],
            ["tasks.project_id", "tasks.id"],
            name="fk_dependency_prerequisite",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "task_id != depends_on_task_id",
            name="ck_dependency_not_self",
        ),
    )

    project_id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
    )

    task_id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
    )

    depends_on_task_id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        index=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        nullable=False,
    )
