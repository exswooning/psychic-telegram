"""Small guards for paginated APIs that can repeat a nextPageToken."""
import domain_guard


def as_called_now(permissions: list) -> list:
    """Whom an item is shared with, each by the address the ledger has for them since a domain switch (lesson 284)."""
    return [{**p, "emailAddress": domain_guard.since_switch(p["emailAddress"], "target")} if p.get("emailAddress") else p
            for p in permissions]


def every_permission(fetch) -> list:
    """All of a file's permissions. `fetch(token)` is one permissions.list with nextPageToken in its fields: on a
    shared-drive item Google returns at most 100 a page, and a grant past them read as removed (lesson 160).

    Not those with the view "metadata": whom the folder above a closed one lets in is listed as its reader, and may see
    that it is there, not open it. Given on as a share, it would open it (lesson 256)."""
    out, token, seen = [], None, set()
    while True:
        r = fetch(token)
        out += as_called_now([p for p in r.get("permissions", []) if p.get("view") != "metadata"])
        token = next_page_token(r, token, seen, "Drive permissions")
        if not token:
            return out


def next_page_token(response: dict, current: str | None, seen: set[str], operation: str) -> str | None:
    token = response.get("nextPageToken")
    if not token:
        return None
    if token == current or token in seen:
        raise RuntimeError(f"{operation} repeated a page token")
    seen.add(token)
    return token
