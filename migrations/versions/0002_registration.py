"""Admin-reviewed registration and its Telegram delivery outbox.

Revision ID: 0002
Revises: 0001
"""
import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "registration_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("telegram_display_name", sa.String(256), nullable=False),
        sa.Column("requested_main", sa.String(128), nullable=False),
        sa.Column("normalized_main", sa.String(256), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("reviewed_at", sa.DateTime()),
        sa.Column("reviewed_by", sa.BigInteger()),
        sa.CheckConstraint("status IN ('pending','approved','rejected','cancelled')", name="ck_registration_status"),
    )
    op.create_index("ix_registration_requests_user_id", "registration_requests", ["user_id"])
    op.create_index("ix_registration_requests_status", "registration_requests", ["status"])
    op.create_index("uq_registration_pending_user", "registration_requests", ["user_id"],
                    unique=True, sqlite_where=sa.text("status = 'pending'"))
    op.create_table(
        "registration_notifications",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("request_id", sa.Integer(), sa.ForeignKey("registration_requests.id", ondelete="CASCADE"), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("available_at", sa.DateTime(), nullable=False),
        sa.Column("last_error", sa.Text()),
        sa.Column("sent_at", sa.DateTime()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("kind IN ('admin_request','player_decision')", name="ck_registration_notification_kind"),
        sa.CheckConstraint("status IN ('pending','sent','failed','cancelled')", name="ck_registration_notification_status"),
        sa.UniqueConstraint("request_id", "chat_id", "kind", name="uq_registration_notification"),
    )
    op.create_index("ix_registration_notifications_status", "registration_notifications", ["status"])


def downgrade() -> None:
    op.drop_table("registration_notifications")
    op.drop_table("registration_requests")
