"""Source-backed Directory profiles. Reads source; writes mapped target metadata only.

Account controls, passwords, aliases, OUs, custom schemas and photos are separate
migration concerns, explicitly reported rather than labelled profile-identical.
"""

from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import io
import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone

from verification_reads import no_service, status_of

# Seconds between read-backs of an updated profile (Directory shows writes late).
CREATION_PAUSES = (5, 10, 20, 40, 60)


def _creation_pending(exc) -> bool:
    return getattr(getattr(exc, "resp", None), "status", None) == 412 and \
        "creation is not complete" in str(exc).lower()


READBACK_PAUSES = (2, 4, 8, 16, 30, 30)
_sleep = time.sleep

# Never expand this to a complete User payload: it contains security controls.
COLLECTIONS = {
    "addresses": "type customType streetAddress extendedAddress poBox locality region postalCode country countryCode formatted primary",
    "organizations": "name title primary type customType department symbol costCenter location description domain fullTimeEquivalent",
    "phones": "value type customType primary",
    "externalIds": "value type customType",
    "relations": "value type customType",
    "languages": "languageCode customLanguage preference",
    "locations": "type customType area buildingId deskCode floorName floorSection",
    "websites": "value type customType primary",
    "keywords": "value type customType",
    "ims": "im protocol customProtocol type customType primary",
}
OBJECTS = {"gender": "type addressMeAs customGender", "notes": "value contentType"}
NAME_FIELDS = ("givenName", "familyName", "displayName")
PROFILE_FIELDS = (
    "name",
    *COLLECTIONS,
    *OBJECTS,
    "emails",
    "includeInGlobalAddressList",
)
SEPARATE_FIELDS = (
    "aliases",
    "nonEditableAliases",
    "orgUnitPath",
    "customSchemas",
    "thumbnailPhotoUrl",
)
READ_FIELDS = ",".join(
    ("id", "primaryEmail", "etag", *PROFILE_FIELDS, *SEPARATE_FIELDS)
)
log = logging.getLogger(__name__)


def _now():
    return datetime.now(timezone.utc).isoformat()


def _address(value):
    return str(value or "").strip().lower()


def validate_pairs(pairs, settings):
    pairs = [(_address(s), _address(t)) for s, t in pairs]
    if len({s for s, _ in pairs}) != len(pairs) or len({t for _, t in pairs}) != len(
        pairs
    ):
        raise ValueError("Profile sync requires unambiguous one-to-one user mappings")
    for source, target in pairs:
        if (
            source.count("@") != 1
            or target.count("@") != 1
            or source.rsplit("@", 1)[1] != _address(settings.source_domain)
            or target.rsplit("@", 1)[1] != _address(settings.target_domain)
            or source == target
        ):
            raise ValueError(
                "Profile mapping is outside the configured source/target pair"
            )
    return pairs


def profile_body(user, target_email, mapping):
    """Preserve spelling/case/Unicode exactly; translate only recorded email identities."""
    name = user.get("name") or {}
    if not isinstance(name, dict) or any(
        k not in name for k in ("givenName", "familyName")
    ):
        raise ValueError(
            "Source Directory name is unavailable; refusing to invent a name"
        )
    out = {"name": {k: name.get(k, "") for k in NAME_FIELDS}}
    if any(not isinstance(v, str) for v in out["name"].values()):
        raise ValueError("Source name fields must be strings")
    for field, allowed in COLLECTIONS.items():
        out[field] = [
            {k: copy.deepcopy(v) for k, v in item.items() if k in allowed.split()}
            for item in user.get(field, []) or []
        ]
    for field, allowed in OBJECTS.items():
        out[field] = {
            k: copy.deepcopy(v)
            for k, v in (user.get(field) or {}).items()
            if k in allowed.split()
        }
    # Notes with no text (a contentType alone) is no note: Google refuses to create an
    # account carrying one -- live, audit@ on s.: "Required parameter: [resource.about.Value]".
    if not out["notes"].get("value"):
        out["notes"] = {}
    for relation in out["relations"]:
        if "value" in relation:
            relation["value"] = mapping.get(
                _address(relation["value"]), relation["value"]
            )
    out["emails"] = []
    # Directory repeats tenant-managed aliases in emails. Alias resources and
    # non-editable Google test aliases are separate from editable profile mail.
    # Replaying these as contact addresses cannot recreate their tenant identity.
    aliases = {_address(a) for field in ("aliases", "nonEditableAliases")
               for a in user.get(field, []) or []}
    for email in user.get("emails", []) or []:
        if (_address(email.get("address")) in aliases and not email.get("primary")
                and _address(email.get("address")) != _address(user.get("primaryEmail"))):
            continue
        row = {
            k: copy.deepcopy(v)
            for k, v in email.items()
            if k in ("address", "type", "customType", "primary")
        }
        if row.get("primary") or _address(row.get("address")) == _address(
            user.get("primaryEmail")
        ):
            row["address"] = target_email
            row["primary"] = True
        else:
            row["address"] = mapping.get(
                _address(row.get("address")), row.get("address")
            )
        out["emails"].append(row)
    if not any(e.get("primary") for e in out["emails"]):
        out["emails"].append({"address": target_email, "primary": True})
    out["includeInGlobalAddressList"] = user.get("includeInGlobalAddressList", True)
    return out


def _canonical(value):
    if isinstance(value, list):
        return sorted(
            (_canonical(x) for x in value), key=lambda x: json.dumps(x, sort_keys=True)
        )
    if isinstance(value, dict):
        return {
            k: _canonical(v)
            for k, v in sorted(value.items())
            if v not in (None, "", [], {})
        }
    return value


def differences(expected, actual):
    # Project target through the same allow-list, without remapping its addresses.
    current = profile_body(actual, actual["primaryEmail"], {})
    return [
        k for k in PROFILE_FIELDS if _canonical(expected[k]) != _canonical(current[k])
    ]


def _marks(user):
    """What a profile says, field by field, as short marks: enough to see later that somebody changed it."""
    held = profile_body(user, user["primaryEmail"], {})
    return {k: hashlib.sha256(json.dumps(_canonical(held[k]), sort_keys=True).encode()).hexdigest()[:16] for k in PROFILE_FIELDS}


def _carried(db, source):
    try:
        row = db.conn.execute("SELECT payload FROM directory_profile_checks WHERE source_user=?", (source,)).fetchone()
    except sqlite3.OperationalError:      # no profile was compared in this ledger yet
        return {}
    return (json.loads(row[0]).get("carried") if row else None) or {}


def changed_there(db, source, user):
    """The fields of the new account (`user`) that no longer say what they said when Bitport last carried or compared
    them: somebody changed them in the new Workspace, and there they stay (lesson 225)."""
    was = _carried(db, source)
    now = _marks(user) if was else {}
    return [k for k in PROFILE_FIELDS if k in was and was[k] != now[k]]


def read_users(directory, domain):
    users, token = {}, None
    while True:
        response = (
            directory.users()
            .list(
                domain=domain,
                projection="full",
                viewType="admin_view",
                maxResults=500,
                pageToken=token,
                fields=f"nextPageToken,users({READ_FIELDS})",
            )
            .execute(num_retries=3)
        )
        for user in response.get("users", []):
            email = _address(user.get("primaryEmail"))
            if email in users:
                raise ValueError("Directory returned duplicate primary identities")
            users[email] = user
        token = response.get("nextPageToken")
        if not token:
            return users


def _save(db, source, target, result):
    result["checkedAt"] = _now()
    result.setdefault("carried", _carried(db, source))
    with db.write() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS directory_profile_checks (
            source_user TEXT PRIMARY KEY,target_user TEXT NOT NULL,checked_at TEXT NOT NULL,
            status TEXT NOT NULL,payload TEXT NOT NULL)""")
        c.execute(
            "INSERT OR REPLACE INTO directory_profile_checks VALUES(?,?,?,?,?)",
            (
                source,
                target,
                _now(),
                result["status"],
                json.dumps(result, ensure_ascii=False),
            ),
        )


def latest(db):
    if not db.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='directory_profile_checks'"
    ).fetchone():
        return []
    return [
        json.loads(r[0])
        for r in db.conn.execute(
            "SELECT payload FROM directory_profile_checks ORDER BY source_user"
        )
    ]


def _no_second_account(settings, directory, target) -> None:
    """Refuses while their account in the new Workspace still has the address from before a domain switch."""
    import provision
    from domain_guard import former_address, require_not_source

    require_not_source(settings.target_domain, settings.source_domain)
    before = former_address(target, getattr(settings, "account_id", None))
    if before and provision.user_exists(directory, before):
        raise ValueError(f"Their account there is still {before}: give it the address {target}. "
                         "No second account was made")


def _create(writer, target, wanted) -> list:
    import provision

    made = provision.ensure_users(writer, [target], profiles={target: wanted}, require_profiles=True)
    if made["failed"]:
        raise RuntimeError(made["failed"][0][1])
    return made["created"]


def _own_names(auth, source) -> list[dict]:
    """What a person's own account calls them, for their new one, the best first. Google wants a first and a last name of at
    most 60 characters, and no page of its says whether a lone "." is a last name."""
    import user_signin
    from provision import _split_name

    try:
        about = auth.source_drive(source).about().get(fields="user(displayName)").execute(num_retries=3)
        name = (about.get("user") or {}).get("displayName")
    except Exception as exc:      # noqa: BLE001 - no Drive there: who works there is listed by name, or their address gives one (lesson 316)
        if not no_service(exc):
            raise
        name = user_signin.colleagues(auth.settings, auth).get(source)
    words = (name or "").split()
    names = ([(" ".join(words[:-1]), words[-1])] if len(words) > 1 else
             [(words[0], "."), (words[0], "User")] if words and "@" not in words[0] else [_split_name(source)])
    return [{"givenName": given[:60], "familyName": family[:60]} for given, family in names]


def _accounts_alone(auth, db, settings, pairs, out, apply, create_missing, progress) -> dict:
    """Without an administrator of the old Workspace there is no directory to carry a profile from. Who has no account in the
    new one yet gets it, under the name their own sign-in says; an account that is there stays as it is. Until 1 Jan 2027
    this route asked for that administrator here, so nobody got an account and nothing of theirs was migrated (lesson 271)."""
    writer, there, unread = None, {}, None
    try:
        directory = auth.directory("target")
        there = read_users(directory, settings.target_domain)
    except Exception as exc:      # noqa: BLE001 - said for each of them below
        unread = exc
    for source, target in pairs:
        have = there.get(target)
        row = {"source": source, "target": target, "status": "EXISTS", "changedFields": [], "remainingFields": [],
               "separateReview": [], "error": None, "targetName": copy.deepcopy((have or {}).get("name") or {})}
        try:
            if unread:
                raise unread
            if have:
                out["existing"].append(target)
            elif not create_missing:
                raise ValueError("Target account does not exist; the next run of the migration makes it")
            else:
                names = _own_names(auth, source)      # refuses who has not signed in: an account takes a licence
                row.update(status="WOULD_CREATE", sourceName=names[0])
                if apply:
                    _no_second_account(settings, directory, target)
                    writer = writer or auth.directory("target", writable=True)
                    for name in names:
                        try:
                            out["created"].extend(_create(writer, target, {"name": name}))
                            break
                        except RuntimeError:
                            if name is names[-1]:
                                raise
                    row.update(status="CREATED", targetName=name)
                else:
                    out["created"].append((target, "(dry run — not created)"))
        except Exception as exc:      # noqa: BLE001 - one person's account; the others get theirs
            row.update(status="ERROR", error=str(exc)[:350])
            out["failed"].append((target, row["error"]))
        progress(f"account: {source} -> {target}: {row['status']}" + (f": {row['error']}" if row["error"] else ""))
        _save(db, source, target, row)
        out["profiles"].append(row)
    return out


def sync_profiles(
    auth, db, settings, pairs, *, apply=False, create_missing=False, catch_up=False, progress=print
):
    """`catch_up`: a field somebody changed in the new Workspace stays (changed_there). Without it the old Workspace's
    profile is put back whole: a full run, and the operator's own click."""
    pairs = validate_pairs(pairs, settings)
    all_pairs = [
        (r["source_email"], r["target_email"])
        for r in db.all_identities()
        if r["entity_type"] in ("user", "left")      # somebody's manager can have left
    ]
    mapping = dict(validate_pairs(all_pairs, settings))
    mapping.update(pairs)
    out = {
        "created": [],
        "existing": [],
        "failed": [],
        "profiles": [],
        "checkedAt": _now(),
        "scope": "supported Directory profile fields; separate tenant/security fields are not certified",
    }
    if getattr(settings, "source_auth", "admin") == "user":
        return _accounts_alone(auth, db, settings, pairs, out, apply, create_missing, progress)
    try:
        source_directory = auth.directory("source")  # Always read-only.
        target_directory = auth.directory("target")
        source_users = read_users(source_directory, settings.source_domain)
        target_users = read_users(target_directory, settings.target_domain)
    except Exception as exc:
        for source, target in pairs:
            row = {
                "source": source,
                "target": target,
                "status": "ERROR",
                "changedFields": [],
                "remainingFields": [],
                "separateReview": list(SEPARATE_FIELDS),
                "error": str(exc)[:350],
            }
            _save(db, source, target, row)
            out["profiles"].append(row)
            out["failed"].append((target, row["error"]))
        return out
    writer = None
    for source, target in pairs:
        row = {
            "source": source,
            "target": target,
            "status": "ERROR",
            "changedFields": [],
            "remainingFields": [],
            "separateReview": list(SEPARATE_FIELDS),
            "error": None,
        }
        try:
            user = source_users.get(source)
            if not user:
                raise ValueError(
                    "Source primary identity is missing from the full Directory inventory"
                )
            wanted = profile_body(user, target, mapping)
            row["sourceName"] = copy.deepcopy(wanted["name"])
            current = target_users.get(target)
            if current is None:
                if not create_missing:
                    raise ValueError(
                        "Target account does not exist; provision it before profile reconciliation"
                    )
                row["changedFields"] = list(PROFILE_FIELDS)
                if not apply:
                    row["status"] = "WOULD_CREATE"
                    out["created"].append((target, "(dry run — not created)"))
                else:
                    _no_second_account(settings, target_directory, target)
                    writer = writer or auth.directory("target", writable=True)
                    out["created"].extend(_create(writer, target, wanted))
                    # A just-created account answers 404 for a moment (infinexcreation.com, 26 Dec 2026:
                    # both new accounts, read 0.8 s after the create). Counted as a profile failure, it also kept
                    # them out of the run's licensing (lesson 113): wait and ask again, as for a 412.
                    for pause in CREATION_PAUSES + (None,):
                        try:
                            current = (
                                target_directory.users()
                                .get(
                                    userKey=target,
                                    projection="full",
                                    viewType="admin_view",
                                    fields=READ_FIELDS,
                                )
                                .execute(num_retries=3)
                            )
                            break
                        except Exception as exc:
                            if pause is None or getattr(getattr(exc, "resp", None), "status", None) != 404:
                                raise
                            _sleep(pause)
            else:
                out["existing"].append(target)
            if current is not None:
                if _address(current.get("primaryEmail")) != target or not current.get(
                    "id"
                ):
                    raise ValueError(
                        "Target response is not the exact mapped primary identity"
                    )
                row["targetName"] = copy.deepcopy(current.get("name") or {})
                changed = differences(wanted, current)
                theirs = [f for f in changed_there(db, source, current) if f in changed] if catch_up else []
                changed = [f for f in changed if f not in theirs]
                row["changedFields"] = changed or theirs
                row["status"] = ("WOULD_UPDATE" if changed and not apply else
                                 "KEPT_THEIR_CHANGE" if theirs else "MATCHED")
                mine = {f for f in PROFILE_FIELDS if f not in theirs and (apply or f not in changed)}
                fresh = current
                if changed and apply:
                    from domain_guard import require_not_source

                    require_not_source(settings.target_domain, settings.source_domain)
                    writer = writer or auth.directory("target", writable=True)
                    # update supports partial bodies and clearing repeated fields.
                    body = {
                        k: wanted[k] if wanted[k] not in ([], {}) else None
                        for k in changed
                    }
                    if not current.get("etag"):
                        raise ValueError("Target profile version is unavailable; compare again before updating")
                    request = writer.users().update(userKey=current["id"], body=body)
                    request.headers["If-Match"] = current["etag"]
                    # A just-created account answers 412 "User creation is not complete" for a
                    # while (5 of account 3's new accounts, 2026-11-02): wait and ask again.
                    # A 412 for a changed etag says something else and still fails at once.
                    for pause in CREATION_PAUSES + (None,):
                        try:
                            request.execute(num_retries=3)
                            break
                        except Exception as exc:
                            if pause is None or not _creation_pending(exc):
                                raise
                            _sleep(pause)
                    # Google's Directory shows an update a little later, not at once:
                    # live (dharan), revenue@ and ward14@ read back their old names
                    # straight after the write and matched on the next pass. Read again,
                    # backing off, before calling it a difference.
                    for pause in (0,) + READBACK_PAUSES:
                        _sleep(pause)
                        fresh = (
                            target_directory.users()
                            .get(
                                userKey=current["id"],
                                projection="full",
                                viewType="admin_view",
                                fields=READ_FIELDS,
                            )
                            .execute(num_retries=3)
                        )
                        if not set(differences(wanted, fresh)) - set(theirs):
                            break
                    if (
                        _address(fresh.get("primaryEmail")) != target
                        or fresh.get("id") != current["id"]
                    ):
                        raise ValueError(
                            "Destination identity changed during profile update"
                        )
                    row["targetName"] = copy.deepcopy(fresh.get("name") or {})
                    row["remainingFields"] = [f for f in differences(wanted, fresh) if f not in theirs]
                    row["status"] = (
                        "UPDATED" if not row["remainingFields"] else "NEEDS_ATTENTION"
                    )
                row["carried"] = {**_carried(db, source), **{f: m for f, m in _marks(fresh).items() if f in mine}}
                if row["remainingFields"]:
                    raise ValueError(
                        f"Profile read-back still differs after {sum(READBACK_PAUSES)}s: "
                        + ", ".join(row["remainingFields"])
                    )
            progress(
                f"user profile: {source} -> {target}: {row['status']}; fields={','.join(row['changedFields']) or 'none'}"
            )
        except Exception as exc:
            row.update(status="ERROR", error=str(exc)[:350])
            out["failed"].append((target, row["error"]))
            progress(f"user profile: {source} -> {target}: ERROR: {row['error']}")
        _save(db, source, target, row)
        out["profiles"].append(row)
    return out


def export_csv(rows):
    """Human review export, not an account/password import template."""
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(
        [
            "Source email",
            "Target email",
            "Source first name",
            "Source last name",
            "Source display name",
            "Target first name",
            "Target last name",
            "Status",
            "Changed fields",
        ]
    )

    def safe(value):
        value = str(value or "")
        return (
            "'" + value
            if value.startswith(("=", "+", "-", "@", "\t", "\r", "\n"))
            else value
        )

    for row in rows:
        source, target = row.get("sourceName", {}), row.get("targetName", {})
        writer.writerow(
            [
                safe(v)
                for v in (
                    row["source"],
                    row["target"],
                    source.get("givenName"),
                    source.get("familyName"),
                    source.get("displayName"),
                    target.get("givenName"),
                    target.get("familyName"),
                    row["status"],
                    ", ".join(row["changedFields"]),
                )
            ]
        )
    return output.getvalue()


def main(argv=None):
    from config import Settings
    from db import MigrationDB
    from auth import AuthManager
    import job_admission

    parser = argparse.ArgumentParser(
        description="Compare or sync mapped user profiles; source stays read-only"
    )
    parser.add_argument("--account-id", type=int)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--launcher-admitted", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--user", action="append")
    args = parser.parse_args(argv)
    settings = Settings(account_id=args.account_id)
    db = MigrationDB(settings.db_path)
    pairs = [
        (r["source_email"], r["target_email"])
        for r in db.all_identities()
        if r["entity_type"] == "user"
        and (not args.user or r["source_email"] in args.user)
    ]
    if not pairs:
        parser.error("No mapped users selected")
    admitted, detail = job_admission.adopt_or_admit(
        args.account_id, "user-profiles", os.getpid()
    )
    if not admitted:
        parser.error(detail)
    try:
        result = sync_profiles(
            AuthManager(settings), db, settings, pairs, apply=args.apply
        )
    finally:
        if not args.launcher_admitted:
            job_admission.release(args.account_id, "user-profiles")
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 1 if result["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())


def _settled(db, source, why, write):
    """A retry with nothing to copy settles the user's photo: a FAILED row from an earlier 503 otherwise stayed a failure
    with nothing left to fix (a. -> b. p082, 13 Dec 2026: the photo was gone from the source)."""
    if write and db.conn.execute("SELECT 1 FROM audit_log WHERE source_user=? AND item_id=? AND item_type='profile_photo' "
                                 "AND status='FAILED'", (source, f"photo:{source}")).fetchone():
        db.log_audit(source, f"photo:{source}", "profile_photo", "SUCCESS", why)


def sync_photos(auth, db, settings, pairs, *, apply=False, catch_up=False, progress=print) -> dict:
    """Copy each user's profile photo (Directory API users.photos) source -> target.

    Profile photos were listed as "separate review" and never carried (9 Nov 2026): a migrated user
    arrived with a blank avatar. Read on the source, written on the target only when it differs. A user
    without a photo is left as is; one that cannot be read or written is recorded, never fatal -- the
    user's data still migrates.

    Google never gives a photo back as it was written (0 "already the same" in some 2,000 runs), so "differs" is always
    true: each catch-up wrote the old photo over whatever they had chosen in the new Workspace. A `catch_up` therefore
    writes one only when it is new in the old account since the last time (lesson 225)."""
    import domain_guard
    domain_guard.require_not_source(settings.target_domain, settings.source_domain)
    out = {"copied": 0, "same": 0, "none": 0, "failed": []}
    if getattr(settings, "source_auth", "admin") == "user":      # only an administrator may read them there
        return out
    src = auth.directory("source")
    tgt = auth.directory("target", writable=True) if apply else auth.directory("target")
    for source, target in pairs:
        try:
            try:
                photo = src.users().photos().get(userKey=source).execute()
            except Exception as exc:      # noqa: BLE001
                if status_of(exc) == 404:
                    out["none"] += 1
                    _settled(db, source, "no photo on the source", apply and not settings.dry_run)
                    continue
                raise
            mark = hashlib.sha256(photo["photoData"].encode()).hexdigest()[:16]
            row = db.get_audit(source, f"photo:{source}", "profile_photo") if catch_up else None
            if row and mark in (row["error_message"] or ""):
                out["same"] += 1
                continue
            try:
                have = tgt.users().photos().get(userKey=target).execute()
            except Exception as exc:      # noqa: BLE001
                if status_of(exc) != 404:
                    raise
                have = {}
            if have.get("photoData") == photo.get("photoData"):
                out["same"] += 1
                _settled(db, source, f"already the same on {target}", apply and not settings.dry_run)
                continue
            if apply and not settings.dry_run:
                tgt.users().photos().update(userKey=target, body={
                    "photoData": photo["photoData"], "mimeType": photo.get("mimeType") or "JPEG"}).execute()
                db.log_audit(source, f"photo:{source}", "profile_photo", "SUCCESS", f"-> {target} ({mark})")
            out["copied"] += 1
        except Exception as exc:      # noqa: BLE001 - a photo is never worth a user
            out["failed"].append((source, str(exc)[:200]))
            db.log_audit(source, f"photo:{source}", "profile_photo", "FAILED", str(exc)[:300])
    progress(f"profile photos: {out['copied']} copied, {out['same']} already the same, "
             f"{out['none']} without a photo, {len(out['failed'])} failed")
    return out
