#!/usr/bin/env python3
"""Hand the mail to Google, because Google is not rate-limited by us.

Why this exists
---------------
Mail was 349,560 of the 593,816 items in the last real run -- 58.9%, the
single biggest slice -- and it is the only service behind a ceiling that
cannot be raised. Google caps sustained writes at 3/sec/account and states
that particular limit is not adjustable on request, so:

    349,560 messages / 201 users = ~1,739 each
    1,739 / 3 per second         = ~10 minutes per user, floor
                                   regardless of hardware, workers or nodes

Adding machines does not move it. Drive does not have this problem -- it
already uses files.copy server-side, so no bytes cross this host at all.

Google's own Data Migration Service moves mail inside Google's
infrastructure. It does not spend our project's Gmail write quota, because
it is not calling the API on our behalf. It sidesteps the ceiling instead
of pacing against it.

What this does NOT change
-------------------------
The engine keeps its own Gmail migration, and it stays the default. This is
an alternative for the mail leg, chosen per run, not a replacement:

  * DMS has no usable API (the Email Migration API was retired), so this
    drives the Admin console in a browser -- same approach, same fragility
    and same manual fallback as dwd_helper.py, whose conventions this
    follows deliberately.
  * DMS gives per-user console status, not the per-item ledger that makes
    this tool's re-runs idempotent and lets it name exactly which items
    failed. Handing mail over means giving that up for mail.
  * It does not touch Drive, Calendar, Chat, Contacts or Tasks -- 41% of
    the items, which the engine still migrates.

So the intended shape is a hybrid: DMS moves the mail, `main.py migrate
--services drive,calendar,contacts,tasks,chat` moves everything else.

Every selector below is best-effort against the current Admin console DOM.
The console changes without notice, so each step reports what it did, and a
failure prints the manual path rather than leaving the operator stuck --
the same rule dwd_helper.py states and for the same reason.

Usage
-----
    python3 dms_migrate.py --source-domain a.example --target-admin x@b.example
    python3 dms_migrate.py --status          # read progress back
    python3 dms_migrate.py --json
"""
from __future__ import annotations

import logging

import argparse
import json
import os
import re
import time
import sys

import dwd_helper

# /ac/migrate, confirmed from the live console. NOT /ac/dm, which this
# aimed at originally and which resolves to Devices > Overview -- so every
# run drove the wrong page and blamed its selectors. Taken from a
# screenshot of the address bar, not from documentation.
#
#     Data > Data import & export > Data Import
DMS_URL = "https://admin.google.com/ac/migrate"
DMS_PREFIX = "https://admin.google.com/"

# The page offers several sources. The one that matters is "Business
# Gmail" -- Workspace to Workspace.
#
# "Gmail" sits above it, already expanded, with a live Import button and
# the caption "Import email from a personal Gmail account". A driver that
# clicks the first Import it finds sets up a PERSONAL Gmail import and
# reports success. That is the trap this constant exists to avoid.
DMS_SOURCE_LABEL = "Business Gmail"
DMS_WRONG_SOURCE = "Import email from a personal Gmail account"

# The Business Gmail card just links here, so go straight to it and skip
# the expand entirely. Confirmed from the live console's address bar.
DMS_WORKSPACE_URL = "https://admin.google.com/ac/migrate/googleworkspace"

# The four steps, by their own headings. Taken from the page, not guessed:
#
#   Step 1: Connect to source Google Workspace account
#           field  "Source super admin email address"
#           button "Request connection"
#   Step 2: Upload data import maps
#   Step 3: Configure data import settings
#   Step 4: Import data          button "Start import"  (disabled until 1-3)
#
# Step 1 sends an authorization REQUEST that a super admin on the source
# organisation has to approve out of band. Nothing here can click that for
# you -- it happens in the other tenant, deliberately.
STEP1_FIELD = "Source super admin email address"
STEP1_BUTTON = "Request connection"
STEP2_HEADING = "Upload data import maps"
STEP4_BUTTON = "Start import"
STEP1_PENDING = "Pending authorization"
STEP1_VERIFY = "Verify authorization"


log = dwd_helper.log



def _dump(name: str) -> str:
    """A failure's screenshot or page, kept in logs/dwd/ (not /tmp, which a reboot erases)."""
    from dwd_helper import dump_path
    return dump_path(name)


def _find_first(page, selectors: list[str], timeout_ms: int = 8000):
    """The first of several candidate selectors that actually appears.

    Written as a list rather than one selector on purpose: the Admin
    console renders the same control differently across rollouts, and a
    single brittle selector is how this class of tool silently stops
    working. Returns None rather than raising -- the caller decides whether
    a missing control is fatal or just a step already done.
    """
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            loc.wait_for(state="visible", timeout=timeout_ms // len(selectors))
            return loc
        except Exception:      # noqa: BLE001 - a miss is expected, not an error
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            continue
    return None


def open_console(headful: bool, timeout: int, attempts: int = 3):
    """Sign in and land on Data Migration, reusing dwd_helper's login.

    Chromium on the headless box intermittently fails the very first
    navigation to admin.google.com with net::ERR_CERT_VERIFIER_CHANGED (its
    cert-verifier state changes under it mid-request). It clears on a fresh
    try, so retry the whole sign-in rather than surfacing a transient TLS
    hiccup as a failed import -- which matters most when the run is launched
    unattended from the UI.
    """
    from playwright.sync_api import sync_playwright

    last = None
    for attempt in range(attempts):
        p = sync_playwright().start()
        try:
            # Sign in on the console HOME, then navigate. Going straight to
            # /ac/migrate makes Google serve "You need to be a super admin"
            # instead of redirecting to sign-in -- and the sign-in loop only
            # types credentials while the URL contains accounts.google.com,
            # so it exited immediately having authenticated nobody.
            out = dwd_helper._open_dwd_console(
                p, headful, timeout,
                url="https://admin.google.com/",
                ready_prefix="https://admin.google.com/",
                ready_text="Directory")
            if out is None:
                p.stop()
                return None
            browser, page = out
            page.goto(DMS_URL, wait_until="domcontentloaded",
                      timeout=max(timeout * 1000, 30000))
            page.wait_for_timeout(6000)   # the console paints client-side
            return p, browser, page
        except Exception as exc:      # noqa: BLE001
            last = exc
            try:
                p.stop()
            except Exception:         # noqa: BLE001
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            if "ERR_CERT" in str(exc) or "ERR_NETWORK" in str(exc):
                log(f"transient sign-in error, retrying ({attempt + 1}/{attempts}): "
                    f"{str(exc)[:80]}")
                continue
            raise
    if last:
        raise last
    return None





MANUAL = """
Could not drive the console automatically. Do it by hand -- it is a short
flow and this tool has already signed you in:

  1. admin.google.com/ac/migrate/googleworkspace
       (Data -> Data import & export -> Data Import -> Business Gmail)
       Do NOT use the "Gmail" section above Business Gmail: that one is for
       importing from a personal Gmail account.
  2. Step 1: enter the SOURCE super admin address, "Request connection".
  3. Google emails that address. A super admin ON THE SOURCE TENANT has to
     open that mail and approve it. Nothing on the target side can do this,
     and Steps 2-4 stay locked until it is done. Then click
     "Verify authorization".
  4. Step 2: upload a two-column CSV of source,target addresses -- no
     header. This tool writes one from identities.csv for you.
  5. Step 3: choose how far back to bring mail.
  6. Step 4: "Start import".

Then run the rest here WITHOUT mail, so nothing is migrated twice: on the
Services page turn the Gmail toggle off before "Migrate: full scope", or
from a shell:

    main.py --account-id <n> migrate --services drive,calendar,contacts,tasks,chat
"""


# Beside the identities file: the path of the map last uploaded to the console (dms_pipeline reads it).
CONSOLE_MAP_MARK = "console-map.txt"


def import_map_csv(identities: str, out: str) -> tuple[int, str]:
    """Turn the migration's identity map into Google's import map.

    Step 2 wants a two-column CSV of source,target addresses WITH a header
    row -- the console's own example shows 'Source GUser / Target GUser'
    columns, and a headerless file is rejected silently (the upload control
    never registers it). identities.csv carries a different header and a
    third column (entity_type), so it is rewritten.
    """
    import csv

    rows = []
    with open(identities, newline="", encoding="utf-8") as fh:
        for row in csv.reader(fh):
            if len(row) < 2 or "@" not in row[0] or row[0].startswith("source_"):
                continue          # our own header, or a malformed line
            rows.append((row[0].strip(), row[1].strip()))
    with open(out, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(("Source GUser", "Target GUser"))   # the header Google shows
        w.writerows(rows)
    return len(rows), out


def _set_earliest_date(page) -> bool:
    """Set the migration start date to the earliest the picker allows, by
    SELECTING it in the calendar -- not by typing.

    Typing the value into the field updates the DOM but not the datepicker's
    model, so the Step 3 form never becomes dirty and its Save button stays
    disabled (which keeps Start import off). Clicking a real calendar day
    dirties the form and lights up Save. So: open the calendar, walk back
    'Previous year'/'Previous month' while the view still has an in-range
    day, click the first such day, then confirm with the picker's Ok.
    'No emails missed' only needs a date at or before the oldest message,
    and the earliest in-range day is exactly that.
    """
    # Target a specific start date (01/01/1971 -- just above the console's
    # ~1970 floor, which is why 1929 was rejected). It must be SELECTED in
    # the calendar, not typed: typing updates the DOM but not the datepicker
    # model, so the Step 3 form never dirties and its Save button stays off.
    TARGET_YEAR, TARGET_MONTH, TARGET_DAY = 1971, "January", "1"

    def open_cal():
        t = _find_first(page, ['button[aria-label*="calendar" i]',
                               'button[aria-label*="Open calendar" i]'])
        if t is None:
            return False
        try:
            t.click(timeout=4000)
            page.wait_for_timeout(1200)
            return page.locator('[role="gridcell"]').count() > 0
        except Exception:               # noqa: BLE001
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            return False

    def shown_year():
        # the calendar header carries a year (e.g. a '2026' button/label)
        yb = page.get_by_role("button", name=re.compile(r"^(19|20)\d\d$"))
        if yb.count():
            try:
                return int(yb.first.inner_text().strip())
            except Exception:           # noqa: BLE001
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)
                return None
        m = re.search(r"\b(19|20)\d\d\b", page.inner_text("body"))
        return int(m.group()) if m else None

    if not open_cal():
        return False

    # walk Previous year until the header reads the target year
    prev_year = page.get_by_role("button", name="Previous year")
    for _ in range(80):
        y = shown_year()
        if y is None or y <= TARGET_YEAR:
            break
        if not prev_year.count() or not prev_year.first.is_enabled():
            break
        prev_year.first.click(); page.wait_for_timeout(250)

    # walk Previous month back to January of that year
    prev_month = page.get_by_role("button", name="Previous month")
    for _ in range(12):
        if TARGET_MONTH.lower() in page.inner_text("body").lower()[:4000] \
                and f" {TARGET_YEAR}" in page.inner_text("body")[:4000]:
            break
        if not prev_month.count() or not prev_month.first.is_enabled():
            break
        prev_month.first.click(); page.wait_for_timeout(250)

    # click day 1 (exactly -- not 10/11/...), then Ok
    target = None
    for bd in page.locator('[role="gridcell"] button').all():
        try:
            if (bd.inner_text() or "").strip() == TARGET_DAY and bd.is_enabled():
                target = bd
                break
        except Exception:               # noqa: BLE001
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            continue
    if target is None:
        return False
    try:
        target.click(timeout=3000)
        page.wait_for_timeout(600)
    except Exception:                   # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return False
    ok = page.get_by_role("button", name=re.compile("^Ok$", re.I))
    if ok.count() and ok.first.is_enabled():
        try:
            ok.first.click(timeout=3000)
            page.wait_for_timeout(1200)
        except Exception:               # noqa: BLE001
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
    return True


HERE = os.path.dirname(os.path.abspath(__file__))


def metrics_path(account_id=None) -> str:
    """Where this account's DMS counters are cached. One file per account: a single box-wide file meant a
    refresh for account 2 overwrote the numbers account 3's page was showing (8 Nov 2026). The process knows
    its account from its ledger path (data/accounts/<id>/migration.db); DMS_METRICS_FILE still wins when set."""
    named = os.getenv("DMS_METRICS_FILE")
    if named:
        return named
    if account_id is None:
        m = re.search(r"accounts[\\/](\d+)[\\/]", os.getenv("MIGRATION_DB", ""))
        account_id = int(m.group(1)) if m else None
    if account_id is None:
        return os.path.join(HERE, "dms_metrics.json")
    return os.path.join(HERE, "logs", "dms", str(account_id), "metrics.json")


METRICS_FILE = metrics_path()

# The labelled counters Step 4 shows once an import is running or done.
_METRIC_FIELDS = ("Discovered tasks", "Warning", "Failed", "Skipped",
                  "Successful", "Users processed", "Emails discovered",
                  "Emails imported", "Emails skipped", "Emails failed")


def read_metrics(page) -> dict:
    """Scrape Step 4's live counters and status into a plain dict.

    Google shows the real per-user progress here, not in this tool's ledger
    (that is the trade-off of handing mail to DMS), so this is the only place
    the numbers exist -- read them off the page rather than inventing any.
    """
    body = re.sub(r"\s+", " ", page.inner_text("body"))
    j = body.find("Import data")
    seg = body[j:j + 900] if j >= 0 else body
    status = "unknown"
    # Whole words only: the setup page's "ensure you have completed all the previous steps" read as
    # "complete", so a console with no import at all reported one finished (live, 2026-10-31).
    if "To start data import" in seg:
        status = "Not started"
    else:
        for s in ("In progress", "Stopped", "complete", "Not started"):
            if re.search(rf"\b{s}\b", seg, re.IGNORECASE):
                status = s
                break
    metrics = {}
    for label in _METRIC_FIELDS:
        m = re.search(re.escape(label) + r"\s+([\d,]+)", seg)
        if m:
            metrics[label] = int(m.group(1).replace(",", ""))
    return {"status": status, "metrics": metrics,
            "read_at": int(time.time())}


def import_eta(history_path: str, expected_total: int = 0, min_span_sec: int = 600) -> dict | None:
    """How long the running DMS import has left, from its own pace: the console readings of THIS import (the
    trailing run of the history in which "Emails imported" never goes down; a new import starts again near
    zero) -> emails per hour between its first and last reading -> (total - imported - skipped) / rate.
    The console's "Emails discovered" rises in step with "Emails imported" (a. -> b., 22 Nov 2026: equal in every
    reading), so the total is the larger of it and `expected_total` (the source scan's mail count).
    None when there is nothing honest to say: fewer than two readings, under `min_span_sec` apart, no progress,
    no total, or the import already past the total it is measured against."""
    rows = []
    try:
        with open(history_path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                m = r.get("metrics") or {}
                if "Emails imported" in m and r.get("read_at"):
                    rows.append(r)
    except OSError:
        return None
    if not rows:
        return None
    run = [rows[-1]]
    for r in reversed(rows[:-1]):
        if r["metrics"]["Emails imported"] > run[-1]["metrics"]["Emails imported"]:
            break
        run.append(r)
    first, last = run[-1], run[0]
    m = last["metrics"]
    if "complete" in str(last.get("status", "")).lower():
        return {"done": True}
    total = max(m.get("Emails discovered") or 0, expected_total or 0)
    span = last["read_at"] - first["read_at"]
    moved = m["Emails imported"] - first["metrics"]["Emails imported"]
    remaining = total - m["Emails imported"] - (m.get("Emails skipped") or 0)
    if not total or span < min_span_sec or moved <= 0 or remaining <= 0:
        return None
    rate = moved / span
    return {"done": False, "total": total, "remaining": remaining, "perHour": round(rate * 3600),
            "etaSeconds": int(remaining / rate), "basedOnMinutes": int(span // 60), "asOf": last["read_at"]}


def source_mail_total(db_path: str | None) -> int:
    """Messages on the source by the latest scan of each user (main.py discover), 0 when unknown."""
    import sqlite3
    if not db_path or not os.path.isfile(db_path):
        return 0
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        try:
            return int(conn.execute(
                "SELECT COALESCE(SUM(messages_total),0) FROM discovery d WHERE scanned_at="
                "(SELECT MAX(scanned_at) FROM discovery e WHERE e.source_user=d.source_user)").fetchone()[0])
        finally:
            conn.close()
    except sqlite3.Error:
        return 0


def cache_metrics(got: dict, path: str) -> dict:
    """Keep the current observation separate from older timestamped counters.

    Empty console reads must not erase progress history or manufacture completion.
    Never merge partial counters from different observations into one snapshot.
    Each reading is also appended to `<name>.history.jsonl` beside the cache, never overwritten.
    """
    import tempfile
    snapshot = dict(got)
    try:
        with open(path, encoding="utf-8") as fh:
            prior = json.load(fh)
        last = prior if prior.get("metrics") else prior.get("lastCounters")
    except (OSError, ValueError, AttributeError):
        last = None
    if not snapshot.get("metrics") and isinstance(last, dict) and last.get("metrics"):
        snapshot["lastCounters"] = {k: last[k] for k in ("status", "metrics", "read_at") if k in last}
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    try:       # every reading is kept: the cache holds only the newest one
        with open(os.path.splitext(path)[0] + ".history.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(got) + "\n")
    except OSError:
        logging.getLogger(__name__).warning("could not append the DMS reading to its history", exc_info=True)
    fd, tmp = tempfile.mkstemp(prefix=".metrics-", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(snapshot, fh)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return snapshot


def _record_delivered() -> None:
    """Record only previously verified destination receipts. Console completion
    is not evidence for individual items. Status refresh never performs repairs."""
    try:
        from config import Settings
        from db import MigrationDB

        d = MigrationDB(Settings().db_path)
        try:
            n = d.mark_dms_delivered()
        finally:
            d.close()
        if n:
            log(f"the import is complete: {n:,} email(s) recorded as delivered by the DMS")
    except Exception as exc:      # noqa: BLE001
        log(f"could not record the DMS delivery in the ledger: {exc}")


def status(timeout: int, headful: bool) -> dict:
    """Open the console, read the import metrics, cache them to a file."""
    out = {"ok": False, "status": "unknown", "metrics": {}, "detail": ""}
    opened = open_console(headful, timeout)
    if opened is None:
        out["detail"] = "sign-in did not complete"
        return out
    p, browser, page = opened
    try:
        page.goto(DMS_WORKSPACE_URL, wait_until="domcontentloaded",
                  timeout=max(timeout * 1000, 30000))
        page.wait_for_timeout(7000)
        got = read_metrics(page)
        out.update(ok=True, **got)
        if got.get("status") == "complete":
            _record_delivered()
        try:
            out.update(cache_metrics(got, metrics_path()))
        except Exception:             # noqa: BLE001
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return out
    except Exception as exc:          # noqa: BLE001
        out["detail"] = str(exc)[:300]
        return out
    finally:
        if not headful:
            try:
                browser.close(); p.stop()
            except Exception:         # noqa: BLE001
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)


def ledger_identities(out_dir: str = os.path.join("logs", "dms")) -> str | None:
    """This account's user map, from its OWN ledger (the process runs under the
    account's env, so Settings() is that account's MIGRATION_DB).

    The Services-page button passed the repo-root identities.csv instead -- the
    file the seeder leaves, describing whichever tenants were seeded last. On
    this box it mapped all 300 users to target.sarafgloabalexim.com (another
    account's, protected) while the account being imported was target2.
    """
    import csv
    from config import Settings
    from db import MigrationDB
    db = MigrationDB(Settings().db_path)
    mail = db.mail_overrides()      # a person whose mail goes to its own account (User map)
    rows = [(r["source_email"], mail.get(r["source_email"], r["target_email"]))
            for r in db.all_identities()
            if r["entity_type"] == "user"]
    if not rows:
        return None
    os.makedirs(out_dir, exist_ok=True)
    # Named by what it holds (count and a short hash): the console's own file name then says WHICH map it has,
    # and "already uploaded" can only mean the same users. A fixed name let a 1-user import's map stand in
    # for 45 users, and the import re-ran 758 emails and reported "complete" (account 3, 8 Nov 2026).
    import hashlib
    tag = hashlib.sha256("\n".join(",".join(r) for r in sorted(rows)).encode()).hexdigest()[:8]
    path = os.path.join(out_dir, f"identities-from-ledger-{len(rows)}u-{tag}.csv")
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(("source_email", "target_email"))
        w.writerows(rows)
    return path


def rows_off_domain(identities: str, target_domain: str) -> int:
    """How many rows map to an address NOT on the target domain -- the check
    that would have caught the repo-root file, whoever passes one in."""
    import csv
    want = "@" + target_domain.strip().lower()
    with open(identities, newline="", encoding="utf-8") as fh:
        return sum(1 for r in csv.reader(fh)
                   if len(r) >= 2 and "@" in r[1] and not r[1].strip().lower().endswith(want))


def start(source_domain: str, source_admin: str, timeout: int,
          headful: bool, dry_run: bool, identities: str | None = None,
          fresh: bool = False) -> dict:
    """Drive the Google Workspace email data import as far as it can go.

    Stops before Step 4 unless --apply. Step 1 is also a genuine wall: it
    sends an authorization request that a super admin in the SOURCE
    organisation approves in their own console. Nothing here can click that
    on their behalf, and pretending otherwise would be the same class of
    lie as the selectors that reported success against a page they never
    reached.
    """
    result = {"ok": False, "step": "open", "detail": "",
              "manual": MANUAL.strip(), "did": []}
    opened = open_console(headful, timeout)
    if opened is None:
        result["detail"] = "sign-in did not complete"
        return result
    p, browser, page = opened
    try:
        page.goto(DMS_WORKSPACE_URL, wait_until="domcontentloaded",
                  timeout=max(timeout * 1000, 30000))
        page.wait_for_timeout(6000)
        result["step"] = "console"
        log(f"on {page.url}")
        if "googleworkspace" not in page.url:
            result["detail"] = (
                f"expected the Workspace email import page, got {page.url}")
            return result
        result["did"].append("opened the Workspace email import page")

        # A finished or stopped import leaves Step 4 on a 'Complete' screen that offers 'Exit
        # import' or 'Run delta import', never 'Start import'. Exit asks "Exit and delete import?"
        # -- the old map, settings and results are deleted -- and until 2026-10-31 nothing
        # confirmed it, so every run landed back on the old import and a new user could never
        # be added. Only a FRESH import (new, empty target accounts: the A/B's arms) exits;
        # otherwise the delta below continues the existing import without duplicating mail.
        exit_btn = _find_first(page, ['button:has-text("Exit import")']) if fresh and not dry_run else None
        if exit_btn is not None:
            exit_btn.click()
            page.wait_for_timeout(3000)
            page.get_by_role("button", name="Exit and delete import").first.click(timeout=15000)
            page.wait_for_timeout(5000)
            # Exit import returns to the Data Import landing, not the setup
            # steps, so re-navigate and let the console repaint before the
            # step selectors run -- otherwise the Step 2 click times out.
            page.goto(DMS_WORKSPACE_URL, wait_until="domcontentloaded",
                      timeout=max(timeout * 1000, 30000))
            page.wait_for_timeout(7000)
            result["did"].append("cleared a stopped import (Exit import)")

        # --- Step 1 -----------------------------------------------------
        result["step"] = "step1-connect"
        # Already connected: a green 'Connected' badge and a 'Disconnect'
        # button, no email field and no 'Pending'. Skip straight to Step 2.
        connected = _find_first(page, ['text="Connected"',
                                       'button:has-text("Disconnect")'])
        pending = _find_first(page, [f'text="{STEP1_PENDING}"'])
        if connected is not None and pending is None:
            result["did"].append("step 1 already connected")
            box = None
        elif pending is not None:
            # A request is already out. The only thing that can advance it is
            # a super admin in the SOURCE tenant clicking the link Google
            # mailed them; until then "Verify authorization" just re-checks.
            result["did"].append("step 1 request is pending authorization")
            verify = _find_first(page, [f'button:has-text("{STEP1_VERIFY}")'])
            if verify is not None and not dry_run:
                verify.click()
                page.wait_for_timeout(6000)
                still = _find_first(page, [f'text="{STEP1_PENDING}"'])
                if still is not None:
                    result["ok"] = True
                    result["step"] = "step1-pending"
                    result["detail"] = (
                        "still pending: the authorization email sent to the "
                        "source super admin has not been approved yet. "
                        "Nothing on this side can approve it.")
                    return result
                result["did"].append("authorization verified")
            else:
                result["ok"] = True
                result["step"] = "step1-pending"
                result["detail"] = ("a connection request is pending the "
                                    "source admin's approval")
                return result
            box = None
        else:
            box = _find_first(page, [
                f'input[placeholder="{STEP1_FIELD}"]',
                f'input[aria-label="{STEP1_FIELD}"]',
                '//input[contains(@placeholder,"super admin")]',
            ])
            if box is None:
                result["detail"] = (f"no {STEP1_FIELD!r} field on {page.url}")
                return result
        existing = (box.input_value() or "").strip() if box else "connected"
        if existing:
            result["did"].append(f"step 1 already connected as {existing}")
        elif dry_run:
            result["ok"] = True
            result["step"] = "dry-run"
            result["detail"] = (
                "reached Step 1 and stopped. --apply fills the source super "
                "admin and requests the connection; approving it happens in "
                "the SOURCE tenant and cannot be done from here.")
            return result
        else:
            box.click()
            box.type(source_admin, delay=30)
            page.wait_for_timeout(800)
            btn = _find_first(page, [f'button:has-text("{STEP1_BUTTON}")'])
            if btn is None or not btn.is_enabled():
                result["detail"] = (f"{STEP1_BUTTON!r} did not become "
                                    "clickable after entering the address")
                return result
            btn.click()
            page.wait_for_timeout(5000)
            result["did"].append(
                f"requested a connection to {source_admin}")

        # --- Step 2: the import map ------------------------------------
        result["step"] = "step2-map"
        if identities and os.path.isfile(identities):
            # Named after its identities file, so the console's own file name says whose map it holds.
            n, path = import_map_csv(identities, os.path.join(
                "/tmp", "dms-map-" + os.path.splitext(os.path.basename(identities))[0] + ".csv"))
            head = _find_first(page, [
                '[aria-expanded]:has-text("Upload data import maps")',
                f'text="{STEP2_HEADING}"'])
            if head is not None and head.get_attribute("aria-expanded") != "true":
                try:
                    head.click(timeout=8000)
                    page.wait_for_timeout(3000)
                except Exception:      # noqa: BLE001 - already-open is fine
                    logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            # If a processed map is already present (server-side, survives
            # sessions), don't re-upload -- that restarts the slow job.
            s2 = page.inner_text("body")
            i2 = s2.find("Upload data import maps")
            s2seg = s2[i2:i2 + 500].lower() if i2 >= 0 else ""
            # Any .csv already shown means a map is uploaded (processing or
            # done); re-uploading would restart the slow job, so skip it and
            # let the wait loop below ride out any remaining processing.
            ours = os.path.basename(path).lower() in s2seg
            if ".csv" in s2seg and not ours and not fresh:
                # Another map is there. Reusing it re-runs ITS users and nothing else; saying so is the
                # point. A different map needs a fresh import, which is the operator's choice.
                result.update(ok=False, step="stale-map", detail=(
                    "the console's import already holds a different user map than this one "
                    f"({n} users); starting would re-run that import. Use a fresh import "
                    "(--fresh-import) to start one with these users."))
                return result
            if ".csv" in s2seg and ours:
                state = "processing" if "processing" in s2seg else "processed"
                result["did"].append(f"import map already uploaded ({state})")
                already = True
            else:
                # A fresh import must carry ITS users: live, the second arm kept the first arm's
                # map ("already uploaded") and would have imported the wrong mailbox.
                if ".csv" in s2seg:
                    result["did"].append("replaced another run's import map")
                already = False
            # Set the hidden <input type=file> directly. This once looked like
            # it did nothing, but the real fault was a headerless CSV -- with
            # the header row the console accepts it, and a direct set avoids
            # the racy native file-chooser (which fires only sometimes).
            uploaded = already
            if not already:
                up = page.locator('input[type="file"]')
                if up.count():
                    try:
                        up.first.set_input_files(path)
                        page.wait_for_timeout(4000)
                        uploaded = True
                    except Exception:      # noqa: BLE001
                        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
                if not uploaded:           # fall back to the button's chooser
                    btn = _find_first(page,
                                      ['button:has-text("Upload data import map")'])
                    if btn is not None:
                        try:
                            with page.expect_file_chooser(timeout=8000) as fc:
                                btn.click()
                            fc.value.set_files(path)
                            page.wait_for_timeout(4000)
                            uploaded = True
                        except Exception:  # noqa: BLE001
                            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            if uploaded and not already:
                # Which map the console now holds, so a later delta can reuse it (dms_pipeline.console_map).
                try:
                    with open(os.path.join(os.path.dirname(os.path.abspath(identities)), CONSOLE_MAP_MARK),
                              "w", encoding="utf-8") as fh:
                        fh.write(os.path.abspath(identities) + "\n")
                except OSError:
                    logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            if uploaded:
                # Uploading kicks off a SERVER-SIDE 'Processing migration maps'
                # job (visible in the Tasks panel) that can take minutes for
                # hundreds of users; the map does not register -- and Start
                # import stays disabled -- until it finishes. Poll the file
                # row until its 'Processing' tag clears. This is server-side,
                # so it survives across sessions.
                done = False
                for _ in range(100):           # up to ~5 minutes
                    page.wait_for_timeout(3000)
                    b = page.inner_text("body")
                    i2 = b.find("Upload data import maps")
                    seg = b[i2:i2 + 500] if i2 >= 0 else b
                    if "processing" not in seg.lower():
                        done = True
                        break
                if done and already:
                    result["did"].append("kept the import map already there")
                elif done:
                    result["did"].append(
                        f"uploaded and processed an import map of {n} users")
                else:
                    result["did"].append(
                        f"uploaded an import map of {n} users -- still "
                        "processing server-side; re-run to finish once done")
            else:
                result["did"].append(
                    f"prepared {path} ({n} users) -- could not reach the "
                    "upload control")
        else:
            result["did"].append("no identities file given, skipped Step 2")

        # --- Step 3: settings, and the earliest start date -------------
        # "No emails missed" means the earliest date the picker allows, plus
        # deleted and spam included.
        result["step"] = "step3-settings"
        # Clicking the heading text does not toggle the panel; the expandable
        # control is the header element carrying aria-expanded.
        s3 = _find_first(page, [
            '[aria-expanded]:has-text("Configure data import settings")',
            'text="Configure data import settings"'])
        if s3 is not None and s3.get_attribute("aria-expanded") != "true":
            s3.click()
            page.wait_for_timeout(3000)
        for label in ("Import deleted emails", "Import spam emails"):
            box = page.get_by_role("checkbox", name=label)
            try:
                if box.count() and not box.first.is_checked():
                    box.first.check(timeout=4000)
                    result["did"].append(f"enabled {label!r}")
            except Exception:          # noqa: BLE001
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        # Ticked with no labels, "Exclude specific labels" keeps Save disabled ("Labels are
        # required"), so Start import never enables (live, 2026-10-31). Read the box's own state:
        # clicking its text blindly ticked it on a page where it had been off.
        excl = page.get_by_role("checkbox", name="Exclude specific labels")
        try:
            if excl.count() and excl.first.is_checked():
                excl.first.uncheck(timeout=4000)
                page.wait_for_timeout(1500)
                result["did"].append("unticked 'Exclude specific labels' (it had no labels)")
        except Exception:          # noqa: BLE001
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        dated = _set_earliest_date(page)
        if dated:
            result["did"].append("set the start date to the earliest offered")
        else:
            result["did"].append("could not set the start date automatically")

        # Commit Step 3. Its Save control is a div[role=button] whose text is
        # 'Save' (shown uppercase); get_by_role with a plain STRING matches it
        # case-insensitively where a regex did not, and a normal click fires
        # its jsaction where force=True missed. Saving it flips Start import
        # live -- that is the confirmation.
        page.wait_for_timeout(2000)
        start_btn = page.get_by_role("button", name="Start import")
        for _ in range(4):
            sv = page.get_by_role("button", name="Save")
            if sv.count():
                try:
                    sv.first.click(timeout=3000)
                    page.wait_for_timeout(3500)
                except Exception:      # noqa: BLE001
                    logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            if start_btn.count() and start_btn.first.is_enabled():
                result["did"].append("saved Step 3 settings")
                break
            page.wait_for_timeout(1500)

        # --- Step 4 -----------------------------------------------------
        result["step"] = "step4-start"
        page.wait_for_timeout(2000)
        go = _find_first(page, [f'button:has-text("{STEP4_BUTTON}")'])
        if go is None:
            # After an import has run once, the console no longer offers a
            # fresh "Start import" -- its documented way to run again is
            # "Run delta import" (copies new/modified and retries failed).
            # So a re-run continues the mail rather than re-scanning from
            # scratch, which is exactly what you want after a stop.
            delta = _find_first(page, ['button:has-text("Run delta import")'])
            if delta is not None and not dry_run:
                delta.click()
                page.wait_for_timeout(5000)
                result["ok"] = True
                result["started"] = result["delta"] = True
                result["detail"] = "delta import started (continues the mail)"
                result["did"].append("pressed Run delta import")
                return result
            result["detail"] = f"no {STEP4_BUTTON!r} button found"
            result["ok"] = True     # everything up to here did happen
            # No Start button because an import is already running: there is
            # still a finish to wait for.
            result["started"] = read_metrics(page)["status"] == "In progress"
            return result
        if not go.is_enabled():
            page.screenshot(path=_dump("dms-step4-disabled.png"), full_page=True)
            result["ok"] = True
            result["step"], result["detail"] = _start_blocked(page)
            return result
        if not dated:
            # Whatever date the form holds instead leaves older mail behind without a word (lesson 170).
            page.screenshot(path=_dump("dms-step3-no-date.png"), full_page=True)
            result["step"] = "step3-settings"
            result["detail"] = ("not started: the start date could not be set to the earliest, so older mail would be left "
                                "out. Set it by hand in the console (Step 3), press Start import there, or run this again.")
            return result
        if dry_run:
            result["ok"] = True
            result["detail"] = (f"{STEP4_BUTTON!r} is ready. Re-run with "
                                "--apply to press it.")
            return result
        go.click()
        page.wait_for_timeout(5000)
        result["ok"] = True
        result["started"] = True
        result["detail"] = "import started"
        result["did"].append("pressed " + STEP4_BUTTON)
        return result
    except Exception as exc:      # noqa: BLE001 - report, never traceback out
        result["detail"] = str(exc)[:300]
        # The page it stopped on: a renamed control ("Start import", "Exclude specific labels") timed out with only
        # the timeout to read (lesson 123).
        try:
            shot = _dump("dms-start-failed.png")
            page.screenshot(path=shot, full_page=True)
            result["detail"] += f" (page kept: {shot})"
        except Exception:      # noqa: BLE001 - evidence only
            pass
        return result
    finally:
        if not headful:
            try:
                browser.close(); p.stop()
            except Exception:      # noqa: BLE001
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)


def _start_blocked(page) -> tuple[str, str]:
    """Why Start import is still disabled after Steps 1-3, as (step, detail).

    A connection this very run requested is still pending when it gets here,
    and that is what Start import waits on. Reported as step1-pending so
    --watch keeps checking and presses Start import once it is approved --
    it used to exit here, having asked for approval and never started.
    """
    if _find_first(page, [f'text="{STEP1_PENDING}"'], timeout_ms=3000) is not None:
        return "step1-pending", ("Steps 2-3 are done; Start import waits on the "
                                 "source super admin approving the connection")
    return "step4-start", (f"{STEP4_BUTTON!r} still disabled after Steps 1-3 -- see "
                           "logs/dwd/*-dms-step4-disabled.png for which field the console "
                           "is still waiting on.")


# The source-side approval, folded in from dms_read_auth_mail.py + dms_grant.py
# (e8ebe3d, proven live 2026-08-29 but only ever run by hand, so a DMS job
# still stopped at "Pending authorization"). What they learned, kept here:
# every link in Google's mail is a c.gle redirect, so the one to follow is
# the one LABELLED as the authorization request; it lands on an account
# chooser; and the consent it resolves to has a page of its own.
APPROVAL_QUERY = 'from:google.com subject:"Request for authorization" newer_than:3d'
APPROVE_BUTTONS = ("Authorize", "Approve", "Grant", "Allow", "Accept",
                   "Confirm", "Continue", "Agree")


def _source_login() -> tuple[str, str]:
    """The SOURCE super admin's console login (DWD_EMAIL_SOURCE/DWD_PASSWORD_SOURCE,
    from the root-only env file the job's environment is built from)."""
    email = (os.getenv("DWD_EMAIL_SOURCE") or os.getenv("SOURCE_ADMIN", "")).strip()
    # Never a government source's console, and never a login from another tenant: the box keeps one file, and an
    # account whose source is dharan.gov.np (target a.) would otherwise sign in as a.'s admin to approve dharan's
    # request. The approval is then the source admin's own click, and the watch waits for it.
    src = (os.getenv("SOURCE_DOMAIN") or "").strip().lower()
    if src:
        import domain_guard
        if domain_guard.is_government(src) or not email.lower().endswith("@" + src):
            return "", ""
    return email, os.getenv("DWD_PASSWORD_SOURCE", "")


def _approval_link_in(html: str) -> str | None:
    """The link labelled as the authorization request. Anchors are not plain
    href="...", so each URL is matched to the text right after it; the last
    labelled one wins, and with none labelled, the last link (the template's
    call to action)."""
    urls = list(dict.fromkeys(re.findall(r'https?://[^\s"\'<>)]+', html)))
    found = None
    for u in urls:
        i = html.find(u)
        label = re.sub(r"<[^>]+>", " ", html[i:i + 400])
        label = re.sub(r"&nbsp;|&amp;|&#39;|&quot;|&rsquo;", " ", label)
        label = re.sub(r"\s+", " ", label).replace(u, "").strip()
        if re.search(r"view authorization|authorization request|approve|"
                     r"grant|review request", label, re.I):
            found = u
    return found or (urls[-1] if urls else None)


def approval_link(source_admin: str) -> str | None:
    """The authorization link in the newest request mail to the source super
    admin, read with the source service account's own Gmail grant."""
    import base64

    from auth import AuthManager
    from config import Settings

    g = AuthManager(Settings()).source_gmail(source_admin)
    listed = g.users().messages().list(userId="me", q=APPROVAL_QUERY, maxResults=1).execute()
    if not listed.get("messages"):
        return None
    msg = g.users().messages().get(userId="me", id=listed["messages"][0]["id"],
                                   format="full").execute()
    parts, bodies = [msg.get("payload", {})], []
    while parts:
        part = parts.pop()
        data = part.get("body", {}).get("data")
        if data:
            bodies.append(base64.urlsafe_b64decode(data).decode("utf-8", "replace"))
        parts += part.get("parts") or []
    return _approval_link_in("\n".join(bodies))


APPROVE_WAIT_POLLS = 30          # x 3 s: the consents page can take well over 8 s to draw its buttons


def press_approve(page, polls: int = APPROVE_WAIT_POLLS) -> str | None:
    """Wait for the consents page's Approve button and press it; the label pressed, or None.

    Account 3, 13 Nov 2026: one look after a fixed 8 s found the Admin console still loading (a blank
    page under its progress bar), so the request sat unapproved and the DMS waited for a click that
    never came. Polls instead, and reloads once halfway in case the page stalled."""
    for attempt in range(polls):
        for label in APPROVE_BUTTONS:
            btn = page.get_by_role("button", name=re.compile(f"^{label}$", re.I))
            if btn.count() and btn.first.is_enabled():
                btn.first.click()
                page.wait_for_timeout(6000)
                return label
        if attempt == polls // 2:
            page.reload(wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)
    return None


def approve_as_source(timeout: int, headful: bool) -> list[str]:
    """Approve the pending connection as the SOURCE super admin: the link from
    their mail, signed in as them, the page's approve button pressed. Returns
    what it did; the next Verify authorization is the proof. Without
    DWD_PASSWORD_SOURCE the approval stays the source admin's own click."""
    email, password = _source_login()
    if not (email and password):
        return ["no source admin login (DWD_EMAIL_SOURCE/DWD_PASSWORD_SOURCE), so "
                "the approval waits for the source admin to click it"]
    try:
        link = approval_link(email)
    except Exception as exc:      # noqa: BLE001 - say why; the watch keeps going
        return [f"could not read {email}'s mail for the approval link: {str(exc)[:160]}"]
    if not link:
        return [f"no approval mail for {email} yet"]
    from playwright.sync_api import sync_playwright

    saved = {k: os.environ.get(k) for k in ("DWD_EMAIL", "DWD_PASSWORD")}
    os.environ["DWD_EMAIL"], os.environ["DWD_PASSWORD"] = email, password
    p = sync_playwright().start()
    try:
        out = dwd_helper._open_dwd_console(
            p, headful, timeout, url="https://admin.google.com/",
            ready_prefix="https://admin.google.com/", ready_text="Directory")
        if out is None:
            return [f"could not sign in as {email}"]
        _browser, page = out
        page.goto(link, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(8000)
        # The c.gle redirect drops on an account chooser; pick the admin.
        for _ in range(3):
            if "accountchooser" not in page.url and \
                    "Choose an account" not in page.inner_text("body"):
                break
            acct = page.get_by_text(email, exact=False)
            if not acct.count():
                break
            acct.first.click()
            page.wait_for_timeout(8000)
        # A consent id in the resolved URL has a page of its own; go there.
        m = re.search(r"consents%23consents%2F(\w+)|consents/(\w+)", page.url)
        if m:
            direct = f"https://admin.google.com/ac/migrate/consents#consents/{m.group(1) or m.group(2)}"
            if page.url.split("#")[0] != direct.split("#")[0]:
                page.goto(direct, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(8000)
        pressed = press_approve(page)
        shot = _dump("dms-approve.png")
        page.screenshot(path=shot, full_page=True)
        if pressed:
            return [f"pressed {pressed!r} as {email}"]
        # The path it was saved to, not /tmp/dms_approve.png (which named no file since lessons 6-7; lesson 122).
        return [f"no approve button on {page.url.split('?')[0]} (see {shot})"]
    except Exception as exc:      # noqa: BLE001
        return [f"approving as {email} failed: {str(exc)[:160]}"]
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        try:
            p.stop()
        except Exception:         # noqa: BLE001
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)


# How often to read a running import. Each read is a fresh sign-in, and an
# import runs for hours, so this is slow on purpose.
DONE_POLL_SEC = int(os.getenv("DMS_POLL_SEC", "900"))
# One quick look at a delta before that: for a few people it is over in a minute or two (161 emails, infinexcreation.com,
# lesson 215), and a quarter of an hour passed before anyone looked.
DELTA_FIRST_LOOK_SEC = int(os.getenv("DMS_DELTA_FIRST_LOOK_SEC", "180"))


def identity_sources(identities: str | None) -> list[str] | None:
    """The source users an identity file names, or None for "every user in the ledger" (no file).
    A one-user arm's import is reconciled for that user only: reconciling the whole ledger read
    46,108 message bodies (info@s. alone 39,428) behind a 758-message import -- 15 h and counting,
    with three other arms queued on the console lock (live, 2026-11-02)."""
    if not identities:
        return None
    import csv
    try:
        with open(identities, newline="", encoding="utf-8") as fh:
            return [r[0].strip() for r in csv.reader(fh)
                    if len(r) >= 2 and "@" in r[0] and not r[0].startswith("source_")]
    except OSError:
        return None       # unreadable now: the whole ledger, as before this existed


def owes_mail(db, users) -> bool:
    """Does the ledger hold emails deferred to the DMS for any of these users?"""
    from config import DEFERRED_TO_DMS
    marks = ",".join("?" * len(users))
    return db.conn.execute(
        f"SELECT 1 FROM audit_log WHERE item_type='message' AND status=? AND source_user IN ({marks}) LIMIT 1",
        (DEFERRED_TO_DMS, *users)).fetchone() is not None


def record_deliveries(st, db, users) -> int:
    """Check each email the DMS owed these users on the target (content and labels) and record the ones
    found as delivered (split_mail.reconcile_dms). Returns how many could not be confirmed."""
    from auth import AuthManager
    from split_mail import reconcile_dms
    # Mailboxes in parallel (DMS_RECONCILE_USERS, default 4): Gmail's quota is per user, so each group keeps its own
    # 40 reads a second. One at a time ran ~4 emails a second for 300 users -- ~14 h on a. -> b. (11 Dec 2026).
    users = list(users or [])
    groups = max(1, min(len(users) or 1, int(os.getenv("DMS_RECONCILE_USERS", "4") or 1)))
    if groups == 1:
        checked = reconcile_dms(AuthManager(st), db, st, progress=log, users=users or None)
        log("DMS delivery reconciliation: " + json.dumps(checked, default=str))
        return checked["blocked"]
    from concurrent.futures import ThreadPoolExecutor
    auth = AuthManager(st)
    shards = [users[i::groups] for i in range(groups)]      # interleaved: the groups move through the list together
    with ThreadPoolExecutor(max_workers=groups, thread_name_prefix="dms-reconcile-users") as pool:
        results = list(pool.map(lambda part: reconcile_dms(auth, db, st, progress=log, users=part), shards))
    for checked in results:
        log("DMS delivery reconciliation: " + json.dumps(checked, default=str))
    return sum(c["blocked"] for c in results)


def delivery_blocked(users: list[str] | None) -> int:
    """How many of these users' mailboxes the DMS has not delivered (0 = all there). No browser, and cheap:
    only users the ledger still owes mail are read email by email (each one recorded as it is confirmed, so a
    retry resumes where the last stopped); everyone else is judged by counts. The 1:1 check of every message
    is the verify after the DMS's, not this (a full read of 300 mailboxes outran the pipeline's 30-minute
    watchdog on 8 Dec 2026 and opened a 'DMS did not start' incident)."""
    from config import Settings
    from auth import AuthManager
    from db import MigrationDB
    from mail_completion import compare_mail_counts, full_mail_check
    st = Settings()
    db = MigrationDB(st.db_path)
    try:
        blocked, by_id = 0, None
        if users:
            owed = {u for u in users if owes_mail(db, [u])}
            if owed:
                # Then everyone else by counts: returning here called a person short of mail the ledger never saw
                # delivered (lesson 168).
                blocked = record_deliveries(st, db, [u for u in users if u in owed])
                users = [u for u in users if u not in owed]
                if not users:
                    return blocked
                by_id = False      # by totals: every mailbox by Message-ID outran the pipeline's watchdog (8 Dec 2026)
        elif full_mail_check(st):
            return record_deliveries(st, db, users)
        checked = compare_mail_counts(AuthManager(st), db, st, progress=log, source_users=users or (),
                                      repair_max=int(os.getenv("MAIL_GAP_REPAIR_MAX", "25")), by_id=by_id)
        log("DMS count completion (not 1:1): " + json.dumps(checked))
        return blocked + checked["blocked"]
    finally:
        db.close()


def wait_then_tally(minutes: int, timeout: int, headful: bool, tally: bool = True,
                    users: list[str] | None = None, pressed_delta: bool = False) -> int:
    """Read the import's status until Google says it has stopped running, then
    tally both tenants (tally.py, every user) so the result is counted without
    anyone asking. Each read also refreshes the cached metrics the UI shows.
    Gives up, without tallying, at the deadline. `users` limits the reconcile to the
    import's own users (None: every user in the ledger)."""
    import subprocess

    deadline = time.time() + minutes * 60
    # A delta this process pressed itself is this run's import even when it ends before the first reading: with fewer
    # users touched than mapped, a quick one was refused as "another import's result" (lesson 168).
    ran = pressed_delta         # this watch saw the import running: its "complete" is this import's own
    quick = pressed_delta and DELTA_FIRST_LOOK_SEC < DONE_POLL_SEC
    unread = 0
    while time.time() < deadline:
        early, quick = quick, False
        time.sleep(min(DELTA_FIRST_LOOK_SEC if early else DONE_POLL_SEC, max(deadline - time.time(), 0)))
        got = status(timeout, headful)
        state = got.get("status", "unknown")
        log(f"import status: {state} {got.get('metrics') or ''}")
        ran = ran or state == "In progress"
        # Asked again for three days, a sign-in Google stopped held the account's place, so no catch-up could start and
        # nothing said so (lesson 215).
        unread = unread + 1 if got.get("ok") is False else 0
        if unread == 4:
            log(f"gave up: the console could not be read {unread} times in a row ({got.get('detail')})")
            return 1
        # The quick look can only pass: the console may still show the import before this one, so what is short is
        # looked for again, and nothing is copied for it (Google would bring it too, and it would be there twice).
        if early and state == "Stopped":
            continue
        if state in ("complete", "Stopped"):
            if not tally and state != "complete":
                return 1
            if state == "complete":
                from config import Settings
                from auth import AuthManager
                from db import MigrationDB
                st = Settings()
                db = MigrationDB(st.db_path)
                try:
                    # Google's "complete" is about the import it holds, not the one we asked for: a stale
                    # 1-user import read "complete" for 45 users (8 Nov 2026). Accept it only when the
                    # import's user count is the number we expected -- unless this watch saw it running: a delta's
                    # "Users processed" is whoever it touched (38-41 of 41 on a. -> b., 20 Nov 2026), and the
                    # reconciliation below checks every user's mail either way.
                    expected = len(users) if users else sum(1 for r in db.all_identities() if r["entity_type"] == "user")
                    seen = (got.get("metrics") or {}).get("Users processed")
                    if not ran and seen is not None and expected and seen != expected:
                        log(f"NOT ACCEPTED: the console reports complete for {seen} user(s), but this run is for "
                            f"{expected} -- it is another import's result, so nothing is recorded as delivered")
                        return 2
                    from mail_completion import compare_mail_counts, full_mail_check
                    # A pilot (named users) is small enough to record every email it moved; a count
                    # records nothing, and the ledger kept reading "owed" after ward7's 118 arrived.
                    # ...but only when the ledger OWES them mail (split mode). A pure-DMS arm never went through the
                    # engine, so nothing is owed: recording finds 0 rows and called a complete import "incomplete"
                    # (the speed matrix's DMS arm, 8 Nov 2026) -- it is judged by counts.
                    if not full_mail_check(st) and not (users and owes_mail(db, users)):
                        checked = compare_mail_counts(AuthManager(st), db, st, progress=log,
                                                      source_users=users or (),
                                                      # A handful of messages the import lost are copied by the engine; more
                                                      # than this is the DMS's to redo, never the engine's (0 = report only).
                                                      repair_max=0 if early else int(os.getenv("MAIL_GAP_REPAIR_MAX", "25")))
                        log("DMS count completion (not 1:1): " + json.dumps(checked))
                        if checked["blocked"] and early:
                            continue
                        return 2 if checked["blocked"] else 0
                    if record_deliveries(st, db, users):
                        if early:
                            continue
                        return 2
                finally:
                    db.close()
            if not tally:      # the caller judges the result itself (ab_transfer's own 1:1 check), on a reconciled ledger
                return 0
            log("the import has finished -- tallying both tenants" if state == "complete" else
                "the import was STOPPED before it finished -- tallying what did arrive")
            rc = subprocess.call([sys.executable, "tally.py"], cwd=os.path.dirname(os.path.abspath(__file__)))
            return rc or (0 if state == "complete" else 1)      # stopped is never a success (lesson 168)
    log(f"gave up after {minutes} minutes; the import had not finished")
    return 1


def main(argv: list[str] | None = None) -> int:
    """One console, one import at a time, across processes: a second run arriving mid-import saw
    "In progress", called it started, and would report someone else's import as its own."""
    if "--apply" not in (argv if argv is not None else sys.argv[1:]):
        return _main(argv)
    import fcntl
    lock = open(os.getenv("DMS_LOCK_FILE", "/tmp/bitport-dms.lock"), "w")
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another import is driving the console; waiting for it to finish")
            fcntl.flock(lock, fcntl.LOCK_EX)
        return _main(argv)
    finally:
        lock.close()


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--source-domain", default=os.getenv("SOURCE_DOMAIN", ""))
    ap.add_argument("--target-admin", default=os.getenv("TARGET_ADMIN", ""))
    ap.add_argument("--source-admin", default=os.getenv("SOURCE_ADMIN", ""),
                    help="the SOURCE super admin whose organisation the mail "
                         "is coming from -- this is what Step 1 asks for")
    ap.add_argument("--watch", type=int, default=0, metavar="MINUTES",
                    help="keep checking until the source admin approves the "
                         "connection, then finish the setup unattended")
    ap.add_argument("--until-done", type=int, default=0, metavar="MINUTES",
                    help="once the import is running, wait for Google to finish "
                         "it, then tally both tenants")
    ap.add_argument("--watch-interval", type=int, default=300,
                    help="seconds between checks (default 300)")
    ap.add_argument("--identities", default="",
                    help="identities.csv; rewritten into Google's two-column "
                         "import map for Step 2")
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--headful", action="store_true")
    ap.add_argument("--apply", action="store_true",
                    help="actually drive the flow (default: stop at the "
                         "setup control without moving mail)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--fresh-import", action="store_true",
                    help="exit and DELETE a finished import first, so this map starts a new one "
                         "(only for new, empty target accounts -- otherwise a delta import continues)")
    ap.add_argument("--reconcile-only", action="store_true",
                    help="no browser: record which emails owed to the DMS are now on the target, for the "
                         "--identities users (reads both mailboxes; writes only this ledger)")
    ap.add_argument("--no-tally", action="store_true",
                    help="with --until-done: stop when Google reports the import complete, after the "
                         "delivery reconcile (the ledger must know which emails the import "
                         "moved) but without the whole-tenant tally")
    ap.add_argument("--status", action="store_true",
                    help="read the import's live counters and cache them, "
                         "then exit (does not touch the import)")
    args = ap.parse_args(argv)
    if args.reconcile_only:
        users = identity_sources(args.identities)
        if not users:
            log("--reconcile-only needs --identities naming the users")
            return 2
        from config import Settings
        from db import MigrationDB
        st = Settings()
        db = MigrationDB(st.db_path)
        try:
            return 2 if record_deliveries(st, db, users) else 0
        finally:
            db.close()

    if args.status:
        out = status(args.timeout, args.headful)
        if args.json:
            print(json.dumps(out))
        else:
            print(f"status: {out.get('status')}")
            for k, v in (out.get("metrics") or {}).items():
                print(f"  {k}: {v}")
            if not out["ok"]:
                print("  (could not read: " + out.get("detail", "") + ")")
        return 0 if out["ok"] else 1

    identities = args.identities or ledger_identities()
    target_domain = os.getenv("TARGET_DOMAIN", "")
    if identities and target_domain:
        off = rows_off_domain(identities, target_domain)
        if off:
            print(f"REFUSED: {off} row(s) in {identities} map to addresses not on "
                  f"{target_domain} -- that file describes another tenant pair. "
                  "Nothing was sent to Google.")
            return 2

    def _run():
        return start(args.source_domain, args.source_admin or args.target_admin,
                     args.timeout, args.headful, dry_run=not args.apply,
                     identities=identities, fresh=args.fresh_import)

    out = _run()
    # "Start import" still disabled after steps 1-3 is step 1 waiting too: the console lets steps 2-3
    # proceed before the source admin has approved, and only the last button says so (9 Nov 2026: the
    # connection was requested, never approved, and the run gave up at step 4).
    # Not when it started: "step4-start" is also where a started import stands, so every delta looked for an approval
    # email, signed in again and, once a small one had ended, pressed "Run delta import" a second time; the numbers
    # shown were that empty second import's ("Emails imported: 0", infinexcreation.com, 26-30 Dec 2026, lesson 215).
    if args.apply and not out.get("started") and out.get("step") in ("step1-pending", "step4-start"):
        # The one step that was a person's: approve as the source admin, then
        # look again at once rather than a watch interval later.
        for d in approve_as_source(args.timeout, args.headful):
            log(f"approval: {d}")
        out = _run()
    if args.apply and out.get("step") == "stale-map":
        # The console still holds an earlier import's map. That is only a problem if mail is still owed: when
        # every mailbox is already there, the import has nothing to do and this job is done, not failed
        # (a. -> b., 7 Dec 2026: an hourly retry opened a crash incident each time over a finished import).
        gone = delivery_blocked(identity_sources(identities))
        if not gone:
            log("the console holds an earlier import's map, but every mailbox is already delivered -- nothing to import")
            if args.until_done and not args.no_tally:
                import subprocess
                return subprocess.call([sys.executable, "tally.py"], cwd=os.path.dirname(os.path.abspath(__file__)))
            return 0
        log(f"the console holds an earlier import's map and {gone} mailbox(es) are still short -- a person starts a fresh import")
    if args.watch and out.get("step") == "step1-pending":
        # The approval happens in the other tenant's mailbox, so the only
        # thing this side can do is keep asking. Each pass re-signs in,
        # which is slow but keeps every attempt independent -- a session
        # that quietly expired was how the earlier driver "succeeded"
        # against a login page.
        deadline = time.time() + args.watch * 60
        while time.time() < deadline:
            left = int(deadline - time.time())
            log(f"waiting for the source admin to approve; {left // 60}m left")
            time.sleep(min(args.watch_interval, max(left, 1)))
            out = _run()
            if out.get("step") != "step1-pending":
                log("the request was approved -- continuing the setup")
                break
        else:
            log(f"gave up after {args.watch} minutes still pending")
    if args.json:
        print(json.dumps(out))
    else:
        for d in out.get("did", []):
            print(f"  did: {d}")
        print(f"{'OK ' if out['ok'] else 'STOPPED'} at {out['step']}: "
              f"{out['detail']}")
        if not out["ok"]:
            print(out["manual"])
    if args.until_done and out.get("started"):
        return wait_then_tally(args.until_done, args.timeout, args.headful, tally=not args.no_tally,
                               users=identity_sources(args.identities), pressed_delta=bool(out.get("delta")))
    if args.apply and args.until_done:
        # Asked to see it through and nothing started: not a success. Exiting 0 here made the A/B
        # record an arm's mail import "done" when Start import had stayed disabled.
        log(f"the import did not start ({out.get('step')}: {out.get('detail')})")
        return 3
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
