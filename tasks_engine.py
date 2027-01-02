"""
tasks_engine.py
===============
Google Tasks, via the Tasks API.

The smallest engine here and close to the highest fidelity: task lists, tasks,
notes, due dates, completion state and parent/child nesting all survive.

The one loss, stated plainly
----------------------------
`updated` is server-assigned and cannot be set, so every migrated task shows
today's date as its last-modified. `due` and `completed` *are* writable, so
the dates people actually look at are preserved -- which makes this a
cosmetic loss rather than the substantive one the same limitation causes in
Chat.

Ordering
--------
Subtasks reference their parent by id, so a list is walked parents-first and
each child is created with the *target* parent id. Creating them in the order
the API returns them would either fail or silently flatten the hierarchy --
and a flattened checklist looks complete while having lost its structure.

A task made without naming the one before it goes to the top of its list, so
siblings are made from the last to the first: from the first on, every list
arrived upside down (lesson 236). One put in another order later follows
(_follow_order).
"""

from __future__ import annotations

import json
import logging
from difflib import SequenceMatcher

import failpoints

from sample_budget import Budget
from pagination import next_page_token

from account_in_use import edited_there, follows, keeps, kept_time, taken_along, written_now
from link_rewrite import rewrite_fields
from verification_reads import status_of
from resilience import (PermanentAPIError, RateLimiter, retry_on_google_error,
                        shutdown_requested)

log = logging.getLogger(__name__)

# Writable on insert. `id`, `updated`, `selfLink` and `position` are server
# owned; sending them is rejected or ignored.
TASK_FIELDS = ["title", "notes", "due", "status", "completed", "deleted"]
LINKS_IN = ("title", "notes")
# What a listing has to be asked for. One assigned from a Doc or a Chat space is left out otherwise; it arrives as a task
# of the person's own, for nobody can assign it again from there.
SHOWN = {"showCompleted": True, "showHidden": True, "showDeleted": False, "showAssigned": True}


def _task_key(task: dict, parent: str | None) -> tuple:
    """What a copy shares with its source: title, notes, due day, and its parent on the target."""
    return (task.get("title") or "", task.get("notes") or "", (task.get("due") or "")[:10], parent or "")


def orders(tasks, copies: dict, there: dict):
    """For a list's own tasks, and for those under each task: their copies as the old account has them in order, and as the
    new one does. Only open ones (Google shows a finished one by its day) whose copy is in the same place. `there`: the
    copies of this list by id."""
    rows: dict = {}
    for t in sorted(tasks, key=lambda t: t.get("position") or ""):
        i = copies.get(t["id"])
        copy = there.get(i)
        if copy and "completed" not in (t.get("status"), copy.get("status")) and copies.get(t.get("parent")) == copy.get("parent"):
            rows.setdefault(t.get("parent"), []).append(i)
    for row in rows.values():
        yield row, sorted(row, key=lambda i: there[i].get("position") or "")


class TasksMigrator:
    # Unlimited by default, and shared: an unlimited Budget never changes, so this is
    # safe for every instance -- including ones built without __init__ (tests do).
    # __init__ replaces it with the run's own when a sample is asked for.
    budget = Budget(None)
    # The new account as it was when this pass began (_read_target); None: not read.
    _lists_there: dict | None = None      # list -> its name
    _where: dict | None = None            # task -> (its list, the task)
    _main_there = _main_here = None       # each account's own first list

    def __init__(self, auth, db, settings, source_user: str, target_user: str):
        self.budget = Budget(getattr(settings, "sample_limit", None))
        self.auth = auth
        self.db = db
        self.settings = settings
        self.source_user = source_user
        self.target_user = target_user
        self.src = auth.source_tasks(source_user)
        self.tgt = auth.target_tasks(target_user)
        self.limiter = RateLimiter(settings.per_user_qps)
        self.stats = {"lists": 0, "tasks": 0, "skipped": 0,
                      "updated": 0, "failed": 0}

    def _retry(self, fn, label=None):
        return retry_on_google_error(
            max_retries=self.settings.max_retries,
            base_delay=self.settings.base_backoff,
            max_delay=self.settings.max_backoff,
            label=label or "tasks",
        )(fn)()

    # -- reading -------------------------------------------------------------
    def _iter_lists(self, client=None):
        token, seen = None, set()
        while True:
            self.limiter.acquire()
            resp = self._retry(lambda t=token: (client or self.src).tasklists().list(
                maxResults=100, pageToken=t).execute())
            token = next_page_token(resp, token, seen, "Task-list inventory")
            for tl in resp.get("items", []):
                yield tl
            if not token:
                return

    def _iter_tasks(self, list_id: str, client=None):
        token, seen = None, set()
        while True:
            self.limiter.acquire()
            resp = self._retry(lambda t=token: (client or self.src).tasks().list(
                tasklist=list_id, maxResults=100, pageToken=t, **SHOWN).execute())
            token = next_page_token(resp, token, seen, "Task inventory")
            for t in resp.get("items", []):
                yield t
            if not token:
                return

    # -- entry point ---------------------------------------------------------
    def run(self) -> dict:
        lists = list(self._iter_lists())

        # Probe the target once, before writing anything.
        #
        # Google Tasks answers 404 on users/@me/lists for an account the
        # service was never provisioned for. Without this, every list the
        # source has is attempted and recorded FAILED -- live, one user's
        # two lists failed on every run, were retried forever, and sat in
        # the UI as work needing a person. Eight other accounts on the same
        # tenant listed fine, so it is the account, not the tenant, and no
        # retry or code change reaches it.
        if lists and not self._target_has_tasks():
            log.warning("[%s] Google Tasks is not enabled on the target "
                        "account; %d list(s) not migrated",
                        self.source_user, len(lists))
            for tl in lists:
                self.db.log_audit(
                    self.source_user, tl["id"], "task_list",
                    "SKIPPED_SERVICE_UNAVAILABLE",
                    "Google Tasks is not enabled on the target account")
            self.stats["skipped"] += len(lists)
            return dict(self.stats)

        self._read_target()
        self._main_here = self._main_list(self.src, lists)
        # A task-list has no client-supplied idempotency key. Keep the target
        # inventory once so a list created just before a process kill can be
        # paired back to its source by title on the next run.
        self._stray_lists = self._unmapped_target_lists()

        # migrate_user() only checks SHUTDOWN between whole services, so
        # someone with many lists would otherwise run to the end of them
        # regardless of how long ago Stop was pressed.
        for tl in lists:
            if shutdown_requested():
                log.warning("[%s] stopping tasks migration early -- "
                           "signal received", self.source_user)
                break
            self._migrate_list(tl)
        return dict(self.stats)

    def _target_has_tasks(self) -> bool:
        """Can the target account use Tasks at all?

        A skip is a decision and a failure is a defect; recording the wrong
        one trains people to ignore the failure list.
        """
        try:
            self.tgt.tasklists().list(maxResults=1).execute()
            return True
        except Exception as exc:      # noqa: BLE001 - any refusal means no
            if status_of(exc) == 404:
                return False
            # Anything else (a network blip, a quota) is not a statement
            # about provisioning, so do not turn it into a permanent skip.
            return True

    def _read_target(self) -> None:
        """The new account's lists and tasks, read once: which list each copy is in, and what no ledger row names. It
        stops the pass when it cannot be read: nothing is created without it."""
        if self.settings.dry_run:
            return
        lists = list(self._iter_lists(self.tgt))
        self._lists_there = {tl["id"]: tl.get("title") or "" for tl in lists}
        self._main_there = self._main_list(self.tgt, lists)
        self._where = {}
        for tl in lists:
            self._read_list(tl["id"])

    def _read_list(self, list_id: str) -> None:
        rows = {t["id"]: (list_id, t) for t in self._iter_tasks(list_id, client=self.tgt)}
        self._where = {**{t: at for t, at in (self._where or {}).items() if at[0] != list_id}, **rows}

    def _linked(self, task: dict) -> dict:
        """The task with its links opening the copies, as in emails and meetings. Until lesson 319 they went on opening the
        old files, and nobody said so."""
        if not getattr(self.settings, "rewrite_drive_links", False):
            return task
        return rewrite_fields(task, LINKS_IN, self.db.target_for_source_id)

    def _main_list(self, client, lists: list[dict]) -> str | None:
        """The list Google itself gave the account ("My Tasks"), where Gmail and Calendar put a new task."""
        try:
            self.limiter.acquire()
            return self._retry(lambda: client.tasklists().get(tasklist="@default").execute())["id"]
        except (PermanentAPIError, RuntimeError):
            return lists[0]["id"] if lists else None

    def _unmapped_target_lists(self) -> dict[str, list[str]]:
        mapped = set(self.db.mapped_ids(self.source_user, ("task_list",)).values())
        stray: dict[str, list[str]] = {}
        for list_id, title in (self._lists_there or {}).items():
            if list_id not in mapped and list_id != self._main_there:      # Google's own list is never a leftover
                stray.setdefault(title, []).append(list_id)
        return stray

    def _into_main_list(self, src_id: str, title: str, copy: str | None) -> str | None:
        """The old account's own first list goes into the new account's own first list. Bitport used to make a second one
        of the same name beside it, which held the old tasks while Gmail and Calendar put the new ones into the first
        (read on infinexcreation.com's three people, 31 Dec 2026: two "My Tasks" each; lesson 237).

        Only while nothing is in either: a list with tasks in it stays as it is. The empty one Bitport made then goes."""
        main, there = self._main_there, self._lists_there or {}
        held = {at for at, _ in (self._where or {}).values()}
        if (src_id != self._main_here or not main or copy == main or main in held or copy in held
                or (copy and there.get(copy) != title)      # gone, or given another name by the person
                or main in self.db.mapped_ids(self.source_user, ("task_list",)).values()):
            return copy
        self.db.record_mapping(self.source_user, src_id, main, "task_list", source_name=title)
        if copy:
            try:
                self.limiter.acquire()
                self._retry(lambda: self.tgt.tasklists().delete(tasklist=copy).execute())
                self.stats["second_lists_removed"] = self.stats.get("second_lists_removed", 0) + 1
            except (PermanentAPIError, RuntimeError) as exc:
                log.warning("[%s] the second, empty list %r could not be deleted: %s", self.source_user, title, exc)
        return main

    def _follow_title(self, src_id: str, title: str, copy: str) -> None:
        """A list given another name in the old account since it was migrated (lesson 235)."""
        shown, key = (self._lists_there or {}).get(copy), f"tasks:list:{src_id}"
        if shown is None or not follows(self.db, self.settings, self.source_user, key, title, shown):
            return
        try:
            self.limiter.acquire()
            self._retry(lambda: self.tgt.tasklists().patch(tasklist=copy, body={"title": title}).execute())
        except (PermanentAPIError, RuntimeError) as exc:
            log.warning("[%s] task list %r could not be given its new name: %s", self.source_user, title, exc)
            return
        self._lists_there[copy] = title
        self.db.setting_carried(self.source_user, key, title, title)
        self.stats["lists_followed"] = self.stats.get("lists_followed", 0) + 1

    def _list_is_gone(self, tgt_list: str) -> bool:
        try:
            self.limiter.acquire()
            self._retry(lambda: self.tgt.tasks().list(tasklist=tgt_list, maxResults=1).execute())
        except Exception as exc:      # noqa: BLE001 - unsure is not gone
            return status_of(exc) == 404 or "notFound" in str(exc)
        return False

    def _migrate_list(self, tl: dict) -> None:
        src_id, title = tl["id"], tl.get("title") or "Imported list"
        existing = self.db.get_target_id(self.source_user, src_id, "task_list")
        if existing and not self.settings.dry_run and existing not in (self._lists_there or ()) and self._list_is_gone(existing):
            if keeps(self.settings):      # deleted by the person who uses it (lesson 210)
                self.stats["skipped"] += 1
                return self._migrate_tasks(src_id, None)
            # Deleted on the target (a mailbox emptied after the ledger was written): the list and
            # the tasks it held are made again, not skipped as migrated. Only a 404 counts as gone.
            self.db.forget_mapping(self.source_user, src_id, "task_list")
            self.stats["recopied_missing"] = self.stats.get("recopied_missing", 0) + 1
            existing = None
        tgt_id = existing if self.settings.dry_run else self._into_main_list(src_id, title, existing)
        if tgt_id:
            self.stats["skipped" if existing else "lists"] += 1
        elif self.settings.dry_run:
            self.stats["lists"] += 1
            return
        else:
            stray_lists = getattr(self, "_stray_lists", {}).get(title, [])
            if stray_lists:
                tgt_id = stray_lists.pop(0)
                self.stats["adopted_lists"] = self.stats.get("adopted_lists", 0) + 1
            else:
                try:
                    self.limiter.acquire()
                    created = self._retry(lambda: self.tgt.tasklists().insert(
                        body={"title": title}).execute())
                    created = failpoints.hit("tasks.list.created", created,
                                             user=self.source_user)
                except (PermanentAPIError, RuntimeError) as exc:
                    self.db.log_audit(self.source_user, src_id, "task_list",
                                      "FAILED", str(exc))
                    self.stats["failed"] += 1
                    return
                tgt_id = created["id"]
                self._lists_there = {**(self._lists_there or {}), tgt_id: title}
            self.db.record_mapping(self.source_user, src_id, tgt_id,
                                   "task_list", source_name=title)
            self.stats["lists"] += 1

        self._follow_title(src_id, title, tgt_id)
        self._migrate_tasks(src_id, tgt_id)

    def _migrate_tasks(self, src_list: str, tgt_list: str | None) -> None:
        try:
            tasks = [self._linked(t) for t in self._iter_tasks(src_list)]
        except (PermanentAPIError, RuntimeError) as exc:
            self.db.log_audit(self.source_user, src_list, "task_list",
                              "FAILED", f"could not list tasks: {exc}")
            self.stats["failed"] += 1
            return
        if (self.db.get_audit(self.source_user, src_list, "task_list") or {"status": ""})["status"] == "FAILED":
            # An empty one leaves no other record: an outage's stood as "not copied" for good (lesson 307).
            self.db.log_audit(self.source_user, src_list, "task_list", "SUCCESS", "read since")
        if tgt_list is None:      # no such list there any more: only a task whose copy stands in another one is kept up
            for t in tasks:
                copy = self.db.get_target_id(self.source_user, t["id"], "task")
                if copy in self._where and self._is_stale(t["id"], t):
                    self._patch_existing(t["id"], copy, t, tgt_list)
            return

        # Parents before children, so a subtask can name a target parent that
        # already exists. Tasks nest one level in the UI but the API permits
        # deeper, so this walks generations rather than assuming two.
        by_parent: dict[str, list[dict]] = {}
        for t in sorted(self.budget.trim(tasks), key=lambda t: t.get("position") or ""):
            by_parent.setdefault(t.get("parent") or "", []).append(t)

        self._strays = self._unmapped_targets(tgt_list)

        def emit(parent_src: str, parent_tgt: str | None, into: str) -> None:
            siblings, above, last = by_parent.get(parent_src, []), {}, None
            for t in siblings:      # which copy a new one goes under: the nearest task above it that is there already
                above[t["id"]] = last
                copy = self.db.get_target_id(self.source_user, t["id"], "task")
                at, there = (self._where or {}).get(copy, (None, {}))
                if at == into and there.get("parent") == parent_tgt and not there.get("hidden"):
                    last = copy
            for t in reversed(siblings):
                if shutdown_requested():
                    return
                new_id = self._create_task(t, into, parent_tgt, above[t["id"]])
                if new_id:      # the tasks under it: where it is now, or at the top when the person deleted it there
                    at = (self._where or {}).get(new_id, (None,))[0]
                    emit(t["id"], new_id if at else None, at or tgt_list)

        emit("", None, tgt_list)
        if not self.settings.dry_run and not shutdown_requested():
            try:
                self._follow_order(src_list, tasks, tgt_list)
            except (PermanentAPIError, RuntimeError) as exc:      # tried again by the next pass
                log.warning("[%s] the order of task list %s could not be brought in line: %s", self.source_user, src_list, exc)
        # A subtask whose parent was not listed (or could not be copied) was left out with no record: it goes to the
        # top of the list, named, rather than nowhere (lesson 165).
        listed = {t["id"] for t in tasks}
        sample = getattr(self.settings, "sample_limit", None) is not None      # a sample leaves tasks out on purpose
        for parent, children in by_parent.items():
            if not parent or sample or shutdown_requested() or self.settings.dry_run:
                continue
            if parent not in listed:
                for t in reversed(children):
                    new_id = self._create_task(t, tgt_list, None)
                    if new_id:
                        emit(t["id"], new_id, tgt_list)
            elif not self.db.get_target_id(self.source_user, parent, "task"):
                for t in children:
                    self.db.log_audit(self.source_user, t["id"], "task", "FAILED", "its parent task was not copied")
                    self.stats["failed"] += 1

    def _unmapped_targets(self, tgt_list: str, again: bool = False) -> dict:
        """The list's target tasks no ledger row names, by content: a run killed between tasks.insert and
        record_mapping left one, and the next run adopts it instead of inserting a second (F-kill, 27 Nov
        2026: tasks.created@2 left 21 tasks on b. for 20). A failed target inventory must stop before creates."""
        if self.settings.dry_run:
            return {}
        if again or self._where is None:
            self._read_list(tgt_list)
        mapped = set(self.db.mapped_ids(self.source_user, ("task",)).values())
        strays: dict = {}
        for tid, (at, t) in self._where.items():
            if at == tgt_list and tid not in mapped:
                strays.setdefault(_task_key(t, t.get("parent")), []).append(tid)
        return strays

    def _is_stale(self, src_id: str, task: dict) -> bool:
        """Has the source task changed since it was copied?

        No recorded stamp means the task predates this bookkeeping. Treating
        that as stale would rewrite every task on every pass, so those are
        left alone and only tasks copied from here on stay in step.
        """
        row = self.db.get_audit(self.source_user, src_id, "task")
        seen = row["modified_time"] if row else None      # also of one whose last update failed: it is tried again
        now = task.get("updated")
        return bool(seen and now and now > seen)

    def _patch_existing(self, src_id: str, target_id: str, task: dict,
                        tgt_list: str) -> None:
        """Carry a source-side edit onto the copy already made."""
        if self.settings.dry_run:
            self.stats["updated"] += 1
            return
        tgt_list = (self._where or {}).get(target_id, (tgt_list, None))[0]      # where the copy is, not where it was first put
        # Google leaves an emptied note, a due date taken off and a completion taken back out: said as empty, or the old
        # one stays on the copy (lesson 165; a reopened task kept its completion date until lesson 235).
        body = {"notes": "", "due": None, "completed": None, **{f: task[f] for f in TASK_FIELDS if task.get(f) is not None}}
        try:
            if keeps(self.settings):
                self.limiter.acquire()
                now = self._retry(lambda: self.tgt.tasks().get(tasklist=tgt_list, task=target_id).execute())
                if now.get("deleted") or edited_there(self.db, self.source_user, src_id, "task", now.get("updated")):
                    self.stats["skipped"] += 1      # done, edited or deleted in the new account: it stays (lesson 211)
                    return
            self.limiter.acquire()
            now = self._retry(lambda: self.tgt.tasks().patch(
                tasklist=tgt_list, task=target_id, body=body).execute())
        except (PermanentAPIError, RuntimeError) as exc:
            if keeps(self.settings) and status_of(exc) == 404:      # deleted there, and Google has forgotten it
                self.stats["skipped"] += 1
                return
            self.db.log_audit(self.source_user, src_id, "task", "FAILED",
                              f"update: {exc}")
            self.stats["failed"] += 1
            return
        if self._where is not None:
            self._where[target_id] = (tgt_list, now)
        self.db.log_audit(self.source_user, src_id, "task", "SUCCESS",
                          modified_time=task.get("updated"))
        self.stats["updated"] += 1

    def _follow_place(self, src_id: str, target_id: str, tgt_list: str, parent: str | None, previous: str | None = None) -> None:
        """A task moved to another list, or under another task, in the old account since it was migrated. Until lesson 235
        its copy stayed where it was first put, read as missing there, and no later edit of it could be carried."""
        at, there = (self._where or {}).get(target_id, (None, {}))
        key, place = f"tasks:place:{src_id}", [tgt_list, parent]
        if not at or not follows(self.db, self.settings, self.source_user, key, place, [at, there.get("parent")]):
            return
        kw = {"tasklist": at, "task": target_id, **({"parent": parent} if parent else {}), **({"previous": previous} if previous else {}),
              **({"destinationTasklist": tgt_list} if at != tgt_list else {})}
        when = kept_time(self.db, self.source_user, src_id, "task", there.get("updated"))
        try:
            self.limiter.acquire()
            new_id = self._retry(lambda: self.tgt.tasks().move(**kw).execute()).get("id", target_id)
            if new_id != target_id:      # Google does not say that it keeps the id
                self.db.record_mapping(self.source_user, src_id, new_id, "task")
            if at != tgt_list:      # nor whether the tasks under it come along
                self._read_list(tgt_list)
                for child, copy in self.db.mapped_ids(self.source_user, ("task",)).items():
                    now, t = self._where.get(copy) or (None, {})
                    if now == tgt_list and t.get("parent") == new_id:
                        taken_along(self.db, self.source_user, f"tasks:place:{child}", [at, target_id], [tgt_list, new_id])
            else:
                self._where[new_id] = (at, {**there, "parent": parent, "position": None})
        except (PermanentAPIError, RuntimeError) as exc:
            self.db.log_audit(self.source_user, src_id, "task", "FAILED", f"move: {exc}", at=when)
            self.stats["failed"] += 1
            return
        self.db.setting_carried(self.source_user, key, place, place)
        self.db.log_audit(self.source_user, src_id, "task", "SUCCESS", at=when)
        self.stats["moved"] = self.stats.get("moved", 0) + 1

    def _follow_order(self, src_list: str, tasks: list[dict], tgt_list: str) -> None:
        """A list whose tasks were put in another order in the old account since it was migrated (lesson 265). Somebody who
        works in the new account keeps their own: two tasks there no longer stand as they did after the last pass."""
        if any(at == tgt_list and not t.get("position") for at, t in (self._where or {}).values()):
            self._read_list(tgt_list)      # one was made or moved in this pass: where Google put it
        copies = self.db.mapped_ids(self.source_user, ("task",))
        there = {i: t for i, (at, t) in (self._where or {}).items() if at == tgt_list}
        rows, key = list(orders(tasks, copies, there)), f"setting:tasks:order:{src_list}"
        now = [want for want, _ in rows]
        was = json.loads((self.db.mirror_fingerprint(self.source_user, key) or {}).get("parents") or "null")
        theirs = was is None or any([i for i in have if i in row] != [i for i in row if i in have] for row in was for _, have in rows)
        if theirs and keeps(self.settings) and any(want != have for want, have in rows):
            return
        src_of = {t: s for s, t in copies.items()}
        for want, have in rows:
            stay = {t for b in SequenceMatcher(None, have, want, autojunk=False).get_matching_blocks() for t in want[b.b:b.b + b.size]}
            for above, tid in zip([None, *want], want):
                if tid in stay:
                    continue
                parent, src_id = there[tid].get("parent"), src_of[tid]
                edited = edited_there(self.db, self.source_user, src_id, "task", there[tid].get("updated"))
                self.limiter.acquire()
                self._retry(lambda: self.tgt.tasks().move(tasklist=tgt_list, task=tid, **({"parent": parent} if parent else {}),
                                                          **({"previous": above} if above else {})).execute())
                if not edited:
                    written_now(self.db, self.source_user, [src_id], "task")
                self.stats["reordered"] = self.stats.get("reordered", 0) + 1
        if now != was:
            self.db.put_mirror_fingerprint(self.source_user, key, parents=json.dumps(now))

    def _create_task(self, task: dict, tgt_list: str,
                     parent: str | None, previous: str | None = None) -> str | None:
        src_id = task["id"]
        existing = self.db.get_target_id(self.source_user, src_id, "task")
        if existing and self._where is not None and existing not in self._where and not keeps(self.settings):
            # In none of the new account's lists, and nobody works there who could have deleted it: made again.
            self.db.forget_mapping(self.source_user, src_id, "task")
            existing = None
        if existing:
            # A task already copied used to be skipped outright, so anything
            # done to it afterwards -- renamed, re-dated, and above all
            # COMPLETED -- never reached the target. A migration runs for
            # days and people keep working their lists throughout, so the
            # target ended up holding a to-do list frozen at the moment each
            # task was first copied.
            there = (self._where or {}).get(existing, (None, {}))[1]
            if self._is_stale(src_id, task) or self._linked(there) != there:      # or a file it links to came since
                self._patch_existing(src_id, existing, task, tgt_list)
            else:
                self.stats["skipped"] += 1
            self._follow_place(src_id, existing, tgt_list, parent, previous)
            return self.db.get_target_id(self.source_user, src_id, "task")
        if self.settings.dry_run:
            self.stats["tasks"] += 1
            return None

        body = {f: task[f] for f in TASK_FIELDS if f in task and task[f] is not None}
        # Preserve an empty source title rather than inventing visible text.
        # A refusal is recorded as FAILED, never disguised as a faithful copy.
        body.setdefault("title", "")
        kw = {"tasklist": tgt_list, "body": body, **({"parent": parent} if parent else {}),
              **({"previous": previous} if previous else {})}
        strays = getattr(self, "_strays", {}).get(_task_key(task, parent))
        if strays:
            created = {"id": strays.pop()}
            self.stats["adopted"] = self.stats.get("adopted", 0) + 1
        else:
            attempts = []

            def insert():
                attempts.append(1)
                if len(attempts) > 1:      # a retry: an earlier insert may have landed with its reply lost (F-lost)
                    self._strays = self._unmapped_targets(tgt_list, again=True)
                    landed = self._strays.get(_task_key(task, parent))
                    if landed:
                        self.stats["adopted"] = self.stats.get("adopted", 0) + 1
                        return {"id": landed.pop()}
                return failpoints.hit("tasks.created", self.tgt.tasks().insert(**kw).execute(), user=self.source_user)
            try:
                self.limiter.acquire()
                try:
                    created = self._retry(insert)
                except PermanentAPIError:
                    if not kw.pop("previous", None):
                        raise
                    created = self._retry(insert)      # its place in the list matters less than that it is there
            except (PermanentAPIError, RuntimeError) as exc:
                self.db.log_audit(self.source_user, src_id, "task", "FAILED",
                                  str(exc))
                self.stats["failed"] += 1
                return None

        self.db.record_mapping(self.source_user, src_id, created["id"], "task")
        self.db.setting_carried(self.source_user, f"tasks:place:{src_id}", [tgt_list, parent], [tgt_list, parent])
        if self._where is not None:
            self._where[created["id"]] = (tgt_list, {**body, "parent": parent})
        # The source stamp, so a later pass can tell a changed task from an
        # unchanged one. Drive has always recorded this; tasks recorded
        # nothing, so there was never anything to compare.
        self.db.log_audit(self.source_user, src_id, "task", "SUCCESS",
                          modified_time=task.get("updated"))
        self.stats["tasks"] += 1
        return created["id"]
