"""Observe ledger changes and queue player messages independently of vision jobs."""

import asyncio
import logging
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from sqlalchemy import func, select

from app.db.models import AwardEvent, AwardItem, AwardSyncState, Notification, User, utcnow
from app.db.repository import Repository
from app.modules.dkp.domain import normalize_nickname

logger = logging.getLogger(__name__)
SOURCES = ("krp", "km")
KIND = "dkp_award"
SNAPSHOT_FIELDS = ("source", "source_id", "recipient_main", "student_nickname", "label", "occurred_on", "period_start")


def number(value):
    decimal = Decimal(value)
    # Sheets permits very large finite numbers. Keep their exact coefficient in
    # scientific notation rather than expanding hundreds of digits in a message.
    if abs(decimal.adjusted()) > 32:
        return str(decimal)
    result = format(decimal, ",f").replace(",", " ")
    return result.rstrip("0").rstrip(".") if "." in result else result


def signed(value):
    return ("+" if Decimal(value) >= 0 else "") + number(value)


def event_text(events, period_title, total, payout):
    first = events[0]
    category = first.label.casefold() if first.source == "km" else ""
    previous = sum((Decimal(e.previous_amount) for e in events), Decimal(0))
    current = sum((Decimal(e.new_amount) for e in events), Decimal(0))
    if first.kind == "correction":
        lines = ["📝 Корректировка DKP", f"Было: {number(previous)}", f"Стало: {number(current)}",
                 f"Изменение: {signed(current - previous)} DKP"]
        if first.source == "krp":
            lines += [f"{e.student_nickname}: {number(e.previous_amount)} → {number(e.new_amount)} "
                      f"({signed(Decimal(e.new_amount) - Decimal(e.previous_amount))})" for e in events]
    else:
        if first.source == "krp":
            reason = "за учеников"
        else:
            reason = {"герой": "за геройство", "прочее": "по категории «Прочее»"}.get(category, "за КМ")
        lines = [f"✅ Начислено {signed(current - previous)} DKP {reason}"]
        if first.source == "krp":
            lines.append("Ученики: " + ", ".join(e.student_nickname for e in events))
    lines.insert(1, first.recipient_main)
    if first.source == "krp":
        lines.append(f"Заявка: {first.source_id}")
    else:
        identity_label = "Начисление" if category in {"герой", "прочее"} else "КМ"
        lines += [f"{first.label} · {first.occurred_on:%d.%m.%Y}", f"{identity_label}: {first.source_id}"]
    lines.append(f"Период: {period_title}")
    lines.append(f"Всего DKP за этот период сейчас: {number(total)}" if total is not None
                 else "Общий DKP за этот период недоступен в таблице.")
    if payout is not None:
        amount = f"{payout:,.0f}".replace(",", " ")
        lines.append(f"Предварительная выплата за месяц:\n{amount} аден")
    return "\n".join(lines)


class AwardNotifier:
    """The CLI holds dkp-notifier.lock for observation, batching and delivery.

    SQLite transactions also deduplicate observation revisions. No transaction is
    held over a network call. Telegram sendMessage cannot offer exactly-once delivery.
    """

    def __init__(self, database, sheets, transport):
        self.database = database
        self.repository = Repository(database)
        self.sheets = sheets
        self.transport = transport

    @staticmethod
    def _fields(snapshot):
        fields = {name: getattr(snapshot, name) for name in SNAPSHOT_FIELDS}
        fields["recipient_key"] = normalize_nickname(snapshot.recipient_main)
        return fields

    @staticmethod
    def _event(item, revision, previous, current, *, kind, part=0):
        return AwardEvent(award_key=item.key, revision=revision, part=part, kind=kind,
                          previous_amount=str(previous), new_amount=str(current),
                          **{name: getattr(item, name) for name in (*SNAPSHOT_FIELDS, "recipient_key")})

    async def _observe(self, session, snapshots, *, baseline):
        changed = 0
        for snapshot in snapshots:
            item = await session.get(AwardItem, snapshot.key)
            amount = Decimal(snapshot.amount)
            if not amount.is_finite() or amount < 0:
                raise ValueError("Invalid award amount")
            if item is None:
                item = AwardItem(key=snapshot.key, amount="0", sheet_status=snapshot.status,
                                 revision=0, **self._fields(snapshot))
                session.add(item)
                await session.flush()
            previous = Decimal(item.amount)
            reassigned = (item.recipient_key != normalize_nickname(snapshot.recipient_main)
                          or item.period_start != snapshot.period_start)
            if not baseline and (previous != amount or (reassigned and (previous or amount))):
                revision = item.revision + 1
                if reassigned:
                    if previous:
                        session.add(self._event(item, revision, previous, Decimal(0), kind="correction"))
                        changed += 1
                    for name, value in self._fields(snapshot).items():
                        setattr(item, name, value)
                    if amount:
                        session.add(self._event(item, revision, Decimal(0), amount, kind="correction", part=1))
                        changed += 1
                else:
                    # A first positive observation after a zero pending row is an
                    # award. Reinstatement after a previously observed award is a correction.
                    kind = "correction" if previous or item.revision else "award"
                    for name, value in self._fields(snapshot).items():
                        setattr(item, name, value)
                    session.add(self._event(item, revision, previous, amount, kind=kind))
                    changed += 1
                item.revision = revision
            for name, value in self._fields(snapshot).items():
                setattr(item, name, value)
            item.amount, item.sheet_status, item.seen_at = str(amount), snapshot.status, utcnow()
        return changed

    async def observe(self, snapshots):
        """Initialize both sources atomically, then commit each source independently."""
        errors = sum(isinstance(value, BaseException) for value in snapshots.values())
        counts = {"baseline": 0, "events": 0, "errors": errors}
        for source, result in snapshots.items():
            if isinstance(result, BaseException):
                logger.warning("Award snapshot unavailable source=%s error=%s", source, type(result).__name__)
        async with self.repository.write_session() as session:
            initialized = set(await session.scalars(select(AwardSyncState.source)))
            if initialized and initialized != set(SOURCES):
                raise RuntimeError("Incomplete award baseline; manual reconciliation required")
            if not initialized:
                if errors:
                    return counts
                for source in SOURCES:
                    self._validate_snapshot(source, snapshots[source])
                    await self._observe(session, snapshots[source], baseline=True)
                    session.add(AwardSyncState(source=source, initialized_at=utcnow(), last_success_at=utcnow()))
                counts["baseline"] = 1
                return counts
        for source in SOURCES:
            if isinstance(snapshots[source], BaseException):
                continue
            try:
                self._validate_snapshot(source, snapshots[source])
                async with self.repository.write_session() as session:
                    changes = await self._observe(session, snapshots[source], baseline=False)
                    state = await session.get(AwardSyncState, source)
                    state.last_success_at = utcnow()
                counts["events"] += changes
            except Exception as exc:
                counts["errors"] += 1
                logger.error("Award observation failed source=%s error=%s", source, type(exc).__name__)
        return counts

    @staticmethod
    def _validate_snapshot(source, snapshots):
        keys = [item.key for item in snapshots]
        if len(keys) != len(set(keys)) or any(item.source != source for item in snapshots):
            raise ValueError("Duplicate or mismatched award keys")

    @staticmethod
    async def _recipient(session, key):
        # Bindings are permanent identities; current-month eligibility is irrelevant.
        users = list(await session.scalars(select(User).where(User.active.is_(True), User.main_character.is_not(None))))
        matches = [user for user in users if normalize_nickname(user.main_character) == key]
        return matches[0] if len(matches) == 1 else None

    async def _queue(self):
        async with self.repository.write_session() as session:
            events = list(await session.scalars(select(AwardEvent).where(
                AwardEvent.delivery_state.in_(("pending", "unbound")), AwardEvent.notification_id.is_(None),
            ).order_by(AwardEvent.id)))
            groups = defaultdict(list)
            for event in events:
                recipient = await self._recipient(session, event.recipient_key)
                if recipient is None:
                    event.delivery_state = "unbound"
                    continue
                group = (recipient.telegram_user_id, event.recipient_key, event.source, event.source_id,
                         event.period_start, event.kind)
                groups[group].append(event)
            for group, pending in groups.items():
                while pending:
                    batch = []
                    for event in pending:
                        if len(batch) == 10 or any(e.award_key == event.award_key for e in batch):
                            break
                        preview = event_text([*batch, event], "М" * 128, Decimal("9" * 32), Decimal("9" * 32))
                        if batch and len(preview.encode("utf-16-le")) // 2 > 3500:
                            break
                        batch.append(event)
                    pending = pending[len(batch):]
                    # The events themselves are unique. A new delivery attempt
                    # after rebinding needs a new batch; retries retain its ID.
                    notification = Notification(kind=KIND, dedupe_key="dkp-awards:" + uuid4().hex,
                                                chat_id=group[0], text="")
                    session.add(notification)
                    await session.flush()
                    for event in batch:
                        event.notification_id = notification.id
                        event.delivery_state = "queued"

    async def _failure(self, notification_id, error, *, permanent=False, retry_after=None):
        async with self.repository.write_session() as session:
            saved = await session.get(Notification, notification_id)
            saved.attempts += 1
            saved.status = "failed"
            saved.last_error = type(error).__name__
            saved.retryable = not permanent
            delay = retry_after if retry_after is not None else min(3600, 15 * 2 ** min(saved.attempts, 8))
            saved.available_at = utcnow() + timedelta(seconds=max(1, delay))
            if permanent:
                for event in await session.scalars(select(AwardEvent).where(AwardEvent.notification_id == saved.id)):
                    event.delivery_state = "blocked"
        logger.warning("Award notification failed notification_id=%s error=%s", notification_id, type(error).__name__)

    async def deliver(self, stop_event=None):
        sent = errors = 0
        async with self.database.sessions() as session:
            rate_limit = await session.scalar(select(Notification.id).where(
                Notification.kind == KIND, Notification.status == "failed", Notification.retryable.is_(True),
                Notification.last_error == "TelegramRetryAfter", Notification.available_at > utcnow()).limit(1))
            if rate_limit:
                return {"notifications_sent": 0, "delivery_errors": 0}
            due = list(await session.scalars(select(Notification.id).where(
                Notification.kind == KIND, Notification.retryable.is_(True),
                Notification.status.in_(("pending", "failed")), Notification.available_at <= utcnow(),
            ).order_by(Notification.id).limit(100)))
        for notification_id in due:
            if stop_event and stop_event.is_set():
                break
            async with self.repository.write_session() as session:
                notification = await session.get(Notification, notification_id)
                events = list(await session.scalars(select(AwardEvent).where(
                    AwardEvent.notification_id == notification_id).order_by(AwardEvent.id)))
                if not events:
                    notification.retryable = False
                    notification.last_error = "MissingAwardEvents"
                    notification.status = "failed"
                    continue
                waiting = False
                for event in events:
                    earlier = await session.scalar(select(AwardEvent.id).where(
                        AwardEvent.award_key == event.award_key,
                        AwardEvent.recipient_key == event.recipient_key,
                        AwardEvent.id < event.id,
                        AwardEvent.delivery_state.not_in(("sent", "blocked")),
                    ).limit(1))
                    if earlier:
                        waiting = True
                        break
                if waiting:
                    continue
                user = await self._recipient(session, events[0].recipient_key)
                if user is None or user.telegram_user_id != notification.chat_id:
                    notification.retryable = False
                    notification.status = "failed"
                    notification.last_error = "BindingChanged"
                    for event in events:
                        event.delivery_state, event.notification_id = "unbound", None
                    continue
            try:
                # Refresh the ledger total at delivery/retry, never compute or
                # persist a second player balance. Text is only an audit of a message.
                title, total, payout = await self.sheets.get_award_total(
                    events[0].recipient_main, events[0].period_start,
                )
                message = event_text(events, title, total, payout)
                if len(message.encode("utf-16-le")) // 2 > 4096:
                    raise ValueError("Award message exceeds Telegram limit")
                async with self.repository.write_session() as session:
                    saved = await session.get(Notification, notification_id)
                    # Binding can change while the Sheets request is in progress.
                    user = await self._recipient(session, events[0].recipient_key)
                    if user is None or user.telegram_user_id != notification.chat_id:
                        continue
                    saved.text = message
                await self.transport.send_message(notification.chat_id, message, parse_mode=None)
            except TelegramRetryAfter as exc:
                await self._failure(notification_id, exc, retry_after=exc.retry_after)
                errors += 1
                break
            except (TelegramForbiddenError, TelegramBadRequest) as exc:
                await self._failure(notification_id, exc, permanent=True)
                errors += 1
            except Exception as exc:
                await self._failure(notification_id, exc)
                errors += 1
            else:
                async with self.repository.write_session() as session:
                    saved = await session.get(Notification, notification_id)
                    saved.status, saved.last_error, saved.sent_at = "sent", None, utcnow()
                    saved.attempts += 1
                    for event in await session.scalars(select(AwardEvent).where(AwardEvent.notification_id == notification_id)):
                        event.delivery_state = "sent"
                sent += 1
        return {"notifications_sent": sent, "delivery_errors": errors}

    async def run_once(self, stop_event=None, baseline_only=False):
        if stop_event and stop_event.is_set():
            return {"stopped": 1}
        if baseline_only:
            async with self.database.sessions() as session:
                initialized = set(await session.scalars(select(AwardSyncState.source)))
                if initialized and initialized != set(SOURCES):
                    raise RuntimeError("Incomplete award baseline; manual reconciliation required")
                if initialized:
                    return {"baseline": 0, "already_initialized": 1}
        results = await asyncio.gather(*(self.sheets.get_award_snapshot(source) for source in SOURCES),
                                       return_exceptions=True)
        counts = await self.observe(dict(zip(SOURCES, results)))
        if baseline_only or (stop_event and stop_event.is_set()):
            return counts
        await self._queue()
        counts.update(await self.deliver(stop_event))
        async with self.database.sessions() as session:
            counts.update({f"events_{state}": count for state, count in await session.execute(
                select(AwardEvent.delivery_state, func.count()).group_by(AwardEvent.delivery_state))})
        return counts
