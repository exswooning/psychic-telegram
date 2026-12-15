"""Seeding (moved out of webui.py by concern, 16 Dec 2026).

Functions only: classes and state stay in webui and every one of its names is reached through `core`, so a test
that monkeypatches webui still reaches them. Imported by webui where this section was."""
from __future__ import annotations

import accounts_auth
import json
import logging
import os
import re
import sys

import webui as core


def _seedable_services() -> list[str]:
    """seed_sandbox.SEEDABLE, read out of the source.

    Parsed rather than imported: seed_sandbox pulls in the Google client
    libraries at module level and this process has no reason to. AST rather
    than a regex, so a reformatted tuple still resolves.
    """
    import ast as _ast

    path = os.path.join(core.HERE, "data-generator", "seed_sandbox.py")
    tree = _ast.parse(open(path, encoding="utf-8").read())
    for node in tree.body:
        if isinstance(node, _ast.Assign) and any(
                getattr(t, "id", "") == "SEEDABLE" for t in node.targets):
            return [str(e.value) for e in node.value.elts]  # type: ignore[attr-defined]
    raise RuntimeError("SEEDABLE not found in seed_sandbox.py")


def _seed_env(st, account_id: int | None) -> dict:
    """The child environment every seeder run gets: sandbox mode, and -- for a
    SaaS account -- its own tenant and ledger overlaid on env.sh."""
    env = core.gcloud_env()
    # Set here rather than asking the operator to export it: the value carries
    # no judgement, the typed domain above is what actually gates this.
    env["SANDBOX_MODE"] = "true"
    if account_id is not None:
        env.update(SOURCE_DOMAIN=st.source_domain, SOURCE_ADMIN=st.source_admin,
                   SOURCE_SA_KEY=st.source_sa_key, MIGRATION_DB=st.db_path)
        # TARGET_DOMAIN too, even though the seeder never writes to the
        # target: it names every row of the identity map
        # `<localpart>@{settings.target_domain}`. Overlaying only the source
        # left that read falling through to env.sh's global placeholder, so a
        # 201-user seed of source.rohitrokaya.com.np produced 201 rows
        # pointing at a.example.com -- a domain in no part of this migration.
        # Loading that map would have aimed provision-users and the whole
        # migration at accounts that cannot exist.
        env.update(TARGET_DOMAIN=st.target_domain, TARGET_ADMIN=st.target_admin)
    return env


def seed_argv(body: dict, account_id: int | None = None) -> tuple[list[str], dict, str]:
    """Build the seeder command, or return why it must not run.

    account_id=None (every caller before this parameter existed) reads the
    domain/env exactly as before, from Settings()/env.sh. Set, it reads
    that account's own tenant_configs row instead, and overlays the
    matching SOURCE_*/MIGRATION_DB env vars onto the child process -- seed_
    sandbox.py itself reads some of these straight from os.environ rather
    than through a Settings object (see data-generator/seed_sandbox.py),
    so the override has to happen at the environment, not just the domain
    check below.
    """
    from config import Settings

    st = Settings(account_id=account_id)
    domain = (st.source_domain or "").strip().lower()
    typed = (body.get("confirm_domain") or "").strip().lower()

    if not domain:
        return [], {}, "set the source domain in step 2 first"
    if not typed:
        return [], {}, f"type the source domain ({domain}) to confirm"
    if typed != domain:
        # The single most dangerous slip is aiming this at the target tenant,
        # or at a real one. An exact match is the only accepted answer.
        target = (st.target_domain or "").strip().lower()
        extra = (" — that is the TARGET domain, which must never be seeded"
                 if typed and typed == target else "")
        return [], {}, f"{typed!r} does not match the source domain {domain!r}{extra}"

    import domain_guard

    trim = bool(body.get("trim_filler"))
    refusal = domain_guard.refuse_reason(domain, "Deleting filler from" if trim else "Seeding")
    if refusal:
        return [], {}, refusal

    per = body.get("external_owned_per_user")
    if per not in (None, "", 0, "0"):
        # Files owned OUTSIDE the source org, shared into its users
        # (seed_external_shares.py). They are written as the TARGET admin, so
        # the target has to be a declared sandbox as well.
        try:
            n = int(per)
        except (TypeError, ValueError):
            return [], {}, f"external_owned_per_user must be a whole number, got {per!r}"
        if n < 1:
            return [], {}, "external_owned_per_user must be at least 1"
        refusal = domain_guard.refuse_reason((st.target_domain or "").strip().lower(), "Seeding")
        if refusal:
            return [], {}, refusal
        argv = [core.PY, "seed_external_shares.py", "--confirm-domain", domain, "--per-user", str(n)]
        users = (body.get("users") or "").strip()
        if users:
            argv += ["--users", users]
        env = core._seed_env(st, account_id)
        env["TARGET_SA_KEY"] = st.target_sa_key
        return argv, env, ""

    if trim:
        # Its own, narrow command: the seeder's --trim-filler removes filler
        # files (and only those) from accounts above their share, and nothing
        # else in this function applies to it. A PREVIEW unless trim_apply --
        # deleting is never the default. Few workers, on purpose: it runs
        # beside a fill, and most accounts need nothing more than one read.
        argv = [core.PY, "seed_sandbox.py", "--confirm-domain", domain, "--yes",
                "--trim-filler", "--workers", "4"]
        if body.get("trim_apply"):
            argv.append("--trim-apply")
        users = (body.get("users") or "").strip()
        bad = [u for u in (x.strip() for x in users.split(",")) if "@" in u]
        if bad:
            return [], {}, "users must be localparts, not addresses: " + ", ".join(bad)
        argv += ["--users", users] if users else ["--all-users"]
        return argv, core._seed_env(st, account_id), ""

    scale = (body.get("scale") or "medium").strip().lower()
    if scale not in core.SEED_SCALES:
        return [], {}, f"unknown scale {scale!r}"

    argv = [core.PY, "seed_sandbox.py", "--confirm-domain", domain, "--scale", scale]
    # Write the identity map where init-db actually reads it.
    #
    # The seeder runs with cwd=<root>/data-generator (see the /api/seed
    # handler), so its default relative --identities-out landed in
    # data-generator/identities.csv. The "Create database + load identities"
    # action runs from <root> and reads <root>/identities.csv. Nothing
    # connected the two, so after a 201-user seed that button silently
    # loaded a ten-row file left over from an unrelated tenant pair
    # (c.anupam-poudel.com.np), and the wizard would have reported step 4
    # done with an identity map for a migration that is not this one.
    argv += ["--identities-out", os.path.join(core.HERE, "identities.csv")]
    # --yes skips the seeder's interactive "long run?" prompt. In this subprocess
    # stdin is inherited (or DEVNULL, see Job.start), so input() would block
    # forever and the run would seed nothing. The typed-domain gate above is the
    # safety this replaces; the CLI keeps its prompt for terminal use.
    argv.append("--yes")
    if body.get("create_users"):
        argv.append("--create-users")
    if body.get("fixtures_only"):
        argv.append("--fixtures-only")
    only = body.get("only")
    if only:
        # Top up one service on an existing corpus rather than reseeding --
        # what a chat backfill needs once the Chat app stops 404ing.
        #
        # Validated against the seeder's OWN list, imported rather than
        # retyped: a second copy here would let this endpoint accept a name
        # the child then rejects, and the operator would see a job that
        # started and immediately died.
        try:
            wanted = [x.strip().lower()
                      for x in str(only).split(",") if x.strip()]
            names = core._seedable_services()
            unknown = [x for x in wanted if x not in names]
            if unknown:
                return [], {}, (f"unknown service(s): {', '.join(unknown)}. "
                                f"Choose from {', '.join(names)}.")
            if not wanted:
                return [], {}, "only was given with no services"
            argv += ["--only", ",".join(wanted)]
        except Exception as exc:  # noqa: BLE001
            return [], {}, f"could not validate services: {str(exc)[:120]}"

    big = body.get("big_file_mb")
    if big:
        # The >25 MB attachment case, which is what a real tenant's large
        # attachments become: Gmail uploads them to Drive and sends a link.
        try:
            n = int(big)
        except (TypeError, ValueError):
            return [], {}, f"big_file_mb must be a number, got {big!r}"
        if n > 0:
            argv += ["--big-file-mb", str(n)]
    if body.get("groups"):
        # Advertised by seed_scopes_payload as a capability of this seeder,
        # with its scope, since before this endpoint could pass it -- so the
        # page said groups were possible and no seed started from it could
        # ever create one. A tenant seeded here had no groups, and therefore
        # no group-typed Drive ACLs either: the corpus skips group shares
        # when the list is empty rather than granting to an address that
        # does not exist.
        #
        # Not gated on the scope here. seed_sandbox already prints why it
        # skipped and carries on with the rest of the seed, which is a
        # better answer than an endpoint refusing a run for one optional
        # feature -- and seed_scopes_payload already shows whether the
        # grant is live, next to the checkbox.
        argv.append("--groups")
    if body.get("create_until_full"):
        # Generates and creates accounts one at a time until the Directory
        # API itself refuses one -- the empirical stand-in for
        # --fit-to-licenses when the Reports API is lagging (a low-usage
        # tenant can go days without current data). seed_sandbox.py itself
        # refuses to combine this with --all-users/--fit-to-licenses.
        argv.append("--create-until-full")
    # Limit the seed to named users. The seeder has always supported this;
    # the endpoint did not, so the only seed reachable from the UI was the
    # whole tenant -- 200 users here, days rather than hours, which makes
    # "seed, then check the change I just made" impossible to do from the
    # product. A bounded seed is the common case, not the exotic one.
    # A cohort file (data-generator/cohorts/<name>.json: fableplan2 P2.4) names the users, their sizes and
    # fixtures, so it replaces `users`. A bare name only: no path from the caller reaches the command line.
    cohort = (body.get("cohort") or "").strip()
    if cohort:
        if not re.fullmatch(r"[a-z0-9_-]{1,40}", cohort):
            return [], {}, "cohort must be a file name from data-generator/cohorts/ (letters, digits, - and _)"
        path = os.path.join(core.HERE, "data-generator", "cohorts", cohort + ".json")
        if not os.path.isfile(path):
            return [], {}, f"no cohort file data-generator/cohorts/{cohort}.json"
        argv += ["--cohort", path]
    # A profile (data-generator/profiles/<name>.json, P4.2): N new users shaped like it, made first with
    # create_users. Bare names and numbers only, like the cohort.
    profile = (body.get("profile") or "").strip()
    if profile:
        if not re.fullmatch(r"[a-z0-9_-]{1,40}", profile):
            return [], {}, "profile must be a file name from data-generator/profiles/ (letters, digits, - and _)"
        path = os.path.join(core.HERE, "data-generator", "profiles", profile + ".json")
        if not os.path.isfile(path):
            return [], {}, f"no profile file data-generator/profiles/{profile}.json"
        try:
            n, seed_no, share = int(body.get("profile_users")), int(body.get("seed_number") or 0), float(body.get("mail_share") or 1)
        except (TypeError, ValueError):
            return [], {}, "profile_users and seed_number must be whole numbers, mail_share a number"
        if not (1 <= n <= 300 and 0 < share <= 1):
            return [], {}, "profile_users must be 1..300 and mail_share in (0, 1]"
        argv += ["--profile", path, "--users", str(n), "--seed", str(seed_no), "--mail-share", f"{share:g}"]
        if body.get("upload_mb_per_sec"):
            argv += ["--upload-mb-per-sec", f"{float(body['upload_mb_per_sec']):g}"]
        if body.get("max_hours"):
            argv += ["--max-hours", f"{float(body['max_hours']):g}"]
        return argv, core._seed_env(st, account_id), ""
    users = (body.get("users") or "").strip()      # with a cohort: narrows it to these members
    if users:
        # Localparts only: an address would silently seed nothing, and the
        # seeder's own error for that is deep inside a Directory lookup.
        bad = [u for u in (x.strip() for x in users.split(",")) if "@" in u]
        if bad:
            return [], {}, ("users must be localparts, not addresses: "
                            + ", ".join(bad))
        argv += ["--users", users]
    if body.get("all_users"):
        # Seeds every account that already exists in the tenant -- the real
        # headcount via the Directory API, not a fixed 5. seed_sandbox.py
        # itself refuses to combine this with --users/--fit-to-licenses;
        # neither is exposed through this endpoint, so nothing more to guard.
        argv.append("--all-users")
    if body.get("reset"):
        argv.append("--reset")
    if body.get("solo"):
        argv.append("--solo")
    # Shared drives belong to no user, so the per-user seed never creates one
    # and shared_drives.py has nothing to migrate without them. This was
    # opt-in, and the result was a 200-user corpus with none: the caller
    # simply did not pass the field. The seeder's own default covers it now
    # (see DEFAULT_SHARED_DRIVES), so omitting it here means "use that"
    # rather than "none" -- and 0 still explicitly disables.
    sd = body.get("shared_drives")
    if sd in (0, "0"):
        argv += ["--shared-drives", "0"]       # omitted would mean the seeder's default, not none
    elif sd not in (None, "", False):
        try:
            n_sd = int(sd)
        except (TypeError, ValueError):
            return [], {}, f"shared_drives must be a whole number, got {sd!r}"
        if n_sd < 1:
            return [], {}, "shared_drives must be at least 1"
        argv += ["--shared-drives", str(n_sd)]
    # Parallel users. Blank means "size it to this machine" -- seed_sandbox
    # asks resources.recommend(), which budgets memory per worker and is the
    # right default. An override exists because that budget is deliberately
    # conservative and an operator watching a run may know better.
    #
    # Ceiling derived, never hardcoded: a seed worker costs real memory
    # (~101 MB measured), so the cap follows the machine's own recommendation
    # rather than a number that goes stale next time the box changes. Twice
    # the recommendation is the most that has ever been reasonable; beyond
    # that the kernel kills the seed hours in, which is strictly worse than
    # seeding slowly.
    workers = body.get("workers")
    if workers not in (None, "", 0, "0"):
        try:
            n = int(workers)
        except (TypeError, ValueError):
            return [], {}, f"workers must be a whole number, got {workers!r}"
        if n < 1:
            return [], {}, "workers must be at least 1"
        try:
            import resources
            rec = resources.recommend()
            safe = int(rec.get("seed_workers") or 1)
        except Exception:      # noqa: BLE001 - never block a seed on the probe
            safe = n
        ceiling = max(safe * 2, 1)
        if n > ceiling:
            return [], {}, (
                f"{n} workers is more than this machine can hold. It sizes "
                f"itself to {safe} ({rec.get('seed_reason') or 'memory'}), "
                f"and {ceiling} is the most this will accept -- past that the "
                f"kernel kills the seed part-way through, which costs more "
                f"than seeding slowly.")
        argv += ["--workers", str(n)]

    # Prefix for generated usernames. A deleted Workspace address stays
    # taken for 20 days, so a wipe-and-recreate that reuses the fixed
    # GENERATED_LOCALPARTS list fails with "Entity already exists" until the
    # deletions age out. It also makes a run identifiable afterwards.
    prefix = (body.get("localpart_prefix") or "").strip()
    if prefix:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,15}", prefix):
            return [], {}, (
                f"{prefix!r} is not a usable username prefix -- letters, "
                "digits, dot, dash and underscore only, starting with a "
                "letter or digit, at most 16 characters.")
        argv += ["--localpart-prefix", prefix]

    target_gb = body.get("target_gb_per_user")
    fill_until_full = bool(body.get("fill_until_full"))
    if fill_until_full and target_gb:
        return [], {}, ("fill_until_full and target_gb_per_user are two "
                        "different targets -- pick one")
    if target_gb:
        try:
            argv += ["--target-gb-per-user", str(float(target_gb))]
        except (TypeError, ValueError):
            return [], {}, "target_gb_per_user must be a number"
    if fill_until_full:
        argv.append("--fill-until-full")
        fill_percent = body.get("fill_percent")
        if fill_percent is not None:
            try:
                pct = float(fill_percent)
            except (TypeError, ValueError):
                return [], {}, "fill_percent must be a number"
            if not (0 < pct <= 100):
                return [], {}, "fill_percent must be between 0 and 100"
            argv += ["--fill-percent", str(pct)]

    # top-up-only: skip every seeding step, just check/top up storage toward
    # target_gb_per_user or fill_until_full. Only meaningful with a target,
    # so it is rejected without one rather than silently doing nothing.
    if body.get("top_up_only"):
        if not (target_gb or fill_until_full):
            return [], {}, ("top_up_only needs target_gb_per_user or "
                            "fill_until_full to top up toward")
        argv.append("--top-up-only")

    # fit-to-licenses: seed up to the tenant's available Workspace seats.
    if body.get("fit_to_licenses"):
        argv.append("--fit-to-licenses")

    # The external collaborator every cross-domain share, invite and mail
    # points at. Validated as an address so a typo does not become a grant
    # to a malformed principal Drive would reject mid-run.
    ext = (body.get("external_email") or "").strip()
    if ext:
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", ext):
            return [], {}, f"external_email is not an address: {ext!r}"
        argv += ["--external-email", ext]

    # Per-user message and event counts. Blank means "scale with --scale".
    for field, flag in (("mail", "--mail"), ("events", "--events")):
        val = body.get(field)
        if val not in (None, ""):
            try:
                n = int(val)
            except (TypeError, ValueError):
                return [], {}, f"{field} must be a whole number, got {val!r}"
            if n < 0:
                return [], {}, f"{field} cannot be negative"
            argv += [flag, str(n)]

    # edge-cases: the full awkward-corpus set on user 1, everyone, or nobody.
    edge = (body.get("edge_cases") or "").strip()
    if edge:
        if edge not in ("first", "all", "none"):
            return [], {}, ("edge_cases must be first, all or none, got "
                            f"{edge!r}")
        argv += ["--edge-cases", edge]

    return argv, core._seed_env(st, account_id), ""


def _user_args(body: dict) -> list[str]:
    """`users` (a list, or one comma-separated string, of SOURCE addresses) as
    --user flags. Both reset scripts already take them; resetting only the
    users under test is minutes where a whole tenant is hours."""
    users = body.get("users") or []
    if isinstance(users, str):
        users = users.split(",")
    out: list[str] = []
    for u in users:
        if str(u).strip():
            out += ["--user", str(u).strip()]
    return out


def reset_target_argv(body: dict, account_id: int | None = None) -> tuple[list[str], dict, str]:
    """
    Build the reset_target command, or return why it must not run.

    Mirrors seed_argv exactly, pointed at the other tenant: reset_target.py's
    own guard (assert_sandbox) needs SANDBOX_MODE=true and an exact,
    case-insensitive match on TARGET_DOMAIN, and refuses outright if target
    and source are ever the same domain. The typed-domain check here is a
    convenience that fails fast with a specific message; the guard that
    actually matters runs again inside reset_target.py itself regardless.
    """
    from config import Settings

    st = Settings(account_id=account_id)
    domain = (st.target_domain or "").strip().lower()
    source = (st.source_domain or "").strip().lower()
    typed = (body.get("confirm_domain") or "").strip().lower()

    if not domain:
        return [], {}, "set the target domain in step 2 first"
    if not typed:
        return [], {}, f"type the target domain ({domain}) to confirm"
    if typed != domain:
        extra = (" — that is the SOURCE domain, which this would never touch, "
                "but it is also not the target" if typed and typed == source else "")
        return [], {}, f"{typed!r} does not match the target domain {domain!r}{extra}"
    if account_id is not None and not source:
        return [], {}, "set the source domain in step 2 first"

    import domain_guard

    refusal = domain_guard.refuse_reason(domain)
    if refusal:
        return [], {}, refusal

    argv = [core.PY, "reset_target.py", "--confirm-domain", domain, "--yes"]
    # Optional and additive: omitting it keeps today's full-wipe default
    # (reset_target.py's own --services default is all four services), so
    # this never changes behavior for a caller that does not know about it.
    services = body.get("services")
    if services:
        argv += ["--services", services if isinstance(services, str) else ",".join(services)]
    argv += core._user_args(body)
    env = core.gcloud_env()
    env["SANDBOX_MODE"] = "true"
    if account_id is not None:
        # The child uses the source domain for its guards and Gmail search.
        # The source key and admin too: the task cleanup reads the source's titles (_delete_migrated_tasks).
        # Without them it looked for keys/source-sa.json, failed on every reset, and c07's stale copies outlived
        # them all (err:tasks.untitled, VM, 29 Nov 2026).
        env.update(SOURCE_DOMAIN=source, TARGET_DOMAIN=st.target_domain, TARGET_ADMIN=st.target_admin,
                   TARGET_SA_KEY=st.target_sa_key, MIGRATION_DB=st.db_path,
                   SOURCE_SA_KEY=st.source_sa_key, SOURCE_ADMIN=st.source_admin)
    return argv, env, ""


def wipe_target_argv(body: dict, account_id: int | None = None) -> tuple[list[str], dict, str]:
    """
    Build the wipe_target command, or return why it must not run.

    reset_target empties the seeded *data*; this deletes the target
    ACCOUNTS provisioning created. After a real run the target holds a user
    per source identity, and leaving them behind makes the next rehearsal's
    fidelity check meaningless -- provisioning skips the users that already
    exist and the copy lands on top of the previous one.

    Same typed-domain gate and the same three-deep guard as reset_target:
    the domain compared against comes from Settings(), never the body, and
    wipe_target.py re-runs reset_target.assert_sandbox() itself regardless
    of what this decides. --apply is passed because a UI button that
    reports without doing anything is the one thing nobody wants twice.
    """
    argv, env, err = core.reset_target_argv(body, account_id)
    if err:
        return [], {}, err
    # reset_target_argv already validated the domain and built the env; only
    # the script and its flags differ.
    domain = argv[argv.index("--confirm-domain") + 1]
    # Deliberately NOT --account-id, even though wipe_target.py accepts one.
    # The env above already points MIGRATION_DB at that account's ledger,
    # and control_plane_db._db_path() is Settings().db_path -- so a child
    # told to resolve an account follows MIGRATION_DB into the per-account
    # ledger looking for tenant_configs, a table that only exists in the
    # control-plane database. Live, that is exactly how this failed:
    #   sqlite3.OperationalError: no such table: tenant_configs
    # The env carries both domains, the target credentials and the ledger.
    argv = [core.PY, "wipe_target.py", "--confirm-domain", domain, "--apply"]
    return argv, env, ""


def wipe_source_argv(body: dict, account_id: int | None = None) -> tuple[list[str], dict, str]:
    """Delete the SOURCE tenant's users -- the corpus being migrated.

    Separate from wipe_target_argv rather than a flag on it, because these
    two are not variations of one action. Emptying the target is routine
    between rehearsals; emptying the source destroys what the migration
    exists to move, and is only ever right when reseeding under different
    usernames, where the old accounts must be gone rather than merely
    emptied.

    The typed domain is therefore the SOURCE domain, so muscle memory from
    the target button cannot fire this one.
    """
    from config import Settings

    st = Settings(account_id=account_id)
    domain = (st.source_domain or "").strip().lower()
    typed = (body.get("confirm_domain") or "").strip().lower()

    if not domain:
        return [], {}, "set the source domain in step 2 first"
    if not typed:
        return [], {}, f"type the source domain ({domain}) to confirm"
    if typed != domain:
        target = (st.target_domain or "").strip().lower()
        extra = (" -- that is the TARGET domain; this button deletes the "
                 "SOURCE corpus" if typed and typed == target else "")
        return [], {}, f"{typed!r} does not match the source domain {domain!r}{extra}"

    import domain_guard

    refusal = domain_guard.refuse_reason(domain)
    if refusal:
        return [], {}, refusal

    argv = [core.PY, "wipe_target.py", "--side", "source",
            "--confirm-domain", domain, "--apply"]
    env = core.gcloud_env()
    env["SANDBOX_MODE"] = "true"
    if account_id is not None:
        env.update(SOURCE_DOMAIN=st.source_domain, SOURCE_ADMIN=st.source_admin,
                   SOURCE_SA_KEY=st.source_sa_key, TARGET_DOMAIN=st.target_domain,
                   MIGRATION_DB=st.db_path)
    return argv, env, ""


def resolve_target_account(caller_id: int | None,
                           requested) -> tuple[int | None, str]:
    """Which account an operator action applies to, and whether they may.

    Maintenance actions resolved the account from the caller's own session
    alone, so a superadmin looking at somebody else's migration could only
    ever act on their own -- live, a full ledger reset aimed at account 7
    came back "set the source domain in step 2 first" because it had
    silently resolved to the operator's own empty tenant. Same shape as the
    delta button, which built its command from op.account_id and ran against
    the wrong tenant entirely.

    Returns (account_id, error). An absent request means "my own account",
    which is what a tenant self-serving always wants.
    """
    if requested in (None, "", "null"):
        return caller_id, ""
    try:
        wanted = int(requested)
    except (TypeError, ValueError):
        return None, f"{requested!r} is not an account id"
    if wanted == caller_id:
        return wanted, ""
    # The caller may be a migration its login chose: decide as that login.
    caller = accounts_auth.get_account(caller_id) if caller_id else None
    login = (caller or {}).get("owner_id") or caller_id
    account = accounts_auth.get_account(login) if login else None
    if not accounts_auth.may_open(login, bool(account and account.get("is_superadmin")), wanted):
        return None, "that migration belongs to another account"
    return wanted, ""


def reset_drive_ledger_argv(body: dict, account_id: int | None = None) -> tuple[list[str], dict, str]:
    """
    Build the reset_drive_ledger command, or return why it must not run.

    Same typed-domain-confirms pattern as reset_target_argv, but against
    SOURCE_DOMAIN: reset_drive_ledger.py always operates on source_email
    keys (see its own --confirm-domain help text) regardless of which
    tenant's files were actually wiped, so confirming against the wrong
    domain here would silently do nothing useful even before its own guard
    catches it.
    """
    from config import Settings

    st = Settings(account_id=account_id)
    domain = (st.source_domain or "").strip().lower()
    typed = (body.get("confirm_domain") or "").strip().lower()

    if not domain:
        return [], {}, "set the source domain in step 2 first"
    if not typed:
        return [], {}, f"type the source domain ({domain}) to confirm"
    if typed != domain:
        return [], {}, f"{typed!r} does not match the source domain {domain!r}"

    argv = [core.PY, "reset_drive_ledger.py", "--confirm-domain", domain, "--yes"]
    services = body.get("services")
    if services:
        argv += ["--services", services if isinstance(services, str) else ",".join(services)]
    argv += core._user_args(body)
    env = dict(os.environ)
    if account_id is not None:
        env.update(SOURCE_DOMAIN=st.source_domain, MIGRATION_DB=st.db_path)
    return argv, env, ""


def gcloud_env() -> dict:
    """
    Child-process environment with gcloud reachable.

    setup.sh calls `command -v gcloud`. This server is typically launched
    without an interactive shell, so it does not inherit the PATH entry the
    SDK installer added to the user's profile -- setup.sh would fail with
    "gcloud not installed" on a machine where gcloud plainly works.
    """
    env = dict(os.environ)
    try:
        from wizard import find_gcloud

        path, _how = find_gcloud()
        if path:
            env["PATH"] = os.path.dirname(path) + os.pathsep + env.get("PATH", "")
            env["GCLOUD_BIN"] = path
    except Exception:  # noqa: BLE001 - never let discovery break a run
        logging.getLogger(core.__name__).debug("ignored an error", exc_info=True)
    return env


def seed_scopes_payload() -> dict:
    """What the seeder will and will not be able to do, by capability.

    The seeder does not authenticate once. It builds a separate credential
    per capability, each isolated to its own scopes, because a token request
    fails WHOLE if any requested scope is ungranted -- so one missing scope
    would otherwise take the entire seed down rather than the one feature.

    That isolation is also why "the seed failed with unauthorized_client"
    never said which capability was refused. This lists them, with the
    scopes each needs and whether the line this tool writes carries them.
    """
    from config import Settings

    sys.path.insert(0, os.path.join(core.HERE, "data-generator"))
    from seed_sandbox import (SEED_SCOPES, GROUP_WRITE_SCOPE, REPORTS_SCOPE,
                              GMAIL_PURGE_SCOPE,
                              DIRECTORY_READONLY_SCOPE)
    from provision import DIRECTORY_WRITE_SCOPE

    st = Settings()
    # The seed key's own line: the source line is the migration's alone now.
    import separate_credentials
    granted = set(separate_credentials.seed_scopes())
    caps = [
        ("Drive, Gmail, Calendar, Chat", "always", list(SEED_SCOPES)),
        ("Contacts and Tasks", "always",
         [x for x in SEED_SCOPES if "contacts" in x or "tasks" in x]),
        ("Create the test accounts", "--create-users", [DIRECTORY_WRITE_SCOPE]),
        ("Read the tenant's real headcount", "--all-users",
         [DIRECTORY_READONLY_SCOPE]),
        ("Groups, members and group-typed Drive ACLs", "--groups",
         [GROUP_WRITE_SCOPE]),
        ("Fit the seed to free licences", "--fit-to-licenses", [REPORTS_SCOPE]),
        # Without it a reset only trashes, and Gmail keeps trashed mail for
        # 30 days -- during which the migrator, which lists with
        # includeSpamTrash and preserves the TRASH label, would copy the
        # corpus the reset was meant to remove.
        ("Empty the trash on reset (not just trash it)", "--reset",
         [GMAIL_PURGE_SCOPE]),
    ]
    return {"domain": st.source_domain, "capabilities": [
        {"name": n, "flag": f, "scopes": sc,
         "granted": all(x in granted for x in sc)}
        for n, f, sc in caps]}


def dwd_payload(account_id: int | None = None) -> dict:
    """
    The exact Client ID and scope line to paste into each Admin Console.

    This is the one step no tool can perform, so the least a tool can do is
    remove every opportunity to get it wrong: the strings are produced from
    the same `config.py` functions the engine authenticates with, so they
    cannot drift from what is actually requested at runtime.
    """
    from config import Settings, TRANSFER_MODES, source_scopes, target_scopes

    def _full_union(base: "Settings", fn) -> list[str]:
        """Every scope `fn` could ever ask for, across every toggle this
        operator might flip on later -- the "one line that never needs
        re-pasting" answer, not just what today's settings happen to need.
        The Admin Console replaces the whole scope line on every edit, and
        each edit re-triggers propagation delay for the entire grant (seen
        live: ~2 min typical, up to 30), so a line that already covers a
        feature you turn on next week is strictly better than one you have
        to keep re-pasting."""
        import dataclasses

        scopes: set[str] = set()
        for mode in TRANSFER_MODES:
            for gmail in (False, True):
                for chat in (False, True):
                    for chat_mode in ("direct", "import"):
                        for contacts in (False, True):
                            for tasks in (False, True):
                                for sso in (False, True):
                                    for cal_acls in (False, True):
                                        for grp in (False, True):
                                            try:
                                                s = dataclasses.replace(
                                                    base, transfer_mode=mode,
                                                    migrate_gmail_settings=gmail,
                                                    migrate_chat=chat,
                                                    chat_space_mode=chat_mode,
                                                    migrate_contacts=contacts,
                                                    migrate_tasks=tasks,
                                                    migrate_sso=sso,
                                                    migrate_calendar_acls=cal_acls,
                                                    migrate_groups=grp,
                                                )
                                            except ValueError:
                                                # A mode this pair may not use (adaptive is
                                                # s.->t. only): it asks for nothing here. Raising
                                                # emptied the whole line for every account.
                                                continue
                                            scopes.update(fn(s))
        return sorted(scopes)

    # The signed-in account's tenants, not this process's environment.
    #
    # env.sh is sourced by systemd into the server process, and on a
    # long-lived deployment it holds whatever the first setup put there --
    # here, c.example.com and a.example.com, placeholders from August. So
    # this reported one tenant while tenant_configs held another, and the
    # Working domains card offered to wipe a domain that was not the one the
    # operator had set up. Three answers on one box: the process
    # environment, config.py's own defaults, and the account's real row.
    #
    # Settings(account_id=...) reads tenant_configs and falls back to the
    # environment only when the account has no row -- which is the right
    # order, and the one every other account-scoped path here already uses.
    st = Settings(account_id=account_id) if account_id else Settings()
    out = {"tenants": []}
    for side, key_path, scopes, admin, domain in (
        ("source", st.source_sa_key, source_scopes(st), st.source_admin, st.source_domain),
        ("target", st.target_sa_key, target_scopes(st), st.target_admin, st.target_domain),
    ):
        client_id = ""
        try:
            with open(key_path, encoding="utf-8") as fh:
                client_id = json.load(fh).get("client_id", "")
        except Exception:  # noqa: BLE001 - absent key is a normal early state
            logging.getLogger(core.__name__).debug("ignored an error", exc_info=True)
        out["tenants"].append({
            "side": side, "domain": domain, "admin": admin,
            "client_id": client_id,
            "scopes": ",".join(scopes),
            "scope_list": scopes,
        })

    # "MIGRATE SOURCE" / "MIGRATE TARGET" -- the full union across every
    # transfer mode and optional-feature toggle, not just whichever ones are
    # on right now. This is the exact line to paste once and never revisit,
    # matched to the copy-paste blocks already worked out by hand for this
    # tenant pair; the per-tenant `scopes` field above stays as the narrower
    # "what today's settings actually need" answer.
    try:
        out["migrate_source_full"] = _full_union(st, source_scopes)
        out["migrate_target_full"] = _full_union(st, target_scopes)
    except Exception:  # noqa: BLE001 - never break /api/dwd over this extra
        out["migrate_source_full"] = []
        out["migrate_target_full"] = []

    # Provisioning a target account needs admin.directory.user (write), which
    # the migration target set deliberately does not carry. The Admin Console
    # REPLACES the scope line, so a target you intend to provision needs one
    # line carrying both -- paste the migration set alone and provisioning
    # fails with unauthorized_client, exactly as it just did.
    try:
        from config import DIRECTORY_WRITE_SCOPE
        combined = sorted(set(target_scopes(st)) | {DIRECTORY_WRITE_SCOPE})
        out["target_provision"] = {
            "scopes": ",".join(combined),
            "scope_list": combined,
        }
    except Exception:  # noqa: BLE001 - provisioning is optional; never break /api/dwd
        out["target_provision"] = {}

    # Seeding writes; migrating (on the source) reads. The Admin Console's
    # delegation editor REPLACES the scope line rather than adding to it, so a
    # source tenant you intend to seed as well as migrate needs one line
    # carrying both -- paste the migration set alone and seeding fails with
    # unauthorized_client, paste the seed set alone and the migration does.
    try:
        import provision

        data_gen = os.path.join(os.path.dirname(os.path.abspath(core.__file__)),
                                "data-generator")
        if data_gen not in sys.path:
            sys.path.insert(0, data_gen)
        from seed_sandbox import (
            DIRECTORY_READONLY_SCOPE, REPORTS_SCOPE, SEED_SCOPES,
            _resolve_key_path,
        )

        # Every optional seed feature's scope, unioned -- --create-users,
        # --fit-to-licenses, and the default/--all-users live Directory
        # discovery all need a scope beyond the base SEED_SCOPES write set.
        # One line covering all of them means never having to work out
        # afterward which feature's unauthorized_client came from a scope
        # that simply was not asked for yet.
        full = sorted(set(SEED_SCOPES) | {
            provision.DIRECTORY_WRITE_SCOPE, REPORTS_SCOPE,
            DIRECTORY_READONLY_SCOPE,
        })
        combined = sorted(set(full) | set(source_scopes(st)))

        # Same client-id resolution seed_sandbox.py itself uses (SEED_SA_KEY,
        # falling back to the source key) -- so this names the exact Admin
        # Console entry the scopes above actually need to land on, the same
        # way the tenants loop above does for source/target.
        seed_client_id = ""
        try:
            with open(_resolve_key_path(st), encoding="utf-8") as fh:
                seed_client_id = json.load(fh).get("client_id", "")
        except Exception:  # noqa: BLE001 - absent key is a normal early state
            logging.getLogger(core.__name__).debug("ignored an error", exc_info=True)
        # True only when no dedicated seed-sa.json exists yet and this
        # would-be seed key is actually the read-only source key -- pasting
        # the line below onto it grants it write access, which is exactly
        # the guarantee a separate SEED_SA_KEY exists to avoid.
        shares_source_key = (seed_client_id
                             and seed_client_id == out["tenants"][0]["client_id"])

        out["seed"] = {
            "client_id": seed_client_id,
            "shares_source_key": bool(shares_source_key),
            "scopes": ",".join(full),
            "scope_list": full,
            "combined": ",".join(combined),
            "combined_list": combined,
        }
    except Exception:  # noqa: BLE001 - the seeder is optional; never break /api/dwd
        out["seed"] = {}
    return core._widen_to_required(out, st)


def _widen_to_required(out: dict, st) -> dict:
    """Make every paste line a superset of `required_scopes()` for its side.

    Why this exists
    ---------------
    This payload grew five independent scope lists -- one per tenant, a
    "full" line per side, a provisioning line, and the seeder's -- each
    assembled by its own union. They drifted, and the drift was invisible
    because every one of them looks complete on its own. Measured before
    this function existed:

        seed                 12 scopes, missing 4 that source requires
                             (drive.readonly, gmail.readonly,
                              calendar.readonly, admin.directory.group.readonly)
        migrate_source_full  15 scopes, missing 6 that source requires
        target_provision      7 scopes, missing 8

    A tenant set up by seeding therefore came out migrate-*incapable* by
    construction: the seed line grants what the seeder writes with, and the
    four read-only scopes it omits are exactly the ones only a migration
    reads with. That is not hypothetical -- a live source tenant granted
    from the seed line failed its migration on the missing `drive.readonly`
    with a bare `unauthorized_client` naming neither tenant nor scope.

    Widening rather than replacing is deliberate: each line's own union
    still contributes (it covers toggles `required_scopes` does not model),
    and a console grant is monotonic -- authorising a scope nobody requests
    costs nothing, while omitting one fails the entire token exchange. The
    Admin Console also replaces the whole line on every edit and re-triggers
    propagation for the whole grant, so one line that covers seeding *and*
    migration is strictly better than two that each need re-pasting.

    Enforced by tests/test_scope_guard.py, not by convention -- convention
    is what produced the drift.
    """
    import verify_scopes

    # Scopes worth GRANTING but deliberately never REQUIRED.
    #
    # The asymmetry is the point. A console grant is monotonic -- authorising
    # a scope nobody requests costs nothing -- but a scope in the code's own
    # request list that the console has not authorised fails the ENTIRE token
    # exchange, so every migration on every tenant that had not re-pasted
    # would break. These therefore ride along on the paste line, and the
    # features behind them degrade to "not available" until it is pasted.
    optional = verify_scopes.OPTIONAL_SCOPES

    def _widen(entry: dict, side: str) -> None:
        try:
            need = set(verify_scopes.required_scopes(st, side)) | optional
        except Exception:      # noqa: BLE001 - never break /api/dwd
            logging.getLogger(core.__name__).debug("ignored an error", exc_info=True)
            return
        have = set(entry.get("scope_list") or [])
        if not have:
            have = {x.strip() for x in (entry.get("scopes") or "").split(",")
                    if x.strip()}
        merged = sorted(have | need)
        entry["scopes"] = ",".join(merged)
        entry["scope_list"] = merged
        if "combined_list" in entry or "combined" in entry:
            combined = sorted(set(entry.get("combined_list") or []) | set(merged))
            entry["combined"] = ",".join(combined)
            entry["combined_list"] = combined

    for t in out.get("tenants", []):
        _widen(t, t.get("side") or t.get("tenant") or "source")
    for key, side in (("migrate_source_full", "source"),
                      ("migrate_target_full", "target"),
                      ("target_provision", "target"),
                      # The seeder writes into the source tenant, and shares
                      # that tenant's console entry unless a dedicated
                      # SEED_SA_KEY exists -- so it is the source side that
                      # has to end up complete.
                      ("seed", "source")):
        entry = out.get(key)
        if isinstance(entry, dict) and entry:
            _widen(entry, side)
        elif isinstance(entry, list) and entry:
            wrapper = {"scope_list": entry}
            _widen(wrapper, side)
            out[key] = wrapper["scope_list"]
        elif isinstance(entry, str) and entry:
            wrapper = {"scopes": entry}
            _widen(wrapper, side)
            out[key] = wrapper["scopes"]
    return out


def scope_diagnosis(tenant: str) -> dict:
    """
    Which scope, exactly, is not authorised -- for a tenant whose combined
    request fails.

    A single unauthorised (or not-yet-propagated) scope fails the *entire*
    combined token request with the same generic unauthorized_client error,
    whatever else in that request is fine. Diagnosing which one requires
    minting a separate token per scope and checking each in isolation --
    this was done live, more than once, over SSH by hand before this
    existed. This is that same bisection, as a button instead of a manual
    session.

    Deliberately explicit-trigger only (POST /api/scope_diagnosis), never
    on a poll path: bisecting N scopes is N+1 live token mints against
    Google, the same "no live API call on a poll loop" rule
    webui_spa.py's module docstring states for exactly this reason.
    """
    from config import Settings, source_scopes, target_scopes

    st = Settings()
    if tenant == "source":
        key, admin = st.source_sa_key, st.source_admin
        scopes, domain = source_scopes(st), st.source_domain
    elif tenant == "target":
        key, admin = st.target_sa_key, st.target_admin
        scopes, domain = target_scopes(st), st.target_domain
    else:
        return {"tenant": tenant, "error": "tenant must be 'source' or 'target'"}

    result: dict = {"tenant": tenant, "domain": domain, "admin": admin,
                    "combined_ok": False, "error": "", "scopes": []}
    if not admin:
        result["error"] = f"no admin configured for {tenant} (set it in step 2)"
        return result
    if not (key and os.path.isfile(key)):
        result["error"] = f"no key file for {tenant} yet"
        return result

    def _try(scope_list: list[str]) -> tuple[bool, str]:
        try:
            from google.auth.transport.requests import Request
            from google.oauth2 import service_account

            creds = service_account.Credentials.from_service_account_file(
                key, scopes=scope_list).with_subject(admin)
            creds.refresh(Request())
            return True, ""
        except Exception as exc:  # noqa: BLE001 - reporting the failure is the point
            return False, str(exc)[:200]

    ok, err = _try(scopes)
    result["combined_ok"] = ok
    if ok:
        result["scopes"] = [{"scope": s, "ok": True} for s in scopes]
        return result

    # Only bisect on failure -- a passing combined check already answers
    # the question for every scope in it, at 1/N the cost.
    result["error"] = err
    for s in scopes:
        s_ok, s_err = _try([s])
        result["scopes"].append({"scope": s, "ok": s_ok, "error": "" if s_ok else s_err})
    return result
