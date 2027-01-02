"""Persist scheduler ownership for each claimed task attempt.

Revision ID: c94d067ca4e1
Revises: bcbad820ee70
"""

from alembic import op
import sqlalchemy as sa


revision = "c94d067ca4e1"
down_revision = "bcbad820ee70"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "worker_claims",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("task_id", sa.String(36), nullable=False),
        sa.Column("agent_id", sa.String(36), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("worker_id", sa.String(100), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["project_id", "task_id"],
            ["tasks.project_id", "tasks.id"],
            name="fk_worker_claim_project_task",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "agent_id"],
            ["agents.project_id", "agents.id"],
            name="fk_worker_claim_project_agent",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("task_id", "attempt_number", name="uq_worker_claim_task_attempt"),
        sa.CheckConstraint("attempt_number >= 1", name="ck_worker_claim_attempt_number"),
        sa.CheckConstraint("length(trim(worker_id)) BETWEEN 1 AND 100", name="ck_worker_claim_worker_id"),
    )


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM worker_claims LIMIT 1")).first() is not None:
        raise RuntimeError("Cannot downgrade while worker claim history exists")
    op.drop_table("worker_claims")
