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
from app.integrations.sheets.awards import AWARD_QUEUE_HEADERS, KM_HEADERS, AwardSnapshot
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
                    "gridProperties": {"rowCount": len(rows),
                                       "columnCount": 15 if title in {"КМ Очередь", "Очередь начислений"} else 12}}}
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


def rename_award_queue(transport):
    rows = transport.rows.pop("КМ Очередь")
    rows[0] = [literal(value) for value in AWARD_QUEUE_HEADERS]
    transport.rows["Очередь начислений"] = rows
    return rows


async def test_queue_rename_preserves_existing_award_identity_and_values(sheets):
    service, transport = sheets
    transport.rows["КМ Очередь"] += [
        award_row("km", source_id="KM-17", amount=120),
        award_row("km", source_id="KM-17", recipient="OtherMain", amount=200),
    ]
    before = await service.get_award_snapshot("km")
    rows = rename_award_queue(transport)
    rows[1:] = reversed(rows[1:])
    after = await service.get_award_snapshot("km")
    assert {item.key: item for item in before} == {item.key: item for item in after}
    assert all(item.source == "km" for item in after)
    assert json.loads(before[0].key) == ["km", "KM-17", "tokyodance"]


@pytest.mark.parametrize("label,amount", [("Герой", 400), ("Прочее", 75.5), ("Блески", 100)])
async def test_unified_queue_keeps_category_and_reads_exact_ledger_amount(sheets, label, amount):
    service, transport = sheets
    rows = rename_award_queue(transport)
    row = award_row("km", source_id="AWARD-42", amount=amount)
    row[2] = literal(label)
    rows.append(row)
    item, = await service.get_award_snapshot("km")
    assert (item.source, item.source_id, item.label) == ("km", "AWARD-42", label)
    assert item.amount == Decimal(str(amount))
    assert item.status == "Подтверждено"
    assert item.recipient_main == "TokyoDance"
    assert await service.get_award_total(item.recipient_main, item.period_start) == ("Ноябрь 2026", Decimal(713), None)


@pytest.mark.parametrize("label", ["Герой", "Прочее"])
@pytest.mark.parametrize("status", ["На проверке", "Отклонено"])
async def test_unified_queue_rejects_positive_amount_before_manual_approval(sheets, label, status):
    service, transport = sheets
    rows = rename_award_queue(transport)
    row = award_row("km", status=status, amount=400)
    row[2] = literal(label)
    rows.append(row)
    with pytest.raises(SheetsConfigurationError, match="не согласованы"):
        await service.get_award_snapshot("km")
    row[12] = formula(0)
    item, = await service.get_award_snapshot("km")
    assert (item.label, item.status, item.amount) == (label, status, Decimal(0))


async def test_two_queue_names_are_ambiguous_instead_of_combining_or_resetting_history(sheets):
    service, transport = sheets
    transport.rows["Очередь начислений"] = [[literal(value) for value in AWARD_QUEUE_HEADERS]]
    with pytest.raises(SheetsConfigurationError, match="оба листа"):
        await service.get_award_snapshot("km")
    assert all("ranges" not in params for _, _, params in transport.calls)


@pytest.mark.parametrize("index,bad_header", [(0, "ID КМ"), (2, "Тип КМ"), (12, "DKP за КМ")])
async def test_new_queue_requires_its_explicit_header_contract(sheets, index, bad_header):
    service, transport = sheets
    rows = rename_award_queue(transport)
    rows[0][index] = literal(bad_header)
    with pytest.raises(SheetsConfigurationError, match="Изменены заголовки"):
        await service.get_award_snapshot("km")


async def test_unknown_queue_rename_is_not_guessed(sheets):
    service, transport = sheets
    transport.rows["Неизвестная очередь"] = transport.rows.pop("КМ Очередь")
    with pytest.raises(SheetsConfigurationError, match="отсутствует"):
        await service.get_award_snapshot("km")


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
    title, total, payout = await service.get_award_total("tokyodance", date(2026, 11, 1))
    assert (title, total, payout) == ("Ноябрь 2026", Decimal(713), None)


async def test_total_uses_latest_literal_and_does_not_read_rules(sheets):
    service, transport = sheets
    transport.rows["Ноябрь 2026"][2][7] = literal(901)
    transport.rows["Ноябрь 2026"][2][7]["effectiveValue"] = {"numberValue": 700}
    assert await service.get_award_total("TokyoDance", date(2026, 11, 1)) == ("Ноябрь 2026", Decimal(901), None)


async def test_missing_month_or_original_roster_has_explicit_unavailable_total(sheets):
    service, _ = sheets
    assert await service.get_award_total("TokyoDance", date(2026, 10, 1)) == ("Октябрь 2026", None, None)
    assert await service.get_award_total("TokyoDance", date(2026, 12, 1)) == ("Декабрь 2026", None, None)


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


@pytest.mark.parametrize("sales, value, expected", [
    (1000000, formula(12345.6), Decimal("12345.6")),
    (0, formula(0), Decimal(0)), ("", formula(0), None),
    (1000000, formula(error=True), None), (1000000, formula(), None),
])
async def test_notification_payout_from_original_month(sheets, sales, value, expected):
    service, transport = sheets
    rows = transport.rows["Ноябрь 2026"]
    rows.insert(0, [literal("Продано"), literal(sales), literal("Налог")])
    rows[-1].append(value)
    assert await service.get_award_total("TokyoDance", date(2026, 11, 1)) == (
        "Ноябрь 2026", Decimal(713), expected,
    )
