"""
admin_console_apps.py -- the app lists only the Admin console shows. Read-only.

Google has no API listing the apps that use Google as their login (custom SAML apps), the Marketplace apps an
admin installed for everyone, or the full "accessed apps" list behind API controls -- but the admin sees all
three in the console. This signs in as the tenant's admin with the same unattended sign-in every console tool
here uses (dwd_helper._open_dwd_console, the login setup kept, never one tenant's login on another's console)
and reads each page's table rows. It clicks nothing but navigation.

Each page is read on its own: a page Google moved or renamed comes back as {"error": ...} and the others still
stand. The tables are read as row text, not by CSS class, because the console's class names change weekly.

  python admin_console_apps.py --account-id 11 --side source
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

PAGES = {
    # Web and mobile apps: custom SAML apps (Google as the login) and the pre-integrated ones.
    "web_and_mobile": "https://admin.google.com/ac/apps/unified",
    # Security > API controls > Manage third-party app access > Accessed apps: every app people allowed.
    "accessed": "https://admin.google.com/ac/owl/list?tab=apps",
    # Security > API controls > Configured apps: the ones the admin trusted, limited or blocked.
    "configured": "https://admin.google.com/ac/owl/list?tab=configuredApps",
    # Google Workspace Marketplace apps installed by the admin.
    "marketplace": "https://admin.google.com/ac/apps/gmail/marketplace/appslist",
}
_HEADER = {"name", "app name", "select all"}
_PAGER = re.compile(r"^(rows per page|\d+\s*[-\u2013]\s*\d+\s+of\s+\d+|no (apps|results))", re.I)


def rows_from_texts(texts: list[str]) -> list[list[str]]:
    """Table rows' inner text -> cells. Drops the header, empty rows and the pager line."""
    out = []
    for t in texts:
        cells = [c.strip() for c in t.replace("\t", "\n").split("\n") if c.strip()]
        if not cells:
            continue
        if cells[0].lower() in _HEADER or (len(cells) == 1 and _PAGER.match(cells[0])):
            continue
        out.append(cells)
    return out


def _read_page(page, url: str, wait_ms: int = 8000) -> list[list[str]] | dict:
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(wait_ms)
    if not page.url.startswith("https://admin.google.com/") or "404" in (page.title() or ""):
        return {"error": f"landed on {page.url[:120]}"}
    texts = page.locator('[role="row"], tr').all_inner_texts()
    return rows_from_texts(texts)


def read(settings, side: str, timeout: int = 600, headful: bool = False) -> dict:
    import dwd_helper
    import scope_guard
    from playwright.sync_api import sync_playwright
    login = scope_guard._console_login(settings, side)
    if not login:
        return {"error": f"no kept admin login for the {side} on its own domain; run setup with keep_login"}
    email = next(v for k, v in login.items() if k.startswith("DWD_EMAIL"))
    pw = next(v for k, v in login.items() if k.startswith("DWD_PASSWORD"))
    saved = {k: os.environ.get(k) for k in ("DWD_EMAIL", "DWD_PASSWORD")}
    os.environ["DWD_EMAIL"], os.environ["DWD_PASSWORD"] = email, pw
    out: dict = {"admin": email}
    p = sync_playwright().start()
    try:
        opened = dwd_helper._open_dwd_console(p, headful, timeout, url="https://admin.google.com/",
                                              ready_prefix="https://admin.google.com/", ready_text="Directory")
        if opened is None:
            return {"error": f"could not sign in to the console as {email} (Google may want a phone tap)"}
        browser, page = opened
        for name, url in PAGES.items():
            try:
                out[name] = _read_page(page, url)
            except Exception as exc:  # noqa: BLE001 -- one page must not lose the others
                out[name] = {"error": str(exc)[:160]}
        browser.close()
    finally:
        p.stop()
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account-id", type=int)
    ap.add_argument("--side", choices=["source", "target"], default="source")
    ap.add_argument("--timeout", type=int, default=600)
    a = ap.parse_args(argv)
    from config import Settings
    st = Settings(account_id=a.account_id) if a.account_id is not None else Settings()
    res = read(st, a.side, a.timeout)
    for name, rows in res.items():
        if name == "admin":
            continue
        if isinstance(rows, dict):
            print(f"{name}: {rows['error']}")
            continue
        print(f"{name}: {len(rows)} app(s)")
        for r in rows:
            print("  " + " | ".join(r[:4]))
    aid = a.account_id if a.account_id is not None else getattr(st, "account_id", None) or "default"
    d = os.path.join("logs", "reports", str(aid))
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"console-apps-{a.side}.json"), "w") as f:
        json.dump(res, f, indent=1)
    return 0 if "error" not in res else 2


if __name__ == "__main__":
    sys.exit(main())
