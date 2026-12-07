"""
Minimal Zoho Sheet reader (3-7 Dec 2026) -- the refund form moved from a Google
Form + Google Sheet to a Zoho form + Zoho Sheet, so refund intake now reads
the sheet's `Refund_Clean` tab from Zoho instead of Google.

Read only. Uses the same Zoho OAuth client as Desk but its OWN refresh token
(ZOHO_SHEET_REFRESH_TOKEN) because the Desk token's scopes do not include
ZohoSheet.dataAPI.READ (confirmed: the Sheet API answers error 2403 "OAuth
scope is not valid" to it).

The response parser is deliberately tolerant: Zoho returns range content as
a list of cell objects, grouped by row in some versions and flat in others;
anything that has a row index, a column index and a content/value is taken
as a cell, whichever way it is nested.
"""

import json
import time
import urllib.error
import urllib.parse
import urllib.request

from .config import settings

_token: dict = {"value": "", "expires": 0.0}


class ZohoSheetError(Exception):
    pass


def _client() -> tuple:
    """Sheet-specific client (new account) if set, else the Desk client."""
    return (settings.zoho_sheet_client_id or settings.zoho_client_id,
            settings.zoho_sheet_client_secret or settings.zoho_client_secret)


def configured() -> bool:
    return bool(_client()[0] and _client()[1] and settings.zoho_sheet_refresh_token)


def _access_token() -> str:
    if _token["value"] and time.time() < _token["expires"]:
        return _token["value"]
    data = urllib.parse.urlencode({
        "client_id": _client()[0], "client_secret": _client()[1],
        "refresh_token": settings.zoho_sheet_refresh_token, "grant_type": "refresh_token"}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(
                f"{settings.zoho_accounts}/oauth/v2/token", data=data), timeout=30) as r:
            j = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise ZohoSheetError(f"Zoho token refresh failed: HTTP {e.code} {e.read()[:200]!r}") from e
    except Exception as e:  # noqa: BLE001
        raise ZohoSheetError(f"Zoho token refresh failed: {e}") from e
    if not j.get("access_token"):
        raise ZohoSheetError(f"Zoho token refresh gave no access token: {str(j)[:200]}")
    _token["value"] = j["access_token"]
    _token["expires"] = time.time() + int(j.get("expires_in", 3600)) - 120
    return _token["value"]


def _call(resource_id: str, params: dict) -> dict:
    """POST the method as form data; one retry on the token going stale."""
    for attempt in (1, 2):
        req = urllib.request.Request(
            f"{settings.zoho_sheet_base}/{resource_id}",
            data=urllib.parse.urlencode(params).encode(),
            headers={"Authorization": f"Zoho-oauthtoken {_access_token()}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            body = e.read()[:300].decode("utf-8", "replace")
            if e.code == 401 and attempt == 1 and "scope" not in body.lower():
                _token["value"] = ""  # expired token: refresh once and retry
                continue
            raise ZohoSheetError(f"Zoho Sheet API HTTP {e.code}: {body}") from e
        except Exception as e:  # noqa: BLE001
            raise ZohoSheetError(f"Zoho Sheet API call failed: {e}") from e
    raise ZohoSheetError("Zoho Sheet API: unreachable")


def _walk(node, row_hint, out: dict) -> None:
    """Collects {(row, col): value} from any nesting of cell objects."""
    if isinstance(node, list):
        for n in node:
            _walk(n, row_hint, out)
    elif isinstance(node, dict):
        row = node.get("row_index", row_hint)
        col = node.get("column_index")
        val_key = next((k for k in ("content", "value", "formatted_value") if k in node), None)
        if row is not None and col is not None and val_key:
            out[(int(row), int(col))] = node[val_key]
            return
        for v in node.values():
            if isinstance(v, (list, dict)):
                _walk(v, row, out)


def parse_cells(resp: dict) -> dict:
    out: dict = {}
    _walk(resp, None, out)
    return out


def fetch_block(resource_id: str, tab: str, start_row: int, end_row: int, last_col: int) -> dict:
    resp = _call(resource_id, {"method": "range.content.get", "worksheet_name": tab,
                               "start_row": start_row, "start_column": 1,
                               "end_row": end_row, "end_column": last_col})
    return parse_cells(resp)


def values(resource_id: str, tab: str, first_row: int, last_col: int,
           page_rows: int = 150, max_rows: int = 5000) -> list[list]:
    """Rows from `first_row` down, columns 1..last_col, as lists (missing
    cells are ''), stopping at the first page that comes back completely
    empty. Same shape the Google reader returned."""
    rows: list[list] = []
    start = first_row
    while start < first_row + max_rows:
        cells = fetch_block(resource_id, tab, start, start + page_rows - 1, last_col)
        if not any(str(v).strip() for v in cells.values()):
            break
        for r in range(start, start + page_rows):
            row = [cells.get((r, c), "") for c in range(1, last_col + 1)]
            rows.append(["" if v is None else v for v in row])
        start += page_rows
    while rows and not any(str(v).strip() for v in rows[-1]):
        rows.pop()
    return rows


def probe(resource_id: str, tab: str) -> dict:
    """For the Diagnostics test button: the first rows as parsed, plus the
    raw top-level shape, so a response-format surprise is visible at once."""
    resp = _call(resource_id, {"method": "range.content.get", "worksheet_name": tab,
                               "start_row": 1, "start_column": 1, "end_row": 3, "end_column": 15})
    cells = parse_cells(resp)
    return {"top_level_keys": list(resp.keys())[:10], "cells_parsed": len(cells),
            "row1": [cells.get((1, c), "") for c in range(1, 16)],
            "row2": [cells.get((2, c), "") for c in range(1, 16)]}
