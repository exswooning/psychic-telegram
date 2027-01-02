"""Read fallbacks that retain Google error reasons and never downgrade fidelity."""

from __future__ import annotations

import base64
import json
import re
from contextlib import contextmanager

from resilience import TRANSIENT_403_REASONS


def status_of(exc):
    """What Google answered, as a number. "Slow down" is 429, also where Google says it with a 403 and every try was used
    up: who asks for 403 here takes it for a refusal, and a busy minute read as "not ready", "nobody here may see it" and
    "its owner has to share it" (lesson 310)."""
    status = getattr(getattr(exc, "resp", None), "status", None)
    if status is None:
        match = re.search(r"(?:HTTP|HttpError)\s+(\d{3})", str(exc))
        status = match and match[1]
    if status is None:
        return None
    return 429 if int(status) == 403 and any(r in str(exc) for r in TRANSIENT_403_REASONS) else int(status)


# Google Tasks has no words for it: what "does not exist" is the list of somebody's lists. One list, or a task in it, is asked
# for by another address, and is a deleted one (measured on a new account, and on an old Workspace that ended, 2 Jan 2027).
NO_TASKS = "404 when requesting https://tasks.googleapis.com/tasks/v1/users/@me/lists?"


def no_service(exc) -> bool:
    """Google's ways to say that an account has no Drive, no mailbox, no calendar or no to-do lists: it has no licence, or the
    service is switched off for it. An account made a minute ago says the first one too: on the old side nobody is that new."""
    said = str(exc).lower()
    return any(w in said for w in ("active session is invalid", "mail service not enabled", "must be signed up for google calendar",
                                   NO_TASKS))


_ONE_READ = {      # one light question about each service whose "no" has words that are known
    "drive": lambda auth, who: auth.source_drive(who).about().get(fields="user"),
    "gmail": lambda auth, who: auth.source_gmail(who).users().getProfile(userId="me"),
    "calendar": lambda auth, who: auth.source_calendar(who).calendarList().list(maxResults=1),
    "tasks": lambda auth, who: auth.source_tasks(who).tasklists().list(maxResults=1),
}


def off_there(auth, who: str, service: str) -> bool | None:
    """Does their account in the OLD Workspace not have this service: no licence there, or switched off for them? None where
    Google does not say. Asked once, without the minute of tries that a new account needs: before a refusal is taken for the
    new account's, and wherever the last run was told so already (lesson 316)."""
    try:
        _ONE_READ[service](auth, who).execute()
        return False
    except Exception as exc:      # noqa: BLE001 - what Google says is the answer
        return no_service(exc) or None


@contextmanager
def until_gone(engine, service: str):
    """Around what an engine asks for one person. Once their old account has refused the service for a whole series of tries, and
    refuses one light question too, nothing more is asked of it in this run (`engine.gone` holds Google's words): every item left
    took a minute of tries of its own, and somebody with thousands of them held the run for days (lesson 316)."""
    if engine.gone:
        raise RuntimeError(engine.gone)
    try:
        yield
    except Exception as exc:
        if no_service(exc) and off_there(engine.auth, engine.source_user, service):
            engine.gone = str(exc)
        raise


def error_detail(exc):
    """Keep the API message, rather than truncating its URL before the reason."""
    try:
        raw = getattr(exc, "content", b"")
        error = json.loads(raw).get("error", {})
        reasons = ",".join(x.get("reason", "") for x in error.get("errors", []))
        return f"HTTP {exc.resp.status} {error.get('status', '')} {reasons}: {error.get('message', '')}"[
            :1000
        ]
    except (ValueError, TypeError, AttributeError):
        return str(exc)[:1000]


def gmail_raw(svc, mid, execute=lambda fn: fn()):
    """Retry item-level 400s directly, outside a multipart batch, at most twice.

    These reads have succeeded directly for all three affected health items.
    Metadata or snippets are never substituted for a complete raw message.
    """
    for attempt in range(3):
        try:
            message = execute(
                lambda: (
                    svc.users()
                    .messages()
                    .get(userId="me", id=mid, format="raw")
                    .execute()
                )
            )
            raw = message.get("raw")
            if not isinstance(raw, (str, bytes)) or not raw:
                raise RuntimeError(f"Gmail {mid} returned no complete raw message")
            encoded = raw.encode() if isinstance(raw, str) else raw
            decoded = base64.b64decode(
                encoded + b"=" * (-len(encoded) % 4), altchars=b"-_", validate=True
            )
            return decoded, message
        except Exception as exc:
            if status_of(exc) != 400 or attempt == 2:
                raise RuntimeError(
                    f"Gmail raw read {mid}: {error_detail(exc)}"
                ) from exc


def sheet_values(svc, file_id, pace=lambda op: None):
    """Read GRID cells normally and DATA_SOURCE tabs using grid data, not A1 ranges.

    Connected Sheets DATA_SOURCE tabs reject values.batchGet("'Data'") with
    INVALID_ARGUMENT. Their calculated output is not a writable formula. Inspect
    their declared column formulas separately; never silently skip an entire tab.
    """
    pace("read")
    meta = (
        svc.spreadsheets()
        .get(spreadsheetId=file_id, fields="sheets.properties")
        .execute()
    )
    result = []
    for sheet in meta.get("sheets", []):
        prop = sheet["properties"]
        sid, title = prop.get("sheetId"), prop["title"]
        kind = prop.get("sheetType", "GRID")
        if kind == "GRID":
            pace("read")
            got = (
                svc.spreadsheets()
                .values()
                .batchGet(
                    spreadsheetId=file_id,
                    ranges=["'" + title.replace("'", "''") + "'"],
                    valueRenderOption="FORMULA",
                )
                .execute()
            )
            for vr in got.get("valueRanges", []):
                result.append({**vr, "sheetId": sid, "sheetType": kind})
        elif kind == "DATA_SOURCE":
            columns = prop.get("dataSourceSheetProperties", {}).get("columns", [])
            result.append(
                {
                    "sheetId": sid,
                    "sheetType": kind,
                    "values": [[c["formula"]] for c in columns if c.get("formula")],
                }
            )
            # Data-source output is exposed through GridData with an explicit
            # sheet ID; it is not a regular A1 values range.
            pace("read")
            got = (
                svc.spreadsheets()
                .getByDataFilter(
                    spreadsheetId=file_id,
                    body={
                        "dataFilters": [{"gridRange": {"sheetId": sid}}],
                        "includeGridData": True,
                    },
                    fields="sheets(data(startRow,startColumn,rowData(values(userEnteredValue,hyperlink))))",
                )
                .execute()
            )
            for s in got.get("sheets", []):
                for block in s.get("data", []):
                    values = []
                    for row in block.get("rowData", []):
                        values.append(
                            [
                                str(
                                    c.get("userEnteredValue", {}).get("formulaValue")
                                    or c.get("userEnteredValue", {}).get("stringValue")
                                    or c.get("hyperlink")
                                    or ""
                                )
                                for c in row.get("values", [])
                            ]
                        )
                    result.append({"sheetId": sid, "sheetType": kind, "values": values})
        else:
            raise RuntimeError(
                f"Unsupported sheet type {kind!r} in {title!r}; link coverage is incomplete"
            )
    return result
