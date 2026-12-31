"""
verify_scopes.py
================
Which DWD scopes are *actually* authorised, one at a time.

Why this is the only honest check
---------------------------------
Google gives no API to read a domain-wide delegation entry, so "are the
scopes granted?" cannot be answered by asking. It can only be answered
functionally: try to mint a delegated token and see whether Google issues
one.

The useful property is that a token request is all-or-nothing. Ask for ten
scopes with one unauthorised and the whole request fails with
`unauthorized_client` -- which tells you something is wrong and nothing
about what. Asking for exactly one scope at a time turns that into a
per-scope answer, and needs no API call at all: the token exchange itself
fails. That also separates "scope not delegated" (fixable in the Admin
console) from "API not enabled in the Cloud project" (a different console,
a different fix), which a single API call would conflate.

Reading the current grant
-------------------------
The same mechanism answers "what is already delegated?", which matters
because the console's only way to change an existing entry is
**Overwrite**, and overwrite replaces the scope list wholesale -- anything
omitted is revoked. So before overwriting, run this to learn the live set,
union it with what you need, and submit that. dwd_helper.py --merge does
exactly this. Overwriting with a hand-written list instead is how a working
migration loses `gmail.readonly` at 2am.

    python3 verify_scopes.py --tenant source
    python3 verify_scopes.py --tenant target --scopes a,b,c
    python3 verify_scopes.py --tenant source --json
"""

from __future__ import annotations

import logging

import argparse
import functools
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import Settings  # noqa: E402


def _key_and_subject(settings: Settings, tenant: str) -> tuple[str, str]:
    if tenant == "source":
        return settings.source_sa_key, settings.source_admin
    return settings.target_sa_key, settings.target_admin


NO_ANSWER = "Google did not answer"


def probe_scope(key_path: str, subject: str, scope: str | list[str],
                timeout: int = 30) -> tuple[bool | None, str]:
    """Mint a token for exactly this one scope. (ok, detail).

    ok is None when the failure says nothing about the scope: no answer, or the admin, the key or this server's clock was
    rejected. Read as "not granted", a Wi-Fi drop made a catch-up open a client's Admin console to grant everything again,
    with a list that left out whatever else was live (infinexcreation.com, 31 Dec 2026, lesson 220).

    A list may be passed instead, which mints one token for the whole set.
    That is deliberately the *opposite* of what this module is for -- a
    combined request cannot say which scope failed -- but it is the cheap
    screening question: one call answers "is anything missing at all?", and
    only a failure needs the per-scope walk to find out what. See
    scope_guard.py, which pays one token mint on the happy path instead of
    one per scope before every migration.
    """
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account
    from resilience import TRANSPORT_ERRORS

    wanted = [scope] if isinstance(scope, str) else list(scope)
    try:
        creds = service_account.Credentials.from_service_account_file(
            key_path, scopes=wanted).with_subject(subject)
        creds.refresh(functools.partial(Request(), timeout=timeout))
        return True, ""
    except Exception as exc:      # noqa: BLE001 - the failure IS the result
        msg = str(exc)
        if "unauthorized_client" in msg:
            return False, "not delegated"
        if "invalid_grant" in msg:
            return None, f"subject rejected ({subject})"
        if "access_denied" in msg:
            return False, "access_denied — scope refused for this subject"
        if isinstance(exc, TRANSPORT_ERRORS) or getattr(exc, "retryable", False):
            return None, f"{NO_ANSWER}: {msg[-110:]}"      # the end names the cause
        return False, msg[:110]


def unanswered(rows: list[dict]) -> str:
    """Why these rows do not say what is granted; "" when each is Google's own yes or no."""
    return next((r["detail"] for r in rows if r["ok"] is None), "")


def verify(settings: Settings, tenant: str,
           scopes: list[str]) -> list[dict]:
    key, subject = _key_and_subject(settings, tenant)
    # ValueError, not SystemExit: this is a library function, and dwd_helper
    # calls it from inside a try/except that catches Exception. SystemExit
    # derives from BaseException, so raising it here killed the caller
    # outright instead of letting it fall back to submitting the scope list
    # unmerged.
    if not os.path.isfile(key):
        raise ValueError(f"no service-account key for {tenant} at {key}")
    if not subject:
        raise ValueError(f"{tenant.upper()}_ADMIN is not set")
    out, silent = [], ""
    for sc in scopes:
        ok, detail = (None, silent) if silent else probe_scope(key, subject, sc)
        if ok is None and not silent:
            ok, detail = probe_scope(key, subject, sc)      # one lost request is asked again
            silent = detail if ok is None else ""           # the rest would wait as long for the same
        out.append({"scope": sc, "ok": ok, "detail": detail})
    return out


# Scopes worth GRANTING but deliberately never REQUIRED.
#
# The asymmetry is the whole point, and getting it backwards is expensive:
#
#   granting a scope nobody requests   costs nothing (a console grant is
#                                      monotonic)
#   requesting a scope nobody granted  fails the ENTIRE token exchange, for
#                                      every feature, on that tenant
#
# So anything here rides along on the Admin Console paste line and on what
# full_setup grants, while the feature behind it builds its own single-scope
# credential and degrades to a named reason when the grant is absent. Adding
# one of these to required_scopes() instead would break every migration on
# every tenant that had not re-pasted -- and scope_guard would then correctly
# refuse to start them, making the breakage total rather than partial.
OPTIONAL_SCOPES = {
    # Per-account plan (Business Starter/Standard/Plus, Enterprise,
    # Frontline) in the tenant inventory panel. See
    # tenant_inventory.LICENSING_SCOPE.
    "https://www.googleapis.com/auth/apps.licensing",
    # Creating groups: the migration writes them on the TARGET, and the
    # seeder writes them on the SOURCE so a rehearsal tenant has the
    # group-typed Drive ACLs a real tenant's permissions are mostly made of.
    #
    # Optional in the sense this set means: absent, group seeding and group
    # migration are skipped and everything else still runs. It has to be on
    # the console LINE regardless, or nobody can turn it on later without a
    # second hand-pasted grant -- which is how the group migration came to
    # be unrunnable by construction, requesting a scope at runtime that was
    # advertised nowhere.
    "https://www.googleapis.com/auth/admin.directory.group",
    # Emptying the trash on a seeder reset. gmail.modify can only trash, and
    # Gmail keeps trashed mail for 30 days -- during which a "wiped" tenant
    # still holds the whole corpus, and the migrator (which lists with
    # includeSpamTrash and preserves the TRASH label deliberately) would
    # copy it. Measured: users the reset had emptied held INBOX=2,
    # TRASH=1444, and getProfile said 2 because messagesTotal excludes
    # Trash, which is how the reset was verified as working.
    #
    # The broadest scope in this file by a distance -- full mailbox access.
    # It rides the console line like the rest so it can be switched on
    # without a second hand-pasted grant, and the reset degrades to trash()
    # by name when it is absent rather than failing.
    "https://mail.google.com/",
    # --fit-to-licenses: reads current seat usage via the Reports API so the
    # seeder can size itself to whatever the tenant actually has free,
    # instead of a fixed user count that may not fit. Read-only, and rides
    # the line for the identical reason as the rest of this set -- the
    # Quick Setup panel showed this one "not granted" with no way to grant
    # it short of a second hand-pasted line, which is exactly the breakage
    # this set exists to prevent.
    "https://www.googleapis.com/auth/admin.reports.usage.readonly",
}


def every_toggle_scopes(settings: Settings, tenant: str) -> set[str]:
    """Every scope the code could ask for under ANY feature toggle.

    required_scopes() answers "what does THIS configuration request", which
    is the right question before starting a run and the wrong one before
    writing a grant. Confirmed live and expensively: migrate_chat defaults
    off, so chat.memberships.readonly was never in the granted line -- and
    the moment Chat was switched on, the whole token request failed with
    `unauthorized_client`, taking Drive, Gmail and everything else with it,
    because a delegated request is all-or-nothing.

    A console grant is monotonic: authorising a scope nobody requests costs
    nothing. So the line that gets written covers every toggle, and turning
    a feature on later needs no second visit to the Admin Console -- which
    matters more than it sounds, since each edit replaces the whole line and
    re-triggers propagation for the entire grant.
    """
    import dataclasses

    from config import TRANSFER_MODES

    import scope as scope_mod

    out: set[str] = set()
    combos = [
        {"transfer_mode": m, "migrate_gmail_settings": g, "migrate_chat": c,
         "chat_space_mode": cm, "migrate_contacts": co, "migrate_tasks": t,
         "migrate_sso": ss, "migrate_calendar_acls": ca,
         # chat_allow_delete is a toggle like any other here. Added late,
         # and omitting it meant chat.delete never reached a written grant
         # -- so turning the flag on could only ever produce the
         # unauthorized_client this function exists to prevent.
         "chat_allow_delete": cd,
         # Groups and rooms: each widens only the directory grant, and a
         # setup that never wrote them left "full fidelity" nothing to turn on.
         "migrate_groups": gr, "migrate_resources": rs,
         # Only ever adds a scope, so on in every combination rather than doubling them.
         "migrate_forms": True, "migrate_keep": True, "migrate_shared_contacts": True}
        for m in TRANSFER_MODES
        for g in (False, True)
        for c in (False, True)
        for cm in ("direct", "import")
        for co in (False, True)
        for t in (False, True)
        for ss in (False, True)
        for ca in (False, True)
        for cd in (False, True)
        for gr in (False, True)
        for rs in (False, True)
    ]
    for combo in combos:
        try:
            variant = dataclasses.replace(settings, **combo)
        except Exception:      # noqa: BLE001 - a field this build lacks
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            continue
        try:
            out |= set(scope_mod.oauth_scopes(variant)[tenant])
        except Exception:      # noqa: BLE001 - skip an invalid combination
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            continue
    return out


# The transfer modes a launch can choose. link_flip is never offered (it makes a
# source file public for a moment), so its write scopes are never granted.
OFFERED_TRANSFER_MODES = ("download_upload", "server_side")


def customer_source(settings) -> bool:
    """A source nobody declared a sandbox is somebody's real tenant: no seed key (write
    scopes) is made on it and nothing moves files out of it. Its one write scope is
    `drive`, for server-side copy -- auth.ReadOnlyDrive lets through only files.copy into
    the run's own staging drive on the target; every other source write is refused."""
    import domain_guard
    try:
        return domain_guard.is_protected(getattr(settings, "source_domain", "") or "")
    except Exception:      # noqa: BLE001 - unknown: treat as a customer, the safe side
        return True


def migrate_source_scopes(settings: Settings) -> list[str]:
    """Exactly what a migration requests from the source, in every transfer mode a
    launch can choose. The seeder has a key of its own (separate_credentials), so
    nothing here is there for it: the migration's source key holds no write scope
    it does not itself use -- `drive` for a server-side copy and
    admin.directory.user.security for the SSO pass, and nothing else.

    Every migration pass on, whatever THIS process has switched off: a line written
    from a process that had dropped Chat would leave Chat ungrantable for good.
    """
    import dataclasses

    import fidelity
    out: set = set()
    for mode in OFFERED_TRANSFER_MODES:
        for on in (True, False):
            for chat_mode in ("direct", "import"):
                try:
                    variant = dataclasses.replace(
                        settings, transfer_mode=mode, chat_space_mode=chat_mode,
                        chat_allow_delete=False, **{f: on for f in fidelity.OPTIONAL})
                except TypeError:      # a stand-in settings object, not the dataclass
                    variant = settings
                out |= set(required_scopes(variant, "source"))
    return sorted(out)


SOURCE_AUDIT_SCOPE = "https://www.googleapis.com/auth/admin.reports.audit.readonly"


def grant_scopes(settings: Settings, tenant: str) -> list[str]:
    """Everything to put on the Admin Console line for this tenant.

    The SOURCE line is the migration's own set, exactly (migrate_source_scopes):
    the seeder writes with its own key and its own line. Before that one key held
    both, so a migration's source credential could write.

    Wider than required_scopes() in two directions, both deliberate:
    OPTIONAL_SCOPES (features that degrade rather than fail), and every
    scope any feature toggle could ever need. Use this wherever a grant is
    being *written*; use required_scopes() wherever the question is "may
    this run start".
    """
    if tenant == "source":
        out = migrate_source_scopes(settings)
        import domain_guard
        if domain_guard.is_protected(getattr(settings, "source_domain", "") or ""):
            # Read-only: Google's own audit log of the source, so a change there can be
            # attributed to a person or to this tool's client. Live, dharan.gov.np: Form
            # copies appeared with nothing in Bitport's code that writes them.
            out = sorted(set(out) | {SOURCE_AUDIT_SCOPE})
        return out
    want = set(required_scopes(settings, tenant)) | OPTIONAL_SCOPES
    try:
        want |= every_toggle_scopes(settings, tenant)
    except Exception:      # noqa: BLE001 - never make a grant impossible
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
    return sorted(want)


def required_scopes(settings: Settings, tenant: str,
                    include_seed: bool = False) -> list[str]:
    """Everything the code will request against this tenant.

    Union rather than the migration set alone: the source is also written
    to by the seeder and by account provisioning, and a scope the code
    requests but the console has not authorised fails the *whole* token
    request, not just that feature.
    """
    import scope as scope_mod

    from provision import DIRECTORY_WRITE_SCOPE

    want = set(scope_mod.oauth_scopes(settings)[tenant])
    # And the baseline, every optional pass off. They are all on by default, but
    # one a tenant cannot grant is switched off at run time (fidelity.
    # drop_ungranted) and the run then asks for the read-only scope it replaced
    # (calendar.readonly for calendar) -- which must be in the grant too:
    # delegation matches the exact strings requested.
    import dataclasses

    import fidelity
    try:
        base = dataclasses.replace(settings, **{f: False for f in fidelity.OPTIONAL})
        want |= set(scope_mod.oauth_scopes(base)[tenant])
    except TypeError:      # a stand-in settings object, not the dataclass
        pass
    if tenant == "target" and getattr(settings, "auto_provision_users", True):
        # Accounts are created on the target only, and only by the pass that makes them and syncs their profiles
        # (AUTO_PROVISION_USERS, main._ensure_target_accounts); with it off the line needs no write to the directory
        # (narrowed 27 Dec 2026, lesson 148). Creating test users on the source is the seeder's, with its own key.
        want.add(DIRECTORY_WRITE_SCOPE)
    want.add("https://www.googleapis.com/auth/admin.directory.user.readonly")
    if include_seed and tenant == "source":
        try:
            from seed_loader import load_seed_sandbox

            want |= set(load_seed_sandbox().SEED_SCOPES)
        except Exception:      # noqa: BLE001 - seeding is optional
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
    return sorted(want)


def scopes_for_purpose(settings: Settings, tenant: str,
                       purpose: str) -> list[str]:
    """What this tenant's delegation should hold, given what it is for.

    Setup grants the union, so a tenant is immediately usable either way.
    The moment a purpose is chosen, the grant should narrow to it -- and for
    a migration that is not tidiness, it is the safety property the whole
    tool rests on.

    The source side of a migration is READ-ONLY by construction: a
    credential that cannot write cannot damage a client's live tenant,
    whatever a bug or an operator does next. Seeding needs the opposite --
    drive, gmail.insert, chat.spaces -- because writing fabricated data into
    the source is its entire job. Leave the seed grant in place and choose
    migrate, and the source credential can still write. The guarantee is
    gone and nothing says so.

    So: "seed" keeps the write scopes, "migrate" drops them. The target side
    is unaffected either way -- it is written to in both modes.
    """
    if purpose not in ("seed", "migrate"):
        raise ValueError(f"purpose must be 'seed' or 'migrate', got {purpose!r}")
    # Only the SOURCE narrows. A migration writes to the target by
    # definition, so removing its write scopes would break the thing being
    # protected.
    include_seed = (purpose == "seed") or tenant == "target"
    want = set(required_scopes(settings, tenant, include_seed=include_seed))
    want |= OPTIONAL_SCOPES
    try:
        want |= every_toggle_scopes(settings, tenant)
    except Exception:      # noqa: BLE001 - never make a grant impossible
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
    if not include_seed:
        # An ALLOWLIST, not a subtraction.
        #
        # Dropping the seeder's scopes was the obvious move and it is not
        # enough: the union grant also carries provisioning and reset
        # scopes, so a source narrowed only by removing SEED_SCOPES was
        # left holding https://mail.google.com/ (full Gmail, including
        # delete), admin.directory.user (create AND delete accounts),
        # admin.directory.user.security, admin.directory.group,
        # apps.licensing, gmail.settings.basic and chat.delete.
        #
        # Every one of those is a write scope on a tenant the tool promises
        # it cannot write to. A denylist has to be right about every scope
        # that exists now and every one added later; an allowlist only has
        # to be right about what reading actually needs.
        want = {sc for sc in want if _reads_only(sc)}
    return sorted(want)


# Read-only extras a migration legitimately needs beyond the .readonly
# suffix rule. Deliberately empty: every scope the source side currently
# needs either ends in .readonly or is not needed for reading at all.
# Anything added here should come with the reason it cannot be read-only.
SOURCE_READ_EXTRAS: set = set()


def _reads_only(scope: str) -> bool:
    """Can this scope only read?

    The suffix is Google's own convention and the only signal available
    without a per-scope table that would go stale. Anything else is treated
    as a write scope and refused on a migration's source -- the safe
    direction to be wrong in, since a missing read scope fails loudly on the
    first call while a surviving write scope fails silently, forever, until
    something uses it.
    """
    return scope.endswith(".readonly") or scope in SOURCE_READ_EXTRAS


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[3])
    ap.add_argument("--tenant", choices=["source", "target"], required=True)
    ap.add_argument("--scopes", help="comma-separated; default is everything "
                                     "the code requests for this tenant")
    ap.add_argument("--no-seed", action="store_true",
                    help="exclude the seeder's write scopes")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    settings = Settings()
    scopes = ([s.strip() for s in args.scopes.split(",") if s.strip()]
              if args.scopes
              else required_scopes(settings, args.tenant, not args.no_seed))

    try:
        rows = verify(settings, args.tenant, scopes)
    except ValueError as exc:
        raise SystemExit(str(exc))
    if unanswered(rows):
        raise SystemExit(f"could not check {args.tenant}, this says nothing about its scopes: {unanswered(rows)}")
    live = [r["scope"] for r in rows if r["ok"]]
    missing = [r for r in rows if not r["ok"]]

    if args.json:
        print(json.dumps({"tenant": args.tenant, "live": live,
                          "missing": [r["scope"] for r in missing],
                          "rows": rows}, indent=2))
    else:
        key, subject = _key_and_subject(settings, args.tenant)
        print(f"DWD scopes on {args.tenant} (as {subject})\n")
        for r in rows:
            mark = "OK  " if r["ok"] else "MISS"
            tail = f"  -- {r['detail']}" if r["detail"] else ""
            print(f"  {mark} {r['scope'].rsplit('/', 1)[-1]:34}{tail}")
        print()
        print(f"  {len(live)}/{len(rows)} delegated")
        if missing:
            print("\n  Missing, and every token request that includes one of "
                  "these fails\n  entirely -- not just the feature that needs "
                  "it:")
            for r in missing:
                print(f"    {r['scope']}")
            print("\n  Grant them together with the live ones above: the "
                  "console's only\n  way to change an existing entry is "
                  "Overwrite, which replaces the\n  whole list.")
    return 0 if not missing else 1


if __name__ == "__main__":
    raise SystemExit(main())
