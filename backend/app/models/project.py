from datetime import datetime

from sqlalchemy import DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.database.connection import Base
from backend.app.models.common import (
    generate_id,
    utc_now,
    enum_type,
)
from backend.app.models.enums import ProjectStatus


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=generate_id,
    )

    name: Mapped[str] = mapped_column(
        String(200),
        nullable=False,
    )

    description: Mapped[str] = mapped_column(
        Text,
        default="",
    )

    requirements: Mapped[str] = mapped_column(
        Text,
        default="",
    )

    workspace_path: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        unique=True,
    )

    status: Mapped[ProjectStatus] = mapped_column(
        enum_type(ProjectStatus),
        default=ProjectStatus.PLANNING,
        nullable=False,
        index=True,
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
