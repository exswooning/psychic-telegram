#!/usr/bin/env python3
"""Automate the one DWD step Google gives no API for.

Google offers no API to grant domain-wide delegation -- a super admin must
click it through in a browser. This drives that browser. The login itself is
deliberately *not* automated: the operator signs in by hand (password, 2FA,
SSO, captcha -- none of which are reliably scriptable), and this tool takes
over once the Admin console is loaded, walks to the Domain Wide Delegation
page, clicks Add new, fills the client ID and the OAuth scopes, hits
Authorize, then verifies the entry landed.

Design notes
------------
* Runs wherever the operator has a display: the webui runs headless on a VPS,
  so this is invoked from the webui's "Automate" button but executes on the
  operator's machine (the button prints the exact command to run there).
* Every selector is a best-effort against the current Admin console DOM. The
  console changes without notice, so each step reports clearly, keeps the
  browser open on failure, and prints the manual path so the human can finish
  by hand instead of being blocked.
* Multi-party approval (a second super admin must sign off) is detected and
  reported, not treated as failure.

Usage
-----
    python3 dwd_helper.py --tenant source            # reads keys/ + env
    python3 dwd_helper.py --client-id 114... --scopes "a,b,c"   # explicit
    python3 dwd_helper.py --tenant source --headful --timeout 900
"""
from __future__ import annotations

import logging

import argparse
import atexit
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from datetime import datetime, timezone
from typing import Callable

import signin_challenge

# Per setup process; full_setup publishes these in its progress and final result.
BILLING_NOTICES: list[dict] = []
BILLING_NOTICE_REPORTER: Callable[[dict], None] | None = None


class AdminConsoleBlocked(RuntimeError):
    """A signed-in administrator must review a Google billing notice."""

    def __init__(self):
        super().__init__(
            "Google signed the administrator in, then redirected to a billing "
            "or subscription notice before opening delegation. Open Google Admin "
            "as this tenant's administrator and review the notice, then retry "
            "setup. Bitport has not accepted terms or changed billing.")

    def as_dict(self) -> dict:
        return {"kind": "admin_billing_notice",
                "title": "Review Google's subscription notice",
                "detail": str(self), "url": "https://admin.google.com/"}


def _billing_interstitial(url: str) -> bool:
    """Only Google's Admin billing interstitial, not ordinary billing pages."""
    parsed = urlsplit(url)
    return (parsed.scheme == "https" and parsed.hostname == "admin.google.com"
            and re.match(r"^/(?:u/\d+/)?ac/billing/interstitial(?:/|$)",
                         parsed.path) is not None)


def _billing_notice(text: str) -> dict:
    """Report Google's own countdown; do not infer days from the local clock."""
    days = re.search(r"\b(\d{1,3})\s+days?\s+(?:from now|left|remaining)\b", text, re.I)
    date = re.search(r"suspension of your service on\s+([^\n(]+)", text, re.I)
    remaining = int(days.group(1)) if days else None
    suspension = date.group(1).strip().rstrip('.,')[:80] if date else None
    message = (f"Google reports {remaining} day(s) before service suspension."
               if remaining is not None else
               "Google is showing a payment reminder; it did not report a days-left count.")
    if suspension:
        message += f" Suspension date shown by Google: {suspension}."
    return {"kind": "billing_grace", "daysRemaining": remaining,
            "suspensionDate": suspension, "message": message,
            "observedAt": datetime.now(timezone.utc).isoformat(), "continued": False}


def _publish_billing_notice(notice: dict) -> None:
    if BILLING_NOTICES:
        BILLING_NOTICES[-1] = dict(notice)
    else:
        BILLING_NOTICES.append(dict(notice))
    log("  [BILLING NOTICE] " + notice["message"])
    if BILLING_NOTICE_REPORTER:
        try:
            BILLING_NOTICE_REPORTER(dict(notice))
        except Exception:  # noqa: BLE001 - reporting cannot change the console action
            logging.getLogger(__name__).debug("billing notice reporter failed", exc_info=True)


def _check_console_blocker(browser, attempted: set[str], destination: str) -> bool:
    """Dismiss only an explicitly postponable grace reminder, once per URL.

    Payment, upgrade, agreement and generic Next/Continue controls are never
    clicked. Unknown or repeated interstitials keep the operator handoff.
    """
    for context in browser.contexts:
        for page in context.pages:
            if _billing_interstitial(page.url):
                current = page.url.split('?', 1)[0]
                try:
                    text = page.inner_text("body", timeout=5000)[:12000]
                except Exception:  # noqa: BLE001 - unknown page is a blocker
                    text = ""
                notice = _billing_notice(text)
                _publish_billing_notice(notice)
                grace = "/interstitial/gracesubscription/" in current or (
                    os.getenv("BILLING_DISMISS_OK") == "1" and "/interstitial/graceoffer" in current)
                reminder = bool(re.search(r"couldn[’']t process your last payment", text, re.I))
                # A suspension countdown ("N days before service suspension") offers Dismiss. Clicked only when the
                # operator said so for this run (BILLING_DISMISS_OK=1; dharan.gov.np, 23 Nov 2026: "click dismiss").
                dismiss_ok = os.getenv("BILLING_DISMISS_OK") == "1"
                reminder = reminder or (dismiss_ok and bool(notice.get("daysRemaining") is not None or
                                                           re.search(r"suspen", text, re.I)))
                if grace and reminder and current not in attempted:
                    attempted.add(current)
                    # These labels explicitly postpone the notice; Next may
                    # instead confirm payment or an agreement on another page.
                    labels = re.compile(r"^(?:DO THIS LATER|REMIND ME LATER|NOT NOW" + ("|DISMISS" if dismiss_ok else "")
                                        + r")$", re.I)
                    for role in ("button", "link"):
                        candidates = page.get_by_role(role, name=labels)
                        if candidates.count() != 1 or not candidates.is_visible() or not candidates.is_enabled():
                            continue
                        try:
                            candidates.click(timeout=5000)
                            redirected = False
                            for _ in range(32):
                                page.wait_for_timeout(250)
                                # Some Admin Console versions dismiss the overlay
                                # without changing its URL. Resume the original
                                # requested page only after the reminder vanishes.
                                if _billing_interstitial(page.url) and not redirected:
                                    current_text = page.inner_text("body", timeout=2000)
                                    if not re.search(r"couldn[’']t process your last payment", current_text, re.I):
                                        redirected = True
                                        page.goto(destination, wait_until="domcontentloaded", timeout=30000)
                                if not _billing_interstitial(page.url):
                                    notice["continued"] = True
                                    _publish_billing_notice(notice)
                                    log("  billing reminder postponed; continuing the requested setup")
                                    return True
                        except Exception:  # noqa: BLE001 - require the operator on uncertainty
                            logging.getLogger(__name__).debug("billing reminder did not clear", exc_info=True)
                        break
                try:
                    seen = [b.inner_text(timeout=1000).strip() for b in page.get_by_role("button").all()[:12]]
                    log(f"  billing page {current} buttons: {seen}")
                except Exception:  # noqa: BLE001 - diagnostics only
                    pass
                log("  [ACTION REQUIRED] " + str(AdminConsoleBlocked()))
                browser.close()
                raise AdminConsoleBlocked()
    return False


def recorded_console_blocker(lines: list[str]) -> dict | None:
    """Explain older stopped attempts using their actual last recorded page."""
    last_tabs = next((line for line in reversed(lines) if "[dwd]   tabs: " in line), "")
    urls = re.findall(r"https://[^\s|]+", last_tabs)
    if any(_billing_interstitial(url) for url in urls):
        return AdminConsoleBlocked().as_dict()
    return None


def log(msg: str) -> None:
    # stderr, not stdout: full_setup.py --json prints its one and only
    # structured result to stdout, and a caller capturing that stream (see
    # api_server.py's full_setup_start, which redirects stdout to a
    # `.partial` file it later json.load()s) would otherwise get these
    # progress lines interleaved with the JSON, making the whole file
    # unparseable the moment this ever logs anything -- which is every
    # non-dry-run call.
    print(f"[dwd] {msg}", file=sys.stderr, flush=True)


def _load_payload(tenant: str) -> dict:
    """Mirror webui.dwd_payload() far enough to get one tenant's line.

    The client ID lives in the service-account key file; the scope line is the
    union `source_scopes`/`target_scopes` wants *today*. The webui also offers
    a "paste once" full-union line -- point this tool at a JSON payload file
    (--payload) to reuse exactly what the panel shows, or let it derive here.
    """
    from config import Settings, source_scopes, target_scopes
    from webui import dwd_payload  # noqa: PLC0415 - same repo, small dep

    data = dwd_payload()
    for t in data.get("tenants", []):
        if t.get("side") == tenant:
            return {
                "client_id": t.get("client_id", ""),
                "scopes": t.get("scopes", ""),
            }
    st = Settings()
    key = st.source_sa_key if tenant == "source" else st.target_sa_key
    client_id = ""
    try:
        with open(key, encoding="utf-8") as fh:
            client_id = json.load(fh).get("client_id", "")
    except Exception:  # noqa: BLE001 - absent key is an early, normal state
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
    scopes = (source_scopes(st) if tenant == "source"
              else target_scopes(st))
    return {"client_id": client_id, "scopes": ",".join(scopes)}


def _every_known_scope() -> set[str]:
    """Every OAuth scope this codebase names anywhere -- the seeder's write scopes,
    the server-side Drive scope, every optional pass -- so the live set is probed in
    full before an Overwrite. A scope left out of the probe is a scope the Overwrite
    silently revokes: live, the probe covered only today's default toggles, which
    would have dropped `drive` (server-side) and the seeder's write scopes.
    ponytail: a regex over the source; a scope assembled from parts would be missed."""
    import re
    here = Path(__file__).resolve().parent
    pat = re.compile(r"https://(?:www\.googleapis\.com/auth/[a-z0-9._]+|mail\.google\.com/)")
    found: set[str] = set()
    for path in list(here.glob("*.py")) + list((here / "data-generator").glob("*.py")):
        found |= set(pat.findall(path.read_text(encoding="utf-8", errors="ignore")))
    return {s.rstrip(".") for s in found}


def _merge_with_live(st, tenant: str, scopes: str) -> tuple[list[str], list[str], set[str]]:
    """(the merged line, what it adds, what is live now) -- live found the only way
    there is, a token per scope, over every scope the code knows plus the request."""
    import verify_scopes

    want = [s.strip() for s in scopes.split(",") if s.strip()]
    probe = sorted(set(want) | _every_known_scope()
                   | set(verify_scopes.required_scopes(st, tenant)))
    rows = verify_scopes.verify(st, tenant, probe)
    if verify_scopes.unanswered(rows):      # an unread scope is one the Overwrite would revoke (lesson 220)
        raise RuntimeError(verify_scopes.unanswered(rows))
    live = {r["scope"] for r in rows if r["ok"]}
    merged = sorted(set(want) | live)
    return merged, sorted(set(merged) - live), live


def _sign_in_as_source_admin(st) -> None:
    """The source tenant's console is signed in with the SOURCE admin's login
    (DWD_EMAIL_SOURCE / DWD_PASSWORD_SOURCE), as dms_migrate does -- never the
    target admin's -- and only when that admin is on this account's own source
    domain, so one tenant's login is never typed into another tenant's console."""
    email = (os.getenv("DWD_EMAIL_SOURCE") or "").strip()
    domain = (st.source_domain or "").lower()
    if email and domain and email.lower().endswith("@" + domain):
        os.environ["DWD_EMAIL"] = email
        os.environ["DWD_PASSWORD"] = os.getenv("DWD_PASSWORD_SOURCE", "")
    else:
        os.environ.pop("DWD_EMAIL", None)        # sign in by hand, or not at all
        os.environ.pop("DWD_PASSWORD", None)


_RUN_STAMP = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def dump_path(name: str) -> str:
    """Where a failure's screenshot or page goes: logs/dwd/ beside the code, stamped per run (lessons 6 and 7: dumps
    in /tmp were erased by a reboot before anyone read them). DWD_DUMP_DIR moves it."""
    d = os.getenv("DWD_DUMP_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "dwd")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"{_RUN_STAMP}-{name}")


def _dump_dialog(page, dialog, tag: str) -> None:
    """The dialog as it is -- screenshot and HTML under logs/dwd/ -- so a failed
    console step leaves evidence instead of a guess. Never raises."""
    try:
        page.screenshot(path=dump_path(f"{tag}.png"))
        with open(dump_path(f"{tag}.html"), "w", encoding="utf-8") as fh:
            fh.write(dialog.first.evaluate("e => e.outerHTML"))
        log(f"  saved {dump_path(tag)}.png and .html")
    except Exception:      # noqa: BLE001 - diagnostics only
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)


def _authorize_settled(text: str) -> bool:
    """Has the Add-new dialog finished saving? It has an answer once it names the duplicate, or once
    nothing in it says it is still working."""
    t = text.lower()
    return "already exists" in t or "progress indicator" not in t


def _settle_authorize(page, dialog, timeout_ms: int = 30000) -> None:
    waited = 0
    while waited < timeout_ms and _dialog_open(dialog):
        try:
            if _authorize_settled(dialog.inner_text()):
                return
        except Exception:      # noqa: BLE001 - the dialog closing under us is the success path
            return
        page.wait_for_timeout(1000)
        waited += 1000


def _tick_overwrite(dialog, label) -> bool:
    """Tick "Overwrite existing client ID" and PROVE it is ticked. A click on the
    label text did not toggle it live, and Authorize then reads as an inline
    error. The control itself first (a checkbox role or input), then the label;
    each attempt is judged by the checked state, never by "the click did not raise"."""
    import re as _re
    tries = [dialog.get_by_role("checkbox", name=_re.compile("overwrite", _re.I)),
             dialog.get_by_role("checkbox"),
             dialog.locator('input[type="checkbox"]'),
             dialog.get_by_label(_re.compile("overwrite existing client id", _re.I))]
    for loc in tries:
        try:
            if loc.count() == 0:
                continue
            box = loc.first
            for act in (lambda: box.check(force=True, timeout=5000),
                        lambda: box.click(force=True, timeout=5000)):
                try:
                    act()
                except Exception:      # noqa: BLE001 - try the next way
                    logging.getLogger(__name__).debug("ignored an error", exc_info=True)
                try:
                    if box.is_checked():
                        return True
                except Exception:      # noqa: BLE001 - not a checkable element
                    break
        except Exception:      # noqa: BLE001
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            continue
    try:
        label.click(timeout=5000)
        return "check the 'overwrite existing client id' box" not in (
            dialog.inner_text() or "").lower()
    except Exception:      # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return False


# run()'s exit code when Authorize was accepted but the console still lists a different
# number of scopes than were submitted: nothing changed, and setup must say so.
SCOPES_NOT_SAVED = 6


def _overwrite_ticked(dialog) -> bool:
    """Is the "Overwrite existing client ID" box ticked right now?"""
    try:
        boxes = dialog.get_by_role("checkbox")
        return boxes.count() > 0 and boxes.first.is_checked()
    except Exception:      # noqa: BLE001 - unknown reads as not ticked
        return False


def _row_scope_count(row_text: str) -> int | None:
    """How many scopes a delegation-table row lists: the scopes it shows plus its
    "+N More". None when the row reads neither."""
    import re
    # A shown scope is either whole ("https://...") or truncated (".../auth/...").
    shown = len(re.findall(r"https://|\.\.\./", row_text))
    more = re.search(r"\+(\d+)\s*More", row_text)
    if not shown and not more:
        return None
    return shown + (int(more.group(1)) if more else 0)


def _dialog_open(dialog) -> bool:
    """Is the Add/Authorize dialog still up?

    Success closes it and returns to the delegation list; an inline error
    leaves it open. Checking for the Authorize button rather than the dialog
    node itself, because the console keeps a detached dialog element around
    after closing.
    """
    try:
        return (dialog.count() > 0
                and dialog.get_by_role("button", name=AUTHORIZE).count() > 0)
    except Exception:      # noqa: BLE001 - a detached node counts as closed
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return False


_XVFB = None


def _display_live(num: int) -> bool:
    """Can an X client actually talk to :num right now?

    A socket file is not a running server -- it appears first. `xdpyinfo`
    is the cheapest real handshake; where it is absent, fall back to
    trusting the socket rather than refusing to run at all.
    """
    import shutil
    if not shutil.which("xdpyinfo"):
        return True
    try:
        return subprocess.run(
            ["xdpyinfo", "-display", f":{num}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5).returncode == 0
    except Exception:      # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return False


def _ensure_display() -> str:
    """Guarantee a usable X display, starting one if the host has none.

    Why this is not optional
    ------------------------
    The sign-in has to be headful: Google rejects headless Chrome outright,
    so `headless=False` is load-bearing (see run()'s docstring). A headed
    browser needs an X server, and a VPS has none by default -- Playwright
    fails with "Looks like you launched a headed browser without having a
    XServer running."

    That failure reached the operator as "likely needs a human for
    2FA/captcha", which is wrong in the most expensive direction: it sends
    them to watch a sign-in that never started, on a tenant whose
    delegation was already complete. Confirmed live on this project's own
    VPS -- Xvfb was installed, DISPLAY was simply never set for the service.

    So: if there is no DISPLAY and Xvfb is available, start one. This is the
    documented deployment for this tool ("runs on the Xvfb+Chrome virtual
    display already set up") -- it just never actually set it up itself.
    Returns the DISPLAY value in use, or "" if none could be arranged.
    """
    global _XVFB

    if os.environ.get("DISPLAY"):
        return os.environ["DISPLAY"]
    if not sys.platform.startswith("linux"):
        # macOS and Windows have a real window server; there is nothing to
        # start and nothing to diagnose.
        return ""
    import shutil
    if not shutil.which("Xvfb"):
        return ""

    # :99 by convention, but step past anything already listening so two
    # concurrent jobs cannot land on the same display and fight over it.
    for num in range(99, 110):
        if os.path.exists(f"/tmp/.X11-unix/X{num}"):
            continue
        try:
            proc = subprocess.Popen(
                ["Xvfb", f":{num}", "-screen", "0", "1280x1024x24", "-nolisten",
                 "tcp"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True)
        except Exception:      # noqa: BLE001 - fall through to the message
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            return ""
        # Wait for the display to actually ACCEPT CONNECTIONS, not merely
        # for its socket file to appear.
        #
        # Confirmed live: this logged "started a virtual display on :100"
        # and Chrome then failed with Playwright's own "Looks like you
        # launched a headed browser without having a XServer running" --
        # because the socket exists a moment before the server is serving,
        # and the file check raced it. Which then surfaced, three layers
        # up, as "the Admin Console DOM shifted underneath it": a browser
        # that never started, reported as a selector problem.
        ready = False
        for _ in range(100):
            if proc.poll() is not None:
                break
            if os.path.exists(f"/tmp/.X11-unix/X{num}") and _display_live(num):
                ready = True
                break
            time.sleep(0.1)
        if not ready:
            try:
                proc.terminate()
            except Exception:      # noqa: BLE001
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            continue
        _XVFB = proc
        os.environ["DISPLAY"] = f":{num}"
        atexit.register(_stop_display)
        log(f"started a virtual display on :{num} (Xvfb)")
        return os.environ["DISPLAY"]
    return ""


def _stop_display() -> None:
    global _XVFB
    if _XVFB is not None and _XVFB.poll() is None:
        try:
            _XVFB.terminate()
        except Exception:      # noqa: BLE001 - best effort at exit
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
    _XVFB = None


class NoBrowserAvailable(RuntimeError):
    """No browser on this host at all -- a setup problem, not a sign-in one.

    Distinguished from every other failure here because the fix is a
    one-line install on the host, and because the generic "needs a human
    for 2FA" message it used to be reported as sends the operator to watch
    a browser that cannot start.
    """


def _installed_browser_launch(p, headful: bool):
    """Launch a REAL installed browser, not Playwright's bundled Chromium.

    Google's sign-in rejects the bundled Chromium outright ("This browser or
    app may not be secure") because it carries an automation fingerprint and
    no real Google support. Chrome/Edge via Playwright channels, or Brave
    via executable_path, look like a normal user's browser and get past it.

    On a headless VPS this also needs a real (virtual) display -- headful
    is not optional, see run()'s docstring -- and, run as root (the normal
    account on a single-purpose VPS), Chrome/Chromium refuse to start at
    all without --no-sandbox: the Linux sandbox setuid helper assumes a
    non-root user and Chrome treats "root with no sandbox flag" as unsafe
    rather than silently downgrading. --no-sandbox is standard practice for
    exactly this kind of dedicated automation host, not a security
    regression for a browser session that only ever visits accounts.google.com.
    """
    import shutil

    # macOS draws windows natively: no X server to need (live: setup run from a Mac
    # refused here, "no X display and no Xvfb").
    if headful and sys.platform != "darwin" and not _ensure_display():
        raise NoBrowserAvailable(
            "this host has no X display and no Xvfb to start one, so a "
            "headed browser cannot run. The sign-in must be headed (Google "
            "rejects headless Chrome), so either install Xvfb "
            "(apt-get install -y xvfb) or use the Manual tab and paste the "
            "scope line into the Admin Console yourself.")

    root_args = ["--no-sandbox"] if hasattr(os, "geteuid") and os.geteuid() == 0 else []

    # Hand the browser our environment explicitly.
    #
    # _ensure_display() sets os.environ["DISPLAY"] in THIS process, but the
    # browser is spawned by Playwright's driver, which inherited its own
    # environment when sync_playwright() started -- before the display
    # existed. Chrome therefore came up with no DISPLAY at all and died with
    # "Missing X server or $DISPLAY", while this process was quite sure it
    # had just started one.
    #
    # This is also why a hand-written check of the same functions passed:
    # calling _ensure_display() before entering sync_playwright() gets the
    # variable into the driver by inheritance, which the real call path --
    # launch happens inside the context -- never does. Passing env= removes
    # the ordering dependency entirely.
    env = dict(os.environ)
    launch = None
    candidates = []
    chrome = (shutil.which("google-chrome")
              or "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    edge = "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"
    brave = "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"
    if os.path.exists(chrome):
        candidates.append(("chrome", p.chromium.launch(
            channel="chrome", headless=not headful, args=root_args, env=env)))
    if os.path.exists(edge):
        candidates.append(("edge", p.chromium.launch(
            channel="msedge", headless=not headful, args=root_args, env=env)))
    if os.path.exists(brave):
        candidates.append(("brave", p.chromium.launch(
            executable_path=brave, headless=not headful, args=root_args, env=env)))
    if candidates:
        launch = candidates[0]
        log(f"using installed browser: {launch[0]}")
        return launch[1]
    # Nothing installed. The bundled Chromium is a poor last resort (Google
    # often rejects it as "not secure"), but it is only a resort at all if
    # it actually exists on disk -- `pip install playwright` ships the
    # client library, NOT the browser binaries, which need a separate
    # `playwright install`. On a VPS where that step was missed, the launch
    # below fails with a Playwright error about a missing executable, and
    # every caller up the stack reported that as "likely needs a human for
    # 2FA/captcha". Confirmed live: a wizard run reported exactly that for
    # both tenants of a pair whose delegation was, at that moment, complete
    # and working -- sending the operator to debug a sign-in that never
    # happened. Check first and name the real fix.
    try:
        exe = p.chromium.executable_path
    except Exception:      # noqa: BLE001 - older Playwright, let launch decide
        exe = ""
    if exe and not os.path.exists(exe):
        raise NoBrowserAvailable(
            "no browser available on this host: Chrome/Edge/Brave are not "
            f"installed and Playwright's bundled Chromium is missing ({exe}). "
            "Install one with:  python -m playwright install chromium  "
            "(and `playwright install-deps chromium` on a bare Linux host).")
    log("no real Chrome/Edge/Brave found; falling back to bundled Chromium "
        "(Google may reject the sign-in as 'not secure')")
    return p.chromium.launch(headless=not headful, args=root_args, env=env)


DWD_URL = "https://admin.google.com/ac/owl/domainwidedelegation"
# The Admin console speaks the admin's language: "Authorise" in British English.
# Live on mdharan.com: the US spelling found no button and the grant timed out,
# where dharan.gov.np's US-English console took the same click.
AUTHORIZE = re.compile(r"authori[sz]e", re.I)


NETWORK_ERRORS = ("ERR_NAME_NOT_RESOLVED", "ERR_INTERNET_DISCONNECTED", "ERR_NETWORK_CHANGED",
                  "ERR_CONNECTION_RESET", "ERR_CONNECTION_REFUSED", "ERR_CONNECTION_CLOSED",
                  "ERR_CONNECTION_TIMED_OUT", "ERR_ADDRESS_UNREACHABLE")
NETWORK_BACKOFF = (5, 15, 30, 60, 120)      # seconds: rides out a Wi-Fi drop of about four minutes


def retry_navigation(page, sleep=None):
    """Make every page.goto on this page survive a network drop.

    13 Nov 2026 (account 3): one net::ERR_NAME_NOT_RESOLVED while the box's Wi-Fi re-associated ended
    the DMS import job 1.6 s after it started, and nothing started it again. A navigation that fails
    for the network is tried again after a growing wait; any other failure is raised as before."""
    sleep = sleep or time.sleep
    real = page.goto

    def goto(url, **kw):
        for wait in (*NETWORK_BACKOFF, None):
            try:
                return real(url, **kw)
            except Exception as exc:      # noqa: BLE001 - re-raised unless it is the network
                if wait is None or not any(e in str(exc) for e in NETWORK_ERRORS):
                    raise
                log(f"network error opening {str(url).split('?')[0]}; trying again in {wait}s")
                sleep(wait)
    page.goto = goto
    return page


def _open_dwd_console(p, headful: bool, timeout: int, url: str = DWD_URL,
                      ready_prefix: str = "https://admin.google.com/ac/owl/",
                      ready_text: str = "Add new"):
    """Launch a browser, sign in (best-effort auto-fill, human fallback),
    and land on an Admin console page with its onboarding banner dismissed.

    `url`/`ready_prefix` are parameters so a second console tool can reuse
    this sign-in rather than copy two hundred lines of Google login
    handling -- see dms_migrate.py, which lands on the Data Migration page.
    Both default to Domain-Wide Delegation, so every existing caller is
    unchanged.

    Shared by run() (add/edit a grant) and revoke() (remove one) -- both
    need nothing else before they diverge into their own console actions.
    Returns (browser, page) on success. On a sign-in timeout, saves
    diagnostics, closes the browser itself, and returns None -- the
    caller only needs to turn that into its own return code.
    """
    browser = _installed_browser_launch(p, headful)
    page = retry_navigation(browser.new_page())
    # A single redirect must not consume the entire sign-in deadline.
    nav = min(max(timeout * 1000, 1000), 30000)
    page.goto(url, wait_until="domcontentloaded", timeout=nav)

    log("SIGN IN BY HAND now (password, 2FA, SSO...). "
        f"I will wait up to {timeout}s for the console to load.")
    log("IMPORTANT: sign in INSIDE the browser window this tool just "
        "opened (it is a separate Chromium with its own session). "
        "Logging into admin.google.com in a normal browser tab does "
        "NOT count -- this tool can only see its own window.")
    deadline = time.time() + timeout
    last_state = ""
    last_title = ""
    challenge = signin_challenge.Watcher(log)
    # Optional unattended sign-in.
    #
    # Credentials come from the environment, never from argv: a command
    # line is readable by any process on the box via `ps`, and this one
    # would carry a super-admin password.
    #
    # Best-effort by design. Google actively fingerprints automation and
    # will often answer with "This browser or app may not be secure", a
    # captcha, or a 2FA prompt -- none of which are scriptable. When that
    # happens the loop below simply keeps waiting for a human, which is
    # the same behaviour as before, so this can only ever save time and
    # never blocks the manual path.
    auto_email = os.getenv("DWD_EMAIL", "").strip()
    auto_pw = os.getenv("DWD_PASSWORD", "")
    typed_email = typed_pw = False
    billing_attempted: set[str] = set()

    # Google's email box is `type="text"` with id=identifierId -- NOT
    # type="email". Selecting on the obvious `input[type="email"]`
    # matches zero elements, so the fill silently never happened and the
    # tool sat waiting for a human at a page it could have filled in.
    # The password box IS type="password", but a hidden one is also
    # present on the identifier page, hence the is_visible() guard.
    EMAIL_SEL = '#identifierId, input[name="identifier"], input[type="email"]'
    PW_SEL = 'input[type="password"][name="Passwd"], input[type="password"]'

    def _fill_visible(pg, selector: str, value: str) -> bool:
        loc = pg.locator(selector)
        for i in range(min(loc.count(), 4)):
            box = loc.nth(i)
            try:
                if not box.is_visible() or not box.is_enabled():
                    continue
                box.click()
                # type() rather than fill(): the sign-in form listens for
                # real key events to enable Next, and a programmatic
                # value set can leave the button disabled.
                box.type(value, delay=50)
                pg.keyboard.press("Enter")
                return True
            except Exception:      # noqa: BLE001 - try the next match
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)
                continue
        return False

    while time.time() < deadline:
        if _check_console_blocker(browser, billing_attempted, url):
            continue
        if auto_email and auto_pw:
            for pg in browser.contexts[0].pages:
                try:
                    if not typed_email and _fill_visible(pg, EMAIL_SEL,
                                                         auto_email):
                        log("  auto: entered the admin email")
                        pg.wait_for_timeout(4000)
                        typed_email = True
                        continue
                    # Never logged and never echoed back.
                    if typed_email and not typed_pw and _fill_visible(
                            pg, PW_SEL, auto_pw):
                        log("  auto: entered the password")
                        pg.wait_for_timeout(5000)
                        typed_pw = True
                        continue
                except Exception:      # noqa: BLE001 - fall back to human
                    logging.getLogger(__name__).debug("ignored an error", exc_info=True)

        # Scan every open tab, not just the first: Google's sign-in often
        # opens the Admin console in a NEW tab and leaves the original
        # parked on accounts.google.com. The console tab is the signal.
        urls = []
        admin_page = None
        for pg in browser.contexts[0].pages:
            urls.append(pg.url)
            if pg.url.startswith("https://admin.google.com/"):
                admin_page = pg
                break
        state = " | ".join(
            f"{pg.url[:110]}" for pg in browser.contexts[0].pages)
        if state != last_state:
            log(f"  tabs: {state}")
            last_state = state
        for pg in browser.contexts[0].pages:
            t = pg.title().strip()
            if t and "Sign in" in t and t != last_title:
                log(f"  [title] {t[:80]}")
                last_title = t
        # A 2-Step prompt is rendered to an Xvfb display nobody is looking
        # at. Reading it into the transcript is what puts it on the screen.
        challenge.check(browser.contexts[0].pages)
        if challenge.should_hand_off():
            # The caller finishes this on the operator's own device instead.
            log("  handing this sign-in to the operator's own device")
            browser.close()
            return None
        if admin_page is not None:
            page = admin_page
            if _check_console_blocker(browser, billing_attempted, url):
                continue
            if not page.url.startswith(ready_prefix):
                page.goto(url,
                          wait_until="domcontentloaded", timeout=nav)
                page.wait_for_timeout(1500)
                if _check_console_blocker(browser, billing_attempted, url):
                    continue
            # ready_text, not a hardcoded "Add new": that string belongs to
            # the Domain-Wide Delegation page. A caller landing anywhere
            # else waited the full timeout ON THE CORRECT PAGE and then
            # reported failure -- confirmed against the Data Migration
            # console, which the sign-in reached successfully and this
            # check then declared unreachable.
            if page.locator(f"text={ready_text}").count() > 0:
                log("  detected: signed in and on the DWD page")
                break
        time.sleep(2)
    else:
        stuck = signin_challenge.Watcher(lambda _m: None).check(
            browser.contexts[0].pages)
        if stuck:
            log(f"timed out ON A 2-STEP PROMPT that was never answered: {stuck}")
        log(f"timed out waiting for {ready_text!r} on {page.url}. "
            "Re-run when signed in, "
            "or finish this by hand: "
            "Security > Access and data control > API controls > "
            "Manage Domain Wide Delegation")
        try:
            for i, pg in enumerate(browser.contexts[0].pages):
                shot = dump_path(f"timeout-{i}.png")
                pg.screenshot(path=shot)
                log(f"  saved screenshot of tab {i}: {shot}")
                try:
                    text = pg.inner_text("body")[:1200]
                except Exception:  # noqa: BLE001
                    text = ""
                with open(dump_path(f"timeout-{i}.txt"), "w",
                          encoding="utf-8") as fh:
                    fh.write(f"URL: {pg.url}\n\n{text}")
                log(f"  saved text of tab {i}: {dump_path(f'timeout-{i}.txt')}")
        except Exception:  # noqa: BLE001 - screenshots are diagnostic
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        browser.close()
        return None

    # An onboarding banner sits over the toolbar and swallows the first
    # click, which is why `Add new` timed out while reporting itself as
    # present and visible.
    for label in ("GOT IT", "Got it", "Dismiss"):
        btn = page.get_by_role("button", name=label)
        if btn.count() > 0 and btn.first.is_visible():
            btn.first.click()
            page.wait_for_timeout(800)
            log(f"  dismissed the '{label}' banner")
            break

    return browser, page


def revoke(client_id: str, timeout: int, headful: bool) -> int:
    """Remove a client ID's domain-wide delegation entry entirely.

    Confirmed live against the real Admin Console: each row in the API
    clients table already shows "View details / Edit / Delete" as plain
    text links, no menu to open first. Delete opens a confirmation
    dialog ("Delete {sa_email} -- This action will remove access to N
    scopes for {sa_email}") with CANCEL/DELETE buttons; nothing is
    removed until DELETE is clicked there.

    Scoped with `page.locator("tr", has_text=client_id)`, not a page-wide
    text search for "Delete" -- every row renders that same word, and an
    unscoped `.first` grabbed a DIFFERENT row's link the first time this
    was tried live (confirmed via the dialog naming the wrong service
    account before DELETE was ever clicked).

    Returns 0 on success -- including "already not there", since revoking
    a grant that is already gone has already reached the caller's goal,
    not failed to. 2 on sign-in timeout, 3 if the Delete flow did not
    complete as expected (console layout changed, or the confirmation
    dialog never appeared).
    """
    from playwright.sync_api import sync_playwright  # noqa: PLC0415

    log(f"revoking delegation for client {client_id}")
    log("opening the Admin console in a browser...")

    with sync_playwright() as p:
        opened = _open_dwd_console(p, headful, timeout)
        if opened is None:
            return 2
        browser, page = opened

        row = page.locator("tr", has_text=client_id)
        if row.count() == 0:
            log("client ID not found in the delegation list -- nothing to revoke")
            browser.close()
            return 0

        del_link = row.first.get_by_text("Delete", exact=True)
        if del_link.count() == 0:
            log("found the row but no Delete action on it -- console layout "
                "may have changed; remove it by hand")
            browser.close()
            return 3
        del_link.first.click()
        page.wait_for_timeout(1000)

        dialog = page.get_by_role("dialog")
        if dialog.count() == 0:
            log("clicked Delete but no confirmation dialog appeared -- "
                "check by hand before assuming this worked")
            browser.close()
            return 3
        # Confirmed live: the dialog names the service account, not the
        # client ID -- logged so whoever reads this can double check it
        # is the entry they meant, without needing the browser open.
        log(f"  confirming: {dialog.inner_text()[:200]!r}")
        confirm = dialog.get_by_role("button", name="DELETE", exact=True)
        if confirm.count() == 0:
            confirm = dialog.get_by_role("button", name="Delete", exact=False)
        confirm.first.click()
        page.wait_for_timeout(2000)

        # Confirmed live: the delete genuinely goes through immediately,
        # but the list on screen does not re-render itself to match --
        # checking the same DOM this click just fired at reported the row
        # as "still there" even though a reload moments later showed it
        # correctly gone. A reload here is what makes this check trust
        # the console's actual state instead of its stale in-memory list.
        # A plain reload() aborts when the console navigates itself after
        # the delete -- "net::ERR_ABORTED; maybe frame was detached?", seen
        # live. The exception then escaped revoke() entirely and the caller
        # reported FAIL for a delete that had already gone through: the
        # dangerous direction, because the operator is told a delegation
        # still exists when it does not, and goes looking for it by hand.
        #
        # goto() rather than reload(), because a detached frame is recovered
        # by navigating afresh and not by re-issuing the navigation that
        # detached it. Two attempts, then admit the verification failed
        # without claiming the delete did.
        verified = None
        for attempt in (1, 2):
            try:
                page.goto(DWD_URL, wait_until="domcontentloaded",
                          timeout=timeout * 1000)
                page.wait_for_timeout(1500)
                verified = page.locator("tr", has_text=client_id).count()
                break
            except Exception as exc:  # noqa: BLE001
                log(f"  could not re-read the list (attempt {attempt}): "
                    f"{str(exc).splitlines()[0][:110]}")
                page.wait_for_timeout(2000)
        browser.close()
        if verified is None:
            # Deliberately not 0 and not 3. The delete was clicked and
            # confirmed; only the re-read failed. Saying "revoked" would be
            # unverified, and saying "failed" would send someone hunting for
            # a row that is probably gone -- so say exactly that.
            log("Delete was confirmed, but the list could not be re-read to "
                "verify it. Re-run this to check: revoking an already-gone "
                "grant reports success and changes nothing.")
            return 4
        if verified:
            log("Delete was clicked but the row is still listed after a "
                "reload -- check the console by hand.")
            return 3
        log("VERIFIED: the row is gone.")
        return 0


def run(client_id: str, scopes: str, timeout: int, headful: bool,
        tenant: str | None = None, settings=None) -> int:
    """`tenant` is optional and only used to verify the result afterwards --
    the console work itself needs nothing but the client ID and scopes."""
    from playwright.sync_api import sync_playwright  # noqa: PLC0415

    log(f"targeting client {client_id}")
    log(f"scopes ({len([s for s in scopes.split(',') if s])}): {scopes}")
    log("opening the Admin console in a browser...")

    with sync_playwright() as p:
        opened = _open_dwd_console(p, headful, timeout)
        if opened is None:
            return 2
        browser, page = opened

        # Always Add new, with the client ID typed in -- never a row's Edit button.
        # Live, Edit opened the FIRST row's entry (`get_by_role("button",
        # name="Edit").first`) -- Google's Data Migration client, not ours -- and
        # its dialog has one input per scope, so the whole line went into one of
        # them: that client was given our 33 scopes and ours got nothing. Add new
        # is addressed by the ID we type; an already-delegated client completes
        # through "Overwrite existing client ID" with the full merged list.
        log("console loaded. opening Add new...")
        btn = page.get_by_role("button", name="Add new")
        if btn.count() == 0:
            btn = page.locator("text=Add new")
        btn.first.click()
        page.wait_for_timeout(1500)

        # The "Add new" dialog has two editable fields (Client ID, OAuth
        # scopes). Scope to the dialog so we never match the table's "Client
        # ID" column header, which is what get_by_label("Client ID") resolved
        # to live. Pick a text input first (Client ID), then a textarea or the
        # next text input (scopes).
        dialog = page.get_by_role("dialog")
        if dialog.count() == 0:
            dialog = page.locator("[role=dialog], .dialog, [class*=dialog]")
        # Target by aria-label, not by position. On the Edit dialog the
        # first text input is the Client ID and it is *disabled* -- filling
        # by index there spins until timeout against a read-only field.
        def _field(*labels):
            for lab in labels:
                loc = dialog.locator(f'[aria-label="{lab}"]')
                if loc.count() > 0:
                    return loc.first
            return None

        cid_box = _field("Client ID")
        if cid_box is None:
            cid_box = dialog.locator(
                'input[type="text"]:not([disabled]), input:not([type])').first
        cid_box.fill(client_id)

        sc = _field("OAuth scopes (comma-delimited)", "OAuth Scopes", "OAuth scopes")
        if sc is None:
            # Fall back to the first *editable* field that is not the client
            # ID, rather than to a fixed index.
            sc = dialog.locator(
                'textarea:not([disabled]), input[type="text"]:not([disabled])').last
        # `scopes` is the complete line (merged with what is live): an
        # already-delegated client completes through Overwrite below.
        sc.fill("")
        sc.fill(scopes)

        # Refuse to authorize anything but the client we were asked for.
        typed = (cid_box.input_value() or "").strip()
        if typed != client_id:
            log(f"REFUSING: the dialog's client ID reads {typed!r}, not {client_id!r}")
            browser.close()
            return 6
        log("filling done. clicking Authorize...")
        auth_btn = dialog.get_by_role("button", name=AUTHORIZE)
        if auth_btn.count() == 0:
            auth_btn = page.locator("[role=button]", has_text=AUTHORIZE)
        auth_btn.first.click()
        page.wait_for_timeout(2500)
        # Authorize can still be saving after 2.5 s (the dialog reads "Progress indicator"): an open dialog is a
        # duplicate client only once it says so. Read too early, a first Authorize that had worked was taken
        # for "already delegated" and refused as "could not tick Overwrite" (live, 17 Nov 2026: the seed entry).
        _settle_authorize(page, dialog)

        # A client ID that is already delegated cannot be added again: the
        # console refuses with "Client ID already exists. Check the
        # 'Overwrite existing client ID' box below to overwrite and
        # authorize." That is the *normal* path for this project -- the
        # client is granted once during setup and every later scope change
        # is an edit -- so failing here would mean the tool only ever works
        # on a tenant it has never touched.
        #
        # Overwrite replaces the entry's scope list wholesale, which is why
        # the caller must pass the complete set rather than just the new
        # scopes: anything omitted is revoked.
        if _dialog_open(dialog):
            try:
                first_err = dialog.inner_text()[:400]
                log(f"  dialog after first Authorize click: {first_err!r}")
            except Exception:      # noqa: BLE001 - diagnostics only
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            box = dialog.locator(
                "text=Overwrite existing client ID").first
            if box.count() > 0:
                log("client already delegated -- ticking 'Overwrite existing "
                    "client ID' and re-authorizing (scope list is replaced "
                    "wholesale, and the full set was supplied)")
                if not _tick_overwrite(dialog, box):
                    # Live, a click on the label text left the box unticked, and
                    # Authorize then sat on "Client ID already exists".
                    log("REFUSING: could not tick 'Overwrite existing client ID' "
                        "-- nothing was changed")
                    try:
                        page.screenshot(path=dump_path("overwrite-unticked.png"))
                    except Exception:      # noqa: BLE001 - diagnostics only
                        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
                    browser.close()
                    return 7
                page.wait_for_timeout(500)
                # Re-fill, ALWAYS, into the field as it is now: the duplicate
                # error re-renders the dialog, and a locator taken before it can
                # point at a field that is no longer the one Authorize submits.
                try:
                    sc2 = _field("OAuth scopes (comma-delimited)", "OAuth Scopes",
                                 "OAuth scopes") or sc
                    sc2.fill("")
                    sc2.fill(scopes)
                except Exception as exc:      # noqa: BLE001
                    log(f"  could not re-fill the scopes: {str(exc)[:120]}")
                # The re-fill can re-render the dialog and clear the tick (live, on a
                # Mac: Authorize then sat on "Client ID already exists"). Ticked again,
                # and proven, right before Authorize.
                if not _overwrite_ticked(dialog):
                    log("  the overwrite tick was cleared by the re-fill -- ticking it again")
                    if not _tick_overwrite(dialog, dialog.locator(
                            "text=Overwrite existing client ID").first):
                        log("REFUSING: could not keep 'Overwrite existing client ID' "
                            "ticked -- nothing was changed")
                        browser.close()
                        return 7
                _dump_dialog(page, dialog, "overwrite-before")
                # Confirmed live: this re-click can time out -- the dialog
                # this Authorize button lives in can close, re-render, or
                # cover itself the moment the Overwrite checkbox is ticked,
                # same class of DOM-shifted-under-us problem every other
                # click in this function already expects. Uncaught here,
                # Playwright's TimeoutError propagated all the way out of
                # run(), past full_setup.py's own call site, and crashed
                # the whole subprocess with a raw traceback instead of the
                # clean rc=3 "dialog still open" report a few lines below
                # already exists to give -- which is also why the caller's
                # own status file was left stuck at "running" forever: the
                # process that was supposed to write "failed" had already
                # died. Falling through to that same existing report
                # instead of re-raising is what makes this recoverable.
                try:
                    auth_btn.first.click()
                    page.wait_for_timeout(2500)
                except Exception as exc:      # noqa: BLE001
                    log(f"  re-authorize click failed ({str(exc)[:150]}) -- "
                        "checking whether it went through anyway")
                    try:
                        page.screenshot(path=dump_path("reauth-failed.png"))
                        log(f"  saved screenshot: {dump_path('reauth-failed.png')}")
                    except Exception:      # noqa: BLE001 - diagnostics only
                        logging.getLogger(__name__).debug("ignored an error", exc_info=True)

        # Authorize either returns to the list (success) or the dialog stays
        # open with an inline error (bad/duplicate client id, unsupported
        # scope). Report which -- after giving a save time to finish: an
        # overwrite can take longer than the 2.5 s waited above.
        for _ in range(8):
            if not _dialog_open(dialog):
                break
            page.wait_for_timeout(2500)
        if _dialog_open(dialog):
            _dump_dialog(page, dialog, "overwrite-after")
            log("Authorize dialog still open -- likely an inline error "
                "(check the client ID / scopes, or multi-party approval). "
                "Fix in the open dialog, or do it by hand.")
            try:
                msg = dialog.inner_text()[:400]
                log(f"  dialog says: {msg!r}")
            except Exception:  # noqa: BLE001 - diagnostics
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            browser.close()
            return 3

        log("Authorize accepted. verifying...")
        # Read our own row back: the table shows two scopes and "+N More". A
        # count that does not match what was submitted means the console did not
        # save what we sent -- live, that is how a wrong-row edit was found.
        try:
            page.reload()
            page.wait_for_timeout(3000)
            shown = _row_scope_count(page.locator("tr", has_text=client_id).first.inner_text())
            want_n = len([x for x in scopes.split(",") if x.strip()])
            log(f"console lists {shown} scope(s) for {client_id}; submitted {want_n}")
            if shown is not None and shown != want_n:
                # Live, mdharan.com: Authorize closed the dialog with no "already
                # exists" prompt and the old 22-scope line stayed; setup then reported
                # ok while waiting 15 minutes for a scope that was never saved.
                log("MISMATCH: the console did not save the submitted scope list")
                browser.close()
                return SCOPES_NOT_SAVED
        except Exception as exc:      # noqa: BLE001 - diagnostics only
            log(f"could not read the row back ({str(exc)[:90]})")
        page.wait_for_timeout(2000)

        # The old check here was `client_id appears in the list`, which is
        # worthless on the path this tool now takes most often: an existing
        # client is ALREADY in the list -- that is why Overwrite was needed --
        # so it passed whether or not a single scope changed.
        #
        # The only honest check is functional. Google publishes no API to read
        # a delegation entry, so ask for a token per scope and see which ones
        # it issues. That also distinguishes "not delegated" from "API not
        # enabled in the Cloud project", which a single API call conflates.
        browser.close()
        if tenant:
            try:
                import verify_scopes
                from config import Settings

                wanted = [s.strip() for s in scopes.split(",") if s.strip()]
                # The account's own key: bare Settings() is the legacy tenant, and
                # live it looked for keys/source-sa.json and could not verify.
                rows = verify_scopes.verify(settings or Settings(), tenant, wanted)
                missing = [r["scope"] for r in rows if not r["ok"]]
                live = len(rows) - len(missing)
                if missing:
                    log(f"VERIFY: only {live}/{len(rows)} scopes are live. "
                        f"Still missing:")
                    for m in missing:
                        log(f"  {m}")
                    log("Propagation can lag by a minute or two -- re-run "
                        "`python3 verify_scopes.py --tenant "
                        f"{tenant}` before assuming it failed.")
                    return 5
                log(f"VERIFIED: all {live} scopes issue tokens on {tenant}.")
                return 0
            except Exception as exc:      # noqa: BLE001
                log(f"could not verify functionally ({str(exc)[:90]}); "
                    f"run `python3 verify_scopes.py --tenant {tenant}` "
                    f"to confirm.")
                return 0
        log("no --tenant given, so the grant was not verified. Run "
            "`python3 verify_scopes.py --tenant source|target`.")
        return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tenant", choices=["source", "target"])
    ap.add_argument("--client-id", help="service-account client ID (21-digit)")
    ap.add_argument("--scopes", help="comma-separated OAuth scope line")
    ap.add_argument("--payload", help="JSON file matching webui /api/dwd "
                    "shape, to reuse the exact panel line")
    ap.add_argument("--headful", action="store_true", default=True,
                    help="show the browser (default)")
    ap.add_argument("--no-merge", action="store_true",
                    help="submit exactly --scopes instead of merging with "
                         "what is already delegated. Overwrite REPLACES the "
                         "entry's whole scope list, so anything already live "
                         "and not in --scopes is revoked; merging is the safe "
                         "default and this opts out of it")
    ap.add_argument("--timeout", type=int, default=600,
                    help="seconds to wait for manual sign-in")
    ap.add_argument("--account-id", type=int,
                    help="whose tenant: its key, its domain and its live scopes "
                         "(default: the legacy single-tenant settings)")
    ap.add_argument("--key", help="service-account key to verify with, instead of the "
                                  "tenant's own (the seed key's entry is checked with the seed key)")
    ap.add_argument("--revoke", action="store_true",
                    help="remove this client ID's delegation entry entirely, "
                         "instead of adding/editing one. Needs only "
                         "--client-id (or --tenant, to read it from the "
                         "service-account key on file) -- --scopes is not "
                         "read.")
    args = ap.parse_args(argv)
    from config import Settings
    st = Settings(account_id=args.account_id) if args.account_id else Settings()
    if args.key and args.tenant:
        import copy
        st = copy.copy(st)      # not dataclasses.replace: it reloads the account's own key over this one
        setattr(st, f"{args.tenant}_sa_key", args.key)
    if args.tenant == "source":
        _sign_in_as_source_admin(st)

    if not args.client_id and not args.payload and not args.tenant:
        ap.error("need --client-id/--scopes, --payload, or --tenant")
    if args.tenant and args.payload:
        ap.error("give --tenant or --payload, not both")

    if args.revoke:
        client_id = args.client_id or _load_payload(args.tenant)["client_id"]
        if not client_id:
            log("no client ID available to revoke -- pass --client-id or "
                "--tenant with a key on file")
            return 1
        try:
            import playwright  # noqa: F401, PLC0415
        except ImportError:
            log("playwright is not installed here. Install it once on THIS "
                "machine (where the browser will open):")
            log("  pip install playwright && playwright install chromium")
            return 1
        return revoke(client_id, args.timeout, args.headful)

    if args.payload:
        with open(args.payload, encoding="utf-8") as fh:
            data = json.load(fh)
        client_id = data.get("client_id", "")
        scopes = data.get("scopes", "") or ",".join(data.get("scope_list", []))
    elif args.client_id:
        client_id, scopes = args.client_id, args.scopes or ""
    else:
        data = _load_payload(args.tenant)
        client_id, scopes = data["client_id"], data["scopes"]

    if not client_id:
        log("no client ID available -- upload the service-account key first "
            "(or pass --client-id)")
        return 1
    if not scopes:
        log("no scopes -- pass --scopes or set the migration flags in env.sh")
        return 1

    # Merge with whatever is already delegated before submitting.
    #
    # The console's only route to change an existing entry is Overwrite, and
    # Overwrite replaces the scope list wholesale -- so submitting a
    # hand-written list silently REVOKES every live scope missing from it.
    # There is no API to read the current entry, so the live set is
    # discovered the only way available: ask for a token per scope and see
    # which ones Google issues.
    if args.tenant and not args.no_merge:
        try:
            merged, added, live = _merge_with_live(st, args.tenant, scopes)
        except Exception as exc:      # noqa: BLE001
            # Refuse rather than overwrite blind: the console's only edit is
            # Overwrite, so a list submitted without the live set revokes every
            # live scope missing from it. --no-merge is the explicit opt-out.
            log(f"could not read the live scope set ({str(exc)[:90]}); refusing "
                "to overwrite blind. Fix the probe, or pass --no-merge with the "
                "complete list.")
            return 1
        if not added:
            log(f"nothing to do: every requested scope is already delegated on "
                f"{args.tenant}.")
            return 0
        log(f"{len(live)} scope(s) already live; adding {len(added)}:")
        for a in added:
            log(f"  + {a}")
        scopes = ",".join(merged)

    try:
        import playwright  # noqa: F401, PLC0415
    except ImportError:
        log("playwright is not installed here. Install it once on THIS "
            "machine (where the browser will open):")
        log("  pip install playwright && playwright install chromium")
        return 1

    return run(client_id, scopes, args.timeout, args.headful, args.tenant, settings=st)


if __name__ == "__main__":
    sys.exit(main())
