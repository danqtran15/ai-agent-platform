from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.database.connection import Base
from backend.app.models.common import (
    generate_id,
    utc_now,
)


class TokenUsage(Base):
    __tablename__ = "token_usage"

    __table_args__ = (
        CheckConstraint(
            "input_tokens >= 0 AND "
            "cached_input_tokens >= 0 AND "
            "output_tokens >= 0 AND "
            "reasoning_output_tokens >= 0 AND "
            "total_tokens >= 0",
            name="ck_token_usage_nonnegative",
        ),
        CheckConstraint(
            "cached_input_tokens <= input_tokens",
            name="ck_cached_input_tokens",
        ),
        CheckConstraint(
            "reasoning_output_tokens <= output_tokens",
            name="ck_reasoning_output_tokens",
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True,
        default=generate_id,
    )

    task_run_id: Mapped[str] = mapped_column(
        ForeignKey("task_runs.id", ondelete="RESTRICT"),
        nullable=False, unique=True,
    )

    model: Mapped[str | None] = mapped_column(
        String(100), nullable=True,
    )

    input_tokens: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False,
    )

    cached_input_tokens: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False,
    )

    output_tokens: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False,
    )

    reasoning_output_tokens: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False,
    )

    total_tokens: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False,
    )

    context_window: Mapped[int | None] = mapped_column(
        Integer, nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now, nullable=False,
    )
