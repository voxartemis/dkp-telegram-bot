import asyncio
import copy
import re

import pytest

from app.integrations.sheets import GoogleSheetsService, SheetsConfigurationError, SheetsUnavailable
from app.integrations.sheets.windows import WINDOWS_HEADERS


class WindowTransport:
    def __init__(self):
        self.rows = [
            list(WINDOWS_HEADERS),
            ["TokyoDance", "Tokyo", True, "Eline\nLune\nCharlotte\nАквитанка", "Активен", "КЛ"],
            ["OtherMain", "OtherCP", False, "OtherWindow, AnotherWindow", "Неактивен", "note"],
        ]
        self.formulas = {}
        self.writes = []
        self.grid_reads = 0
        self.fail_before = 0
        self.lose_response = 0
        self.stale_effective_after_write = False
        self.effective_overrides = {}
        self.omit_entered = set()
        self.omit_trailing_blanks = False
        self.partial_write_once = 0
        self.requests = []

    async def request(self, method, path, *, params=None, json=None):
        self.requests.append((method, path, copy.deepcopy(params)))
        await asyncio.sleep(0)
        if method == "GET" and path == "" and "ranges" not in params:
            return {"sheets": [{"properties": {
                "title": "Окна", "sheetId": 265996211,
                "gridProperties": {"rowCount": len(self.rows), "columnCount": 8},
            }}]}
        if method == "GET" and path == "" and "ranges" in params:
            self.grid_reads += 1
            assert params["includeGridData"] == "true"
            match = re.fullmatch(r"'Окна'!A(\d+):H(\d+)", params["ranges"])
            first, last = map(int, match.groups())
            assert 1 <= first <= last <= len(self.rows)
            data = []
            for number, row in enumerate(self.rows[first - 1:last], first):
                cells = []
                for column, value in enumerate(row):
                    if isinstance(value, bool):
                        entered = {"boolValue": value}
                    elif isinstance(value, (int, float)):
                        entered = {"numberValue": value}
                    else:
                        entered = {"stringValue": value}
                    cells.append({
                        "userEnteredValue": {"formulaValue": self.formulas[(number, column)]}
                        if (number, column) in self.formulas else entered,
                        "effectiveValue": self.effective_overrides.get((number, column), entered),
                    })
                    if (number, column) in self.omit_entered:
                        cells[-1].pop("userEnteredValue")
                data.append({"values": cells})
            if self.omit_trailing_blanks:
                while data and not data[-1]["values"]:
                    data.pop()
            return {"sheets": [{"data": [{"startRow": first - 1, "rowData": data}]}]}
        if method == "POST" and path == "/values:batchUpdate":
            self.writes.append(copy.deepcopy(json))
            assert json["valueInputOption"] == "RAW"
            if self.fail_before:
                self.fail_before -= 1
                raise SheetsUnavailable("simulated request did not apply")
            touched_rows = set()
            for index, update in enumerate(json["data"], 1):
                match = re.fullmatch(r"'Окна'!([ADE])(\d+)", update["range"])
                assert match is not None, "Only A/D/E input cells are writable"
                row, column = int(match[2]) - 1, ord(match[1]) - ord("A")
                assert 1 <= row < len(self.rows)
                touched_rows.add(row)
                self.rows[row].extend([""] * max(0, column + 1 - len(self.rows[row])))
                if self.stale_effective_after_write:
                    self.effective_overrides[(row + 1, column)] = {"stringValue": self.rows[row][column]}
                self.rows[row][column] = update["values"][0][0]
                self.omit_entered.discard((row + 1, column))
                if self.partial_write_once == index:
                    self.partial_write_once = 0
                    raise SheetsUnavailable("simulated partially applied batch")
            assert len(touched_rows) == 1
            if self.lose_response:
                self.lose_response -= 1
                raise SheetsUnavailable("simulated applied write lost its response")
            return {"totalUpdatedCells": 1}
        raise AssertionError((method, path, params, json))

    async def close(self):
        pass


@pytest.fixture
def windows():
    transport = WindowTransport()
    return GoogleSheetsService("spreadsheet", transport=transport), transport


async def test_register_windows_changes_only_owner_d_and_preserves_existing_text(windows):
    service, transport = windows
    before = copy.deepcopy(transport.rows)
    result = await service.register_windows("tokyodance", [" NewOne ", "NewTwo"])
    assert result.added == ["NewOne", "NewTwo"]
    assert result.already_registered == [] and result.conflicts == {}
    before[1][3] += "\nNewOne\nNewTwo"
    assert transport.rows == before
    assert len(transport.writes) == 1


async def test_normalized_duplicates_other_owners_and_mains_do_not_get_claimed(windows):
    service, transport = windows
    result = await service.register_windows("TokyoDance", [
        "ｅｌｉｎｅ", "OtherWindow", "ANOTHERWINDOW", "NewOne", "ｎｅｗｏｎｅ", "OtherMain", "TokyoDance",
    ])
    assert result.added == ["NewOne"]
    assert result.already_registered == ["ｅｌｉｎｅ"]
    assert result.conflicts == {
        "OtherWindow": "OtherMain", "ANOTHERWINDOW": "OtherMain",
        "OtherMain": "OtherMain", "TokyoDance": "TokyoDance",
    }
    assert transport.rows[2][3] == "OtherWindow, AnotherWindow"
    assert transport.rows[1][3].splitlines().count("NewOne") == 1


async def test_repeated_registration_is_read_only(windows):
    service, transport = windows
    await service.register_windows("TokyoDance", ["NewOne"])
    result = await service.register_windows("TokyoDance", ["newone"])
    assert result.added == [] and result.already_registered == ["newone"]
    assert len(transport.writes) == 1


async def test_new_main_cannot_also_be_another_owners_window(windows):
    service, transport = windows
    before = copy.deepcopy(transport.rows)
    with pytest.raises(ValueError, match="основа уже указана как окно"):
        await service.register_windows("otherwindow", ["NewOne"])
    assert transport.rows == before
    assert not transport.writes


async def test_new_owner_is_created_in_unused_row_without_guessing_cp_or_pl(windows):
    service, transport = windows
    transport.rows.append(["", "", False, "", "", "", "", ""])
    before = copy.deepcopy(transport.rows)
    result = await service.register_windows("NotInRoster", ["NewOne", "NewTwo"])
    assert result.added == ["NewOne", "NewTwo"]
    assert transport.rows[:-1] == before[:-1]
    assert transport.rows[-1] == ["NotInRoster", "", False, "NewOne\nNewTwo", "Активен", "", "", ""]
    assert [item["range"] for item in transport.writes[0]["data"]] == ["'Окна'!A4", "'Окна'!D4", "'Окна'!E4"]


async def test_empty_owner_never_creates_a_row(windows):
    service, transport = windows
    before = copy.deepcopy(transport.rows)
    with pytest.raises(ValueError):
        await service.register_windows("", ["NewOne"])
    assert transport.rows == before
    assert not transport.writes


async def test_duplicate_owner_rows_are_rejected(windows):
    service, transport = windows
    transport.rows.append(["tokyodance", "OtherCP", False, "", "Активен", ""])
    with pytest.raises(SheetsConfigurationError, match="несколько строк"):
        await service.register_windows("TokyoDance", ["NewOne"])
    assert not transport.writes


async def test_formula_in_destination_is_never_overwritten(windows):
    service, transport = windows
    transport.formulas[(2, 3)] = '=JOIN(CHAR(10);"Eline";"Lune")'
    with pytest.raises(SheetsConfigurationError, match="формул"):
        await service.register_windows("TokyoDance", ["NewOne"])
    assert not transport.writes


async def test_raw_formula_like_nickname_remains_literal_and_can_be_read_again(windows):
    service, transport = windows
    transport.rows[1][3] = ""
    first = await service.register_windows("TokyoDance", ["=Literal"])
    second = await service.register_windows("TokyoDance", ["=literal"])
    assert first.added == ["=Literal"]
    assert second.already_registered == ["=literal"]
    assert transport.rows[1][3] == "=Literal"
    assert len(transport.writes) == 1


async def test_lost_response_is_reconciled_without_duplicate_write(windows):
    service, transport = windows
    transport.lose_response = 1
    result = await service.register_windows("TokyoDance", ["Eline", "NewOne"])
    assert result.added == ["NewOne"]
    assert result.already_registered == ["Eline"]
    assert len(transport.writes) == 1
    assert transport.grid_reads == 2


async def test_lost_response_reconciliation_uses_entered_value_despite_stale_effective_cache(windows):
    service, transport = windows
    transport.lose_response = 1
    transport.stale_effective_after_write = True
    result = await service.register_windows("TokyoDance", ["NewOne"])
    assert result.added == ["NewOne"]
    assert len(transport.writes) == 1
    # The next request must not lose or re-add a window hidden by effectiveValue.
    result = await service.register_windows("TokyoDance", ["newone", "NewTwo"])
    assert result.already_registered == ["newone"]
    assert result.added == ["NewTwo"]
    assert transport.rows[1][3] == "Eline\nLune\nCharlotte\nАквитанка\nNewOne\nNewTwo"


async def test_cleared_windows_cell_does_not_restore_stale_effective_names(windows):
    service, transport = windows
    transport.effective_overrides[(2, 3)] = {"stringValue": transport.rows[1][3]}
    transport.rows[1][3] = ""
    transport.omit_entered.add((2, 3))
    result = await service.register_windows("TokyoDance", ["NewOne"])
    assert result.added == ["NewOne"]
    assert transport.rows[1][3] == "NewOne"


async def test_cleared_owner_and_windows_do_not_reappear_from_stale_effective_cache(windows):
    service, transport = windows
    for column in (0, 3):
        transport.effective_overrides[(2, column)] = {"stringValue": transport.rows[1][column]}
        transport.rows[1][column] = ""
        transport.omit_entered.add((2, column))
    transport.rows.append([])
    result = await service.register_windows("TokyoDance", ["NewOne"])
    assert result.added == ["NewOne"]
    # The old row still has CP/PL/status/notes and must not be overwritten.
    assert transport.rows[1][0] == "" and transport.rows[1][3] == ""
    assert transport.rows[-1] == ["TokyoDance", "", "", "NewOne", "Активен"]


async def test_failed_write_retries_after_fresh_read(windows):
    service, transport = windows
    transport.fail_before = 1
    result = await service.register_windows("TokyoDance", ["NewOne"])
    assert result.added == ["NewOne"]
    assert len(transport.writes) == 2
    assert transport.grid_reads == 2
    assert transport.rows[1][3].splitlines().count("NewOne") == 1


async def test_persistent_write_failure_remains_retryable(windows):
    service, transport = windows
    before = copy.deepcopy(transport.rows)
    transport.fail_before = 2
    with pytest.raises(SheetsUnavailable):
        await service.register_windows("TokyoDance", ["NewOne"])
    assert transport.rows == before
    assert len(transport.writes) == 2 and transport.grid_reads == 3


async def test_parallel_calls_cannot_claim_same_window_for_two_owners(windows):
    service, transport = windows
    first, second = await asyncio.gather(
        service.register_windows("TokyoDance", ["NewOne"]),
        service.register_windows("OtherMain", ["newone"]),
    )
    assert first.added == ["NewOne"]
    assert second.added == [] and second.conflicts == {"newone": "TokyoDance"}
    assert len(transport.writes) == 1


async def test_scan_uses_actual_grid_bounds_and_row_numbers_across_pages(windows):
    service, transport = windows
    transport.rows[1][0] = "EarlierMain"
    transport.rows.extend([[] for _ in range(1002 - len(transport.rows))])
    transport.rows[-1] = ["TokyoDance", "Tokyo", False, "Existing", "Активен", ""]
    result = await service.register_windows("TokyoDance", ["NewOne"])
    assert result.added == ["NewOne"]
    assert transport.rows[-1][3] == "Existing\nNewOne"
    assert transport.writes[0]["data"][0]["range"] == "'Окна'!D1002"


@pytest.mark.parametrize("change", ["headers", "orphan", "number"])
async def test_invalid_roster_shape_fails_without_writing(windows, change):
    service, transport = windows
    if change == "headers":
        transport.rows[0][3] = "Changed"
    elif change == "orphan":
        transport.rows[2][0] = ""
    else:
        transport.rows[1][3] = 123
    with pytest.raises(SheetsConfigurationError):
        await service.register_windows("TokyoDance", ["NewOne"])
    assert not transport.writes


async def test_new_owner_skips_rows_with_any_metadata_or_formulas(windows):
    service, transport = windows
    transport.rows.extend([
        ["", "ReservedCP", False, "", "", ""],
        ["", "", True, "", "", ""],
        ["", "", False, "", "", "Reserved note"],
        ["", "", False, "", "", "", "Reserved G"],
        ["", "", False, "", "", "", "", "Reserved H"],
        ["", "", False, "", "", ""],
        ["", "", False, "", "", ""],
    ])
    transport.formulas[(9, 3)] = '=IF(TRUE;"";"unused")'
    before = copy.deepcopy(transport.rows)
    await service.register_windows("NewMain", ["NewOne"])
    assert transport.rows[:9] == before[:9]
    assert transport.rows[9] == ["NewMain", "", False, "NewOne", "Активен", ""]


async def test_new_owner_uses_grid_capacity_when_trailing_empty_rows_are_omitted(windows):
    service, transport = windows
    transport.rows.extend([[], [], []])
    transport.omit_trailing_blanks = True
    result = await service.register_windows("NewMain", ["NewOne"])
    assert result.added == ["NewOne"]
    assert transport.rows[3] == ["NewMain", "", "", "NewOne", "Активен"]
    assert transport.rows[4:] == [[], []]


async def test_new_owner_capacity_error_never_overwrites_an_existing_row(windows):
    service, transport = windows
    before = copy.deepcopy(transport.rows)
    with pytest.raises(ValueError, match="нет свободных строк"):
        await service.register_windows("NewMain", ["NewOne"])
    assert transport.rows == before and not transport.writes


async def test_conflicts_only_do_not_create_an_empty_owner_or_require_free_capacity(windows):
    service, transport = windows
    result = await service.register_windows("NewMain", ["OtherWindow", "NewMain"])
    assert result.added == []
    assert result.conflicts == {"OtherWindow": "OtherMain", "NewMain": "NewMain"}
    assert not transport.writes


async def test_new_owner_lost_response_does_not_create_a_second_row(windows):
    service, transport = windows
    transport.rows.extend([[], []])
    transport.lose_response = 1
    transport.stale_effective_after_write = True
    result = await service.register_windows("NewMain", ["NewOne"])
    assert result.added == ["NewOne"]
    assert transport.rows[3] == ["NewMain", "", "", "NewOne", "Активен"]
    assert transport.rows[4] == []
    assert len(transport.writes) == 1


@pytest.mark.parametrize("applied_cells", [1, 2])
async def test_partial_creation_retry_repairs_same_owner_row(windows, applied_cells):
    service, transport = windows
    transport.rows.extend([[], []])
    transport.partial_write_once = applied_cells
    result = await service.register_windows("NewMain", ["NewOne"])
    assert result.added == ["NewOne"]
    assert transport.rows[3] == ["NewMain", "", "", "NewOne", "Активен"]
    assert transport.rows[4] == []
    assert len(transport.writes) == 2
    assert all(item["range"].endswith("4") for batch in transport.writes for item in batch["data"])


async def test_parallel_new_owners_use_different_empty_rows(windows):
    service, transport = windows
    transport.rows.extend([[], []])
    first, second = await asyncio.gather(
        service.register_windows("NewMainOne", ["NewOne"]),
        service.register_windows("NewMainTwo", ["NewTwo"]),
    )
    assert first.added == ["NewOne"] and second.added == ["NewTwo"]
    assert transport.rows[3] == ["NewMainOne", "", "", "NewOne", "Активен"]
    assert transport.rows[4] == ["NewMainTwo", "", "", "NewTwo", "Активен"]
