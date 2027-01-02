"""Each user signs in once, so a source with no admin can still be migrated (SOURCE_AUTH=user).

For a tenant bought from a vendor who keeps the admin, or for personal accounts: each user opens one link, signs
in to Google as themselves and presses Allow. Bitport keeps that user's own token (oauth_store.save_user, mode
0600 beside the account's keys) and reads only that user's data with it; the target is written as before.

The app is the source organisation's own OAuth client: an Internal app in a Cloud project of that org (any
non-admin user who may create a project can make one; no Google verification, no 100-user cap), saved as
`user_oauth_client` (keys/<id>/user-oauth-client.json). The sign-in asks for USER_SIGNIN_SCOPES only. Get started
says how to make that file, step by step (migration-webui/src/components/SigninFile.tsx, lesson 234).

    python user_signin.py serve [--port 8765]     # the page users open; tokens land as they sign in
    python user_signin.py links                   # a link per user of the identity map, to send out
    python user_signin.py status                  # who has signed in, and whether each token still works
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import os
import secrets
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import domain_guard

CALLBACK = "/oauth/user-callback"
# Bitport's API serves the same sign-in (api_server: /api/v2/signin), so a public address that proxies only /api/v2/* works.
API_CALLBACK = "/api/v2/signin/callback"
CLIENT_FILE = "user-oauth-client.json"
NEVER, AGAIN = "has not signed in yet", "has to open their sign-in link again"
DIRECTORY = "https://www.googleapis.com/auth/directory.readonly"
LISTED_SEC = 600
_LISTED: dict[tuple, tuple[float, dict[str, str]]] = {}
_LISTING = threading.Lock()
log = logging.getLogger(__name__)


def _client(settings) -> dict:
    with open(settings.user_oauth_client, encoding="utf-8") as fh:
        return json.load(fh)


def return_address() -> str:
    """Where Google sends a person back to after their sign-in, on Bitport's public address; "" when it has none. The app
    must hold exactly this."""
    origin = (os.getenv("BITPORT_SIGNIN_ORIGIN") or os.getenv("BITPORT_CLIENT_ORIGIN") or "").strip().rstrip("/")
    return origin and origin + API_CALLBACK


def _redirect(cfg: dict) -> str:
    uris = [u for u in _section(cfg).get("redirect_uris", []) if u.endswith((API_CALLBACK, CALLBACK))]
    if not uris:
        raise ValueError(f"the OAuth client has no redirect URI ending in {API_CALLBACK} or {CALLBACK}")
    return sorted(uris, key=lambda u: (u != return_address(), not u.endswith(API_CALLBACK)))[0]


def check_client(cfg: dict) -> str:
    """Why an uploaded OAuth client cannot serve the sign-in, or '' when it can. Google gives the secret only once, when the
    client is made, so a file without the return address is made again rather than corrected."""
    sec, ours = _section(cfg), return_address()
    if not sec.get("client_id") or not sec.get("client_secret"):
        return ("This is not the sign-in file: it has no client_id and client_secret. Google offers it only once, in the window "
                "that opens when the client is made. Make a new client and download its file there.")
    uris = [u for u in sec.get("redirect_uris", []) if u.endswith((API_CALLBACK, CALLBACK))]
    fits = ours in uris if ours else bool(uris)
    if not fits and not any("//localhost" in u for u in uris):      # localhost: a test on this computer
        return ("This sign-in file does not hold Bitport's return address, so nobody could come back from Google. Make a new "
                f"client with exactly this address under Authorized redirect URIs: {ours or '(address)' + API_CALLBACK}")
    return ""


def people(settings) -> list[dict]:
    """Everyone who should sign in (the identity map) and everyone who has, with when, whether Google still accepts it, and how
    far each one's migration is: None for who signed in and is not in it yet."""
    import oauth_store
    from db import MigrationDB
    done, refused = (set(oauth_store.signed_in(settings.user_token_dir, end)) for end in (".json", oauth_store.REFUSED))
    try:
        known = {r["source_email"].lower(): r["status"] for r in MigrationDB(settings.db_path).all_identities()
                 if r["entity_type"] in ("user", "left")}
    except Exception:          # noqa: BLE001 - no ledger yet: only who signed in
        known = {}
    out = []
    for who in sorted(done | refused | set(known)):
        data = oauth_store.load_user(settings.user_token_dir, who) if who in done else None
        out.append({"user": who, "signedIn": bool(data), "again": who in refused - done, "since": (data or {}).get("obtained"),
                    "status": known.get(who)})
    return out


def address_of(person: dict) -> str:
    """The main address of somebody the People API tells of, "" when it gives none."""
    mails = person.get("emailAddresses") or [{}]
    return (next((m.get("value") or "" for m in mails if (m.get("metadata") or {}).get("primary")), "")
            or mails[0].get("value") or "").lower()


def colleagues(settings, auth=None, fresh: bool = False) -> dict[str, str]:
    """{address: full name} of everybody with an account in the old Workspace, as somebody who signed in and allowed it sees its
    directory. Without an administrator nothing else says who is still missing, or which Ram Sharma wrote a comment.

    {} is "not known", never "nobody": where a Workspace keeps its directory from apps, Google answers with an empty list, not
    with an error (measured 1 Jan 2027). Accounts switched off or hidden there are not in it. Read again after ten minutes."""
    import oauth_store
    from pagination import next_page_token
    where, ours = settings.user_token_dir, "@" + settings.source_domain.lower()
    with _LISTING:
        kept = _LISTED.get((where, ours))
        if kept and not fresh and time.monotonic() - kept[0] < LISTED_SEC:
            return kept[1]
        allowed = [who for who in oauth_store.signed_in(where)
                   if DIRECTORY in ((oauth_store.load_user(where, who) or {}).get("scopes") or [])]
        if not allowed:
            return {}      # nobody to ask, and nothing to remember: the next to sign in may be the one
        if auth is None:
            from auth import AuthManager
            auth = AuthManager(settings)
        out: dict[str, str] = {}
        for who in allowed[:5]:      # one is enough; the next only where this one's sign-in ended, or sees nothing
            token, seen = None, set()
            try:
                while True:
                    page = auth.source_people(who).people().listDirectoryPeople(
                        readMask="names,emailAddresses", sources=["DIRECTORY_SOURCE_TYPE_DOMAIN_PROFILE"], pageSize=1000,
                        pageToken=token).execute(num_retries=3)
                    out.update({a: ((p.get("names") or [{}])[0].get("displayName") or "").strip()
                                for p in page.get("people", []) if (a := address_of(p)).endswith(ours)})
                    token = next_page_token(page, token, seen, "Old Workspace's directory")
                    if not token:
                        break
            except Exception as exc:      # noqa: BLE001 - half a list would call the other half's namesakes unique
                log.warning("who works at %s could not be read as %s: %s", ours[1:], who, str(exc)[:200])
                out = {}
            if out:
                break
        _LISTED[where, ours] = (time.monotonic(), out)
        return out


def everybody(settings, fresh: bool = False) -> tuple[list[dict], bool]:
    """(people(), with who has an account there and never opened the link; whether Google says who those are)."""
    there, rows = colleagues(settings, fresh=fresh), people(settings)
    rows += [{"user": who, "signedIn": False, "again": False, "since": None, "status": None}
             for who in set(there) - {r["user"] for r in rows}]
    return sorted(rows, key=lambda r: r["user"]), bool(there)


def tried(settings, only: str = "") -> dict[str, tuple[str | None, str]]:
    """Every kept sign-in (`only`: this one), asked of Google: {address it is kept under: ("", the account's address today) while it works,
    (AGAIN, Google's words) once it does not, (None, why) when Google did not say}. People end one in their Google account or
    with a new password; whoever runs the old Workspace, for everybody at once. Who has to sign in again counts as not signed
    in from here on (oauth_store)."""
    import oauth_store
    from concurrent.futures import ThreadPoolExecutor
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    where = settings.user_token_dir

    def one(who: str, ending: str) -> tuple[str | None, str]:
        try:
            data = oauth_store.load_user(where, who, ending) or {}
            creds = oauth_store.credentials_from_dict(data)
            creds.refresh(Request())
        except Exception as exc:      # noqa: BLE001 - Google's answer IS the result
            if not isinstance(exc, RefreshError) or exc.retryable:
                log.warning("whether the sign-in of %s still works could not be asked: %s", who, str(exc)[:200])
                return None, str(exc)[:200]
            if ending != oauth_store.REFUSED and data == oauth_store.load_user(where, who):      # not signed in again meanwhile
                oauth_store.set_aside(where, who, True)
                log.warning("%s %s: %s", who, AGAIN, str(exc)[:200])
            return AGAIN, str(exc)[:200]
        if ending == oauth_store.REFUSED:
            oauth_store.set_aside(where, who, False)
        # Each renewal brings an ID token that names the account as it is called now (measured 1 Jan 2027).
        said = _claims({"id_token": creds.id_token}) if creds.id_token else {}
        return "", (said.get("email") or who).lower()
    asks = {who: end for end in (oauth_store.REFUSED, ".json") for who in oauth_store.signed_in(where, end) if only in ("", who)}
    with ThreadPoolExecutor(max_workers=8) as pool:
        return dict(zip(asks, pool.map(one, asks, asks.values())))


def over(settings) -> bool:
    """Nobody in an old Workspace without an administrator can be read: every sign-in has ended, or there is none yet."""
    import oauth_store
    return getattr(settings, "source_auth", "admin") == "user" and not oauth_store.signed_in(settings.user_token_dir)


def nobody(settings) -> str:
    """Why nothing can be compared with such an old Workspace now, "" when it can. Google is asked. A check that can read nobody
    would put "not read" in the place of everything the last one found."""
    if getattr(settings, "source_auth", "admin") == "user":
        tried(settings)
    return ("nobody's sign-in to the old Workspace works any more, so there is nothing to compare with. What the last check found "
            "stands") if over(settings) else ""


def link(settings, user: str = "") -> str:
    """The page that takes this person to Google's sign-in."""
    origin = os.getenv("BITPORT_SIGNIN_ORIGIN", "").rstrip("/") or _redirect(_client(settings)).split("/api/v2/", 1)[0].split("/oauth/", 1)[0]
    return f"{origin}/api/v2/signin?account={settings.account_id}" + (f"&u={urllib.parse.quote(user)}" if user else "")


def _section(cfg: dict) -> dict:
    return cfg.get("web") or cfg.get("installed") or {}


def start(settings, cfg: dict, redirect: str, login_hint: str = "") -> tuple[str, str, str]:
    """(Google's consent URL, state, PKCE verifier). Offline + consent, so a refresh token always comes back."""
    import base64
    import hashlib
    from config import USER_SIGNIN_OPTIONAL_SCOPES, USER_SIGNIN_SCOPES
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    # After a domain switch there, a link sent before it names the former address. And where nobody could be asked what the old
    # Workspace is called now, Bitport made that name up (domain_rename.watch): Google then offers every work account, and finish()
    # knows them again (lesson 283).
    lost = over(settings) and any(r["applied_at"] and r["side"] == "source" and r["to_domain"] == settings.source_domain
                                  for r in domain_guard.renames())
    q = {"client_id": _section(cfg)["client_id"], "redirect_uri": redirect, "response_type": "code",
         "scope": " ".join(USER_SIGNIN_SCOPES + USER_SIGNIN_OPTIONAL_SCOPES), "access_type": "offline", "prompt": "consent", "state": state,
         "code_challenge": challenge, "code_challenge_method": "S256", "hd": "*" if lost else settings.source_domain or ""}
    if login_hint and not lost:
        q["login_hint"] = domain_guard.since_switch(login_hint, "source")
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(q), state, verifier


def _claims(tok: dict) -> dict:
    """Who signed in, from the ID token beside the access token: Google's own answer to this request, so its signature needs
    no check. Gmail was asked instead until 31 Dec 2026, and with Gmail switched off in the app's project nobody could sign in
    (lesson 234). `hd` is there for a Workspace account only."""
    import base64
    part = tok["id_token"].split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def finish(settings, cfg: dict, redirect: str, code: str, verifier: str, post=None) -> str:
    """Exchange the code, check who signed in and what they allowed, keep the token. Returns the address."""
    from config import USER_SIGNIN_SCOPES
    import oauth_store
    from google.oauth2.credentials import Credentials
    sec = _section(cfg)
    token_uri = sec.get("token_uri", "https://oauth2.googleapis.com/token")
    body = {"code": code, "client_id": sec["client_id"], "client_secret": sec["client_secret"],
            "redirect_uri": redirect, "grant_type": "authorization_code", "code_verifier": verifier}
    if post is None:
        import urllib.request
        def post(url, data):
            with urllib.request.urlopen(urllib.request.Request(url, urllib.parse.urlencode(data).encode()), timeout=30) as r:
                return json.load(r)
    tok = post(token_uri, body)
    granted = set((tok.get("scope") or "").split())
    missing = [s for s in USER_SIGNIN_SCOPES if s not in granted and s != "openid"]
    if missing:
        raise PermissionError("Some boxes were left unticked (" + ", ".join(s.rsplit("/", 1)[-1] for s in missing)
                              + "). Open your link again and tick every box before you go on.")
    if not tok.get("refresh_token"):
        raise PermissionError("Google sent no lasting permission. Open the link again.")
    creds = Credentials(token=tok["access_token"], refresh_token=tok["refresh_token"], token_uri=token_uri,
                        client_id=sec["client_id"], client_secret=sec["client_secret"], scopes=sorted(granted))
    claims, where = _claims(tok), settings.user_token_dir
    now = who = claims["email"].lower()
    # Somebody who signed in before, whatever their account is called today (Google's permanent id): a domain switch there gives
    # everybody another address, and often a new password too, which ends their sign-in (lesson 283).
    known = claims.get("sub") and next((w for end in (".json", oauth_store.REFUSED) for w in oauth_store.signed_in(where, end)
                                        if (oauth_store.load_user(where, w, end) or {}).get("sub") == claims["sub"]), None)
    if not claims.get("hd"):
        raise PermissionError(f"{who} is a personal Google account here, not the one in your company's Google Workspace, so "
                              "there is nothing to migrate from it. Open your link again and choose your work account.")
    if not known and who.rsplit("@", 1)[-1] != (settings.source_domain or "").lower():
        raise PermissionError(f"{who} is not an account of {settings.source_domain}. Sign in with your "
                              f"{settings.source_domain} account.")
    who = known or who
    oauth_store.save_user(where, who, {**oauth_store.credentials_to_dict(creds, account=who, domain=settings.source_domain),
                                       "sub": claims.get("sub")})
    return now


def _page(title: str, body: str) -> bytes:
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            f"<title>{html.escape(title)}</title><body style='font:16px system-ui;max-width:34em;margin:4em auto'>"
            f"<h2>{html.escape(title)}</h2><p>{body}</p>").encode()


def make_handler(settings):
    cfg = _client(settings)
    redirect = _redirect(cfg)
    pending: dict = {}           # state -> PKCE verifier; one process serves both halves
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, location: str = "") -> None:
            self.send_response(code)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802 - http.server's name
            url = urllib.parse.urlparse(self.path)
            q = dict(urllib.parse.parse_qsl(url.query))
            if url.path in ("/", "/signin"):
                auth_url, state, verifier = start(settings, cfg, redirect, q.get("u", ""))
                with lock:
                    pending[state] = verifier
                return self._send(302, b"", auth_url)
            if url.path == CALLBACK:
                with lock:
                    verifier = pending.pop(q.get("state", ""), None)
                if q.get("error"):
                    return self._send(200, _page("Not connected", "You did not allow access, so nothing was "
                                                 "connected. Open your link again whenever you are ready."))
                if not verifier or not q.get("code"):
                    return self._send(400, _page("Link expired", "Open your link again."))
                try:
                    who = finish(settings, cfg, redirect, q["code"], verifier)
                except Exception as exc:      # noqa: BLE001 - said to the person, plainly
                    return self._send(400, _page("Not connected", html.escape(str(exc)[:300])))
                print(f"signed in: {who}", flush=True)
                return self._send(200, _page("Done, thank you", f"{html.escape(who)} is connected. "
                                             "You can close this page; nothing else is needed from you."))
            return self._send(404, _page("Not found", ""))

        def log_message(self, *a):        # no request lines in the log: a callback URL carries the code
            pass

    return Handler


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["serve", "links", "status"])
    ap.add_argument("--account-id", type=int)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--base", default="", help="the address users open (default: the client's redirect host)")
    args = ap.parse_args(argv)
    from config import Settings
    settings = Settings(account_id=args.account_id) if args.account_id else Settings()
    if settings.source_auth != "user":
        print("SOURCE_AUTH is not 'user' for this account: the source is read by its admin, nobody needs to sign in")
        return 2
    if args.command == "serve":
        ThreadingHTTPServer(("127.0.0.1" if not args.base else "0.0.0.0", args.port),
                            make_handler(settings)).serve_forever()
    elif args.command == "links":
        redirect = _redirect(_client(settings))
        ours = redirect.endswith(API_CALLBACK) and not args.base      # Bitport's API serves it, per account
        base = (args.base or redirect.rsplit(CALLBACK, 1)[0]) + "/signin?u="
        from db import MigrationDB
        for r in MigrationDB(settings.db_path).all_identities():
            if r["entity_type"] in ("user", "left"):
                u = r["source_email"]
                print(f"{u}\t{link(settings, u) if ours else base + urllib.parse.quote(u)}")
    else:
        print(json.dumps({who: bad if bad else "works" if bad == "" else "not known: " + why
                          for who, (bad, why) in tried(settings).items()}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
