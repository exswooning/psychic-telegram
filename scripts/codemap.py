#!/usr/bin/env python3
"""Write docs/CODEMAP.md: every module, script and page in the repo with what it does, read from the code itself
(module docstring, else the first comment), its size, and whether it runs on its own. Re-run after adding or renaming
a module: `python3 scripts/codemap.py`. tests/test_codemap_is_current.py fails when a module is missing from the map.
"""
from __future__ import annotations

import ast
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "docs", "CODEMAP.md")

# Area by name: the first pattern that matches wins. Order matters (campaign_ before the generic ones).
AREAS = [
    ("Engines (the migration itself)", r"^(drive_engine|gmail_engine|calendar_engine|contacts_engine|tasks_engine|chat_engine|"
     r"keep_engine|groups_engine|shared_drives|shared_contacts|vault_import|native_api|native_styles|native_repair|"
     r"native_fidelity|link_rewrite|link_transfer|calendar_resources|migration_comments|office_strip|split_mail|"
     r"external_shares|external_sharing|external_access|resource_keys|sso|user_profiles|transfer_policy|copy_resolution)\.py$"),
    ("Run orchestration (main.py and what it drives)", r"^(main|config|db|auth|resilience|resources|phases|run_phases|"
     r"progress|migration_progress|job_admission|job_queue|job_supervisor|job_exit|metrics|memtrace|failpoints|"
     r"pagination|sampler|scope|scope_filter|scope_guard|fidelity|providers|ledger_keys|ledger_verify|claim_policy|"
     r"user_claims|identity|preflight|start_checks|readiness|readiness_report|tenant_capacity|hourly_delta|"
     r"background_delta|scheduled_runs|phase_binding|move_probe|move_back|undo_migration|inventory|discovery|"
     r"scan_report|scan_vs_seed|tenant_inventory|tenant_follow|cutover_readiness)\.py$"),
    ("Verification, tally and parity", r"^(verify|verify_sample|verify_resilience|verify_gmail_quota|verification_\w+|"
     r"tally|tenant_verify|parity_\w+|fidelity_audit|form_deep_check|mail_\w+|migration_checks|migration_acceptance|"
     r"coverage_audit|chat_coverage|sharing_report|acl_audit|check_\w+|benchmarks|benchmark_\w+|ab_transfer|"
     r"regression|test_report|known_differences|ui_check|sample_budget)\.py$"),
    ("Repair and known issues", r"^(repair\w*|finding_repairs|known_issues|resolve_failures|retry_failed|"
     r"error_resolution\w*|acl_repair|acl_reconcile|form_relink|form_editor|draft_recovery|cleanup_\w+|reset_drive_ledger|"
     r"pass_retry|copy_safety|domain_rename)\.py$"),
    ("Mirror (keeping a target in step)", r"^(mirror\w*)\.py$"),
    ("Google DMS (bulk mail)", r"^(dms_\w+|wipe_dms_mail)\.py$"),
    ("Watching, incidents, reports", r"^(run_watch|run_report|report_pdf|run_digest|run_status|simple_status|"
     r"incidents|incident_worker|oversight|housekeeping|notify|autopilot|next_actions|ai_diagnostics|"
     r"local_diagnostics|parity_loop|source_guard|audit_retention|sniff)\.py$"),
    ("Campaigns (fableplan2 synthetic tests)", r"^(campaign\w*|sandbox_campaign|candidate_\w+|netdrop)\.py$"),
    ("Control plane, accounts, UI back ends", r"^(api_server|webui|webui_spa|console|accounts_auth|account_\w+|"
     r"control_plane_db|totp|deadman|join_codes|setup_notices|approve_setup_notices|wizard|admin_secrets|"
     r"oauth_store|signin_challenge|reconnect_pack|workspace_configuration|lifecycle|teardown_tenant|"
     r"remove_tenant_setup|manage_account|domain_guard|tui)\.py$"),
    ("Tenant setup (Cloud project, DWD, keys)", r"^(full_setup|provision\w*|dwd_helper|gcloud_\w+|verify_scopes|"
     r"separate_credentials|ensure_apis|project_creation|repair_console_setup|bootstrap_gcp|dwd_\w+)\.py$"),
    ("Seeding and resets (sandbox only)", r"^(seed_\w+|reset_target|wipe_target|wipe_tenant|check_seed)\.py$"),
    ("Boxes, nodes, deploys", r"^(deploy_remote|host_ops|fleet_agent|node_agent|export_node_config|vps_connect|"
     r"backup_db|contract_probe|source_attack_probe)\.py$"),
]
OTHER = "Other"


def purpose(path: str) -> tuple[str, bool]:
    """(first sentence of the module docstring or first comment, runs on its own)."""
    try:
        src = open(path, encoding="utf-8", errors="replace").read()
    except OSError:
        return "", False
    runnable = "__main__" in src or src.startswith("#!")
    text = ""
    if path.endswith(".py"):
        try:
            text = ast.get_docstring(ast.parse(src)) or ""
        except SyntaxError:
            text = ""
    if not text:
        for line in src.splitlines()[:25]:
            s = line.strip()
            if s.startswith(("#!", "# -*-", "#!/", "// @ts", "import ", "from ")) or not s:
                continue
            if s.startswith(("#", "//", "/*", "*", '"""')):
                text = re.sub(r"^(#+|//+|/\*+|\*+|\"\"\")\s*", "", s)
                if text:
                    break
            else:
                break
    text = " ".join(text.split())
    # A title line ("main.py =======", "scan_vs_seed.py -- ") says the file's name, not what it does.
    text = re.sub(r"^[\w/.-]+\.(py|sh|tsx)\s*(=+|-{2,}|—|:)?\s*", "", text)
    m = re.match(r"(.{20,}?[.!?])(\s|$)", text)
    first = (m.group(1) if m else text)[:220]
    return first, runnable


def lines(path: str) -> int:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def area_of(name: str) -> str:
    for title, pat in AREAS:
        if re.match(pat, name):
            return title
    return OTHER


def modules() -> list[str]:
    return sorted(f for f in os.listdir(ROOT) if f.endswith(".py") and not f.startswith("._"))


def build() -> str:
    out = ["# Code map", "",
           "Generated by `python3 scripts/codemap.py` from the code itself (each module's docstring, else its first "
           "comment). Do not hand-edit the tables: fix the module's docstring and re-run. The *why* behind the "
           "architecture is in [CODE_GUIDE.md](CODE_GUIDE.md) and the root CLAUDE.md; this file is the *where*.", "",
           "`run` = has a command-line entry (`__main__` or a shebang).", ""]
    groups: dict[str, list] = {}
    for f in modules():
        p = os.path.join(ROOT, f)
        doc, run = purpose(p)
        groups.setdefault(area_of(f), []).append((f, lines(p), run, doc))
    order = [t for t, _ in AREAS] + [OTHER]
    total = sum(len(v) for v in groups.values())
    out += [f"## Python modules at the repo root ({total})", ""]
    for title in order:
        rows = groups.get(title)
        if not rows:
            continue
        out += [f"### {title} ({len(rows)})", "", "| module | lines | run | what it does |", "|---|---:|:-:|---|"]
        for f, n, run, doc in rows:
            out.append(f"| `{f}` | {n:,} | {'run' if run else ''} | {doc.replace('|', '/') or '*(no docstring)*'} |")
        out.append("")
    for title, folder, pat in (("Seeder (data-generator/)", "data-generator", r"^(?!test_).+\.py$"),
                               ("Job monitor (monitor/)", "monitor", r".+\.(py|sh|md)$"),
                               ("Shell scripts (repo root)", ".", r".+\.sh$"),
                               ("Web UI pages (migration-webui/src/pages/)", "migration-webui/src/pages",
                                r"^(?!.*\.test\.).+\.tsx$"),
                               ("systemd units (systemd/)", "systemd", r".+\.(service|timer)$")):
        d = os.path.join(ROOT, folder)
        if not os.path.isdir(d):
            continue
        files = sorted(f for f in os.listdir(d) if re.match(pat, f) and not f.startswith("._"))
        if not files:
            continue
        out += [f"## {title} ({len(files)})", "", "| file | lines | what it does |", "|---|---:|---|"]
        for f in files:
            p = os.path.join(d, f)
            doc, _ = purpose(p)
            out.append(f"| `{f}` | {lines(p):,} | {doc.replace('|', '/') or '*(no description)*'} |")
        out.append("")
    tests = [f for f in os.listdir(os.path.join(ROOT, "tests")) if f.startswith("test_") and f.endswith(".py")]
    out += ["## Tests", "", f"{len(tests)} files under `tests/` (run: `.venv/bin/python -m pytest tests/ -q`), plus the "
            "seeder's own under `data-generator/` (separate conftest). A test file is usually named after the "
            "behaviour it pins, not the module; `grep -l <module> tests/` finds a module's tests.", ""]
    out += history_sections()
    missing = [f for rows in groups.values() for f, _, _, doc in rows if not doc]
    if missing:
        out += [f"## Modules with no docstring ({len(missing)})", "",
                "Their row says nothing until one is written: " + ", ".join(f"`{m}`" for m in missing), ""]
    return "\n".join(out) + "\n"


def _git(*args) -> str:
    import subprocess
    r = subprocess.run(["git", "-C", ROOT, *args], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


def _log(*args) -> list[tuple[str, str, str, list[tuple[str, str]]]]:
    """(sha, date, subject, [(status, path)]) per commit, newest first."""
    out, cur = [], None
    for line in _git("log", "--format=@%h|%ad|%s", "--date=short", "--name-status", "--no-renames", *args).splitlines():
        if line.startswith("@"):
            sha, date, subj = line[1:].split("|", 2)
            cur = (sha, date, subj, [])
            out.append(cur)
        elif line.strip() and cur is not None:
            st, _, path = line.partition("\t")
            cur[3].append((st[:1], path))
    return out


def history_sections() -> list[str]:
    """Each root module's history from git (this branch), the modules that no longer exist (any branch), and the
    work other branches hold that this one does not. Git holds the same history GitHub does."""
    if not _git("rev-parse", "HEAD"):
        return []
    per: dict[str, list] = {}
    for sha, date, subj, files in _log("--", "*.py"):
        for st, path in files:
            if "/" not in path and path.endswith(".py"):
                per.setdefault(path, []).append((date, sha, subj, st))
    out = ["## History of each module (git, this branch)", "",
           f"From `git log` at generation time ({_git('log', '-1', '--format=%h %ad', '--date=short').strip()}); "
           "`git log --follow -- <module>` gives the whole story of one.", "",
           "| module | created | how it began | last change | commits |", "|---|---|---|---|---:|"]
    for m in modules():
        h = per.get(m, [])
        if not h:
            out.append(f"| `{m}` | | *(not committed)* | | 0 |")
            continue
        first, last = h[-1], h[0]
        out.append(f"| `{m}` | {first[0]} | {first[2][:110].replace('|', '/')} ({first[1]}) | {last[0]} | {len(h)} |")
    out.append("")
    gone: dict[str, tuple] = {}
    for sha, date, subj, files in _log("--all", "--diff-filter=D", "--", "*.py"):
        for st, path in files:
            if "/" not in path and path not in gone and not os.path.exists(os.path.join(ROOT, path)):
                gone[path] = (date, sha, subj)
    if gone:
        out += [f"## Modules that no longer exist ({len(gone)})", "",
                "Read an old one with `git show <commit>~1:<module>`.", "",
                "| module | deleted | by |", "|---|---|---|"]
        for m, (date, sha, subj) in sorted(gone.items()):
            out.append(f"| `{m}` | {date} | {subj[:110].replace('|', '/')} ({sha}) |")
        out.append("")
    rows = []
    for b in _git("branch", "-r", "--format=%(refname:short)").split():
        if b.endswith("/HEAD") or "/" not in b:
            continue
        for line in _git("cherry", "HEAD", b).splitlines():
            sign, sha = line.split()[:2]
            if sign == "+":
                rows.append((b, _git("log", "-1", "--format=%ad|%s", "--date=short", sha).strip(), sha[:7]))
    if rows:
        out += [f"## Work on other branches that is not on this one ({len(rows)} commit(s))", "",
                "`git cherry HEAD <branch>` says '+': no equivalent change here. Some may be superseded by later work; "
                "read before merging.", "", "| branch | date | commit |", "|---|---|---|"]
        for b, info, sha in sorted(rows, key=lambda r: r[1], reverse=True):
            date, _, subj = info.partition("|")
            only = sorted(p for _s, p in (_log("-1", sha)[0][3] if _log("-1", sha) else [])
                          if "/" not in p and p.endswith(".py") and not os.path.exists(os.path.join(ROOT, p)))
            extra = f" -- adds {', '.join('`' + x + '`' for x in only)}" if only else ""
            out.append(f"| `{b}` | {date} | {subj[:110].replace('|', '/')} ({sha}){extra} |")
        out.append("")
    return out


if __name__ == "__main__":
    if "--check" in sys.argv:
        current = open(OUT, encoding="utf-8").read() if os.path.exists(OUT) else ""
        listed = set(re.findall(r"^\| `([^`]+\.py)` \|", current, re.M))
        absent = [m for m in modules() if m not in listed]
        print("missing from docs/CODEMAP.md:", ", ".join(absent) if absent else "none")
        sys.exit(1 if absent else 0)
    text = build()
    with open(OUT, "w", encoding="utf-8") as fh:
        fh.write(text)
    print(f"wrote {OUT}: {text.count(chr(10))} lines")
