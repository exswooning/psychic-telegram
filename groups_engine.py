"""
groups_engine.py
================
Migrate Google Groups: the groups themselves and who is in them.

Why this exists
---------------
Nothing created a group before this, and several things already depended on
groups existing on the far side:

  * every Drive ACL naming a group rather than a person -- acl_audit reports
    those as grants to an address the target does not have
  * SSO assignments targeting a group; sso.py resolves the target by email
    and skips the assignment when the group is missing
  * distribution lists and shared mailboxes, which are groups

A tenant's groups are its permission model, so migrating files without them
lands sharing that points nowhere.

What is copied, and what is not
-------------------------------
Copied: the group (email remapped to the target domain), its name and
description, and its members with their roles, each member's address run
through the identity map.

Not copied: group *settings* -- who can post, who can view the archive,
moderation. Those live behind the Groups Settings API, a different service
with its own scope. A group created here uses the target tenant's defaults,
which are usually more restrictive rather than less, so this fails toward
"someone cannot post" and not toward "the internet can read it".

Members who are not in the identity map are skipped, not invented: a group
that silently gains an unmapped external address is a data leak with a
plausible explanation.

A catch-up brings what was added since (lesson 224): a new group, a new member.
What Bitport brought before is left as the new Workspace has it now, a member or
a whole group removed there included. Nobody is ever taken out of a group: who
left one in the old Workspace is named on the list before a domain switch
(cutover.groups), for a person to decide.
"""
from __future__ import annotations

import argparse
import logging
import re
import sys
import domain_guard
import failpoints

from auth import AuthManager
from config import Settings
from pagination import next_page_token
from db import MigrationDB
from resilience import retry_on_google_error

log = logging.getLogger(__name__)

# Groups belong to the tenant, not to a person, so ledger rows need a
# source_user and there is no real one. Kept explicit rather than blank so a
# row is never mistaken for an orphan.
LEDGER_USER = "groups"

_COPY_KEYS = ("name", "description")
_RANK = {"OWNER": 3, "MANAGER": 2, "MEMBER": 1}


def _member_key(group: str, member: dict) -> str:
    return f"{group}:{(member.get('email') or member.get('type') or '').lower()}"


class GroupMigrator:
    def __init__(self, auth: AuthManager, db: MigrationDB, settings: Settings):
        self.auth = auth
        self.db = db
        self.settings = settings
        self.stats = {"groups": 0, "members": 0, "skipped": 0,
                      "members_skipped": 0, "failed": 0}

    # -- reading -------------------------------------------------------------
    def _dir(self, tenant: str, write: bool = False):
        return self.auth.directory(tenant, groups=write)

    def _adminless(self) -> bool:
        return getattr(getattr(self, "settings", None), "source_auth", "admin") == "user"

    def _ci(self, person: str):
        """Cloud Identity as a person who signed in (cloud-identity.groups.readonly, optional at sign-in)."""
        return self.auth._service("source", "cloudidentity", person)

    def _adminless_groups(self) -> list[dict]:
        """No admin: the groups each signed-in person is a direct member of, read as that person. A group with no
        signed-in member is not seen; a person who unticked the Groups permission is skipped by name."""
        import oauth_store
        self._readers: dict[str, tuple[str, str]] = {}
        out: dict[str, dict] = {}
        met: set[str] = set()
        for person in oauth_store.signed_in(self.settings.user_token_dir):
            token, seen, note = None, set(), f"groups-of:{person}"
            try:
                while True:
                    resp = self._ask(lambda p=person, t=token: self._ci(p).groups().memberships().searchDirectGroups(
                        parent="groups/-", query=f"member_key_id == '{p}'", pageToken=t).execute())
                    for m in resp.get("memberships", []):
                        email = ((m.get("groupKey") or {}).get("id") or "").lower()
                        if email and email not in out:
                            out[email] = {"email": email, "name": m.get("displayName") or email,
                                          "description": m.get("description", "")}
                            self._readers[email] = (person, m.get("group", ""))
                    token = next_page_token(resp, token, seen, "Cloud Identity direct groups")
                    if not token:
                        break
            except Exception as exc:  # noqa: BLE001 - one person's refusal must not end the pass
                log.warning("[groups] %s: their groups are unreadable, skipped (%s)", person, exc)
                self.db.log_audit(LEDGER_USER, note, "group", *(
                    ("FAILED", f"the groups of {person} could not be read: {exc}") if isinstance(exc, RuntimeError) else      # no answer
                    ("SKIPPED", f"no Groups permission from this person's sign-in: {exc}")))
                met.add(note)
        # What an earlier look met is over, also for somebody who no longer signs in.
        self.db.forget_grants(LEDGER_USER, [r[0] for r in self.db.conn.execute(
            "SELECT item_id FROM audit_log WHERE source_user=? AND item_id LIKE 'groups-of:%'", (LEDGER_USER,))
            if r[0] not in met], "group")
        return list(out.values())

    def _adminless_members(self, group_email: str) -> list[dict]:
        """A group's members, read as the signed-in member who found it; shaped like the Directory's members."""
        if not hasattr(self, "_readers"):
            self._adminless_groups()
        if group_email.lower() not in self._readers:
            raise RuntimeError("nobody who signed in is in it, so who is cannot be read")
        person, name = self._readers[group_email.lower()]
        out, token, seen = [], None, set()
        while True:
            resp = self._ask(lambda t=token: self._ci(person).groups().memberships().list(
                parent=name, view="FULL", pageToken=t).execute())
            for m in resp.get("memberships", []):
                roles = [r.get("name", "MEMBER") for r in m.get("roles", [])] or ["MEMBER"]
                out.append({"email": ((m.get("preferredMemberKey") or {}).get("id") or "").lower(),
                            "role": max(roles, key=lambda r: _RANK.get(r, 0)),
                            "type": "GROUP" if m.get("type") == "GROUP" else "USER"})
            token = next_page_token(resp, token, seen, "Cloud Identity group members")
            if not token:
                return out

    def read_groups(self, tenant: str) -> list[dict]:
        if tenant == "source" and self._adminless():
            return self._adminless_groups()
        svc = self._dir(tenant)
        out, token, seen = [], None, set()
        while True:
            resp = self._ask(lambda t=token: svc.groups().list(customer="my_customer", maxResults=200,
                                                               pageToken=t).execute())
            token = next_page_token(resp, token, seen, "Directory group inventory")
            out.extend(resp.get("groups", []))
            if not token:
                return out

    def read_members(self, tenant: str, group_email: str) -> list[dict]:
        if tenant == "source" and self._adminless():
            return self._adminless_members(group_email)
        svc = self._dir(tenant)
        out, token, seen = [], None, set()
        while True:
            resp = self._ask(lambda t=token: svc.members().list(groupKey=group_email, maxResults=200,
                                                                pageToken=t).execute())
            token = next_page_token(resp, token, seen, "Directory group-member inventory")
            out.extend(resp.get("members", []))
            if not token:
                return out

    # -- mapping -------------------------------------------------------------
    def target_email(self, source_email: str) -> str:
        """Same localpart, target domain.

        A group on a secondary domain keeps its localpart and lands on the
        primary, which is visible and correctable, rather than failing to
        create with a domain the target does not own.
        """
        local = (source_email or "").split("@")[0]
        return f"{local}@{self.settings.target_domain}"

    def _ask(self, call):
        """One call, tried again as every other service's is: a 503 on one insert used to cost the member, and on one list
        everybody in the group for a day (lesson 308)."""
        return retry_on_google_error(max_retries=self.settings.max_retries, base_delay=self.settings.base_backoff,
                                     max_delay=self.settings.max_backoff, label="groups")(call)()

    def _clashes(self, source_emails: list[str]) -> dict[str, str]:
        """{source group: the group that keeps the name}. sales@ on two source domains is two groups, and both
        would land on one target address: each one's members would then get the other's mail."""
        home = f"@{self.settings.source_domain}".lower()
        keeper: dict[str, str] = {}
        out = {}
        for email in sorted(source_emails, key=lambda e: (not e.endswith(home), e)):
            first = keeper.setdefault(self.target_email(email).lower(), email)
            if first != email:
                out[email] = first
        return out

    def _member_target(self, member: dict) -> str | None:
        email = (member.get("email") or "").lower()
        if not email:
            return None
        mapped = self.db.resolve_identity(email)
        if mapped:
            return mapped
        # A group member can be another group. Those are remapped by the same
        # localpart rule, because the identity map only holds people.
        if member.get("type") == "GROUP" and email not in getattr(self, "_clashing", {}):
            return self.target_email(email)
        return None

    # -- writing -------------------------------------------------------------
    def migrate(self, catch_up: bool = False) -> dict:
        existing = {g.get("email", "").lower() for g in self.read_groups("target")}
        source_groups = self.read_groups("source")
        self._clashing = self._clashes([(g.get("email") or "").lower() for g in source_groups])
        for i, g in enumerate(source_groups, 1):
            print(f"  [{i}/{len(source_groups)}] {g.get('email', '?')}", flush=True)
            src_email = (g.get("email") or "").lower()
            tgt_email = self.target_email(src_email)
            if src_email in self._clashing:
                self.db.log_audit(LEDGER_USER, src_email, "group", "FAILED",
                                  f"{tgt_email} already belongs to {self._clashing[src_email]}: two groups must not be "
                                  "merged. Create this one by hand under another address")
                self.stats["failed"] += 1
                continue
            if tgt_email.lower() in existing:
                # Idempotent like every other engine here: a resumed run must
                # not leave two groups with one purpose.
                if not self.settings.dry_run:
                    self.db.record_mapping(LEDGER_USER, src_email, tgt_email, "group")
                    self.db.log_audit(LEDGER_USER, src_email, "group", "SUCCESS", f"already there as {tgt_email}")
                self.stats["skipped"] += 1
                self._sync_members(src_email, tgt_email, catch_up)
                continue
            # After a domain switch, a group nobody has given its new address yet is still there under the former one.
            former = (domain_guard.former_address(tgt_email, getattr(self.settings, "account_id", None)) or "").lower()
            if former in existing:
                self.db.log_audit(LEDGER_USER, src_email, "group", "FAILED",
                                  f"their group there is still {former}: give it the address {tgt_email} (Give everyone their "
                                  "address, on the checklist). No second group was made")
                self.stats["failed"] += 1
                continue
            if catch_up and self.db.get_target_id(LEDGER_USER, src_email, "group"):
                self.stats["skipped"] += 1      # made before, and removed in the new Workspace since
                continue
            if self.settings.dry_run:
                log.info("[DRY RUN] would create group %s", tgt_email)
                self.stats["groups"] += 1
                continue
            body = {"email": tgt_email}
            for k in _COPY_KEYS:
                if g.get(k):
                    body[k] = g[k]
            try:
                created = self._ask(lambda b=body: self._dir("target", write=True).groups().insert(body=b).execute())
                failpoints.hit("groups.created", created)
            except Exception as exc:  # noqa: BLE001
                self.db.log_audit(LEDGER_USER, src_email, "group", "FAILED", str(exc))
                self.stats["failed"] += 1
                continue
            self.db.record_mapping(LEDGER_USER, src_email, tgt_email, "group")
            self.db.log_audit(LEDGER_USER, src_email, "group", "SUCCESS",
                              f"created as {tgt_email}")
            self.stats["groups"] += 1
            self._sync_members(src_email, tgt_email)
        return self.stats

    def _sync_members(self, src_email: str, tgt_email: str, catch_up: bool = False) -> None:
        try:
            members = self.read_members("source", src_email)
        except Exception as exc:  # noqa: BLE001
            self.db.log_audit(LEDGER_USER, src_email, "group", "FAILED",
                              f"its members could not be read: {exc}")
            self.stats["failed"] += 1
            return
        if catch_up:
            members = [m for m in members if not self.db.get_target_id(LEDGER_USER, _member_key(src_email, m), "group_member")]
            if not members:
                return
        try:
            already = {(m.get("email") or "").lower(): m.get("role", "MEMBER")
                       for m in self.read_members("target", tgt_email)}
        except Exception:  # noqa: BLE001 - a group made a second ago may not be readable yet
            already = {}

        for m in members:
            mapped = self._member_target(m)
            key = _member_key(src_email, m)
            if m.get("type") == "CUSTOMER":
                self.db.log_audit(LEDGER_USER, key, "group_member", "SKIPPED_WHOLE_ORGANISATION",
                                  f"everyone in the organisation is a member: add that to {tgt_email} by hand")
                self.stats["members_skipped"] += 1
                continue
            if not mapped:
                # Not invented. A group that silently gains an unmapped
                # address is a data leak with a plausible explanation.
                self.db.log_audit(LEDGER_USER, key, "group_member",
                                  "SKIPPED_UNMAPPED_IDENTITY",
                                  f"no mapping for {m.get('email')}")
                self.stats["members_skipped"] += 1
                continue
            if mapped.lower() in already:
                # A prior insert may have landed immediately before a kill.
                # The target membership inventory is authoritative; restore
                # the missing ledger row while keeping the member count stable.
                self.stats["members_skipped"] += 1
                if self.settings.dry_run:
                    continue
                role = m.get("role", "MEMBER")
                # Raised to the source's role, never lowered: the target's own admin may have promoted someone.
                if _RANK.get(role, 0) > _RANK.get(already[mapped.lower()], 0):
                    try:
                        self._ask(lambda who=mapped, r=role: self._dir("target", write=True).members().patch(
                            groupKey=tgt_email, memberKey=who, body={"role": r}).execute())
                    except Exception as exc:  # noqa: BLE001
                        self.db.log_audit(LEDGER_USER, key, "group_member", "FAILED", f"role {role} not set: {exc}")
                        self.stats["failed"] += 1
                        continue
                self.db.record_mapping(LEDGER_USER, key,
                                       f"{tgt_email}:{mapped}", "group_member")
                self.db.log_audit(LEDGER_USER, key, "group_member", "SUCCESS", "already a member")
                continue
            if self.settings.dry_run:
                self.stats["members"] += 1
                continue
            body = {"email": mapped, "role": m.get("role", "MEMBER")}
            try:
                created = self._ask(lambda b=body: self._dir("target", write=True).members().insert(
                    groupKey=tgt_email, body=b).execute())
                failpoints.hit("groups.member.created", created)
            except Exception as exc:  # noqa: BLE001
                # 409: a member already (the list above could not be read, or a retried insert had landed).
                if not re.search(r"\b409\b|already exists", str(exc), re.I):
                    self.db.log_audit(LEDGER_USER, key, "group_member", "FAILED",
                                      str(exc))
                    self.stats["failed"] += 1
                    continue
            self.db.record_mapping(LEDGER_USER, key, f"{tgt_email}:{mapped}",
                                   "group_member")
            self.db.log_audit(LEDGER_USER, key, "group_member", "SUCCESS")
            self.stats["members"] += 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--account-id", type=int)
    ap.add_argument("--inventory", action="store_true",
                    help="list source groups and member counts, write nothing")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    s = Settings(account_id=args.account_id) if args.account_id else Settings()
    if args.dry_run:
        s.dry_run = True
    db = MigrationDB(s.db_path)
    mig = GroupMigrator(AuthManager(s), db, s)

    if args.inventory:
        groups = mig.read_groups("source")
        print(f"{len(groups)} group(s) in {s.source_domain}\n")
        for i, g in enumerate(groups, 1):
            email = g.get("email", "?")
            print(f"  [{i}/{len(groups)}]", end="", flush=True)
            try:
                n = len(mig.read_members("source", email))
            except Exception:  # noqa: BLE001
                n = -1
            print(f"  {email:44s} {g.get('name','')[:28]:30s} "
                  f"{n if n >= 0 else '?'} member(s) -> {mig.target_email(email)}")
        return 0

    stats = mig.migrate()
    print(f"\ngroups created {stats['groups']}, existing {stats['skipped']}, "
          f"members added {stats['members']}, members skipped "
          f"{stats['members_skipped']}, failed {stats['failed']}")
    if s.dry_run:
        print("dry run -- nothing was written.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
