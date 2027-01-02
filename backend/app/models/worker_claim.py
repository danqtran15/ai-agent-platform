from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKeyConstraint, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.database.connection import Base
from backend.app.models.common import generate_id, utc_now


class WorkerClaim(Base):
    __tablename__ = "worker_claims"

    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "task_id"],
            ["tasks.project_id", "tasks.id"],
            name="fk_worker_claim_project_task",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["project_id", "agent_id"],
            ["agents.project_id", "agents.id"],
            name="fk_worker_claim_project_agent",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("task_id", "attempt_number", name="uq_worker_claim_task_attempt"),
        CheckConstraint("attempt_number >= 1", name="ck_worker_claim_attempt_number"),
        CheckConstraint("length(trim(worker_id)) BETWEEN 1 AND 100", name="ck_worker_claim_worker_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_id)
    project_id: Mapped[str] = mapped_column(String(36), nullable=False)
    task_id: Mapped[str] = mapped_column(String(36), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(36), nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    worker_id: Mapped[str] = mapped_column(String(100), nullable=False)
    claimed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
