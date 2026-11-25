import copy
import json
import re
from datetime import date
from decimal import Decimal
from urllib.parse import unquote

import pytest

from app.integrations.sheets import (
    GoogleSheetsService,
    NoActivePeriod,
    SheetsConfigurationError,
    SheetsUnavailable,
)
from app.integrations.sheets.awards import KM_HEADERS, AwardSnapshot
from app.integrations.sheets.service import GOOGLE_EPOCH, MONTH_HEADERS, QUEUE_HEADERS


def literal(value):
    key = "boolValue" if isinstance(value, bool) else "numberValue" if isinstance(value, (int, float)) else "stringValue"
    return {"userEnteredValue": {key: value}, "effectiveValue": {key: value}}


def formula(value=None, *, error=False):
    result = {"userEnteredValue": {"formulaValue": "=fixture"}}
    if error:
        result["effectiveValue"] = {"errorValue": {"type": "REF", "message": "fixture"}}
    elif value is not None:
        result["effectiveValue"] = literal(value)["effectiveValue"]
    return result


def award_row(source, *, source_id="event-1", recipient="TokyoDance", student="Twink1", amount=10,
              status="Подтверждено", occurred_on=date(2026, 11, 30)):
    row = [{} for _ in range(12 if source == "krp" else 15)]
    row[0] = literal(source_id)
    row[1] = literal((occurred_on - GOOGLE_EPOCH).days)
    row[2] = literal(recipient if source == "krp" else "Блески")
    row[3] = literal(student if source == "krp" else recipient)
    row[8 if source == "krp" else 10] = literal(status)
    row[10 if source == "krp" else 12] = formula(amount)
    return row


def month_rows(start, recipient="TokyoDance", total=713):
    return [
        [literal("Начало месяца"), formula((start - GOOGLE_EPOCH).days)],
        [literal(v) for v in MONTH_HEADERS],
        [literal(recipient), literal("CP"), literal(300), literal(40), {}, literal(False), literal(75), formula(total)],
    ]


class GridTransport:
    def __init__(self):
        self.rows = {
            "КРП Очередь": [[literal(v) for v in QUEUE_HEADERS]],
            "КМ Очередь": [[literal(v) for v in KM_HEADERS]],
            "Ноябрь 2026": month_rows(date(2026, 11, 1)),
            "Декабрь 2026": month_rows(date(2026, 12, 1), recipient="SomeoneElse", total=999),
        }
        self.calls = []
        self.error = None

    async def request(self, method, path, *, params=None, json=None):
        assert method == "GET", "Notifications must never modify the ledger"
        self.calls.append((method, path, params))
        if self.error:
            raise self.error
        if path == "" and "ranges" not in params:
            return {"sheets": [{"properties": {"title": title, "sheetId": index,
                    "gridProperties": {"rowCount": len(rows), "columnCount": 15 if title == "КМ Очередь" else 12}}}
                    for index, (title, rows) in enumerate(self.rows.items())]}
        area = params["ranges"] if path == "" else unquote(path.removeprefix("/values/"))
        match = re.fullmatch(r"'(.+)'!([A-Z])(\d+):([A-Z])(\d+)", area)
        assert match, area
        title, start_col, start_row, end_col, end_row = match.groups()
        first, last = int(start_row) - 1, int(end_row)
        c1, c2 = ord(start_col) - 65, ord(end_col) - 64
        selected = copy.deepcopy([r[c1:c2] for r in self.rows[title][first:last]])
        if path:
            def value(cell):
                value = cell.get("effectiveValue", {})
                return next(iter(value.values()), "")
            return {"values": [[value(c) for c in r] for r in selected]}
        return {"sheets": [{"properties": {"title": title}, "data": [{
            "startRow": first, "startColumn": c1,
            "rowData": [{"values": r} for r in selected],
        }]}]}


@pytest.fixture
def sheets():
    transport = GridTransport()
    return GoogleSheetsService("fixture", transport=transport, active_sheet="Декабрь 2026"), transport


@pytest.mark.parametrize("source", ["krp", "km"])
async def test_snapshot_key_survives_row_reordering_and_reads_exact_award(sheets, source):
    service, transport = sheets
    title = "КРП Очередь" if source == "krp" else "КМ Очередь"
    transport.rows[title] += [award_row(source, amount=22.5), award_row(source, source_id="event-2", amount=40)]
    first = await service.get_award_snapshot(source)
    transport.rows[title][1:] = reversed(transport.rows[title][1:])
    second = await service.get_award_snapshot(source)
    assert {v.key: v for v in first} == {v.key: v for v in second}
    assert first[0].amount == Decimal("22.5")
    assert first[0].occurred_on == date(2026, 11, 30)
    assert first[0].period_start == date(2026, 11, 1)
    assert json.loads(first[0].key) == [source, "event-1", "twink1" if source == "krp" else "tokyodance"]


def test_keys_normalize_unicode_without_merging_distinct_recipients_or_ids():
    a = AwardSnapshot("krp", "CRP-1", "Main", date(2026, 11, 30), Decimal(10), "Подтверждено", "Ученики", "Ｔｗｉｎｋ")
    b = AwardSnapshot("krp", "CRP-1", "OtherMain", a.occurred_on, a.amount, a.status, a.label, "twink")
    assert a.key == b.key
    assert AwardSnapshot("km", "KM-1", "Main", a.occurred_on, a.amount, a.status, "Блески").key != (
        AwardSnapshot("km", "KM-1", "OtherMain", a.occurred_on, a.amount, a.status, "Блески").key
    )


async def test_pending_and_rejected_items_remain_independent_in_snapshot(sheets):
    service, transport = sheets
    transport.rows["КРП Очередь"] += [award_row("krp"),
        award_row("krp", student="Twink2", amount=0, status="На проверке"),
        award_row("krp", student="Twink3", amount=0, status="Отклонено")]
    snapshot = await service.get_award_snapshot("krp")
    assert [v.amount for v in snapshot] == [10, 0, 0]
    assert len({v.key for v in snapshot}) == 3


@pytest.mark.parametrize("source", ["krp", "km"])
async def test_snapshot_prefers_literal_edits_to_stale_effective_values(sheets, source):
    service, transport = sheets
    row = award_row(source, amount=0, status="Отклонено")
    status_col = 8 if source == "krp" else 10
    recipient_col = 2 if source == "krp" else 3
    row[status_col]["effectiveValue"] = {"stringValue": "Подтверждено"}
    row[recipient_col]["effectiveValue"] = {"stringValue": "WrongMain"}
    row[1]["effectiveValue"] = {"numberValue": 46348}
    title = "КРП Очередь" if source == "krp" else "КМ Очередь"
    transport.rows[title].append(row)
    item, = await service.get_award_snapshot(source)
    assert item.status == "Отклонено"
    assert item.recipient_main == "TokyoDance"
    assert item.occurred_on == date(2026, 11, 30)


@pytest.mark.parametrize("bad", [formula(), formula(error=True), literal(""), literal("NaN"), literal(True), literal(-1)])
@pytest.mark.parametrize("source", ["krp", "km"])
async def test_incomplete_or_invalid_amount_rejects_entire_snapshot(sheets, bad, source):
    service, transport = sheets
    row = award_row(source)
    row[10 if source == "krp" else 12] = bad
    transport.rows["КРП Очередь" if source == "krp" else "КМ Очередь"].append(row)
    with pytest.raises(SheetsConfigurationError):
        await service.get_award_snapshot(source)


@pytest.mark.parametrize("status", ["На проверке", "Отклонено"])
async def test_positive_stale_formula_after_status_edit_cannot_create_award(sheets, status):
    service, transport = sheets
    transport.rows["КРП Очередь"].append(award_row("krp", status=status, amount=10))
    with pytest.raises(SheetsConfigurationError, match="не согласованы"):
        await service.get_award_snapshot("krp")


@pytest.mark.parametrize("index,value", [(0, ""), (0, "x" * 257), (1, "bad-date"), (1, True),
                                        (2, "bad\nname"), (2, "invisible\u200b"), (3, ""), (8, "unknown")])
async def test_malformed_populated_rows_do_not_become_silent_baseline(sheets, index, value):
    service, transport = sheets
    row = award_row("krp")
    row[index] = literal(value)
    transport.rows["КРП Очередь"].append(row)
    with pytest.raises(SheetsConfigurationError):
        await service.get_award_snapshot("krp")


@pytest.mark.parametrize("source", ["krp", "km"])
async def test_duplicate_identity_is_rejected_even_if_rows_are_equal(sheets, source):
    service, transport = sheets
    row = award_row(source, recipient="Ｍａｉｎ", student="Ｔｗｉｎｋ")
    duplicate = award_row(source, recipient="main", student="twink")
    transport.rows["КРП Очередь" if source == "krp" else "КМ Очередь"] += [row, duplicate]
    with pytest.raises(SheetsConfigurationError, match="Повторяется идентификатор"):
        await service.get_award_snapshot(source)


async def test_blank_prepared_rows_ignored_but_full_sheet_read_beyond_500(sheets):
    service, transport = sheets
    blank = [{}, {}, {}, {}, {}, formula(), {}, {}, {}, formula(error=True), formula()]
    transport.rows["КРП Очередь"] += [copy.deepcopy(blank) for _ in range(1001)]
    transport.rows["КРП Очередь"].append(award_row("krp"))
    item, = await service.get_award_snapshot("krp")
    assert item.amount == 10
    ranges = [params["ranges"] for _, path, params in transport.calls if path == "" and "ranges" in params]
    assert ranges == ["'КРП Очередь'!A1:L1000", "'КРП Очередь'!A1001:L1003"]


@pytest.mark.parametrize("header", ["Ручное DKP", "Прочее DKP"])
async def test_historical_total_ignores_current_roster_and_override_and_uses_ledger(sheets, header):
    service, transport = sheets
    transport.rows["Ноябрь 2026"][1][6] = literal(header)
    title, total = await service.get_award_total("tokyodance", date(2026, 11, 1))
    assert (title, total) == ("Ноябрь 2026", Decimal(713))


async def test_total_uses_latest_literal_and_does_not_read_rules(sheets):
    service, transport = sheets
    transport.rows["Ноябрь 2026"][2][7] = literal(901)
    transport.rows["Ноябрь 2026"][2][7]["effectiveValue"] = {"numberValue": 700}
    assert await service.get_award_total("TokyoDance", date(2026, 11, 1)) == ("Ноябрь 2026", Decimal(901))


async def test_missing_month_or_original_roster_has_explicit_unavailable_total(sheets):
    service, _ = sheets
    assert await service.get_award_total("TokyoDance", date(2026, 10, 1)) == ("Октябрь 2026", None)
    assert await service.get_award_total("TokyoDance", date(2026, 12, 1)) == ("Декабрь 2026", None)


async def test_ambiguous_period_is_not_silently_treated_as_missing(sheets):
    service, transport = sheets
    transport.rows["Duplicate"] = copy.deepcopy(transport.rows["Ноябрь 2026"])
    with pytest.raises(NoActivePeriod, match="Несколько"):
        await service.get_award_total("TokyoDance", date(2026, 11, 1))


async def test_api_and_formula_errors_propagate_instead_of_inventing_zero_total(sheets):
    service, transport = sheets
    transport.rows["Ноябрь 2026"][2][7] = formula(error=True)
    with pytest.raises(SheetsConfigurationError):
        await service.get_award_total("TokyoDance", date(2026, 11, 1))
    transport.error = SheetsUnavailable("transient")
    with pytest.raises(SheetsUnavailable):
        await service.get_award_total("TokyoDance", date(2026, 11, 1))
