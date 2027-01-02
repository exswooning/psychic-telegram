"""A whole migration without an administrator, as it will run for a client: Bitport's own API, jobs, follow-ups and watchers,
against two Workspaces that refuse what Google refuses there. December's live test had accounts waiting in the new Workspace
and somebody starting each step by hand; this has neither. Then what happens in the weeks until the domain switch: somebody
signs in later, ends their sign-in, loses their new account, there is no licence, and the end."""
import asyncio
import base64
import contextlib
import functools
import hashlib
import importlib
import io
import itertools
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import traceback
import urllib.parse
from types import SimpleNamespace

import pytest

pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402
from google.auth.exceptions import RefreshError  # noqa: E402

from db import MigrationDB  # noqa: E402
from tests.fakes import CALLED, FakeAuth, FakeService, _FakeNativeReader, http_error  # noqa: E402

OLD, NEW = "old.example", "i.old.example"      # the new Workspace has a name under the domain it will take over
ADMIN, CALLBACK = f"admin@{NEW}", "https://bitport.example/api/v2/signin/callback"
CLIENT = {"web": {"client_id": "cid", "client_secret": "sec", "redirect_uris": [CALLBACK]}}
NEW_KEY = {"project_id": "new-project", "client_id": "1", "client_email": "bitport@new-project.iam.gserviceaccount.com"}
STARTER, PASSWORD = "1010020027", "the admin's own"      # Business Starter; the new Workspace's administrator
at = "{}@{}".format


# ------------------------------------------------------------------------------------------------- the two Workspaces

class Ask:
    """One request to a Google service that is answered when it is sent."""

    def __init__(self, answer):
        self.answer, self.headers = answer, {}

    def execute(self, num_retries=0):
        return self.answer()


def asks(fn):
    return lambda self, **kw: Ask(lambda: fn(self, **kw))


class Key:
    """The new Workspace's key, acting as one of its people, for the permissions its administrator gave it."""

    def __init__(self, world, path, subject="", scopes=()):
        with open(path):      # no file, no key
            pass
        self.world, self.path, self._subject, self.token, self.valid, self.expired = world, path, subject, "t", True, False
        self.scopes, self.service_account_email = set(scopes), "bitport@new-project.iam.gserviceaccount.com"

    def with_subject(self, subject):
        return Key(self.world, self.path, subject, self.scopes)

    def with_scopes(self, scopes, *_, **__):
        return Key(self.world, self.path, self._subject, scopes)

    def given(self):
        """One permission that was not given, and Google lets in nobody at all."""
        if not self.scopes <= self.world.granted:
            raise RefreshError("unauthorized_client: Client is unauthorized to retrieve access tokens using this method, or client "
                               "not authorized for any of the scopes requested.", {"error": "unauthorized_client"})

    def refresh(self, _request):
        self.given()
        self.world.account(self._subject)

    def before_request(self, *_):
        raise AssertionError("no request leaves this computer")


def invalid(said):
    return RefreshError(f"invalid_grant: {said}", {"error": "invalid_grant", "error_description": said})


class Directory:
    """The new Workspace's people and groups, by Google's rules for its administrator."""

    def __init__(self, world):
        self.w = world

    def users(self):
        return People(self.w)

    def groups(self):
        return Groups(self.w)

    def members(self):
        return Members(self.w)


class People:
    def __init__(self, world):
        self.w = world

    def _of(self, key):
        row = next((u for u in self.w.accounts.values() if key.lower() in (u["id"], u["primaryEmail"], *u["aliases"])), None)
        if not row:
            raise http_error(404, "notFound", "Resource Not Found: userKey")
        return row

    def _list(self, pageToken=None, **_):
        rows, start = sorted(self.w.accounts.values(), key=lambda u: u["primaryEmail"]), int(pageToken or 0)
        return {"users": [dict(u) for u in rows[start:start + 2]], **({"nextPageToken": str(start + 2)} if rows[start + 2:] else {})}

    def _get(self, userKey, **_):
        return dict(self._of(userKey))

    def _insert(self, body, **_):
        who, name = body["primaryEmail"].lower(), body.get("name") or {}
        if not all(0 < len((name.get(k) or "").strip()) <= 60 for k in ("givenName", "familyName")):
            raise http_error(400, "invalid", "Invalid Given/Family Name: GivenName/FamilyName")
        if who in self.w.accounts:
            raise http_error(409, "duplicate", "Entity already exists.")
        return dict(self.w.add_account(who, name, licence=False))

    def _update(self, userKey, body, **_):
        row = self._of(userKey)
        self.w.rename("target", row["primaryEmail"], self.w.free(body.get("primaryEmail") or row["primaryEmail"], row))
        row.update({k: v for k, v in body.items() if v is not None}, etag=f"{row['etag']}+")
        return dict(row)

    def photos(self):
        return SimpleNamespace(get=asks(lambda s, userKey: http_404("photo")).__get__(self),
                               update=asks(lambda s, userKey, body: {}).__get__(self))

    def aliases(self):
        return SimpleNamespace(list=asks(lambda s, userKey, **_: {"aliases": []}).__get__(self))

    list, get, insert, update, patch = asks(_list), asks(_get), asks(_insert), asks(_update), asks(_update)


def http_404(what):
    raise http_error(404, "notFound", what)


def http_gone():
    raise invalid("Invalid email or User ID")


class Groups:
    def __init__(self, world):
        self.w = world

    def _list(self, **_):
        return {"groups": [dict(g, members=None) for g in self.w.groups.values()]}

    def _get(self, groupKey, **_):
        return dict(self.w.groups.get(groupKey.lower()) or http_404("groupKey"))

    def _insert(self, body, **_):
        if body["email"] in self.w.groups:
            raise http_error(409, "duplicate", "Entity already exists.")
        self.w.groups[body["email"].lower()] = {**body, "members": {}}
        return body

    def _patch(self, groupKey, body, **_):
        row = self.w.groups.get(groupKey.lower()) or http_404("groupKey")
        self.w.groups[self.w.free(body["email"], row)] = self.w.groups.pop(groupKey.lower())
        row["email"] = body["email"].lower()
        return {"id": row["email"]}

    list, get, insert, patch = asks(_list), asks(_get), asks(_insert), asks(_patch)


class Members:
    def __init__(self, world):
        self.w = world

    def _list(self, groupKey, **_):
        return {"members": [{"email": m, "role": r, "type": "USER"} for m, r in
                            (self.w.groups.get(groupKey.lower()) or http_404("groupKey"))["members"].items()]}

    def _insert(self, groupKey, body, **_):
        self.w.groups[groupKey.lower()]["members"][body["email"].lower()] = body.get("role", "MEMBER")
        return body

    list, insert = asks(_list), asks(_insert)


class Licences:
    def __init__(self, world):
        self.w = world

    def licenseAssignments(self):
        return self

    def _all(self, **_):
        return {"items": [{"userId": who, "skuId": sku} for who, sku in self.w.licences.items() if sku]}

    def _insert(self, productId, skuId, body):
        if sum(1 for s in self.w.licences.values() if s) >= self.w.seats:
            raise http_error(412, "conditionNotMet", "There aren't enough available licenses for the specified product-SKU pair")
        self.w.licences[body["userId"].lower()] = skuId
        return {}

    listForProduct, listForProductAndSku, insert = asks(_all), asks(_all), asks(_insert)


class SignedInGroups:
    """Cloud Identity as one person of the old Workspace: the groups they are in themselves."""

    def __init__(self, world, who):
        self.w, self.who = world, who

    def groups(self):
        return self

    memberships = groups

    def _mine(self, parent, query, **_):
        if query != f"member_key_id == '{self.who}'":
            raise http_error(403, "forbidden", "Error(2028): Permission denied for resource.")
        return {"memberships": [{"groupKey": {"id": g}, "group": f"groups/{g}", "displayName": g.split("@")[0].title()}
                                for g, people in self.w.old_groups.items() if self.who in people]}

    def _members(self, parent, **_):
        return {"memberships": [{"preferredMemberKey": {"id": m}, "roles": [{"name": r}], "type": "USER"}
                                for m, r in self.w.old_groups[parent.split("/", 1)[1]].items()]}

    searchDirectGroups, list = asks(_mine), asks(_members)


class Nobody:
    """Anything else Google would be asked for: refused, and remembered."""

    def __init__(self, world, what):
        self.w, self.what = world, what

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return lambda *a, **kw: Nobody(self.w, self.what and f"{self.what}.{name}")

    def execute(self, num_retries=0):
        if self.what is None:
            raise http_error(404, "notFound", "Requested entity was not found.")
        self.w.odd.append(self.what)
        raise http_error(403, "forbidden", f"{self.what}: Not Authorized to access this resource/api")


NO_SUCH = {      # Google's words for an account without a licence, or with the service switched off for it
    "gmail": (400, "failedPrecondition", "Mail service not enabled"),
    "drive": (401, "authError", "Active session is invalid. Error code: 4"),
    "calendar": (403, "notACalendarUser", "The user must be signed up for Google Calendar.")}


class World:
    """Both Workspaces. The old one answers only who signed in, each for themselves; the new one its administrator's key."""

    def __init__(self):
        self.held = FakeAuth(None)
        self.accounts, self.licences, self.groups, self.old_groups = {}, {}, {}, {}
        self.names, self.withdrawn, self.seats, self.odd, self.outside = {}, set(), 50, [], []
        self.domains, self.today, self.holds, self.subs = {NEW}, {"source": {}, "target": {}}, {}, {}
        self.shy = False      # the old Workspace keeps its directory from apps
        self.off = set()      # (who, service) that an account of the old Workspace does not have
        self.granted = set()      # what the new Workspace's administrator lets Bitport do there
        self.waited = {"usable": 0, "mail": 0}      # seconds a run stood still for a new account, and for its mailbox
        self.signing_in = None
        self.ids = itertools.count(1)
        self.add_account(ADMIN, {"givenName": "Nina", "familyName": "Rai"})

    def add_account(self, who, name, licence=True):
        n = next(self.ids)
        self.licences[who] = STARTER if licence else None
        self.accounts[who] = {"id": f"u{n}", "etag": f"e{n}", "primaryEmail": who, "name": {"displayName": " ".join(
            [name["givenName"], name["familyName"]]), **name}, "isAdmin": who == ADMIN, "suspended": False, "isMailboxSetup": licence,
            "lastLoginTime": "1970-01-01T00:00:00.000Z", "creationTime": "2027-01-01T00:00:00.000Z", "aliases": [], "customerId": "C_NEW",
            "emails": [{"address": who, "primary": True}]}
        if licence:
            self.new("tasks", who.split("@")[0]).give_main_list()
        return self.accounts[who]

    def old(self, api, name):
        """Somebody's Drive, mailbox, ... of the old Workspace, by the name they had at the start."""
        return self.held._get("source", api, self.today["source"].get(at(name, OLD), at(name, OLD)))

    def new(self, api, name):
        return self.held._get("target", api, self.today["target"].get(at(name, NEW), at(name, NEW)))

    def account(self, key):
        """The new Workspace's account a token may be made for: by its address of today or its id, not by a former one."""
        return next((u for u in self.accounts.values() if key.lower() in (u["id"], u["primaryEmail"])), None) or http_gone()

    def free(self, address, row):
        """An address an administrator may give to this person or group: on a domain of their Workspace, and nobody else's."""
        address = address.lower()
        if address.split("@")[1] not in self.domains:
            raise http_error(404, "notFound", "Domain not found.")
        if any(address in (x.get("primaryEmail"), x.get("email"), *x.get("aliases", [])) for x in
               (*self.accounts.values(), *self.groups.values()) if x is not row):
            raise http_error(409, "duplicate", "Entity already exists.")
        return address

    def rename(self, tenant, who, to):
        """The same account under another address. The former one stays an extra address of theirs, which Google goes on showing
        for what was shared with them before, and in old events for good."""
        if who == to:
            return
        CALLED.update({a: to for a, b in CALLED.items() if b == who} | {who: to})
        held = self.held._svcs
        for key in [k for k in held if k[0] == tenant and k[2] == who]:
            held[tenant, key[1], to] = held.pop(key)
            held[tenant, key[1], to].owner = to
        for svc in held.values():
            for f in getattr(svc, "store", {}).values():
                for x in (*f.get("owners", []), f.get("lastModifyingUser") or {}):
                    x.update({"emailAddress": to} if x.get("emailAddress") == who else {})
            for x in getattr(svc, "send_as", []):
                x.update({"sendAsEmail": to} if x.get("sendAsEmail") == who else {})
        self.today[tenant] = {**{a: to if b == who else b for a, b in self.today[tenant].items()}, **(
            {} if who in self.today[tenant].values() else {who: to})}
        if tenant == "source":
            self.holds = {t: to if a == who else a for t, a in self.holds.items()}
            self.subs[to] = self.subs.pop(who, None) or who
            self.old_groups = {g: {to if m == who else m: r for m, r in ms.items()} for g, ms in self.old_groups.items()}
            return
        row = self.accounts[to] = self.accounts.pop(who)
        row.update(primaryEmail=to, aliases=[a for a in (*row["aliases"], who) if a != to])
        self.licences[to] = self.licences.pop(who)
        for g in self.groups.values():
            g["members"] = {to if m == who else m: r for m, r in g["members"].items()}

    def lets_go(self, domain):
        """The old Workspace gives up a domain, and with it every extra address on it: what was shared shows the present ones."""
        for svc in self.held._svcs.values():
            for p in (p for people in getattr(svc, "perms", {}).values() for p in people):
                if p.get("emailAddress", "").endswith("@" + domain):
                    p["emailAddress"] = CALLED.get(p["emailAddress"], p["emailAddress"])

    def says(self, who, hd=None):
        """The ID token beside an access token: who it is for, by their address of today."""
        said = {"email": who, "sub": self.subs.get(who, who), **({"hd": hd} if hd else {})}
        return f"x.{base64.urlsafe_b64encode(json.dumps(said).encode()).decode().rstrip('=')}.y"

    def may(self, tenant, api, who, creds):
        if tenant == "source":
            if creds.refresh_token in self.withdrawn:
                raise invalid("Token has been expired or revoked.")
            if (who, api) in self.off:
                raise http_error(*NO_SUCH[api])
            return
        creds.given()
        if who not in self.accounts:
            raise invalid("Invalid email or User ID")
        if not self.licences.get(who) and api in NO_SUCH:
            raise http_error(*NO_SUCH[api])

    def service(self, tenant, api, who, creds):
        # A sign-in belongs to the account, whatever Bitport calls it; a key acts as whoever it names.
        who = self.holds[creds.refresh_token] if tenant == "source" else next(
            (a for a, u in self.accounts.items() if u["id"] == who), who.lower())
        if api in ("docs", "slides"):
            return _FakeNativeReader(self.service(tenant, "drive", who, creds))
        if api == "cloudidentity" and tenant == "source":
            return SignedInGroups(self, who)
        if api in ("sheets", "forms", "script"):      # nobody here has one: whatever is asked for does not exist
            return Nobody(self, None)
        if api not in ("drive", "gmail", "calendar", "people", "tasks", "chat"):
            return Nobody(self, f"{tenant} {api} as {who}")
        svc = self.held._get(tenant, api, who)
        if (tenant, api) == ("source", "people"):
            svc.directory = {} if self.shy else {self.today["source"].get(a, a): name for a, name in self.names.items()}
        if "_creds" not in svc.__dict__:
            plain = svc._maybe_fail
            svc._maybe_fail = lambda name: (self.may(tenant, api, svc.owner, svc._creds), plain(name))
        svc._creds = creds
        return svc

    def build(self, name, version, http=None, credentials=None, **_):
        creds = credentials
        while creds is None:
            http = http.__dict__.get("_inner") or http
            creds = http.credentials
        tenant = "target" if isinstance(creds, Key) and os.path.basename(creds.path).startswith("target") else "source"
        who = getattr(creds, "_subject", "")
        if tenant == "target":
            creds.given()
        boss = tenant == "target" and self.account(who)["isAdmin"]
        if boss and name == "admin" and version == "directory_v1":
            return Directory(self)
        if boss and name == "licensing":
            return Licences(self)
        if tenant == "target" and name in ("drive", "gmail", "calendar", "people", "tasks"):
            return self.service(tenant, name, who, creds)
        return Nobody(self, f"{tenant} {name} {version} as {who}")

    def token(self, request, *_, **__):
        """Google's answer to the code somebody came back with from their sign-in."""
        url = getattr(request, "full_url", request)
        if url != "https://oauth2.googleapis.com/token":
            self.outside.append(url)
            raise OSError(f"no network here: {url}")
        who, scopes, hd = self.signing_in
        n = next(self.ids)
        self.holds[f"rt-{who}-{n}"] = who
        return contextlib.closing(SimpleNamespace(close=lambda: None, read=lambda *_: json.dumps({
            "access_token": f"at{n}", "refresh_token": f"rt-{who}-{n}", "scope": " ".join(scopes), "id_token": self.says(who, hd)}).encode()))


# ----------------------------------------------------------------------------------------------------- Bitport's jobs

class Job:
    """A job of Bitport's, played in this process: its command line, its environment, its own output file."""
    turn, all = threading.RLock(), []

    def __init__(self, argv, env=None, stdout=None, stderr=None, **_):
        self.argv, self.env, self.pid, self.returncode, self.over = list(argv), env, os.getpid(), None, threading.Event()
        self.out = os.fdopen(os.dup(stdout.fileno()), "a", buffering=1) if hasattr(stdout, "fileno") else io.StringIO()
        self.err = os.fdopen(os.dup(stderr.fileno()), "a", buffering=1) if hasattr(stderr, "fileno") else self.out
        self.name, self.log = os.path.basename(argv[1])[:-3], getattr(stderr, "name", None) or getattr(stdout, "name", None)
        Job.all.append(self)
        # A job that another one starts (the final checks their Delta) runs inside it: the one that started it waits.
        self.turn = contextlib.nullcontext() if threading.current_thread().name.startswith("job-") else Job.turn
        threading.Thread(target=self.run, daemon=True, name=f"job-{self.name}").start()

    def run(self):
        import domain_guard
        import main
        with self.turn:
            before, rc = dict(os.environ), 1
            hear = logging.StreamHandler(self.err)
            hear.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s [%(threadName)-14s] %(name)s: %(message)s"))
            root, level = logging.getLogger(), logging.getLogger().level
            root.addHandler(hear)
            root.setLevel(logging.INFO)
            try:
                os.environ.update(self.env or {})
                main.SHUTDOWN.clear()
                main.MEMORY_PAUSE.clear()
                domain_guard.forget_renames()      # a process of its own, which has looked at nothing yet
                with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
                    rc = importlib.import_module(self.name).main(self.argv[2:]) or 0
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1 if exc.code else 0
                print(exc.code, file=self.err)
            except BaseException:      # noqa: BLE001 - a job that breaks ends with its traceback in its log
                traceback.print_exc(file=self.err)
            finally:
                root.removeHandler(hear)
                root.setLevel(level)
                for k in set(os.environ) - set(before):
                    del os.environ[k]
                os.environ.update(before)
        self.said = self.out.getvalue() if isinstance(self.out, io.StringIO) else ""
        self.out.close()
        self.returncode = rc
        self.over.set()

    def wait(self, timeout=None):
        self.over.wait(timeout)
        return self.returncode

    def poll(self):
        return self.returncode


OURS = ("main.py", "verify_sample.py", "tenant_verify.py", "tally.py", "final_checks.py", "dms_pipeline.py", "user_profiles.py",
        "full_setup.py")


class Bitport:
    """Bitport as its operator has it: the API signed in as them, and everything it starts by itself."""

    def __init__(self, client, aid, world, public):
        self.client, self.aid, self.w, self.public = client, aid, world, public

    def get(self, path, **params):
        r = self.client.get(f"/api/v2/{path}", params={"account_id": self.aid, **params})
        assert r.status_code == 200, (path, r.status_code, r.text)
        return r.json()

    def post(self, path, **body):
        r = self.client.post(f"/api/v2/{path}", json={"reason": "rehearsal", "account_id": self.aid, **body})
        assert r.status_code == 200 and r.json().get("ok"), (path, r.status_code, r.text, jobs(), last_words())
        return r.json()

    def link(self, name):
        return next((p["link"] for p in self.get("signins")["people"] if p["user"] == at(name, OLD)), self.get("signins")["link"])

    def sign_in(self, name, hd=OLD, domain=OLD, link=""):
        """Somebody opens their own link, signs in to Google and presses Allow."""
        from config import USER_SIGNIN_OPTIONAL_SCOPES, USER_SIGNIN_SCOPES
        r = self.public.get(link or self.link(name), follow_redirects=False)
        assert r.status_code == 302, r.text
        asked = self.asked = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(r.headers["location"]).query))
        self.w.signing_in = (at(name, domain), USER_SIGNIN_SCOPES + USER_SIGNIN_OPTIONAL_SCOPES, hd)
        return self.public.get(f"{asked['redirect_uri']}?state={asked['state']}&code=abc")

    def withdraw(self, name):
        """They take Bitport off the list in their Google account."""
        import oauth_store
        from config import Settings
        self.w.withdrawn.add(oauth_store.load_user(Settings(account_id=self.aid).user_token_dir, at(name, OLD))["refresh_token"])

    def settle(self, seconds=110):
        """Until no job, no waiting job and no follow-up is left."""
        import control_plane_db as cpdb
        import follow_ons
        import job_queue
        end = time.time() + seconds
        while time.time() < end:
            left = [t.name for t in threading.enumerate() if re.search(
                r"_wait_then_release|_discover_when_mapped|^(repair|tally-after|resume|job|check-after)-", t.name)]
            with cpdb.ro() as c:
                jobs = [tuple(r) for r in c.execute("SELECT account_id, job_name FROM active_jobs")]
            if not left and not jobs and not job_queue.waiting() and not follow_ons.pending():
                return
            time.sleep(0.02)
        raise AssertionError(f"still busy: {left} {jobs} {job_queue.waiting()} {follow_ons.pending()}")

    def look(self):
        """One round of what Bitport watches by itself, minute after minute."""
        import api_server
        import oversight
        import run_watch
        import job_admission
        self.watcher = self.__dict__.get("watcher") or run_watch.Watcher(
            list_active=job_admission.list_active, is_live=job_admission.is_live, make_report=api_server._watch_make_report,
            ledger_path_for=api_server._account_db_path, rc_for=api_server._watch_rc_for,
            transcript_for=api_server._watch_transcript, log_path_for=api_server._watch_log_path)
        self.watcher._swept_at = 0
        self.watcher.tick()
        api_server._dispatch_verification_repairs()
        assert oversight.run_once()["failed"] == {}
        asyncio.run(api_server._domain_rename_sweep())
        self.settle()
        self.watcher._swept_at = 0      # what a run has put right is closed once a minute
        self.watcher.tick()

    def every_half_hour(self):
        r = self.client.put("/api/v2/catch-up", json={"reason": "rehearsal", "account_id": self.aid, "every_hours": 0.5})
        assert r.status_code == 200, r.text

    def catch_up(self):
        """Half an hour later: what is due starts, everything that follows it, and one look at it all."""
        import api_server
        import control_plane_db as cpdb
        with cpdb.rw() as c:
            c.execute("UPDATE catch_up_schedules SET last_started_at='2026-12-31T00:00:00Z', set_at='2026-12-31T00:00:00Z'")
            c.execute("UPDATE run_events SET started_at='2026-12-31T00:00:00Z' WHERE job_name='delta'")
        asyncio.run(api_server._start_what_is_due())
        self.settle()
        self.look()

    def switch_list(self, check=False):
        """What is on the list around the domain switch, item by item, as the Migration page shows it."""
        r = self.client.post("/api/v2/cutover/check", params={"account_id": self.aid}) if check else None
        assert not check or r.status_code == 200, r.text
        said = r.json() if check else self.get("cutover")
        return {"": said["switch"], **{i["key"]: i for i in said.get("items", [])}}

    def needs_you(self):
        """{what waits for a person, as the page and the message to the operator say it: what to do}."""
        return {a["user"]: a["note"] for a in self.get("status")["attention"]}

    def ledger(self, sql, *args):
        from config import Settings
        with contextlib.closing(sqlite3.connect(Settings(account_id=self.aid).db_path)) as c:
            return c.execute(sql, args).fetchall()

    def incidents(self):
        import run_watch
        return [i for st in ("open", "acknowledged") for i in run_watch.list_incidents(st, account_id=self.aid, limit=99)]


@pytest.fixture
def bitport(tmp_path, monkeypatch, auth):
    import accounts_auth
    import api_server
    import auth as auth_module
    import control_plane_db as cpdb
    import domain_guard
    import drive_engine
    import main
    import subprocess
    import urllib.request
    import verify_scopes
    from config import Settings
    from db import MigrationDB

    world = World()
    # Google's ids are long and nobody else's: a link to a short one is not taken for a link.
    monkeypatch.setattr(FakeService, "_new_id", lambda self, prefix: f"{prefix}-" + hashlib.sha1(
        f"{self.tenant} {self.owner} {next(self._ids)}".encode()).hexdigest()[:30])
    path = str(tmp_path / "control.db")
    for k, v in {"MIGRATION_DB": path, "CONTROL_PLANE_DB": path, "BITPORT_CLIENT_ORIGIN": "https://bitport.example", "BITPORT_READINESS_GATE": "1",
                 "BITPORT_PREFLIGHT": "1", "VERIFY_COMMENT_SAMPLE": "20", "LOG_FILE": "", "SCRATCH_DIR": str(tmp_path / "scratch"),
                 "BITPORT_DWD_ENV": str(tmp_path / "dwd.env"), "USER_WORKERS": "2", "PER_USER_QPS": "10000", "DRIVE_WRITE_QPS": "10000",
                 "DRIVE_READ_QPS": "10000", "DRIVE_PROJECT_QPS": "10000", "MAIL_SCAN_QPS": "10000", "MAIL_SCAN_WORKERS": "2"}.items():
        monkeypatch.setenv(k, v)
    for k in ("TRANSFER_MODE", "SOURCE_DOMAIN", "TARGET_DOMAIN", "SOURCE_ADMIN", "TARGET_ADMIN", "BITPORT_SIGNIN_ORIGIN"):
        monkeypatch.delenv(k, raising=False)
    MigrationDB(path).close()
    cpdb.apply_migrations()
    with cpdb.rw() as c:      # numbers of its own: what a migration leaves in logs/ and keys/ is swept afterwards
        first = 900_000_000 + int(os.getenv("PYTEST_XDIST_WORKER", "gw0")[2:]) * 1_000_000 + os.getpid() % 1000 * 1000
        if not c.execute("UPDATE sqlite_sequence SET seq=? WHERE name='accounts'", (first,)).rowcount:
            c.execute("INSERT INTO sqlite_sequence VALUES ('accounts', ?)", (first,))
    aid = accounts_auth.create_account("operator@bitport.example", "a long password", "The operator")
    with cpdb.rw() as c:
        c.execute("UPDATE accounts SET is_superadmin=1, subscription_active=1 WHERE id=?", (aid,))
    accounts_auth.update_tenant_config(aid, "target", domain=NEW, admin_email=ADMIN)
    keys = os.path.dirname(Settings(account_id=aid).target_sa_key)
    with open(os.path.join(keys, "target-sa.json"), "w") as fh:
        json.dump(NEW_KEY, fh)
    world.granted = set(verify_scopes.grant_scopes(Settings(account_id=aid), "target"))

    # Google, as far as this goes: who may be asked for what, and nothing outside.
    monkeypatch.setattr(auth_module.AuthManager, "_service", lambda self, tenant, api, user, writable=False: world.service(
        tenant, api, user, self._credentials(tenant, user)))
    monkeypatch.setattr(auth_module, "build", world.build)
    monkeypatch.setattr("googleapiclient.discovery.build", world.build)
    monkeypatch.setattr("google.oauth2.service_account.Credentials.from_service_account_file",
                        lambda p, scopes=(), subject="", **_: Key(world, p, subject, scopes))

    def refresh(creds, _request):
        if creds.refresh_token in world.withdrawn:
            raise invalid("Token has been expired or revoked.")
        who = world.holds[creds.refresh_token]
        creds.token, creds._id_token = "fresh", world.says(who, who.split("@")[1])
    monkeypatch.setattr("google.oauth2.credentials.Credentials.refresh", refresh)
    monkeypatch.setattr(urllib.request, "urlopen", world.token)
    import socket
    connect = socket.socket.connect

    def only_here(sock, address):
        if sock.family == getattr(socket, "AF_UNIX", None) or str(address[0]) in ("127.0.0.1", "::1"):
            return connect(sock, address)
        world.outside.append(str(address))
        raise OSError(f"no network here: {address}")
    monkeypatch.setattr(socket.socket, "connect", only_here)
    monkeypatch.setattr("gcloud_signout.busy", lambda: "")      # it reads the command lines of whatever else runs on this computer
    monkeypatch.setattr("start_checks.check_network", lambda *_: {"name": "network", "ok": True, "detail": "answers"})
    monkeypatch.setattr("start_checks.check_box", lambda *_: [])
    monkeypatch.setattr("start_checks.check_disk", lambda *_: {"name": "disk", "ok": True, "detail": "room"})

    # Bitport's own jobs, here instead of in processes of their own; nothing waits.
    real = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda argv, *a, **kw: Job(argv, **kw) if isinstance(argv, (list, tuple)) and len(
        argv) > 1 and os.path.basename(str(argv[1])) in OURS else real(argv, *a, **kw))
    monkeypatch.setattr(main, "_install_signal_handlers", lambda: None)
    import job_admission
    import run_watch
    launched = job_admission.record_launch

    def seen(aid, name, pid, argv, *a, **kw):      # as the observer sees it at its next look: jobs here are over before one
        at_ = launched(aid, name, pid, argv, *a, **kw)
        run_watch.record_started(aid, name, pid, at_, run_watch.chosen_users(argv), run_watch.partial_services(argv))
        return at_
    monkeypatch.setattr(job_admission, "record_launch", seen)
    for name in ("usable", "mail"):
        monkeypatch.setattr(main, f"_wait_until_{name}", functools.partial(
            getattr(main, f"_wait_until_{name}"), now=lambda name=name: world.waited[name],
            sleep=lambda s, name=name: world.waited.__setitem__(name, world.waited[name] + s)))
    monkeypatch.setattr("resilience._wait", lambda _: None)      # between two tries of a refused request
    monkeypatch.setattr("pass_retry._wait", lambda *_: None)      # a quarter of an hour, before what Google's limit stopped
    monkeypatch.setattr(main, "pressure_severe", lambda *_a, **_k: False)      # this computer's memory: a run pauses, for 90 seconds or more
    monkeypatch.setattr(drive_engine, "STAGING_SETTLE_SEC", 0)
    monkeypatch.setattr(drive_engine, "MTIME_RECHECK_ROUNDS", 1)
    made = Settings.__post_init__

    def quick(self):
        made(self)
        self.max_retries, self.base_backoff, self.max_backoff, self.mtime_settle_sec = 4, 0.001, 0.004, 0
    monkeypatch.setattr(Settings, "__post_init__", quick)
    Job.all.clear()
    CALLED.clear()
    domain_guard.forget_finished()      # each story has the same number: nothing of the one before is remembered
    domain_guard.forget_renames()
    watched = {}
    monkeypatch.setattr("oversight.load_state", lambda *_: watched)
    monkeypatch.setattr("oversight.save_state", lambda *_: None)
    monkeypatch.setattr("oversight.fetch_google_status", lambda *_, **__: [])
    client = TestClient(api_server.app, cookies={"bp_session": accounts_auth.create_session(aid)},
                        headers={"X-Bitport-Migration": str(aid)})
    yield Bitport(client, aid, world, TestClient(api_server.app, base_url="https://bitport.example"))
    for d in ("data/accounts", "keys", "logs", "logs/jobs", "logs/reports", "logs/verify", "logs/dms"):
        for n in (aid, aid + 1):      # the operator's own, and the one a story opens
            shutil.rmtree(os.path.join(accounts_auth.HERE, d, str(n)), ignore_errors=True)


def mail(frm, to, subject, body, n):
    return (f"From: {frm}\r\nTo: {to}\r\nSubject: {subject}\r\nMessage-ID: <{n}@{OLD}>\r\nDate: Tue, 01 Dec 2026 10:00:00 +0000\r\n"
            f"MIME-Version: 1.0\r\nContent-Type: text/html; charset=utf-8\r\n\r\n{body}\r\n").encode()


def shared_drive(w, name, members, file, by):
    """One drive, in the Drive of everybody of the old Workspace who is in it."""
    did = "0A" + hashlib.sha1(name.encode()).hexdigest()[:17]
    first, *others = [w.old("drive", who.split("@")[0]) for who in members if who.endswith("@" + OLD)]
    first.shared_drives[did] = {"id": did, "name": name}
    for who, role in members.items():
        first.add_permission(did, "user", role, email=who)
    fid = first.add_binary(file, did, file.encode())
    first.store[fid]["lastModifyingUser"] = {"emailAddress": by}
    for d in others:
        for what in ("store", "content", "perms", "shared_drives"):
            getattr(d, what).update({i: getattr(first, what)[i] for i in (did, fid) if i in getattr(first, what)})
    return did


@pytest.fixture
def company(bitport):
    """Ann and Ben sign in at once, Cat later, Dan never. Bitport never asks anybody else, so nobody else answers."""
    w = bitport.w
    ann, ben, cat, dan = (at(n, OLD) for n in ("ann", "ben", "cat", "dan"))
    w.names.update({ann: "Ann Marie Shah", ben: "Ben", cat: "Cat Thapa", dan: "Dan Rana"})
    for who, name in w.names.items():
        w.old("drive", who.split("@")[0]).display_name = name
        w.old("tasks", who.split("@")[0]).give_main_list()
    d = w.old("drive", "ann")
    plans = d.add_folder("Plans")
    budget = d.add_binary("Budget.pdf", plans, b"numbers")
    notes = d.add_native("Notes", plans, export_bytes=b"what we said")
    d.add_permission(budget, "user", "writer", email=ben)
    d.add_comment(budget, "Too high?", author="Ben")
    d.add_permission(budget, "user", "reader", email=dan)
    sales = shared_drive(w, "Sales", {ann: "organizer", ben: "writer", dan: "writer"}, "Offer.pdf", by=ben)
    shared_drive(w, "Partner prices", {"boss@partner.example": "organizer", ann: "reader"}, "Prices.pdf", by="boss@partner.example")
    shared_drive(w, "Partner leads", {"boss@partner.example": "organizer", ben: "writer"}, "Leads.pdf", by=ben)
    shared_drive(w, "Archive", {dan: "organizer", ben: "reader"}, "Old.pdf", by=dan)
    b = w.old("drive", "ben")
    photo = b.add_binary("Photo.jpg", data=b"photo", mime="image/jpeg")
    b.add_permission(photo, "user", "reader", email=ann)
    w.old("drive", "cat").add_binary("Thesis.pdf", data=b"thesis")
    w.old("drive", "dan").add_binary("Dan.pdf", data=b"dan")
    g = w.old("gmail", "ann")
    work = g.add_user_label("Work")
    g.add_message(mail(ben, ann, "Budget", f'<a href="https://drive.google.com/file/d/{budget}/view">Budget</a>', 1), ["INBOX", work])
    g.add_message(mail(ben, ann, "Hello", "no link here", 2), ["INBOX"])
    g.add_message(mail(ann, ben, "Bye", "sent", 3), ["SENT"])
    g.set_signature("<b>Ann</b>")
    g.add_filter({"from": "boss@partner.com"}, {"addLabelIds": [work]})
    w.old("gmail", "ben").add_message(mail(ann, ben, "Bye", "sent", 3), ["INBOX"])
    w.old("gmail", "cat").add_message(mail(ann, cat, "Hi Cat", "hi", 4), ["INBOX"])
    w.old("calendar", "ann").add_event("Review", organizer=ann, ical="review@google.com", attendees=[
        {"email": ann, "responseStatus": "accepted"}, {"email": ben, "responseStatus": "needsAction"}, {"email": dan}])
    w.old("calendar", "ben").add_event("Review", organizer=ann, ical="review@google.com", attendees=[
        {"email": ann, "responseStatus": "accepted"}, {"email": ben, "responseStatus": "needsAction"}, {"email": dan}])
    w.old("people", "ann").add_contact("Partner", email="partner@partner.com")
    todo = w.old("tasks", "ann")
    todo.add_task(next(iter(todo.lists)), "Call the bank")
    w.old_groups[at("team", OLD)] = {ann: "OWNER", ben: "MEMBER", dan: "MEMBER"}
    return SimpleNamespace(b=bitport, w=w, plans=plans, budget=budget, notes=notes, sales=sales, photo=photo, work=work)


def transcript(b, job, tail=6000):
    import webui
    with open(webui.job_log_path(b.aid, job)) as fh:
        return fh.read()[-tail:]


def jobs():
    """What Bitport started, in order, each with how it ended."""
    return [(j.name if j.name != "main" else next(a for a in j.argv[2:] if a in ("init-db", "discover", "migrate", "delta")),
             j.returncode) for j in Job.all]


def last_words():
    """What the newest job said at its end: for whoever reads a story that failed."""
    log = Job.all and Job.all[-1].log
    with open(log if isinstance(log, str) else os.devnull) as fh:
        return fh.read()[-2000:]


def drive(w, name):
    """What somebody finds in their new My Drive: {its name: who else may open it}."""
    d = w.new("drive", name)
    return {f["name"]: {p["emailAddress"].split("@")[0]: p["role"] for p in d.perms.get(i) or []}
            for i, f in d.store.items() if f["name"] != "My Drive" and not f.get("trashed")}


def shared(w):
    """The shared drives of the new Workspace: {name: who is in it}."""
    d = w.new("drive", "admin")
    return {x["name"]: {p["emailAddress"].split("@")[0]: p["role"] for p in d.perms.get(i) or []}
            for i, x in d.shared_drives.items() if "STAGING" not in x["name"]}


def letters(w, name):
    g = w.new("gmail", name)
    return {base64.urlsafe_b64decode(m["raw"] + "===").decode().split("Subject: ")[1].splitlines()[0]: m for m in g.messages.values()}


def said(w, name, fid):
    """The comments on a file in somebody's new Drive: (who wrote it, what)."""
    return [(c["author"]["displayName"], c["content"]) for c in w.new("drive", name).comment_store[fid]]


def begin(b, *people):
    """As Get started does it: the sign-in file, everybody's link, the list of people, Start."""
    r = b.client.put(f"/api/v2/signins/client?account_id={b.aid}&domain={OLD}", json=CLIENT)
    assert r.status_code == 200, r.text
    for who in people or ("ann", "ben"):
        assert "is connected" in b.sign_in(who).text
    b.post("identities/auto-map", include_missing=True)
    b.settle()
    b.post("migrate/start", services=["all"], users=[], dry_run=False)
    b.settle()


@pytest.fixture
def started(company):
    begin(company.b)
    return company


def test_everything_of_everybody_who_signed_in_arrives(started):
    w = started.w
    # The list and the count of the old Workspace, the run, then by itself its count, the full check and its verdict (275).
    assert jobs() == [("init-db", 0), ("discover", 0), ("migrate", 0), ("tally", 0), ("verify_sample", 0)]
    # An account for each of them, by the name their own sign-in says, with a licence before the long wait (lesson 271).
    assert {who: (a["name"]["givenName"], a["name"]["familyName"]) for who, a in w.accounts.items() if who != ADMIN} == {
        at("ann", NEW): ("Ann Marie", "Shah"), at("ben", NEW): ("Ben", ".")}
    assert set(w.licences.values()) == {STARTER} and w.waited == {"usable": 60, "mail": 0}

    assert drive(w, "ann") == {"Plans": {}, "Budget.pdf": {"ben": "writer"}, "Notes": {}, "Prices.pdf": {}}
    assert drive(w, "ben") == {"Photo.jpg": {"ann": "reader"}, "Leads.pdf": {}}
    # The old Workspace's own shared drive, once; a partner's is a partner's (lesson 272).
    assert shared(w) == {"Sales": {"admin": "organizer", "ann": "organizer", "ben": "writer"}}
    assert w.groups == {at("team", NEW): {"email": at("team", NEW), "name": "Team", "members": {
        at("ann", NEW): "OWNER", at("ben", NEW): "MEMBER"}}}

    got, g = letters(w, "ann"), w.new("gmail", "ann")
    assert set(got) == {"Budget", "Hello", "Bye"} and set(letters(w, "ben")) == {"Bye"}
    there = next(i for i, f in w.new("drive", "ann").store.items() if f["name"] == "Budget.pdf")
    assert said(w, "ann", there) == [(at("ann", NEW), "[Ben, 2024-03-04] Too high?")]      # written before anybody else may open it
    body = base64.urlsafe_b64decode(got["Budget"]["raw"] + "===").decode()
    assert there in body and started.budget not in body
    assert {x["name"] for x in g.labels if x["id"] in got["Budget"]["labelIds"]} == {"INBOX", "Work"}
    assert len(g.filters) == 1 and "<b>Ann</b>" in str(g.send_as)
    assert [e["summary"] for who in ("ann", "ben") for e in w.new("calendar", who).store.values()] == ["Review", "Review"]
    assert "partner@partner.com" in str(w.new("people", "ann").contacts)
    assert [t["title"] for ts in w.new("tasks", "ann").task_store.values() for t in ts] == ["Call the bank"]
    assert w.outside == [] and not [o for o in w.odd if o.startswith("source")]
    said_at_the_end = transcript(started.b, "migrate", 10 ** 7)
    assert "INCOMPLETE" not in said_at_the_end      # nobody's profile is looked at: only an administrator could show it
    assert "keep: 0 items" not in said_at_the_end and started.b.get("user-profiles")["adminless"]      # lesson 289


@pytest.fixture
def setup_outside(bitport, tmp_path, monkeypatch):
    """What a setup does outside Bitport: a browser signed in as the new Workspace's administrator, and Google Cloud."""
    import admin_secrets
    import api_server
    import dwd_helper
    import full_setup  # noqa: F401 - its modules' own switches are put back after the story
    import gcloud_browser_auth
    import provision_gcp
    import signin_challenge
    w, asked = bitport.w, []
    for module, names in ((signin_challenge, ("REPORTER", "HANDOFF_AFTER")), (dwd_helper, ("BILLING_NOTICE_REPORTER",)),
                          (gcloud_browser_auth, ("HANDOFF", "CODE_FILE", "NOTICE_FILE"))):
        for name in names:
            monkeypatch.setattr(module, name, getattr(module, name))
    for name in ("LOGIN_DIR", "ACCOUNT_LOGIN_DIR"):
        monkeypatch.setattr(admin_secrets, name, str(tmp_path / name))
    # Not in logs/: a setup without a process of its own is marked interrupted there by the next API that starts, in any other test.
    monkeypatch.setattr(api_server, "_full_setup_state_path", lambda side, aid: str(tmp_path / f"full-setup-{side}-{aid}.json"))
    monkeypatch.setattr(provision_gcp, "gcloud_ready", lambda *_, **__: (False, "nobody is signed in"))
    monkeypatch.setattr(provision_gcp, "detect_org", lambda **_: "1")
    monkeypatch.setattr(gcloud_browser_auth, "login", lambda who, password, **_: (
        (who, password) == (ADMIN, PASSWORD), "signed in" if password == PASSWORD else "Wrong password", str(tmp_path / "cloud")))
    monkeypatch.setattr(gcloud_browser_auth, "cleanup", lambda *_: None)
    monkeypatch.setattr(gcloud_browser_auth, "configure_chat_app", lambda *_, **__: (True, "configured"))

    def project(side, name, org, key_path, *_, **__):
        asked.append((side, org))
        os.makedirs(os.path.dirname(key_path), exist_ok=True)
        with open(key_path, "w") as fh:
            json.dump(NEW_KEY, fh)
        return {"ok": True, "steps": []}
    monkeypatch.setattr(provision_gcp, "provision_side", project)

    def console(client_id, scopes, *_, **__):
        w.granted = set(scopes.split(","))
        return 0
    monkeypatch.setattr(dwd_helper, "run", console)
    w.granted = set()
    return asked


def test_from_an_empty_migration_to_the_first_run(company, setup_outside):
    """What is done first, in the page's order: a migration is opened, the new Workspace connected by its administrator's sign-in
    with nothing known of the old one yet, then the file, the people, Start (lesson 291)."""
    import accounts_auth
    import control_plane_db as cpdb
    w, aid = company.w, company.b.post("migrations", name="Old Example Ltd")["accountId"]
    accounts = company.b.client
    b = Bitport(TestClient(accounts.app, cookies=dict(accounts.cookies), headers={"X-Bitport-Migration": str(aid)}), aid, w,
                company.b.public)
    assert b.get("signins")["adminless"] is False

    def connect(password):
        b.post("full-setup/start", side="target", domain=NEW, admin_email=ADMIN, admin_password=password, dry_run=False)
        b.settle()
        return b.get("full-setup/status", side="target", account=aid)["result"]
    refused = connect("a wrong one")
    assert not refused["ok"] and [x["status"] for x in refused["phases"]] == ["failed", "failed"] and not setup_outside
    made = connect(PASSWORD)
    assert made["ok"] and not made["missingScopes"] and setup_outside == [("target", "1")], made
    there = b.get("setup/tenant-config", side="target")
    assert (there["domain"], there["hasKey"]) == (NEW, True) and not accounts_auth.get_tenant_config(aid, "source")["domain"]

    begin(b)
    assert [n for n, rc in jobs() if not rc][-5:] == ["init-db", "discover", "migrate", "tally", "verify_sample"]
    assert drive(w, "ann")["Budget.pdf"] == {"ben": "writer"} and set(letters(w, "ann")) == {"Budget", "Hello", "Bye"}
    assert b.get("parity-gate")["usersAtParity"] == 2 and w.outside == []
    with cpdb.ro() as c:      # the password is kept for the clean-up, in a file of its own, and is written down nowhere else
        assert PASSWORD not in str([tuple(r) for r in c.execute("SELECT params_json, detail, reason FROM operator_actions_log")])


def test_the_check_and_the_verdict_say_what_is_left_and_nothing_else(started):
    b = started.b
    b.post("one-to-one/tenant/run")
    b.settle()
    assert {v for _, _, v in b.ledger("SELECT source_user, service, verdict FROM user_verification")} == {"IDENTICAL"}
    sections = b.get("one-to-one/tenant")["report"]["sections"]
    assert {k: s["status"] for k, s in sections.items() if k != "perUser"} == {
        "users": "IDENTICAL", "groups": "DIFFERENCES", "sharedDrives": "DIFFERENCES"}
    verdict = b.get("parity-gate")
    assert list(b.needs_you()) == ["What is new in the old Workspace is not brought over by itself"]      # nobody chose yet (278)
    assert (verdict["users"], verdict["usersAtParity"], verdict["unverified"]) == (2, 2, [])
    [left] = verdict["differences"]      # Dan alone manages it, and he has not signed in
    assert left["kind"] == "shared_drive.not_copied" and "Archive: nobody who signed in may see who is in it" in left["detail"]


# ------------------------------------------------------------------------------------- the weeks until the domain switch

LEFT = "Everybody matches on both sides. Still open: a shared drive, or a folder in one, is not migrated."      # Dan's


def test_who_signs_in_later_is_taken_in_and_their_shared_drive_with_them(started):
    b, w = started.b, started.w
    assert b.get("status")["headline"]["text"] == LEFT
    b.every_half_hour()
    there = b.get("signins")      # who works there, whoever signed in may look up: Cat and Dan are still missing (lesson 287)
    assert there["everybody"] and {p["user"].split("@")[0]: p["signedIn"] for p in there["people"]} == {
        "ann": True, "ben": True, "cat": False, "dan": False}
    b.sign_in("dan")
    b.catch_up()      # his shared drive comes at once, he himself on a person's word (lesson 303)
    assert shared(w)["Archive"] == {"admin": "organizer", "ben": "reader"} and list(b.needs_you()) == [
        "1 signed in after the start and waits for your word"]
    b.post("identities/auto-map", include_missing=True)      # "Migrate them too", on the Sign-ins card
    b.settle()
    b.post("migrate/start", services=["all"], users=[at("dan", OLD)], dry_run=False)
    b.settle()
    assert drive(w, "dan") == {"Dan.pdf": {}} and w.licences[at("dan", NEW)] == STARTER
    for who in ("Ben", "Cat Thapa"):      # she has not signed in, nor an account there
        w.old("drive", "ann").comment_on(started.budget, "Still too high", "2026-12-31T20:00:00Z", who)
    b.catch_up()
    assert jobs()[-2:] == [("delta", 0), ("verify_sample", 0)]      # no import by Google: the check follows the catch-up (275)
    assert shared(w) == {"Archive": {"admin": "organizer", "dan": "organizer", "ben": "reader"},
                         "Sales": {"admin": "organizer", "ann": "organizer", "ben": "writer", "dan": "writer"}}
    assert drive(w, "ann")["Budget.pdf"] == {"ben": "writer", "dan": "reader"}
    # What Ben adds is posted as him, now that he can open it: whose name that is, whoever signed in may look up (lesson 287).
    there = next(i for i, f in w.new("drive", "ann").store.items() if f["name"] == "Budget.pdf")
    assert said(w, "ann", there)[1:] == [(at("ben", NEW), "Still too high"), (at("ann", NEW), "[Cat Thapa, 2024-03-04] Still too high")]
    assert b.get("parity-gate")["verdict"] == "PARITY" and b.incidents() == [] and b.needs_you() == {}
    assert b.get("status")["headline"]["text"] == (
        "Everything is migrated and matches on both sides. Next: the domain switch, then your approval.")


@pytest.mark.parametrize("at_work", [False, True])
def test_what_names_a_file_opens_its_copy_also_when_its_owner_signs_in_later(company, at_work):
    """An email, a meeting, a to-do and a comment of Ann's name files of Ben's and of Cat's, who sign in on later days: the
    links went on opening the old files, and where she works already nothing was put right (lessons 317, 319)."""
    b, w = company.b, company.w
    old = {who: next(i for i, f in w.old("drive", who).store.items() if f["name"] == name)
           for who, name in (("ben", "Photo.jpg"), ("cat", "Thesis.pdf"))}
    links = " ".join(f"https://drive.google.com/file/d/{i}/view" for i in old.values())
    for n, subject in enumerate(("Both", "Deleted"), 11):
        w.old("gmail", "ann").add_message(mail(at("ben", OLD), at("ann", OLD), subject, links, n), ["INBOX", "UNREAD"])
    [event], [task] = w.old("calendar", "ann").store.values(), sum(w.old("tasks", "ann").task_store.values(), [])
    event["description"] = task["notes"] = links
    w.old("drive", "ann").add_comment(company.budget, links, author="Ben")
    begin(b, "ann")
    b.every_half_hour()
    assert b.get("parity-gate")["verdict"] == "PARITY"
    if at_work:
        w.accounts[at("ann", NEW)]["lastLoginTime"] = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() + 60))
        letters(w, "ann")["Both"]["labelIds"] = ["STARRED"]
        letters(w, "ann")["Deleted"]["labelIds"] = ["TRASH"]
    for who in old:
        b.sign_in(who)
        b.catch_up()
        b.post("identities/auto-map", include_missing=True)
        b.settle()
        b.post("migrate/start", services=["all"], users=[at(who, OLD)], dry_run=False)
        b.settle()
        b.catch_up()
    there = [next(i for i, f in w.new("drive", who).store.items() if f["name"] == name)
             for who, name in (("ben", "Photo.jpg"), ("cat", "Thesis.pdf"))]
    budget = next(i for i, f in w.new("drive", "ann").store.items() if f["name"] == "Budget.pdf")
    [meeting], [todo] = w.new("calendar", "ann").store.values(), sum(w.new("tasks", "ann").task_store.values(), [])
    inbox = {k: m for k, m in letters(w, "ann").items() if "TRASH" not in m["labelIds"]}
    texts = [base64.urlsafe_b64decode(inbox["Both"]["raw"] + "===").decode(), meeting["description"], todo["notes"],
             said(w, "ann", budget)[1][1]]
    assert all(i in text for text in texts for i in there) and not any(i in text for text in texts for i in old.values())
    assert [g["email"] for g in meeting["attendees"]] == [at("ann", NEW), at("ben", NEW), at("dan", OLD)]
    assert inbox["Both"]["labelIds"] == (["STARRED"] if at_work else ["INBOX", "UNREAD"])
    assert ("Deleted" in inbox) is not at_work      # what she deleted there stays deleted
    left = {k["kind"] for k in b.get("status")["check"]["left"]}
    assert left == ({"shared_drive.not_copied", "gmail.labels_added"} if at_work else {"shared_drive.not_copied"})
    assert b.needs_you() == {}


def test_who_ends_their_sign_in_is_left_out_and_said_once(started):
    b, w = started.b, started.w
    b.every_half_hour()
    b.withdraw("ann")
    w.old("gmail", "ann").add_message(mail(at("ben", OLD), at("ann", OLD), "New one", "later", 9), ["INBOX"])
    w.old("drive", "ben").add_binary("Later.pdf", data=b"later")
    for _ in range(2):
        b.catch_up()
        assert jobs()[-2:] == [("delta", 0), ("verify_sample", 0)]
        [(who, todo)] = b.needs_you().items()
        assert who == f"{at('ann', OLD)} has to sign in again" and f"?account={b.aid}&u=ann%40{OLD}" in todo
        assert b.get("status")["headline"]["text"] == f"{LEFT} 1 person is left out for now."      # the client reads it: no name
    assert "Later.pdf" in drive(w, "ben") and "New one" not in letters(w, "ann")
    b.sign_in("ann")
    b.catch_up()
    assert set(letters(w, "ann")) == {"Budget", "Hello", "Bye", "New one"}
    assert b.needs_you() == {} and b.get("status")["headline"]["text"] == LEFT


def test_with_nobodys_sign_in_left_it_waits_and_says_so(started):
    b = started.b
    b.every_half_hour()
    b.withdraw("ann")
    b.withdraw("ben")
    for _ in range(2):
        b.catch_up()
        assert jobs()[-1:] == [("delta", 2)]      # refused before it began, so nothing follows it and nothing crashed (279)
        assert {i["kind"]: i["title"] for i in b.incidents() if i["kind"] != "parity_gate"} == {
            "crashed": "A catch-up could not start", "watch_signins": f"Nobody's sign-in to {OLD} works any more"}
        assert list(b.needs_you()) == [f"Nobody's sign-in to {OLD} works any more"]
    for name in ("ann", "ben"):
        b.sign_in(name)
    b.catch_up()
    assert jobs()[-2:] == [("delta", 0), ("verify_sample", 0)]
    assert b.needs_you() == {} and {i["kind"] for i in b.incidents()} == {"parity_gate"}      # Dan's drive


@pytest.mark.parametrize("lost, says", [("accounts", "was deleted"), ("licences", "has no licence")])
def test_whose_new_account_is_deleted_or_loses_its_licence_is_left_out_until_it_is_back(started, lost, says):
    b, w, who = started.b, started.w, at("ann", NEW)
    b.every_half_hour()
    there = getattr(w, lost)
    gone = there.pop(who)
    w.old("gmail", "ann").add_message(mail(at("ben", OLD), at("ann", OLD), "New one", "since then", 9), ["INBOX"])
    for _ in range(2):      # said once, and it is nobody's but the client's to give it back (lessons 225, 226, 313)
        b.catch_up()
        assert jobs()[-2:] == [("delta", 0), ("verify_sample", 0)] and who not in there
        [(what, todo)] = b.needs_you().items()
        assert what == "Someone's account can no longer be used" and f"{who} {says} in the new Workspace" in todo
    assert b.get("status")["headline"]["text"] == f"{LEFT} 1 person is left out for now."
    there[who] = gone
    b.catch_up()
    assert "New one" in letters(w, "ann")
    assert b.needs_you() == {} and b.get("status")["headline"]["text"] == LEFT


def test_without_a_free_licence_it_is_said_and_goes_on_once_there_is_one(company):
    b, w = company.b, company.w
    w.seats = 1      # the administrator's own
    begin(b)
    b.look()
    todo = b.needs_you()["2 people have no licence in the new Workspace"]
    assert f"{at('ann', NEW)}, {at('ben', NEW)}: Bitport could not give them one (none is free)" in todo
    assert drive(w, "ann") == drive(w, "ben") == {} and letters(w, "ann") == {}
    w.seats = 50
    b.every_half_hour()
    b.catch_up()
    assert w.licences[at("ann", NEW)] == w.licences[at("ben", NEW)] == STARTER
    assert drive(w, "ann") == {"Plans": {}, "Budget.pdf": {"ben": "writer"}, "Notes": {}, "Prices.pdf": {}}
    assert drive(w, "ben") == {"Photo.jpg": {"ann": "reader"}, "Leads.pdf": {}}      # a partner's file too (lesson 281)
    assert set(letters(w, "ann")) == {"Budget", "Hello", "Bye"}
    assert b.needs_you() == {} and b.get("status")["headline"]["text"] == LEFT


def test_who_has_no_licence_waits_for_one_and_everybody_else_goes_on(company):
    """Google refuses Ben's new account Drive, email and calendar, and whatever he writes there. It read "Migrated" once his
    contacts were in, was tried again in every pass, and his comment kept Ann's file from matching (lessons 313, 314)."""
    b, w = company.b, company.w
    w.seats = 2      # the administrator's own and Ann's
    begin(b)
    b.every_half_hour()
    for _ in range(2):
        for asked in w.held._svcs.values():
            asked.calls.clear()
        b.catch_up()
        assert jobs()[-2:] == [("delta", 0), ("verify_sample", 0)]
        assert not [c.calls for (side, _, who), c in w.held._svcs.items() if (side, who) == ("target", at("ben", NEW)) and c.calls]
        [(what, todo)] = b.needs_you().items()
        assert what == "1 person has no licence in the new Workspace" and f"{at('ben', NEW)}: Bitport could not give them one" in todo
    page = b.get("status")
    assert page["headline"]["text"] == "Nothing is running now. 1 of 2 people are migrated; 1 could not be finished."
    assert [(p["user"], p["status"]) for p in page["accountList"]] == [("ann", "Migrated"), ("ben", "Needs you")]
    assert at("ben", NEW) in b.switch_list()["licences"]["detail"]
    [there] = [i for i, f in w.new("drive", "ann").store.items() if f["name"] == "Budget.pdf"]
    assert said(w, "ann", there) == [(at("ann", NEW), "[Ben, 2024-03-04] Too high?")] and page["check"]["atParity"] == 1
    w.seats = 50
    b.catch_up()
    assert drive(w, "ben") == {"Photo.jpg": {"ann": "reader"}, "Leads.pdf": {}} and set(letters(w, "ben")) == {"Bye"}
    assert b.needs_you() == {} and b.get("status")["headline"]["text"] == LEFT and "licences" not in b.switch_list()
    assert not b.ledger("SELECT * FROM audit_log WHERE status='SKIPPED_NO_ACCESS'")      # the client's report would name it


SOME = "Some people have no Drive, email or calendar in the old Workspace"


@pytest.mark.parametrize("people, what, since, said, ben_is, page", [
    ("ben", "drive gmail calendar", "the start", SOME, "Migrated: Their old account has no Drive, email or calendar",
     "Everything is migrated and matches on both sides. Next: the domain switch, then your approval."),
    ("ann ben", "drive", "the start", "Nobody has their Drive in the old Workspace", "Migrated: Their old account has no Drive",
     "Nobody has their Drive in the old Workspace, so none of it was migrated. Everything else is migrated and matches on both "
     "sides. Next: the domain switch, then your approval."),
    ("ben", "drive", "the middle", SOME, "Not finished: Their old account has no Drive any more, and not all of their Drive was migrated",
     "Nothing is running now. 1 of 2 people are migrated; 1 could not be finished."),
    ("ann ben", "drive gmail calendar", "the end", "Nobody has their Drive, email and calendar in the old Workspace any more",
     "Migrated: Their old account has no Drive, email or calendar any more", f"{LEFT} Nobody has their Drive, email and calendar "
     "in the old Workspace any more: what is new there is no longer migrated.")])
def test_what_an_old_account_does_not_have_is_said_once_and_comes_once_it_has_it(
        company, monkeypatch, people, what, since, said, ben_is, page):
    """No licence in the old Workspace, a service switched off there, or its subscription has ended: before the first run, in
    the middle of it, or after it. It read "Everything is migrated", or nobody else came to an end either (lessons 315, 316)."""
    b, w, ben = company.b, company.w, at("ben", OLD)
    off = {(at(who, OLD), api) for who in people.split() for api in what.split()}
    for n in range(6):
        w.old("drive", "ben").add_binary(f"More {n}.pdf", data=b"%d" % n)
    w.old("people", "ben").add_contact("Supplier", email="supplier@partner.com")
    if since == "the start":
        w.off = off
    elif since == "the middle":
        keep = MigrationDB.record_mapping

        def recorded(db, who, sid, tid, kind, *a, **kw):
            keep(db, who, sid, tid, kind, *a, **kw)
            if who == ben and len(db.mapped_ids(ben, ("file",))) == 2:
                w.off = off
        monkeypatch.setattr(MigrationDB, "record_mapping", recorded)
    begin(b, "ann", "ben")
    b.every_half_hour()
    w.off = off
    w.old("gmail", "ann").add_message(mail(ben, at("ann", OLD), "New one", "since then", 9), ["INBOX"])
    for _ in range(2):
        for asked in w.held._svcs.values():
            asked.calls.clear()
        b.catch_up()
        assert jobs()[-2:] == [("delta", 0), ("verify_sample", 0)] and list(b.needs_you()) == [said]
        now = b.get("status")
        assert now["headline"]["text"] == page
        assert [f"{p['status']}: {p['note']}" for p in now["accountList"] if p["user"] == "ben"] == [ben_is]
    # Known since the last run: each place asks once, never for a whole series of tries.
    assert max(len(s.calls) for (side, api, who), s in w.held._svcs.items() if side == "source" and (who, api) in off) <= 8
    assert "supplier@partner.com" in str(w.new("people", "ben").contacts)
    w.off = set()
    b.catch_up()
    assert set(letters(w, "ann")) == {"Budget", "Hello", "Bye", "New one"} and set(letters(w, "ben")) == {"Bye"}
    assert {*(f"More {n}.pdf" for n in range(6)), "Photo.jpg"} <= set(drive(w, "ben"))
    there = next(i for i, f in w.new("drive", "ann").store.items() if f["name"] == "Budget.pdf")
    assert there in base64.urlsafe_b64decode(letters(w, "ann")["Budget"]["raw"] + "===").decode()      # lesson 320
    assert b.needs_you() == {} and b.get("status")["headline"]["text"] == LEFT
    assert not b.ledger("SELECT * FROM audit_log WHERE status IN ('FAILED', 'SKIPPED_NO_SERVICE')")


def test_only_the_old_companys_own_accounts_are_taken(company):
    b = company.b
    b.client.put(f"/api/v2/signins/client?account_id={b.aid}&domain={OLD}", json=CLIENT)
    assert "is a personal Google account here" in b.sign_in("ann", hd=None, domain="gmail.com").text
    assert f"is not an account of {OLD}" in b.sign_in("ann", hd="other.example", domain="other.example").text
    assert f"is not an account of {OLD}" in b.sign_in("ann", hd=NEW, domain=NEW).text
    assert b.get("signins")["signedIn"] == 0
    for _ in range(2):      # twice does no harm
        assert "is connected" in b.sign_in("ann").text
    assert b.get("signins")["signedIn"] == 1


def test_the_end(started, monkeypatch):
    """The last look at everything, the client's own page, the approval, and everything of Bitport's gone again."""
    import lifecycle
    b, w = started.b, started.w
    b.every_half_hour()
    b.post("final-checks")
    b.settle()
    assert jobs()[-4:] == [("final_checks", 0), ("delta", 0), ("verify_sample", 0), ("tally", 0)]
    r = b.client.post("/api/v2/client-link", json={"reason": "rehearsal", "account_id": b.aid})
    page = b.public.get(r.json()["url"])
    assert page.status_code == 200 and LEFT in page.text
    assert not [name for name in ("ann", "ben", "Archive", OLD, NEW) if name in page.text]
    b.post("migrations/approve")
    assert shared(w) == {"Sales": {"ann": "organizer", "ben": "writer"}}      # the administrator is out of it again
    ran = len(jobs())
    r = b.client.post("/api/v2/migrate/delta", json={"reason": "rehearsal", "account_id": b.aid, "services": ["all"]}).json()
    assert not r["ok"] and "approved as finished" in r["detail"]
    b.catch_up()
    assert len(jobs()) == ran and b.needs_you() == {}
    done = lifecycle.teardown(b.aid, lambda *_: {"ok": True, "detail": "removed"})
    assert done["signInsRemoved"] == [at("ann", OLD), at("ben", OLD)]
    assert "Link not active" in b.public.get(f"/api/v2/signin?account={b.aid}&u={at('ann', OLD)}").text


# ------------------------------------------------------------------------------------------------- the domain switch (283, 284)

THEIRS = "moved.example"      # what whoever runs the old Workspace calls it from then on


def they_move(w, *who):
    """Whoever runs the old Workspace gives people an address on another domain there."""
    for name in who:
        w.rename("source", at(name, OLD), at(name, THEIRS))


def given(b):
    """The new Workspace has the domain, and somebody presses Give everyone their address."""
    b.w.domains.add(OLD)
    r = b.client.post("/api/v2/cutover/addresses", json={"reason": "the domain is there", "account_id": b.aid}).json()
    b.settle()
    return r


def test_the_switch_is_prepared_followed_and_finished_by_the_sign_ins_alone(started):
    b, w = started.b, started.w
    b.every_half_hour()
    had = drive(w, "ann"), drive(w, "ben"), shared(w)
    # Nobody here can sign in there as an administrator: the list says whom to ask, and what only each person can look up.
    todo = b.switch_list(check=True)
    steps = todo["day"]["steps"]
    assert steps[1].startswith(f"Ask whoever runs the old Workspace, usually the company it was bought from, to let go of {OLD}.")
    assert not [x for x in steps if "sign in to admin.google.com as the admin" in x]
    assert todo["apps"]["message"]["to"] == [at("ann", OLD), at("ben", OLD)] and "myaccount.google.com/linkedapps" in todo["apps"]["message"]["text"]
    assert [x["label"] for x in todo["signins"]["rows"]] == [at("cat", OLD), at("dan", OLD)] and todo["signins"]["status"] == "action"
    assert todo["addresses"]["detail"].startswith("Bitport knows of 3 people and 1 group.")      # the new administrator's too
    assert [x["label"] for x in todo["addresses"]["rows"]] == ["Any other address"]

    they_move(w, "ann", "ben", "cat", "dan")
    w.lets_go(OLD)
    w.old("gmail", "ann").add_message(mail("x@partner.com", at("ann", OLD), "Last one", "late", 9), ["INBOX"])
    for _ in range(2):      # seen, and followed
        b.look()
    assert set(letters(w, "ann")) == {"Budget", "Hello", "Bye", "Last one"}
    half = b.switch_list()
    assert list(half) == ["", "switch"] and half["switch"]["title"] == "The domain switch is half done"
    assert half["switch"]["steps"][0].startswith(f"Ask whoever runs the old Workspace whether {OLD} is still listed")

    assert given(b)["detail"].startswith(f"4 addresses given on {OLD}.")
    assert set(w.accounts) == {at(n, OLD) for n in ("admin", "ann", "ben")} and list(w.groups) == [at("team", OLD)]
    for _ in range(2):
        b.look()
    done = b.switch_list()
    assert done[""]["sides"] == {"source": {"from": OLD, "to": THEIRS}, "target": {"from": NEW, "to": OLD}}
    assert {k: done[k]["status"] for k in ("finalDelta", "addresses", "oldAccounts", "apps")} == {
        "finalDelta": "ok", "addresses": "ok", "oldAccounts": "ok", "apps": "unknown"}
    assert done["apps"]["message"]["to"] == [at("ann", OLD), at("ben", OLD)]
    # One last catch-up after each half, and both find what they knew: the same files, shares, members and events as before.
    assert jobs()[-2:] == [("delta", 0), ("delta", 0)] and (drive(w, "ann"), drive(w, "ben"), shared(w)) == had
    assert [len(w.new("calendar", n).store) for n in ("ann", "ben")] == [1, 1]
    assert b.needs_you() == {} and {i["kind"] for i in b.incidents()} <= {"parity_gate", "domain_rename"}
    ran = len(jobs())
    b.look()
    assert len(jobs()) == ran      # one last run, and no more
    b.post("one-to-one/run", limit=0)      # Google still says the former addresses of whoever was in on something before (284)
    b.settle()
    assert {v for _, _, v in b.ledger("SELECT source_user, service, verdict FROM user_verification")} == {"IDENTICAL"}


def test_a_closed_old_workspace_ends_it_and_one_that_opens_again_goes_on(started):
    import domain_guard
    b, w = started.b, started.w
    b.every_half_hour()
    b.look()
    before, link = b.get("parity-gate"), b.link("ann")      # sent weeks ago
    they_move(w, "ann", "ben", "cat", "dan")      # with a new password each, and nobody is told: as good as closed
    w.lets_go(OLD)
    w.old("gmail", "ann").add_message(mail("x@partner.com", at("ann", OLD), "Last one", "late", 9), ["INBOX"])
    w.withdrawn |= set(w.holds)
    assert given(b)["ok"]
    ran = len(jobs())
    for _ in range(2):
        b.look()
    todo = b.switch_list()
    assert todo[""]["sides"]["source"] == {"from": OLD, "to": "no longer open to Bitport"}
    assert todo["finalDelta"]["status"] == "unknown" and "works any more, so there is none" in todo["finalDelta"]["detail"]
    assert todo["finalDelta"]["at"] and "oldAccounts" not in todo and todo["addresses"]["status"] == "ok"
    assert len(jobs()) == ran and b.needs_you() == {}      # nothing to start, and no alarm about an end that is one

    # Nobody is left to compare with, so nobody takes the last verdict away by looking again.
    r = b.client.post("/api/v2/final-checks", json={"reason": "rehearsal", "account_id": b.aid}).json()
    assert not r["ok"] and "What the last check found stands" in r["detail"]
    for what in ("one-to-one/run", "tally/run", "one-to-one/tenant/run"):
        b.post(what)
        b.settle()
    assert jobs()[ran:] == [("verify_sample", 2), ("tally", 2), ("tenant_verify", 2)]
    after = b.get("parity-gate")
    assert [after[k] for k in ("verdict", "users", "usersAtParity", "unverified")] == [
        before[k] for k in ("verdict", "users", "usersAtParity", "unverified")]

    # Ann finds out her new password and opens the link she has: Google offers every work account, and she is known again.
    domain_guard.forget_renames()
    assert "is connected" in b.sign_in("ann", hd=THEIRS, domain=THEIRS, link=link).text
    assert b.asked["hd"] == "*" and "login_hint" not in b.asked
    b.look()
    assert jobs()[-1] == ("delta", 0) and "Last one" in letters(w, "ann")
    assert b.switch_list()[""]["sides"]["source"] == {"from": OLD, "to": THEIRS}
    [(who, todo)] = b.needs_you().items()
    assert who.startswith("ben@") and "start a catch-up of everything on the Migrate tab" in todo


def test_who_gets_another_address_in_the_old_workspace_keeps_their_sign_in_and_their_shares(started):
    b, w = started.b, started.w
    b.every_half_hour()

    def sent_to_ann(address, name, n):
        d = w.old("drive", "ben")
        d.add_permission(d.add_binary(name, data=name.encode()), "user", "reader", email=address)
        w.old("gmail", "ann").add_message(mail("x@partner.com", address, name, "late", n), ["INBOX"])
        b.catch_up()
        assert drive(w, "ben")[name] == {"ann": "reader"} and name in letters(w, "ann")      # her account, no outsider's
    w.rename("source", at("ann", OLD), at("ann.smith", OLD))      # married
    sent_to_ann(at("ann.smith", OLD), "One.pdf", 9)
    w.rename("source", at("ann.smith", OLD), at("ann.smith", THEIRS))      # and the first of all to get the other domain
    sent_to_ann(at("ann.smith", THEIRS), "Two.pdf", 10)
    assert b.needs_you() == {} and b.switch_list()[""] is None      # Ben is still there: no switch yet
