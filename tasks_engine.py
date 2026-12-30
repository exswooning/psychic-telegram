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

# Writable on insert. `id`, `updated`, `selfLink` and `position` are server
# owned; sending them is rejected or ignored.
TASK_FIELDS = ["title", "notes", "due", "status", "completed", "deleted"]



def _task_key(task: dict, parent: str | None) -> tuple:
    """What a copy shares with its source: title, notes, due day, and its parent on the target."""
    return (task.get("title") or "", task.get("notes") or "", (task.get("due") or "")[:10], parent or "")

class TasksMigrator:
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
    def _iter_lists(self):
        token, seen = None, set()
        while True:
            self.limiter.acquire()
            resp = self._retry(lambda t=token: self.src.tasklists().list(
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
                tasklist=list_id, maxResults=100, pageToken=t,
                showCompleted=True, showHidden=True, showDeleted=False,
            ).execute())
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
            if "404" in str(exc):
                return False
            # Anything else (a network blip, a quota) is not a statement
            # about provisioning, so do not turn it into a permanent skip.
            return True

    def _unmapped_target_lists(self) -> dict[str, list[str]]:
        if self.settings.dry_run:
            return {}
        mapped = {r[0] for r in self.db.conn.execute(
            "SELECT target_id FROM id_mapping WHERE source_user=? AND type='task_list'",
            (self.source_user,))}
        rows, token, first = [], None, True
        default_id = None
        try:
            while True:
                page = self._retry(lambda t=token: self.tgt.tasklists().list(
                    maxResults=100, pageToken=t).execute())
                items = page.get("items", [])
                if first and items:
                    # Google Tasks' first list (also returned by get('@default'))
                    # is a permanent system list, never a recovery candidate.
                    default_id = items[0].get("id")
                    first = False
                rows.extend(items)
                token = page.get("nextPageToken")
                if not token:
                    break
        except (PermanentAPIError, RuntimeError) as exc:
            log.warning("[%s] could not list target task lists for recovery: %s",
                        self.source_user, exc)
            return {}
        stray: dict[str, list[str]] = {}
        for row in rows:
            if row.get("id") not in mapped and row.get("id") not in (default_id, "@default"):
                stray.setdefault(row.get("title") or "", []).append(row["id"])
        return stray

    def _list_is_gone(self, tgt_list: str) -> bool:
        try:
            self.limiter.acquire()
            self._retry(lambda: self.tgt.tasks().list(tasklist=tgt_list, maxResults=1).execute())
        except Exception as exc:      # noqa: BLE001 - unsure is not gone
            return "404" in str(exc) or "notFound" in str(exc)
        return False

    def _migrate_list(self, tl: dict) -> None:
        src_id, title = tl["id"], tl.get("title") or "Imported list"
        existing = self.db.get_target_id(self.source_user, src_id, "task_list")
        if existing and not self.settings.dry_run and self._list_is_gone(existing):
            if keeps(self.settings):      # deleted by the person who uses it (lesson 210)
                self.stats["skipped"] += 1
                return
            # Deleted on the target (a mailbox emptied after the ledger was written): the list and
            # the tasks it held are made again, not skipped as migrated. Only a 404 counts as gone.
            try:
                for t in self._iter_tasks(src_id):
                    self.db.forget_mapping(self.source_user, t["id"], "task")
            except (PermanentAPIError, RuntimeError) as exc:
                self.db.log_audit(self.source_user, src_id, "task_list", "FAILED",
                                  f"could not inspect source tasks before recopy: {exc}")
                self.stats["failed"] += 1
                return
            self.db.forget_mapping(self.source_user, src_id, "task_list")
            self.stats["recopied_missing"] = self.stats.get("recopied_missing", 0) + 1
            existing = None
        if existing:
            tgt_id = existing
            self.stats["skipped"] += 1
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
            self.db.record_mapping(self.source_user, src_id, tgt_id,
                                   "task_list", source_name=title)
            self.stats["lists"] += 1

        self._migrate_tasks(src_id, tgt_id)

    def _migrate_tasks(self, src_list: str, tgt_list: str) -> None:
        try:
            tasks = list(self._iter_tasks(src_list))
        except (PermanentAPIError, RuntimeError) as exc:
            self.db.log_audit(self.source_user, src_list, "task_list",
                              "FAILED", f"could not list tasks: {exc}")
            self.stats["failed"] += 1
            return

        # Parents before children, so a subtask can name a target parent that
        # already exists. Tasks nest one level in the UI but the API permits
        # deeper, so this walks generations rather than assuming two.
        by_parent: dict[str, list[dict]] = {}
        for t in self.budget.trim(tasks):
            by_parent.setdefault(t.get("parent") or "", []).append(t)

        self._strays = self._unmapped_targets(tgt_list)

        def emit(parent_src: str, parent_tgt: str | None) -> None:
            for t in by_parent.get(parent_src, []):
                if shutdown_requested():
                    return
                new_id = self._create_task(t, tgt_list, parent_tgt)
                if new_id:
                    emit(t["id"], new_id)

        emit("", None)
        # A subtask whose parent was not listed (or could not be copied) was left out with no record: it goes to the
        # top of the list, named, rather than nowhere (lesson 165).
        listed = {t["id"] for t in tasks}
        sample = getattr(self.settings, "sample_limit", None) is not None      # a sample leaves tasks out on purpose
        for parent, children in by_parent.items():
            if not parent or sample or shutdown_requested() or self.settings.dry_run:
                continue
            if parent not in listed:
                for t in children:
                    new_id = self._create_task(t, tgt_list, None)
                    if new_id:
                        emit(t["id"], new_id)
            elif not self.db.get_target_id(self.source_user, parent, "task"):
                for t in children:
                    self.db.log_audit(self.source_user, t["id"], "task", "FAILED", "its parent task was not copied")
                    self.stats["failed"] += 1

    def _unmapped_targets(self, tgt_list: str) -> dict:
        """The list's target tasks no ledger row names, by content: a run killed between tasks.insert and
        record_mapping left one, and the next run adopts it instead of inserting a second (F-kill, 27 Nov
        2026: tasks.created@2 left 21 tasks on b. for 20). A failed target inventory must stop before creates."""
        if self.settings.dry_run:
            return {}
        mapped = {r[0] for r in self.db.conn.execute(
            "SELECT target_id FROM id_mapping WHERE source_user=? AND type='task'", (self.source_user,))}
        strays: dict = {}
        for t in self._iter_tasks(tgt_list, client=self.tgt):
            if t["id"] not in mapped:
                strays.setdefault(_task_key(t, t.get("parent")), []).append(t["id"])
        return strays

    def _is_stale(self, src_id: str, task: dict) -> bool:
        """Has the source task changed since it was copied?

        No recorded stamp means the task predates this bookkeeping. Treating
        that as stale would rewrite every task on every pass, so those are
        left alone and only tasks copied from here on stay in step.
        """
        seen = self.db.last_synced_modified_time(self.source_user, src_id, "task")
        now = task.get("updated")
        return bool(seen and now and now > seen)

    def _patch_existing(self, src_id: str, target_id: str, task: dict,
                        tgt_list: str) -> None:
        """Carry a source-side edit onto the copy already made."""
        if self.settings.dry_run:
            self.stats["updated"] += 1
            return
        # Google leaves an emptied note or due date out: said as empty, or the old one stays on the copy (lesson 165).
        body = {"notes": "", "due": None, **{f: task[f] for f in TASK_FIELDS if task.get(f) is not None}}
        try:
            if keeps(self.settings):
                self.limiter.acquire()
                now = self._retry(lambda: self.tgt.tasks().get(tasklist=tgt_list, task=target_id).execute())
                if now.get("deleted") or edited_there(self.db, self.source_user, src_id, "task", now.get("updated")):
                    self.stats["skipped"] += 1      # done, edited or deleted in the new account: it stays (lesson 211)
                    return
            self.limiter.acquire()
            self._retry(lambda: self.tgt.tasks().patch(
                tasklist=tgt_list, task=target_id, body=body).execute())
        except (PermanentAPIError, RuntimeError) as exc:
            if keeps(self.settings) and "404" in str(exc):      # deleted there, and Google has forgotten it
                self.stats["skipped"] += 1
                return
            self.db.log_audit(self.source_user, src_id, "task", "FAILED",
                              f"update: {exc}")
            self.stats["failed"] += 1
            return
        self.db.log_audit(self.source_user, src_id, "task", "SUCCESS",
                          modified_time=task.get("updated"))
        self.stats["updated"] += 1

    def _create_task(self, task: dict, tgt_list: str,
                     parent: str | None) -> str | None:
        src_id = task["id"]
        existing = self.db.get_target_id(self.source_user, src_id, "task")
        if existing:
            # A task already copied used to be skipped outright, so anything
            # done to it afterwards -- renamed, re-dated, and above all
            # COMPLETED -- never reached the target. A migration runs for
            # days and people keep working their lists throughout, so the
            # target ended up holding a to-do list frozen at the moment each
            # task was first copied.
            if self._is_stale(src_id, task):
                self._patch_existing(src_id, existing, task, tgt_list)
            else:
                self.stats["skipped"] += 1
            return existing
        if self.settings.dry_run:
            self.stats["tasks"] += 1
            return None

        body = {f: task[f] for f in TASK_FIELDS if f in task and task[f] is not None}
        # Preserve an empty source title rather than inventing visible text.
        # A refusal is recorded as FAILED, never disguised as a faithful copy.
        body.setdefault("title", "")
        kw = {"tasklist": tgt_list, "body": body}
        if parent:
            kw["parent"] = parent
        strays = getattr(self, "_strays", {}).get(_task_key(task, parent))
        if strays:
            created = {"id": strays.pop()}
            self.stats["adopted"] = self.stats.get("adopted", 0) + 1
        else:
            attempts = []

            def insert(k=kw):
                attempts.append(1)
                if len(attempts) > 1:      # a retry: an earlier insert may have landed with its reply lost (F-lost)
                    self._strays = self._unmapped_targets(tgt_list)
                    landed = self._strays.get(_task_key(task, parent))
                    if landed:
                        self.stats["adopted"] = self.stats.get("adopted", 0) + 1
                        return {"id": landed.pop()}
                return failpoints.hit("tasks.created", self.tgt.tasks().insert(**k).execute(), user=self.source_user)
            try:
                self.limiter.acquire()
                created = self._retry(insert)
            except (PermanentAPIError, RuntimeError) as exc:
                self.db.log_audit(self.source_user, src_id, "task", "FAILED",
                                  str(exc))
                self.stats["failed"] += 1
                return None

        self.db.record_mapping(self.source_user, src_id, created["id"], "task")
        # The source stamp, so a later pass can tell a changed task from an
        # unchanged one. Drive has always recorded this; tasks recorded
        # nothing, so there was never anything to compare.
        self.db.log_audit(self.source_user, src_id, "task", "SUCCESS",
                          modified_time=task.get("updated"))
        self.stats["tasks"] += 1
        return created["id"]
