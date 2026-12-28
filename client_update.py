"""The client's WhatsApp update (operator, 11 Dec 2026): where the migration stands, what could not be moved, and
the steps that give the client full access again. Every few hours (a timer) and on request.

Built from the account's own ledger with what the client already sees: status_view (progress in plain words, no
internals) and client_report (each open item and what to do). Sent only to the numbers in the account's
root-only recipients file; never to anyone else -- the owner messages it lists are for the client to send.

WhatsApp Cloud API (Meta). /etc/bitport/whatsapp.env (root, 600): WHATSAPP_TOKEN, WHATSAPP_PHONE_ID, and
WHATSAPP_TEMPLATE (+ WHATSAPP_TEMPLATE_LANG, default en): an approved template with one body variable. Outside
the 24-hour window a business may only send a template, so the scheduled update is the template with a one-line
summary ("Reply STATUS for details"); the full text goes as a plain message, which WhatsApp delivers only inside
that window -- after the client wrote, e.g. replied STATUS. /etc/bitport/clients/<account>.whatsapp: one
number per line, international format.

  python client_update.py --account-id 11                 # print the full update (and the summary)
  python client_update.py --account-id 11 --send summary  # the template, to every recipient
  python client_update.py --account-id 11 --send full     # the full text (inside the 24-hour window)
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import sqlite3
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

ENV_FILE = os.getenv("BITPORT_WHATSAPP_ENV", "/etc/bitport/whatsapp.env")
RECIPIENTS = os.getenv("BITPORT_CLIENTS_DIR", "/etc/bitport/clients") + "/{account}.whatsapp"
MAX_CHARS = 4000          # WhatsApp takes 4,096 in one text message
SHOWN = 5                 # owners named per kind; the rest are counted
NPT = timezone(timedelta(hours=5, minutes=45))


def _gb(n) -> str:
    return f"{int(n or 0) / 1e9:.1f} GB"


def outsider_lines(conn) -> list[str]:
    """What people outside the organisation shared with the users, and how each reaches the new account."""
    by = collections.defaultdict(lambda: collections.defaultdict(lambda: [0, 0, set()]))
    for status, detail in conn.execute("SELECT status, error_message FROM audit_log WHERE item_type='outsider_access'"):
        try:
            d = json.loads(detail or "{}")
        except ValueError:
            d = {}
        row = by[status][d.get("owner") or "an outside owner"]
        row[0] += 1
        row[1] += int(d.get("bytes") or 0)
        row[2].add(d.get("grantee") or "the new account")
    out = []
    if by.get("GRANTED"):
        n = sum(r[0] for r in by["GRANTED"].values())
        out.append(f"• {n} shared item(s) are now shared with the new accounts directly. Nothing to do.")
    for owner, (n, b, who) in sorted(by.get("LINK_ACCESS", {}).items()):
        out.append(f"• {owner}: {n} item(s) ({_gb(b)}) open through a shortcut in My Drive of {', '.join(sorted(who))}. "
                   "They stay the owner's and open while the owner keeps link sharing on. For lasting access: ask the "
                   f"owner to share them with {', '.join(sorted(who))}.")
    for status, why in (("OWED_STORAGE", "too big for your Google storage"),
                        ("ASK_OWNER", "only the owner can share them"), ("FAILED", "the owner's organisation refused the share")):
        # The biggest owners by name, the rest as a count: a WhatsApp message is not the full report.
        owners = sorted(by.get(status, {}).items(), key=lambda kv: (-kv[1][1], -kv[1][0], kv[0]))
        for owner, (n, b, who) in owners[:SHOWN]:
            fix = (f"ask {owner} to share them with {', '.join(sorted(who))}, or add storage (e.g. Business Standard) "
                   "and reply COPY" if status == "OWED_STORAGE" else f"ask {owner} to share them with {', '.join(sorted(who))}")
            out.append(f"• {owner}: {n} item(s) ({_gb(b)}) not available yet: {why}. To fix: {fix}.")
        if len(owners) > SHOWN:
            rest = owners[SHOWN:]
            out.append(f"• {len(rest)} more owner(s), {sum(r[1][0] for r in rest)} item(s), {_gb(sum(r[1][1] for r in rest))}: "
                       f"{why}. Same fix; each owner and item is in the full report.")
    return out


def running(account_id: int) -> bool:
    import job_admission
    return any(r.get("account_id") == account_id for r in job_admission.list_active())


def build(conn, db, domains: tuple[str, str], now: datetime | None = None, approved_at=None, runs=(),
          active: bool = True) -> tuple[str, str]:
    """(full text, one-line summary)."""
    import client_report
    import status_view
    now = now or datetime.now(timezone.utc)
    st = status_view.build(db, runs=runs, approved_at=approved_at, domains=domains, now=now, active=active)
    rep = client_report.collect(conn, domains[1])
    a, c = st["accounts"], st["counts"]
    lines = [f"*Migration update: {domains[0]} → {domains[1]}*", now.astimezone(NPT).strftime("%-d %b, %-I:%M %p NPT"),
             "", st["headline"]["text"],
             f"Migrated so far: {c['files']:,} files, {c['folders']:,} folders"
             + (f", {c['emails']:,} emails" if c["emails"] else " (email is counted once each mailbox is checked)") + ". "
             f"People finished: {a['moved']} of {a['total']}.", ""]
    for s in st["stages"]:
        mark = {"done": "✅", "running": "⏳"}.get(s["state"], "•")
        lines.append(f"{mark} {s['title']}: {s['done']} of {s['total']}")
    todo = outsider_lines(conn)
    # key, title, the column that says what to do (client_report.SECTIONS)
    for key, title, col in (("not_copied", "Files not copied", 4), ("gmail", "Gmail settings to set again", 3),
                            ("forms", "Forms to finish by hand", 2), ("no_service", "Services an account does not have", 2)):
        rows = rep.get(key) or []
        if rows:
            todo.append(f"• {title}: {len(rows)}. " + " | ".join(f"{r[1]}: {r[col]}" for r in rows[:3])
                        + (" …" if len(rows) > 3 else ""))
    for u in st["attention"]:
        todo.append(f"• {u['user']}: {u['note']}")
    lines += ["", "*Not migrated yet, and what to do:*"] + (todo or ["• Nothing so far."])
    if st["headline"]["state"] in ("all_moved", "approved"):
        lines += ["", "*No tool can migrate these:*"] + [f"• {k}: {v}" for k, v in client_report.NOT_BY_ANY_TOOL]
    lines += ["", "Reply STATUS any time for this update. The full report (every item with its link) is ready on request."]
    text = "\n".join(lines)
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS - 60].rsplit("\n", 1)[0] + "\n… (shortened: the full report has every item)"
    owed = conn.execute("SELECT COUNT(*) FROM audit_log WHERE item_type='outsider_access' AND status IN "
                        "('OWED_STORAGE','ASK_OWNER','FAILED')").fetchone()[0] + sum(
        len(rep.get(k) or []) for k in ("not_copied", "gmail", "forms", "no_service"))
    summary = (f"{st['headline']['text']} {c['files']:,} files" + (f" and {c['emails']:,} emails" if c["emails"] else "") + " migrated; "
               f"{a['moved']} of {a['total']} people finished; {owed} item(s) need your action. Reply STATUS for details.")
    return text, summary


def _env() -> dict:
    out = {}
    with open(ENV_FILE, encoding="utf-8") as fh:
        for line in fh:
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.strip().split("=", 1)
                out[k.strip()] = v.strip()
    return out


def recipients(account_id: int) -> list[str]:
    try:
        with open(RECIPIENTS.format(account=account_id), encoding="utf-8") as fh:
            return [n.strip().lstrip("+").replace(" ", "") for n in fh if n.strip() and not n.startswith("#")]
    except FileNotFoundError:
        return []


def payload(to: str, kind: str, text: str, summary: str, env: dict) -> dict:
    if kind == "full":
        return {"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": text}}
    return {"messaging_product": "whatsapp", "to": to, "type": "template", "template": {
        "name": env["WHATSAPP_TEMPLATE"], "language": {"code": env.get("WHATSAPP_TEMPLATE_LANG", "en")},
        "components": [{"type": "body", "parameters": [{"type": "text", "text": summary[:1000]}]}]}}


def send(account_id: int, kind: str, text: str, summary: str, post=None, only: str | None = None) -> list[str]:
    """Send to every recipient of this account (or `only` that one); one line per number, never the token."""
    env = _env()
    to_all = [n for n in recipients(account_id) if only is None or n == only]
    if not to_all:
        return [f"no recipients: {RECIPIENTS.format(account=account_id)} is empty or missing"]
    url = f"https://graph.facebook.com/v21.0/{env['WHATSAPP_PHONE_ID']}/messages"

    def _post(body):
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={
            "Authorization": f"Bearer {env['WHATSAPP_TOKEN']}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"{}")
    post = post or _post
    out = []
    for to in to_all:
        try:
            r = post(payload(to, kind, text, summary, env))
            out.append(f"...{to[-4:]}: sent {((r.get('messages') or [{}])[0]).get('id', '')}")
        except Exception as exc:      # noqa: BLE001 - one number failing never stops the rest
            out.append(f"...{to[-4:]}: FAILED {str(exc)[:160]}")
    return out


def verify_signature(body: bytes, header: str | None, secret: str) -> bool:
    """Meta signs every webhook call: X-Hub-Signature-256 = sha256=HMAC(app secret, raw body)."""
    import hashlib
    import hmac
    if not (header and secret and header.startswith("sha256=")):
        return False
    return hmac.compare_digest(header[7:], hmac.new(secret.encode(), body, hashlib.sha256).hexdigest())


def account_of(number: str) -> int | None:
    """The account whose recipients file lists this number (a client asks only about their own migration)."""
    import glob
    for path in glob.glob(RECIPIENTS.format(account="*")):
        try:
            acc = int(os.path.basename(path).split(".")[0])
        except ValueError:
            continue
        if number in recipients(acc):
            return acc
    return None


def asked(payload: dict) -> list[tuple[int, str]]:
    """(account, number) for each text 'STATUS' from a registered number in a webhook payload; others are ignored."""
    out = []
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            for m in (change.get("value") or {}).get("messages") or []:
                body = ((m.get("text") or {}).get("body") or "").strip().lower()
                number = (m.get("from") or "").lstrip("+")
                acc = account_of(number) if body in ("status", "update", "status?") else None
                if acc is not None:
                    out.append((acc, number))
    return out


def answer(account_id: int, number: str) -> list[str]:
    """The full update, to the one number that asked (it just wrote: inside the 24-hour window)."""
    import accounts_auth
    from config import Settings
    from db import MigrationDB
    st = Settings(account_id=account_id)
    db = MigrationDB(st.db_path)
    try:
        conn = sqlite3.connect(f"file:{st.db_path}?mode=ro", uri=True)
        domains = tuple((accounts_auth.get_tenant_config(account_id, s) or {}).get("domain") or "" for s in ("source", "target"))
        text, summary = build(conn, db, domains, active=running(account_id))
        return send(account_id, "full", text, summary, only=number)
    finally:
        db.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account-id", type=int, required=True)
    ap.add_argument("--send", choices=("summary", "full"))
    args = ap.parse_args(argv)
    import accounts_auth
    from config import Settings
    from db import MigrationDB
    st = Settings(account_id=args.account_id)
    db = MigrationDB(st.db_path)
    conn = sqlite3.connect(f"file:{st.db_path}?mode=ro", uri=True)
    try:
        import lifecycle
        approved = lifecycle.state(args.account_id).get("approved_at")
    except Exception:      # noqa: BLE001 - no lifecycle record: not approved
        approved = None
    domains = tuple((accounts_auth.get_tenant_config(args.account_id, s) or {}).get("domain") or "" for s in ("source", "target"))
    text, summary = build(conn, db, domains, approved_at=approved, active=running(args.account_id))
    if not args.send:
        print(text + "\n\n--- summary (template) ---\n" + summary)
        return 0
    for line in send(args.account_id, args.send, text, summary):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
