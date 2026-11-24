"""Approved one-time maintenance: empty KRP Queue J2:J500 only, after native backup."""

import asyncio
import json

from filelock import FileLock

from app.config import get_settings
from app.integrations.sheets import GoogleSheetsService

SOURCE = "1ELRs34Wbg09fvpuVK24WjPW5lEn1BSlx4O049XdYqhU"
BACKUP = "https://docs.google.com/spreadsheets/d/1ThkkhSeRca8YjzezANFyS-S4RYNTEnyuknZfswuyAVE/edit"
RANGE = "'КРП Очередь'!A1:L500"


async def cells(service):
    result = await service.transport.request("GET", "", params={
        "ranges": RANGE,
        "fields": "sheets(properties(sheetId),data(startRow,startColumn,rowData(values(userEnteredValue,userEnteredFormat,dataValidation))))",
    })
    sheet = result["sheets"][0]
    if sheet["properties"]["sheetId"] != 950242332:
        raise RuntimeError("Unexpected sheet ID")
    return sheet["data"][0]["rowData"]


def entered(cell):
    return cell.get("userEnteredValue", {})


async def repair():
    settings = get_settings()
    if settings.google_spreadsheet_id != SOURCE:
        raise RuntimeError("Unexpected spreadsheet ID")
    with FileLock(str(settings.data_dir / "krp-worker.lock"), timeout=30):
        service = GoogleSheetsService(SOURCE, settings.google_credentials_file,
                                     active_sheet=settings.dkp_active_sheet, timezone=settings.timezone)
        try:
            print("Reading formulas and formatting", flush=True)
            before = await cells(service)
            if len(before) != 500:
                raise RuntimeError("Unexpected queue size")
            pending = []
            for n in range(2, 501):
                row = before[n - 1]["values"]
                if any(entered(row[c]) for c in (0, 1, 2, 3, 4, 6, 7, 8, 11)):
                    raise RuntimeError(f"Row {n} became occupied; no write performed")
                formula = entered(row[9]).get("formulaValue")
                if formula == service._old_check_formula(n):
                    pending.append(n)
                elif formula != service._new_check_formula(n):
                    raise RuntimeError(f"Unknown J{n} formula; no write performed")

            if pending:
                print(f"Applying {len(pending)} approved J formulas", flush=True)
                # One atomic request, only J values. Other fields/columns are untouched.
                await service._batch_write([
                    {"range": f"'КРП Очередь'!J{n}", "values": [[service._new_check_formula(n)]]}
                    for n in pending
                ], formulas=True)

            print("Verifying formulas and formatting", flush=True)
            after = await cells(service)
            if len(after) != len(before):
                raise RuntimeError("Queue size changed during maintenance")
            for r, (previous, current) in enumerate(zip(before, after, strict=True)):
                old_cells, new_cells = previous["values"], current["values"]
                if len(old_cells) != len(new_cells):
                    raise RuntimeError("Cell structure changed during maintenance")
                for c, (old, new) in enumerate(zip(old_cells, new_cells, strict=True)):
                    if c == 9 and r >= 1:
                        if entered(new).get("formulaValue") != service._new_check_formula(r + 1):
                            raise RuntimeError(f"J{r + 1} readback mismatch")
                        for field in ("userEnteredFormat", "dataValidation"):
                            if old.get(field) != new.get(field):
                                raise RuntimeError(f"J{r + 1} metadata or displayed value changed")
                    elif old != new:
                        raise RuntimeError(f"Unexpected change outside approved range: row {r + 1}, column {c + 1}")
            report = {"backup": BACKUP, "spreadsheet_id": SOURCE,
                      "range": "'КРП Очередь'!J2:J500", "changed": len(pending),
                      "verified": 499, "other_columns_unchanged": True,
                      "formats_and_validation_unchanged": True}
            (settings.data_dir / "krp-j-repair-20261120.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps(report, ensure_ascii=False, indent=2))
        finally:
            await service.close()


if __name__ == "__main__":
    try:
        asyncio.run(repair())
    except Exception as error:
        # External exceptions can embed credentials; don't print their text.
        print(json.dumps({"completed": False, "error_type": type(error).__name__}))
        raise SystemExit(1) from None
