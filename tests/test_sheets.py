import asyncio
import copy
import json
import re
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from urllib.parse import unquote

import pytest
from filelock import FileLock

from app.config import Settings
from app.integrations.sheets import (
    GoogleSheetsService,
    NoActivePeriod,
    PlayerNotEligible,
    QueueRow,
    SheetsConfigurationError,
    SheetsUnavailable,
)
from app.integrations.sheets.service import (
    GOOGLE_EPOCH,
    MONTH_HEADERS,
    QUEUE_HEADERS,
    _canonical_formula,
)


class FixedDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        value = cls(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
        return value.astimezone(tz) if tz else value.replace(tzinfo=None)


class FakeSheets:
    def __init__(self, *, old_formulas=False):
        self.data = {
            "Ноябрь 2026": [
                ["Продано дропа на", 1000000], ["Налог клана", 100000],
                ["В распределение", 900000], ["Всего DKP", 1000],
                ["Стоимость 1 DKP", 900], ["Начало месяца", (date(2026, 11, 1) - GOOGLE_EPOCH).days],
                ["Состав заморожен"], list(MONTH_HEADERS),
                ["TokyoDance", "Tokyo", 300, 40, 0, True, 0, 740, 666000],
                ["Alice", "A", 10, 0, 0, False, 0, 10, 9000],
            ],
            "Правила": [["Правило", "Значение"], ["Налог клана", 0.1],
                        ["КРП за заявку", 10000], ["DKP за КРП", 10], ["DKP за героя", 400]],
            "КРП Очередь": [list(QUEUE_HEADERS)],
        }
        for n in range(2, 8):
            row = [""] * 12
            row[5] = f'=IF(C{n}="","",IF(COUNTIF(\'Ноябрь 2026\'!$A$9:$A$200,C{n})>0,"ДА","НЕТ"))'
            row[9] = (GoogleSheetsService._old_check_formula(n) if old_formulas
                      else GoogleSheetsService._new_check_formula(n))
            row[10] = (f'=IF(A{n}="","",IF(AND(I{n}="Подтверждено",J{n}="ОК",'
                       f'E{n}>=\'Правила\'!$B$3),\'Правила\'!$B$4,0))')
            self.data["КРП Очередь"].append(row)
        self.writes = []
        self.clears = []
        self.lose_clear_response_once = False
        self.lose_write_response_once = False

    @staticmethod
    def coordinates(range_name):
        title, cells = range_name.rsplit("!", 1)
        title = title[1:-1].replace("''", "'")
        match = re.fullmatch(r"([A-Z]+)(\d+)(?::([A-Z]+)(\d+))?", cells)
        c1, r1, c2, r2 = match.groups()
        def col(text):
            value = 0
            for c in text:
                value = value * 26 + ord(c) - 64
            return value - 1
        return title, int(r1) - 1, int(r2 or r1), col(c1), col(c2 or c1) + 1

    async def request(self, method, path, *, params=None, json=None):
        if method == "GET" and path == "":
            return {"sheets": [{"properties": {"title": title, "sheetId": index,
                    "gridProperties": {"rowCount": len(rows), "columnCount": 12}}}
                    for index, (title, rows) in enumerate(self.data.items())]}
        if method == "GET" and path.startswith("/values/"):
            title, r1, r2, c1, c2 = self.coordinates(unquote(path.removeprefix("/values/")))
            return {"values": copy.deepcopy([row[c1:c2] for row in self.data[title][r1:r2]])}
        if method == "POST" and path == "/values:batchClear":
            self.clears.append(copy.deepcopy(json))
            for range_name in json["ranges"]:
                title, r1, r2, c1, c2 = self.coordinates(range_name)
                for row in self.data[title][r1:r2]:
                    for column in range(c1, c2):
                        row[column] = None
            if self.lose_clear_response_once:
                self.lose_clear_response_once = False
                raise SheetsUnavailable("clear response lost")
            return {"clearedRanges": json["ranges"]}
        if method == "POST" and path == "/values:batchUpdate":
            self.writes.append(copy.deepcopy(json))
            for change in json["data"]:
                title, r1, r2, c1, c2 = self.coordinates(change["range"])
                for i, values in enumerate(change["values"], r1):
                    row = self.data[title][i]
                    row.extend([""] * (c2 - len(row)))
                    # The Values API skips null inputs; it does not clear them.
                    for column, value in enumerate(values, c1):
                        if value is not None:
                            row[column] = value
            if self.lose_write_response_once:
                self.lose_write_response_once = False
                raise SheetsUnavailable("response lost")
            return {"totalUpdatedCells": 9}
        raise AssertionError((method, path, params, json))

    async def close(self):
        pass


@pytest.fixture
def sheets(monkeypatch):
    monkeypatch.setattr("app.integrations.sheets.service.datetime", FixedDateTime)
    transport = FakeSheets()
    return GoogleSheetsService("spreadsheet", transport=transport), transport


def queue_row(nickname="Twink1", submission_id="CRP-20261120-0042"):
    return QueueRow(submission_id, datetime(2026, 11, 20, tzinfo=timezone.utc),
                    "TokyoDance", nickname, 10000, "123456789", "pass", submission_id)


@pytest.mark.asyncio
async def test_period_uses_date_field_not_title_and_returns_ledger_dkp(sheets):
    service, transport = sheets
    # Legacy launch-day values identify their calendar month, not a rolling cycle.
    transport.data["Ноябрь 2026"][5][1] = (date(2026, 11, 18) - GOOGLE_EPOCH).days
    transport.data["Период без названия месяца"] = transport.data.pop("Ноябрь 2026")
    period = await service.get_active_period()
    assert period.title == "Период без названия месяца"
    assert period.start == date(2026, 11, 1)
    assert period.end == date(2026, 12, 1)
    assert period.roster == ("TokyoDance", "Alice")
    balance = await service.get_player_dkp("tokyodance")
    assert balance.total == Decimal(740)
    assert balance.hero == Decimal(400)
    assert balance.payout == Decimal(666000)
    assert not transport.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("other_header", ["Прочее DKP", "Ручное DKP"])
@pytest.mark.parametrize("hero_flag, expected_hero", [
    (True, 400), (False, 0), (0, 0), (1, 1), (400, 400), (800, 800),
])
async def test_month_header_compatibility_preserves_separate_awards(
    sheets, other_header, hero_flag, expected_hero,
):
    service, transport = sheets
    month = transport.data["Ноябрь 2026"]
    month[7][6] = other_header
    month[8][5] = hero_flag
    month[8][6] = 75
    # The ledger remains authoritative even if its total differs from the
    # visible categories. Renaming a category must never recalculate it.
    month[8][7:9] = [999, 123456]
    before = copy.deepcopy(transport.data)

    period = await service.get_active_period()
    balance = await service.get_player_dkp("TokyoDance", period=period)

    assert period.roster == ("TokyoDance", "Alice")
    assert balance.manual == Decimal(75)
    assert balance.hero == Decimal(expected_hero)
    assert balance.total == Decimal(999)
    assert balance.payout == Decimal(123456)
    assert transport.data == before
    assert not transport.writes


@pytest.mark.asyncio
async def test_numeric_hero_does_not_depend_on_rules_or_recalculate_ledger(sheets):
    service, transport = sheets
    month = transport.data["Ноябрь 2026"]
    month[8][5:9] = [800, 75, 999, 123456]
    del transport.data["Правила"]

    balance = await service.get_player_dkp("TokyoDance")

    assert balance.hero == Decimal(800)
    assert balance.manual == Decimal(75)
    assert balance.total == Decimal(999)
    assert balance.payout == Decimal(123456)
    assert not transport.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [-1, "#REF!", "TRUE", "NaN", "Infinity", "-Infinity", float("nan")])
async def test_invalid_numeric_hero_is_not_silently_zero(sheets, value):
    service, transport = sheets
    transport.data["Ноябрь 2026"][8][5] = value

    with pytest.raises(SheetsConfigurationError):
        await service.get_player_dkp("TokyoDance")
    assert not transport.writes


@pytest.mark.asyncio
async def test_numeric_hero_read_does_not_bypass_crp_rules_validation(sheets):
    service, transport = sheets
    transport.data["Ноябрь 2026"][8][5] = 400
    transport.data["Правила"][2][1] = 11000

    assert (await service.get_player_dkp("TokyoDance")).hero == Decimal(400)
    with pytest.raises(SheetsConfigurationError, match="Порог КРП"):
        await service.get_rules()


@pytest.mark.asyncio
@pytest.mark.parametrize("other_header", ["Прочее DKP", "Ручное DKP"])
async def test_month_header_compatibility_does_not_accept_moved_columns(sheets, other_header):
    service, transport = sheets
    header = transport.data["Ноябрь 2026"][7]
    header[6] = other_header
    header[5], header[6] = header[6], header[5]

    with pytest.raises(NoActivePeriod):
        await service.get_active_period()
    service.active_sheet = "Ноябрь 2026"
    with pytest.raises(NoActivePeriod, match="заголовков DKP"):
        await service.get_active_period()


@pytest.mark.asyncio
async def test_missing_period_does_not_fall_back_to_old_month(sheets):
    service, transport = sheets
    transport.data["Ноябрь 2026"][5][1] = (date(2026, 9, 1) - GOOGLE_EPOCH).days
    with pytest.raises(NoActivePeriod):
        await service.get_active_period()
    service.active_sheet = "Ноябрь 2026"
    with pytest.raises(NoActivePeriod):
        await service.get_active_period()
    assert (await service.get_period("Ноябрь 2026")).start == date(2026, 9, 1)


@pytest.mark.asyncio
async def test_period_at_uses_event_timezone_and_exact_month_boundaries(sheets):
    service, transport = sheets
    for title, start in (("Октябрь 2026", date(2026, 10, 1)),
                         ("Декабрь 2026", date(2026, 12, 1))):
        month = copy.deepcopy(transport.data["Ноябрь 2026"])
        month[5][1] = (start - GOOGLE_EPOCH).days
        transport.data[title] = month
    cases = [
        (datetime(2026, 10, 31, 18, 59, 59, tzinfo=timezone.utc), "Октябрь 2026"),
        (datetime(2026, 10, 31, 19, 0, tzinfo=timezone.utc), "Ноябрь 2026"),
        (datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc), "Ноябрь 2026"),
        (datetime(2026, 11, 30, 18, 59, 59, tzinfo=timezone.utc), "Ноябрь 2026"),
        (datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc), "Декабрь 2026"),
    ]
    for when, expected in cases:
        assert (await service.get_period_at(when)).title == expected
    # The test clock is November 20; explicit event timestamps, not now(),
    # select the historical/future periods above.
    assert (await service.get_active_period()).title == "Ноябрь 2026"
    with pytest.raises(NoActivePeriod):
        await service.get_period_at(datetime(2026, 9, 1, tzinfo=timezone.utc))
    with pytest.raises(SheetsConfigurationError, match="часовой пояс"):
        await service.get_period_at(datetime(2026, 11, 18))


@pytest.mark.asyncio
async def test_period_at_respects_explicit_sheet_override(sheets):
    service, transport = sheets
    transport.data["Ноябрь 2026"][5][1] = (date(2026, 11, 18) - GOOGLE_EPOCH).days
    service.active_sheet = "Ноябрь 2026"
    period = await service.get_period_at(datetime(2026, 11, 30, 18, 59, 59, tzinfo=timezone.utc))
    assert period.title == "Ноябрь 2026"
    assert period.start == date(2026, 11, 1)
    assert period.end == date(2026, 12, 1)
    # A stale override cannot conceal rollover at local midnight.
    with pytest.raises(NoActivePeriod, match="календарному месяцу"):
        await service.get_period_at(datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc))


@pytest.mark.asyncio
async def test_stale_override_cannot_keep_previous_month_active(sheets, monkeypatch):
    service, transport = sheets
    december = copy.deepcopy(transport.data["Ноябрь 2026"])
    december[5][1] = (date(2026, 12, 1) - GOOGLE_EPOCH).days
    transport.data["Декабрь 2026"] = december
    service.active_sheet = "Ноябрь 2026"

    class DecemberDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 11, 30, 19, 0, tzinfo=timezone.utc)
            return value.astimezone(tz) if tz else value.replace(tzinfo=None)

    monkeypatch.setattr("app.integrations.sheets.service.datetime", DecemberDateTime)
    with pytest.raises(NoActivePeriod, match="календарному месяцу"):
        await service.get_active_period()
    historical = await service.get_period("Ноябрь 2026")
    assert (historical.start, historical.end) == (date(2026, 11, 1), date(2026, 12, 1))
    service.active_sheet = None
    assert (await service.get_active_period()).title == "Декабрь 2026"


@pytest.mark.asyncio
@pytest.mark.parametrize("marker, start, end, last_day", [
    (date(2026, 11, 18), date(2026, 11, 1), date(2026, 12, 1), 30),
    (date(2026, 12, 31), date(2026, 12, 1), date(2027, 1, 1), 31),
    (date(2027, 1, 31), date(2027, 1, 1), date(2027, 2, 1), 31),
    (date(2027, 2, 28), date(2027, 2, 1), date(2027, 3, 1), 28),
    (date(2028, 2, 29), date(2028, 2, 1), date(2028, 3, 1), 29),
])
async def test_calendar_period_covers_first_and_last_days_only(sheets, marker, start, end, last_day):
    service, transport = sheets
    transport.data["Проверяемый месяц"] = transport.data.pop("Ноябрь 2026")
    transport.data["Проверяемый месяц"][5][1] = (marker - GOOGLE_EPOCH).days
    for timestamp in (
        datetime(start.year, start.month, 1, tzinfo=service.timezone),
        datetime(start.year, start.month, last_day, 23, 59, 59, tzinfo=service.timezone),
    ):
        period = await service.get_period_at(timestamp)
        assert (period.title, period.start, period.end) == ("Проверяемый месяц", start, end)
    with pytest.raises(NoActivePeriod):
        await service.get_period_at(datetime(end.year, end.month, 1, tzinfo=service.timezone))
    historical = await service.get_period("Проверяемый месяц")
    assert (historical.start, historical.end) == (start, end)
    assert not transport.writes


@pytest.mark.asyncio
async def test_ambiguity_and_missing_roster_fail_closed(sheets):
    service, transport = sheets
    with pytest.raises(PlayerNotEligible):
        await service.get_player_dkp("Missing")
    transport.data["Копия периода"] = copy.deepcopy(transport.data["Ноябрь 2026"])
    # Two different marker days within one month must still be ambiguous.
    transport.data["Копия периода"][5][1] = (date(2026, 11, 30) - GOOGLE_EPOCH).days
    with pytest.raises(NoActivePeriod):
        await service.get_active_period()


@pytest.mark.asyncio
async def test_raw_input_write_preserves_formulas_and_manual_decision(sheets):
    service, transport = sheets
    before = copy.deepcopy(transport.data["КРП Очередь"][1])
    await service.ensure_queue_rows([queue_row("=Twink1")])
    row = transport.data["КРП Очередь"][1]
    assert row[0] == "CRP-20261120-0042"
    assert row[1] == (date(2026, 11, 20) - GOOGLE_EPOCH).days
    assert row[3] == "=Twink1"
    assert row[8] == "На проверке"
    assert [row[n] for n in (5, 9, 10)] == [before[n] for n in (5, 9, 10)]
    assert transport.writes[0]["valueInputOption"] == "RAW"
    row[8] = "Подтверждено"
    row[11] = "KL manually reviewed"
    await service.ensure_queue_rows([queue_row("=twink1")])
    assert len(transport.writes) == 1
    assert row[8] == "Подтверждено"
    assert row[11] == "KL manually reviewed"


@pytest.mark.asyncio
async def test_ambiguous_write_recovers_without_duplicate_or_status_overwrite(sheets, monkeypatch):
    service, transport = sheets
    transport.lose_write_response_once = True
    async def noop(_):
        transport.data["КРП Очередь"][1][8] = "Подтверждено"
    monkeypatch.setattr("app.integrations.sheets.service.asyncio.sleep", noop)
    await service.ensure_queue_rows([queue_row()])
    assert len(transport.writes) == 1
    records = await service.get_student_registry()
    assert len(records) == 1
    assert records[0].status == "Подтверждено"


@pytest.mark.asyncio
async def test_local_concurrent_calls_allocate_distinct_rows(sheets):
    service, transport = sheets
    await asyncio.gather(service.ensure_queue_rows([queue_row()]),
                         service.ensure_queue_rows([queue_row("Twink2", "CRP-2")]))
    assert len(await service.get_student_registry()) == 2
    assert transport.data["КРП Очередь"][1][3] == "Twink1"
    assert transport.data["КРП Очередь"][2][3] == "Twink2"


@pytest.mark.asyncio
async def test_old_rejected_formula_requires_explicit_repair(sheets):
    service, transport = sheets
    for n, row in enumerate(transport.data["КРП Очередь"][1:], 2):
        row[9] = service._old_check_formula(n)
    with pytest.raises(SheetsConfigurationError, match="повтор после отклонения"):
        await service.ensure_queue_rows([queue_row()])
    preview = await service.repair_queue_formulas()
    assert "Предпросмотр: 6" in preview[0]
    assert not transport.writes
    await service.repair_queue_formulas(apply=True)
    await service.ensure_queue_rows([queue_row()])
    assert (await service.get_student_registry())[0].status == "На проверке"
    assert "<>Отклонено" in transport.data["КРП Очередь"][1][9]


@pytest.mark.asyncio
async def test_repair_does_not_touch_historical_rows(sheets):
    service, transport = sheets
    row = transport.data["КРП Очередь"][1]
    row[0], row[2], row[3], row[8] = "OLD", "TokyoDance", "OldTwink", "Подтверждено"
    row[9] = service._old_check_formula(2)
    original = copy.deepcopy(row)
    transport.data["Следующий период"] = transport.data.pop("Ноябрь 2026")
    await service.repair_queue_formulas(apply=True)
    assert row == original
    assert "Следующий период" in transport.data["КРП Очередь"][2][5]


@pytest.mark.asyncio
async def test_formula_error_in_balance_is_not_silently_zero(sheets):
    service, transport = sheets
    transport.data["Ноябрь 2026"][8][7] = "#REF!"
    with pytest.raises(SheetsConfigurationError, match="нечисловое"):
        await service.get_player_dkp("TokyoDance")


@pytest.mark.asyncio
async def test_balance_ignores_blank_roster_rows_with_formula_results(sheets):
    service, transport = sheets
    # Sheets returns the whole row when its formulas/checkbox have values,
    # even when the character cell is empty (or contains only whitespace).
    transport.data["Ноябрь 2026"].extend([
        ["", "", "", "", "", False, "", "", ""],
        [" \t", "", 0, 0, 0, False, 0, 0, 0],
    ])
    balance = await service.get_player_dkp("TokyoDance")
    assert balance.total == Decimal(740)
    assert balance.payout == Decimal(666000)
    assert balance.period.roster == ("TokyoDance", "Alice")
    assert not transport.writes


def test_formula_separator_normalization_preserves_quoted_literals():
    formula = '=IF(A1="a;""b,c";\'O\'\'Brien; November, 2026\'!A1;";")'
    expected = '=IF(A1="a;""b,c",\'O\'\'Brien; November, 2026\'!A1,";")'
    assert _canonical_formula(formula) == expected
    # Sheet names must retain semicolons and escaped apostrophes as identity.
    recipient = '=IF(C2="";"";IF(COUNTIF(\'O\'\'Brien; November, 2026\'!$A$9:$A$200;C2)>0;"ДА";"НЕТ"))'
    assert GoogleSheetsService._recipient_reference(recipient, 2) == (
        "O'Brien; November, 2026", 9, 200,
    )


@pytest.mark.asyncio
async def test_ru_locale_formulas_and_localized_maintenance_readback(sheets, monkeypatch):
    service, transport = sheets
    row = transport.data["КРП Очередь"][1]
    row[5] = '=IF(C2="";"";IF(COUNTIF(\'Ноябрь 2026\'!$A$9:$A$200;C2)>0;"ДА";"НЕТ"))'
    row[9] = '=IF(D2="";"";IF(F2<>"ДА";"НЕТ В DKP";IF((COUNTIFS($D$2:$D$500;D2;$I$2:$I$500;"Подтверждено")-IF(I2="Подтверждено";1;0))>0;"УЖЕ ЗАСЧИТАН";IF(COUNTIF($D$2:D2;D2)>1;"ДУБЛЬ В ОЧЕРЕДИ";"ОК"))))'
    row[10] = '=IF(A2="";"";IF(AND(I2="Подтверждено";J2="ОК";E2>=\'Правила\'!$B$3);\'Правила\'!$B$4;0))'
    original_f, original_k = row[5], row[10]
    expected_j = '=IF(D2="";"";IF(F2<>"ДА";"НЕТ В DKP";IF((COUNTIFS($D$2:$D$500;D2;$I$2:$I$500;"Подтверждено")-IF(I2="Подтверждено";1;0))>0;"УЖЕ ЗАСЧИТАН";IF(COUNTIFS($D$2:D2;D2;$I$2:I2;"<>Отклонено")>1;"ДУБЛЬ В ОЧЕРЕДИ";"ОК"))))'
    findings = await service.doctor()
    assert "старых формул повторов: 1; несовпадающих ссылок на период: 0" in findings[2]
    with pytest.raises(SheetsConfigurationError, match="повтор после отклонения"):
        await service.ensure_queue_rows([queue_row()])

    # Simulate Google returning the newly written J formula in ru_RU syntax.
    # This fixed response is independent of the implementation normalizer.
    original_request = transport.request
    async def localized_readback(method, path, **kwargs):
        result = await original_request(method, path, **kwargs)
        if method == "POST" and kwargs["json"]["valueInputOption"] == "USER_ENTERED":
            assert [change["range"] for change in kwargs["json"]["data"]] == ["'КРП Очередь'!J2"]
            row[9] = expected_j
        return result
    monkeypatch.setattr(transport, "request", localized_readback)
    assert await service.repair_queue_formulas() == ["Предпросмотр: 1 формул только в пустых строках."]
    assert not transport.writes
    await service.repair_queue_formulas(apply=True)
    assert row[5] == original_f and row[10] == original_k
    assert row[9] == expected_j
    assert (await service.doctor())[-1] == "Первая свободная строка готова для экспорта."
    assert await service.repair_queue_formulas() == ["Предпросмотр: 0 формул только в пустых строках."]
    await service.ensure_queue_rows([queue_row()])
    assert row[8] == "На проверке"
    assert row[10] == original_k


@pytest.mark.asyncio
@pytest.mark.parametrize(("old", "new"), [
    ('I2="Подтверждено"', 'I2="На проверке"'),
    ("AND(", "OR("),
    ("E2>='Правила'!$B$3", "E2>=0"),
])
async def test_localized_financial_formula_still_requires_exact_approval_gate(sheets, old, new):
    service, transport = sheets
    row = transport.data["КРП Очередь"][1]
    row[10] = '=IF(A2="";"";IF(AND(I2="Подтверждено";J2="ОК";E2>=\'Правила\'!$B$3);\'Правила\'!$B$4;0))'.replace(old, new)
    with pytest.raises(SheetsConfigurationError, match="финансовая формула K2"):
        await service.ensure_queue_rows([queue_row()])
    assert not transport.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("separator", [",", ";"])
async def test_numeric_guard_formula_is_accepted_without_changing_it(sheets, separator):
    service, transport = sheets
    row = transport.data["КРП Очередь"][1]
    formula = ('=IF(A2="","",IF(AND(I2="Подтверждено",J2="ОК",ISNUMBER(E2),'
               'E2>=\'Правила\'!$B$3),\'Правила\'!$B$4,0))').replace(",", separator)
    row[10] = formula

    await service.ensure_queue_rows([queue_row()])

    assert row[10] == formula
    assert row[4] == 10000
    assert row[8] == "На проверке"


@pytest.mark.asyncio
@pytest.mark.parametrize(("old", "new"), [
    ('I2="Подтверждено"', 'I2="На проверке"'),
    ("AND(", "OR("),
    ("ISNUMBER(E2)", "ISNUMBER(D2)"),
    ("ISNUMBER(E2)", "ISTEXT(E2)"),
    ("E2>='Правила'!$B$3", "E2>=0"),
])
async def test_numeric_guard_formula_whitelist_does_not_accept_other_changes(sheets, old, new):
    service, transport = sheets
    row = transport.data["КРП Очередь"][1]
    row[10] = ('=IF(A2="","",IF(AND(I2="Подтверждено",J2="ОК",ISNUMBER(E2),'
               'E2>=\'Правила\'!$B$3),\'Правила\'!$B$4,0))').replace(old, new)

    with pytest.raises(SheetsConfigurationError, match="финансовая формула K2"):
        await service.ensure_queue_rows([replace(queue_row(), contribution=None)])

    assert not transport.writes
    assert not transport.clears


@pytest.mark.asyncio
@pytest.mark.parametrize("separator", [",", ";"])
async def test_sequential_numeric_guard_formula_is_accepted_without_changing_it(sheets, separator):
    service, transport = sheets
    row = transport.data["КРП Очередь"][1]
    formula = ('=IF(A2="","",IF(ISNUMBER(E2),IF(AND(I2="Подтверждено",J2="ОК",'
               'E2>=\'Правила\'!$B$3),\'Правила\'!$B$4,0),0))').replace(",", separator)
    row[10] = formula

    assert (await service.doctor())[-1] == "Первая свободная строка готова для экспорта."
    await service.ensure_queue_rows([queue_row()])

    assert row[10] == formula
    assert row[4] == 10000
    assert row[8] == "На проверке"


@pytest.mark.asyncio
@pytest.mark.parametrize("separator", [",", ";"])
@pytest.mark.parametrize(("old", "new"), [
    ('I2="Подтверждено"', "TRUE"),
    ('J2="ОК"', "TRUE"),
    ("AND(", "OR("),
    ("ISNUMBER(E2)", "ISNUMBER(D2)"),
    ("ISNUMBER(E2)", "ISTEXT(E2)"),
    ("E2>='Правила'!$B$3", 'E2>="10000"'),
    ("E2>='Правила'!$B$3", "E2>=0"),
])
async def test_sequential_numeric_guard_rejects_changed_financial_conditions(sheets, separator, old, new):
    service, transport = sheets
    row = transport.data["КРП Очередь"][1]
    row[10] = ('=IF(A2="","",IF(ISNUMBER(E2),IF(AND(I2="Подтверждено",J2="ОК",'
               'E2>=\'Правила\'!$B$3),\'Правила\'!$B$4,0),0))').replace(old, new).replace(",", separator)

    with pytest.raises(SheetsConfigurationError, match="финансовая формула K2"):
        await service.ensure_queue_rows([replace(queue_row(), contribution=None)])

    assert not transport.writes
    assert not transport.clears


@pytest.mark.asyncio
async def test_unknown_contribution_is_not_exported_as_empty_text(sheets):
    service, transport = sheets
    row = transport.data["КРП Очередь"][1]
    # A previous RAW "" write is visually blank but still text in Sheets.
    row[4] = ""
    before = copy.deepcopy(row)
    await service.ensure_queue_rows([replace(queue_row(), contribution=None)])

    change = transport.writes[0]["data"][0]
    assert change["range"] == "'КРП Очередь'!A2:E2"
    assert change["values"][0][4] is None
    assert transport.clears == [{"ranges": ["'КРП Очередь'!E2"]}]
    assert row[4] is None  # Explicit clear, not a skipped stale empty string.
    assert row[8] == "На проверке"
    assert [row[n] for n in (5, 9, 10)] == [before[n] for n in (5, 9, 10)]


@pytest.mark.asyncio
async def test_unknown_contribution_retry_never_clears_an_existing_award(sheets):
    service, transport = sheets
    item = replace(queue_row(), contribution=None)
    await service.ensure_queue_rows([item])
    row = transport.data["КРП Очередь"][1]
    row[4], row[8], row[11] = 10000, "Подтверждено", "Вклад проверен вручную"
    before = copy.deepcopy(row)

    await service.ensure_queue_rows([item])

    assert row == before
    assert len(transport.writes) == len(transport.clears) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("lost_phase", ["clear", "write"])
async def test_unknown_contribution_lost_response_reconciles_before_retry(sheets, monkeypatch, lost_phase):
    service, transport = sheets
    setattr(transport, f"lose_{lost_phase}_response_once", True)
    row = transport.data["КРП Очередь"][1]

    async def after_failure(_):
        if lost_phase == "write":
            # A completed export can be reviewed while its response is lost.
            row[4], row[8] = 10000, "Подтверждено"

    monkeypatch.setattr("app.integrations.sheets.service.asyncio.sleep", after_failure)
    await service.ensure_queue_rows([replace(queue_row(), contribution=None)])

    assert len(transport.writes) == 1
    assert len(await service.get_student_registry()) == 1
    if lost_phase == "clear":
        assert len(transport.clears) == 2
        assert row[4] is None
        assert row[8] == "На проверке"
    else:
        assert len(transport.clears) == 1
        assert row[4] == 10000
        assert row[8] == "Подтверждено"


@pytest.mark.asyncio
async def test_lost_clear_response_does_not_clear_a_slot_changed_before_retry(sheets, monkeypatch):
    service, transport = sheets
    transport.lose_clear_response_once = True
    row = transport.data["КРП Очередь"][1]

    async def after_failure(_):
        row[0], row[3], row[4] = "MANUAL", "AnotherStudent", 10000

    monkeypatch.setattr("app.integrations.sheets.service.asyncio.sleep", after_failure)
    with pytest.raises(SheetsConfigurationError, match="Зарезервированная строка была изменена"):
        await service.ensure_queue_rows([replace(queue_row(), contribution=None)])

    assert row[4] == 10000
    assert not transport.writes
    assert len(transport.clears) == 1


@pytest.mark.asyncio
async def test_unspecified_sales_hides_payout(sheets):
    service, transport = sheets
    transport.data["Ноябрь 2026"][0] = ["Продано дропа на"]
    assert (await service.get_player_dkp("TokyoDance")).payout is None


@pytest.mark.asyncio
async def test_cross_period_submission_preserves_original_date_and_formula_reference(sheets):
    service, transport = sheets
    old_month = copy.deepcopy(transport.data["Ноябрь 2026"])
    old_month[5][1] = (date(2026, 10, 1) - GOOGLE_EPOCH).days
    transport.data["Октябрь 2026"] = old_month
    item = QueueRow(
        "CRP-20261020-0001", datetime(2026, 10, 20, tzinfo=timezone.utc),
        "TokyoDance", "OldTwink", 10000, "123", "Нужна ручная проверка периода.",
        period_title="Октябрь 2026",
    )
    with pytest.raises(SheetsConfigurationError, match="Октябрь 2026"):
        await service.ensure_queue_rows([item])
    await service.repair_queue_formulas(apply=True, period_title="Октябрь 2026")
    await service.ensure_queue_rows([item])
    row = transport.data["КРП Очередь"][1]
    assert row[1] == (date(2026, 10, 20) - GOOGLE_EPOCH).days
    assert "Октябрь 2026" in row[5]
    assert row[8] == "На проверке"
    assert "вне текущего DKP-периода" in row[11]


@pytest.mark.asyncio
async def test_recipient_formula_must_cover_extended_roster(sheets):
    service, transport = sheets
    month = transport.data["Ноябрь 2026"]
    month.extend([] for _ in range(205 - len(month)))
    month.append(["LateRosterMember"])
    period = await service.get_active_period()
    assert period.roster_end_row == 206
    with pytest.raises(SheetsConfigurationError, match="не покрывает состав"):
        await service.ensure_queue_rows([queue_row()])
    await service.repair_queue_formulas(apply=True)
    await service.ensure_queue_rows([queue_row()])
    assert "$A$206" in transport.data["КРП Очередь"][1][5]


@pytest.mark.asyncio
async def test_literal_observed_production_formulas_are_recognized_and_safely_repaired(sheets):
    """Literal read-only snapshot from the real Sheet, not produced by helpers."""
    service, transport = sheets
    actual_f2 = '=IF(C2="","",IF(COUNTIF(\'Ноябрь 2026\'!$A$9:$A$200,C2)>0,"ДА","НЕТ"))'
    actual_j2 = '=IF(D2="","",IF(F2<>"ДА","НЕТ В DKP",IF((COUNTIFS($D$2:$D$500,D2,$I$2:$I$500,"Подтверждено")-IF(I2="Подтверждено",1,0))>0,"УЖЕ ЗАСЧИТАН",IF(COUNTIF($D$2:D2,D2)>1,"ДУБЛЬ В ОЧЕРЕДИ","ОК"))))'
    actual_k2 = '=IF(A2="","",IF(AND(I2="Подтверждено",J2="ОК",E2>=\'Правила\'!$B$3),\'Правила\'!$B$4,0))'
    expected_j2 = '=IF(D2="","",IF(F2<>"ДА","НЕТ В DKP",IF((COUNTIFS($D$2:$D$500,D2,$I$2:$I$500,"Подтверждено")-IF(I2="Подтверждено",1,0))>0,"УЖЕ ЗАСЧИТАН",IF(COUNTIFS($D$2:D2,D2,$I$2:I2,"<>Отклонено")>1,"ДУБЛЬ В ОЧЕРЕДИ","ОК"))))'
    row = transport.data["КРП Очередь"][1]
    row[5], row[9], row[10] = actual_f2, actual_j2, actual_k2
    # Actual observed monthly grid is 198 rows, although F references 200.
    month = transport.data["Ноябрь 2026"]
    month.extend([] for _ in range(198 - len(month)))
    with pytest.raises(SheetsConfigurationError, match="повтор после отклонения"):
        await service.ensure_queue_rows([queue_row()])
    result = await service.repair_queue_formulas()
    assert result == ["Предпросмотр: 1 формул только в пустых строках."]
    assert not transport.writes
    await service.repair_queue_formulas(apply=True)
    assert row[5] == actual_f2
    assert row[9] == expected_j2
    assert row[10] == actual_k2
    await service.ensure_queue_rows([queue_row()])
    assert row[8] == "На проверке"


@pytest.mark.asyncio
async def test_maintenance_cli_uses_worker_lock_and_preview_default(tmp_path, monkeypatch):
    from app.integrations.sheets import cli

    calls = []
    class MaintenanceService:
        def __init__(self, *args, **kwargs):
            calls.append("opened")

        async def repair_queue_formulas(self, **kwargs):
            calls.append(kwargs)
            return ["Предпросмотр: 3 формулы"]

        async def doctor(self, **kwargs):
            return ["Готово"]

        async def close(self):
            calls.append("closed")

    settings = Settings(_env_file=None, data_dir=tmp_path)
    monkeypatch.setattr(cli, "GoogleSheetsService", MaintenanceService)
    with FileLock(str(tmp_path / "krp-worker.lock"), timeout=0):
        busy = await cli.run_command(settings, "repair")
        assert busy["busy"] is True
        assert not calls
    result = await cli.run_command(settings, "repair", period_title="Октябрь 2026")
    assert result["completed"] is True
    assert result["applied"] is False
    assert calls == ["opened", {"apply": False, "period_title": "Октябрь 2026"}, "closed"]
    with FileLock(str(tmp_path / "krp-worker.lock"), timeout=0):
        pass


def test_maintenance_cli_sanitizes_unknown_configuration_errors(monkeypatch, capsys):
    from app.integrations.sheets import cli

    def invalid_settings():
        raise ValueError("sensitive-credential-must-not-be-printed")

    monkeypatch.setattr(cli, "get_settings", invalid_settings)
    monkeypatch.setattr("sys.argv", ["sheets", "doctor"])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 2
    output = capsys.readouterr().out
    assert "sensitive-credential" not in output
    assert json.loads(output)["error_type"] == "ValueError"


@pytest.mark.parametrize("caption", ["Продано", "Любая подпись", ""])
async def test_horizontal_summary_caption_does_not_control_payout(sheets, caption):
    service, transport = sheets
    rows = transport.data["Ноябрь 2026"]
    rows[0] = [caption, 1000000, "Налог", 100000, "К распред.", 900000]
    rows[8][8] = 123456.75
    assert (await service.get_player_dkp("TokyoDance")).payout == Decimal("123456.75")
    rows[8][8] = 0
    assert (await service.get_player_dkp("TokyoDance")).payout == 0
    rows[8][8] = ""
    assert (await service.get_player_dkp("TokyoDance")).payout is None
