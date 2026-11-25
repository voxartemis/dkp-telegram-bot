"""Real aiogram dispatcher + SQLite, with Telegram/Sheets network boundaries faked."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.methods import GetMe, SendMessage
from aiogram.types import Chat, Message, MessageEntity, PhotoSize, Update, User
from sqlalchemy import func, select

from app.db.database import Database
from app.db.models import Base, Student, Submission
from app.db.repository import BindingChanged, Repository
from app.integrations.sheets.models import Period, PlayerDKP, QueueRecord, SheetsUnavailable
from app.modules.dkp.handlers import SubmissionForm, build_group_router, build_router
from app.modules.dkp.service import DKPService
from app.telegram.admin import build_admin_router
from app.telegram.middleware import PrivateUserMiddleware
from app.telegram.storage import SQLiteFSMStorage


class RecordingSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.sent: list = []
        self.fail_success_once = False

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, GetMe):
            return User(id=123456789, is_bot=True, first_name="BlackWood",
                        username="blackwood_clan_bot")
        if self.fail_success_once and isinstance(method, SendMessage) and method.text.startswith("Заявка CRP-"):
            self.fail_success_once = False
            raise TelegramNetworkError(method=method, message="simulated interrupted response")
        self.sent.append(method)
        return Message(message_id=len(self.sent), date=datetime.now(UTC),
                       chat=Chat(id=int(method.chat_id), type="private"), text=getattr(method, "text", None))

    async def stream_content(self, *args, **kwargs):
        raise AssertionError("Tests must not download through Telegram")
        yield b""  # pragma: no cover

    @property
    def texts(self):
        return [method.text for method in self.sent if isinstance(method, SendMessage)]


class SheetFixture:
    def __init__(self):
        self.period = Period("Ноябрь 2026", date(2026, 11, 1), date(2026, 12, 1), ("TokyoDance", "OtherMain"))
        self.registry = []
        self.unavailable_once = False
        self.balance_total = Decimal(340)
        self.balance_manual = Decimal(0)
        self.balance_hero = Decimal(0)
        self.balance_payout = Decimal(1234000000)
        self.period_reads = 0
        self.balance_reads = []

    async def get_active_period(self):
        self.period_reads += 1
        if self.unavailable_once:
            self.unavailable_once = False
            raise SheetsUnavailable("simulated temporary outage")
        return self.period

    async def get_student_registry(self):
        return self.registry

    async def get_period_at(self, submitted_at):
        return await self.get_active_period()

    async def get_queue_decisions(self):
        return self.registry

    async def get_player_dkp(self, main, *, period=None):
        period = period or await self.get_active_period()
        self.balance_reads.append((main, period))
        return PlayerDKP(main, period, Decimal(300), Decimal(40), self.balance_manual, self.balance_hero,
                         self.balance_total, self.balance_payout, Decimal(0))


def keyboard_texts(method):
    return [button.text for row in method.reply_markup.keyboard for button in row]


class Harness:
    def __init__(self, url: str, sheets=None, session=None):
        self.url = url
        self.database = Database(url)
        self.repository = Repository(self.database)
        self.sheets = sheets or SheetFixture()
        self.session = session or RecordingSession()
        self.bot = Bot("123456789:" + "A" * 35, session=self.session)
        self.settings = SimpleNamespace(telegram_admin_ids=[999], max_image_bytes=20_000_000,
                                        max_images_per_submission=50)
        self.dispatcher = Dispatcher(storage=SQLiteFSMStorage(self.database),
                                     events_isolation=SimpleEventIsolation())
        self.dispatcher.message.outer_middleware(PrivateUserMiddleware(self.repository))
        self.dispatcher.include_router(build_group_router(DKPService(self.repository, self.sheets)))
        self.dispatcher.include_router(build_admin_router(self.repository, self.sheets, self.settings))
        self.dispatcher.include_router(build_router(DKPService(self.repository, self.sheets), self.settings))
        self.update_id = 0

    async def send(self, text=None, *, user_id=123, username="player", photo=None, album=None,
                   chat_type="private", at=None, entities=None, caption=None, caption_entities=None,
                   thread_id=None, sender_chat=None, is_bot=False, reply_to_message=None):
        self.update_id += 1
        if entities is None and text and text.startswith("/"):
            entities = [MessageEntity(type="bot_command", offset=0, length=len(text.split()[0]))]
        message = Message(
            message_id=self.update_id, date=at or datetime(2026, 11, 20, 12, tzinfo=UTC),
            chat=Chat(id=user_id if chat_type == "private" else -100123, type=chat_type,
                      is_forum=True if thread_id is not None else None),
            from_user=User(id=user_id, is_bot=is_bot, first_name="Player", username=username),
            sender_chat=sender_chat, text=text, entities=entities,
            caption=caption, caption_entities=caption_entities,
            message_thread_id=thread_id, is_topic_message=True if thread_id is not None else None,
            reply_to_message=reply_to_message,
            photo=[PhotoSize(file_id=f"file-{photo}", file_unique_id=f"unique-{photo}", width=100, height=100,
                             file_size=1024)] if photo else None,
            media_group_id=album,
        )
        return await self.dispatcher.feed_update(self.bot, Update(update_id=self.update_id, message=message))

    def key(self, user_id=123):
        return StorageKey(bot_id=self.bot.id, chat_id=user_id, user_id=user_id)

    async def state(self):
        return await self.dispatcher.storage.get_state(self.key())

    async def data(self):
        return await self.dispatcher.storage.get_data(self.key())

    async def start_upload(self, nicknames="TwinkOne, TwinkTwo"):
        await self.repository.bind("123", "TokyoDance")
        await self.send("Внести учеников")
        await self.send(nicknames)

    async def close(self):
        await self.dispatcher.storage.close()
        await self.database.dispose()
        await self.bot.session.close()


@pytest.fixture
async def harness(tmp_path):
    value = Harness(f"sqlite+aiosqlite:///{tmp_path / 'telegram.db'}")
    async with value.database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield value
    await value.close()


async def test_unbound_user_cannot_start_or_read_dkp(harness):
    await harness.send("/start")
    assert "ещё не привязана" in harness.session.texts[-1]
    assert "Telegram ID" not in harness.session.texts[-1]
    assert keyboard_texts(harness.session.sent[-1]) == ["Регистрация"]
    await harness.send("Внести учеников")
    assert "нажмите «Регистрация»" in harness.session.texts[-1]
    assert keyboard_texts(harness.session.sent[-1]) == ["Регистрация"]
    await harness.send("Мой DKP")
    assert "не зарегистрированы" in harness.session.texts[-1]
    assert keyboard_texts(harness.session.sent[-1]) == ["Регистрация"]
    assert await harness.state() is None
    assert harness.sheets.period_reads == 0
    assert harness.sheets.balance_reads == []


async def test_binding_persists_while_monthly_eligibility_changes(harness):
    await harness.repository.bind("123", "TokyoDance")
    harness.sheets.period = Period("Декабрь 2026", date(2026, 12, 1), date(2027, 1, 1), ("OtherMain",))
    await harness.send("/start")
    assert keyboard_texts(harness.session.sent[-1]) == ["Мой DKP", "Внести учеников", "Мои окна", "Правила DKP", "Как получить DKP"]
    await harness.send("Внести учеников")
    assert harness.session.texts[-1] == "Вы не участвуете в распределении DKP текущего месяца."
    assert (await harness.repository.get_user(123)).active
    assert await harness.state() is None


async def test_start_displays_active_main_without_monthly_or_sheet_dependency(harness):
    await harness.repository.bind("123", "TokyoDance")
    harness.sheets.unavailable_once = True
    await harness.send("/start")
    assert harness.session.texts[-1] == "BlackWood Bot\nВаша основа: TokyoDance\nВыберите действие."
    assert keyboard_texts(harness.session.sent[-1]) == ["Мой DKP", "Внести учеников", "Мои окна", "Правила DKP", "Как получить DKP"]
    assert harness.sheets.unavailable_once
    await harness.repository.unbind("123")
    await harness.send("/start")
    assert "TokyoDance" not in harness.session.texts[-1]
    assert "ещё не привязана" in harness.session.texts[-1]
    assert "Telegram ID" not in harness.session.texts[-1]
    assert keyboard_texts(harness.session.sent[-1]) == ["Регистрация"]
    await harness.send("Мой DKP")
    assert keyboard_texts(harness.session.sent[-1]) == ["Регистрация"]
    assert harness.sheets.unavailable_once


@pytest.mark.parametrize("bound", [False, True])
async def test_idle_text_recovers_menu_and_explains_start_without_reading_sheets(harness, bound):
    if bound:
        await harness.repository.bind("123", "TokyoDance")
    harness.sheets.unavailable_once = True
    await harness.send("Где кнопки?")
    assert "/start" in harness.session.texts[-1]
    expected = ["Мой DKP", "Внести учеников", "Мои окна", "Правила DKP", "Как получить DKP"] if bound else ["Регистрация"]
    assert keyboard_texts(harness.session.sent[-1]) == expected
    assert harness.sheets.unavailable_once
    assert await harness.state() is None


@pytest.mark.parametrize("button,fragment", [("Правила DKP", "10%"), ("Как получить DKP", "10 000")])
async def test_info_is_available_to_bound_player_outside_roster_without_sheets(harness, button, fragment):
    await harness.repository.bind("123", "TokyoDance")
    harness.sheets.period = Period("Декабрь 2026", date(2026, 12, 1), date(2027, 1, 1), ("OtherMain",))
    harness.sheets.unavailable_once = True
    await harness.send(button)
    response = harness.session.sent[-1]
    assert response.parse_mode == "HTML"
    assert fragment in response.text
    assert keyboard_texts(response) == ["Мой DKP", "Внести учеников", "Мои окна", "Правила DKP", "Как получить DKP"]
    assert harness.sheets.unavailable_once
    assert harness.sheets.period_reads == 0
    assert harness.sheets.balance_reads == []
    assert await harness.state() is None


@pytest.mark.parametrize("button", ["Правила DKP", "Как получить DKP"])
@pytest.mark.parametrize("was_bound", [False, True])
async def test_manually_typed_info_is_denied_without_active_registration(harness, button, was_bound):
    if was_bound:
        await harness.repository.bind("123", "TokyoDance")
        await harness.repository.unbind("123")
    await harness.send(button)
    assert "не зарегистрированы" in harness.session.texts[-1]
    assert keyboard_texts(harness.session.sent[-1]) == ["Регистрация"]
    assert harness.sheets.period_reads == 0
    assert harness.sheets.balance_reads == []
    assert await harness.state() is None


@pytest.mark.parametrize("button", ["Правила DKP", "Как получить DKP"])
@pytest.mark.parametrize("stage", ["nicknames", "images"])
async def test_info_does_not_become_student_or_interrupt_submission(harness, button, stage):
    await harness.repository.bind("123", "TokyoDance")
    await harness.send("Внести учеников")
    if stage == "images":
        await harness.send("TwinkOne")
        await harness.send(photo="clan")
    old_state, old_data = await harness.state(), await harness.data()
    old_period_reads = harness.sheets.period_reads
    harness.sheets.unavailable_once = True
    await harness.send(button)
    response = harness.session.sent[-1]
    assert response.parse_mode == "HTML"
    assert response.reply_markup is None
    assert await harness.state() == old_state
    assert await harness.data() == old_data
    assert await harness.repository.list_pending() == []
    assert harness.sheets.period_reads == old_period_reads
    assert harness.sheets.unavailable_once


async def test_admin_commands_require_numeric_admin_id(harness):
    await harness.send("/start")
    await harness.send("/bind 123 TokyoDance")
    assert not (await harness.repository.get_user(123)).active
    await harness.send("/bind @player tokyoDANCE", user_id=999, username="clanleader")
    assert (await harness.repository.get_user(123)).main_character == "tokyoDANCE"
    assert "123 → tokyoDANCE" in harness.session.texts[-1]
    count = len(harness.session.sent)
    for command in ("/bindings", "/pending", "/submission CRP-20261120-0001", "/retry CRP-20261120-0001"):
        await harness.send(command)
    assert len(harness.session.sent) == count
    await harness.send("/unbind 123")
    assert (await harness.repository.get_user(123)).active
    await harness.send("/unbind @player", user_id=999, username="clanleader")
    assert not (await harness.repository.get_user(123)).active


async def test_group_messages_do_not_create_binding_or_expose_dkp(harness):
    await harness.send("/bind 123 TokyoDance", user_id=999, username="clanleader", chat_type="group")
    assert await harness.repository.get_user(123) is None
    assert harness.session.texts == []
    await harness.send("/start", chat_type="group")
    assert "личных сообщениях" in harness.session.texts[-1]


def mention_entity(text, username="@blackwood_clan_bot"):
    """Telegram entity positions are UTF-16 code units, not Python characters."""
    offset = len(text[:text.index(username)].encode("utf-16-le")) // 2
    return MessageEntity(type="mention", offset=offset, length=len(username.encode("utf-16-le")) // 2)


@pytest.mark.parametrize("chat_type,thread_id", [("group", None), ("supergroup", None), ("supergroup", 42)])
async def test_group_mention_returns_authors_sheet_balance_in_same_chat_and_topic(harness, chat_type, thread_id):
    await harness.repository.bind("123", "TokyoDance")
    text = "@blackwood_clan_bot dkp"
    await harness.send(text, entities=[mention_entity(text)], chat_type=chat_type, thread_id=thread_id)
    response = harness.session.sent[-1]
    assert isinstance(response, SendMessage)
    assert response.chat_id == -100123
    assert response.message_thread_id == thread_id
    assert response.reply_parameters.message_id == harness.update_id
    assert response.reply_markup is None
    assert response.text == "TokyoDance:\n\n340 DKP (1 234 000 000 аден)"
    harness.sheets.balance_total = Decimal(360)
    await harness.send(text, entities=[mention_entity(text)], chat_type=chat_type, thread_id=thread_id)
    assert "360 DKP" in harness.session.texts[-1]
    assert await harness.repository.list_pending() == []


async def test_group_mentions_handle_utf16_and_case_insensitive_username(harness):
    await harness.repository.bind("123", "TokyoDance")
    text = "🌲 👋 Привет, @BlackWood_Clan_Bot ДкП"
    await harness.send(text, entities=[mention_entity(text, "@BlackWood_Clan_Bot")], chat_type="supergroup")
    assert "340 DKP" in harness.session.texts[-1]


@pytest.mark.parametrize("alias,separator", [
    ("dkp", " "), ("DKP", "  "), ("DkP", "\t"),
    ("дкп", " "), ("ДКП", "\n"), ("ДкП", " \n\t"),
])
async def test_group_dkp_command_aliases_are_case_insensitive(harness, alias, separator):
    await harness.repository.bind("123", "TokyoDance")
    text = f"@blackwood_clan_bot{separator}{alias}"
    await harness.send(text, entities=[mention_entity(text)], chat_type="supergroup", thread_id=42)
    assert harness.session.texts == ["TokyoDance:\n\n340 DKP (1 234 000 000 аден)"]
    assert harness.session.sent[-1].message_thread_id == 42
    assert harness.sheets.period_reads == 1


@pytest.mark.parametrize("player_state", ["unbound", "bound", "sheets_unavailable"])
async def test_bare_group_tag_is_silent_before_identity_or_sheet_access(harness, monkeypatch, player_state):
    if player_state != "unbound":
        await harness.repository.bind("123", "TokyoDance")
    harness.sheets.unavailable_once = player_state == "sheets_unavailable"
    observed = []

    async def unexpected_observation(*args):
        observed.append(args)
        raise AssertionError("Ignored group tags must not touch user state")

    monkeypatch.setattr(harness.repository, "observe_user", unexpected_observation)
    text = "@blackwood_clan_bot"
    await harness.send(text, entities=[mention_entity(text)], chat_type="supergroup", thread_id=42)
    assert harness.session.sent == []
    assert observed == []
    assert harness.sheets.period_reads == 0
    assert harness.sheets.balance_reads == []
    assert harness.sheets.unavailable_once == (player_state == "sheets_unavailable")


@pytest.mark.parametrize("text,entity_username", [
    ("@another_bot dkp", "@another_bot"),
    ("@blackwood_clan_bot_extra dkp", "@blackwood_clan_bot_extra"),
    ("BlackWood", None),
    ("@blackwood_clan_bot", None),
    ("@blackwood_clan_bot dkp", None),
    ("@blackwood_clan_bot", "@blackwood_clan_bot"),
    ("@blackwood_clan_bot   ", "@blackwood_clan_bot"),
    ("@blackwood_clan_bot сколько у меня DKP?", "@blackwood_clan_bot"),
    ("dkp @blackwood_clan_bot", "@blackwood_clan_bot"),
    ("@blackwood_clan_bot test dkp", "@blackwood_clan_bot"),
    ("@blackwood_clan_bot dkp123", "@blackwood_clan_bot"),
    ("@blackwood_clan_bot дкп123", "@blackwood_clan_bot"),
    ("@blackwood_clan_bot /dkp", "@blackwood_clan_bot"),
    ("@blackwood_clan_bot dkp?", "@blackwood_clan_bot"),
    ("@blackwood_clan_bot: dkp", "@blackwood_clan_bot"),
    ("@blackwood_clan_botdkp", "@blackwood_clan_bot"),
    ("Мой DKP", None),
    ("Внести учеников", None),
    ("Правила DKP", None),
    ("Как получить DKP", None),
    (" \n\t", None),
    ("/start@another_bot", None),
])
async def test_unaddressed_group_messages_are_ignored(harness, text, entity_username):
    entities = [mention_entity(text, entity_username)] if entity_username else []
    await harness.send(text, entities=entities, chat_type="supergroup", thread_id=42)
    assert harness.session.texts == []
    assert await harness.repository.get_user(123) is None
    assert await harness.state() is None
    assert harness.sheets.period_reads == 0
    assert harness.sheets.balance_reads == []


async def test_group_text_mention_matches_bot_id_and_caption_mention_is_supported(harness):
    await harness.repository.bind("123", "TokyoDance")
    bot_user = User(id=harness.bot.id, is_bot=True, first_name="BlackWood")
    entity = MessageEntity(type="text_mention", offset=0, length=9, user=bot_user)
    await harness.send("BlackWood dkp", entities=[entity], chat_type="supergroup", thread_id=42)
    assert "340 DKP" in harness.session.texts[-1]
    caption = "🌲 @blackwood_clan_bot ДКП"
    await harness.send(photo="group-image", caption=caption, caption_entities=[mention_entity(caption)],
                       chat_type="supergroup", thread_id=42)
    assert len(harness.session.texts) == 2
    assert "340 DKP" in harness.session.texts[-1]
    assert await harness.repository.list_pending() == []


async def test_group_text_mention_of_other_user_does_not_expose_balance(harness):
    other_user = User(id=777, is_bot=False, first_name="Other")
    entity = MessageEntity(type="text_mention", offset=0, length=5, user=other_user)
    await harness.send("Other dkp", entities=[entity], chat_type="supergroup")
    assert harness.session.texts == []
    assert await harness.repository.get_user(123) is None


@pytest.mark.parametrize("failure", ["unbound", "ineligible", "sheets", "unexpected"])
async def test_group_errors_reply_in_same_topic_without_private_draft_language(harness, failure):
    if failure != "unbound":
        await harness.repository.bind("123", "TokyoDance")
    if failure == "ineligible":
        harness.sheets.period = Period("Декабрь 2026", date(2026, 12, 1), date(2027, 1, 1), ("OtherMain",))
    elif failure == "sheets":
        harness.sheets.unavailable_once = True
    elif failure == "unexpected":
        async def broken_period():
            raise RuntimeError("internal-only diagnostic")
        harness.sheets.get_active_period = broken_period
    text = "@blackwood_clan_bot dkp"
    await harness.send(text, entities=[mention_entity(text)], chat_type="supergroup", thread_id=42)
    response = harness.session.sent[-1]
    assert response.chat_id == -100123 and response.message_thread_id == 42
    assert response.reply_parameters.message_id == harness.update_id
    assert "черновик" not in response.text.casefold()
    assert "internal-only" not in response.text
    assert "Всего:" not in response.text
    assert response.reply_markup is None
    if failure == "unbound":
        assert "не зарегистрированы" in response.text
        assert "Откройте личный чат с ботом и нажмите «Регистрация»" in response.text
        assert "дождитесь подтверждения КЛ" in response.text
        assert harness.sheets.period_reads == 0
        assert harness.sheets.balance_reads == []
    elif failure == "ineligible":
        assert response.text == "TokyoDance:\n\n❌ Не участвует в периоде «Декабрь 2026»."
        assert harness.sheets.balance_reads == []
    elif failure == "sheets":
        assert "Не удалось получить DKP из Google Sheet" in response.text
        assert "не участвует" not in response.text.casefold()


@pytest.mark.parametrize("anonymous,is_bot", [(True, False), (False, True)])
async def test_anonymous_and_bot_group_senders_are_not_attributed_to_a_player(harness, anonymous, is_bot):
    await harness.repository.bind("123", "TokyoDance")
    text = "@blackwood_clan_bot dkp"
    sender_chat = Chat(id=-100123, type="supergroup", title="Clan") if anonymous else None
    await harness.send(text, entities=[mention_entity(text)], chat_type="supergroup", thread_id=42,
                       sender_chat=sender_chat, is_bot=is_bot)
    assert harness.session.texts == []


async def test_group_mentions_cannot_execute_admin_mutations(harness):
    await harness.repository.bind("999", "TokyoDance")
    text = "/bind 456 OtherMain @blackwood_clan_bot dkp"
    entities = [MessageEntity(type="bot_command", offset=0, length=5), mention_entity(text)]
    await harness.send(text, entities=entities, user_id=999, chat_type="supergroup", thread_id=42)
    assert await harness.repository.get_user(456) is None
    assert (await harness.repository.get_user(999)).main_character == "TokyoDance"
    assert all("Привязано:" not in value for value in harness.session.texts)


async def test_group_mention_uses_sender_identity_not_replied_to_player(harness):
    await harness.repository.bind("123", "TokyoDance")
    await harness.repository.bind("456", "OtherMain")
    quoted = Message(message_id=99, date=datetime.now(UTC), chat=Chat(id=-100123, type="supergroup"),
                     from_user=User(id=456, is_bot=False, first_name="Other"), text="Чужой запрос")
    text = "@blackwood_clan_bot dkp OtherMain"
    await harness.send(text, entities=[mention_entity(text)], chat_type="supergroup", reply_to_message=quoted)
    assert harness.session.texts[-1].startswith("TokyoDance")
    assert "OtherMain" not in harness.session.texts[-1]


async def test_group_mentions_leave_private_submission_fsm_intact(harness):
    await harness.start_upload("PrivateStudent")
    await harness.send(photo="private-roster")
    private_state, private_data = await harness.state(), await harness.data()
    text = "@blackwood_clan_bot dkp"
    await harness.send(text, entities=[mention_entity(text)], chat_type="supergroup", thread_id=42)
    assert "340 DKP" in harness.session.texts[-1]
    assert await harness.state() == private_state
    assert await harness.data() == private_data
    group_key = StorageKey(bot_id=harness.bot.id, chat_id=-100123, user_id=123)
    assert await harness.dispatcher.storage.get_state(group_key) is None
    assert await harness.dispatcher.storage.get_data(group_key) == {}
    assert await harness.repository.list_pending() == []


async def test_nickname_filter_preserves_original_and_allows_rejected(harness):
    harness.sheets.registry = [
        QueueRecord("old-pending", "Used", "На проверке", "TokyoDance", 2),
        QueueRecord("old-approved", "Approved", "Подтверждено", "TokyoDance", 3),
        QueueRecord("old-rejected", "RetryMe", "Отклонено", "TokyoDance", 4),
    ]
    await harness.start_upload(" Used, APPROVED, RetryMe, NewOne, ＮｅｗＯｎｅ, , NewTwo ")
    assert (await harness.data())["nicknames"] == ["RetryMe", "NewOne", "NewTwo"]
    assert any("Used уже был заявлен ранее" in text for text in harness.session.texts)
    assert await harness.repository.reserved_nicknames(["retryme", "newone", "newtwo"]) == set()


async def test_album_and_followup_images_finalize_only_on_done(harness):
    await harness.start_upload()
    await harness.send(photo="clan", album="album-42")
    await harness.send(photo="contribution-1", album="album-42")
    await harness.send(photo="contribution-2")
    assert await harness.repository.list_pending() == []
    await harness.send("Готово")
    submissions = await harness.repository.list_pending()
    assert len(submissions) == 1
    assert len(submissions[0].students) == 2
    assert len(submissions[0].images) == 3
    assert [item.media_group_id for item in submissions[0].images] == ["album-42", "album-42", None]
    assert all(student.status == "pending" for student in submissions[0].students)
    assert "принята. Заявка будет рассмотрена в течение суток." in harness.session.texts[-1]
    assert keyboard_texts(harness.session.sent[-1]) == ["Мой DKP", "Внести учеников", "Мои окна", "Правила DKP", "Как получить DKP"]
    assert await harness.state() is None


async def test_one_image_and_duplicate_image_cannot_finish(harness):
    await harness.start_upload()
    await harness.send(photo="clan")
    await harness.send(photo="clan")
    assert harness.session.texts[-1] == "Это изображение уже добавлено."
    await harness.send("Готово")
    assert "минимум 2 разных изображения" in harness.session.texts[-1]
    assert await harness.state() == SubmissionForm.images.state
    assert await harness.repository.list_pending() == []


@pytest.mark.parametrize("cancel", ["Отмена", "/cancel"])
@pytest.mark.parametrize("unbind_during_draft", [False, True])
async def test_cancel_does_not_reserve_students(harness, cancel, unbind_during_draft):
    await harness.start_upload()
    await harness.send(photo="clan")
    await harness.send(photo="contribution")
    if unbind_during_draft:
        await harness.repository.unbind("123")
    await harness.send(cancel)
    expected = ["Регистрация"] if unbind_during_draft else ["Мой DKP", "Внести учеников", "Мои окна", "Правила DKP", "Как получить DKP"]
    assert keyboard_texts(harness.session.sent[-1]) == expected
    assert await harness.state() is None
    assert await harness.data() == {}
    assert await harness.repository.list_pending() == []
    assert await harness.repository.reserved_nicknames(["twinkone", "twinktwo"]) == set()


async def test_fsm_survives_database_and_dispatcher_restart(harness):
    await harness.start_upload()
    await harness.send(photo="clan")
    await harness.close()
    resumed = Harness(harness.url, sheets=harness.sheets)
    try:
        await resumed.send("/start")
        assert "незавершённая заявка" in resumed.session.texts[-1]
        assert (await resumed.data())["images"][0]["telegram_file_unique_id"] == "unique-clan"
        await resumed.send(photo="contribution")
        await resumed.send("Готово")
        assert len(await resumed.repository.list_pending()) == 1
    finally:
        await resumed.close()


async def test_sheet_failure_keeps_fsm_and_retry_can_continue(harness):
    await harness.repository.bind("123", "TokyoDance")
    await harness.send("Внести учеников")
    harness.sheets.unavailable_once = True
    await harness.send("TwinkOne")
    assert "Черновик сохранён" in harness.session.texts[-1]
    assert await harness.state() == SubmissionForm.nicknames.state
    await harness.send("TwinkOne")
    assert await harness.state() == SubmissionForm.images.state


async def test_failed_success_reply_keeps_draft_and_done_retry_is_idempotent(harness):
    await harness.start_upload()
    await harness.send(photo="clan")
    await harness.send(photo="contribution")
    harness.session.fail_success_once = True
    await harness.send("Готово")
    assert await harness.state() == SubmissionForm.images.state
    first = (await harness.repository.list_pending())[0]
    harness.sheets.unavailable_once = True
    await harness.send("Готово")
    assert await harness.state() is None
    async with harness.database.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Submission)) == 1
        assert await session.scalar(select(func.count()).select_from(Student)) == 2
    assert any(first.public_id in text and "принята" in text for text in harness.session.texts)
    assert harness.sheets.unavailable_once  # Success recovery does not depend on Sheets.
    assert not any("пропущен" in text for text in harness.session.texts)
    recovered = await harness.repository.load_submission(first.public_id)
    assert recovered.submitted_at == first.submitted_at
    assert recovered.period_title == first.period_title


@pytest.mark.parametrize("command", ["Мой DKP", "Посмотреть DKP"])
async def test_balance_is_read_from_sheet_each_time(harness, command):
    await harness.repository.bind("123", "TokyoDance")
    await harness.send(command)
    assert harness.session.texts[-1] == (
        "TokyoDance\nПериод: Ноябрь 2026\nУчастие: ✅ участвует\n\n"
        "КМы: 300\nУченики: 40\nГерой: 0\nПрочее: 0\nВсего: 340\n\n"
        "Предварительная выплата по DKP в конце месяца: 1 234 000 000 аден"
    )
    assert keyboard_texts(harness.session.sent[-1]) == ["Мой DKP", "Внести учеников", "Мои окна", "Правила DKP", "Как получить DKP"]
    assert harness.sheets.period_reads == 1
    assert harness.sheets.balance_reads == [("TokyoDance", harness.sheets.period)]
    harness.sheets.balance_total = Decimal(350)
    await harness.send(command)
    assert "Всего: 350" in harness.session.texts[-1]
    assert harness.sheets.period_reads == 2


@pytest.mark.parametrize("command", ["Мой DKP", "Посмотреть DKP"])
@pytest.mark.parametrize("manual,hero", [(75, 400), (75, 0), (0, 400), (0, 0)])
async def test_profile_separates_hero_and_other_and_keeps_total_from_sheet(harness, command, manual, hero):
    await harness.repository.bind("123", "TokyoDance")
    harness.sheets.balance_manual = Decimal(manual)
    harness.sheets.balance_hero = Decimal(hero)
    # The ledger total remains authoritative even if other Sheet columns differ.
    harness.sheets.balance_total = Decimal(999)
    await harness.send(command)
    assert (
        f"\nКМы: 300\nУченики: 40\nГерой: {hero}\nПрочее: {manual}\nВсего: 999\n"
        in harness.session.texts[-1]
    )
    assert "Ручное" not in harness.session.texts[-1]
    assert "Олимп:" not in harness.session.texts[-1]
    text = "@blackwood_clan_bot dkp"
    await harness.send(text, entities=[mention_entity(text)], chat_type="supergroup", thread_id=42)
    assert harness.session.texts[-1] == "TokyoDance:\n\n999 DKP (1 234 000 000 аден)"


async def test_ineligible_profile_shows_period_without_invented_balance(harness):
    await harness.repository.bind("123", "TokyoDance")
    harness.sheets.period = Period("Декабрь 2026", date(2026, 12, 1), date(2027, 1, 1), ("OtherMain",))
    await harness.send("Мой DKP")
    assert harness.session.texts[-1] == "TokyoDance\nПериод: Декабрь 2026\nУчастие: ❌ не участвует"
    assert keyboard_texts(harness.session.sent[-1]) == ["Мой DKP", "Внести учеников", "Мои окна", "Правила DKP", "Как получить DKP"]
    assert harness.sheets.period_reads == 1
    assert harness.sheets.balance_reads == []
    assert (await harness.repository.get_user(123)).active


async def test_profile_sheet_outage_is_not_reported_as_nonparticipation(harness):
    await harness.repository.bind("123", "TokyoDance")
    harness.sheets.unavailable_once = True
    await harness.send("Мой DKP")
    assert "Не удалось проверить Google Sheet" in harness.session.texts[-1]
    assert "Участие:" not in harness.session.texts[-1]
    assert "Всего:" not in harness.session.texts[-1]
    await harness.send("Мой DKP")
    assert "Участие: ✅ участвует" in harness.session.texts[-1]


@pytest.mark.parametrize("payout", [None, Decimal(0)])
async def test_profile_and_group_distinguish_missing_and_zero_payout(harness, payout):
    await harness.repository.bind("123", "TokyoDance")
    harness.sheets.balance_payout = payout
    await harness.send("Мой DKP")
    if payout is None:
        assert "выплата" not in harness.session.texts[-1]
    else:
        assert harness.session.texts[-1].endswith("Предварительная выплата по DKP в конце месяца: 0 аден")
    text = "@blackwood_clan_bot dkp"
    await harness.send(text, entities=[mention_entity(text)], chat_type="supergroup", thread_id=42)
    suffix = "" if payout is None else " (0 аден)"
    assert harness.session.texts[-1] == f"TokyoDance:\n\n340 DKP{suffix}"


async def test_balance_and_unknown_text_do_not_replace_active_upload_controls(harness):
    await harness.start_upload()
    before = await harness.data()
    await harness.send("Мой DKP")
    response = harness.session.sent[-1]
    assert "Всего: 340" in response.text
    assert response.reply_markup is None or keyboard_texts(response) == ["Готово", "Отмена"]
    assert await harness.state() == SubmissionForm.images.state
    assert await harness.data() == before
    await harness.send("Где кнопки?")
    assert "/start" not in harness.session.texts[-1]
    assert keyboard_texts(harness.session.sent[-1]) == ["Готово", "Отмена"]
    assert await harness.state() == SubmissionForm.images.state
    assert await harness.data() == before


async def test_repository_canonical_snapshot_preserves_permanent_identity(harness):
    await harness.repository.bind("123", "ＴｏｋｙｏＤａｎｃｅ")
    evidence = [
        {"telegram_file_id": "f1", "telegram_file_unique_id": "u1"},
        {"telegram_file_id": "f2", "telegram_file_unique_id": "u2"},
    ]
    submission, _, _ = await harness.repository.finalize(
        telegram_id=123, nicknames=["TwinkOne"], images=evidence,
        period_title=harness.sheets.period.title, period_start=harness.sheets.period.start,
        draft_token="canonical", expected_main="ＴｏｋｙｏＤａｎｃｅ", canonical_main="TokyoDance",
    )
    assert submission.main_character == "TokyoDance"
    assert (await harness.repository.get_user(123)).main_character == "ＴｏｋｙｏＤａｎｃｅ"
    with pytest.raises(BindingChanged):
        await harness.repository.finalize(
            telegram_id=123, nicknames=["TwinkTwo"], images=evidence,
            period_title=harness.sheets.period.title, period_start=harness.sheets.period.start,
            draft_token="wrong-canonical", expected_main="TokyoDance", canonical_main="OtherMain",
        )


async def test_final_submission_uses_current_period_and_canonical_main(harness):
    await harness.repository.bind("123", "ＴｏｋｙｏＤａｎｃｅ")
    await harness.send("Внести учеников")
    await harness.send("TwinkOne")
    await harness.send(photo="clan")
    await harness.send(photo="contribution")
    # The player may keep a draft open across rollover. Attribution is captured
    # when Done actually finalizes it, not when the nickname draft was opened.
    harness.sheets.period = Period("Декабрь 2026", date(2026, 12, 1), date(2027, 1, 1), ("TokyoDance",))
    await harness.send("Готово", at=datetime(2026, 12, 1, 12, tzinfo=UTC))
    submission = (await harness.repository.list_pending())[0]
    assert submission.period_title == "Декабрь 2026"
    assert submission.period_start == date(2026, 12, 1)
    assert submission.main_character == "TokyoDance"
    assert submission.submitted_at == submission.created_at
    assert (await harness.repository.get_user(123)).main_character == "ＴｏｋｙｏＤａｎｃｅ"


async def test_delayed_done_processing_uses_message_date_not_current_clock(harness):
    await harness.start_upload("BoundaryStudent")
    await harness.send(photo="clan")
    await harness.send(photo="contribution")
    original_period = harness.sheets.period
    harness.sheets.period = Period("Декабрь 2026", date(2026, 12, 1), date(2027, 1, 1), ("TokyoDance",))
    sent_before_boundary = datetime(2026, 11, 30, 18, 59, 59, tzinfo=UTC)

    async def period_at(when):
        assert when == sent_before_boundary
        return original_period

    harness.sheets.get_period_at = period_at
    await harness.send("Готово", at=sent_before_boundary)
    saved = (await harness.repository.list_pending())[0]
    assert saved.submitted_at == sent_before_boundary
    assert saved.period_title == original_period.title
    assert saved.period_start == original_period.start
