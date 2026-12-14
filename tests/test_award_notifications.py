from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal

import pytest
from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage
from sqlalchemy import select

from app.db.database import Database
from app.db.models import AwardEvent, AwardItem, AwardSyncState, Base, Notification, utcnow
from app.db.repository import Repository
from app.integrations.sheets.awards import AwardSnapshot
from app.modules.dkp.notifications import AwardNotifier
from app.workers.krp_verify import deliver_notifications

NOVEMBER = date(2026, 11, 1)


def student(name, amount=0, *, recipient="TokyoDance", source_id="CRP-20261125-0042", day=None):
    return AwardSnapshot(
        source="krp", source_id=source_id, recipient_main=recipient,
        occurred_on=day or date(2026, 11, 25), amount=Decimal(amount),
        status="Подтверждено" if amount else "На проверке", label="Ученики", student_nickname=name,
    )


def km(amount, *, recipient="TokyoDance", source_id="BL-20261125-01"):
    return AwardSnapshot(
        source="km", source_id=source_id, recipient_main=recipient,
        occurred_on=date(2026, 11, 25), amount=Decimal(amount),
        status="Подтверждено" if amount else "На проверке", label="Блесс",
    )


class Sheets:
    def __init__(self):
        self.rows = {"krp": [], "km": []}
        self.failures = {}
        self.total = Decimal(999)
        self.payout = None
        self.total_failure = None
        self.total_reads = []

    async def get_award_snapshot(self, source):
        if source in self.failures:
            raise self.failures[source]
        return list(self.rows[source])

    async def get_award_total(self, recipient_main, period_start):
        self.total_reads.append((recipient_main, period_start))
        if self.total_failure:
            raise self.total_failure
        return "Ноябрь 2026", self.total, self.payout


class Transport:
    def __init__(self):
        self.messages = []
        self.calls = []
        self.errors = []

    async def send_message(self, chat_id, text, *, parse_mode=None):
        assert parse_mode is None
        self.calls.append((chat_id, text))
        if self.errors:
            raise self.errors.pop(0)
        self.messages.append((chat_id, text))


@dataclass
class Harness:
    database: Database
    repository: Repository
    sheets: Sheets
    transport: Transport
    notifier: AwardNotifier

    async def rows(self, model):
        async with self.database.sessions() as session:
            statement = select(model)
            if hasattr(model, "id"):
                statement = statement.order_by(model.id)
            return list(await session.scalars(statement))

    async def due_now(self):
        async with self.repository.write_session() as session:
            for message in await session.scalars(select(Notification)):
                message.available_at = utcnow() - timedelta(seconds=1)


@pytest.fixture
async def harness(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'awards.sqlite3'}")
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    repository = Repository(database)
    sheets, transport = Sheets(), Transport()
    yield Harness(database, repository, sheets, transport, AwardNotifier(database, sheets, transport))
    await database.dispose()


async def test_baseline_is_atomic_across_sources_and_never_delivers_old_history(harness):
    await harness.repository.bind("123", "TokyoDance")
    harness.sheets.rows["krp"] = [student("OldStudent", 10)]
    harness.sheets.rows["km"] = [km(300)]
    harness.sheets.failures["km"] = RuntimeError("read unavailable")

    await harness.notifier.run_once()
    assert await harness.rows(AwardSyncState) == []
    assert await harness.rows(AwardItem) == []
    assert await harness.rows(AwardEvent) == []
    assert not harness.transport.calls

    harness.sheets.failures.clear()
    await harness.notifier.run_once(baseline_only=True)
    assert len(await harness.rows(AwardSyncState)) == 2
    assert len(await harness.rows(AwardItem)) == 2
    await harness.notifier.run_once()
    assert await harness.rows(AwardEvent) == []
    assert await harness.rows(Notification) == []
    assert not harness.transport.calls


async def test_partial_student_approvals_journal_items_and_group_only_new_awards(harness):
    await harness.repository.bind("123", "TokyoDance")
    harness.sheets.rows["krp"] = [student(f"Twink{i}") for i in range(6)]
    await harness.notifier.run_once()

    harness.sheets.rows["krp"] = [student(f"Twink{i}", 10 if i < 3 else 0) for i in range(6)]
    harness.sheets.payout = Decimal("1234567.8")
    harness.sheets.total = Decimal(373)
    await harness.notifier.run_once()
    assert len(harness.transport.messages) == 1
    assert "+30" in harness.transport.messages[0][1]
    assert "373" in harness.transport.messages[0][1]
    assert "Предварительная выплата за месяц:\n1 234 568 аден" in harness.transport.messages[0][1]
    first = await harness.rows(AwardEvent)
    assert len(first) == 3
    assert {e.student_nickname for e in first} == {"Twink0", "Twink1", "Twink2"}
    assert {e.delivery_state for e in first} == {"sent"}
    assert len({e.notification_id for e in first}) == 1

    harness.sheets.rows["krp"] = [student(f"Twink{i}", 10 if i < 5 else 0) for i in range(6)]
    harness.sheets.total = Decimal(811)
    await harness.notifier.run_once()
    assert len(harness.transport.messages) == 2
    second_message = harness.transport.messages[-1][1]
    assert "+20" in second_message and "811" in second_message
    assert "Twink3" in second_message and "Twink4" in second_message
    assert "Twink0" not in second_message and "Twink5" not in second_message
    assert len(await harness.rows(AwardEvent)) == 5
    assert len(await harness.rows(Notification)) == 2

    harness.sheets.rows["krp"].reverse()
    restarted = AwardNotifier(harness.database, harness.sheets, harness.transport)
    await restarted.run_once()
    assert len(await harness.rows(AwardEvent)) == 5
    assert len(harness.transport.messages) == 2


async def test_unbound_events_survive_until_binding_without_replaying_baseline(harness):
    harness.sheets.rows["krp"] = [student("OldStudent", 10)]
    await harness.notifier.run_once()
    harness.sheets.rows["krp"].append(student("NewStudent", 10))
    await harness.notifier.run_once()
    events = await harness.rows(AwardEvent)
    assert len(events) == 1 and events[0].delivery_state == "unbound"
    assert events[0].student_nickname == "NewStudent"
    assert not harness.transport.messages

    await harness.repository.bind("456", "TokyoDance")
    await AwardNotifier(harness.database, harness.sheets, harness.transport).run_once()
    assert len(harness.transport.messages) == 1
    chat, text = harness.transport.messages[0]
    assert chat == 456 and "NewStudent" in text and "OldStudent" not in text
    assert (await harness.rows(AwardEvent))[0].delivery_state == "sent"


async def test_old_period_award_uses_permanent_bind_and_original_period_total(harness):
    await harness.repository.bind("123", "TokyoDance")
    await harness.notifier.run_once()
    harness.sheets.rows["krp"] = [student("LateApproval", 10, day=date(2026, 11, 30))]
    # No current-period/eligibility API exists on the fake. Delivery must never
    # require current roster participation, even when processing next month.
    await harness.notifier.run_once()
    assert harness.transport.messages[0][0] == 123
    assert "Ноябрь 2026" in harness.transport.messages[0][1]
    assert harness.sheets.total_reads == [("TokyoDance", NOVEMBER)]
    assert (await harness.rows(AwardEvent))[0].period_start == NOVEMBER


async def test_baseline_award_amount_changes_are_corrections_including_cancellation(harness):
    await harness.repository.bind("123", "TokyoDance")
    harness.sheets.rows["krp"] = [student("Twink", 10)]
    await harness.notifier.run_once()
    for amount in (25, 5, 0, 10):
        row = student("Twink", amount)
        if amount == 0:
            row = replace(row, status="Отклонено")
        harness.sheets.rows["krp"] = [row]
        await harness.notifier.run_once()

    events = await harness.rows(AwardEvent)
    assert [(Decimal(e.previous_amount), Decimal(e.new_amount)) for e in events] == [
        (Decimal(10), Decimal(25)), (Decimal(25), Decimal(5)),
        (Decimal(5), Decimal(0)), (Decimal(0), Decimal(10)),
    ]
    assert {e.kind for e in events} == {"correction"}
    assert len(harness.transport.messages) == 4
    for _, text in harness.transport.messages:
        assert "Корректировка DKP" in text
        assert "999" in text
    assert "+15" in harness.transport.messages[0][1]
    assert "-20" in harness.transport.messages[1][1]
    assert "-5" in harness.transport.messages[2][1]
    assert len({e.revision for e in events}) == 4


async def test_same_km_has_separate_items_per_recipient(harness):
    await harness.repository.bind("123", "TokyoDance")
    await harness.repository.bind("456", "OtherMain")
    await harness.notifier.run_once()
    harness.sheets.rows["km"] = [km(170), km(200, recipient="OtherMain")]
    await harness.notifier.run_once()
    events = await harness.rows(AwardEvent)
    assert len(events) == 2
    assert len({e.award_key for e in events}) == 2
    assert {chat for chat, _ in harness.transport.messages} == {123, 456}
    assert all("Блесс" in text for _, text in harness.transport.messages)
    assert {Decimal(e.new_amount) for e in events} == {Decimal(170), Decimal(200)}


@pytest.mark.parametrize("label,amount,reason", [
    ("Герой", 400, "за геройство"),
    ("Прочее", 200, "по категории «Прочее»"),
])
async def test_unified_queue_reuses_km_baseline_and_notifies_new_categories_once(harness, label, amount, reason):
    await harness.repository.bind("123", "TokyoDance")
    previous_km = km(300)
    harness.sheets.rows["km"] = [previous_km]
    await harness.notifier.run_once()
    baseline = {state.source: state.initialized_at for state in await harness.rows(AwardSyncState)}

    # Renaming the tab does not change the snapshot source, original ID or key.
    # The unified queue adds new categories alongside the old confirmed rows.
    pending = replace(km(0, source_id="AW-20261125-01"), label=label)
    harness.sheets.rows["km"] = [pending, replace(previous_km)]
    harness.notifier = AwardNotifier(harness.database, harness.sheets, harness.transport)
    await harness.notifier.run_once()
    assert await harness.rows(AwardEvent) == []
    assert await harness.rows(Notification) == []
    assert {state.source: state.initialized_at for state in await harness.rows(AwardSyncState)} == baseline
    items = await harness.rows(AwardItem)
    assert {item.key for item in items} == {previous_km.key, pending.key}
    assert {item.source for item in items} == {"km"}

    approved = replace(pending, amount=Decimal(amount), status="Подтверждено")
    harness.sheets.rows["km"] = [previous_km, approved]
    harness.sheets.total = Decimal(1703)
    await harness.notifier.run_once()
    await harness.notifier.run_once()
    events = await harness.rows(AwardEvent)
    assert len(events) == 1 and events[0].award_key == pending.key
    assert events[0].source == "km" and events[0].kind == "award"
    assert len(harness.transport.messages) == 1
    message = harness.transport.messages[0][1]
    assert f"✅ Начислено +{amount} DKP {reason}" in message
    assert f"{label} · 25.11.2026" in message
    assert "Начисление: AW-20261125-01" in message
    assert "КМ" not in message and "Блесс" not in message
    assert "Всего DKP за этот период сейчас: 1 703" in message

    harness.sheets.rows["km"] = [previous_km, replace(approved, amount=Decimal(amount + 25))]
    harness.sheets.total = Decimal(1711)
    await harness.notifier.run_once()
    await harness.notifier.run_once()
    events = await harness.rows(AwardEvent)
    assert len(events) == 2 and events[-1].kind == "correction"
    assert len(harness.transport.messages) == 2
    message = harness.transport.messages[-1][1]
    assert "📝 Корректировка DKP" in message
    assert f"Было: {amount}\nСтало: {amount + 25}\nИзменение: +25 DKP" in message
    assert f"{label} · 25.11.2026" in message and "Начисление: AW-20261125-01" in message
    assert "КМ" not in message
    assert "Всего DKP за этот период сейчас: 1 711" in message


async def test_award_type_and_amount_correction_uses_current_category(harness):
    await harness.repository.bind("123", "TokyoDance")
    original = km(300)
    harness.sheets.rows["km"] = [original]
    await harness.notifier.run_once()

    harness.sheets.rows["km"] = [replace(original, label="Герой", amount=Decimal(400))]
    await harness.notifier.run_once()
    event, = await harness.rows(AwardEvent)
    assert event.award_key == original.key
    assert event.label == "Герой" and event.kind == "correction"
    assert (event.previous_amount, event.new_amount) == ("300", "400")
    text = harness.transport.messages[-1][1]
    assert "Корректировка DKP" in text and "Изменение: +100 DKP" in text
    assert "Герой · 25.11.2026" in text and f"Начисление: {original.source_id}" in text
    assert "Блесс" not in text and "КМ:" not in text


async def test_award_category_change_without_amount_change_does_not_create_event(harness):
    await harness.repository.bind("123", "TokyoDance")
    original = km(300)
    harness.sheets.rows["km"] = [original]
    await harness.notifier.run_once()

    harness.sheets.rows["km"] = [replace(original, label="Прочее")]
    await harness.notifier.run_once()
    item, = await harness.rows(AwardItem)
    assert item.key == original.key and item.label == "Прочее" and item.amount == "300"
    assert item.revision == 0
    assert await harness.rows(AwardEvent) == []
    assert await harness.rows(Notification) == []
    assert harness.transport.messages == []


async def test_period_reassignment_preserves_old_category_and_uses_new_category(harness):
    original = km(300)
    harness.sheets.rows["km"] = [original]
    await harness.notifier.run_once()

    harness.sheets.rows["km"] = [replace(original, label="Герой", amount=Decimal(400),
                                       occurred_on=date(2026, 12, 1))]
    await harness.notifier.run_once()
    events = await harness.rows(AwardEvent)
    assert [(e.label, e.period_start, e.previous_amount, e.new_amount) for e in events] == [
        ("Блесс", NOVEMBER, "300", "0"),
        ("Герой", date(2026, 12, 1), "0", "400"),
    ]
    assert {e.award_key for e in events} == {original.key}
    assert {e.kind for e in events} == {"correction"}


async def test_unicode_spelling_and_row_order_do_not_create_new_award(harness):
    await harness.repository.bind("123", "TokyoDance")
    await harness.notifier.run_once()
    harness.sheets.rows["krp"] = [student("Twink", 10)]
    await harness.notifier.run_once()
    harness.sheets.rows["krp"] = [student("ＴＷＩＮＫ", 10, recipient="TOKYODANCE")]
    await harness.notifier.run_once()
    assert len(await harness.rows(AwardItem)) == 1
    assert len(await harness.rows(AwardEvent)) == 1
    assert len(harness.transport.messages) == 1


async def test_one_failed_source_does_not_block_other_source_after_baseline(harness):
    await harness.repository.bind("123", "TokyoDance")
    await harness.notifier.run_once()
    harness.sheets.failures["krp"] = RuntimeError("bad KRP formula")
    harness.sheets.rows["km"] = [km(170)]
    await harness.notifier.run_once()
    assert len(harness.transport.messages) == 1
    assert (await harness.rows(AwardEvent))[0].source == "km"
    harness.sheets.failures.clear()
    await harness.notifier.run_once()
    assert len(harness.transport.messages) == 1


async def test_network_retry_preserves_events_and_reads_fresh_total(harness):
    await harness.repository.bind("123", "TokyoDance")
    await harness.notifier.run_once()
    harness.sheets.rows["krp"] = [student("Twink", 10)]
    harness.transport.errors = [TelegramNetworkError(method=SendMessage(chat_id=123, text="x"), message="offline")]
    await harness.notifier.run_once()
    assert not harness.transport.messages
    events = await harness.rows(AwardEvent)
    assert len(events) == 1 and events[0].delivery_state == "queued"
    queued = await harness.rows(Notification)
    assert len(queued) == 1 and queued[0].status == "failed"
    assert queued[0].available_at > utcnow()

    await harness.notifier.run_once()
    assert len(harness.transport.calls) == 1
    await harness.due_now()
    harness.sheets.total = Decimal(1521)
    await AwardNotifier(harness.database, harness.sheets, harness.transport).run_once()
    assert len(harness.transport.messages) == 1
    assert "1 521" in harness.transport.messages[0][1]
    assert len(await harness.rows(AwardEvent)) == len(await harness.rows(Notification)) == 1
    assert (await harness.rows(AwardEvent))[0].delivery_state == "sent"


async def test_blocked_bot_is_terminal_without_losing_journal(harness):
    await harness.repository.bind("123", "TokyoDance")
    await harness.notifier.run_once()
    harness.sheets.rows["krp"] = [student("Twink", 10)]
    harness.transport.errors = [TelegramForbiddenError(method=SendMessage(chat_id=123, text="x"), message="blocked")]
    await harness.notifier.run_once()
    event = (await harness.rows(AwardEvent))[0]
    notification = (await harness.rows(Notification))[0]
    assert event.delivery_state == "blocked"
    assert notification.retryable is False
    await harness.due_now()
    await harness.notifier.run_once()
    assert len(harness.transport.calls) == 1


async def test_telegram_retry_after_delays_delivery(harness):
    await harness.repository.bind("123", "TokyoDance")
    await harness.notifier.run_once()
    harness.sheets.rows["krp"] = [student("Twink", 10)]
    harness.transport.errors = [TelegramRetryAfter(
        method=SendMessage(chat_id=123, text="x"), message="flood", retry_after=120,
    )]
    before = utcnow()
    await harness.notifier.run_once()
    queued = (await harness.rows(Notification))[0]
    assert queued.available_at >= before + timedelta(seconds=120)
    assert queued.retryable is True
    assert not harness.transport.messages


async def test_sheet_total_failure_retries_without_fabricating_balance(harness):
    await harness.repository.bind("123", "TokyoDance")
    await harness.notifier.run_once()
    harness.sheets.rows["km"] = [km(170)]
    harness.sheets.total_failure = RuntimeError("Sheets read unavailable")
    await harness.notifier.run_once()
    assert len(await harness.rows(AwardEvent)) == 1
    assert not harness.transport.calls
    harness.sheets.total_failure = None
    await harness.due_now()
    await harness.notifier.run_once()
    assert len(harness.transport.messages) == 1
    assert "999" in harness.transport.messages[0][1]


async def test_missing_historical_roster_does_not_block_bound_recipient(harness):
    await harness.repository.bind("123", "TokyoDance")
    await harness.notifier.run_once()
    harness.sheets.rows["km"] = [km(170)]
    harness.sheets.total = None
    await harness.notifier.run_once()
    assert len(harness.transport.messages) == 1
    assert "недоступ" in harness.transport.messages[0][1].lower()
    assert (await harness.rows(AwardEvent))[0].delivery_state == "sent"


async def test_player_delivery_does_not_consume_agent_admin_report(harness):
    await harness.repository.bind("123", "TokyoDance")
    await harness.notifier.run_once()
    async with harness.repository.write_session() as session:
        session.add(Notification(dedupe_key="admin-report", chat_id=999, text="Admin report"))
    harness.sheets.rows["km"] = [km(170)]
    await harness.notifier.run_once()
    messages = await harness.rows(Notification)
    admin = next(n for n in messages if n.kind == "admin_report")
    assert admin.status == "pending"
    assert [chat for chat, _ in harness.transport.messages] == [123]


async def test_legacy_admin_delivery_does_not_consume_player_outbox(harness):
    async with harness.repository.write_session() as session:
        session.add_all([
            Notification(dedupe_key="player", kind="dkp_award", chat_id=123, text="Player award"),
            Notification(dedupe_key="admin", kind="admin_report", chat_id=456, text="Admin report"),
        ])
    assert await deliver_notifications(harness.database, harness.transport) == 1
    assert harness.transport.messages == [(456, "Admin report")]
    player = next(n for n in await harness.rows(Notification) if n.kind == "dkp_award")
    assert player.status == "pending"


async def test_concurrent_observers_create_one_item_revision(harness):
    await harness.notifier.run_once()
    observations = {"krp": [student("Twink", 10)], "km": []}
    other = AwardNotifier(harness.database, harness.sheets, harness.transport)
    await asyncio.gather(harness.notifier.observe(observations), other.observe(observations))
    events = await harness.rows(AwardEvent)
    assert len(events) == 1 and events[0].revision == 1
    assert len(await harness.rows(AwardItem)) == 1


async def test_rebinding_before_retry_does_not_deliver_to_old_telegram_id(harness):
    await harness.repository.bind("123", "TokyoDance")
    await harness.notifier.run_once()
    harness.sheets.rows["krp"] = [student("Twink", 10)]
    harness.transport.errors = [TelegramNetworkError(method=SendMessage(chat_id=123, text="x"), message="offline")]
    await harness.notifier.run_once()
    await harness.repository.unbind("123")
    await harness.repository.bind("456", "TokyoDance")
    await harness.due_now()
    await harness.notifier.run_once()
    await harness.notifier.run_once()
    assert [chat for chat, _ in harness.transport.messages] == [456]
    assert len(await harness.rows(AwardEvent)) == 1
    assert (await harness.rows(AwardEvent))[0].delivery_state == "sent"


@pytest.mark.parametrize("first_blocked", [False, True])
async def test_correction_waits_for_earlier_item_notification_to_finish(harness, first_blocked):
    await harness.repository.bind("123", "TokyoDance")
    await harness.notifier.run_once()
    harness.sheets.rows["krp"] = [student("Twink", 10)]
    harness.transport.errors = [TelegramNetworkError(
        method=SendMessage(chat_id=123, text="x"), message="offline",
    )]
    await harness.notifier.run_once()
    assert not harness.transport.messages

    harness.sheets.rows["krp"] = [student("Twink", 20)]
    await harness.notifier.run_once()
    assert len(harness.transport.calls) == 1
    assert not harness.transport.messages
    assert len(await harness.rows(AwardEvent)) == 2
    assert all(e.delivery_state != "sent" for e in await harness.rows(AwardEvent))

    await harness.due_now()
    if first_blocked:
        harness.transport.errors = [TelegramForbiddenError(
            method=SendMessage(chat_id=123, text="x"), message="blocked",
        )]
    await harness.notifier.run_once()
    await harness.notifier.run_once()
    events = await harness.rows(AwardEvent)
    assert events[0].delivery_state == ("blocked" if first_blocked else "sent")
    assert events[1].delivery_state == "sent"
    assert "Корректировка DKP" in harness.transport.messages[-1][1]
    if not first_blocked:
        assert "Начислено" in harness.transport.messages[0][1]
    assert len(harness.transport.messages) == (1 if first_blocked else 2)


@pytest.mark.parametrize("correction", [False, True])
async def test_large_unicode_and_decimal_batches_fit_telegram_without_lost_events(harness, correction):
    # Original spelling may be 128 code points while NFKC contracts it to the
    # existing 64-character nickname limit. IDs can also contain astral glyphs.
    recipient = "e\u0301" * 64
    source_id = "🎯" * 256
    names = ["\u1100\u1161" * 63 + chr(0x1100 + i // 21) + chr(0x1161 + i % 21) for i in range(23)]
    huge = Decimal("1E+1000")
    await harness.repository.bind("123", recipient)
    harness.sheets.rows["krp"] = [
        student(name, huge if correction else 0, recipient=recipient, source_id=source_id)
        for name in names
    ]
    await harness.notifier.run_once()
    harness.sheets.rows["krp"] = [
        student(name, huge * 2 if correction else huge, recipient=recipient, source_id=source_id)
        for name in names
    ]
    harness.sheets.total = huge * 23
    await harness.notifier.run_once()
    events = await harness.rows(AwardEvent)
    assert len(events) == 23
    assert {e.delivery_state for e in events} == {"sent"}
    assert len({e.award_key for e in events}) == 23
    assert {e.kind for e in events} == ({"correction"} if correction else {"award"})
    messages = [text for _, text in harness.transport.messages]
    assert len(messages) > 1
    assert all(len(text.encode("utf-16-le")) // 2 <= 4096 for text in messages)
    for name in names:
        assert sum(text.count(name) for text in messages) == 1
    sent_count = len(messages)
    await harness.notifier.run_once()
    assert len(harness.transport.messages) == sent_count


async def test_baseline_only_rejects_incomplete_persisted_baseline(harness):
    async with harness.repository.write_session() as session:
        session.add(AwardSyncState(source="krp", initialized_at=utcnow(), last_success_at=utcnow()))
    with pytest.raises(RuntimeError, match="[Ii]ncomplete"):
        await harness.notifier.run_once(baseline_only=True)
    assert {state.source for state in await harness.rows(AwardSyncState)} == {"krp"}
    assert not harness.transport.calls


async def test_km_delivery_refreshes_estimate_and_omits_missing_payout(harness):
    await harness.repository.bind("123", "TokyoDance")
    await harness.notifier.run_once()
    harness.sheets.rows["km"] = [km(100)]
    await harness.notifier.run_once()
    assert "аден" not in harness.transport.messages[-1][1]
    harness.sheets.payout = Decimal(900000)
    harness.sheets.rows["km"] = [km(200)]
    await harness.notifier.run_once()
    assert "Предварительная выплата за месяц:\n900 000 аден" in harness.transport.messages[-1][1]
