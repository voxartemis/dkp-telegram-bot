"""Bounded write/read reproduction on a disposable sheet, never on ledger cells.

Uses the existing service-account access. No retries, no local formula evaluation,
no financial writes. The new sheet is removed in finally after identity checks.
"""

import json
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import requests
from google.auth.transport.requests import Request
from google.oauth2.service_account import Credentials

from app.config import get_settings

SOURCE = "1ELRs34Wbg09fvpuVK24WjPW5lEn1BSlx4O049XdYqhU"
READ_TIMEOUT = 5


def main():
    settings = get_settings()
    if settings.google_spreadsheet_id != SOURCE:
        raise RuntimeError("Unexpected source spreadsheet")
    credentials = Credentials.from_service_account_file(
        str(settings.google_credentials_file),
        scopes=["https://www.googleapis.com/auth/spreadsheets"],
    )
    auth_request = Request()

    def bounded_auth(*args, **kwargs):
        kwargs["timeout"] = READ_TIMEOUT
        return auth_request(*args, **kwargs)

    credentials.refresh(bounded_auth)
    base = f"https://sheets.googleapis.com/v4/spreadsheets/{SOURCE}"
    records = []
    sheet_id = secrets.randbelow(2_000_000_000) + 1
    title = f"_API_PROBE_{datetime.now(UTC):%Y%m%d_%H%M%S}_{sheet_id}"
    report_path = Path("data/sheets-calculation-repro.json")
    report = {"spreadsheet_id": SOURCE, "created_at": datetime.now(UTC).isoformat(),
              "timeout_seconds": READ_TIMEOUT, "test_sheet_id": sheet_id,
              "test_sheet_title": title, "records": records, "cleanup_verified": False}

    def persist():
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    def call(label, method, path="", *, params=None, payload=None):
        started = time.monotonic()
        record = {"label": label, "method": method,
                  "started_at": datetime.now(UTC).isoformat()}
        body = None
        try:
            with requests.Session() as session:
                session.headers["Authorization"] = f"Bearer {credentials.token}"
                response = session.request(method, base + path, params=params, json=payload,
                                           timeout=(3, READ_TIMEOUT))
            record["http_status"] = response.status_code
            record["cache_headers"] = {k: response.headers[k] for k in
                                       ("Age", "Cache-Control", "ETag") if k in response.headers}
            if response.ok:
                body = response.json()
            else:
                record["error"] = "HTTPError"
        except (requests.RequestException, ValueError) as error:
            record["error"] = type(error).__name__
        record["seconds"] = round(time.monotonic() - started, 3)
        records.append(record)
        return body, record

    def required(label, method, path="", *, params=None, payload=None):
        body, record = call(label, method, path, params=params, payload=payload)
        print(json.dumps(record, ensure_ascii=False), flush=True)
        persist()
        if body is None:
            raise RuntimeError(f"Required request failed: {label}")
        return body

    metadata = required("metadata_before", "GET", params={
        "fields": "properties,sheets.properties(sheetId,title,hidden,gridProperties)"})
    report["spreadsheet_properties"] = metadata["properties"]
    original_sheets = metadata["sheets"]
    print(json.dumps({"calculation_properties": metadata["properties"]}, ensure_ascii=False), flush=True)
    if any(s["properties"]["sheetId"] == sheet_id for s in original_sheets):
        raise RuntimeError("Generated ID collision")
    persist()
    try:
        required("create_disposable_sheet", "POST", ":batchUpdate", payload={"requests": [
            {"addSheet": {"properties": {"sheetId": sheet_id, "title": title,
                                          "hidden": True, "gridProperties": {"rowCount": 5, "columnCount": 3}}}}
        ]})
        cell_range = f"'{title}'!B2"
        required("seed_input_and_formula", "PUT", "/values/" + quote(f"'{title}'!A2:B2", safe=""),
                 params={"valueInputOption": "USER_ENTERED"}, payload={"values": [[1, "=A2*2"]]})

        def probe(phase, expected, previous, mode):
            if mode == "values_get":
                result, record = call(phase + ":" + mode, "GET", "/values/" + quote(cell_range, safe=""),
                                      params={"valueRenderOption": "UNFORMATTED_VALUE"})
                rows = (result or {}).get("values", [])
                value = rows[0][0] if rows and rows[0] else None
            else:
                params = {"ranges": cell_range}
                if mode == "grid_include":
                    params["includeGridData"] = "true"  # Deliberately NO fields mask.
                else:
                    params["fields"] = "sheets(data(startRow,startColumn,rowData(values(userEnteredValue,effectiveValue,formattedValue))))"
                result, record = call(phase + ":" + mode, "GET", params=params)
                cells = [cell for sheet in (result or {}).get("sheets", [])
                         for block in sheet.get("data", []) for row in block.get("rowData", [])
                         for cell in row.get("values", [])]
                record["returned_cells"] = cells
                effective = cells[0].get("effectiveValue", {}) if cells else {}
                value = effective.get("numberValue", effective.get("stringValue"))
            record.update(expected=expected, actual=value, previous_expected=previous)
            record["classification"] = ("no_response" if result is None else
                                         "fresh" if value == expected else
                                         "stale" if previous is not None and value == previous else
                                         "missing" if value is None else "unexpected")
            return record

        for phase, value, previous in (("baseline", 1, None), ("write_11", 11, 2), ("write_23", 23, 22)):
            if phase != "baseline":
                required(phase, "PUT", "/values/" + quote(f"'{title}'!A2", safe=""),
                         params={"valueInputOption": "RAW"}, payload={"values": [[value]]})
            entered = required(phase + ":entered_control", "GET", "/values/" + quote(f"'{title}'!A2:B2", safe=""),
                               params={"valueRenderOption": "FORMULA"})
            if entered.get("values") != [[value, "=A2*2"]]:
                raise RuntimeError("Write readback mismatch")
            modes = ["values_get", "grid_include", "grid_fields"]
            if phase == "write_23":
                modes.reverse()
            with ThreadPoolExecutor(max_workers=3) as pool:
                futures = [pool.submit(probe, phase, value * 2, previous, mode) for mode in modes]
                for future in futures:
                    print(json.dumps(future.result(), ensure_ascii=False), flush=True)
            persist()

        # Every API path also gets a turn as the first reader immediately after
        # its own write. No FORMULA read or competing calculation read can warm
        # the result before that path; complementary reads happen afterwards.
        previous = 46
        for mode, value in (("values_get", 31), ("grid_include", 47), ("grid_fields", 59)):
            phase = "first_reader_" + mode
            required(phase + ":write", "PUT", "/values/" + quote(f"'{title}'!A2", safe=""),
                     params={"valueInputOption": "RAW"}, payload={"values": [[value]]})
            print(json.dumps(probe(phase, value * 2, previous, mode), ensure_ascii=False), flush=True)
            for other_mode in ("values_get", "grid_include", "grid_fields"):
                if other_mode != mode:
                    print(json.dumps(probe(phase, value * 2, previous, other_mode), ensure_ascii=False), flush=True)
            previous = value * 2
            persist()
    finally:
        current = required("metadata_for_cleanup", "GET", params={
            "fields": "properties,sheets.properties(sheetId,title,hidden,gridProperties)"})
        targets = [s for s in current["sheets"] if s["properties"]["sheetId"] == sheet_id]
        if targets:
            if len(targets) != 1 or targets[0]["properties"]["title"] != title:
                raise RuntimeError("Cleanup target identity mismatch")
            required("remove_only_disposable_sheet", "POST", ":batchUpdate",
                     payload={"requests": [{"deleteSheet": {"sheetId": sheet_id}}]})
        after = required("metadata_after", "GET", params={
            "fields": "properties,sheets.properties(sheetId,title,hidden,gridProperties)"})
        report["cleanup_verified"] = after["sheets"] == original_sheets
        report["properties_unchanged"] = after["properties"] == metadata["properties"]
        persist()
        print(json.dumps({"cleanup_verified": report["cleanup_verified"],
                          "properties_unchanged": report["properties_unchanged"],
                          "report": str(report_path)}), flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({"completed": False, "error_type": type(exc).__name__}), flush=True)
        raise SystemExit(1) from None
