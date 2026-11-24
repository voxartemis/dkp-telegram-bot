from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from app.integrations.sheets.models import Period, PlayerDKP
from app.modules.dkp.domain import normalize_nickname, parse_nicknames


class DKPAccessError(ValueError):
    pass


@dataclass(frozen=True)
class DKPOverview:
    main_character: str
    period: Period
    balance: PlayerDKP | None


class DKPService:
    def __init__(self, repository, sheets):
        self.repository = repository
        self.sheets = sheets
        self.timezone = getattr(sheets, "timezone", ZoneInfo("Asia/Yekaterinburg"))

    async def bound_main(self, telegram_id: int) -> str | None:
        """Permanent identity for the greeting, independent of monthly eligibility."""
        user = await self.repository.get_user(telegram_id)
        return user.main_character if user and user.active else None

    async def registered_user(self, telegram_id: int):
        user = await self.repository.get_user(telegram_id)
        if user is None or not user.active or not user.main_character:
            raise DKPAccessError(
                "Вы ещё не зарегистрированы. Откройте личный чат с ботом и нажмите «Регистрация».\n"
                "Если заявку уже отправили, дождитесь подтверждения КЛ."
            )
        return user

    async def eligible_user(self, telegram_id: int):
        user = await self.registered_user(telegram_id)
        period = await self.sheets.get_active_period()
        roster = {normalize_nickname(name): name for name in period.roster}
        if normalize_nickname(user.main_character) not in roster:
            raise DKPAccessError("Вы не участвуете в распределении DKP текущего месяца.")
        return user, period, roster[normalize_nickname(user.main_character)]

    async def filter_nicknames(self, text: str) -> tuple[list[str], list[str]]:
        nicknames = parse_nicknames(text)
        registry = await self.sheets.get_student_registry()
        await self.repository.sync_decisions(registry)
        reserved = await self.repository.reserved_nicknames([normalize_nickname(n) for n in nicknames])
        reserved.update(normalize_nickname(row.nickname) for row in registry
                        if row.status in {"На проверке", "Подтверждено"})
        return ([n for n in nicknames if normalize_nickname(n) not in reserved],
                [n for n in nicknames if normalize_nickname(n) in reserved])

    async def finalize(self, telegram_id: int, data: dict, *, submitted_at: datetime | None = None):
        existing = await self.repository.find_finalized_draft(telegram_id, data["draft_token"])
        if existing is not None:
            # This is a replay of an already committed submission, not a new DKP
            # operation. A temporary Sheet outage or month rollover must not hide
            # its success, rewrite attribution, or label its own students duplicates.
            return existing, [student.nickname for student in existing.students], []
        # Telegram's Done message timestamp is fixed before any network checks.
        submitted_at = submitted_at or datetime.now(UTC)
        user, _, _ = await self.eligible_user(telegram_id)
        period = await self.sheets.get_period_at(submitted_at)
        if not period.start <= submitted_at.astimezone(self.timezone).date() < period.end:
            raise DKPAccessError("Настроенный DKP-период не соответствует дате подачи. Обратитесь к КЛ.")
        original_roster = {normalize_nickname(name): name for name in period.roster}
        canonical_main = original_roster.get(normalize_nickname(user.main_character))
        if canonical_main is None:
            raise DKPAccessError("Вы не участвуете в распределении DKP периода подачи заявки.")
        if normalize_nickname(user.main_character) != normalize_nickname(data["main_character"]):
            raise DKPAccessError("Привязка изменилась. Отмените черновик и начните заново.")
        accepted, skipped = await self.filter_nicknames(",".join(data["nicknames"]))
        submission, final_accepted, raced = await self.repository.finalize(
            telegram_id=telegram_id, nicknames=accepted, images=data["images"],
            period_title=period.title, period_start=period.start,
            draft_token=data["draft_token"], expected_main=user.main_character, canonical_main=canonical_main,
            submitted_at=submitted_at,
        )
        return submission, final_accepted, skipped + raced

    async def balance(self, telegram_id: int):
        user, _, _ = await self.eligible_user(telegram_id)
        return await self.sheets.get_player_dkp(user.main_character)

    async def overview(self, telegram_id: int) -> DKPOverview:
        """Show identity and participation without inventing a balance for nonparticipants."""
        user = await self.registered_user(telegram_id)
        period = await self.sheets.get_active_period()
        if normalize_nickname(user.main_character) not in {normalize_nickname(name) for name in period.roster}:
            return DKPOverview(user.main_character, period, None)
        record = await self.sheets.get_player_dkp(user.main_character, period=period)
        return DKPOverview(record.main_character, period, record)
