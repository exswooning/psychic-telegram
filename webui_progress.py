"""A seed job's numeric progress (moved out of webui.py by concern, 16 Dec 2026).

Functions only: classes and state stay in webui and every one of its names is reached through `core`, so a test
that monkeypatches webui still reaches them. Imported by webui where this section was."""
from __future__ import annotations


import webui as core


def _pct(done: int, total: int) -> float:
    """Percentage, keeping the part that whole numbers throw away.

    round() to an integer reports the first finished user of two hundred as
    0% -- work completed, progress none, for as long as it takes the second
    one to land. On a run whose users take seventy-five minutes each that is
    an hour and a quarter of a page saying nothing happened.

    Two decimals is the resolution at which one item of ten thousand still
    moves the number, and no more: a percentage with six decimals is not
    more honest, only harder to read.
    """
    if total <= 0:
        return 0.0
    return round(min(done, total) / total * 100, 2)


def _current_phase(lines: list[str]) -> list[str]:
    """Only the newest phase's output.

    _counter_progress_pct takes the highest [done/total] it can see. Across
    a two-phase transcript that is the FINISHED phase's own [200/200]: live,
    a chained reset-then-seed job showed 100% and "ETA 0s" while the seed
    underneath it had finished nobody at all, 16 minutes in. Progress means
    progress through the phase that is actually running.
    """
    start = 0
    for i, ln in enumerate(lines):
        if core._PHASE_START_RE.match(ln) or "verify + repair dispatched for " in ln:
            start = i
    return lines[start:] if start else lines


def _counter_progress_pct(lines: list[str]) -> int | None:
    """Highest [done/total] seen, as a percentage. None if nothing counts.

    Highest rather than last: the lines arrive in completion order from a
    thread pool, so the newest line is not reliably the largest.
    """
    best = None
    for ln in lines:
        for m in core._COUNTER_RE.finditer(ln):
            done, total = int(m.group(1)), int(m.group(2))
            if total <= 0:
                continue
            pct = core._pct(done, total)
            best = pct if best is None else max(best, pct)
    return best


def _seed_job_pct(lines: list[str]) -> float | None:
    """How far through ITS OWN work this seed is, from its newest heartbeat --
    not users finished, which a one-user seed reads as 0% for all 38 minutes of a
    30 GB run. Content steps (one per service per user, a total known before the
    run starts) while any remain; then the fill in bytes, but only once every
    user's fill is planned -- before that the planned total is still growing,
    and a share of a growing total is not progress. None when neither applies."""
    num = lambda x: float(x.replace(",", ""))      # noqa: E731
    for ln in reversed(lines):
        c, f = core._CONTENT_STEPS_RE.search(ln), core._FILL_BYTES_RE.search(ln)
        if not (c or f):
            continue
        if c and num(c.group(1)) < num(c.group(2)):
            return core._pct(int(num(c.group(1))), int(num(c.group(2))))
        if f and f.group(3) and num(f.group(3)) >= num(f.group(4)) and num(f.group(2)) > 0:
            return min(100.0, round(100 * num(f.group(1)) / num(f.group(2)), 2))
        return None
    return None


def _seed_progress_pct(lines: list[str]) -> int | None:
    """How far through the user list this seed has got, as a percentage.

    ATTEMPTED, not succeeded -- a failed user is still a user the run will
    not come back to, so it is progress through the list and it is what an
    ETA has to be built from. It is emphatically not a success rate: live, a
    run sat at 38% having finished nothing at all, every one of its 76
    attempts a failure. The callers that show this number show the finished
    and failed counts beside it for exactly that reason.
    """
    total = None
    for ln in lines:
        m = core._SEED_TOTAL_RE.match(ln)
        if m:
            total = int(m.group(1))
            break
    if not total:
        return None
    # Occurrences, not lines: an interleaved line can carry two records, and
    # counting it once loses the other.
    attempted = sum(len(core._SEED_DONE_RE.findall(ln)) + len(core._SEED_FAILED_RE.findall(ln))
                    for ln in lines)
    return core._pct(attempted, total)
