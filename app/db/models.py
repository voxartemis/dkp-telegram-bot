from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator


def utcnow() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator):
    """SQLite stores UTC without an offset; Python always receives aware UTC."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("UTCDateTime requires a timezone-aware datetime")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect):
        return value.replace(tzinfo=UTC) if value is not None else None


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    telegram_username: Mapped[str | None] = mapped_column(String(64))
    username_key: Mapped[str | None] = mapped_column(String(64), unique=True)
    main_character: Mapped[str | None] = mapped_column(String(128))
    active: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)


class RegistrationRequest(Base):
    __tablename__ = "registration_requests"
    __table_args__ = (
        CheckConstraint("status IN ('pending','approved','rejected','cancelled')", name="ck_registration_status"),
        Index("uq_registration_pending_user", "user_id", unique=True, sqlite_where=text("status = 'pending'")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    telegram_display_name: Mapped[str] = mapped_column(String(256))
    requested_main: Mapped[str] = mapped_column(String(128))
    normalized_main: Mapped[str] = mapped_column(String(256))
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    reviewed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    reviewed_by: Mapped[int | None] = mapped_column(BigInteger)
    user: Mapped[User] = relationship()


class RegistrationNotification(Base):
    """Registration messages are independent of the DKP agent report destination."""

    __tablename__ = "registration_notifications"
    __table_args__ = (
        CheckConstraint("kind IN ('admin_request','player_decision')", name="ck_registration_notification_kind"),
        CheckConstraint("status IN ('pending','sent','failed','cancelled')", name="ck_registration_notification_status"),
        UniqueConstraint("request_id", "chat_id", "kind", name="uq_registration_notification"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("registration_requests.id", ondelete="CASCADE"))
    chat_id: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    available_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    last_error: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    request: Mapped[RegistrationRequest] = relationship()


class Submission(Base):
    __tablename__ = "krp_submissions"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','processing','awaiting_review','approved','rejected','mixed')",
            name="ck_submission_status",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String(48), unique=True)
    draft_token: Mapped[str] = mapped_column(String(128), unique=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    main_character: Mapped[str] = mapped_column(String(128))
    period_title: Mapped[str] = mapped_column(String(128))
    period_start: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(32), default="pending", server_default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    agent_processed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    agent_run_id: Mapped[str | None] = mapped_column(String(128))
    agent_result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    user: Mapped[User] = relationship()
    students: Mapped[list[Student]] = relationship(back_populates="submission", cascade="all, delete-orphan")
    images: Mapped[list[Image]] = relationship(back_populates="submission", cascade="all, delete-orphan")
    job: Mapped[ProcessingJob | None] = relationship(back_populates="submission", cascade="all, delete-orphan", uselist=False)

    @property
    def submitted_at(self) -> datetime:
        """Final «Готово» timestamp; drafts never create a Submission row.

        One immutable timestamp determines attribution. The alias avoids a second
        competing submission clock while keeping the original schema name.
        """
        return self.created_at


class Student(Base):
    __tablename__ = "krp_students"
    __table_args__ = (
        CheckConstraint("status IN ('pending','approved','rejected')", name="ck_student_status"),
        UniqueConstraint("submission_id", "normalized_nickname", name="uq_submission_student"),
        Index(
            "uq_krp_students_reserved_nickname", "normalized_nickname", unique=True,
            sqlite_where=text("status IN ('pending','approved')"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    submission_id: Mapped[int] = mapped_column(ForeignKey("krp_submissions.id", ondelete="CASCADE"), index=True)
    nickname: Mapped[str] = mapped_column(String(128))
    normalized_nickname: Mapped[str] = mapped_column(String(256))
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    detected_cycle_contribution: Mapped[int | None] = mapped_column(Integer)
    detected_total_contribution: Mapped[int | None] = mapped_column(Integer)
    agent_result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    agent_comment: Mapped[str | None] = mapped_column(Text)
    submission: Mapped[Submission] = relationship(back_populates="students")


class Image(Base):
    __tablename__ = "krp_images"
    __table_args__ = (UniqueConstraint("submission_id", "telegram_file_unique_id", name="uq_submission_image"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    submission_id: Mapped[int] = mapped_column(ForeignKey("krp_submissions.id", ondelete="CASCADE"), index=True)
    telegram_file_id: Mapped[str] = mapped_column(Text)
    telegram_file_unique_id: Mapped[str] = mapped_column(String(256))
    local_path: Mapped[str | None] = mapped_column(Text)
    media_group_id: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    submission: Mapped[Submission] = relationship(back_populates="images")


class ProcessingJob(Base):
    __tablename__ = "processing_jobs"
    __table_args__ = (
        CheckConstraint("status IN ('pending','processing','done','failed')", name="ck_processing_job_status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    submission_id: Mapped[int] = mapped_column(ForeignKey("krp_submissions.id", ondelete="CASCADE"), unique=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending", index=True)
    phase: Mapped[str] = mapped_column(String(32), default="verification", server_default="verification")
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    available_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    locked_until: Mapped[datetime | None] = mapped_column(UTCDateTime())
    locked_by: Mapped[str | None] = mapped_column(String(128))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)
    submission: Mapped[Submission] = relationship(back_populates="job")


class FSMRecord(Base):
    __tablename__ = "fsm_sessions"

    key: Mapped[str] = mapped_column(String(256), primary_key=True)
    state: Mapped[str | None] = mapped_column(String(128))
    data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (CheckConstraint("status IN ('pending','sent','failed')", name="ck_notification_status"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    dedupe_key: Mapped[str] = mapped_column(String(256), unique=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    text: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    available_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    last_error: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    kind: Mapped[str] = mapped_column(String(32), default="admin_report", server_default="admin_report", index=True)
    retryable: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")


class AwardSyncState(Base):
    __tablename__ = "award_sync_state"

    source: Mapped[str] = mapped_column(String(16), primary_key=True)
    initialized_at: Mapped[datetime] = mapped_column(UTCDateTime())
    last_success_at: Mapped[datetime] = mapped_column(UTCDateTime())


class AwardItem(Base):
    """Last observed ledger item, never an independently calculated player balance."""

    __tablename__ = "award_items"
    key: Mapped[str] = mapped_column(String(768), primary_key=True)
    source: Mapped[str] = mapped_column(String(16), index=True)
    source_id: Mapped[str] = mapped_column(String(256))
    recipient_main: Mapped[str] = mapped_column(String(128))
    recipient_key: Mapped[str] = mapped_column(String(256), index=True)
    student_nickname: Mapped[str] = mapped_column(String(128))
    label: Mapped[str] = mapped_column(String(128))
    occurred_on: Mapped[date] = mapped_column(Date)
    period_start: Mapped[date] = mapped_column(Date)
    amount: Mapped[str] = mapped_column(String(64))
    sheet_status: Mapped[str] = mapped_column(String(32))
    revision: Mapped[int] = mapped_column(Integer, default=0)
    seen_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class AwardEvent(Base):
    """Immutable observed changes, with per-item delivery state and optional outbox batch."""

    __tablename__ = "award_events"
    __table_args__ = (
        UniqueConstraint("award_key", "revision", "part", name="uq_award_event_revision"),
        CheckConstraint("kind IN ('award','correction')", name="ck_award_event_kind"),
        CheckConstraint("delivery_state IN ('pending','unbound','queued','sent','blocked')", name="ck_award_delivery_state"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    award_key: Mapped[str] = mapped_column(ForeignKey("award_items.key"), index=True)
    revision: Mapped[int] = mapped_column(Integer)
    part: Mapped[int] = mapped_column(Integer, default=0)
    kind: Mapped[str] = mapped_column(String(16))
    source: Mapped[str] = mapped_column(String(16))
    source_id: Mapped[str] = mapped_column(String(256))
    recipient_main: Mapped[str] = mapped_column(String(128))
    recipient_key: Mapped[str] = mapped_column(String(256), index=True)
    student_nickname: Mapped[str] = mapped_column(String(128))
    label: Mapped[str] = mapped_column(String(128))
    occurred_on: Mapped[date] = mapped_column(Date)
    period_start: Mapped[date] = mapped_column(Date)
    previous_amount: Mapped[str] = mapped_column(String(64))
    new_amount: Mapped[str] = mapped_column(String(64))
    delivery_state: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    notification_id: Mapped[int | None] = mapped_column(ForeignKey("notifications.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
