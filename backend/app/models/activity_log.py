from datetime import datetime
from typing import Any

from sqlalchemy import (
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    JSON,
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
from backend.app.models.enums import ActivityLevel


class ActivityLog(Base):
    __tablename__ = "activity_logs"

    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "agent_id"],
            ["agents.project_id", "agents.id"],
            name="fk_activity_agent",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["project_id", "task_id"],
            ["tasks.project_id", "tasks.id"],
            name="fk_activity_task",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True,
        default=generate_id,
    )

    project_id: Mapped[str | None] = mapped_column(
        ForeignKey("projects.id", ondelete="RESTRICT"),
        nullable=True, index=True,
    )

    agent_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True,
    )

    task_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True,
    )

    level: Mapped[ActivityLevel] = mapped_column(
        enum_type(ActivityLevel),
        default=ActivityLevel.INFO,
        nullable=False, index=True,
    )

    event_type: Mapped[str] = mapped_column(
        String(100), nullable=False, index=True,
    )

    source: Mapped[str] = mapped_column(
        String(100), nullable=False,
    )

    message: Mapped[str] = mapped_column(
        Text, nullable=False,
    )

    details: Mapped[dict[str, Any]] = mapped_column(
        JSON, default=dict, nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now, nullable=False, index=True,
    )
