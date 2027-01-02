"""The whole source of a server split by concern (16 Dec 2026): api_server.py and the api_routes_* modules it imports,
webui.py and its webui_* modules. A test that reads a server as text reads all of it, in import order."""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def files(name: str) -> list:
    """The server's file, then each module it imports with `import <name>-module  # noqa` where its section was."""
    main = os.path.join(ROOT, f"{name}.py")
    text = open(main, encoding="utf-8").read()
    prefix = "api_routes_" if name == "api_server" else f"{name}_"
    mods = re.findall(rf"^import ({prefix}\w+)  # noqa", text, flags=re.M)
    return [main] + [os.path.join(ROOT, f"{m}.py") for m in mods]


_CORE = re.compile(r"\bcore\.(?=\w)")  # the split's `import <server> as core` alias; not in the logical source


def source(name: str) -> str:
    """The whole logical source, with the split's `core.` cross-reference alias removed."""
    return _CORE.sub("", "\n".join(open(f, encoding="utf-8").read() for f in files(name)))
