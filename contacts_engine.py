"""
contacts_engine.py
==================
Personal contacts, via the People API.

Why this is worth building before more glamorous things
------------------------------------------------------
It is the gap users notice within an hour of cutover. Revision history going
missing is discovered weeks later by one person; an empty contact list is
discovered immediately by everyone, and it is the kind of loss that makes a
technically successful migration feel like a failure.

What migrates
-------------
Names, every email address and phone number, organisations, addresses,
birthdays, other dates, notes, URLs, chat names, a contact's own photo, the
contact groups ("labels") it belongs to and whether it is starred. Group membership is applied after the
contacts exist, because a group cannot reference a person who has not been
created yet; it is compared again in every catch-up (_follow_members).

What does not
-------------
  * The "Other contacts" auto-collected list itself: the API cannot write into it. Its people are copied as
    ordinary contacts in the group OTHER_GROUP instead (migrate_other_contacts), because Gmail's compose
    suggestions come mostly from it and a migrated user found nobody to address (designzgenius, 20 Dec 2026).
  * Directory contacts, which are not personal data at all -- they come from
    the target tenant's own directory once accounts exist.
"""

from __future__ import annotations

import json
import logging
import failpoints

from sample_budget import Budget
from pagination import next_page_token

from account_in_use import edited_there, follows, keeps, kept_time, written_now
from verification_reads import status_of
from resilience import (PermanentAPIError, RateLimiter, retry_on_google_error,
                        shutdown_requested)

log = logging.getLogger(__name__)

# An anniversary, a chat name and the like: left behind without a word until lesson 266. Only what stands in the contact
# itself: of somebody with a Google account, People adds their public profile.
ALSO = ("events", "imClients", "sipAddresses", "calendarUrls", "externalIds", "genders", "interests", "locales", "locations",
        "miscKeywords")
# Fields accepted on create. `memberships` is deliberately absent: group
# membership is applied in a second pass, once both sides exist.
WRITE_FIELDS = [
    "names", "emailAddresses", "phoneNumbers", "organizations", "addresses",
    "biographies", "birthdays", "urls", "nicknames", "occupations",
    "relations", "userDefined", *ALSO,
]
# Everything worth copying off a Person. Requested explicitly because the API
# returns almost nothing by default. metadata carries sources[].updateTime, which
# is the only way to tell a contact that has changed since it was copied from one
# that has not. Without it every already-migrated contact looks identical forever.
PERSON_FIELDS = ",".join((*WRITE_FIELDS, "memberships", "photos", "metadata"))


def _strip_source_metadata(value):
    """Remove per-field `metadata` before writing a contact.

    people.connections.list returns every field annotated with where it came
    from -- `metadata.source.id`, pointing at a record in the SOURCE tenant.
    Sending that back to createContact fails the whole call with:

        HTTP 400 (INVALID_ARGUMENT): Fields with source ids are not allowed.

    Confirmed live: every contact of every user failed this way, 50 for 50
    on a two-user canary, while Drive, Calendar and Tasks in the same run
    succeeded. The ids describe provenance in a tenant the target knows
    nothing about, so there is nothing to preserve by keeping them -- the
    target assigns its own.

    Recursive because these fields are lists of dicts (several phone
    numbers, each with its own metadata), and dict-or-list because
    WRITE_FIELDS holds both shapes.
    """
    if isinstance(value, list):
        return [_strip_source_metadata(v) for v in value]
    if isinstance(value, dict):
        return {k: _strip_source_metadata(v) for k, v in value.items()
                if k != "metadata"}
    return value


def _name_text(name: dict) -> str:
    """A searchable fallback for a secondary name the People API cannot store as
    a second name on the target contact source."""
    display = (name.get("displayName") or "").strip()
    if display:
        return display
    return " ".join(str(name.get(field) or "").strip()
                    for field in ("honorificPrefix", "givenName", "middleName",
                                  "familyName", "honorificSuffix")
                    if str(name.get(field) or "").strip())


def _source(value: dict) -> str | None:
    """Whether a value stands in the contact itself (CONTACT) or in the person's Google profile."""
    return ((value.get("metadata") or {}).get("source") or {}).get("type")


def _contact_write_body(person: dict) -> tuple[dict, int]:
    """Build a People API write body, collapsing source/profile name variants.

    People can return more than one name for a person because values can come
    from both CONTACT and PROFILE sources. The migration removes source IDs
    before writing, so those values would all become names on one target
    contact source and Google rejects the whole create/update. Keep the
    primary (or first) structured name and retain distinct alternatives as
    nicknames so their searchable text is not discarded.
    """
    body = {}
    for field in WRITE_FIELDS:
        values = [v for v in person.get(field) or [] if field not in ALSO or _source(v) in (None, "CONTACT")]
        if field in ("birthdays", "biographies", "genders"):      # of these Google takes one, and refuses the whole contact for two
            values = sorted(values, key=lambda v: _source(v) != "CONTACT")[:1]
        if values:
            body[field] = _strip_source_metadata(values)
    names = person.get("names") or []
    if len(names) <= 1:
        return body, 0

    def priority(name):
        metadata = name.get("metadata") or {}
        source = metadata.get("source") or {}
        return (bool(metadata.get("primary")), source.get("type") == "CONTACT")

    preferred = max(enumerate(names), key=lambda item: (priority(item[1]), -item[0]))[1]
    body["names"] = [_strip_source_metadata(preferred)]

    nicknames = list(person.get("nicknames") or [])
    existing = {" ".join(str(n.get("value") or "").split()).casefold()
                for n in nicknames if n.get("value")}
    added = 0
    preferred_text = " ".join(_name_text(preferred).split()).casefold()
    for name in names:
        text = _name_text(name)
        key = " ".join(text.split()).casefold()
        if not key or key == preferred_text or key in existing:
            continue
        nicknames.append({"value": text})
        existing.add(key)
        added += 1
    if nicknames:
        body["nicknames"] = _strip_source_metadata(nicknames)
    return body, added


# Every contact Bitport creates names its source in clientData, so a second copy (a create whose reply was lost and
# was retried, F-lost 27 Nov 2026) is provably Bitport's own and can be adopted or removed; a contact the user made
# carries no marker and is never touched.
MARKER_KEY = "bitport.source"


OTHER_GROUP = "Other contacts (old account)"
OTHER_FIELDS = "names,emailAddresses,phoneNumbers,metadata"
KINDS = ("contact", "other_contact")     # an other contact is mapped as its own kind: verify reads people/ only
# The star is a system group both accounts have, and besides myContacts the only one Google lets contacts be added to.
STARRED = "contactGroups/starred"
MEMBERS_PER_CALL = 1000      # contactGroups.members.modify, added and removed together
MEMBERS_NOTE = "setting:contacts:members:"      # mirror_fingerprint: who was in a group of the old account at the last pass


def _mails(person: dict) -> set[str]:
    return {(e.get("value") or "").strip().lower() for e in person.get("emailAddresses") or [] if e.get("value")}


def _groups_of(person: dict) -> set[str]:
    return {(m.get("contactGroupMembership") or {}).get("contactGroupResourceName") for m in person.get("memberships") or []} - {None}


def _marker(person: dict) -> str | None:
    return next((d.get("value") for d in person.get("clientData") or [] if d.get("key") == MARKER_KEY), None)


def _identity(person: dict):
    """Name and email addresses: how a target contact a killed run created, but never recorded, is told apart
    from the user's own. None for a contact with neither: nothing safe to match on."""
    name = ((person.get("names") or [{}])[0].get("displayName") or "").strip()
    mails = tuple(sorted({(e.get("value") or "").strip().lower()
                          for e in person.get("emailAddresses") or [] if e.get("value")}))
    return (name, mails) if name or mails else None


def _photo(person: dict) -> str | None:
    """Its own photo, not the letter avatar Google draws for a contact without one."""
    return next((p.get("url") for p in person.get("photos") or [] if p.get("url") and not p.get("default")), None)


def _update_time(person: dict) -> str | None:
    """When People last changed this contact.

    It lives on metadata.sources[], one entry per source (CONTACT, PROFILE,
    ...), so the newest of them is the contact's own modification time.
    """
    stamps = [src.get("updateTime")
              for src in ((person.get("metadata") or {}).get("sources") or [])
              if src.get("updateTime")]
    return max(stamps) if stamps else None


def _own_time(person: dict) -> str | None:
    """When the contact itself last changed, not the profile Google joins to it."""
    return _update_time({"metadata": {"sources": [
        s for s in (person.get("metadata") or {}).get("sources") or [] if s.get("type") == "CONTACT"]}})


class ContactsMigrator:
    # Unlimited by default, and shared: an unlimited Budget never changes, so this is
    # safe for every instance -- including ones built without __init__ (tests do).
    # __init__ replaces it with the run's own when a sample is asked for.
    budget = Budget(None)
    again: frozenset | set = frozenset()      # contacts whose copies are written again though nothing changed (a repair)

    def __init__(self, auth, db, settings, source_user: str, target_user: str):
        self.budget = Budget(getattr(settings, "sample_limit", None))
        self.auth = auth
        self.db = db
        self.settings = settings
        self.source_user = source_user
        self.target_user = target_user
        self.src = auth.source_people(source_user)
        self.tgt = auth.target_people(target_user)
        self.limiter = RateLimiter(settings.per_user_qps)
        self.stats = {"contacts": 0, "groups": 0, "skipped": 0,
                      "updated": 0, "failed": 0}

    def _retry(self, fn, label=None):
        return retry_on_google_error(
            max_retries=self.settings.max_retries,
            base_delay=self.settings.base_backoff,
            max_delay=self.settings.max_backoff,
            label=label or "contacts",
        )(fn)()

    # -- reading -------------------------------------------------------------
    def _iter_contacts(self):
        token, seen = None, set()
        while True:
            self.limiter.acquire()
            resp = self._retry(lambda t=token: self.src.people().connections()
                               .list(resourceName="people/me", pageSize=200,
                                     pageToken=t,
                                     personFields=PERSON_FIELDS).execute())
            token = next_page_token(resp, token, seen, "Contacts inventory")
            for p in resp.get("connections", []):
                if not self.budget.take():
                    return
                yield p
            if not token:
                return

    def _iter_groups(self):
        token, seen = None, set()
        while True:
            self.limiter.acquire()
            resp = self._retry(lambda t=token: self.src.contactGroups()
                               .list(pageSize=100, pageToken=t).execute())
            token = next_page_token(resp, token, seen, "Contact group inventory")
            for g in resp.get("contactGroups", []):
                # SYSTEM_CONTACT_GROUP covers starred/myContacts etc, which
                # exist on the target already and cannot be created.
                if g.get("groupType") == "USER_CONTACT_GROUP":
                    yield g
            if not token:
                return

    # -- entry point ---------------------------------------------------------
    def _forget_gone_contacts(self) -> None:
        """A mapped contact deleted on the target (a mailbox emptied after the ledger was written) is
        copied again, not skipped as migrated. Only a 404 for that very contact counts as gone."""
        rows = list(self.db.conn.execute(
            "SELECT source_id, target_id, type FROM id_mapping WHERE source_user=? AND type IN ('contact','other_contact')",
            (self.source_user,)))
        self._strays = {}
        if self.settings.dry_run:
            return
        live = self._list_target()
        if live is None:
            # No inventory, no evidence of what an interrupted run already made: stop rather than create
            # duplicates (the sweep's rule, 27 Nov).
            raise RuntimeError("Target Contacts inventory could not be read; no contact is created without it: "
                               f"{getattr(self, '_list_error', '')}")
        # An unmapped target contact is kept by identity: a run killed between createContact and
        # record_mapping left it, and the next run adopts it instead of making a second (F-kill, 27 Nov 2026:
        # contacts.created@2 left two "Jordan Petrov" on b.).
        mapped = {t for _, t, _ in rows}
        for rn, p in live.items():
            if rn not in mapped and _identity(p):
                self._strays.setdefault(_identity(p), []).append(rn)
        self._removed = set()
        for source_id, target_id, kind in rows:
            if target_id in live:
                continue
            if keeps(self.settings):      # deleted or merged by the person who uses it (lesson 210)
                self._removed.add(source_id)
                continue
            try:
                self.limiter.acquire()
                self._retry(lambda t=target_id: self.tgt.people().get(
                    resourceName=t, personFields="names").execute())
            except Exception as exc:      # noqa: BLE001
                if status_of(exc) == 404 or "not found" in str(exc).lower():
                    self.db.forget_mapping(self.source_user, source_id, kind)
                    self.stats["recopied_missing"] = self.stats.get("recopied_missing", 0) + 1

    def _list_target(self) -> dict | None:
        """Every target contact by resource name (names, addresses, Bitport's marker, labels); None when it cannot be read."""
        live, token, seen = {}, None, set()
        try:
            while True:
                self.limiter.acquire()
                r = self._retry(lambda t=token: self.tgt.people().connections().list(
                    resourceName="people/me", personFields="names,emailAddresses,clientData,memberships,metadata", pageSize=1000,
                    pageToken=t).execute())
                live.update({p["resourceName"]: p for p in r.get("connections", [])})
                token = next_page_token(r, token, seen, "Target Contacts inventory")
                if not token:
                    return live
        except Exception as exc:      # noqa: BLE001
            log.warning("[%s] could not list the target's contacts: %s", self.source_user, exc)
            self._list_error = exc
            return None

    def _landed_copy(self, rid: str, person: dict) -> str | None:
        """Before a create is retried: the copy an earlier attempt already made (its reply was lost), by Bitport's
        marker first, then by identity -- unmapped either way."""
        live = self._list_target() or {}
        mapped = {r[0] for r in self.db.conn.execute(
            "SELECT target_id FROM id_mapping WHERE source_user=? AND type IN ('contact','other_contact')",
            (self.source_user,))}
        free = {rn: p for rn, p in live.items() if rn not in mapped}
        return (next((rn for rn, p in free.items() if _marker(p) == rid), None)
                or next((rn for rn, p in free.items() if _identity(person) and _identity(p) == _identity(person)), None))

    def _drop_marked_duplicates(self, live: dict) -> None:
        """A second copy carrying the marker of a contact already mapped to another target contact is Bitport's own
        leftover (a lost reply whose copy was not yet listed when the retry ran): removed. Unmarked contacts stay."""
        mapped = dict(self.db.conn.execute(
            "SELECT source_id, target_id FROM id_mapping WHERE source_user=? AND type IN ('contact','other_contact')",
            (self.source_user,)))
        for rn, p in live.items():
            src = _marker(p)
            if src and src in mapped and mapped[src] != rn:
                try:
                    self.limiter.acquire()
                    self._retry(lambda r=rn: self.tgt.people().deleteContact(resourceName=r).execute())
                    self.stats["duplicates_removed"] = self.stats.get("duplicates_removed", 0) + 1
                except (PermanentAPIError, RuntimeError) as exc:
                    log.warning("[%s] Bitport's second copy %s of %s not removed: %s", self.source_user, rn, src, exc)

    def run(self) -> dict:
        had = self.db.mapped_ids(self.source_user, ("contact",)).keys()
        self._forget_gone_contacts()
        group_map = self._migrate_groups()
        groups: dict[str, set] = {}      # the old account's contacts, and the groups each is in there
        # migrate_user() only checks SHUTDOWN between whole services, so a
        # large contact list would otherwise run to the end regardless of
        # how long ago Stop was pressed. A contact not yet reached is
        # simply not in the ledger, same as any other not-yet-run one.
        for person in self._iter_contacts():
            if shutdown_requested():
                log.warning("[%s] stopping contacts migration early -- "
                           "signal received", self.source_user)
                break
            groups[person.get("resourceName")] = _groups_of(person)
            self._migrate_contact(person, {})      # its labels below: one call for a thousand contacts, not one for each
        if getattr(self.settings, "migrate_other_contacts", False) and not shutdown_requested():
            self._migrate_other_contacts()
        if not self.settings.dry_run:
            live = self._list_target()
            self.stats["failed"] += live is None      # their labels wait for the next pass
            self._drop_marked_duplicates(live or {})
            self._follow_members(groups, group_map, live, had)
        return dict(self.stats)

    def _follow_members(self, groups: dict[str, set], group_map: dict, live: dict | None, had) -> None:
        """Which contacts carry a label, or a star, as in the old account now. Until lesson 235 only a contact made in the
        same pass got its labels: one put on or taken off later never followed, and stars never came at all.

        Where somebody works in the new account, only what changed in the old one since the last pass follows. For a label
        with no note of a last pass, that is the contacts made in this one; for the star it is all, for none ever came.
        `live` can lack a contact made a moment ago (Google lists it later), so a copy it does not name is not known to
        carry anything; None is a list that could not be read, and leaves it all to the next pass."""
        copy = {s: t for s, t in self.db.mapped_ids(self.source_user, ("contact",)).items()
                if s in groups and s not in self._removed}
        for group, target in group_map.items():
            now = {rid for rid, of in groups.items() if group in of}
            key = MEMBERS_NOTE + group
            note = self.db.mirror_fingerprint(self.source_user, key)
            before = set(json.loads(note["parents"])) if note else set() if group == STARRED else now & had
            put, off = (now - before, before - now) if keeps(self.settings) else (now, groups.keys() - now)
            there = {rn for rn, p in (live or {}).items() if target in _groups_of(p)}
            put = {copy[r]: r for r in put if r in copy and copy[r] not in there}
            off = {copy[r]: r for r in off if r in copy and copy[r] in there}
            done = live is not None and self._modify_members(group, target, sorted(put), sorted(off))
            if not done:
                now = before
            if not note or now != before:
                self.db.put_mirror_fingerprint(self.source_user, key, parents=json.dumps(sorted(before - groups.keys() | now)))
            if done:      # Bitport's own write, not an edit by the person (account_in_use.edited_there)
                ours = [r for rn, r in (*put.items(), *off.items())
                        if not kept_time(self.db, self.source_user, r, "contact", _own_time(live.get(rn) or {}))]
                written_now(self.db, self.source_user, ours, "contact")

    def _modify_members(self, group: str, target: str, add: list, remove: list) -> bool:
        work = [("resourceNamesToAdd", rn) for rn in add] + [("resourceNamesToRemove", rn) for rn in remove]
        try:
            for i in range(0, len(work), MEMBERS_PER_CALL):
                body: dict = {}
                for field, rn in work[i:i + MEMBERS_PER_CALL]:
                    body.setdefault(field, []).append(rn)
                self.limiter.acquire()
                self._retry(lambda b=body: self.tgt.contactGroups().members().modify(resourceName=target, body=b).execute())
        except (PermanentAPIError, RuntimeError) as exc:
            # Worth a row: a contact that arrives without its label looks migrated and is not found among nine thousand.
            self.db.log_audit(self.source_user, group, "contact_group", "FAILED", f"its contacts could not be brought in line: {exc}")
            self.stats["failed"] += 1
            return False
        if work:
            self.stats["labelled"] = self.stats.get("labelled", 0) + len(work)
        row = self.db.get_audit(self.source_user, group, "contact_group")
        if row and row["status"] == "FAILED":
            self.db.log_audit(self.source_user, group, "contact_group", "SUCCESS")
        return True

    def _migrate_groups(self) -> dict:
        """Contact groups first: a contact's membership references them."""
        mapping: dict[str, str] = {STARRED: STARRED}
        groups = list(self._iter_groups())
        known = self.db.mapped_ids(self.source_user, ("contact_group",))
        there = self._target_groups() if known and not self.settings.dry_run else {}

        # Before any is made: a new label can have the name another one has just given up.
        for g in sorted(groups, key=lambda g: g["resourceName"] not in known):
            name = g.get("name") or "Imported group"
            existing = known.get(g["resourceName"])
            if existing and there and existing not in there:      # deleted in the new account
                if keeps(self.settings):      # by the person who uses it (lesson 210): it stays away, on every contact
                    self.stats["skipped"] += 1
                    continue
                self.db.forget_mapping(self.source_user, g["resourceName"], "contact_group")
                self.stats["recopied_missing"] = self.stats.get("recopied_missing", 0) + 1
                existing = None
            if existing:
                mapping[g["resourceName"]] = existing
                self._follow_group(g["resourceName"], name, there.get(existing), there)
                self.stats["skipped"] += 1
                continue
            if self.settings.dry_run:
                self.stats["groups"] += 1
                continue
            try:
                self.limiter.acquire()
                created = self._retry(
                    lambda n=name: self.tgt.contactGroups().create(
                        body={"contactGroup": {"name": n}}).execute())
                created = failpoints.hit("contacts.group.created", created,
                                         user=self.source_user)
            except (PermanentAPIError, RuntimeError) as exc:
                # A group of this name already exists on the target, so the
                # work is done and only the mapping is missing. People
                # rejects the create with 409 ALREADY_EXISTS rather than
                # returning the existing group, so without this a re-run
                # fails the same group forever and its contacts lose their
                # membership -- while the group sits there, correct.
                #
                # gmail_engine has always done this for labels ("existing
                # target label is reused not duplicated"); contacts never
                # did, and it surfaced as 2 failures on an otherwise clean
                # 122,849-item run.
                found = (self._existing_group(name)
                         if "ALREADY_EXISTS" in str(exc) else None)
                if not found:
                    self.db.log_audit(self.source_user, g["resourceName"],
                                      "contact_group", "FAILED", str(exc))
                    self.stats["failed"] += 1
                    continue
                created = {"resourceName": found}
                self.db.log_audit(self.source_user, g["resourceName"],
                                  "contact_group", "SUCCESS")
            mapping[g["resourceName"]] = created["resourceName"]
            self.db.record_mapping(self.source_user, g["resourceName"],
                                   created["resourceName"], "contact_group",
                                   source_name=name)
            # New here, so nobody was in it before: whoever is in it in the old account now gets it.
            self.db.put_mirror_fingerprint(self.source_user, MEMBERS_NOTE + g["resourceName"], parents="[]")
            self._follow_group(g["resourceName"], name, {"name": name}, there)
            self.stats["groups"] += 1
        return mapping

    def _follow_group(self, group: str, name: str, copy: dict | None, there: dict) -> None:
        """A label given another name in the old account since it was migrated (lesson 235)."""
        key = f"contacts:group:{group}"
        if not copy or not follows(self.db, self.settings, self.source_user, key, name, copy.get("name")):
            return
        if any(g.get("name") == name for g in there.values()):
            log.info("[%s] contact label %s is called %s now, a name another label has in the new account: left",
                     self.source_user, copy.get("name"), name)
            return
        try:
            self.limiter.acquire()
            done = self._retry(lambda: self.tgt.contactGroups().update(resourceName=copy["resourceName"], body={
                "contactGroup": {"name": name, "etag": copy.get("etag")}, "updateGroupFields": "name"}).execute())
        except (PermanentAPIError, RuntimeError) as exc:
            log.warning("[%s] contact label %s could not be given its new name: %s", self.source_user, name, exc)
            return
        copy["name"] = (done or {}).get("name") or name
        self.db.setting_carried(self.source_user, key, name, copy["name"])

    def _target_groups(self) -> dict[str, dict]:
        """The new account's labels by resource name; {} when they cannot be read."""
        out, token, seen = {}, None, set()
        try:
            while True:
                resp = self._retry(lambda t=token: self.tgt.contactGroups()
                                   .list(pageSize=200, pageToken=t).execute())
                token = next_page_token(resp, token, seen, "Target contact group inventory")
                out.update({g["resourceName"]: g for g in resp.get("contactGroups", [])})
                if not token:
                    return out
        except (PermanentAPIError, RuntimeError) as exc:
            log.warning("[%s] could not list the new account's contact labels: %s", self.source_user, exc)
            return {}

    def _existing_group(self, name: str) -> str | None:
        """The target's own group of this name, if it has one. Matched on name because that is what People compared to
        reject the create in the first place."""
        return next((rn for rn, g in self._target_groups().items() if (g.get("name") or "") == name), None)

    def _is_stale(self, rid: str, person: dict) -> bool:
        """Has the source contact changed since it was copied?

        A missing stamp means the contact predates this bookkeeping. Treating
        that as stale would rewrite the whole address book on every pass.
        """
        row = self.db.get_audit(self.source_user, rid, "contact")
        seen = row["modified_time"] if row else None      # also of one whose last update failed: it is tried again
        now = _update_time(person)
        return rid in self.again or bool(seen and now and now > seen)

    def _patch_existing(self, rid: str, target_rid: str, person: dict) -> None:
        """Carry a source-side edit onto the copy already made.

        updateContact needs the TARGET contact's etag, not the source's --
        People uses it for optimistic concurrency, and the source etag
        describes a different object entirely. So the target is read first;
        that is one extra call, paid only for contacts that actually changed.
        """
        if self.settings.dry_run:
            self.stats["updated"] += 1
            return
        body, alternate_names = _contact_write_body(person)
        if not body:
            self.stats["skipped"] += 1
            return
        try:
            self.limiter.acquire()
            current = self._retry(lambda: self.tgt.people().get(
                resourceName=target_rid,
                personFields=",".join((*WRITE_FIELDS, "metadata", "photos"))).execute())
            if keeps(self.settings) and edited_there(self.db, self.source_user, rid, "contact", _own_time(current)):
                self.stats["skipped"] += 1      # edited on both sides: the new account's stays (lesson 211)
                return
            body["etag"] = current.get("etag")
            self.limiter.acquire()
            self._retry(lambda b=body: self.tgt.people().updateContact(
                resourceName=target_rid, body=b,
                updatePersonFields=",".join(WRITE_FIELDS)).execute())
        except (PermanentAPIError, RuntimeError) as exc:
            self.db.log_audit(self.source_user, rid, "contact", "FAILED",
                              f"update: {exc}")
            self.stats["failed"] += 1
            return
        note = (f"{alternate_names} alternate name(s) retained as nicknames; "
                "People API accepts one name per contact source" if alternate_names else "")
        self.db.log_audit(self.source_user, rid, "contact", "SUCCESS", note,
                          modified_time=_update_time(person))
        self.stats["updated"] += 1
        self._copy_photo(person, target_rid)
        own = [p for p in current.get("photos") or [] if ((p.get("metadata") or {}).get("source") or {}).get("type") == "CONTACT"]
        if _photo({"photos": own}) and not _photo(person):
            try:
                self.limiter.acquire()
                self._retry(lambda: self.tgt.people().deleteContactPhoto(resourceName=target_rid).execute())
            except (PermanentAPIError, RuntimeError) as exc:
                log.warning("[%s] the photo of %s, gone from the old account, stays here: %s", self.source_user, rid, exc)

    def _migrate_other_contacts(self) -> None:
        """The people Gmail collected from mail ("Other contacts"), as ordinary contacts in OTHER_GROUP, unless the
        target already has a contact with one of their addresses. Gmail's compose suggestions come mostly from them."""
        live = self._list_target()
        if live is None:      # who is there already is not known: the next pass brings them, rather than a second time now
            self.stats["failed"] += 1
            return
        have = set().union(*(_mails(p) for p in live.values()))
        owed = (self.db.get_audit(self.source_user, OTHER_GROUP, "contact_group") or {"status": ""})["status"] == "FAILED"
        group, token, seen = None, None, set()
        while True:
            self.limiter.acquire()
            resp = self._retry(lambda t=token: self.src.otherContacts().list(
                pageSize=1000, pageToken=t, readMask=OTHER_FIELDS).execute(), label="other contacts")
            token = next_page_token(resp, token, seen, "Other contacts inventory")
            fresh = []
            for person in resp.get("otherContacts", []):
                if shutdown_requested():
                    token = None
                    break
                rid, mails = person.get("resourceName"), _mails(person)
                mapped = self.db.get_target_id(self.source_user, rid, "other_contact")
                if not mails or (mails & have and not mapped):
                    continue        # nothing to address, or already a contact on the target
                made = self._migrate_contact(person, {}, kind="other_contact")
                if not made:
                    fresh += [mapped] if owed and mapped else []      # its label was refused in an earlier pass
                    continue
                have |= mails
                fresh.append(made)
                self.stats["other_contacts"] = self.stats.get("other_contacts", 0) + 1
            group = group or (self._other_group() if fresh else None)
            if group:
                self._modify_members(OTHER_GROUP, group, fresh, [])
            if not token:
                return

    def _other_group(self) -> str | None:
        found = self._existing_group(OTHER_GROUP)
        if found or self.settings.dry_run:
            return found
        try:
            self.limiter.acquire()
            return self._retry(lambda: self.tgt.contactGroups().create(
                body={"contactGroup": {"name": OTHER_GROUP}}).execute())["resourceName"]
        except (PermanentAPIError, RuntimeError, KeyError) as exc:
            log.warning("[%s] group %r not created: %s", self.source_user, OTHER_GROUP, exc)
            return None

    def _migrate_contact(self, person: dict, group_map: dict, kind: str = "contact") -> str | None:
        """Copy one contact; the target contact's resource name when it was created now, else None."""
        rid = person.get("resourceName")
        existing = self.db.get_target_id(self.source_user, rid, kind)
        if existing:
            # A contact already copied used to be skipped outright, so a
            # number changed or an address corrected during the migration
            # never reached the target -- and the ledger went on calling the
            # contact DONE. A migration runs for days; address books do not
            # hold still for them.
            if rid not in getattr(self, "_removed", ()) and self._is_stale(rid, person):
                self._patch_existing(rid, existing, person)
            else:
                self.stats["skipped"] += 1
            return None
        if self.settings.dry_run:
            self.stats["contacts"] += 1
            return None

        body, alternate_names = _contact_write_body(person)
        if not body:
            # A contact with no name, address or number is not a contact; it
            # is usually a stub left by an app. Recorded so the count still
            # reconciles rather than quietly differing by a handful.
            self.db.log_audit(self.source_user, rid, kind,
                              "SKIPPED_EMPTY", "no writable fields")
            self.stats["skipped"] += 1
            return None
        strays = getattr(self, "_strays", {}).get(_identity(person))
        if strays:
            created = {"resourceName": strays.pop()}
            self.stats["adopted"] = self.stats.get("adopted", 0) + 1
        else:
            body["clientData"] = [*(body.get("clientData") or []), {"key": MARKER_KEY, "value": rid}]
            attempts = []

            def create(b=body):
                attempts.append(1)
                if len(attempts) > 1:      # a retry: an earlier attempt may have landed with its reply lost
                    landed = self._landed_copy(rid, person)
                    if landed:
                        self.stats["adopted"] = self.stats.get("adopted", 0) + 1
                        return {"resourceName": landed}
                return failpoints.hit("contacts.created", self.tgt.people().createContact(body=b).execute(),
                                      user=self.source_user)
            try:
                self.limiter.acquire()
                created = self._retry(create)
            except (PermanentAPIError, RuntimeError) as exc:
                self.db.log_audit(self.source_user, rid, kind, "FAILED",
                                  str(exc))
                self.stats["failed"] += 1
                return None

        self.db.record_mapping(self.source_user, rid, created["resourceName"],
                               kind)
        note = (f"{alternate_names} alternate name(s) retained as nicknames; "
                "People API accepts one name per contact source" if alternate_names else "")
        self.db.log_audit(self.source_user, rid, kind, "SUCCESS", note,
                          modified_time=_update_time(person))
        self.stats["contacts"] += 1
        for group in sorted(_groups_of(person) & group_map.keys()):
            self._modify_members(group, group_map[group], [created["resourceName"]], [])
        self._copy_photo(person, created["resourceName"])
        return created["resourceName"]

    def _copy_photo(self, person: dict, target_rid: str) -> None:
        """The contact's own photo -- not the letter avatar Google draws for every
        contact without one. One download and one call per contact that has a
        photo; a photo that cannot be copied is logged, never a failed contact."""
        url = _photo(person)
        if not url or self.settings.dry_run:
            return
        import base64
        import urllib.request

        try:
            # "=s0" asks googleusercontent for the photo at its stored size.
            with urllib.request.urlopen(url.split("=")[0] + "=s0", timeout=30) as resp:
                data = resp.read()
            self.limiter.acquire()
            self._retry(lambda: self.tgt.people().updateContactPhoto(
                resourceName=target_rid,
                body={"photoBytes": base64.b64encode(data).decode("ascii")}).execute())
            self.stats["photos"] = self.stats.get("photos", 0) + 1
        except Exception as exc:      # noqa: BLE001
            log.warning("[%s] photo of %s not copied: %s", self.source_user,
                        person.get("resourceName"), exc)
