"""Check new-user access to the same external original and its target shortcut."""
from __future__ import annotations


def inspect(verifier, result, items):
    from external_access import inspect_one
    from verification_reads import error_detail
    selected = {sid: (tid, name) for kind in ("file", "folder")
                for sid, tid, name in verifier._pairs(kind, sample=True)}
    evidence = {"strategy": "original_with_private_fallback", "inScope": len(items),
                "attempted": 0, "compared": 0, "matched": 0,
                "unverified": 0, "ownerActions": 0, "items": []}
    sharing = result.setdefault("sharing", {"filesCompared": 0, "matched": 0,
                                            "notReproduced": 0})
    recognized = set()
    reached = _reached_by_access(verifier, items)
    for item in items:
        sid = item["id"]
        if sid not in selected:
            top = reached["top"](sid)
            if top:                      # granted, or opened by link: checked where it is, not as a copy
                evidence["attempted"] += 1
                ok, why = reached["check"](top)
                row = {"source": sid, "target": top, "name": item.get("name", sid), "how": reached["status"][top],
                       "status": "MATCHED" if ok else "DIFFERENCES"}
                if ok:
                    evidence["compared"] += 1
                    evidence["matched"] += 1
                else:
                    evidence["unverified"] += 1
                    result["differences"].append({"source": sid, "target": top, "item": row["name"],
                                                  "scope": "external-original-access", "diffs": [why]})
                evidence["items"].append(row)
            continue
        tid, name = selected[sid]
        evidence["attempted"] += 1
        row = {"source": sid, "target": tid, "name": name, "status": "NOT_VERIFIED"}
        try:
            row.update(inspect_one(verifier.auth, verifier.db, verifier.settings,
                verifier.src_user, verifier.tgt_user, sid, tid, verifier._x))
            if row["shortcutState"] == "MATCHED":
                recognized.add(row["shortcutId"])
            if row.get("targetRole"):
                evidence["compared"] += 1
            if row["originalAccessVerified"] and row["fallbackState"] == "PRIVATE_COPY_RETAINED":
                row["status"] = "MATCHED"
                evidence["matched"] += 1
            elif row["accessState"] == "OWNER_ACTION_REQUIRED":
                from copy_resolution import record
                row["copyResolution"] = record(verifier, result, sid, tid)
                evidence["ownerActions"] += 1
                result["notCopied"].append({"type": "external_access", "id": sid,
                    "target": tid, "copyResolution": row["copyResolution"],
                    "status": "OWNER_ACTION_REQUIRED", "targetUser": verifier.tgt_user,
                    "owners": row["owners"], "requiredRole": row["sourceRole"],
                    "requiredAdditionalRoles": row["sourceAdditionalRoles"],
                    "requiredAccessExpires": row["sourceAccessExpires"],
                    "error": row["action"]})
            elif row["accessState"] == "MATCHED":
                row["status"] = "DIFFERENCES"
                diffs = []
                if row["shortcutState"] != "MATCHED":
                    diffs.append("external original shortcut missing or placement differs")
                if row["fallbackState"] != "PRIVATE_COPY_RETAINED":
                    diffs.append("external fallback has unreviewed sharing")
                result["differences"].append({"source": sid, "target": tid, "item": name,
                    "scope": "external-original-access", "diffs": diffs})
        except Exception as exc:
            row.update(status="INCOMPLETE", reason=error_detail(exc))
            from copy_resolution import record
            row["copyResolution"] = record(verifier, result, sid, tid)
            result["errors"].append(f"sharing of {sid}: original access inspection failed: {row['reason']}")
        if row["status"] != "MATCHED":
            evidence["unverified"] += 1
        evidence["items"].append(row)
    # Exclude only independently validated reference IDs, never name/checksum matches.
    for category in ("extras", "duplicates"):
        result[category] = [r for r in result.get(category, []) if r.get("target") not in recognized]
    evidence["notChecked"] = evidence["inScope"] - evidence["attempted"]
    result["externalSharing"] = evidence
    sharing["external"] = evidence
    return evidence


def _reached_by_access(verifier, items):
    """Outsiders' files the new account reaches without a copy: outsider_access GRANTED (the old account added it,
    same role) or LINK_ACCESS (it opens by link, through the shortcut Bitport made). They have no mapped copy, so the
    copy check above never attempted them and every such person read INCOMPLETE (infinexcreation.com, 26 Dec 2026,
    lesson 122). Each top-level item is checked once, as the new account; what is inside it goes with it."""
    import json
    from verification_reads import error_detail, status_of
    status, detail = {}, {}
    for item_id, st, msg in verifier.db.conn.execute(
            "SELECT item_id, status, error_message FROM audit_log WHERE source_user=? AND item_type='outsider_access' "
            "AND status IN ('GRANTED','LINK_ACCESS')", (verifier.src_user,)):
        status[item_id] = st
        try:
            detail[item_id] = json.loads(msg or "{}")
        except (TypeError, ValueError):
            detail[item_id] = {}
    parents = {i["id"]: i.get("parents") or [] for i in items}

    def top(sid):
        cur, seen = sid, set()
        while cur and cur not in seen:
            if cur in status:
                return cur
            seen.add(cur)
            cur = next((p for p in parents.get(cur, []) if p in parents or p in status), None)
        return None

    done = {}

    def check(t):
        if t in done:
            return done[t]
        tgt = verifier.auth.target_drive(verifier.tgt_user)
        try:
            meta = verifier._x(lambda: tgt.files().get(fileId=t, supportsAllDrives=True,
                                                         fields="id,trashed,capabilities(canEdit,canComment)").execute())
            caps, role = meta.get("capabilities") or {}, detail[t].get("role")
            if meta.get("trashed"):
                out = (False, "the outsider's original is in the trash")
            elif status[t] == "GRANTED" and role in ("writer", "fileOrganizer", "organizer") and not caps.get("canEdit"):
                out = (False, f"the new account cannot edit the outsider's original (the old one was {role})")
            elif status[t] == "GRANTED" and role == "commenter" and not caps.get("canComment"):
                out = (False, "the new account cannot comment on the outsider's original (the old one could)")
            elif status[t] == "LINK_ACCESS":
                sc = detail[t].get("shortcut")
                shortcut = verifier._x(lambda: tgt.files().get(fileId=sc, supportsAllDrives=True,
                                                               fields="trashed,shortcutDetails(targetId)").execute()) if sc else {}
                good = shortcut and not shortcut.get("trashed") and (shortcut.get("shortcutDetails") or {}).get("targetId") == t
                out = (True, "") if good else (False, "the shortcut to the outsider's original is missing or moved")
            else:
                out = (True, "")
        except Exception as exc:      # noqa: BLE001 - a refusal is the finding: the new account cannot open it
            out = (False, ("the new account can no longer open the outsider's original" if status_of(exc) in (403, 404)
                           else "could not check the outsider's original: " + error_detail(exc)))
        done[t] = out
        return out
    return {"top": top, "check": check, "status": status}
