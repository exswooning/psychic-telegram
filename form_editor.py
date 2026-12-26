"""
form_editor.py
==============
Fix, in each copied Form's own editor, what Google's Forms API cannot carry -- on the TARGET only:

  * a file-upload question (the API cannot create one): added back at its source place, with its title, required
    flag, file types, file count and size limit;
  * a line break in a question's title (the API refuses "Displayed text cannot contain newlines", so the rebuild
    made it a space): typed back with Shift+Enter;
  * an empty Form title (the API requires one, so the copy took the file name): cleared; the editor saves it empty
    and only shows the file name as a placeholder.

Done the way form_relink.py links Sheets: the target admin is made a writer of each Form by its owner (no email),
signs in to a browser and makes the changes; then each Form is read back through the Forms API, the admin's access
is removed and the Form's modified time put back. First done by hand on infinexcreation.com, 26 Dec 2026 (lesson 133).

  python form_editor.py --account 13            # dry run: what would change, Form by Form
  python form_editor.py --account 13 --apply
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys

log = logging.getLogger("form_editor")
STATUS = "EDITED"
KINDS = ("drive.form_upload_question", "drive.form_untitled", "drive.form_title")
UPLOAD = "fileUploadQuestion"
SIZES = {1048576: "1 MB", 10485760: "10 MB", 104857600: "100 MB", 1073741824: "1 GB", 10737418240: "10 GB"}
TYPES = {"DOCUMENT": "Document", "PRESENTATION": "Presentation", "SPREADSHEET": "Spreadsheet", "DRAWING": "Drawing",
         "PDF": "PDF", "IMAGE": "Image", "VIDEO": "Video", "AUDIO": "Audio"}


def _upload(item: dict) -> bool:
    return UPLOAD in ((item.get("questionItem") or {}).get("question") or {})


def plan(source: dict, target: dict) -> dict:
    """What the editor must change for the target Form to read as the source, from a fresh read of both."""
    s_items, t_items = source.get("items") or [], target.get("items") or []
    back = {i.get("title") for i in t_items if _upload(i)}
    uploads, prev = [], None
    for item in s_items:
        if _upload(item) and item.get("title") not in back:
            q = item["questionItem"]["question"]
            uploads.append({"after": prev, "title": item.get("title") or "", "required": bool(q.get("required")),
                            **{k: q[UPLOAD].get(k) for k in ("types", "maxFiles", "maxFileSize")}})
        prev = item.get("title") or prev
    t_titles = [i.get("title") or "" for i in t_items]
    breaks = [{"flat": " ".join(t.split()), "lines": t.splitlines()}
              for t in (i.get("title") or "" for i in s_items) if "\n" in t and " ".join(t.split()) in
              [x.strip() for x in t_titles]]
    clear = not ((source.get("info") or {}).get("title") or "").strip() and bool(((target.get("info") or {}).get("title")))
    return {"uploads": uploads, "breaks": breaks, "clear_title": clear}


def _empty(p: dict) -> bool:
    return not (p["uploads"] or p["breaks"] or p["clear_title"])


def candidates(db) -> list[dict]:
    """Forms the one-to-one check left with a difference only the editor fixes: (source user, source id, target id)."""
    import sqlite3
    seen, out = set(), []
    try:
        rows = db.conn.execute("SELECT source_user, item_id, detail, issue FROM verification_repair_queue "
                               "WHERE service='drive' AND state NOT IN ('RESOLVED','OUT_OF_SCOPE')").fetchall()
    except sqlite3.OperationalError:      # no check has queued a finding yet
        return []
    for user, item, detail, issue in rows:
        text = str(detail or "")
        if issue not in KINDS and "Form item" not in text and "file-upload question" not in text:
            continue
        sid = item or next(iter(re.findall(r"incomplete: ([-\w]{20,})", text)), None)
        tid = db.target_for_source_id(sid) if sid else None
        if sid and tid and (user, sid) not in seen:
            seen.add((user, sid))
            out.append({"user": user, "sourceForm": sid, "targetForm": tid})
    return out


def _question_box(page, title: str):
    boxes = page.get_by_role("textbox", name="Question")
    want = " ".join(title.split())
    for i in range(boxes.count()):
        if " ".join(boxes.nth(i).inner_text().split()) == want:
            return boxes, i
    raise RuntimeError(f"no question {title[:60]!r} in the editor")


def _edit_in_browser(admin: str, todo: list[dict], timeout: int = 900) -> list[str]:
    """Sign in as the target admin and make each Form's planned changes in its editor."""
    import dwd_helper
    from playwright.sync_api import sync_playwright
    done = []
    with sync_playwright() as p:
        opened = dwd_helper._open_dwd_console(p, True, timeout, url="https://admin.google.com/ac/home",
                                              ready_prefix="https://admin.google.com/", ready_text="Users")
        if opened is None:
            raise RuntimeError("could not sign in as the target admin")
        browser, page = opened
        try:
            for f in todo:
                page.goto(f"https://docs.google.com/forms/d/{f['targetForm']}/edit", wait_until="domcontentloaded",
                          timeout=120000)
                page.get_by_role("textbox", name="Form title").wait_for(timeout=60000)
                for up in f["plan"]["uploads"]:
                    if up["after"]:
                        boxes, i = _question_box(page, up["after"])
                        boxes.nth(i).click()
                    page.get_by_role("button", name="Add question").first.click()
                    page.wait_for_timeout(2000)
                    boxes = page.get_by_role("textbox", name="Question")
                    (boxes.nth(i + 1) if up["after"] else boxes.first).click()
                    page.keyboard.type(up["title"])
                    page.get_by_role("listbox", name="Question types").click()
                    page.get_by_role("option", name=re.compile("File upload", re.I)).last.click()
                    page.get_by_role("button", name="Continue").click(timeout=30000)     # uploads go to the owner's Drive
                    page.wait_for_timeout(1500)
                    types = [TYPES[t] for t in (up.get("types") or ["ANY"]) if t in TYPES]
                    if types:
                        page.get_by_role("checkbox", name="Allow only specific file types").last.click()
                        for t in types:
                            page.get_by_role("checkbox", name=t, exact=True).last.click()
                    if up.get("maxFiles"):
                        page.get_by_role("listbox", name="Maximum number of files").click()
                        page.get_by_role("option", name=str(up["maxFiles"]), exact=True).last.click()
                    if up.get("maxFileSize") and int(up["maxFileSize"]) in SIZES:
                        page.get_by_role("listbox", name="Maximum file size").click()
                        page.get_by_role("option", name=SIZES[int(up["maxFileSize"])]).last.click()
                    req = page.get_by_role("checkbox", name="Required").last
                    if (req.get_attribute("aria-checked") == "true") != up["required"]:
                        req.click()
                    page.wait_for_timeout(2000)
                for b in f["plan"]["breaks"]:
                    boxes, i = _question_box(page, b["flat"])
                    boxes.nth(i).click()
                    page.keyboard.press("Meta+A")
                    for n, line in enumerate(b["lines"]):
                        if n:
                            page.keyboard.press("Shift+Enter")
                        page.keyboard.type(line)
                if f["plan"]["clear_title"]:
                    page.get_by_role("textbox", name="Form title").click()
                    page.keyboard.press("Meta+A")
                    page.keyboard.press("Backspace")
                page.get_by_role("textbox", name="Form description").click()     # leave the field, so it saves
                page.wait_for_timeout(6000)
                done.append(f["targetForm"])
            return done
        except Exception:
            page.screenshot(path=_dump("form-editor-failed.png"), full_page=True)
            raise
        finally:
            browser.close()


def _dump(name: str) -> str:
    from dwd_helper import dump_path
    return dump_path(name)


def edit(auth, db, settings, apply: bool, run_script=_edit_in_browser) -> dict:
    report = {"forms": [], "edited": [], "errors": []}
    for c in candidates(db):
        owner = db.resolve_identity(c["user"]) or c["user"]
        try:
            s = auth.api("source", "forms", c["user"]).forms().get(formId=c["sourceForm"]).execute()
            t = auth.api("target", "forms", owner).forms().get(formId=c["targetForm"]).execute()
        except Exception as exc:      # noqa: BLE001 - one unreadable Form never stops the rest
            report["errors"].append(f"{c['targetForm']}: not read ({str(exc)[:120]})")
            continue
        p = plan(s, t)
        if not _empty(p):
            report["forms"].append({**c, "owner": owner, "plan": p})
    todo = report["forms"]
    if not apply or not todo:
        return report
    from scope_guard import _console_login
    login = _console_login(settings, "target")
    admin = (login.get("DWD_EMAIL") or "").lower()
    if not admin:
        raise RuntimeError(f"no kept admin login on {settings.target_domain} -- set one up first")
    held = []                      # (owner drive, file id, permission id, modifiedTime)
    try:
        for f in todo:
            drv = auth.target_drive(f["owner"])
            was = drv.files().get(fileId=f["targetForm"], fields="modifiedTime", supportsAllDrives=True).execute()
            perm = drv.permissions().create(fileId=f["targetForm"], sendNotificationEmail=False, supportsAllDrives=True,
                                            body={"type": "user", "role": "writer", "emailAddress": admin},
                                            fields="id").execute()
            held.append((drv, f["targetForm"], perm["id"], was["modifiedTime"]))
        os.environ.update(login)
        report["browser"] = run_script(admin, todo)
        for f in todo:
            s = auth.api("source", "forms", f["user"]).forms().get(formId=f["sourceForm"]).execute()
            t = auth.api("target", "forms", f["owner"]).forms().get(formId=f["targetForm"]).execute()
            left = plan(s, t)
            if _empty(left):
                db.log_audit(f["user"], f["sourceForm"], "form_editor", STATUS,
                             f"{STATUS}: target form {f['targetForm']}: " + json.dumps(
                                 {k: len(v) if isinstance(v, list) else v for k, v in f["plan"].items()}))
                report["edited"].append(f["targetForm"])
            else:
                report["errors"].append(f"{f['targetForm']}: still to change after the editor: {json.dumps(left)[:200]}")
    finally:
        for drv, fid, perm, was in held:
            try:
                drv.permissions().delete(fileId=fid, permissionId=perm, supportsAllDrives=True).execute()
                drv.files().update(fileId=fid, body={"modifiedTime": was}, supportsAllDrives=True).execute()
            except Exception as exc:      # noqa: BLE001 - every file gets its own attempt
                report["errors"].append(f"{fid}: admin access or time not restored: {exc}")
    return report


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    from auth import AuthManager
    from config import Settings
    from db import MigrationDB
    st = Settings(account_id=a.account)
    out = edit(AuthManager(st), MigrationDB(st.db_path), st, a.apply)
    for f in out["forms"]:
        print(f["user"], f["sourceForm"], "->", f["targetForm"], json.dumps(f["plan"])[:300])
    print(json.dumps({k: v for k, v in out.items() if k != "forms"}, indent=1))
    sys.exit(1 if out["errors"] else 0)
