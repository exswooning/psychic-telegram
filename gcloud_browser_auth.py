"""
gcloud_browser_auth.py
=======================
Authenticates `gcloud` itself, non-interactively, using the SAME admin
email/password already typed into Quick Setup's Sign-in-with-Google step --
so a fresh tenant with no service-account key on file yet can still be
fully self-served: one sign-in, and this VPS creates the Cloud project too.

Why this exists
----------------
provision_gcp.py needs an identity with org-level GCP project-creation
rights. Before this module existed, the only way to give it one was for an
operator to run `gcloud auth login` by hand, on their OWN machine, and keep
that identity live forever -- which meant either every tenant's project got
created (and billed) under the operator's own account, or the admin had to
run provision_gcp.py locally themselves and upload the resulting key. Both
put a manual step between "type your password" and "it's done".

This closes that gap the same way dwd_helper.py already closes it for
domain-wide delegation: drive a REAL browser through Google's own sign-in,
using credentials that are already in hand for this exact request, so the
Cloud project ends up owned by the tenant's OWN admin -- not the operator --
and the OAuth grant this needs is no broader than what a human running
`gcloud auth login` would have granted by hand anyway.

Ephemeral by design
--------------------
Every call gets its own throwaway `CLOUDSDK_CONFIG` directory (so two
tenants' credentials can never cross-contaminate a shared `~/.config/gcloud`
on this multi-tenant box), and the caller is expected to call cleanup()
once provisioning for that tenant is done -- which revokes the OAuth grant
on Google's side, not just forgets it locally, mirroring the "password is
never kept" rule the rest of this codebase already follows for the admin
password itself.

Best-effort, same as dwd_helper.py
------------------------------------
Google actively fingerprints automation and may still answer with a
captcha, a "confirm it's you" prompt, or a security-key challenge -- none
of which are reliably scriptable. When that happens this reports a clear
timeout with a screenshot saved for diagnosis rather than hanging, exactly
like dwd_helper.py's own sign-in loop; connect over VNC (see connect_vps.sh)
to finish it by hand, then re-run.
"""
from __future__ import annotations

import logging

import os
import re
from typing import Callable  # noqa: F401 - in a string annotation
import shutil
import subprocess
import sys
import tempfile
import time

import signin_challenge
import setup_notices



def _dump(name: str) -> str:
    """A failure's screenshot or page, kept in logs/dwd/ (not /tmp, which a reboot erases)."""
    from dwd_helper import dump_path
    return dump_path(name)


def log(msg: str) -> None:
    # stderr, not stdout -- see dwd_helper.log()'s comment: full_setup.py
    # --json prints its final structured result to stdout, and a caller
    # capturing that stream would otherwise get it interleaved with these
    # progress lines, making the whole thing unparseable.
    print(f"[gcloud-auth] {msg}", file=sys.stderr, flush=True)


# Set by full_setup. HANDOFF publishes a sign-in for the operator to finish on their
# own device ({"kind": "signin", "url": ...}, None when done); the code Google then
# shows them is pasted on the setup card and lands in CODE_FILE.
HANDOFF: "Callable[[dict | None], None] | None" = None
CODE_FILE = ""
NOTICE_FILE = ""
_HANDED_OVER = "\0handed-over"

_AUTH_URL_RE = re.compile(r"https://accounts\.google\.com/o/oauth2/auth\S+")


def _safe_auth_detail(text: str) -> str:
    text = re.sub(r"https?://\S+", "[Google sign-in link]", text)
    text = re.sub(r"(?i)\b(code_challenge|state|code|rapt|xsrf)=[^\s&]+", r"\1=[redacted]", text)
    return re.sub(r"[A-Za-z0-9_./~+-]{32,}", "[redacted]", text)


def login(email: str, password: str, timeout: int = 180,
          console_terms: bool = True) -> tuple[bool, str, str]:
    """Returns (ok, detail, cloudsdk_config_dir).

    console_terms=False skips the Cloud console first-use review after gcloud signs in: that review readies the
    console to CREATE a project, which a teardown never does (designzgenius, 18 Dec 2026: the delete was refused
    on a Free Trial banner after a good sign-in).

    cloudsdk_config_dir is '' on failure (already cleaned up). On success it
    is the caller's responsibility to point every subsequent `gcloud`
    subprocess at it via env={"CLOUDSDK_CONFIG": cloudsdk_config_dir, ...}
    and to call cleanup() when done with it.
    """
    if not shutil.which("gcloud"):
        return False, "gcloud is not installed", ""

    cloudsdk_config = tempfile.mkdtemp(prefix="cloudsdk-")
    env = dict(os.environ, CLOUDSDK_CONFIG=cloudsdk_config)

    # --no-launch-browser and a real stdin pipe.
    #
    # On a headless host gcloud cannot receive the OAuth redirect, so it
    # falls back to printing a URL and BLOCKING on a code read from stdin --
    # which it did even without the flag, since there was no browser it
    # could launch itself. Asking for that flow explicitly makes the
    # behaviour deterministic rather than dependent on what gcloud infers
    # about the environment.
    #
    # stdin=PIPE is the half that was missing: with stdin inherited from a
    # detached service there is nothing to read, so gcloud got EOF and
    # reported `gcloud crashed (EOFError): EOF when reading a line` --
    # which reads like a gcloud bug and is really "nobody pasted the code".
    # _drive_browser now writes it here.
    proc = subprocess.Popen(
        ["gcloud", "auth", "login", "--quiet", "--no-launch-browser"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, env=env,
    )

    url = None
    buf = ""
    deadline = time.time() + 20
    while time.time() < deadline and url is None and proc.poll() is None:
        line = proc.stdout.readline() if proc.stdout else ""
        if not line:
            time.sleep(0.1)
            continue
        buf += line
        m = _AUTH_URL_RE.search(line)
        if m:
            url = m.group(0)

    if not url:
        proc.kill()
        rest = proc.stdout.read() if proc.stdout else ""
        shutil.rmtree(cloudsdk_config, ignore_errors=True)
        return False, _safe_auth_detail((buf + rest).strip())[-300:] or "gcloud printed no sign-in URL", ""

    log(f"driving browser sign-in for {email}")
    no = _drive_browser(proc, url, email, password, timeout, console_terms)
    if no == _HANDED_OVER:
        completed = _await_device(proc, url, timeout)
        if completed is False:
            if proc.poll() is None:
                proc.kill()
            shutil.rmtree(cloudsdk_config, ignore_errors=True)
            return False, "On-device sign-in expired. Start setup again for a fresh Google link; old codes cannot resume it.", ""
        if proc.poll() is None:
            proc.kill()
        no = ""
    if no:
        proc.kill()
        shutil.rmtree(cloudsdk_config, ignore_errors=True)
        return False, f"Google refused the sign-in for {email}: {_safe_auth_detail(no)}", ""

    try:
        rc = proc.wait(timeout=max(timeout - 20, 10))
    except subprocess.TimeoutExpired:
        proc.kill()
        rc = -1
    rest = proc.stdout.read() if proc.stdout else ""
    full_out = _safe_auth_detail((buf + rest).strip())

    if rc == 0 and "You are now logged in as" in full_out:
        log(f"signed in as {email}")
        return True, full_out[-300:], cloudsdk_config

    shutil.rmtree(cloudsdk_config, ignore_errors=True)
    detail = full_out[-300:] if full_out else "sign-in did not complete in time"
    return False, detail, ""


def cleanup(cloudsdk_config_dir: str) -> None:
    """Revokes the OAuth grant on Google's side, then discards the local
    config. Best-effort: a failed revoke must not block whatever the
    caller does next -- the directory is thrown away either way, and a
    grant that outlives its one use is a much smaller problem than a
    provisioning run that can't finish because cleanup raised."""
    if not cloudsdk_config_dir:
        return
    try:
        env = dict(os.environ, CLOUDSDK_CONFIG=cloudsdk_config_dir)
        subprocess.run(["gcloud", "auth", "revoke", "--all", "--quiet"],
                       capture_output=True, timeout=30,
                       stdin=subprocess.DEVNULL, env=env)
    except Exception:      # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
    finally:
        shutil.rmtree(cloudsdk_config_dir, ignore_errors=True)


# Same two selectors dwd_helper.py already found and pinned: Google's email
# box is `#identifierId`, type="text" -- NOT type="email" -- and the
# password box needs the is_visible() guard because a hidden one is also
# present on the identifier page.
_EMAIL_SEL = '#identifierId, input[name="identifier"], input[type="email"]'
_PW_SEL = 'input[type="password"][name="Passwd"], input[type="password"]'
# Account acknowledgements and Cloud SDK access require the run-scoped review
# below. Never treat an arbitrary "I agree"/"Allow" as navigation.
_CONSENT_LABELS = ("Continue",)

# Where Google shows the verification code at the end of the out-of-band
# sign-in flow. It has moved between a readonly <input>, a <textarea>, and a
# plain element, so all three are tried before falling back to scraping the
# page text.
_CODE_SEL = ('input#code', 'input[readonly][value^="4/"]', 'textarea',
             'input[type="text"][readonly]')
_CODE_RE = re.compile(r"\b4/[0-9A-Za-z_\-]{20,}")


def _extract_auth_code(pg) -> str:
    """The code gcloud is waiting for on stdin, from the consent result page.

    On a headless host `gcloud auth login` cannot receive a redirect, so it
    prints a URL and blocks reading a code from stdin. Driving the browser
    through consent is only half the flow -- without this the sign-in
    completes in the browser and gcloud sits there until it gets EOF and
    reports `gcloud crashed (EOFError): EOF when reading a line`, which
    reads like a gcloud bug rather than a missing paste.
    """
    for sel in _CODE_SEL:
        try:
            loc = pg.locator(sel)
            for i in range(min(loc.count(), 3)):
                val = (loc.nth(i).input_value() if "input" in sel or "textarea" in sel
                       else loc.nth(i).inner_text())
                m = _CODE_RE.search(val or "")
                if m:
                    return m.group(0)
        except Exception:      # noqa: BLE001 - try the next shape
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            continue
    try:
        m = _CODE_RE.search(pg.inner_text("body"))
        if m:
            return m.group(0)
    except Exception:      # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
    return ""


def _fill_visible(pg, selector: str, value: str) -> bool:
    loc = pg.locator(selector)
    for i in range(min(loc.count(), 4)):
        box = loc.nth(i)
        try:
            if not box.is_visible() or not box.is_enabled():
                continue
            box.click()
            # type() rather than fill(): the sign-in form listens for real
            # key events to enable Next, and a programmatic value set can
            # leave the button disabled -- see dwd_helper.py's own note.
            box.type(value, delay=50)
            pg.keyboard.press("Enter")
            return True
        except Exception:      # noqa: BLE001 - try the next match
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            continue
    return False


def _await_device(proc, url: str, timeout: int) -> bool:
    """The same gcloud sign-in, finished on the operator's device: they open `url`
    where they are already signed in, Google shows them a code, they paste it on the
    setup card, and it is handed to the gcloud still waiting for it here."""
    deadline = time.time() + timeout
    HANDOFF({"kind": "signin", "url": url, "expiresAt": deadline})
    try:
        while time.time() < deadline and proc.poll() is None:
            if CODE_FILE and os.path.exists(CODE_FILE):
                with open(CODE_FILE, encoding="utf-8") as fh:
                    code = fh.read().strip()
                os.remove(CODE_FILE)
                if code:
                    proc.stdin.write(code + "\n")
                    proc.stdin.flush()
                    log("  handed the operator's code to gcloud")
            time.sleep(1)
        return proc.poll() is not None
    finally:
        HANDOFF(None)


def _signin_screen_summary(pages) -> str:
    """Visible-page context for the authenticated UI log, without auth codes/URLs."""
    for page in pages:
        try:
            body = page.inner_text("body")
            if any(marker in body.lower() for marker in signin_challenge._NOT_A_CHALLENGE):
                return "Google's terminal verification page is open; waiting for the sign-in callback."
            body = re.sub(r"https?://\S+", "[link on Google page]", body)
            body = re.sub(r"[A-Za-z0-9_./-]{24,}", "[redacted]", body)
            body = re.sub(r"\b\d{6,}\b", "[redacted]", body)
            text = " / ".join(line.strip() for line in body.splitlines() if line.strip())
            if text:
                return text[:700]
        except Exception:  # the page can be navigating between reads
            continue
    return "Google's sign-in screen could not be read."


def _device_handoff_due(password_at: float | None, sent_code: bool, clock: float) -> bool:
    return bool(HANDOFF is not None and password_at is not None
                and not sent_code and clock - password_at >= 60)


def _drive_browser(proc, url: str, email: str, password: str, timeout: int, console_terms: bool = True) -> str:
    """Types email/password, clicks through gcloud's own OAuth consent
    screen, then just watches `proc` -- the local `gcloud auth login`
    listener catching the browser's redirect to localhost is the only
    real signal that this succeeded, so the loop exits the moment that
    process does rather than sleeping out a fixed timeout regardless."""
    from playwright.sync_api import sync_playwright  # noqa: PLC0415
    import dwd_helper  # noqa: PLC0415 - reuse the real-browser launcher

    with sync_playwright() as p:
        browser = dwd_helper._installed_browser_launch(p, headful=True)
        page = browser.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=30000)

        typed_email = typed_pw = sent_code = False
        password_at = None
        challenge = signin_challenge.Watcher(log)
        deadline = time.time() + timeout
        next_screen_note = time.time() + 30
        while time.time() < deadline and proc.poll() is None:
            for pg in list(browser.contexts[0].pages):
                try:
                    if not typed_email and _fill_visible(pg, _EMAIL_SEL, email):
                        log("  entered the admin email")
                        pg.wait_for_timeout(3000)
                        typed_email = True
                        continue
                    if typed_email and not typed_pw and _fill_visible(pg, _PW_SEL, password):
                        log("  entered the password")
                        pg.wait_for_timeout(4000)
                        typed_pw = True
                        password_at = time.time()
                        continue
                    if typed_pw:
                        notice = setup_notices.detect(pg.url, pg.inner_text("body"), email)
                        if notice:
                            if HANDOFF is None or not NOTICE_FILE:
                                browser.close()
                                return "Google needs an account-specific notice review. Use the setup UI."
                            outcome = setup_notices.await_review(
                                pg, email, proc, HANDOFF, NOTICE_FILE,
                                max(deadline - time.time(), 1), log)
                            if outcome in ("declined", "expired"):
                                browser.close()
                                return "Google setup notice review " + outcome + ". Start setup again when ready."
                            password_at = time.time()
                            pg.wait_for_timeout(1000)
                            # Do not click any second consent button using this
                            # notice's approval; inspect the next page afresh.
                            continue
                        for label in _CONSENT_LABELS:
                            btn = pg.get_by_role("button", name=label, exact=True)
                            if btn.count() > 0 and btn.first.is_visible():
                                btn.first.click()
                                pg.wait_for_timeout(1500)
                                break
                        # Consent done: gcloud is blocked reading a code from
                        # stdin. Hand it over -- clicking Allow is only half
                        # the flow, and without this it waits until EOF and
                        # reports "gcloud crashed (EOFError)", which looks
                        # like a gcloud bug rather than a missing paste.
                        if not sent_code:
                            code = _extract_auth_code(pg)
                            if code:
                                try:
                                    proc.stdin.write(code + "\n")
                                    proc.stdin.flush()
                                    log("  handed the verification code to gcloud")
                                    sent_code = True
                                except Exception:      # noqa: BLE001
                                    logging.getLogger(__name__).debug("ignored an error", exc_info=True)
                except Exception:      # noqa: BLE001 - keep polling
                    logging.getLogger(__name__).debug("ignored an error", exc_info=True)
                    continue
            challenge.check(browser.contexts[0].pages)
            if HANDOFF is not None and challenge.should_hand_off():
                log("  handing this sign-in to the operator's own device")
                browser.close()
                return _HANDED_OVER
            for pg in browser.contexts[0].pages:
                try:
                    no = signin_challenge.refused(pg.inner_text("body"))
                except Exception:      # noqa: BLE001 - a page mid-navigation
                    no = ""
                if no:
                    log(f"  REFUSED: {no}")
                    browser.close()
                    return no
            if _device_handoff_due(password_at, sent_code, time.time()):
                # Google changes its prompt wording. An unrecognised page must
                # not wait fifteen minutes just because the phrase list missed it.
                log("  sign-in did not finish on the server; continue on this device in the setup UI")
                log("  last Google screen: " + _signin_screen_summary(browser.contexts[0].pages))
                browser.close()
                return _HANDED_OVER
            if typed_pw and time.time() >= next_screen_note:
                log("  waiting on Google: " + _signin_screen_summary(browser.contexts[0].pages))
                next_screen_note = time.time() + 60
            time.sleep(1)

        if proc.poll() is None:
            stuck = challenge.check(browser.contexts[0].pages)
            if stuck:
                log(f"  stalled ON A 2-STEP PROMPT, unanswered: {stuck}")
            detail = stuck or _signin_screen_summary(browser.contexts[0].pages)
            log("  sign-in timed out: " + detail)
            try:
                for i, pg in enumerate(browser.contexts[0].pages):
                    pg.screenshot(path=_dump(f"gcloud-auth-timeout-{i}.png"))
            except Exception:      # noqa: BLE001 - diagnostics only
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            browser.close()
            # A non-empty result ends login() immediately. Previously this fell
            # through to a second proc.wait(timeout), doubling the silent wait.
            return "Sign-in timed out. " + detail
        else:
            # gcloud caught the OAuth redirect -- sign-in genuinely
            # succeeded; return control to the provisioning caller.
            # Keep this signed-in browser alive for a separately reviewed Cloud
            # first-use dialog; no generic legal-button acceptance.
            detail = (_review_cloud_console_terms(page, email, max(deadline - time.time(), 1), password)
                      if console_terms else "")
            if detail:
                browser.close()
                return detail
        browser.close()
    return ""


def _review_cloud_console_terms(page, email: str, timeout: float, password: str = "") -> str:
    """Prepare the visible Cloud dialog and continue only after its own approval."""
    try:
        page.goto("https://console.cloud.google.com/projectcreate", wait_until="domcontentloaded", timeout=30000)
        notice = None
        reauthed = False
        # The console shell can precede its account/terms dialog by seconds.
        # A loaded navigation response is not proof that no agreement is due.
        for attempt in range(25):
            page.wait_for_timeout(1000)
            # An organisation that asks again ("Verify it's you ... Enter your password") before the console opens:
            # the admin's own password, once (dharan.gov.np, 23 Nov 2026 -- setup failed here).
            if password and not reauthed and _fill_visible(page, _PW_SEL, password):
                reauthed = True
                log("  the organisation asked for the password again before the Cloud console; entered it")
                page.wait_for_timeout(4000)
                continue
            notice = setup_notices.current_notice(page, email)
            if notice:
                break
            dialog = page.get_by_role("dialog", name="Google Cloud", exact=True)
            if dialog.count() == 1 and dialog.is_visible():
                continue  # allow the account and country to finish rendering
            field = page.get_by_role("textbox", name="Project name", exact=True)
            if attempt >= 7 and field.count() == 1 and field.is_visible():
                log("  Cloud project form ready; no first-use notice is present")
                return ""
        if not notice:
            summary = _signin_screen_summary([page])
            log("  Cloud first-use review unavailable: " + summary)
            return "Google Cloud first-use review could not be confirmed. Visible screen: " + summary
        if HANDOFF is None or not NOTICE_FILE:
            return "Google Cloud Platform terms require account-specific review in the setup UI."
        result = setup_notices.await_review(page, email, None, HANDOFF, NOTICE_FILE, timeout, log)
        if result == "approved":
            page.wait_for_timeout(2000)
            if setup_notices.current_notice(page, email):
                return "Google Cloud terms were submitted but Google has not confirmed them. Retry setup after reviewing the console."
            return ""
        return "Google Cloud terms review " + result + ". Restart setup when ready."
    except Exception:
        logging.getLogger(__name__).debug("Cloud terms review unavailable", exc_info=True)
        return "Google Cloud first-use review could not be read. Open the Cloud console as this administrator and review its required notice."


# Wording changes without notice (same caveat dwd_helper.py's own
# selectors carry) -- matched by CONTENT near a checkbox rather than a
# fixed id/aria-label, and every plausible submit-button label tried in
# turn, so a future console redesign degrades to "did nothing" rather
# than a crash.
_TOS_CHECKBOX_HINTS = ("terms of service", "i have read and agree")
_TOS_CONTINUE_LABELS = ("Agree and continue", "AGREE AND CONTINUE", "Agree and Continue",
                        "I agree", "Accept", "Continue")

# Confirmed live, the hard way, against a real never-used-GCP-before
# account: neither the plain console homepage
# (console.cloud.google.com/welcome/new, loads completely normally --
# full nav, project picker, nothing to accept) nor the generic
# console.developers.google.com/terms/universal page (reported "The
# requested Terms of Service have already been accepted" -- a DIFFERENT,
# already-satisfied agreement) is what gates `gcloud projects create`'s
# "Callers must accept Terms of Service" (type: TOS, subject: cloud).
# The real gate only renders as a "Welcome" modal -- country, a "Terms of
# Service" checkbox for the actual Google Cloud Platform ToS, an
# "Agree and continue" button disabled until it's checked -- on the
# **Create Project** page specifically. The other two stay as harmless,
# fast fallbacks in case Google ever also gates one of them.
_TOS_CANDIDATE_URLS = (
    "https://console.cloud.google.com/projectcreate",
    "https://console.developers.google.com/terms/universal",
    "https://console.cloud.google.com/",
)


def _accept_cloud_console_tos(page, timeout: int = 30) -> str:
    """Best-effort: visits one or more known Google Terms-of-Service
    consent pages, on the session the browser is already signed into, and
    clicks through whichever one actually gates this identity if it has
    never used GCP before.

    Why this exists: `gcloud projects create` on a brand-new Google
    account fails with "Callers must accept Terms of Service" -- a real
    Google-side gate with no gcloud/API equivalent, only a web consent
    screen, confirmed live against a fresh trial account. It never shows
    again once accepted, so this costs a few seconds on a genuinely
    first-time identity and is a same-page no-op every time after --
    worth doing unconditionally rather than only after seeing the error
    once, since the browser session needed to clear it is already open
    right here and won't be by the time provision_gcp.py's plain `gcloud`
    subprocess call hits that error on its own.

    Returns "accepted" / "not_needed" / "could_not_find_prompt" -- logged
    by the caller, never raised. A failure here must fall through to
    provision_gcp.py's own (now more specific, see
    _explain_project_create_failure) error rather than aborting sign-in,
    since sign-in itself already succeeded.
    """
    saw_prompt_without_a_button = False
    for url in _TOS_CANDIDATE_URLS:
        outcome = _try_accept_tos_at(page, url, timeout)
        if outcome == "accepted":
            return outcome
        if outcome == "could_not_find_prompt":
            saw_prompt_without_a_button = True
    # Distinguishing these matters for diagnosis: "not_needed" means every
    # candidate genuinely had nothing to accept; "could_not_find_prompt"
    # means at least one had a real ToS checkbox this couldn't find a
    # matching submit button for -- collapsing the two into one outcome
    # would hide a console redesign behind a log line that reads as fine.
    return "could_not_find_prompt" if saw_prompt_without_a_button else "not_needed"


def _try_accept_tos_at(page, url: str, timeout: int) -> str:
    tag_base = re.sub(r"[^a-z0-9]+", "-", url.split("//", 1)[-1]).strip("-")[:40]

    def _save_diagnostics(tag: str) -> None:
        # Best-effort: this function's whole job is to be resilient to a
        # console redesign, so the FIRST time it guesses wrong there needs
        # to be something to look at other than a log line saying
        # "not_needed" -- which is indistinguishable from actually true.
        try:
            page.screenshot(path=_dump(f"gcloud-tos-{tag_base}-{tag}.png"))
            with open(_dump(f"gcloud-tos-{tag_base}-{tag}.txt"), "w", encoding="utf-8") as fh:
                fh.write(f"URL: {page.url}\n\n{page.inner_text('body')[:3000]}")
        except Exception:      # noqa: BLE001 - diagnostics only
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)

    try:
        page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
        page.wait_for_timeout(2000)  # a client-rendered consent dialog needs a beat to appear
    except Exception:      # noqa: BLE001
        _save_diagnostics("goto-failed")
        return "could_not_find_prompt"

    # Always kept, not just on failure: an "accepted" outcome that turns
    # out to have clicked the wrong thing (confirmed live -- see the
    # comment on _TOS_CANDIDATE_URLS) is just as worth being able to see
    # after the fact as an outright miss.
    _save_diagnostics("before-click")

    def _click_continue() -> bool:
        # Confirmed live: the real button ("Agree and continue") starts
        # disabled until the ToS checkbox above it is checked -- without
        # is_enabled() here, the button-only fallback path below would try
        # clicking it on the very first loop pass, before any checkbox has
        # been checked, and Playwright raises (rather than no-ops) on a
        # click against a disabled element.
        for label in _TOS_CONTINUE_LABELS:
            btn = page.get_by_role("button", name=label)
            if btn.count() > 0 and btn.first.is_visible() and btn.first.is_enabled():
                try:
                    btn.first.click()
                except Exception:      # noqa: BLE001 - try the next label
                    logging.getLogger(__name__).debug("ignored an error", exc_info=True)
                    continue
                page.wait_for_timeout(2000)
                _save_diagnostics("after-click")
                return True
        return False

    start = time.time()
    deadline = start + timeout
    checked = False
    while time.time() < deadline:
        boxes = page.locator('input[type="checkbox"]')
        n = boxes.count()
        for i in range(min(n, 8)):
            box = boxes.nth(i)
            try:
                if not box.is_visible():
                    continue
                container = box.locator(
                    "xpath=ancestor::*[self::label or self::div][1]")
                text = container.inner_text(timeout=500).lower()
            except Exception:      # noqa: BLE001 - try the next checkbox
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)
                continue
            if any(hint in text for hint in _TOS_CHECKBOX_HINTS):
                try:
                    if not box.is_checked():
                        box.check(timeout=2000)
                    checked = True
                except Exception:      # noqa: BLE001
                    logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        if checked:
            break
        # Some of Google's own consent pages are a single button with no
        # checkbox at all -- a visible, known-labelled button is its own
        # signal this is a consent screen worth clicking through.
        if _click_continue():
            return "accepted"
        # Give the page a few seconds to finish loading before concluding
        # there is genuinely nothing to accept here (the ordinary case:
        # already accepted, or this candidate URL isn't the right gate).
        if n == 0 and time.time() - start > 5:
            _save_diagnostics("not-needed")
            return "not_needed"
        time.sleep(1)

    if not checked:
        _save_diagnostics("timed-out-unchecked")
        return "not_needed"

    if _click_continue():
        return "accepted"
    _save_diagnostics("checked-but-no-button")
    return "could_not_find_prompt"


# Confirmed live (ensure_apis.py's own NEEDS_CONSOLE_CONFIG comment):
# `gcloud services enable chat.googleapis.com` reports success and
# serviceusage reports ENABLED, but every chat.spaces().create() call still
# 404s "Google Chat app not found" until an app (name + status) is
# configured at this exact Console page. There is no API and no gcloud
# command for it -- and unlike the ToS check above, this is NOT a one-time
# per-identity gate: provision_gcp.py mints a brand-new GCP project
# (`wsmig-{src,tgt}-NNNNN`) on every tenant setup, so without this, every
# single seed/migration run needing chat_engine.py or seed_chat() would
# 404 forever, on every new tenant, until someone clicked through this page
# by hand -- exactly the "no step that needs a human to know which console
# to open" tax this whole file exists to remove.
_CHAT_NAME_SEL = ('input[aria-label*="app name" i]',
                  'input[aria-label*="Name" i]',
                  # Observed live on wsmig-src-20736: the console labels the
                  # section "Application info" and the field by placeholder
                  # rather than aria-label on the current rollout.
                  'input[placeholder*="name" i]',
                  'input[formcontrolname*="name" i]')

# The console now offers to build the Chat app as a Workspace add-on, and
# that checkbox is CHECKED by default -- which hides the classic app fields
# this step exists to fill. Confirmed from a saved page: the Configuration
# tab was present all along, with "Build this Chat app as a Workspace
# add-on" above an "Application info" section, and the step reported "no
# Configuration tab" because it could not find a name field that was simply
# not rendered yet.
#
# Clearing it is a ONE-WAY DOOR -- the console says so on the page itself.
# Acceptable here only because these are throwaway per-tenant projects this
# tool creates and deletes; it is logged loudly for the same reason.
_CHAT_ADDON_LABEL = "Build this Chat app as a Workspace add-on"


# The console confirms the irreversible add-on change in a modal, and while
# that modal is open an Angular CDK backdrop covers the page -- every later
# click retries until it times out against
# <div class="cdk-overlay-dark-backdrop">. Confirmed live: the form was
# found and then nothing on it could be clicked.
# Affirmative labels only -- a Cancel would undo the change that raised the
# dialog, which is the opposite of what the caller just asked for.
#
# "Disable" is here because turning off Enable Interactive features raises
# exactly that confirmation, and the page then reports its buttons as
# ['Cancel', 'Disable'] -- a modal covering Save, which read as Save having
# vanished.
_CHAT_CONFIRM_LABELS = ("Disable", "Clear", "Confirm", "Continue", "OK", "Ok",
                        "Got it", "Remove", "Turn off", "Yes")


def _confirm_open_dialog(page, wait_ms: int = 8000) -> bool:
    """Clear whatever overlay is covering the page. True if one was there.

    An Angular CDK backdrop blocks every click beneath it, and the console
    puts one up for menus, spinners and modals alike. The first version of
    this assumed a confirmation dialog and hunted for affirmative buttons;
    the saved page proved there was no dialog text on screen at all, so it
    was answering a modal that did not exist and then reporting failure.

    Order matters. Waiting first is what handles the common case -- a
    transient spinner that clears on its own -- without clicking anything.
    Only if it outlasts that do we look for a real button, and Escape is the
    last resort.

    Whatever it is, its text is logged: six rounds of guessing at this step
    cost more than one line of output ever will.
    """
    try:
        backdrop = page.locator(".cdk-overlay-backdrop-showing")
        if backdrop.count() == 0:
            return False
    except Exception:      # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return False

    # 1. Let it finish. Most of these are spinners.
    waited = 0
    while waited < wait_ms:
        page.wait_for_timeout(500)
        waited += 500
        try:
            if page.locator(".cdk-overlay-backdrop-showing").count() == 0:
                return True
        except Exception:      # noqa: BLE001
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            return True

    # 2. Still there. Say what it is, then try to answer it.
    try:
        text = page.locator(".cdk-overlay-container").inner_text()[:300]
        log(f"  an overlay is still covering the page: {text!r}")
    except Exception:      # noqa: BLE001
        log("  an overlay is covering the page and its text could not be read")

    for label in _CHAT_CONFIRM_LABELS:
        try:
            btn = page.locator(".cdk-overlay-container").get_by_role(
                "button", name=label, exact=False)
            if btn.count() > 0 and btn.first.is_visible():
                log(f"  answering it ({label})")
                btn.first.click(timeout=5000)
                page.wait_for_timeout(1500)
                return True
        except Exception:      # noqa: BLE001
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            continue

    # 3. Escape closes a menu or a dismissible dialog.
    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(1000)
    except Exception:      # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
    return True


# The console's own furniture, pinned over the page.
#
# A screenshot of the failing page settled what several rounds of guessing
# could not: a cookie consent bar is fixed to the BOTTOM of the viewport
# ("console.cloud.google.com uses cookies from Google ... Hide") and a
# free-trial banner sits at the top. Save is at the foot of the form, so it
# renders underneath the cookie bar -- every click was landing on that bar,
# which is why Playwright timed out waiting for the button to be
# actionable, why force=True appeared to work and changed nothing, and why
# no modal or validation error was ever found: there was no modal.
#
# The evidence was in the log all along. The button list printed
# ['Hide', 'Dismiss', 'Start free', ...] before anything else on the page.
_CONSOLE_BANNER_LABELS = ("Hide", "Dismiss", "Got it", "No thanks", "Close")


def _dismiss_console_banners(page) -> int:
    """Clear the cookie bar and any promo banner. Returns how many went.

    Cheap and idempotent -- a banner that is not there is simply skipped --
    so it is called before filling and again before saving, since the
    console re-renders them on navigation.
    """
    gone = 0
    for label in _CONSOLE_BANNER_LABELS:
        try:
            btn = page.get_by_role("button", name=label, exact=True)
            if btn.count() > 0 and btn.first.is_visible():
                btn.first.click(timeout=4000)
                page.wait_for_timeout(600)
                gone += 1
                log(f"  dismissed the console's {label!r} banner")
        except Exception:      # noqa: BLE001 - a banner is never fatal
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            continue
    return gone


def _chat_field(page, label: str):
    """The input under a given console label, or None.

    The saved page for wsmig-src-20736 shows "App name", "Avatar URL" and
    "Description" as Angular Material <mat-label> text -- not aria-label,
    not placeholder. Selectors matching those attributes found nothing and
    the step reported the form missing while looking straight at it.

    get_by_label first, because that is the accessible relationship and it
    survives a restyle; the structural selectors are fallbacks for a
    rollout where the label is not wired to the input.
    """
    try:
        loc = page.get_by_label(label, exact=False)
        if loc.count() > 0 and loc.first.is_visible():
            return loc.first
    except Exception:      # noqa: BLE001 - older console shapes
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
    for sel in (f'mat-form-field:has-text("{label}") input',
                f'mat-form-field:has-text("{label}") textarea',
                f'input[aria-label*="{label}" i]',
                f'input[placeholder*="{label}" i]'):
        try:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                return loc.first
        except Exception:      # noqa: BLE001
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            continue
    return None


def _set_checkbox(page, label_fragment: str, want: bool) -> bool:
    """Tick or untick the checkbox whose label contains `label_fragment`.

    Three routes, because the console paints things over its own form: the
    normal click, then a forced one, then a click dispatched on the native
    control itself. Returns whether the box ended up in the wanted state --
    the state, not the attempt, because reporting the attempt is what made
    this step claim success eleven times while nothing changed.
    """
    # Checkboxes AND slide toggles. "Enable Interactive features" is a
    # mat-slide-toggle, not a mat-checkbox -- it was absent from a dump of
    # every input[type=checkbox] on the page -- so a checkbox-only selector
    # matched nothing and returned silently, which read in the log as the
    # control not needing to change.
    sel = (f'label:has-text("{label_fragment}") input[type="checkbox"], '
           f'mat-checkbox:has-text("{label_fragment}") input[type="checkbox"], '
           f'mat-slide-toggle:has-text("{label_fragment}") input, '
           f'mat-slide-toggle:has-text("{label_fragment}") button[role="switch"], '
           f'[role="switch"][aria-label*="{label_fragment}" i]')
    try:
        box = page.locator(sel)
        if box.count() == 0:
            # Say so. Returning quietly here is indistinguishable in the log
            # from "already in the wanted state", and that is how a control
            # nobody could find looked like a control that needed nothing.
            log(f"  no control found for {label_fragment!r}")
            return False
        target = box.first

        def state():
            try:
                return target.is_checked()
            except Exception:      # noqa: BLE001 - a switch is not a checkbox
                return (target.get_attribute("aria-checked") or "").lower() == "true"

        if state() == want:
            return True
        for attempt in ("normal", "forced", "dispatched"):
            try:
                if attempt == "normal":
                    target.click(timeout=4000)
                elif attempt == "forced":
                    target.click(force=True, timeout=4000)
                else:
                    target.evaluate("el => el.click()")
                page.wait_for_timeout(900)
                if state() == want:
                    log(f"  {'set' if want else 'cleared'} "
                        f"{label_fragment!r} ({attempt})")
                    return True
            except Exception:      # noqa: BLE001 - try the next route
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)
                continue
        log(f"  could not change {label_fragment!r}")
        return False
    except Exception as exc:      # noqa: BLE001
        log(f"  ({label_fragment}: {str(exc)[:70]})")
        return False


def _make_form_valid(page) -> None:
    """Turn off what the form is demanding and we do not need.

    Angular tags invalid controls with ng-invalid, and asking the form
    directly ended eleven rounds of guesswork. Five required controls were
    invalid, and none of them were fields anybody had been filling:

      * four HTTP endpoint URLs -- App command, Added to space, Message,
        Removed from space -- all sitting at the "https://" placeholder,
        required because "Enable Interactive features" is on;
      * an email list, required because "Make this Chat app available to
        specific people and groups" is ticked.

    We need the app to EXIST so spaces.create resolves. It never receives
    an interaction, so it needs no endpoint, and restricting it to a list
    of people is the opposite of what a tenant-wide migration wants.
    """
    if _set_checkbox(page, "Enable Interactive features", False):
        # The console confirms this one in a modal ('Cancel' / 'Disable'),
        # and until it is answered that modal covers everything including
        # Save.
        page.wait_for_timeout(1200)
        _confirm_open_dialog(page, wait_ms=2000)
    page.wait_for_timeout(1200)
    # Only meaningful while interactive features are on; once they are off
    # the console removes it, and its validation requirement with it.
    if _set_checkbox(page, "Make this Chat app available to specific people",
                     False):
        page.wait_for_timeout(800)
        _confirm_open_dialog(page, wait_ms=2000)
    page.wait_for_timeout(800)


def _clear_workspace_addon_checkbox(page) -> bool:
    """Uncheck the add-on option so the classic Chat app fields render.

    Returns True if it cleared one. Best-effort: a console that no longer
    shows this is fine, and so is one where it is already clear.
    """
    try:
        box = page.locator(
            f'label:has-text("{_CHAT_ADDON_LABEL}") input[type="checkbox"], '
            f'input[type="checkbox"][aria-label*="add-on" i], '
            f'mat-checkbox:has-text("{_CHAT_ADDON_LABEL}") input')
        if box.count() == 0 or not box.first.is_visible():
            return False
        if not box.first.is_checked():
            return False
        log("  clearing 'build as a Workspace add-on' -- this is IRREVERSIBLE "
            "for this project, and the classic Chat app fields do not render "
            "while it is set")
        # The console renders this with Angular Material: the real <input>
        # is visually hidden behind a styled overlay, so Playwright's
        # uncheck() waits for an element that will never be actionable and
        # times out after 30s. Confirmed live.
        #
        # force=True drives the hidden input directly; clicking the visible
        # label is the fallback, since that is what a person actually hits.
        try:
            box.first.uncheck(force=True, timeout=5000)
        except Exception:      # noqa: BLE001
            try:
                page.locator(
                    f'label:has-text("{_CHAT_ADDON_LABEL}")').first.click(
                        timeout=5000)
            except Exception:      # noqa: BLE001
                # Straight at the native control.
                #
                # The DOM says this element is checked, NOT disabled, with
                # no aria-disabled -- an ordinary
                # mdc-checkbox__native-control. So nothing about the
                # checkbox refuses; a pointer event simply never reaches it
                # past whatever is painted over the page. el.click()
                # dispatches on the element itself and fires the change
                # event Angular is listening for.
                box.first.evaluate("el => el.click()")
        page.wait_for_timeout(2500)
        # Clearing it raises a "this cannot be undone" modal, and its
        # backdrop blocks everything until it is answered.
        _confirm_open_dialog(page)
        page.wait_for_timeout(1500)
        # Report what actually happened, not what was attempted.
        try:
            still = box.first.is_checked()
        except Exception:      # noqa: BLE001
            still = False
        if still:
            log("  the add-on checkbox is still set -- the app fields will "
                "not render, and this step will report the field missing")
            return False
        return True
    except Exception as exc:      # noqa: BLE001 - the page may not have it
        log(f"  (add-on checkbox: {str(exc)[:90]})")
        return False
_CHAT_STATUS_LABELS = ("LIVE", "Live", "ON", "On")
# Google's own default Chat app avatar. The form requires an HTTPS URL to a
# square PNG and rejects the save without one; hosting our own to satisfy a
# field nobody looks at would be a deployment problem for no gain.
CHAT_AVATAR_URL = ("https://developers.google.com/chat/images/"
                   "quickstart-app-avatar.png")
_CHAT_SAVE_LABELS = ("SAVE", "Save")


def configure_chat_app(email: str, password: str, project: str,
                       timeout: int = 90) -> tuple[bool, str]:
    """Opens its own browser, signs in if needed, and delegates the actual
    form-filling to _fill_chat_app_form() (kept separate so that logic is
    directly testable with a fake page, the same split _accept_cloud_console_tos
    already uses -- this half is just browser lifecycle, exercised live).

    Needs its own fresh sign-in: the session gcloud_browser_auth.login()
    opened to authenticate `gcloud auth login` is already closed and its
    OAuth grant revoked by the time this runs (provision_gcp.py needs the
    project to exist first, and that happens after login()/cleanup()).

    Returns (ok, detail). Never raises -- a Chat app that isn't configured
    should not fail a setup run that Chat is only one of many services in;
    the caller logs detail and moves on, same as every other best-effort
    step in this module.
    """
    from playwright.sync_api import sync_playwright  # noqa: PLC0415
    import dwd_helper  # noqa: PLC0415 - reuse the real-browser launcher

    url = (f"https://console.cloud.google.com/apis/api/"
          f"chat.googleapis.com/hangouts-chat?project={project}")

    with sync_playwright() as p:
        browser = dwd_helper._installed_browser_launch(p, headful=True)
        # A tall viewport. The default 720px puts most of this form -- Save
        # included -- below the fold, under a cookie bar pinned to the
        # bottom of the window.
        page = browser.new_page(viewport={"width": 1600, "height": 1200})

        try:
            page.goto(url, wait_until="domcontentloaded",
                      timeout=max(timeout * 1000, 30000))
        except Exception as exc:      # noqa: BLE001
            browser.close()
            return False, f"could not open the Chat config page: {exc}"

        # Sign in if this identity has no existing Console session -- same
        # dance as _drive_browser, targeting whichever page the redirect
        # lands the browser on rather than a fixed URL.
        typed_email = typed_pw = False
        # The THIRD sign-in loop in this codebase, and the one that was
        # missed when the 2-Step watcher went into the other two. Live, this
        # sat on "entered the password" until it timed out and reported
        # "likely 2FA/captcha" as a guess -- while the page it was looking
        # at could have said which device was being asked, or what code to
        # tap. Headless on Xvfb, that prompt is rendered to nobody.
        challenge = signin_challenge.Watcher(log)
        deadline = time.time() + timeout
        while time.time() < deadline and "accounts.google.com" in page.url:
            if not typed_email and _fill_visible(page, _EMAIL_SEL, email):
                log("  entered the admin email")
                page.wait_for_timeout(2500)
                typed_email = True
                continue
            if typed_email and not typed_pw and _fill_visible(page, _PW_SEL, password):
                log("  entered the password")
                page.wait_for_timeout(4000)
                typed_pw = True
                continue
            challenge.check([page])
            page.wait_for_timeout(500)

        if "accounts.google.com" in page.url:
            _save_chat_diagnostics(page, project, "stalled-signin")
            # Say WHICH, when the page said. "likely 2FA/captcha" is a guess
            # the operator then has to go and check by hand.
            stuck = signin_challenge.from_page(page)
            browser.close()
            if stuck:
                return False, f"sign-in stopped at a 2-Step prompt: {stuck}"
            return False, "sign-in did not complete (likely 2FA/captcha)"

        page.wait_for_timeout(3000)  # client-rendered config form needs a beat
        result = _fill_chat_app_form(page, project, timeout)
        browser.close()
        return result


def _save_chat_diagnostics(page, project: str, tag: str) -> None:
    try:
        page.screenshot(path=_dump(f"chat-app-config-{project}-{tag}.png"))
        with open(_dump(f"chat-app-config-{project}-{tag}.txt"),
                 "w", encoding="utf-8") as fh:
            fh.write(f"URL: {page.url}\n\n{page.inner_text('body')[:3000]}")
    except Exception:      # noqa: BLE001 - diagnostics only
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)


def _open_chat_configuration_tab(page, attempts: int = 3) -> bool:
    """Click through to the Chat app form, or report that it is not there.

    Several candidate selectors because the console renders this as a tab, a
    link, or a left-nav item depending on rollout and viewport -- and a
    single brittle one is how this whole step silently stopped working.

    Returns True if the form is reachable, including when it is already open
    (a reload can land straight on it), so the caller never has to know
    which of those happened.
    """
    for _ in range(attempts):
        # Before probing for the field: it does not exist while the add-on
        # checkbox is set, and this step spent a live run reporting the tab
        # missing when the tab was there and the field was not.
        # Banners first: the cookie bar is pinned to the bottom of the
        # window and swallows clicks aimed at anything under it.
        _dismiss_console_banners(page)

        # The add-on checkbox is deliberately left alone.
        #
        # Ten attempts went into clearing it, on the theory that a
        # Workspace add-on is not a Chat app. Asking Angular which controls
        # were invalid showed it was never the blocker: the form is held up
        # by four HTTP endpoint URLs and an empty email list, neither of
        # which has anything to do with it. Clearing it is irreversible, so
        # not touching something that was not in the way is the right
        # outcome twice over.
        if _chat_field(page, "App name") is not None:
            return True
        for sel in _CHAT_NAME_SEL:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                return True
        for sel in ('a:has-text("Configuration")',
                    'button:has-text("Configuration")',
                    '[role="tab"]:has-text("Configuration")',
                    'text="Configuration"'):
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                try:
                    loc.first.click()
                    page.wait_for_timeout(4000)   # the form renders client-side
                except Exception:      # noqa: BLE001 - try the next shape
                    logging.getLogger(__name__).debug("ignored an error", exc_info=True)
                    continue
                break
        else:
            page.wait_for_timeout(1500)
    if _chat_field(page, "App name") is not None:
        return True
    for sel in _CHAT_NAME_SEL:
        loc = page.locator(sel)
        if loc.count() > 0 and loc.first.is_visible():
            return True
    return False


def _fill_chat_app_form(page, project: str, timeout: int) -> tuple[bool, str]:
    """Best-effort, same shape as _accept_cloud_console_tos: types a
    default app name, sets status to LIVE if that control is found, and
    saves -- deliberately does NOT touch "Connection settings" (Pub/Sub
    topic, App URL, Apps Script). This project's own use of Chat
    (seed_chat(), chat_engine.py) only ever calls the API as itself, never
    receives interactive events, so a live status app with no connection
    configured is enough to stop the 404 -- and guessing at
    infrastructure-specific connection fields that do not exist yet risks
    leaving the form in an error state that blocks Save entirely.
    """
    _save_chat_diagnostics(page, project, "before-fill")

    # The app form lives behind the Configuration tab. The hangouts-chat URL
    # lands on the API's service-details overview -- "Status: Enabled", with
    # tabs for Metrics, Quotas & System Limits, Credentials and
    # Configuration -- and the name field simply is not rendered until that
    # last one is opened.
    #
    # Confirmed from this function's own saved diagnostics: the page it gave
    # up on was the overview, captured in full, with no form on it at all.
    # It reported "console may have changed", which sent the reader looking
    # for a redesign instead of a missing click, and Chat was never
    # configured on any tenant this tool set up.
    if not _open_chat_configuration_tab(page):
        _save_chat_diagnostics(page, project, "no-app-name-field")
        # Say what was actually not found. The old wording blamed a missing
        # Configuration tab, and a saved page proved the tab was there --
        # with the form behind an add-on checkbox. An operator who trusts
        # that message goes and checks whether the API is enabled, which it
        # is, and learns nothing.
        return False, ("reached the Chat API Configuration page but found no "
                       "app name field -- the console may have changed, or "
                       "this account may not be able to administer the "
                       "project (see the saved screenshot and page text in "
                       "/tmp)")

    # Before anything else: the cookie bar covers the bottom of the page,
    # which is exactly where Save is.
    _dismiss_console_banners(page)
    _confirm_open_dialog(page)
    name_box = _chat_field(page, "App name")
    if name_box is None:
        for sel in _CHAT_NAME_SEL:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                name_box = loc.first
                break

    if name_box is None:
        _save_chat_diagnostics(page, project, "no-name-field")
        return False, "could not find the app name field -- console may have changed"

    try:
        existing_name = (name_box.input_value() or "").strip()
        if not existing_name:
            name_box.click()
            name_box.type(f"{project} sandbox", delay=30)
            # Blur. Angular reactive forms mark a control touched and run
            # validation on blur, not on keystrokes -- a field typed into
            # and never left can still count as pristine/invalid, which
            # leaves Save enabled-looking and the submit a no-op.
            name_box.press("Tab")
            page.wait_for_timeout(500)
    except Exception as exc:      # noqa: BLE001
        _save_chat_diagnostics(page, project, "name-fill-failed")
        return False, f"could not set the app name: {exc}"

    # Avatar URL and Description are required alongside the name -- the
    # console refuses to save without them, so filling only the name gets a
    # disabled Save button and a step that reports "could not find Save".
    # Description is capped at 40 characters by the form itself.
    for label, value in (("Avatar URL", CHAT_AVATAR_URL),
                         ("Description", "Bitport migration sandbox")):
        box = _chat_field(page, label)
        if box is None:
            log(f"  (no {label} field found -- continuing)")
            continue
        try:
            if not (box.input_value() or "").strip():
                box.click()
                box.type(value, delay=20)
                box.press("Tab")
                page.wait_for_timeout(400)
        except Exception as exc:      # noqa: BLE001 - not worth failing over
            log(f"  (could not set {label}: {str(exc)[:70]})")

    for label in _CHAT_STATUS_LABELS:
        control = page.get_by_text(label, exact=True)
        if control.count() > 0 and control.first.is_visible():
            try:
                control.first.click()
            except Exception:      # noqa: BLE001 - status may already be set
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            break

    # What the form actually holds, before trying to submit it. Typing into
    # a field and Angular's model having the value are different facts, and
    # a save that silently does nothing is exactly what their difference
    # looks like.
    for label in ("App name", "Avatar URL", "Description"):
        box = _chat_field(page, label)
        try:
            log(f"  {label} = {(box.input_value() or '')!r}" if box
                else f"  {label} = <field not found>")
        except Exception:      # noqa: BLE001
            log(f"  {label} = <unreadable>")
    try:
        errs = [e.strip() for e in page.locator(
            "mat-error, .mat-mdc-form-field-error").all_inner_texts() if e.strip()]
        if errs:
            log(f"  the form is rejecting: {errs[:6]}")
    except Exception:      # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)

    # Again -- the console re-renders its banners on navigation, and the
    # tab click counts.
    _dismiss_console_banners(page)

    # Clear the requirements we do not need, or Save is a no-op: the form
    # was invalid on four endpoint URLs and an empty email list, and an
    # invalid Angular form swallows the submit without a word.
    _make_form_valid(page)

    saved = False
    for label in _CHAT_SAVE_LABELS:
        btn = page.get_by_role("button", name=label)
        if btn.count() == 0:
            continue
        # Say WHY it was not clicked. "could not find/click Save" was
        # reported while a Save button was plainly on the page -- it is
        # disabled until the form validates, and that is a different
        # problem with a different fix.
        try:
            vis, en = btn.first.is_visible(), btn.first.is_enabled()
        except Exception:      # noqa: BLE001
            vis, en = False, False
        if not (vis and en):
            log(f"  {label} is present but visible={vis} enabled={en}")
            try:
                errs = page.locator("mat-error, .mat-mdc-form-field-error"
                                    ).all_inner_texts()
                errs = [e.strip() for e in errs if e.strip()]
                if errs:
                    log(f"  the form is rejecting: {errs[:6]}")
            except Exception:      # noqa: BLE001
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            continue
        try:
            # Into view first. The form is long and the console's viewport
            # short, so Save is below the fold on arrival.
            btn.first.scroll_into_view_if_needed(timeout=4000)
            page.wait_for_timeout(400)
        except Exception:      # noqa: BLE001 - not fatal
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        try:
            btn.first.click(timeout=8000)
            page.wait_for_timeout(2500)
            saved = True
        except Exception as exc:      # noqa: BLE001
            log(f"  clicking {label} was blocked ({str(exc)[:70]}) -- "
                f"dispatching the click on the element itself")
            # A JS click, not force=True.
            #
            # force skips Playwright's actionability WAIT but still sends a
            # real mouse event at the button's coordinates -- which the CDK
            # backdrop sitting over it swallows. So the call returns
            # successfully, nothing is submitted, and the step reports a
            # save that never happened. Confirmed: "configured a Chat app"
            # followed by a probe that still 404s.
            #
            # el.click() dispatches straight to the element, so Angular's
            # own (click) handler runs regardless of what is painted on top.
            try:
                btn.first.evaluate("el => el.click()")
                page.wait_for_timeout(3000)
                saved = True
            except Exception as exc2:      # noqa: BLE001 - try the next label
                log(f"  dispatched click also failed: {str(exc2)[:70]}")
                continue
        break

    if not saved:
        # Name the buttons that ARE there. Guessing at Save's wording has
        # cost several rounds; one line of output ends that for good.
        try:
            names = page.get_by_role("button").all_inner_texts()
            visible = [n.strip() for n in names if n.strip()][:25]
            log(f"  buttons on the page: {visible}")
        except Exception as exc:      # noqa: BLE001
            log(f"  (could not list buttons: {str(exc)[:80]})")
    if saved:
        # What the console said in response, before anything is reloaded.
        # The form holds every value, shows no validation error, reports
        # Save as clicked -- and the value is gone on reload. Something is
        # rejecting it, and a snackbar or toast is where the console says
        # so. Not looking there is why this has been guesswork.
        page.wait_for_timeout(2000)
        for sel in ('[role="alert"]', ".mat-mdc-snack-bar-label",
                    "simple-snack-bar", ".cdk-overlay-container"):
            try:
                loc = page.locator(sel)
                if loc.count() == 0:
                    continue
                text = " ".join(t.strip() for t in loc.all_inner_texts()
                                if t.strip())[:300]
                if text:
                    log(f"  console response ({sel}): {text!r}")
                    break
            except Exception:      # noqa: BLE001
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)
                continue

        # Reload and read it back. Every previous version of this step
        # reported on what it had attempted -- a form filled, a button
        # clicked -- and each time the probe disagreed. A save that did not
        # persist is the specific failure here, so it is the specific thing
        # to check.
        try:
            page.reload(wait_until="domcontentloaded")
            page.wait_for_timeout(4000)
            _open_chat_configuration_tab(page)
            back = _chat_field(page, "App name")
            value = (back.input_value() or "").strip() if back else ""
            if not value:
                log("  Save was clicked but the app name is empty on reload "
                    "-- the form did not persist")
                saved = False
            else:
                log(f"  verified after reload: app name is {value!r}")
        except Exception as exc:      # noqa: BLE001 - verification is a bonus
            log(f"  (could not verify the save: {str(exc)[:80]})")

    _save_chat_diagnostics(page, project, "after-save" if saved else "no-save-button")
    if not saved:
        return False, "filled the form but could not find/click Save"
    return True, f"configured a Chat app for {project}"


def main(argv: list[str] | None = None) -> int:
    """Run one console step on its own, for a tenant already set up.

    configure_chat_app has only ever been reachable from full_setup.py's
    own phase, which runs once per tenant. So a tenant whose Chat phase was
    skipped -- or whose setup died before the result was written, which is
    what happened here -- had no route back to it short of re-running the
    entire setup against a project that already exists.

    Measured on the live tenant: 46 finished users, 46 chat 404s, one per
    user, and 0 chat spaces across the whole corpus.
    """
    import argparse

    ap = argparse.ArgumentParser(description=main.__doc__)
    ap.add_argument("--configure-chat", action="store_true", required=True,
                    help="configure the Chat app for --project")
    ap.add_argument("--project", required=True)
    ap.add_argument("--admin", required=True, help="a super admin who can "
                    "SEE this project -- a console step run as an account "
                    "with no role on it fails as a selector error")
    ap.add_argument("--timeout", type=int, default=180)
    a = ap.parse_args(argv)

    # Never on the command line: argv is visible to every process on the box
    # via ps. full_setup passes it the same way.
    password = os.getenv("DWD_PASSWORD", "")
    if not password:
        print("set DWD_PASSWORD in the environment (never as an argument)")
        return 2

    ok, detail = configure_chat_app(a.admin, password, a.project,
                                    timeout=a.timeout)
    print(("ok: " if ok else "not configured: ") + detail)
    return 0 if ok else 1


if __name__ == "__main__":
    import sys

    sys.exit(main())
