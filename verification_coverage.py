"""Explicit evidence for migration coverage; missing checks never become passes."""

from __future__ import annotations

import time
import json

from verification_reads import error_detail, status_of

VERSION = 2


NO_READ_API = {"application/vnd.google-apps.vid", "application/vnd.google-apps.site"}

def check(key, label, status, checked=0, matched=0, note=None, required=True):
    return {
        "key": key,
        "label": label,
        "status": status,
        "checked": checked,
        "matched": matched,
        "required": required,
        "note": note,
    }


def pages(v, call, key):
    token, seen, rows = None, set(), []
    while True:
        response = v._x(lambda: call(token).execute())
        rows.extend(response.get(key, []))
        token = response.get("nextPageToken")
        if not token:
            return rows
        if token in seen:
            raise RuntimeError(f"{key} inventory repeated a page token")
        seen.add(token)


FORM_MIME = "application/vnd.google-apps.form"


COMMENT_WINDOW = 50      # files whose threads are read side by side before the next window starts


def _comment_pairs(v, pairs):
    """(files to read, how many of the rest were sampled, how many rest). Every file the ledger knows has comments -- a
    copied thread or reply (keyed `<file>::...`), or a comment read that failed or was skipped -- plus an even sample of
    the rest (VERIFY_COMMENT_SAMPLE, 0.05; 1 reads every file) to catch a thread the migration never saw. a. -> b.,
    6 Dec 2026: 164 comments over ~122,000 files, and two reads per file made this the check's longest phase."""
    import os
    share = float(os.getenv("VERIFY_COMMENT_SAMPLE", "0.05"))
    if share >= 1:
        return pairs, 0, 0
    known = {r[0].split("::", 1)[0] for r in v.db.conn.execute(
        "SELECT source_id FROM id_mapping WHERE source_user=? AND type IN ('comment','comment_reply')", (v.src_user,))}
    known |= {r[0] for r in v.db.conn.execute(
        "SELECT item_id FROM audit_log WHERE source_user=? AND item_type='comment'", (v.src_user,))}
    rest = [p for p in pairs if p[0] not in known]
    picked = rest[::max(1, round(1 / share))] if share > 0 else []
    return [p for p in pairs if p[0] in known] + picked, len(picked), len(rest)


def _is_form(svc, fid, execute=lambda fn: fn()) -> bool:
    """A type Drive keeps no comments for (a Form, an Apps Script project -- it.department@, 15 Nov 2026 -- ...):
    the API answers 404 for its threads, which means no comments, not an unreadable file."""
    from drive_engine import DriveMigrator
    try:
        return execute(lambda: svc.files().get(fileId=fid, fields="mimeType", supportsAllDrives=True)
                       .execute()).get("mimeType") in DriveMigrator.NO_COMMENTS_API
    except Exception:      # noqa: BLE001 - unknown type: let the original error stand
        return False


def _source_gone(svc, fid, execute=lambda fn: fn()) -> bool:
    """The source file was deleted or trashed after it was copied: its threads answer 404 because it is gone, and the
    target keeps its copy (Bitport holds deletions). True only when the source says so; anything else is unknown."""
    try:
        return bool(execute(lambda: svc.files().get(fileId=fid, fields="trashed", supportsAllDrives=True)
                            .execute()).get("trashed"))
    except Exception as exc:      # noqa: BLE001
        return status_of(exc) == 404


def add(v, result, key, label, fn):
    try:
        result.setdefault("checks", []).append(fn())
    except Exception as exc:
        detail = error_detail(exc)
        result.setdefault("checks", []).append(
            check(key, label, "INCOMPLETE", note=detail)
        )
        result["errors"].append(f"{label}: {detail}")


def permissions_status(result: dict) -> str:
    """The verdict of drive.permissions from one user's Drive result."""
    sharing = result.get("sharing") or {}
    return (
        "EMPTY"
        if result.get("emptySource")
        else "INCOMPLETE"
        if any("sharing" in e for e in result["errors"])
        else "DIFFERENCES"
        if any(
            any("grant" in d for d in item.get("diffs", []))
            for item in result["differences"]
        )
        else "NOT_VERIFIED"
        # Only an OWED grant is still due; a deliberate skip (no Google account at all) is
        # a decision, not something left to check (live: finance@s. read INCOMPLETE on 2
        # such grants while its own note said "0 remain unverified"). A result saved before
        # owed was counted keeps the old reading.
        if sharing.get("owed", sharing.get("notReproduced")) or result.get("not_owner") or (
            result.get("carriedIn") and (
                not result.get("externalSharing")
                or result["externalSharing"].get("unverified")
                or result["externalSharing"].get("notChecked")))
        else "MATCHED"
        if sharing.get("filesCompared", 0)
        # Nothing to compare: what they have is others', whose sharing is theirs, or its copy is not there any more and is
        # named for that. Until lessons 302 and 326 such a person was never finished.
        else "EMPTY"
        if result.get("checked") and result.get("sharingTheirs", 0) + result.get("carriedIn", 0) >= result.get("onBothSides", result["checked"])
        else "NOT_VERIFIED"
    )


def native_checked_count(evidence, native_ids) -> int:
    """This user's in-scope natives whose content was compared, each once."""
    ids = set(native_ids or ())
    return len({e.get("source") for e in evidence
                if e.get("service") == "drive" and e.get("nativeFeaturesChecked") and e.get("source") in ids})


REACHABLE_SHARE = ("LINK_ACCESS", "GRANTED")


def _reachable_through_shared_folder(v, files, ids: set) -> set:
    """The ids that sit (at any depth) under an item whose outsider_access decision left it reachable as a whole."""
    if not ids:
        return set()
    try:
        whole = {r[0] for r in v.db.conn.execute(
            "SELECT item_id FROM audit_log WHERE source_user=? AND item_type='outsider_access' AND status IN (%s)"
            % ",".join("?" * len(REACHABLE_SHARE)), (v.src_user, *REACHABLE_SHARE))}
    except Exception:      # noqa: BLE001 - no decisions table yet: nothing is reachable that way
        return set()
    if not whole:
        return set()
    parent = {f["id"]: (f.get("parents") or [None])[0] for f in files}
    out = set()
    for fid in ids:
        cur, seen = fid, set()          # the shared folder itself, then each folder above
        while cur and cur not in seen:
            if cur in whole:
                out.add(fid)
                break
            seen.add(cur)
            cur = parent.get(cur)
    return out


def drive(v, result):
    src = v.auth.source_drive(v.src_user)
    external_items = []

    def inventory():
        files = pages(
            v,
            lambda token: src.files().list(
                q="trashed=false",
                spaces="drive",
                pageSize=1000,
                pageToken=token,
                includeItemsFromAllDrives=True,
                supportsAllDrives=True,
                fields="nextPageToken,files(id,name,mimeType,parents,shortcutDetails,starred,description,folderColorRgb,ownedByMe,owners(emailAddress),driveId,"
                       "modifiedTime,inheritedPermissionsDisabled,capabilities(canShare))",
            ),
            "files",
        )
        for file in files:
            v.seen.old_items.setdefault(file["id"], file)
        known = {
            s for kind in ("file", "folder", "shortcut") for s, _, _ in v._pairs(kind)
        }
        in_scope = []
        owned_items = []
        excluded = 0
        for file in files:
            owners = [
                p.get("emailAddress", "").rsplit("@", 1)[-1].lower()
                for p in file.get("owners", [])
            ]
            carried = file.get("ownedByMe") is False
            if file.get("driveId"):
                excluded += 1  # tenant/shared-drive check owns this scope
                continue
            # Owned by the target domain: Bitport's own copy, still readable by the
            # source user who made it (a server-side copy keeps "anyone with the
            # link"). Live, dharan: 118 such copies read as unmapped source files.
            ours = (v.settings.source_domain.lower(), (v.settings.target_domain or "").lower())
            if carried and not (
                getattr(v.settings, "migrate_external_shares", False)
                and owners
                and all(x not in ours for x in owners)
            ):
                excluded += 1
                continue
            in_scope.append(file["id"])
            if carried:
                external_items.append(file)
            if not carried:
                owned_items.append(file)
        from migration_checks import accounted_for, drive_decisions

        decided = drive_decisions(v.db, v.src_user)
        reasoned = {f for f in set(in_scope) - known if accounted_for(*decided.get(f, (None, None)))}
        # Inside a folder shared in from outside, which Bitport carried as one shortcut or one access grant: reachable
        # through that folder, never copied one by one (designzgenius, 14 Dec 2026: 52,549 of creative@'s clients' photos
        # read as unmapped). A folder that was COPIED is not this: its items have copies of their own and stay checked.
        via_share = _reachable_through_shared_folder(v, files, set(in_scope) - known - reasoned)
        reasoned |= via_share
        missing = set(in_scope) - known - reasoned
        old = {i.get("id") for i in result["notCopied"]}
        for fid in sorted(missing - old):
            result["notCopied"].append(
                {
                    "type": "file",
                    "id": fid,
                    "status": "UNMAPPED_SOURCE",
                    "error": "Live in-scope Drive item has no source-to-target migration mapping",
                }
            )
        # Operator's decision (19 Nov 2026): a Vids video or a Site is copied and mapped, and its structure and
        # sharing are checked, but Google has no API that reads its content, so it is named, never counted as compared.
        result["nativeNoReadApi"] = sorted(f.get("name", f["id"]) for f in files
                                           if f["id"] in in_scope and f["id"] not in reasoned and f.get("mimeType") in NO_READ_API)
        named = reasoned | {i.get("source") for i in result["missing"]}      # its copy is gone: nothing of it is left to read
        native_ids = [f["id"] for f in files if f["id"] in in_scope and f["id"] not in named
                      and f.get("mimeType", "").startswith("application/vnd.google-apps.")
                      and not f.get("mimeType", "").endswith((".folder", ".shortcut")) and f.get("mimeType") not in NO_READ_API]
        result["nativeSourceCount"], result["nativeSourceIds"] = len(native_ids), native_ids
        result["sourceInventory"] = {
            "inScope": len(in_scope),
            "excludedSharedOrTenantItems": excluded,
            "unmapped": len(missing),
            "notCopiedByDecision": len(reasoned),
            "reachableThroughSharedFolder": len(via_share),
        }
        # Nothing that should have a copy: what lies in a shared drive was compared above, a colleague's item is theirs, and an
        # outsider's may be opened where it is. Until lesson 296 somebody who kept nothing of their own, and had been let into
        # one colleague's folder, was "cannot verify: content but no mapping" for good.
        result["emptySource"] = not result["checked"] and not set(in_scope) - reasoned

        def structure():
            if not owned_items:
                return check(
                    "drive.structure",
                    "Exact parent folders, names and shortcut targets",
                    "EMPTY",
                )
            tgt = v.auth.target_drive(v.tgt_user)
            targets = {
                f["id"]: f
                for f in pages(
                    v,
                    lambda token: tgt.files().list(
                        q="trashed=false",
                        spaces="drive",
                        pageSize=1000,
                        pageToken=token,
                        includeItemsFromAllDrives=True,
                        supportsAllDrives=True,
                        fields="nextPageToken,files(id,name,mimeType,parents,shortcutDetails,starred,description)",
                    ),
                    "files",
                )
            }
            for file in targets.values():
                v.seen.new_items.setdefault(file["id"], file)
            source_root = v._x(
                lambda: src.files().get(fileId="root", fields="id").execute()
            )["id"]
            target_root = v._x(
                lambda: tgt.files().get(fileId="root", fields="id").execute()
            )["id"]
            mapping = {
                a: b
                for kind in ("file", "folder", "shortcut")
                for a, b, _ in v._pairs(kind)
            }
            from drive_engine import closed_file, setting_diffs
            at_top = v.at_top()
            put = dict(v.db.conn.execute("SELECT source_id, parent_target_id FROM id_mapping WHERE source_user=?", (v.src_user,)).fetchall())
            matched = 0
            named = {i.get("source") or i.get("id") for k in ("missing", "notCopied") for i in result.get(k, [])}
            called = lambda ids: {(targets.get(i) or {}).get("name") for i in ids}      # noqa: E731
            # An item the ledger decided not to copy, with a reason (a My Maps, a Site) has no target to compare;
            # it is named in the report's remainder. c09's Ward Boundary Map read "absent from target" for ever
            # and held the parity gate at 40/41 (a. -> b., 18 Nov 2026).
            checked_items = [i for i in owned_items if i["id"] in mapping or i["id"] not in reasoned]
            for item in checked_items:
                sid = item["id"]
                tid = mapping.get(sid)
                target = targets.get(tid)
                diffs = []
                if not target and sid in named:
                    continue      # the check has said that it is gone, or why it never came
                if not target:
                    diffs.append("mapped Drive item is absent from target inventory")
                else:
                    for field in ("name", "mimeType"):
                        if item.get(field) != target.get(field):
                            diffs.append("Drive " + field + " differs")
                    wanted = {
                        target_root
                        if parent == source_root
                        else mapping.get(parent) or v.db.target_for_source_id(parent)
                        for parent in item.get("parents", [])
                    } or {target_root}      # it lay in no folder at all
                    if closed_file(item):      # in its owner's closed folder there, or at the top (drive_engine._closed_folder)
                        mine = [mapping[p] for p in item.get("parents", []) if p in mapping]
                        wanted = {v.db.get_target_id(v.src_user, m, "limited_folder") or m for m in mine} or {target_root}
                    if None in wanted and sid in at_top or at_top.get(sid, "").startswith("SKIPPED"):
                        wanted = {target_root}
                    lies = set(target.get("parents", []))
                    # In no folder that its owner is shown: in none, or in one they may not open (who left a team keeps their
                    # files in its folder). Its copy is where Bitport put it: at the top, or in that folder's copy.
                    if not item.get("parents") and lies <= {target_root, put.get(sid)}:
                        wanted = lies
                    if None in wanted or wanted != lies:      # in a folder of the same name, or in none: repair_parent_folders
                        diffs.append("mapped parent folder IDs differ" if not lies or None in wanted or called(lies) == called(wanted)
                                     else "lies in another folder there")
                    shortcut = item.get("shortcutDetails", {})
                    if shortcut:
                        source_link = shortcut.get("targetId")
                        got = target.get("shortcutDetails", {}).get("targetId")
                        # Any genuine copy of the file it points to: one file shared
                        # with many users has a copy per user (see copy_lookup). Not one that
                        # stays as it was the day its owner handed the file to a colleague (295).
                        if got not in ([c["target_id"] for c in v.db.copies_of(source_link) if not c["outdated"]] or [source_link]):
                            diffs.append("shortcut target differs")
                        diffs += setting_diffs(item, target)      # a file's and a folder's: verify_sample.compare_drive_file
                if diffs:
                    result["differences"].append(
                        {
                            "source": sid,
                            "target": tid,
                            "item": item.get("name", sid),
                            "scope": "drive-structure",
                            "diffs": diffs,
                        }
                    )
                else:
                    matched += 1
            return check(
                "drive.structure",
                "Exact parent folders, names and shortcut targets",
                "DIFFERENCES"
                if matched != len(checked_items)
                else "MATCHED"
                if checked_items
                else "EMPTY",
                len(checked_items),
                matched,
            )

        add(v, result, "drive.structure", "Drive structure inventory", structure)
        import repair
        from drive_engine import SETTING_TEXT, marks
        for item, tid, due in repair.marks_due(v.db, v.src_user, files):      # their own items' were compared with the items
            try:
                there = marks(v._x(lambda: v.auth.target_drive(v.tgt_user).files().get(
                    fileId=tid, fields="mimeType,starred,folderColorRgb", supportsAllDrives=True).execute()))
            except Exception as exc:      # noqa: BLE001
                if status_of(exc) != 404:      # not open to them there: its owner's check, or the shared drive's, says so
                    raise
                continue
            lost = [f"setting not carried: {SETTING_TEXT[k]}" for k in due if k not in there]
            if lost:
                result["differences"].append({"source": item["id"], "target": tid, "item": item.get("name", item["id"]),
                                              "scope": "marks", "diffs": lost})
        return check(
            "drive.inventory",
            "Source item coverage",
            "DIFFERENCES" if missing else "MATCHED" if in_scope else "EMPTY",
            len(in_scope),
            len(in_scope) - len(missing),
            "Shared Drive contents and colleague-owned items have separate owners/scopes.",
        )

    add(v, result, "drive.inventory", "Source item coverage", inventory)
    if external_items:
        from external_sharing import inspect

        def external_permissions():
            evidence = inspect(v, result, external_items)
            statuses = {row["status"] for row in evidence["items"]}
            status = ("INCOMPLETE" if "INCOMPLETE" in statuses else
                      "DIFFERENCES" if "DIFFERENCES" in statuses else
                      "NOT_VERIFIED" if evidence["unverified"] or evidence["notChecked"] else
                      "MATCHED")
            return check("drive.externalSharing", "External original access and shortcut placement",
                         status, evidence["compared"],
                         sum(row["status"] == "MATCHED" for row in evidence["items"]),
                         "Same original ID, effective user role and capabilities, shortcut placement, and private fallback are checked independently.")

        add(v, result, "drive.externalSharing", "External file sharing inspection",
            external_permissions)
    result.setdefault("checks", []).append(
        check(
            "drive.items",
            "Mapped item content, names and metadata",
            "INCOMPLETE"
            if result["errors"]
            else "DIFFERENCES"
            if any(
                result[k] for k in ("differences", "missing", "notCopied", "duplicates")
            )
            else "EMPTY"
            if result.get("emptySource")
            else "MATCHED"
            if result["checked"]
            else "NOT_VERIFIED",
            result["checked"],
            result["identical"],
        )
    )
    sharing = result.get("sharing") or {}
    result.setdefault("checks", []).append(
        check(
            "drive.permissions",
            "File and folder share access",
            permissions_status(result),
            sharing.get("filesCompared", 0),
            sharing.get("matched", 0),
            f"{sharing.get('matched', 0)} grants matched; {sharing.get('notReproduced', 0)} deliberately skipped grants "
            f"({sharing.get('owed', 0)} of them owed until the colleague has an account) "
            f"and permissions on {result.get('not_owner', 0)} unreadable source items and "
            f"{(result.get('externalSharing') or {}).get('matched', 0)} external originals have equivalent access and verified shortcuts; "
            f"{(result.get('externalSharing') or {}).get('unverified', result.get('carriedIn', 0))} remain unverified. "
            "External originals keep their owners and collaborators; retained private copies are content fallbacks.",
        )
    )
    # Only this user's in-scope natives: a shared drive's are compared too, and counted, info@ read 74 checked of 26
    # and INCOMPLETE on every run (23 Nov 2026).
    native_checked = native_checked_count(v.evidence, result.get("nativeSourceIds"))
    result["checks"].append(check("drive.native", "Readable native content, formatting and structures",
        "EMPTY" if result.get("nativeSourceCount")==0 else "INCOMPLETE" if native_checked!=result.get("nativeSourceCount") else "DIFFERENCES" if any(e.get("nativeFeaturesMatched") is False for e in v.evidence if e.get("service")=="drive") else "MATCHED",
        result.get("nativeSourceCount",0),native_checked,
        note="Native API fields only. Embedded image bytes and unsupported Google types block this check; revision history is separate."
             + (f" Copied, content not comparable (no API reads a Vids video or a Site): {', '.join(result['nativeNoReadApi'])}."
                if result.get("nativeNoReadApi") else "")))
    if getattr(v.settings,"migrate_comments",False):
        def comments():
            from link_rewrite import opens_old
            from migration_comments import list_threads,differences,not_its_type
            compared=matched=0
            # One list call per side per file (~1 per second): ~50 minutes for 1,500 files, so say
            # where it is. Live (info@, 6 Nov 2026) it ran under the stale "Drive stray check" label
            # with no counter and read as stuck.
            lost={i.get("source") for i in result["missing"]}      # named already: a copy that is gone has no comments to read
            pairs,sampled,others=_comment_pairs(v,[p for p in v._pairs("file",sample=True) if p[0] not in lost])
            v.seen.sampled={p[0] for p in pairs[len(pairs)-sampled:]}
            unread,google,gone=[],[],[]
            from resilience import RetryBudgetExceeded
            import copy
            from concurrent.futures import ThreadPoolExecutor
            from verify_sample import _drive_file_workers, copy_lookup

            def read(sid,tid):
                """Both sides of one file's threads, on a copy of the verifier so this file's budget is its
                own, with this thread's own Drive clients. Returns the threads, "unread", or None for a Form."""
                w=copy.copy(v._inside(sid,result))
                if w is None:
                    return "unread"      # it lies in a shared drive that nobody can open: the errors say which, once
                w._file_deadline=None
                s,t=w.auth.source_drive(w.src_user),w.auth.target_drive(w.tgt_user)
                w._publish_stats(currentDocument=sid, currentMime="comment threads", currentSince=time.time())
                try:
                    # One time budget for BOTH sides of this file (VERIFY_DOC_BUDGET_SEC): a slow file is
                    # unread, not a reason to hold the user -- ecodev@'s JPEG sat at 287s of 300 (7 Nov 2026).
                    with w._doc_budget():
                        try:
                            a=list_threads(s,sid,w._x)
                        except RetryBudgetExceeded:
                            raise
                        except Exception as exc:
                            # A Form has no Drive comments; the API answers 404 for its threads. That is no
                            # comments, not an unreadable file -- confirmed by its type, never assumed.
                            if status_of(exc) == 404 and _is_form(s,sid,w._x):
                                return None
                            if status_of(exc) == 404 and _source_gone(s,sid,w._x):
                                return ("gone",None)
                            # A file whose bytes are not the type it claims: Google answers 500 for its comments every
                            # time, on either tenant, so nobody can read them -- the migration did not either. Named,
                            # not blocking (operator, 6 Dec 2026), and only when the target's are unreadable or empty.
                            if status_of(exc) == 500 and not_its_type(s,sid,w._x):
                                try:
                                    b=list_threads(t,tid,w._x)
                                except RetryBudgetExceeded:
                                    raise
                                except Exception as texc:
                                    b=None if status_of(texc) == 500 else False
                                if b is None or b==[]:
                                    return ("google",None)
                            raise
                        return a,list_threads(t,tid,w._x)
                except RetryBudgetExceeded:
                    return "unread"
                except Exception as exc:
                    # One file Google will not answer for is that file unread, not the whole user's comment check:
                    # a 5-minute HTTP 500 stopped p142/p199/p217/p240's checks at their first file (6 Dec 2026).
                    return ("error",error_detail(exc))
            # Side by side (VERIFY_DRIVE_WORKERS): at one file a time this phase was three times the whole
            # file comparison (buildingpermit@: 540 s of compare, 2,075 s in all -- 8 Nov 2026). Results come
            # back in file order; every count and difference is recorded here, on this thread.
            workers=max(1,min(len(pairs) or 1,_drive_file_workers()))
            with ThreadPoolExecutor(max_workers=workers,thread_name_prefix="verify-comments") as pool:
                # In windows, so an error or a Stop waits for at most one window of reads, not the queue.
                for base in range(0,len(pairs),COMMENT_WINDOW):
                    window=pairs[base:base+COMMENT_WINDOW]
                    v._report_progress("Drive comment threads",base,len(pairs))
                    for (sid,tid,name),got in zip(window,pool.map(lambda p: read(p[0],p[1]),[(a,b) for a,b,_ in window])):
                        if got is None:
                            continue
                        if got=="unread":
                            unread.append(sid)
                            continue
                        if got[0]=="google":
                            google.append(sid)
                            continue
                        if got[0]=="gone":
                            gone.append(sid)
                            continue
                        if got[0]=="error":
                            unread.append(sid)
                            result["errors"].append(f"Comment threads: {got[1]} ({sid})")
                            continue
                        a,b=got
                        lookup=copy_lookup(v.db,json.dumps(b).encode())
                        diffs=differences(a,b,lookup)
                        if diffs and opens_old((x.get("content") for c in b for x in (c,*c.get("replies",[]))),lookup):
                            v.seen.owed.add(sid)
                        compared+=len(a);matched+=len(a) if not diffs else 0
                        if diffs:result["differences"].append({"item":name,"source":sid,"target":tid,"scope":"drive-comments","diffs":diffs})
            v._publish_stats(currentDocument=None, currentMime=None, currentSince=None)
            note="Original author/date are retained as attribution text when replayed; native author identities/history are not reproduced."
            if google:
                note=(f"{len(google)} file(s) whose comments Google cannot read on either tenant -- their bytes are not "
                      f"the type they claim (named, not blocking): {', '.join(google[:5])}. "+note)
            if gone:
                note=(f"{len(gone)} file(s) deleted on the source after the copy (the target keeps its copy; deletions "
                      f"are held): their comments were not compared: {', '.join(gone[:5])}. "+note)
            if others:
                note=(f"Read every file the ledger records comments for, and {sampled} of the {others} files it records none "
                      "for (an even sample). "+note)
            if unread:
                # Never a pass: a file whose threads were not read in time is named, not skipped silently.
                return check("drive.comments","Comment thread text, replies, anchors and resolution","INCOMPLETE",compared,matched,
                    note=f"{len(unread)} file(s) had comment threads not read (time budget or a refused read; first: {', '.join(unread[:3])}). "+note)
            return check("drive.comments","Comment thread text, replies, anchors and resolution",
                "DIFFERENCES" if any(i.get("scope")=="drive-comments" for i in result["differences"]) else "MATCHED" if compared else "EMPTY",compared,matched,
                note=note)
        add(v,result,"drive.comments","Comment threads",comments)
    else:
        result["checks"].append(check("drive.comments","Comment threads","NOT_SELECTED",required=False))
    result["checks"].append(
        check(
            "drive.revisions",
            "Revision history",
            "NOT_VERIFIED",
            note="Revision history is not copied by the migration methods in use.",
            required=False,
        )
    )


def _calendar_key(v, rule, cid="primary"):
    from calendar_engine import googles_own

    scope = rule.get("scope") or {}
    kind, value = scope.get("type"), scope.get("value", "")
    if googles_own(rule, v.src_user):
        return None
    if kind in ("user", "group"):
        original = value
        value = v._translate(value)
        if (
            original.rsplit("@", 1)[-1].lower() == v.settings.source_domain.lower()
            and value == original.lower()
        ):
            row = v.db.get_audit(v.src_user, f"{cid}:{original}", "calendar_acl")
            if row and row["status"] == "SKIPPED_UNMAPPED_IDENTITY":      # no account to give it to: said by the run
                return None
            raise RuntimeError(
                "Calendar grantee has no destination identity mapping: " + original
            )
    elif kind == "domain" and value.lower() == v.settings.source_domain.lower():
        value = v.settings.target_domain.lower()
    if value.lower() == v.tgt_user.lower():      # its own person, under another address
        return None
    return kind, value.lower(), rule.get("role")


def _off_there_too(v, tgt, event, cid, destination, live) -> bool:
    """A cancelled day with no record of its own: nothing had to be cancelled in the new calendar, for its series was
    cancelled as a whole, or has no such day there. Each was named as not migrated, for good (lesson 265)."""
    series, day = event.get("recurringEventId"), event.get("originalStartTime") or {}
    if series not in live:
        return True
    copy = v.db.get_target_id(v.src_user, f"{cid}::{series}", "event")
    if not copy:
        return False
    at = {"originalStart": day["dateTime"]} if day.get("dateTime") else {}      # an all-day series has only dates to go by
    try:
        on = pages(v, lambda token: tgt.events().instances(calendarId=destination, eventId=copy, pageToken=token, **at), "items")
    except Exception as exc:      # noqa: BLE001
        if status_of(exc) != 404:
            raise
        return True      # the whole series is gone there: said by the events' own comparison
    return not any((d.get("originalStartTime") or {}).get("date") == day.get("date") for d in on if d.get("status") != "cancelled")


def calendar(v, result):
    from calendar_engine import googles_own, list_settings, own_calendar, whom

    src, tgt = v.auth.source_calendar(v.src_user), v.auth.target_calendar(v.tgt_user)
    calendars = pages(
        v,
        lambda token: src.calendarList().list(
            maxResults=250, showHidden=True, pageToken=token
        ),
        "items",
    )
    target_entries = {
        c["id"]: c
        for c in pages(
            v,
            lambda token: tgt.calendarList().list(
                maxResults=250, showHidden=True, pageToken=token
            ),
            "items",
        )
    }
    target_primary = next(
        (c for c in target_entries.values() if c.get("primary")), None
    )
    if not any(c.get("primary") for c in calendars):
        calendars.insert(
            0, v._x(lambda: src.calendarList().get(calendarId="primary").execute())
        )
        calendars[0]["primary"] = True
    mapping = {s: t for s, t, _ in v._pairs("calendar")}
    acl_selected = bool(
        getattr(v.settings, "migrate_calendar_acls", False)
        or v.db.conn.execute(
            "SELECT 1 FROM audit_log WHERE source_user=? AND item_type='calendar_acl' LIMIT 1",
            (v.src_user,),
        ).fetchone()
    )
    events_known = {s for s, _, _ in v._pairs("event")}
    stats = {
        "events": 0,
        "calendars": 0,
        "followed": 0,
        "grants": 0,
        "matchedGrants": 0,
        "settingsMatched": 0,
        "subscriptionsMatched": 0,
    }
    result["checks"] = result.get("checks", [])
    for entry in calendars:
        cid = "primary" if entry.get("primary") else entry["id"]
        if entry.get("accessRole") == "owner" and cid != "primary" and not (
            getattr(v.settings, "migrate_secondary_calendars", False) or cid in mapping
        ):
            result["checks"].append(
                check(
                    "calendar.secondary." + cid,
                    entry.get("summary", cid),
                    "NOT_SELECTED",
                    note="Secondary calendar migration was not selected.",
                    required=False,
                )
            )
            continue
        # One that several people manage came over once, with its owner: the others follow it.
        if not entry.get("primary") and not own_calendar(v.db, v.src_user, entry):
            v.seen.looks[cid] = list_settings(entry)[0]
            stats["followed"] += 1
            destination = mapping.get(cid) or v._translate(cid)
            found = target_entries.get(destination)
            diffs = []
            if not found:
                diffs.append("followed/shared calendar is not subscribed on target")
            elif list_settings(entry)[0] != list_settings(found)[0]:
                diffs.append("followed calendar display/reminder settings differ")
            if not diffs:
                stats["subscriptionsMatched"] += 1
            if diffs:
                result["differences"].append(
                    {
                        "item": entry.get("summary", cid),
                        "source": cid,
                        "target": destination,
                        "scope": "subscription",
                        "diffs": diffs,
                    }
                )
            continue
        stats["calendars"] += 1
        v.seen.looks[cid] = [list_settings(entry)[0], *(entry.get(f) for f in ("summary", "description", "timeZone"))]
        destination = "primary" if cid == "primary" else mapping.get(cid)
        if not destination:
            result["notCopied"].append(
                {
                    "type": "calendar",
                    "id": cid,
                    "status": "UNMAPPED_SOURCE",
                    "error": "Owned source calendar has no target mapping",
                }
            )
            continue
        found = (
            target_primary
            if destination == "primary"
            else target_entries.get(destination)
        )
        if not found:
            result["missing"].append(
                {
                    "source": cid,
                    "target": destination,
                    "name": entry.get("summary"),
                    "why": "Target calendar/list entry is missing",
                }
            )
            continue
        if list_settings(entry)[0] != list_settings(found)[0]:
            result["differences"].append(
                {
                    "item": entry.get("summary", cid),
                    "source": cid,
                    "target": destination,
                    "scope": "calendar-settings",
                    "diffs": ["calendar display/reminder settings differ"],
                }
            )
        if cid != "primary":
            for field in ("summary", "description", "timeZone"):
                if (entry.get(field) or "") != (found.get(field) or ""):
                    result["differences"].append(
                        {
                            "item": entry.get("summary", cid),
                            "source": cid,
                            "target": destination,
                            "scope": "calendar-settings",
                            "diffs": [f"calendar {field} differs"],
                        }
                    )
        if not any(
            i.get("scope") == "calendar-settings" and i.get("source") == cid
            for i in result["differences"]
        ):
            stats["settingsMatched"] += 1
        events = pages(
            v,
            lambda token: src.events().list(
                calendarId=cid,
                maxResults=2500,
                singleEvents=False,
                showDeleted=False,
                pageToken=token,
            ),
            "items",
        )
        stats["events"] += len(events)
        existing = {i.get("id") for i in result["notCopied"]}
        live = {e["id"] for e in events if e.get("status") != "cancelled"}
        for event in events:
            key = cid + "::" + event["id"]
            if key not in events_known and key not in existing and not (
                    event.get("status") == "cancelled" and _off_there_too(v, tgt, event, cid, destination, live)):
                result["notCopied"].append(
                    {
                        "type": "event",
                        "id": key,
                        "status": "UNMAPPED_SOURCE",
                        "error": "Live source calendar event has no migration mapping",
                    }
                )
        if acl_selected:

            def acl_check(cid=cid, destination=destination):
                source_rules = pages(
                    v,
                    lambda token: src.acl().list(calendarId=cid, pageToken=token),
                    "items",
                )
                target_rules = pages(
                    v,
                    lambda token: tgt.acl().list(
                        calendarId=destination, pageToken=token
                    ),
                    "items",
                )
                v.seen.looks[cid].append(sorted(json.dumps([*whom(r), r.get("role")]) for r in source_rules))
                want = {key for r in source_rules if (key := _calendar_key(v, r, cid))}
                # Target principals must not be translated a second time.
                have = {
                    (*whom(r), r.get("role"))
                    for r in target_rules
                    if not googles_own(r, v.tgt_user)
                }
                have -= {e for e in have - want if v.old_account_gone(e[1])}
                stats["grants"] += len(want)
                stats["matchedGrants"] += len(want & have)
                for missing in sorted(want - have):
                    result["differences"].append(
                        {
                            "item": cid,
                            "source": cid,
                            "target": destination,
                            "scope": "calendar-acl",
                            "diffs": [
                                "calendar grant missing on target: "
                                + json.dumps(missing)
                            ],
                        }
                    )
                for extra in sorted(have - want):
                    result["differences"].append(
                        {
                            "item": cid,
                            "source": cid,
                            "target": destination,
                            "scope": "calendar-acl",
                            "diffs": [
                                "extra calendar grant on target: " + json.dumps(extra)
                            ],
                        }
                    )
                return check(
                    "calendar.acl." + cid,
                    "Calendar share access: " + entry.get("summary", cid),
                    "DIFFERENCES" if want != have else "MATCHED" if want else "EMPTY",
                    len(want),
                    len(want & have),
                )

            add(v, result, "calendar.acl." + cid, "Calendar share access", acl_check)
    result["sourceInventory"] = stats
    result["emptySource"] = stats["calendars"] > 0 and stats["events"] == 0
    result["checks"].append(
        check(
            "calendar.inventory",
            "All selected owned-calendar event IDs",
            "DIFFERENCES"
            if result["notCopied"]
            else "EMPTY"
            if result["emptySource"]
            else "MATCHED",
            stats["events"],
            max(
                0,
                stats["events"]
                - sum(i.get("type") == "event" for i in result["notCopied"]),
            ),
        )
    )
    result["checks"].append(
        check(
            "calendar.settings",
            "Calendar metadata and display/reminder settings",
            "DIFFERENCES"
            if any(i.get("scope") == "calendar-settings" for i in result["differences"])
            else "MATCHED",
            stats["calendars"],
            stats["settingsMatched"],
        )
    )
    result["checks"].append(
        check(
            "calendar.subscriptions",
            "Followed and shared calendars",
            "DIFFERENCES"
            if any(i.get("scope") == "subscription" for i in result["differences"])
            else "MATCHED"
            if stats["followed"]
            else "EMPTY",
            stats["followed"],
            stats["subscriptionsMatched"],
        )
    )
    if not acl_selected:
        result["checks"].append(
            check(
                "calendar.acl",
                "Calendar share access",
                "NOT_SELECTED",
                note="Calendar ACL migration was disabled; sharing equality has not been established.",
                required=False,
            )
        )


def _settings_view(read, address=lambda a: a) -> dict:
    """What Bitport carries of one mailbox's settings (gmail_engine._migrate_settings), read for comparison.
    `read(name)` returns the API response for one settings call; a call the client cannot make reads as None.
    `address`: an old address as the new Workspace has it."""
    from gmail_engine import label_shown
    out = {}
    labels = {l["id"]: l for l in (read("labels") or {}).get("labels", [])}
    out["labels"] = {l["name"]: [l.get("color"), label_shown(l)] for l in labels.values() if l.get("type") == "user"}
    send_as = (read("sendAs") or {}).get("sendAs", [])
    primary = next((e for e in send_as if e.get("isPrimary")), {})
    out["signature"] = " ".join((primary.get("signature") or "").split())
    out["sender name"] = primary.get("displayName") or ""
    does = lambda action: {k: address(v.lower()) if k == "forward" else sorted(labels.get(i, {}).get("name", i) for i in v)      # noqa: E731
                           for k, v in action.items() if v}
    out["filters"] = sorted(json.dumps([f.get("criteria") or {}, does(f["action"])], sort_keys=True)
                            for f in (read("filters") or {}).get("filter", []) if any((f.get("action") or {}).values()))
    out["forwarding addresses"] = sorted(address((a.get("forwardingEmail") or "").lower())
                                         for a in (read("forwardingAddresses") or {}).get("forwardingAddresses", []))
    auto = read("autoForwarding") or {}
    out["automatic forwarding"] = address((auto.get("emailAddress") or "").lower()) if auto.get("enabled") else ""
    vac = read("vacation") or {}
    out["vacation responder"] = [True, vac.get("responseSubject") or ""] if vac.get("enableAutoReply") else [False]
    out["display language"] = (read("language") or {}).get("displayLanguage") or ""
    out["IMAP"] = bool((read("imap") or {}).get("enabled"))
    out["POP"] = (read("pop") or {}).get("accessWindow") or ""
    out["delegates"] = len((read("delegates") or {}).get("delegates", []))
    return out


def gmail_settings_check(read_source, read_target, unread=None, address=lambda a: a):
    """The mailbox settings Bitport carries, compared (lesson 38: no check; a client found a blank signature first).
    Informational (required=False): a setting can differ by the user's own later change, never a verdict change."""
    try:
        src, tgt = _settings_view(read_source, address), _settings_view(read_target)
    except Exception as exc:      # noqa: BLE001 - an unreadable setting is a check not made
        return check("gmail.settings", "Filters, signature, forwarding and mailbox settings", "INCOMPLETE",
                     note=error_detail(exc), required=False)
    skip = {k for n in (unread or ()) for k in _SETTING_OF.get(n, (n,))}
    keys = [k for k in src if k not in skip]
    off = sorted(name for name, look in src["labels"].items() if tgt["labels"].get(name) != look)      # others there are the person's own
    differ = [f"labels ({', '.join(off[:5])}{' and others' if off[5:] else ''})" if k == "labels" else k
              for k in keys if (off if k == "labels" else src[k] != tgt[k])]
    notes = (["differs: " + ", ".join(differ)] if differ else []) + (["not read: " + ", ".join(sorted(skip))] if skip else [])
    if "signature" in keys and not src["signature"]:
        # Gmail's API returns only the signature set as an address's default; a named signature with the
        # defaults on "No signature" is invisible to it, and so was never carried (designzgenius, lesson 92).
        notes.append("no default signature on the source: a named signature (Gmail settings page) is invisible "
                     "to the API and was not carried; ask the person")
    status = "DIFFERENCES" if differ else ("INCOMPLETE" if not keys else "MATCHED")
    return check("gmail.settings", "Filters, signature, forwarding and mailbox settings", status,
                 checked=len(keys), matched=len(keys) - len(differ), note="; ".join(notes) or None, required=False)


_SETTING_OF = {"labels": ("labels", "filters"), "sendAs": ("signature", "sender name"), "forwardingAddresses": ("forwarding addresses",),
               "autoForwarding": ("automatic forwarding",), "vacation": ("vacation responder",), "language": ("display language",),
               "imap": ("IMAP",), "pop": ("POP",)}


def finish(result, service):
    result["scopeVersion"] = VERSION
    result.setdefault("checks", [])
    if service == "gmail" and result.get("settingsCheck"):
        result["checks"].append(result.pop("settingsCheck"))
    elif service == "gmail":
        result["checks"].append(
            check(
                "gmail.settings",
                "Filters, delegates, forwarding and mailbox settings",
                "NOT_VERIFIED",
                note="Email equality does not establish mailbox-setting equality.",
                required=False,
            )
        )
    if service not in ("drive", "calendar"):
        result["checks"].append(
            check(
                service + ".items",
                "Mapped items and implemented content fields",
                "INCOMPLETE"
                if result["errors"]
                else "DIFFERENCES"
                if any(
                    result[k]
                    for k in ("differences", "missing", "notCopied", "duplicates")
                )
                else "EMPTY"
                if result.get("emptySource")
                else "MATCHED"
                if result["checked"]
                else "NOT_VERIFIED",
                result["checked"],
                result["identical"],
            )
        )
    if result.get("sampled"):
        result["checks"].append(
            check(
                service + ".sample",
                "Full item coverage",
                "NOT_VERIFIED",
                note="Only a sample of mapped items was compared.",
            )
        )
    required = [c for c in result["checks"] if c.get("required", True)]
    result["coverageComplete"] = bool(required) and all(
        c["status"] in ("MATCHED", "EMPTY", "DIFFERENCES") for c in required
    )
    return result


def directory(v):
    import user_profiles

    result = v._blank()
    source = v._x(
        lambda: (
            v.auth.directory("source")
            .users()
            .get(userKey=v.src_user, projection="full", viewType="admin_view")
            .execute()
        )
    )
    target = v._x(
        lambda: (
            v.auth.directory("target")
            .users()
            .get(userKey=v.tgt_user, projection="full", viewType="admin_view")
            .execute()
        )
    )
    identities = {r["source_email"]: r["target_email"] for r in v.db.all_identities()}
    fields = user_profiles.differences(
        user_profiles.profile_body(source, v.tgt_user, identities), target
    )
    theirs = [f for f in user_profiles.changed_there(v.db, v.src_user, target) if f in fields]
    fields = [f for f in fields if f not in theirs]
    if theirs:
        result["notes"].append("Changed in the new Workspace since it was migrated, so left as it is: " + ", ".join(theirs))
    result.update(checked=1, identical=int(not fields))
    if fields:
        result["differences"].append(
            {
                "source": v.src_user,
                "target": v.tgt_user,
                "diffs": ["Directory profile field differs: " + f for f in fields],
            }
        )
    result["notes"].append(
        "Profile allow-list only; photos, aliases, custom schema and security settings are separate scopes."
    )
    return result


def chat(v):
    from link_rewrite import rewrite_text
    from verify_sample import copy_lookup

    result = v._blank()
    src, tgt = v.auth.source_chat(v.src_user), v.auth.target_chat(v.tgt_user)
    spaces = pages(
        v, lambda token: src.spaces().list(pageSize=100, pageToken=token), "spaces"
    )
    known_spaces = {s for s, _, _ in v._pairs("chat_space")}
    known_messages = {s for s, _, _ in v._pairs("chat_message")}
    for space in spaces:
        sid = space["name"]
        if sid not in known_spaces:
            result["notCopied"].append(
                {
                    "type": "chat_space",
                    "id": sid,
                    "error": "Source Chat space has no migration mapping",
                }
            )
            continue
        messages = pages(
            v,
            lambda token: (
                src.spaces().messages().list(parent=sid, pageSize=1000, pageToken=token)
            ),
            "messages",
        )
        for message in messages:
            if message["name"] not in known_messages:
                result["notCopied"].append(
                    {
                        "type": "chat_message",
                        "id": message["name"],
                        "error": "Source Chat message has no migration mapping",
                    }
                )
    for sid, tid, _ in v._pairs("chat_message", sample=True):
        source = v._x(lambda: src.spaces().messages().get(name=sid).execute())
        target = v._x(lambda: tgt.spaces().messages().get(name=tid).execute())
        got = target.get("text", "")
        want = rewrite_text(source.get("text", ""), copy_lookup(v.db, got.encode()))[0]
        result["checked"] += 1
        # chat_engine posts a bot's, or an unmapped sender's, words as the user with
        # this exact attribution: Chat lets nobody post as them. Same text, but not
        # the same sender -- named for what it is, never counted identical.
        attributed = f"[originally from {(source.get('sender') or {}).get('name', 'unknown')}] {want}"
        if want != got:
            result["differences"].append(
                {"source": sid, "target": tid, "diffs": [
                    "posted by the user with an attribution: the sender (a bot or an account "
                    "not on the target) cannot post there" if got == attributed else "Chat text differs"]}
            )
        else:
            result["identical"] += 1
    if not spaces:
        result["emptySource"] = True
    from chat_coverage import add_checks
    add_checks(v, result, src, tgt, spaces)
    return result
