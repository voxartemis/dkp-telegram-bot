"""Values read from the financial ledger; none are persisted as balances."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal


@dataclass(frozen=True)
class Period:
    title: str
    start: date
    end: date
    roster: tuple[str, ...]
    roster_start_row: int = 9
    roster_end_row: int | None = None


@dataclass(frozen=True)
class PlayerDKP:
    main_character: str
    period: Period
    km: Decimal
    krp: Decimal
    manual: Decimal
    hero: Decimal
    total: Decimal
    payout: Decimal | None
    recruits: Decimal


@dataclass(frozen=True)
class QueueRecord:
    submission_id: str
    nickname: str
    status: str
    recipient_main: str
    row_number: int


@dataclass(frozen=True)
class QueueRow:
    submission_id: str
    submitted_at: datetime
    recipient_main: str
    nickname: str
    contribution: int | None
    submitted_by: str
    comment: str
    source: str = ""
    period_title: str | None = None


@dataclass(frozen=True)
class SheetRules:
    krp_minimum: int
    krp_dkp: Decimal
    hero_dkp: Decimal


class SheetsError(RuntimeError):
    """Sanitized, actionable failure safe to show in admin diagnostics."""


class SheetsUnavailable(SheetsError):
    pass


class SheetsConfigurationError(SheetsError):
    pass


class NoActivePeriod(SheetsConfigurationError):
    pass


class MissingPeriod(NoActivePeriod):
    """No monthly sheet covers the requested date; ambiguity is a different error."""


class PlayerNotEligible(SheetsError):
    pass


class QueueCapacityError(SheetsConfigurationError):
    pass
