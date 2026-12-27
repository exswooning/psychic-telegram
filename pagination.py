"""Small guards for paginated APIs that can repeat a nextPageToken."""


def every_permission(fetch) -> list:
    """All of a file's permissions. `fetch(token)` is one permissions.list with nextPageToken in its fields: on a
    shared-drive item Google returns at most 100 a page, and a grant past them read as removed (lesson 160)."""
    out, token, seen = [], None, set()
    while True:
        r = fetch(token)
        out += r.get("permissions", [])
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
