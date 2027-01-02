"""
calendar_engine.py
===================
Module 4b: Calendar ingestion via `events.import_`.

Why `import_`, not `insert`
---------------------------
`events.insert` notifies attendees. Migrating five years of calendar history
with `insert` sends a fresh invitation for every past meeting to everyone who
ever attended it. `import_` preserves the original `iCalUID` and `organizer`
and has no notification path at all — the whole point of this module.

Recurring exceptions (a single moved/modified instance of a series) cannot be
imported directly: the target's recurring series generates its own instance
objects. Instead we look up the corresponding instance via
`events.instances(originalStart=...)` on the already-migrated target series,
then `events.patch(sendUpdates='none')` it with the modified fields.
"""

from __future__ import annotations

import functools
import logging
import failpoints
import re
import uuid

from google.auth.exceptions import RefreshError

from account_in_use import follows, keeps
from config import Settings
from domain_guard import since_switch
from sample_budget import Budget
from pagination import next_page_token
from people_left import ended_there
from resilience import (PermanentAPIError, RateLimiter, retry_on_google_error,
                        shutdown_requested)

# See gmail_engine: an un-granted scope fails at token-mint time as a
# RefreshError, which the retry decorator never sees.
OPTIONAL_PASS_ERRORS = (PermanentAPIError, RuntimeError, RefreshError)

from link_rewrite import rewrite_text
from verification_reads import status_of, until_gone

log = logging.getLogger(__name__)

_COPY_KEYS = ("description", "location", "status", "recurrence", "reminders",
              "visibility", "transparency", "colorId", "extendedProperties",
              # What guests may do, and where the event came from: all writable,
              # all dropped before because nothing named them.
              "guestsCanModify", "guestsCanInviteOthers", "guestsCanSeeOtherGuests",
              "anyoneCanAddSelf", "source")
_PATCH_KEYS = ("summary", "description", "location", "start", "end", "status",
               # A changed repeat rule, reminder or colour reached no copy, and the event read as updated (lesson 163).
               "recurrence", "reminders", "visibility", "transparency", "colorId",
               "guestsCanModify", "guestsCanInviteOthers", "guestsCanSeeOtherGuests")
# Google leaves these out once they are empty or back to their default (no colour, busy again, no longer repeating), so a
# copy that has one is told, or it keeps the old one for good (lesson 244).
_WHEN_LEFT_OUT = {"summary": "", "description": "", "location": "", "recurrence": None, "visibility": "default",
                  "transparency": "opaque", "colorId": None,
                  "guestsCanModify": False, "guestsCanInviteOthers": True, "guestsCanSeeOtherGuests": True}

# Event types import turns into ordinary events. Each is created as itself with
# events.insert (no attendees, so nothing to notify) and its own properties;
# primary calendar only, which is the only place Google allows them.
TYPED_EVENTS = {"outOfOffice": "outOfOfficeProperties",
                "focusTime": "focusTimeProperties",
                "workingLocation": "workingLocationProperties"}

# A calendar's per-user presentation: its colour, the name the user gave it,
# whether it is shown, and its default reminders. calendarList, not the calendar.
_LIST_KEYS = ("colorId", "backgroundColor", "foregroundColor", "summaryOverride",
              "hidden", "selected", "defaultReminders", "notificationSettings")
_LIST_OFF = {"summaryOverride": None, "hidden": False, "selected": False}


def list_settings(entry: dict, copy: dict | None = None) -> tuple[dict, bool]:
    """A calendarList entry's presentation, and whether its colour is RGB. RGB
    colours need colorRgbFormat, which then ignores colorId, so it is dropped.
    Google leaves out what is off, and a patch keeps what it does not name: `copy`, the entry this is to be written over,
    is told of what only it has, or a calendar shown again in the old account stayed hidden in the new one (lesson 265)."""
    body = {k: entry[k] for k in _LIST_KEYS if entry.get(k) not in (None, False, "")}
    rgb = "backgroundColor" in body or "foregroundColor" in body
    if rgb:
        body.pop("colorId", None)
    return {**{k: off for k, off in _LIST_OFF.items() if (copy or {}).get(k)}, **body}, rgb


def calendar_owner(db, entry: dict) -> str | None:
    """The one of this migration's people a calendar belongs to; None when it is nobody's here (a room's, an outsider's).
    Google names a secondary calendar's one owner (dataOwner); a primary calendar's id is its owner's address."""
    who = (entry.get("dataOwner") or entry.get("id") or "").lower()
    return who if db.conn.execute("SELECT 1 FROM identity_map WHERE source_email=? AND entity_type='user' "
                                  "AND COALESCE(target_email, '') <> ''", (who,)).fetchone() else None


def own_calendar(db, user: str, entry: dict, claim: bool = False) -> bool:
    """Whether this calendar comes over with this person. Everybody who manages one sees it as their own (role "owner"),
    so a team calendar was made once per manager, and an assistant got a second copy of their manager's whole calendar
    (lesson 239). It comes with its owner, who cannot take it off their list; one whose owner is not migrated comes with
    the first person to take it (`claim`). The others follow it and manage it there too (sync_subscriptions)."""
    cal, me = entry.get("id") or "", user.lower()
    if entry.get("accessRole") != "owner" or cal.endswith("@resource.calendar.google.com"):
        return False
    if db.get_target_id(user, cal, "calendar"):      # made for them before
        return True
    if (calendar_owner(db, entry) or me) != me or db.target_for_source_id(cal, ("calendar",)):
        return False
    return not claim or db.claim("calendar", cal, user) == user


def _gone(exc) -> bool:
    return bool(re.search(r"\bHTTP (404|410)\b", str(exc)))


def googles_own(rule: dict, *mine: str) -> bool:
    """The access Google gives by itself: a calendar's own person, and the calendar. Neither carried nor compared."""
    who = since_switch(((rule.get("scope") or {}).get("value") or "").lower(), "target")
    return rule.get("role") == "owner" and (who.endswith("@group.calendar.google.com") or who in {m.lower() for m in mine})


def whom(rule: dict) -> tuple[str | None, str]:
    """(type, address) of a sharing rule of the new account, by the address the ledger has for them since a domain switch."""
    scope = rule.get("scope") or {}
    return scope.get("type"), since_switch((scope.get("value") or "").lower(), "target")


def _answers(attendees: list[dict] | None, calendar_id: str = "") -> dict[str, str]:
    """Who is invited, and what each has answered ("" = nothing yet). Not the calendar the event lives on: an import
    adds that one itself (_attendees_for)."""
    return {since_switch((a.get("email") or "").lower(), "target"): (a.get("responseStatus") or "").replace("needsAction", "")
            for a in attendees or [] if (a.get("email") or "").lower() != calendar_id.lower()}


def is_future(item: dict, now: str | None = None) -> bool:
    """Does the event (or any of its series) still lie ahead? A series with no
    UNTIL, or one past now, counts as ahead: a COUNT-bounded one is not worth
    expanding to find out."""
    from datetime import datetime, timezone

    now = now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    for rule in item.get("recurrence") or []:
        if rule.startswith("RRULE"):
            m = re.search(r"UNTIL=(\d{8})(T\d{6})?", rule)
            if not m:
                return True
            until = m.group(1)
            return f"{until[:4]}-{until[4:6]}-{until[6:]}" >= now[:10]
    end = item.get("end") or {}
    when = end.get("dateTime") or end.get("date") or ""
    return when[:19] > now[:19] if "T" in when else when >= now[:10]


class CalendarMigrator:
    # Unlimited by default, and shared: an unlimited Budget never changes, so this is
    # safe for every instance -- including ones built without __init__ (tests do).
    # __init__ replaces it with the run's own when a sample is asked for.
    budget = Budget(None)
    gone = ""      # verification_reads.until_gone

    def __init__(self, auth, db, settings: Settings, source_user: str, target_user: str):
        self.budget = Budget(getattr(settings, "sample_limit", None))
        self.auth = auth
        self.db = db
        self.settings = settings
        self.source_user = source_user
        self.target_user = target_user
        self.src = auth.source_calendar(source_user)
        self.tgt = auth.target_calendar(target_user)
        self.limiter = RateLimiter(settings.per_user_qps)
        self.stats = {"events": 0, "exceptions": 0, "failed": 0,
                      "skipped": 0, "updated": 0}
        self._series: dict[tuple[str, str], bool] = {}

    def _retry(self, fn, label=None):
        with until_gone(self, "calendar"):
            return retry_on_google_error(
                max_retries=self.settings.max_retries,
                base_delay=self.settings.base_backoff,
                max_delay=self.settings.max_backoff,
                label=label or "calendar",
            )(fn)()

    def _all_pages(self, call):
        token, seen, items = None, set(), []
        while True:
            self.limiter.acquire()
            response = self._retry(lambda: call(token).execute())
            token = next_page_token(response, token, seen, "Calendar inventory")
            items.extend(response.get("items", []))
            if not token:
                return items

    # -- listing ----------------------------------------------------------------
    def _iter_events(self, updated_min: str | None, calendar_id: str = "primary"):
        token, seen = None, set()
        while True:
            self.limiter.acquire()
            kw = dict(calendarId=calendar_id, maxResults=250, singleEvents=False,
                      showDeleted=False, pageToken=token)
            if updated_min:
                kw["updatedMin"] = updated_min
            import scope_filter      # the account's date window, if one was chosen
            kw.update(scope_filter.calendar_kwargs(scope_filter.load(getattr(self.db, "conn", None))))
            resp = self._retry(lambda kw=kw: self.src.events().list(**kw).execute())
            token = next_page_token(resp, token, seen, "Calendar event inventory")
            for e in resp.get("items", []):
                if not self.budget.take():
                    return
                yield e
            if not token:
                return

    # -- translation --------------------------------------------------------------
    def _map_address(self, email: str | None) -> str | None:
        """A person through the identity map; a secondary calendar
        (c_...@group.calendar.google.com) through its own calendar mapping. Live, an
        event on one listed the SOURCE calendar as a guest and the target calendar
        beside it -- a guest nobody on the target can resolve."""
        if not email:
            return email
        return (self.db.resolve_identity(email)
                or self.db.target_for_source_id(email.lower(), ("calendar",)) or email)

    def _calendar_guest_owed(self, item: dict) -> bool:
        """A redo run (REDO_UNREWRITTEN_LINKS) re-imports an event copied before calendar
        ids were mapped: true while any guest is a calendar that maps.
        ponytail: asked of the source, so every redo run re-imports these again --
        harmless (same copy), bounded to events naming a calendar as a guest."""
        if not self.settings.redo_unrewritten_links:
            return False
        return any(self.db.target_for_source_id((a.get("email") or "").lower(), ("calendar",))
                   for a in item.get("attendees") or [] if not a.get("resource"))

    def _attendees_for(self, item: dict, tgt_cal_id: str) -> list[dict]:
        attendees = self._map_attendees(item.get("attendees"))
        # Importing into a SECONDARY calendar is refused unless that calendar
        # is itself the organizer or an attendee ("The owner of the calendar
        # must either be the organizer or an attendee"). Adding it as an
        # attendee satisfies that while leaving the real organizer intact --
        # setting organizer to the calendar id also works but destroys the
        # original organizer, which is the one thing this module exists to keep.
        # Not when the calendar already IS the organizer (an event it organises
        # itself): the rule is met, and the extra attendee was then the only
        # difference the one-to-one check found from the source.
        organizer = self._map_address((item.get("organizer") or {}).get("email"))
        if tgt_cal_id != "primary" and organizer != tgt_cal_id:
            if not any(a.get("email") == tgt_cal_id for a in attendees):
                attendees = attendees + [{"email": tgt_cal_id,
                                         "responseStatus": "accepted"}]
        return attendees

    def _map_attendees(self, attendees: list[dict] | None) -> list[dict]:
        out = []
        for a in attendees or []:
            if a.get("resource"):
                # A room's address is minted per tenant: kept only when the
                # room was recreated on the target (calendar_resources.py).
                import calendar_resources

                room = calendar_resources.resource_target(self.db, a.get("email"))
                if room:
                    out.append({**a, "email": room})
                continue
            email = a.get("email")
            mapped = self._map_address(email)
            entry = {k: v for k, v in a.items() if k not in ("email", "resource")}
            entry["email"] = mapped
            out.append(entry)
        return out

    def _drive_link_target(self, source_id: str) -> str | None:
        """Where a source Drive id ended up, whoever owned it.

        Not get_target_id(self.source_user, ...): that only finds files this
        user owns, so an event attaching or linking a colleague's document
        looked unmapped and had the attachment dropped -- for a file that had
        migrated perfectly well, under someone else's name.
        """
        return self.db.target_for_source_id(source_id)

    def _map_attachments(self, attachments: list[dict] | None) -> list[dict]:
        out = []
        for a in attachments or []:
            mapped = self._drive_link_target(a.get("fileId"))
            if not mapped:
                continue  # a dead link is worse than none
            out.append({**a, "fileId": mapped})
        return out

    def _copied(self, eid: str, src_cal_id: str, item: dict) -> None:
        """This calendar's copy carries this version of the event. The audit row is one per event id, and Google gives
        one event the same id on every calendar: the first copy's stamp hid an edit from the others (lesson 163)."""
        self.db.log_audit(self.source_user, eid, "event", "SUCCESS", modified_time=item.get("updated"))
        self.db.stamp_event(self.source_user, self._event_key(src_cal_id, eid), self._version(item))

    @staticmethod
    def _version(item: dict) -> str | None:
        """What a later pass compares. Of a cancelled day Google promises its series and its original start, no time of
        change: one that had been changed before stayed in the new calendar (lesson 244)."""
        return "cancelled" if item.get("status") == "cancelled" else item.get("updated")

    def _is_stale(self, eid: str, item: dict, src_cal_id: str = "primary") -> bool:
        """Has the source event changed since we copied it?

        Compares against the stamp recorded at copy time. No stamp means the
        event predates this bookkeeping, and re-patching every such event on
        every pass would be a rewrite of the whole calendar -- so those are
        left alone and only events copied from here on are kept in step.
        """
        row = self.db.get_audit(self.source_user, eid, "event")      # also of an update that failed: tried again
        seen = self.db.event_stamp(self.source_user, self._event_key(src_cal_id, eid)) or row and row["modified_time"]
        now = self._version(item)
        return bool(seen and now and (now > seen or seen == "cancelled" != now))

    def _patch_body(self, item: dict, copy: dict) -> dict:
        """What makes a copy say what the event says now."""
        if item.get("status") == "cancelled":
            return {"status": "cancelled"}
        has = copy or ("description", "location")      # the copy could not be read
        body = {**{k: v for k, v in _WHEN_LEFT_OUT.items() if k in has}, **{k: item[k] for k in _PATCH_KEYS if k in item}}
        self._rewrite_links(body)
        if item.get("attachments") is not None:
            body["attachments"] = self._map_attachments(item.get("attachments"))
        return body

    def _patch_existing(self, eid: str, target_id: str, item: dict,
                        tgt_cal_id: str, src_cal_id: str = "primary") -> None:
        """Carry a source-side edit onto the copy we already made."""
        if self.settings.dry_run:
            self.stats["updated"] += 1
            return
        if item.get("recurringEventId") and not self._series_copy(item, src_cal_id):
            item = self._on_its_own(item)
        try:
            copy, day = self._copy_now(target_id, tgt_cal_id), bool(item.get("recurringEventId"))
        except RuntimeError as exc:
            self._not_updated(eid, exc)
            return
        want, have = (_answers(rows, tgt_cal_id) for rows in
                      (self._map_attendees(item.get("attendees")), copy.get("attendees")))
        # One changed day of a series cannot be imported on its own: its guests stay as they are.
        if copy and not day and (want.keys() != have.keys() or any(a and a != have[who] for who, a in want.items())):
            self._reimport_existing(eid, target_id, item, tgt_cal_id, src_cal_id)
            return
        try:
            self._retry(lambda: self.tgt.events().patch(
                calendarId=tgt_cal_id, eventId=target_id, body=self._patch_body(item, copy),
                supportsAttachments=True, sendUpdates="none").execute())
        except (PermanentAPIError, RuntimeError) as exc:
            self._not_updated(eid, exc)
            return
        self._copied(eid, src_cal_id, item)
        self.stats["updated"] += 1
        if copy and not day and not copy.get("conferenceData"):      # a Meet link added since the copy was made
            self._give_future_meeting_a_meet(item, target_id, tgt_cal_id)

    def _not_updated(self, eid: str, exc: Exception) -> None:
        """Its record keeps the version that arrived, so the next pass tries again."""
        self.db.log_audit(self.source_user, eid, "event", "FAILED", str(exc))
        self.stats["failed"] += 1

    def _copy_now(self, target_id: str, tgt_cal_id: str) -> dict:
        """The copy as it stands; {} when Google does not give it. Raises while Google does not answer: a copy nobody had
        read kept its old guests and got another Meet link (lesson 309)."""
        try:
            return self._retry(lambda: self.tgt.events().get(
                calendarId=tgt_cal_id, eventId=target_id).execute()) or {}
        except PermanentAPIError:
            return {}

    def _reimport_existing(self, eid: str, target_id: str, item: dict,
                           tgt_cal_id: str, src_cal_id: str) -> None:
        """Import again, to fix a copy's guests. Every imported event is a private copy,
        and a private copy ignores a patched guest list -- live, the patch returned 200
        and left the event untouched -- while events.import, keyed on iCalUID, rewrites
        the same copy (its links too) and tells nobody.

        What the import would take away is put back: an answer given only on the copy, the
        copy's own Meet link, and a series' changed days, which an import cancels (c06)."""
        if self.settings.dry_run:
            self.stats["updated"] += 1
            return
        try:
            copy = self._copy_now(target_id, tgt_cal_id)
        except RuntimeError as exc:
            self._not_updated(eid, exc)
            return
        body, given = self._build_import_body(item, tgt_cal_id), _answers(copy.get("attendees"))
        for a in body.get("attendees", []):
            who = (a.get("email") or "").lower()
            if a.get("responseStatus") in (None, "needsAction") and given.get(who):
                a["responseStatus"] = given[who]
        days = self._changed_days(eid, src_cal_id) if item.get("recurrence") else {}
        for day in days:      # out of step until it is back: any later pass that meets one puts it back
            self.db.stamp_event(self.source_user, self._event_key(src_cal_id, day), "0")
        try:
            result = self._write_event(item, body, tgt_cal_id)
        except (PermanentAPIError, RuntimeError) as exc:
            self._not_updated(eid, exc)
            return
        written = result.get("id") or target_id
        if written != target_id:
            self.db.record_mapping(self.source_user, self._event_key(src_cal_id, eid), written, "event")
        self._copied(eid, src_cal_id, item)
        self.stats["updated"] += 1
        if not copy.get("conferenceData"):
            self._give_future_meeting_a_meet(item, written, tgt_cal_id)
        elif not result.get("conferenceData"):
            try:
                self._retry(lambda: self.tgt.events().patch(
                    calendarId=tgt_cal_id, eventId=written, body={"conferenceData": copy["conferenceData"]},
                    conferenceDataVersion=1, sendUpdates="none").execute())
            except (PermanentAPIError, RuntimeError) as exc:
                log.warning("[%s] could not put the Meet link back on %s: %s", self.source_user, eid, exc)
        for day, target_day in days.items():
            occurrence = self.fetch_event(day, src_cal_id)
            if occurrence:
                self._patch_existing(day, target_day, occurrence, tgt_cal_id, src_cal_id)
            else:
                self.db.log_audit(self.source_user, day, "event", "FAILED",
                                  "its series was written again and this day could not be read to put it back")
                self.stats["failed"] += 1

    def _changed_days(self, eid: str, src_cal_id: str) -> dict[str, str]:
        """The changed days of a series that have a copy: source id -> target id. Google names one after its series and
        its original start (series_20261208T041500Z).
        ponytail: a day changed only on the copy is not among them, and an import cancels it."""
        series = self._event_key(src_cal_id, eid) + "_"
        return {key.partition("::")[2]: tid
                for key, tid in self.db.mapped_ids(self.source_user, ("event",)).items()
                if key.startswith(series) and re.fullmatch(r"\d{8}(T\d{6}Z)?", key[len(series):])}

    def _links_owed(self, item: dict) -> bool:
        """A redo run (REDO_UNREWRITTEN_LINKS) repoints links in events copied before
        their Drive files had migrated -- live, fiona's and seeduser160's calendars
        went in one second after their Drive failed. Asked of the source text, so it
        holds on every redo pass; the patch writes the same text again, harmless."""
        if not self.settings.redo_unrewritten_links:
            return False
        return self._rewrite_links({k: item.get(k) for k in ("description", "location")}) > 0

    def let_guest_in(self, eid: str, target_id: str, item: dict, tgt_cal_id: str, src_cal_id: str) -> None:
        """A guest got their new account after this copy came, and its owner works in theirs by now: imported again with the
        new address. The owner's own answer and reminders stay, and so does a series with a changed day: an import would
        cancel one that was changed there."""
        if item.get("recurringEventId") or item.get("recurrence") and any(e["id"] != target_id for e in self._retry(
                lambda: self.tgt.events().list(calendarId=tgt_cal_id, iCalUID=item["iCalUID"], showDeleted=True).execute()).get("items", [])):
            return
        copy = self._copy_now(target_id, tgt_cal_id)
        me = self.target_user.lower()
        answer = _answers(copy.get("attendees")).get(me)
        self._reimport_existing(eid, target_id, {
            **item, **({"reminders": copy["reminders"]} if copy.get("reminders") else {}),
            "attendees": [{**a, "responseStatus": answer} if answer and (self._map_address(a.get("email")) or "").lower() == me else a
                          for a in item.get("attendees") or []]}, tgt_cal_id, src_cal_id)

    def relink(self, target_id: str, tgt_cal_id: str) -> None:
        """A copy whose links name files that came after it: only its own text, for somebody may have worked on it since."""
        copy = self._copy_now(target_id, tgt_cal_id)
        body = {k: copy[k] for k in ("description", "location") if copy.get(k)}
        if self._rewrite_links(body):
            self._retry(lambda: self.tgt.events().patch(
                calendarId=tgt_cal_id, eventId=target_id, body=body, sendUpdates="none").execute())
            self.stats["updated"] += 1

    def _rewrite_links(self, body: dict) -> int:
        """Repoint Drive links in the text fields of an event.

        Same rot as mail, different surface: "notes are in <drive link>" in a
        meeting description dies with the source tenant exactly like the same
        link in an email. Nothing rewrote these -- description and location
        were copied verbatim.

        Unlike mail, an event can be edited after the fact, so this needs no
        trash-and-reinsert and carries none of that risk.
        """
        if not self.settings.rewrite_drive_links:
            return 0
        n = 0
        for key in ("description", "location"):
            if body.get(key):
                body[key], hits = rewrite_text(body[key], self._drive_link_target)
                n += hits
        return n

    def _build_import_body(self, item: dict, tgt_cal_id: str = "primary") -> dict:
        body: dict = {
            "iCalUID": item["iCalUID"],
            "summary": item.get("summary", ""),
            "start": item["start"],
            "end": item["end"],
        }
        for k in _COPY_KEYS:
            if k in item:
                body[k] = item[k]

        organizer_email = (item.get("organizer") or {}).get("email")
        if organizer_email:
            body["organizer"] = {"email": self._map_address(organizer_email)}

        self._rewrite_links(body)
        attendees = self._attendees_for(item, tgt_cal_id)
        if attendees:
            body["attendees"] = attendees

        attachments = self._map_attachments(item.get("attachments"))
        if attachments:
            body["attachments"] = attachments

        return body

    # -- entry point ----------------------------------------------------------
    def run(self, delta: bool = False, updated_min: str | None = None) -> dict:
        self._migrate_calendar("primary", "primary",
                               updated_min if delta else None)
        self._copy_list_settings(None, "primary")
        if self.settings.migrate_calendar_acls:
            self._sync_calendar_acl("primary", "primary", keeps(self.settings))
        if self.settings.migrate_secondary_calendars:
            self._migrate_secondary_calendars(updated_min if delta else None)
        return dict(self.stats)

    def _migrate_secondary_calendars(self, updated_min: str | None) -> None:
        """
        Every calendar the user owns beyond 'primary'.

        Only owned calendars are migrated: a subscribed or shared calendar
        belongs to someone else, and copying it would fork it into an
        unrelated second copy rather than re-subscribing the user to the
        original. So does one they only manage (own_calendar).
        """
        entries = self._all_pages(lambda token: self.src.calendarList().list(
            minAccessRole="owner", showHidden=True, pageToken=token,
        ))

        # Calendar insert has no requestId and always mints a new calendar id.
        # Snapshot unmapped target calendars once so a create/record kill can
        # adopt the matching calendar on the next run. One made for a colleague, or by
        # one, is no stray: this person only manages it.
        mapped_ids = {r[0] for r in self.db.conn.execute("SELECT target_id FROM id_mapping WHERE type='calendar'")}
        try:
            target_entries = self._all_pages(lambda token: self.tgt.calendarList().list(
                minAccessRole="owner", showHidden=True, pageToken=token))
        except (PermanentAPIError, RuntimeError) as exc:
            log.warning("[%s] could not list target calendars for recovery: %s",
                        self.source_user, exc)
            target_entries = []
        self._stray_calendars = [e for e in target_entries
                                 if not e.get("primary") and e.get("id") not in mapped_ids
                                 and (e.get("dataOwner") or self.target_user).lower() == self.target_user.lower()]
        there = {e.get("id"): e for e in target_entries}

        def calendar_key(entry: dict) -> tuple:
            return (entry.get("summary") or "Untitled", entry.get("description") or "",
                    entry.get("timeZone") or "")

        for entry in entries:
            cal_id = entry.get("id")
            if entry.get("primary") or not cal_id:
                continue
            if not own_calendar(self.db, self.source_user, entry, claim=not self.settings.dry_run):
                continue

            target_cal_id = self.db.get_target_id(self.source_user, cal_id, "calendar")
            # Their own changes in an account in use stay (lesson 210): a calendar they deleted, access they removed.
            theirs = bool(target_cal_id) and keeps(self.settings)
            if target_cal_id and target_cal_id not in there and self._calendar_is_gone(target_cal_id):
                if theirs:
                    self.stats["skipped"] += 1
                    continue
                if not self.settings.dry_run:      # nobody works there who could have meant it: made again, with its events
                    self._forget_calendar(cal_id)
                    self.stats["recopied_missing"] = self.stats.get("recopied_missing", 0) + 1
                target_cal_id = None
            made = not target_cal_id
            if made:
                if self.settings.dry_run:
                    log.info("[DRY RUN] would create calendar %s",
                            entry.get("summary"))
                    self.stats["calendars"] = self.stats.get("calendars", 0) + 1
                    continue
                body = {"summary": entry.get("summary") or "Untitled",
                       "description": entry.get("description"),
                       "timeZone": entry.get("timeZone")}
                candidates = [e for e in self._stray_calendars
                              if calendar_key(e) == calendar_key(body)]
                if len(candidates) == 1:
                    target_cal_id = candidates[0]["id"]
                    self._stray_calendars.remove(candidates[0])
                    self.stats["adopted_calendars"] = self.stats.get("adopted_calendars", 0) + 1
                else:
                    try:
                        created = self._retry(lambda b=body: self.tgt.calendars().insert(
                            body={k: v for k, v in b.items() if v is not None}
                        ).execute())
                        created = failpoints.hit("calendar.secondary.created", created,
                                                 user=self.source_user)
                    except (PermanentAPIError, RuntimeError) as exc:
                        self.db.log_audit(self.source_user, cal_id, "calendar",
                                          "FAILED", str(exc))
                        self.stats["failed"] += 1
                        continue
                    target_cal_id = created["id"]
                    there[target_cal_id] = created
                self.db.record_mapping(self.source_user, cal_id, target_cal_id,
                                       "calendar", source_name=entry.get("summary"))
                self.db.log_audit(self.source_user, cal_id, "calendar", "SUCCESS")
                self.stats["calendars"] = self.stats.get("calendars", 0) + 1

            self._follow_calendar(entry, there.get(target_cal_id))
            self._migrate_calendar(cal_id, target_cal_id, None if made else updated_min)      # a new one: its older events too
            self._copy_list_settings(entry, target_cal_id)
            if self.settings.migrate_calendar_acls:
                self._sync_calendar_acl(cal_id, target_cal_id, theirs)

    def _follow_calendar(self, entry: dict, copy: dict | None) -> None:
        """A calendar given another name, description or time zone in the old account since it was migrated (lesson 235)."""
        about = lambda c: [c.get("summary") or "Untitled", c.get("description") or "", c.get("timeZone") or ""]
        key = f"calendar:about:{entry['id']}"
        if not copy or not follows(self.db, self.settings, self.source_user, key, about(entry), about(copy)):
            return
        body = dict(zip(("summary", "description", "timeZone"), about(entry)))
        try:
            done = self._retry(lambda: self.tgt.calendars().patch(
                calendarId=copy["id"], body={k: v for k, v in body.items() if v or k == "description"}).execute())
        except OPTIONAL_PASS_ERRORS as exc:
            log.warning("[%s] calendar %s could not be given its new name or description: %s", self.source_user,
                        entry.get("summary"), exc)
            return
        self.db.setting_carried(self.source_user, key, about(entry), about({**body, **(done or {})}))
        self.stats["calendars_followed"] = self.stats.get("calendars_followed", 0) + 1

    def _forget_calendar(self, cal_id: str) -> None:
        for key in self.db.mapped_ids(self.source_user, ("event",)):
            if key.startswith(f"{cal_id}::"):
                self.db.forget_mapping(self.source_user, key, "event")
        self.db.forget_mapping(self.source_user, cal_id, "calendar")

    def _calendar_is_gone(self, cal_id: str) -> bool:
        try:
            self._retry(lambda: self.tgt.calendars().get(calendarId=cal_id).execute())
        except Exception as exc:      # noqa: BLE001 - unsure is not gone
            return _gone(exc)
        return False

    def _principal(self, stype: str, value: str | None) -> str | None:
        """Whom a sharing rule of the old account names in the new one ("" for everybody); None: a colleague without an
        account there."""
        if stype in ("user", "group"):
            mapped = (self.db.resolve_identity(value)
                      or self.db.target_for_source_id((value or "").lower(), ("group",)))
            inside = (value or "").split("@")[-1].lower() == self.settings.source_domain.lower()
            return mapped or (None if inside else value)
        if stype == "domain" and (value or "").lower() == self.settings.source_domain.lower():
            return self.settings.target_domain
        return value or ""

    def _sync_calendar_acl(self, src_cal_id: str, tgt_cal_id: str, keep: bool = False) -> None:
        """A calendar's sharing follows the old one's: added, given another role, taken away. Same identity mapping as
        Drive ACLs: 'default' and 'domain' scopes are rewritten to the target domain, and an unmapped internal user is
        dropped rather than leaked. Whoever manages it there (role "owner") manages it here: until lesson 239 an
        assistant lost the calendar they ran, and nothing said so.

        As with a file's shares (DriveMigrator._follow_shares), Bitport changes and takes away only what it gave itself,
        by its own record of the rule and the role it still has there: the rest is somebody's own. `keep`: the person
        works in the new account, so what they took away stays away; the first look there only notes how it is."""
        # A failed inventory must fail the service: otherwise a calendar with
        # unreadable ACLs is indistinguishable from one with no sharing rules.
        rules = self._all_pages(lambda token: self.src.acl().list(
            calendarId=src_cal_id, pageToken=token
        ))
        target_rules = self._all_pages(lambda token: self.tgt.acl().list(
            calendarId=tgt_cal_id, pageToken=token
        ))
        held = {whom(r): r for r in target_rules}
        given = {r[0][len(src_cal_id) + 1:].lower(): (r[1][5:].split(":")[0], r[0]) for r in self.db.conn.execute(
            "SELECT item_id, error_message FROM audit_log WHERE source_user=? AND item_type='calendar_acl' "
            "AND status IN ('SUCCESS','FAILED') AND error_message LIKE 'role=%' AND item_id >= ? AND item_id < ?",
            (self.source_user, f"{src_cal_id}:", f"{src_cal_id};"))}
        noted = f"calendar:acl:{src_cal_id}"
        first = keep and self.db.setting_due(self.source_user, noted, "")
        shared, still = set(), set()
        for rule in rules:
            scope = rule.get("scope") or {}
            stype, svalue = scope.get("type"), scope.get("value")
            if googles_own(rule, self.source_user) or stype not in ("user", "group", "domain", "default"):
                continue
            key, principal = f"{src_cal_id}:{svalue}", self._principal(stype, svalue)
            if (principal or "").lower() == self.target_user.lower():      # its own person, under another address
                continue
            still.add(str(svalue).lower())
            if principal is None:
                self.db.log_audit(self.source_user, key, "calendar_acl",
                                  "SKIPPED_UNMAPPED_IDENTITY", f"no mapping for {svalue}")
                continue
            body = {"scope": {"type": stype, **({"value": principal} if stype != "default" else {})},
                    "role": rule["role"]}
            shared.add(whom(body))
            if self.settings.dry_run:
                continue
            old, gave = held.get(whom(body)), given.get(str(svalue).lower(), (None,))[0]
            now = (old or {}).get("role")
            if now != body["role"] and not first:
                theirs = gave not in ((now,) if keep else (now, None)) if old else keep and gave
                if theirs:      # changed, or taken away, by somebody there
                    continue
                try:
                    self._put_rule(tgt_cal_id, body, old)
                    self.stats["calendar_acls"] = self.stats.get("calendar_acls", 0) + 1
                except (PermanentAPIError, RuntimeError) as exc:
                    self.db.log_audit(self.source_user, key, "calendar_acl", "FAILED",
                                      f"role={now}: {exc}" if old else str(exc))
                    continue
            if gave != body["role"]:
                self.db.log_audit(self.source_user, key, "calendar_acl", "SUCCESS", f"role={body['role']}")
        if self.settings.dry_run:
            return
        for svalue, (role, key) in given.items():
            if svalue in still or not ended_there(self.auth, self.db, self.settings, svalue):
                continue
            principal = self._principal("user" if "@" in svalue else "domain", None if svalue == "none" else svalue)
            old = next((r for w, r in held.items() if principal is not None and w[1] == principal.lower()), None)
            if old and old.get("role") == role and whom(old) not in shared:
                try:
                    self._retry(lambda i=old["id"]: self.tgt.acl().delete(calendarId=tgt_cal_id, ruleId=i).execute())
                    self.stats["calendar_acls_removed"] = self.stats.get("calendar_acls_removed", 0) + 1
                except (PermanentAPIError, RuntimeError) as exc:
                    self.db.log_audit(self.source_user, key, "calendar_acl", "FAILED",
                                      f"role={role}: the source no longer shares it, and it could not be taken away: {exc}")
                    continue
            self.db.log_audit(self.source_user, key, "calendar_acl", "REMOVED_ON_SOURCE",
                              f"role={role}: the source no longer shares it")
        self.db.setting_carried(self.source_user, noted, "")

    def _put_rule(self, tgt_cal_id: str, body: dict, old: dict | None) -> None:
        """Give this access, or another role to who has some. Nobody is told by email."""
        if not old:
            self._retry(lambda: self.tgt.acl().insert(
                calendarId=tgt_cal_id, body=body, sendNotifications=False).execute())
            return
        if not old.get("etag"):
            raise RuntimeError("Calendar ACL version is unavailable")

        def change():
            request = self.tgt.acl().patch(calendarId=tgt_cal_id, ruleId=old["id"],
                                           body={"role": body["role"]}, sendNotifications=False)
            request.headers["If-Match"] = old["etag"]
            return request.execute()
        # Retried and classified like every other call: a raw refusal ended the person's calendar pass.
        self._retry(change)

    @staticmethod
    def _event_key(src_cal_id: str, event_id: str) -> str:
        """
        The ledger key for an event, scoped to the calendar it lives on.

        Google gives the same event resource the same `id` on every calendar it
        appears on -- verified on a live tenant, where one event carried id
        `_edim6bb1dhkm6p9d60mj0g3jc` on three of a user's calendars. Keying
        idempotency on the id alone meant the first calendar imported it and
        the other two skipped it as "already migrated", so an event a user had
        on three calendars arrived on one.

        It cost 12 of 76 event listings per user on the measured corpus, and it
        was invisible to reconciliation: nothing failed, nothing was logged,
        and the counter that noticed only saw a total.

        Re-keying is safe against an existing ledger. Events are written with
        `events.import` keyed on iCalUID, so re-importing one that is already
        there updates it rather than creating a second copy.
        """
        return f"{src_cal_id}::{event_id}"

    def _migrate_calendar(self, src_cal_id: str, tgt_cal_id: str,
                          updated_min: str | None) -> None:
        # migrate_user() only checks SHUTDOWN between whole services, so a
        # calendar with many events would otherwise run to the end of the
        # list regardless of how long ago Stop was pressed. Safe to break
        # here: an event not yet reached is simply not in the ledger, same
        # as any other not-yet-run event, and a delta/re-run picks it up.
        # A changed day goes after its series: Google does not say in which order it lists them, and one that came
        # first was left out for good (lesson 244).
        days: list[dict] = []
        for item in self._iter_events(updated_min, calendar_id=src_cal_id):
            if shutdown_requested():
                log.warning("[%s] stopping calendar migration early -- "
                           "signal received", self.source_user)
                return
            if item.get("recurringEventId"):
                days.append(item)
            else:
                self.migrate_event(item, tgt_cal_id, src_cal_id)
        for item in days:
            if shutdown_requested():
                return
            self.migrate_event(item, tgt_cal_id, src_cal_id)

    @functools.cached_property
    def _calendars(self) -> dict[str, str]:
        return {"primary": "primary", **self.db.mapped_ids(self.source_user, ("calendar",))}

    def _event_on(self, svc, cal_id: str, eid: str) -> dict | None:
        """The event on that calendar; None when it is cancelled or gone."""
        try:
            event = self._retry(lambda: svc.events().get(calendarId=cal_id, eventId=eid).execute())
        except (PermanentAPIError, RuntimeError) as exc:
            if not _gone(exc):
                raise
            return None
        return None if event.get("status") == "cancelled" else event

    def _moved_here(self, eid: str, src_cal_id: str, tgt_cal_id: str) -> str | None:
        """The copy of an event that was put on another of the person's calendars in the old account since it was
        migrated: put on that calendar here too. Imported like a new one, it stood on both (lesson 238). None: it is new
        here. "": the person who works here deleted it."""
        for was, copy_cal in self._calendars.items():
            copy = was != src_cal_id and self.db.get_target_id(self.source_user, self._event_key(was, eid), "event")
            if not copy or self._event_on(self.src, was, eid):      # Google gives an event on two calendars one id
                continue
            if not self._event_on(self.tgt, copy_cal, copy):
                return "" if keeps(self.settings) else None
            try:
                now = self._retry(lambda c=copy_cal, i=copy: self.tgt.events().move(
                    calendarId=c, eventId=i, destination=self.target_user if tgt_cal_id == "primary" else tgt_cal_id,
                    sendUpdates="none").execute())["id"]
            except (PermanentAPIError, RuntimeError) as exc:      # deleting it instead could cancel it for its guests
                log.warning("[%s] event %s could not be moved to its new calendar; it is on both now: %s",
                            self.source_user, eid, exc)
                return None
            for item, tid in {**self._changed_days(eid, was), eid: copy}.items():
                self.db.record_mapping(self.source_user, self._event_key(src_cal_id, item), tid.replace(copy, now, 1), "event")
                self.db.forget_mapping(self.source_user, self._event_key(was, item), "event")
            self.stats["events_moved"] = self.stats.get("events_moved", 0) + 1
            return now
        return None

    def migrate_event(self, item: dict, tgt_cal_id: str = "primary",
                      src_cal_id: str = "primary") -> None:
        """Import one event.

        Lifted out of the enumeration loop so a single event can be retried
        by id. A delta lists events by updatedMin, which is the event's OWN
        modification time -- so an event that failed to import is never
        offered again unless somebody edits it, and its FAILED row simply
        sits in the ledger forever.
        """
        eid = item["id"]

        if item.get("recurringEventId"):
            self._handle_exception(item, tgt_cal_id, src_cal_id)
            return

        if item.get("status") == "cancelled":
            # A catch-up is told of every event deleted since the last one. Its copy stays: a person decides
            # (calendar.cancelled_on_source). One that failed is owed no more.
            row = self.db.get_audit(self.source_user, eid, "event")
            if row and row["status"] == "FAILED":
                self.db.log_audit(self.source_user, eid, "event", "SOURCE_GONE", "cancelled in the old account")
            self.stats["skipped"] += 1
            return

        if not item.get("iCalUID"):
            self.db.log_audit(self.source_user, eid, "event", "SKIPPED_INVALID",
                              "missing iCalUID")
            self.stats["skipped"] += 1
            return

        existing = self.db.get_target_id(
            self.source_user, self._event_key(src_cal_id, eid), "event")
        if not existing and not self.settings.dry_run:
            try:
                existing = self._moved_here(eid, src_cal_id, tgt_cal_id)
            except (PermanentAPIError, RuntimeError) as exc:
                self.db.log_audit(self.source_user, eid, "event", "FAILED", str(exc))
                self.stats["failed"] += 1
                return
            if existing == "":
                self.stats["skipped"] += 1
                return
        if existing:
            # An event already migrated used to be skipped outright, so an
            # edit made at the source after it was copied never reached the
            # target -- and the ledger went on calling it DONE. A migration
            # runs for days and people keep using their calendars throughout,
            # so this is the common case, not an edge one.
            if self._calendar_guest_owed(item):
                self._reimport_existing(eid, existing, item, tgt_cal_id, src_cal_id)
            elif self._is_stale(eid, item, src_cal_id) or self._links_owed(item):
                self._patch_existing(eid, existing, item, tgt_cal_id, src_cal_id)
            else:
                self.stats["skipped"] += 1
            return

        body = self._build_import_body(item, tgt_cal_id)

        if self.settings.dry_run:
            log.info("[DRY RUN] would import event %s", eid)
            self.stats["events"] += 1
            return

        try:
            result = self._write_event(item, body, tgt_cal_id)
        except (PermanentAPIError, RuntimeError) as exc:
            self.db.log_audit(self.source_user, eid, "event", "FAILED", str(exc))
            self.stats["failed"] += 1
            return

        self.db.record_mapping(self.source_user,
                               self._event_key(src_cal_id, eid),
                               result["id"], "event")
        self._give_future_meeting_a_meet(item, result["id"], tgt_cal_id)
        # The source 'updated' stamp, so a later pass can tell an event
        # that has changed from one that has not. Drive has always recorded
        # this; calendar logged SUCCESS with no stamp, which is why an event
        # edited after migration could never be recognised as stale.
        self._copied(eid, src_cal_id, item)
        self.stats["events"] += 1

    def _write_event(self, item: dict, body: dict, tgt_cal_id: str) -> dict:
        """events.import -- which updates a matching iCalUID -- or, for an
        out-of-office, focus-time or working-location
        event on the primary calendar, events.insert as that type, which import
        cannot do. A typed insert Google refuses is imported as an ordinary event,
        as every one of them used to be, rather than lost."""
        prop = TYPED_EVENTS.get(item.get("eventType"))
        if prop and tgt_cal_id == "primary" and item.get(prop) is not None:
            typed = {k: body[k] for k in ("summary", "start", "end", "description",
                                          "recurrence", "visibility", "transparency",
                                          "colorId") if k in body}
            typed.update(eventType=item["eventType"], **{prop: item[prop]})
            try:
                return self._retry(lambda: failpoints.hit("calendar.imported", self.tgt.events().insert(
                    calendarId="primary", body=typed, sendUpdates="none").execute(), user=self.source_user))
            except (PermanentAPIError, RuntimeError) as exc:
                log.warning("[%s] could not create %s event %s as its own type (%s); "
                            "importing it as an ordinary event", self.source_user,
                            item["eventType"], item.get("id"), exc)
        return self._retry(lambda b=body: failpoints.hit("calendar.imported", self.tgt.events().import_(
            # Without supportsAttachments Google drops the event's attachments and says nothing (lesson 167).
            calendarId=tgt_cal_id, body=b, conferenceDataVersion=0, supportsAttachments=True,
        ).execute(), user=self.source_user))

    def _give_future_meeting_a_meet(self, item: dict, target_id: str,
                                    tgt_cal_id: str) -> None:
        """A source-tenant Meet link dies with the source, so import strips it. A
        meeting still ahead gets a fresh one on its ORGANIZER's own copy -- the
        one that owns the meeting -- so a recurring call still has a working
        link after cutover. Anything that goes wrong is logged, never a failure."""
        if not (item.get("conferenceData") or item.get("hangoutLink")) or self.settings.dry_run:
            return
        organizer = (item.get("organizer") or {}).get("email") or ""
        if (self.db.resolve_identity(organizer) or organizer).lower() != self.target_user.lower():
            return
        if not is_future(item):
            return
        request_id = uuid.uuid5(uuid.NAMESPACE_URL, f"{self.source_user}/{item['id']}").hex
        body = {"conferenceData": {"createRequest": {
            "requestId": request_id, "conferenceSolutionKey": {"type": "hangoutsMeet"}}}}
        try:
            self._retry(lambda: self.tgt.events().patch(
                calendarId=tgt_cal_id, eventId=target_id, body=body,
                conferenceDataVersion=1, sendUpdates="none").execute())
            self.stats["meet_links"] = self.stats.get("meet_links", 0) + 1
        except (PermanentAPIError, RuntimeError) as exc:
            log.warning("[%s] could not give %s a new Meet link: %s",
                        self.source_user, item.get("id"), exc)

    def _copy_list_settings(self, entry: dict | None, tgt_cal_id: str) -> None:
        """The calendar's colour, the name the user gave it, whether it shows,
        and its default reminders -- per-user settings on calendarList, which
        nothing copied. entry None means the user's primary calendar."""
        if self.settings.dry_run:
            return
        if entry is None:
            try:
                entry = self._retry(lambda: self.src.calendarList().get(
                    calendarId="primary").execute())
            except OPTIONAL_PASS_ERRORS as exc:
                log.warning("[%s] could not read primary calendar settings: %s",
                            self.source_user, exc)
                return
        body, rgb = list_settings(entry)
        # Carried once, it is the person's own: a colour or a name they chose here since stays (lesson 204).
        key = f"calendar:{entry.get('id') or 'primary'}"
        if not body or not self.db.setting_due(self.source_user, key, [body, tgt_cal_id]):
            return
        # The entry's real id, not the "primary" alias: live, every patch through the
        # alias came back 400 "Invalid resource id value". A primary calendar's id is
        # its owner's address.
        cal_id = self.target_user if tgt_cal_id == "primary" else tgt_cal_id
        try:
            now = {} if keeps(self.settings) else self._retry(
                lambda: self.tgt.calendarList().get(calendarId=cal_id).execute())
            self._retry(lambda: self.tgt.calendarList().patch(
                calendarId=cal_id, body=list_settings(entry, now)[0], colorRgbFormat=rgb).execute())
            self.db.setting_carried(self.source_user, key, [body, tgt_cal_id])
        except OPTIONAL_PASS_ERRORS as exc:
            log.warning("[%s] could not copy settings of calendar %s: %s",
                        self.source_user, tgt_cal_id, exc)

    def sync_subscriptions(self) -> int:
        """Re-follow the calendars the user followed but did not own -- a
        colleague's, a team calendar (also one they manage), a public holiday one --
        with the same colour and name. Run after every calendar and its sharing have
        landed, or the calendar being followed is not there, or not shared, yet. Idempotent."""
        entries, token, seen = [], None, set()
        while True:
            resp = self._retry(lambda t=token: self.src.calendarList().list(
                showHidden=True, pageToken=t).execute())
            token = next_page_token(resp, token, seen, "Calendar subscription inventory")
            entries += resp.get("items", [])
            if not token:
                break
        done = 0
        for entry in entries:
            cal_id = entry.get("id")
            if not cal_id or entry.get("primary") or own_calendar(self.db, self.source_user, entry):
                continue
            key = f"subscription::{cal_id}"
            if self.db.get_target_id(self.source_user, key, "subscription"):
                continue
            tgt = (self.db.target_for_source_id(cal_id, types=("calendar", "resource"))
                   or self.db.resolve_identity(cal_id))
            if not tgt and calendar_owner(self.db, entry):      # not here yet: it comes with its owner
                continue
            tgt = tgt or cal_id
            settings_body, rgb = list_settings(entry)
            if self.settings.dry_run:
                continue
            try:
                created = self._retry(lambda b={"id": tgt, **settings_body}: self.tgt.calendarList().insert(
                    body=b, colorRgbFormat=rgb).execute())
                failpoints.hit("calendar.subscription.created", created,
                               user=self.source_user)
            except (PermanentAPIError, RuntimeError) as exc:
                if "duplicate" not in str(exc).lower() and status_of(exc) != 409:
                    self.db.log_audit(self.source_user, key, "calendar_subscription",
                                      "FAILED", str(exc))
                    continue
            self.db.record_mapping(self.source_user, key, tgt, "subscription")
            done += 1
        self.stats["subscriptions"] = self.stats.get("subscriptions", 0) + done
        return done

    def fetch_event(self, eid: str, src_cal_id: str = "primary") -> dict | None:
        """One event by id, for a targeted retry."""
        try:
            return self._retry(lambda: self.src.events().get(
                calendarId=src_cal_id, eventId=eid).execute())
        except (PermanentAPIError, RuntimeError) as exc:
            log.warning("[%s] could not re-read event %s: %s",
                        self.source_user, eid, exc)
            return None

    def _occurrence(self, cal_id: str, master_id: str, original: dict, **kw) -> list[dict]:
        """The target series' occurrence that originally started at `original` ({dateTime} or {date})."""
        if original.get("dateTime"):
            return self._retry(lambda: self.tgt.events().instances(
                calendarId=cal_id, eventId=master_id, originalStart=original["dateTime"], **kw).execute()).get("items", [])
        return [i for i in self._all_pages(lambda token: self.tgt.events().instances(
                    calendarId=cal_id, eventId=master_id, maxResults=2500, pageToken=token, **kw))
                if (i.get("originalStartTime") or {}).get("date") == original["date"]]

    def _series_lives(self, cal_id: str, eid: str) -> bool:
        """Is the series still in the old calendar? Asked once each."""
        if (cal_id, eid) not in self._series:
            self._series[cal_id, eid] = bool(self._event_on(self.src, cal_id, eid))
        return self._series[cal_id, eid]

    def _series_copy(self, day: dict, src_cal_id: str) -> str | None:
        return self.db.get_target_id(self.source_user, self._event_key(src_cal_id, day["recurringEventId"]), "event")

    @staticmethod
    def _on_its_own(day: dict) -> dict:
        """Invited to this one day: the series is not in their calendar, and the day was left out (lesson 245). It is an
        event of its own, with a name of its own: the days of one series share theirs, and an import goes by it."""
        return {**day, "recurringEventId": None, "iCalUID": f"{day['id']}@google.com"}

    # -- recurring exceptions --------------------------------------------------------
    def _handle_exception(self, item: dict, tgt_cal_id: str = "primary",
                          src_cal_id: str = "primary") -> None:
        eid = item["id"]
        recurring_parent = item["recurringEventId"]

        copied = self.db.get_target_id(self.source_user, self._event_key(src_cal_id, eid), "event")
        if copied and not self._is_stale(eid, item, src_cal_id):      # not changed again since
            self.stats["skipped"] += 1
            return
        if self.settings.dry_run:
            self.stats["updated" if copied else "exceptions"] += 1
            return

        # The master is looked up on the same calendar: a series and its
        # exceptions always live together, and an unscoped lookup here would
        # reintroduce the collision this key exists to prevent.
        target_master_id = self._series_copy(item, src_cal_id)
        cancelled, lives = item.get("status") == "cancelled", True
        if cancelled or not (copied or target_master_id):
            try:
                lives = self._series_lives(src_cal_id, recurring_parent)
            except (PermanentAPIError, RuntimeError) as exc:
                self.db.log_audit(self.source_user, eid, "event", "FAILED", str(exc))
                self.stats["failed"] += 1
                return
        if cancelled and not lives:      # the whole series was cancelled: it stays here, this day too, for a person to decide
            self.stats["skipped"] += 1
            return
        if not target_master_id and (copied or not lives):
            self.migrate_event(self._on_its_own(item), tgt_cal_id, src_cal_id)
            return
        if copied:
            self._patch_existing(eid, copied, item, tgt_cal_id, src_cal_id)
            return

        if not target_master_id:
            self.db.log_audit(self.source_user, eid, "event", "SKIPPED_ORPHAN_EXCEPTION",
                              "master recurring event has not migrated")
            self.stats["skipped"] += 1
            return

        # An all-day series has a date, not a time. Asked with neither, Google returned every occurrence and the first
        # one was changed instead (lesson 162): its days are read and matched by their original date.
        original = item.get("originalStartTime") or {}
        original_start = original.get("dateTime")
        if not original_start and not original.get("date"):
            self.db.log_audit(self.source_user, eid, "event", "FAILED", "the changed occurrence names no original start")
            self.stats["failed"] += 1
            return
        try:
            instances = self._occurrence(tgt_cal_id, target_master_id, original)
        except (PermanentAPIError, RuntimeError) as exc:
            self.db.log_audit(self.source_user, eid, "event", "FAILED", str(exc))
            self.stats["failed"] += 1
            return

        if not instances and not cancelled:
            # Re-importing a series the target already held cancels the exceptions it had (c06, a. -> b., 7 Dec 2026:
            # the moved 8 Dec meeting read cancelled from the second of the master's import). Instances leave cancelled
            # ones out; the patch below carries the source's live status back onto that same instance.
            try:
                instances = [i for i in self._occurrence(tgt_cal_id, target_master_id, original, showDeleted=True)
                             if i.get("status") == "cancelled"]
            except (PermanentAPIError, RuntimeError):
                instances = []
        if not instances:
            if not cancelled:      # a cancelled day that is not there either is as it should be
                self.db.log_audit(self.source_user, eid, "event", "SKIPPED_ORPHAN_EXCEPTION",
                                  "no matching instance on the target series")
            self.stats["skipped"] += 1
            return
        target_instance_id = instances[0]["id"]

        # The day as its series left it: what the series has and this day does not is taken off, and its links are repointed.
        patch_body = self._patch_body(item, instances[0])
        try:
            self._retry(lambda: self.tgt.events().patch(
                calendarId=tgt_cal_id, eventId=target_instance_id, body=patch_body,
                supportsAttachments=True, sendUpdates="none",
            ).execute())
        except (PermanentAPIError, RuntimeError) as exc:
            self.db.log_audit(self.source_user, eid, "event", "FAILED", str(exc))
            self.stats["failed"] += 1
            return

        self.db.record_mapping(self.source_user,
                               self._event_key(src_cal_id, eid),
                               target_instance_id, "event")
        # The source 'updated' stamp, so a later pass can tell an event
        # that has changed from one that has not. Drive has always recorded
        # this; calendar logged SUCCESS with no stamp, which is why an event
        # edited after migration could never be recognised as stale.
        self._copied(eid, src_cal_id, item)
        self.stats["exceptions"] += 1
