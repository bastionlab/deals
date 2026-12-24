"""Per-portal health for all three hunters (deals, flats, jobs), in the shared deals.db.

One row per (hunter, source): when it last answered, when it last failed and since when it has
done nothing but fail. A source that has only failed (errors or "parsed 0 ads") for PAUSE_AFTER
is paused: it is tried once every RETRY_PAUSED instead of every poll, until one try works.
"Last new item" is not tracked here: it comes from the hunter's own table (first_seen_at).
"""
from __future__ import annotations

import time

from .db import connect

PAUSE_AFTER = 3 * 86400        # only failures this long -> paused
RETRY_PAUSED = 86400           # a paused source is still tried once a day

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_health (
    hunter        TEXT NOT NULL,
    source        TEXT NOT NULL,
    last_try      REAL,
    last_ok       REAL,
    last_error    TEXT,
    last_error_at REAL,
    fail_since    REAL,            -- first failure of the current run of failures; NULL = last try worked
    PRIMARY KEY (hunter, source)
);
"""
# where each hunter keeps its items, for "last new item"
ITEMS = {"deals": "listings", "flats": "flats", "jobs": "jobs"}

_ready = False


def _init(con) -> None:
    global _ready
    if not _ready:
        con.executescript(SCHEMA)
        _ready = True


def ok(hunter: str, source: str, found: bool = True) -> None:
    """One try of this source worked. found=False is a page that says "no results": the site
    answered, but that alone does not end a run of failures (a blocked site still says that now and then)."""
    now = time.time()
    with connect() as con:
        _init(con)
        con.execute(f"""INSERT INTO source_health (hunter, source, last_try, last_ok) VALUES (?,?,?,?)
                       ON CONFLICT(hunter, source) DO UPDATE SET last_try=excluded.last_try,
                         last_ok=excluded.last_ok{", fail_since=NULL" if found else ""}""",
                    (hunter, source, now, now))


def fail(hunter: str, source: str, error: str) -> None:
    """One try failed. A first failure with no row yet counts from the source's last new item when
    the hunter's other sources found something in the last day (so it was running and this one was
    not delivering): a portal that was already dead before this table existed does not start from zero."""
    now = time.time()
    with connect() as con:
        _init(con)
        since = now
        if (not con.execute("SELECT 1 FROM source_health WHERE hunter=? AND source=?", (hunter, source)).fetchone()
                and (table := ITEMS.get(hunter))):
            mine = con.execute(f"SELECT MAX(first_seen_at) FROM {table} WHERE source=?", (source,)).fetchone()[0]
            others = con.execute(f"SELECT MAX(first_seen_at) FROM {table} WHERE source!=?", (source,)).fetchone()[0]
            if mine and others and others > now - 86400:
                since = min(now, mine)
        con.execute("""INSERT INTO source_health (hunter, source, last_try, last_error, last_error_at, fail_since)
                       VALUES (?,?,?,?,?,?)
                       ON CONFLICT(hunter, source) DO UPDATE SET last_try=excluded.last_try,
                         last_error=excluded.last_error, last_error_at=excluded.last_error_at,
                         fail_since=COALESCE(source_health.fail_since, excluded.fail_since)""",
                    (hunter, source, now, str(error)[:200], now, since))


def _paused(row, now: float) -> bool:
    return bool(row and row["fail_since"] and now - row["fail_since"] >= PAUSE_AFTER)


def skip(hunter: str, source: str) -> bool:
    """True while a paused source is not due for its daily try."""
    now = time.time()
    with connect() as con:
        _init(con)
        row = con.execute("SELECT * FROM source_health WHERE hunter=? AND source=?", (hunter, source)).fetchone()
    return _paused(row, now) and now - (row["last_try"] or 0) < RETRY_PAUSED


def summary(hunter: str, sources: list[str] | None = None, used: set[str] | None = None,
            labels: dict[str, str] | None = None, pausable: set[str] | None = None) -> list[dict]:
    """One entry per source: state ok | failing | paused | idle (no enabled search uses it, or never tried).
    Only sources in `pausable` (default: all) can read as paused; the rest keep being polled and read failing."""
    now = time.time()
    with connect() as con:
        _init(con)
        rows = {r["source"]: dict(r) for r in con.execute(
            "SELECT * FROM source_health WHERE hunter=?", (hunter,))}
        new = {}
        if (table := ITEMS.get(hunter)):
            new = {r[0]: r[1] for r in con.execute(f"SELECT source, MAX(first_seen_at) FROM {table} GROUP BY source")}
    keys = list(dict.fromkeys([*(sources or []), *rows]))
    out = []
    for k in keys:
        r = rows.get(k) or {}
        if used is not None and k not in used:
            state = "idle"
        elif _paused(r, now) and (pausable is None or k in pausable):
            state = "paused"
        elif r.get("fail_since"):
            state = "failing"
        elif r.get("last_ok"):
            state = "ok"
        else:
            state = "idle"
        out.append({
            "id": k, "label": (labels or {}).get(k, k), "state": state,
            "last_new": new.get(k), "last_ok": r.get("last_ok"), "last_try": r.get("last_try"),
            "last_error": r.get("last_error") if r.get("fail_since") else None,
            "last_error_at": r.get("last_error_at"), "fail_since": r.get("fail_since"),
        })
    return out
