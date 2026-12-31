from datetime import datetime

from sqlalchemy import (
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
from backend.app.models.enums import MessageType


class AgentMessage(Base):
    __tablename__ = "agent_messages"

    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "sender_agent_id"],
            ["agents.project_id", "agents.id"],
            name="fk_message_sender",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["project_id", "recipient_agent_id"],
            ["agents.project_id", "agents.id"],
            name="fk_message_recipient",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["project_id", "task_id"],
            ["tasks.project_id", "tasks.id"],
            name="fk_message_task",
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

    sender_agent_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True,
    )

    recipient_agent_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True,
    )

    task_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True,
    )

    message_type: Mapped[MessageType] = mapped_column(
        enum_type(MessageType),
        default=MessageType.INFORMATION,
        nullable=False,
    )

    sender_type: Mapped[str] = mapped_column(
        String(20), nullable=False,
    )

    recipient_type: Mapped[str] = mapped_column(
        String(20), nullable=False,
    )

    content: Mapped[str] = mapped_column(
        Text, nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now, nullable=False,
    )

    read_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
