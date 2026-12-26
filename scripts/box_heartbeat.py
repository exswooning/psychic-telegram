#!/usr/bin/env python3
"""box_heartbeat.py -- notice from OUTSIDE the box when the box itself is gone (lessons.md row 85).

Everything that watches Bitport (run_watch, oversight, monitor/watch.py's feed) runs on the box, so a box that is
off, asleep or off the network says nothing: l3novo was unreachable for two days (21-23 Dec 2026) before anyone
looked. Run this every few minutes from another machine (the operator's Mac via launchd, any VPS via cron):

    BOX_URL=tcp://100.79.158.38:22 python3 scripts/box_heartbeat.py      # default: the box's SSH over Tailscale

BOX_URL is tcp://host:port (the box is up: its SSH answers; the API listens on localhost only) or an http(s)
URL (an API reachable from here: a 401/404 still counts as up).

After DOWN_AFTER_MIN (15) minutes of failed checks it says so once, and once more when the box answers again.
It tells through notify.py's channels (INCIDENT_NTFY_TOPIC for a phone push, INCIDENT_WEBHOOK_URL,
INCIDENT_GITHUB_REPO) and, on a Mac with none configured, a desktop notification. State: STATE_FILE (default
~/.bitport-heartbeat.json). Standard library only; nothing on the box changes.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import socket
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def check(url: str, timeout: float = 10.0) -> bool:
    if url.startswith("tcp://"):
        host, _, port = url[len("tcp://"):].rpartition(":")
        try:
            with socket.create_connection((host, int(port)), timeout=timeout):
                return True
        except OSError:
            return False
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:      # noqa: S310 - operator-set URL
            return r.status < 500
    except urllib.error.HTTPError as exc:
        return exc.code < 500          # a 401/404 still means the box and its API are up
    except Exception:      # noqa: BLE001 - unreachable is the answer
        return False


def decide(state: dict, ok: bool, now: float, down_after: float) -> tuple[dict, str | None]:
    """(new state, what to tell or None). Tells once when the box has been down `down_after` seconds, once when back."""
    state = dict(state)
    if ok:
        told_down = state.get("toldDown")
        since = state.get("downSince")
        state.update(downSince=None, toldDown=False, lastOk=now)
        if told_down and since:
            return state, f"The box answers again, after {(now - since) / 60:.0f} min down."
        return state, None
    state.setdefault("downSince", None)
    if not state["downSince"]:
        state["downSince"] = now
    if not state.get("toldDown") and now - state["downSince"] >= down_after:
        state["toldDown"] = True
        last = state.get("lastOk")
        seen = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(last)) if last else "never by this checker"
        return state, (f"The box has not answered for {(now - state['downSince']) / 60:.0f} min (last answered: {seen}). "
                       "Check its power and network; nothing on it is watching runs while it is gone.")
    return state, None


def tell(title: str, message: str, severity: str) -> None:
    import notify
    sent = [r for r in notify.send(title, message, severity) if r.get("ok")]
    if not sent and sys.platform == "darwin":
        subprocess.run(["osascript", "-e", f"display notification {json.dumps(message)} with title {json.dumps(title)}"],
                       check=False, timeout=10)
    print(f"{title}: {message}", flush=True)


def main() -> int:
    url = os.getenv("BOX_URL", "tcp://100.79.158.38:22")
    path = os.path.expanduser(os.getenv("STATE_FILE", "~/.bitport-heartbeat.json"))
    try:
        state = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    ok = check(url)
    state, message = decide(state, ok, time.time(), float(os.getenv("DOWN_AFTER_MIN", "15")) * 60)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    if message:
        tell("Bitport box " + ("is back" if ok else "is down"), message, "info" if ok else "error")
    return 0


if __name__ == "__main__":
    sys.exit(main())
