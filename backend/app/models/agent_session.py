from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKeyConstraint,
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
from backend.app.models.enums import SessionStatus


class AgentSession(Base):
    __tablename__ = "agent_sessions"

    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "agent_id"],
            ["agents.project_id", "agents.id"],
            name="fk_session_project_agent",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "project_id",
            "agent_id",
            "id",
            name="uq_session_project_agent_id",
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=generate_id,
    )

    project_id: Mapped[str] = mapped_column(
        String(36),
        nullable=False,
        index=True,
    )

    agent_id: Mapped[str] = mapped_column(
        String(36),
        nullable=False,
        index=True,
    )

    codex_thread_id: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        unique=True,
    )

    workspace_path: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )

    status: Mapped[SessionStatus] = mapped_column(
        enum_type(SessionStatus),
        default=SessionStatus.IDLE,
        nullable=False,
        index=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        nullable=False,
    )

    last_active_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        nullable=False,
    )

    closed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
