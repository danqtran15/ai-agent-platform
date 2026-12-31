from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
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
    AgentRole,
    SandboxMode,
)


class Agent(Base):
    __tablename__ = "agents"

    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "role",
            name="uq_agent_project_role",
        ),
        UniqueConstraint(
            "project_id",
            "id",
            name="uq_agent_project_id",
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

    name: Mapped[str] = mapped_column(
        String(200),
        nullable=False,
    )

    role: Mapped[AgentRole] = mapped_column(
        enum_type(AgentRole),
        nullable=False,
    )

    instructions: Mapped[str] = mapped_column(
        Text,
        default="",
    )

    model: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
    )

    sandbox_mode: Mapped[SandboxMode] = mapped_column(
        enum_type(SandboxMode),
        default=SandboxMode.READ_ONLY,
        nullable=False,
    )

    enabled: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        nullable=False,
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
