from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    Index,
    JSON,
    String,
    UniqueConstraint,
    text,
)

from sqlalchemy.orm import Mapped, mapped_column

from backend.app.database.connection import Base

from backend.app.models.common import (
    generate_id,
    utc_now,
)


class ProjectPlanRecord(Base):
    __tablename__ = "project_plans"

    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "id",
            name="uq_project_plan_project_id",
        ),
        Index(
            "uq_project_plans_delegated_project",
            "project_id",
            unique=True,
            sqlite_where=text("delegated_at IS NOT NULL"),
        ),
        CheckConstraint(
            "delegated_at IS NULL OR status = 'ready'",
            name="ck_project_plan_delegated_ready",
        ),
        UniqueConstraint(
            "project_id",
            "version",
            name="uq_project_plans_project_version",
        ),
        UniqueConstraint(
            "project_id",
            "content_hash",
            "context_hash",
            name="uq_project_plans_content_context",
        ),
        ForeignKeyConstraint(
            ["project_id", "manager_agent_id"],
            ["agents.project_id", "agents.id"],
            ondelete="RESTRICT",
            name="fk_project_plans_manager",
        ),
        CheckConstraint(
            "version >= 1",
            name="ck_project_plans_version",
        ),
        CheckConstraint(
            "status IN ('ready', 'needs_clarification')",
            name="ck_project_plans_status",
        ),
        CheckConstraint(
            "length(content_hash) = 64",
            name="ck_project_plans_content_hash",
        ),
        CheckConstraint(
            "length(context_hash) = 64",
            name="ck_project_plans_context_hash",
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=generate_id,
    )

    project_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey(
            "projects.id",
            ondelete="RESTRICT",
        ),
        nullable=False,
        index=True,
    )

    manager_agent_id: Mapped[str] = mapped_column(
        String(36),
        nullable=False,
    )

    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )

    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        index=True,
    )

    schema_version: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
    )

    content: Mapped[dict] = mapped_column(
        JSON,
        nullable=False,
    )

    content_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )

    context_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        nullable=False,
    )

    delegated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
