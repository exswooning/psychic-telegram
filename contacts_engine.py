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
birthdays, biographies, URLs and the contact groups ("labels") a contact
belongs to. Group membership is applied after the contacts exist, because a
group cannot reference a person who has not been created yet.

What does not
-------------
  * The "Other contacts" auto-collected list itself: the API cannot write into it. Its people are copied as
    ordinary contacts in the group OTHER_GROUP instead (migrate_other_contacts), because Gmail's compose
    suggestions come mostly from it and a migrated user found nobody to address (designzgenius, 20 Dec 2026).
  * Directory contacts, which are not personal data at all -- they come from
    the target tenant's own directory once accounts exist.
"""

from __future__ import annotations

import logging
import failpoints

from sample_budget import Budget
from pagination import next_page_token

from account_in_use import edited_there, keeps
from resilience import (PermanentAPIError, RateLimiter, retry_on_google_error,
                        shutdown_requested)

log = logging.getLogger(__name__)

# Everything worth copying off a Person. Requested explicitly because the API
# returns almost nothing by default.
PERSON_FIELDS = (
    "names,emailAddresses,phoneNumbers,organizations,addresses,biographies,"
    "birthdays,urls,memberships,nicknames,occupations,relations,userDefined,photos,"
    # metadata carries sources[].updateTime, which is the only way to tell a
    # contact that has changed since it was copied from one that has not.
    # Without it every already-migrated contact looks identical forever.
    "metadata"
)

# Fields accepted on create. `memberships` is deliberately absent: group
# membership is applied in a second pass, once both sides exist.
WRITE_FIELDS = [
    "names", "emailAddresses", "phoneNumbers", "organizations", "addresses",
    "biographies", "birthdays", "urls", "nicknames", "occupations",
    "relations", "userDefined",
]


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


def _contact_write_body(person: dict) -> tuple[dict, int]:
    """Build a People API write body, collapsing source/profile name variants.

    People can return more than one name for a person because values can come
    from both CONTACT and PROFILE sources. The migration removes source IDs
    before writing, so those values would all become names on one target
    contact source and Google rejects the whole create/update. Keep the
    primary (or first) structured name and retain distinct alternatives as
    nicknames so their searchable text is not discarded.
    """
    body = {field: _strip_source_metadata(person[field])
            for field in WRITE_FIELDS if person.get(field)}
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


def _mails(person: dict) -> set[str]:
    return {(e.get("value") or "").strip().lower() for e in person.get("emailAddresses") or [] if e.get("value")}


def _marker(person: dict) -> str | None:
    return next((d.get("value") for d in person.get("clientData") or [] if d.get("key") == MARKER_KEY), None)


def _identity(person: dict):
    """Name and email addresses: how a target contact a killed run created, but never recorded, is told apart
    from the user's own. None for a contact with neither: nothing safe to match on."""
    name = ((person.get("names") or [{}])[0].get("displayName") or "").strip()
    mails = tuple(sorted({(e.get("value") or "").strip().lower()
                          for e in person.get("emailAddresses") or [] if e.get("value")}))
    return (name, mails) if name or mails else None


def _update_time(person: dict) -> str | None:
    """When People last changed this contact.

    It lives on metadata.sources[], one entry per source (CONTACT, PROFILE,
    ...), so the newest of them is the contact's own modification time.
    """
    stamps = [src.get("updateTime")
              for src in ((person.get("metadata") or {}).get("sources") or [])
              if src.get("updateTime")]
    return max(stamps) if stamps else None


class ContactsMigrator:
    # Unlimited by default, and shared: an unlimited Budget never changes, so this is
    # safe for every instance -- including ones built without __init__ (tests do).
    # __init__ replaces it with the run's own when a sample is asked for.
    budget = Budget(None)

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
                if "404" in str(exc) or "not found" in str(exc).lower():
                    self.db.forget_mapping(self.source_user, source_id, kind)
                    self.stats["recopied_missing"] = self.stats.get("recopied_missing", 0) + 1

    def _list_target(self) -> dict | None:
        """Every target contact by resource name (names, addresses, Bitport's marker); None when it cannot be read."""
        live, token, seen = {}, None, set()
        try:
            while True:
                self.limiter.acquire()
                r = self._retry(lambda t=token: self.tgt.people().connections().list(
                    resourceName="people/me", personFields="names,emailAddresses,clientData", pageSize=1000,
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

    def _drop_marked_duplicates(self) -> None:
        """A second copy carrying the marker of a contact already mapped to another target contact is Bitport's own
        leftover (a lost reply whose copy was not yet listed when the retry ran): removed. Unmarked contacts stay."""
        if self.settings.dry_run:
            return
        mapped = dict(self.db.conn.execute(
            "SELECT source_id, target_id FROM id_mapping WHERE source_user=? AND type IN ('contact','other_contact')",
            (self.source_user,)))
        for rn, p in (self._list_target() or {}).items():
            src = _marker(p)
            if src and src in mapped and mapped[src] != rn:
                try:
                    self.limiter.acquire()
                    self._retry(lambda r=rn: self.tgt.people().deleteContact(resourceName=r).execute())
                    self.stats["duplicates_removed"] = self.stats.get("duplicates_removed", 0) + 1
                except (PermanentAPIError, RuntimeError) as exc:
                    log.warning("[%s] Bitport's second copy %s of %s not removed: %s", self.source_user, rn, src, exc)

    def run(self) -> dict:
        self._forget_gone_contacts()
        group_map = self._migrate_groups()
        # migrate_user() only checks SHUTDOWN between whole services, so a
        # large contact list would otherwise run to the end regardless of
        # how long ago Stop was pressed. A contact not yet reached is
        # simply not in the ledger, same as any other not-yet-run one.
        for person in self._iter_contacts():
            if shutdown_requested():
                log.warning("[%s] stopping contacts migration early -- "
                           "signal received", self.source_user)
                break
            self._migrate_contact(person, group_map)
        if getattr(self.settings, "migrate_other_contacts", False) and not shutdown_requested():
            self._migrate_other_contacts()
        self._drop_marked_duplicates()
        return dict(self.stats)

    def _migrate_groups(self) -> dict:
        """Contact groups first: a contact's membership references them."""
        mapping: dict[str, str] = {}
        groups = list(self._iter_groups())

        for g in groups:
            name = g.get("name") or "Imported group"
            existing = self.db.get_target_id(self.source_user,
                                             g["resourceName"], "contact_group")
            if existing:
                mapping[g["resourceName"]] = existing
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
                if found:
                    mapping[g["resourceName"]] = found
                    self.db.record_mapping(self.source_user, g["resourceName"],
                                           found, "contact_group",
                                           source_name=name)
                    self.db.log_audit(self.source_user, g["resourceName"],
                                      "contact_group", "SUCCESS")
                    self.stats["groups"] += 1
                    continue
                self.db.log_audit(self.source_user, g["resourceName"],
                                  "contact_group", "FAILED", str(exc))
                self.stats["failed"] += 1
                continue
            mapping[g["resourceName"]] = created["resourceName"]
            self.db.record_mapping(self.source_user, g["resourceName"],
                                   created["resourceName"], "contact_group",
                                   source_name=name)
            self.stats["groups"] += 1
        return mapping

    def _existing_group(self, name: str) -> str | None:
        """The target's own group of this name, if it has one.

        Only called after a 409, so the extra listing costs nothing on the
        normal path. Matched on name because that is what People compared to
        reject the create in the first place -- anything else would answer a
        different question than the one that failed.
        """
        token, seen = None, set()
        try:
            while True:
                resp = self._retry(lambda t=token: self.tgt.contactGroups()
                                   .list(pageSize=200, pageToken=t).execute())
                token = next_page_token(resp, token, seen, "Target contact group inventory")
                for g in resp.get("contactGroups", []):
                    if (g.get("name") or "") == name:
                        return g.get("resourceName")
                if not token:
                    return None
        except (PermanentAPIError, RuntimeError) as exc:
            log.warning("[%s] could not look up existing group %r: %s",
                        self.source_user, name, exc)
            return None


    def _is_stale(self, rid: str, person: dict) -> bool:
        """Has the source contact changed since it was copied?

        A missing stamp means the contact predates this bookkeeping. Treating
        that as stale would rewrite the whole address book on every pass.
        """
        seen = self.db.last_synced_modified_time(self.source_user, rid, "contact")
        now = _update_time(person)
        return bool(seen and now and now > seen)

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
                personFields=",".join((*WRITE_FIELDS, "metadata"))).execute())
            theirs = [s for s in (current.get("metadata") or {}).get("sources") or [] if s.get("type") == "CONTACT"]
            if keeps(self.settings) and edited_there(self.db, self.source_user, rid, "contact",
                                                     _update_time({"metadata": {"sources": theirs}})):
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

    def _migrate_other_contacts(self) -> None:
        """The people Gmail collected from mail ("Other contacts"), as ordinary contacts in OTHER_GROUP, unless the
        target already has a contact with one of their addresses. Gmail's compose suggestions come mostly from them."""
        have = set().union(*(_mails(p) for p in (self._list_target() or {}).values()))
        group, token, seen = None, None, set()
        while True:
            self.limiter.acquire()
            resp = self._retry(lambda t=token: self.src.otherContacts().list(
                pageSize=1000, pageToken=t, readMask=OTHER_FIELDS).execute(), label="other contacts")
            token = next_page_token(resp, token, seen, "Other contacts inventory")
            for person in resp.get("otherContacts", []):
                if shutdown_requested():
                    return
                rid, mails = person.get("resourceName"), _mails(person)
                mapped = self.db.get_target_id(self.source_user, rid, "other_contact")
                if not mails or (mails & have and not mapped):
                    continue        # nothing to address, or already a contact on the target
                made = self._migrate_contact(person, {}, kind="other_contact")
                if not made:
                    continue
                have |= mails
                self.stats["other_contacts"] = self.stats.get("other_contacts", 0) + 1
                group = group or self._other_group()
                if group:
                    self._apply_memberships({"resourceName": rid, "memberships": [
                        {"contactGroupMembership": {"contactGroupResourceName": "other"}}]},
                        {"resourceName": made}, {"other": group})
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
        self._apply_memberships(person, created, group_map)
        self._copy_photo(person, created["resourceName"])
        return created["resourceName"]

    def _copy_photo(self, person: dict, target_rid: str) -> None:
        """The contact's own photo -- not the letter avatar Google draws for every
        contact without one. One download and one call per contact that has a
        photo; a photo that cannot be copied is logged, never a failed contact."""
        url = next((p.get("url") for p in person.get("photos") or []
                    if p.get("url") and not p.get("default")), None)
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

    def _apply_memberships(self, person: dict, created: dict,
                           group_map: dict) -> None:
        """Put the new contact into the migrated equivalents of its groups."""
        wanted = []
        for m in person.get("memberships") or []:
            src_group = (m.get("contactGroupMembership") or {}).get(
                "contactGroupResourceName")
            if src_group and src_group in group_map:
                wanted.append(group_map[src_group])
        for group in wanted:
            try:
                self.limiter.acquire()
                self._retry(lambda g=group: self.tgt.contactGroups().members()
                            .modify(resourceName=g, body={
                                "resourceNamesToAdd": [created["resourceName"]]
                            }).execute())
            except (PermanentAPIError, RuntimeError) as exc:
                # Was worth a row: a contact that arrives ungrouped looks
                # migrated and is unfindable in a list of nine thousand.
                self.db.log_audit(
                    self.source_user, person.get("resourceName"), "contact",
                    "FAILED", f"group membership {group} not applied: {exc}")
