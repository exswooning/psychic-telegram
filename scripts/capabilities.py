#!/usr/bin/env python3
"""Write docs/CAPABILITIES.md: everything Bitport can be told to do, read from the code itself -- every menu page,
every API endpoint (with the permission it needs), every command-line tool and its flags, every environment setting
and its default. CODEMAP.md says where each module is; this says what can be done with them. Re-run after adding a
route, a flag, a setting or a page: `python3 scripts/capabilities.py`. tests/test_capabilities_is_current.py fails
when the file is stale, so a context reset always finds the current answer here.
"""
from __future__ import annotations

import ast
import glob
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "docs", "CAPABILITIES.md")
METHODS = {"get", "post", "put", "delete", "patch", "websocket"}


def _first_line(doc: str | None, limit: int = 150) -> str:
    s = " ".join((doc or "").strip().split("\n\n")[0].split())
    s = s.replace("|", "\\|")
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _parse(path: str) -> ast.Module | None:
    try:
        return ast.parse(open(path, encoding="utf-8", errors="replace").read())
    except SyntaxError:
        return None


def _rel(path: str) -> str:
    return os.path.relpath(path, ROOT)


def ui_pages() -> list[str]:
    layout = open(os.path.join(ROOT, "migration-webui/src/components/Layout.tsx"), encoding="utf-8").read()
    app = open(os.path.join(ROOT, "migration-webui/src/App.tsx"), encoding="utf-8").read()
    routes = dict(re.findall(r'<Route path="([^"]+)" element=\{[^}]*?<(\w+)', app))
    out = ["| menu group | page | path | component |", "|---|---|---|---|"]
    seen = set()
    for path, label, group in re.findall(r"\{\s*path: '([^']+)', label: '([^']+)'.*?group: '([^']+)'", layout):
        if path in seen:
            continue
        seen.add(path)
        out.append(f"| {group} | {label} | `{path}` | {routes.get(path, '')} |")
    hidden = sorted(p for p in routes if p not in seen and p not in ("*", "/login", "/signup"))
    out.append("")
    out.append("Routes with no menu entry (reached by a link, or a redirect): " + ", ".join(f"`{p}`" for p in hidden))
    return out


def api_routes() -> list[str]:
    out = ["| method | path | needs | file | what it does |", "|---|---|---|---|---|"]
    rows = []
    for path in [os.path.join(ROOT, "api_server.py")] + sorted(glob.glob(os.path.join(ROOT, "api_routes_*.py"))):
        tree = _parse(path)
        if tree is None:
            continue
        src = open(path, encoding="utf-8", errors="replace").read()
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in fn.decorator_list:
                if (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr in METHODS
                        and dec.args and isinstance(dec.args[0], ast.Constant)):
                    body = ast.get_source_segment(src, fn) or ""
                    gate = re.search(r"_gated\([^\"']*f?[\"']([a-z_.{}-]+)[\"']", body)
                    needs = gate.group(1) if gate else next(
                        (role for role in ("superadmin", "admin", "reader", "login") if f"require_{role}(" in body),
                        "node token" if "node_auth" in body else "")
                    rows.append((dec.args[0].value, dec.func.attr.upper(), needs, _rel(path),
                                 _first_line(ast.get_docstring(fn)) or fn.name))
    for p, m, needs, f, doc in sorted(rows):
        out.append(f"| {m} | `{p}` | {needs} | {f} | {doc} |")
    return [f"{len(rows)} endpoints. `needs` is the gated action (RBAC, a reason, an audit line) or superadmin; "
            "blank = any signed-in user of that account.", ""] + out


def cli_tools() -> list[str]:
    out = []
    files = sorted(glob.glob(os.path.join(ROOT, "*.py")) + glob.glob(os.path.join(ROOT, "scripts", "**", "*.py"),
                                                                    recursive=True))
    for path in files:
        src = open(path, encoding="utf-8", errors="replace").read()
        if "__main__" not in src or "add_argument" not in src:
            continue
        tree = _parse(path)
        if tree is None:
            continue
        flags = []
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "add_argument"
                    and node.args and isinstance(node.args[0], ast.Constant)):
                names = "/".join(a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str))
                help_ = next((k.value.value for k in node.keywords if k.arg == "help"
                              and isinstance(k.value, ast.Constant)), "")
                flags.append(f"`{names}`" + (f" {_first_line(help_, 70)}" if help_ else ""))
        if flags:
            out.append(f"- **{_rel(path)}** -- {_first_line(ast.get_docstring(tree), 140)}")
            out.append("  " + "; ".join(flags))
    return out


def settings() -> list[str]:
    found: dict[str, dict] = {}
    for path in sorted(glob.glob(os.path.join(ROOT, "*.py"))):
        tree = _parse(path)
        if tree is None:
            continue
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)):
                continue
            f = node.func
            is_env = (isinstance(f, ast.Attribute) and (f.attr == "getenv" or (
                f.attr == "get" and isinstance(f.value, ast.Attribute) and f.value.attr == "environ")))
            if not is_env:
                continue
            name = node.args[0].value
            default = ""
            if len(node.args) > 1:
                d = node.args[1]
                default = repr(d.value) if isinstance(d, ast.Constant) else "(computed)"
            e = found.setdefault(name, {"default": default, "files": set()})
            e["files"].add(os.path.basename(path))
            if not e["default"] and default:
                e["default"] = default
    out = ["| setting | default | read in |", "|---|---|---|"]
    for name in sorted(found):
        d = found[name]["default"].replace("|", "\\|")
        if len(d) > 60:
            d = d[:59] + "…"
        files = sorted(found[name]["files"])
        shown = ", ".join(files[:4]) + (f" +{len(files) - 4}" if len(files) > 4 else "")
        out.append(f"| `{name}` | {d} | {shown} |")
    return [f"{len(found)} settings read from the environment (root modules). An empty default means unset unless "
            "the systemd unit or `/etc/bitport/*.env` sets it.", ""] + out


def build() -> str:
    parts = [
        "# Capabilities",
        "",
        "Generated by `python3 scripts/capabilities.py` from the code itself. Do not hand-edit: fix the docstring, "
        "flag help or page and re-run. This is *what Bitport can be told to do*; [CODEMAP.md](CODEMAP.md) is *where* "
        "each module is and [CODE_GUIDE.md](CODE_GUIDE.md) is *why*. Before building something, grep this file: it "
        "probably exists.",
        "",
        "## Web UI pages", "", *ui_pages(), "",
        "## API endpoints (api_server.py + api_routes_*.py, port 8090, `/api/v2`)", "", *api_routes(), "",
        "## Command-line tools and their flags", "", *cli_tools(), "",
        "## Settings (environment variables)", "", *settings(), "",
    ]
    return "\n".join(parts)


if __name__ == "__main__":
    text = build()
    if "--check" in sys.argv:
        current = open(OUT, encoding="utf-8").read() if os.path.exists(OUT) else ""
        if current != text:
            print("docs/CAPABILITIES.md is stale: re-run python3 scripts/capabilities.py")
            sys.exit(1)
        sys.exit(0)
    with open(OUT, "w", encoding="utf-8") as fh:
        fh.write(text)
    print(f"wrote {OUT}: {len(text):,} chars")
