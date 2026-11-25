"""Ledger award observations and durable player notifications."""

import sqlalchemy as sa
from alembic import op

revision = "0003_award_notifications"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("notifications", sa.Column("kind", sa.String(32), nullable=False, server_default="admin_report"))
    op.add_column("notifications", sa.Column("retryable", sa.Boolean(), nullable=False, server_default="1"))
    op.create_index("ix_notifications_kind", "notifications", ["kind"])
    op.create_table("award_sync_state",
        sa.Column("source", sa.String(16), primary_key=True),
        sa.Column("initialized_at", sa.DateTime(), nullable=False),
        sa.Column("last_success_at", sa.DateTime(), nullable=False))
    op.create_table("award_items",
        sa.Column("key", sa.String(768), primary_key=True),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("source_id", sa.String(256), nullable=False),
        sa.Column("recipient_main", sa.String(128), nullable=False),
        sa.Column("recipient_key", sa.String(256), nullable=False),
        sa.Column("student_nickname", sa.String(128), nullable=False),
        sa.Column("label", sa.String(128), nullable=False),
        sa.Column("occurred_on", sa.Date(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("amount", sa.String(64), nullable=False),
        sa.Column("sheet_status", sa.String(32), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("seen_at", sa.DateTime(), nullable=False))
    op.create_index("ix_award_items_source", "award_items", ["source"])
    op.create_index("ix_award_items_recipient_key", "award_items", ["recipient_key"])
    op.create_table("award_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("award_key", sa.String(768), sa.ForeignKey("award_items.key"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("part", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("source_id", sa.String(256), nullable=False),
        sa.Column("recipient_main", sa.String(128), nullable=False),
        sa.Column("recipient_key", sa.String(256), nullable=False),
        sa.Column("student_nickname", sa.String(128), nullable=False),
        sa.Column("label", sa.String(128), nullable=False),
        sa.Column("occurred_on", sa.Date(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("previous_amount", sa.String(64), nullable=False),
        sa.Column("new_amount", sa.String(64), nullable=False),
        sa.Column("delivery_state", sa.String(16), nullable=False),
        sa.Column("notification_id", sa.Integer(), sa.ForeignKey("notifications.id")),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("award_key", "revision", "part", name="uq_award_event_revision"),
        sa.CheckConstraint("kind IN ('award','correction')", name="ck_award_event_kind"),
        sa.CheckConstraint("delivery_state IN ('pending','unbound','queued','sent','blocked')", name="ck_award_delivery_state"))
    for column in ("award_key", "recipient_key", "delivery_state", "notification_id"):
        op.create_index(f"ix_award_events_{column}", "award_events", [column])


def downgrade():
    op.drop_table("award_events")
    op.drop_table("award_items")
    op.drop_table("award_sync_state")
    op.drop_index("ix_notifications_kind", table_name="notifications")
    op.drop_column("notifications", "retryable")
    op.drop_column("notifications", "kind")
