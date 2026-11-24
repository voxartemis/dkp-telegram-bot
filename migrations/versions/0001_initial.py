"""Operational state, durable drafts and processing outbox. No DKP balances.

Revision ID: 0001
Revises:
"""
import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("telegram_user_id", sa.BigInteger(), nullable=False, unique=True),
        sa.Column("telegram_username", sa.String(64)),
        sa.Column("username_key", sa.String(64), unique=True),
        sa.Column("main_character", sa.String(128)),
        sa.Column("active", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "krp_submissions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("public_id", sa.String(48), nullable=False, unique=True),
        sa.Column("draft_token", sa.String(128), nullable=False, unique=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("main_character", sa.String(128), nullable=False),
        sa.Column("period_title", sa.String(128), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("agent_processed_at", sa.DateTime()),
        sa.Column("agent_run_id", sa.String(128)),
        sa.Column("agent_result", sa.JSON()),
        sa.CheckConstraint("status IN ('pending','processing','awaiting_review','approved','rejected','mixed')", name="ck_submission_status"),
    )
    op.create_index("ix_krp_submissions_status", "krp_submissions", ["status"])
    op.create_table(
        "krp_students",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("submission_id", sa.Integer(), sa.ForeignKey("krp_submissions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("nickname", sa.String(128), nullable=False),
        sa.Column("normalized_nickname", sa.String(256), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("detected_cycle_contribution", sa.Integer()),
        sa.Column("detected_total_contribution", sa.Integer()),
        sa.Column("agent_result", sa.JSON()),
        sa.Column("agent_comment", sa.Text()),
        sa.CheckConstraint("status IN ('pending','approved','rejected')", name="ck_student_status"),
        sa.UniqueConstraint("submission_id", "normalized_nickname", name="uq_submission_student"),
    )
    op.create_index("ix_krp_students_submission_id", "krp_students", ["submission_id"])
    op.create_index("uq_krp_students_reserved_nickname", "krp_students", ["normalized_nickname"],
                    unique=True, sqlite_where=sa.text("status IN ('pending','approved')"))
    op.create_table(
        "krp_images",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("submission_id", sa.Integer(), sa.ForeignKey("krp_submissions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("telegram_file_id", sa.Text(), nullable=False),
        sa.Column("telegram_file_unique_id", sa.String(256), nullable=False),
        sa.Column("local_path", sa.Text()),
        sa.Column("media_group_id", sa.String(128)),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("submission_id", "telegram_file_unique_id", name="uq_submission_image"),
    )
    op.create_index("ix_krp_images_submission_id", "krp_images", ["submission_id"])
    op.create_table(
        "processing_jobs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("submission_id", sa.Integer(), sa.ForeignKey("krp_submissions.id", ondelete="CASCADE"), nullable=False, unique=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("phase", sa.String(32), nullable=False, server_default="verification"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("available_at", sa.DateTime(), nullable=False),
        sa.Column("locked_until", sa.DateTime()),
        sa.Column("locked_by", sa.String(128)),
        sa.Column("last_error", sa.Text()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("status IN ('pending','processing','done','failed')", name="ck_processing_job_status"),
    )
    op.create_index("ix_processing_jobs_status", "processing_jobs", ["status"])
    op.create_table(
        "fsm_sessions",
        sa.Column("key", sa.String(256), primary_key=True),
        sa.Column("state", sa.String(128)),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "notifications",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("dedupe_key", sa.String(256), nullable=False, unique=True),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("available_at", sa.DateTime(), nullable=False),
        sa.Column("last_error", sa.Text()),
        sa.Column("sent_at", sa.DateTime()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("status IN ('pending','sent','failed')", name="ck_notification_status"),
    )
    op.create_index("ix_notifications_status", "notifications", ["status"])


def downgrade() -> None:
    op.drop_table("notifications")
    op.drop_table("fsm_sessions")
    op.drop_table("processing_jobs")
    op.drop_table("krp_images")
    op.drop_table("krp_students")
    op.drop_table("krp_submissions")
    op.drop_table("users")
