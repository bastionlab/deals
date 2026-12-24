"""The polling loop.

One global rate limiter, not one per search: how hard we hit Kleinanzeigen
must not depend on how many searches you happen to have saved. Searches are
served round-robin (oldest last_polled_at first), one request per keyword, so
with K keywords across all searches each URL refreshes every K * FETCH_MIN_INTERVAL
seconds.

After each search, one listing already in the feed is re-opened to see whether
it has sold (see `recheck`). Those requests share the same limiter, so they slow
the search refresh a little rather than adding a second stream of traffic.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time

import httpx

from . import ai, db, filters, health, notify, sources
from .config import (BROWSER_HEADERS, EMPTY_PARSE_ALERT_AFTER, FETCH_JITTER,
                     FETCH_MIN_INTERVAL, HTTP_TIMEOUT, NEW_SELLER_DAYS)
from .flats import poller as flats_poller
from .jobs import poller as jobs_poller
from .sources import kleinanzeigen as ka

log = logging.getLogger("poller")

HEADERS = BROWSER_HEADERS
MAX_NOTIFY_PER_FLUSH = 8
# An ad counts as new if it was posted within this window. Comparing ids against
# max_seen_id alone silently swallowed bumped ads and ads that only one of a
# search's keywords finds; record_match already guarantees each ad fires once.
FRESH_SECONDS = 24 * 3600
# Detail-page rechecks per search served. db.RECHECK_AFTER decides which are due;
# usually nothing is, and then this costs no request at all.
RECHECKS_PER_SEARCH = 1


class RateLimiter:
    """Global spacing with jitter, so the request pattern isn't metronomic."""

    def __init__(self, interval: float, jitter: float):
        self.interval = interval
        self.jitter = jitter
        self._next = 0.0
        # the flat hunter shares this limiter from its own task; without the lock
        # two waiters wake at the same instant and fire back to back
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            if now < self._next:
                await asyncio.sleep(self._next - now)
            spacing = self.interval * (1 + random.uniform(-self.jitter, self.jitter))
            self._next = time.monotonic() + spacing


class Backoff:
    """Shared across searches: a block is a property of the source, not a query."""

    def __init__(self) -> None:
        self.level = 0
        self.alerted = False
        self.until = 0.0     # monotonic; the other sources are skipped, not slept on, until then

    def penalty(self) -> float:
        return 0.0 if self.level == 0 else min(300.0, 15.0 * 2 ** (self.level - 1))

    def hit(self) -> None:
        self.level = min(self.level + 1, 5)
        self.until = time.monotonic() + self.penalty()

    def ok(self) -> None:
        self.level = 0
        self.alerted = False


def _is_fresh(ad: dict, max_seen_id: int, now: float) -> bool:
    if ad.get("posted_at"):
        return ad["posted_at"] >= now - FRESH_SECONDS
    if ad["source"] != ka.SOURCE:
        return True          # ids of the other sites are not ordered; record_match makes each fire once
    return int(ad["source_id"]) > max_seen_id


# Per (search, source), in memory: a source that parses 0 ads several polls in a row, and
# the last error of each source, so one source's success cannot hide another's failure.
_empty_streaks: dict[tuple[int, str], int] = {}
_errors: dict[int, dict[str, str]] = {}


def _note(row, source: str, error: str | None, max_seen_id: int | None = None,
          empty: bool = False) -> int:
    """Record one source's outcome on the search row. Returns Kleinanzeigen's stored empty streak
    (only Kleinanzeigen's lives in the DB; the others' streaks must not reset it)."""
    errs = _errors.setdefault(row["id"], {})
    if error:
        errs[source] = error
    else:
        errs.pop(source, None)
    text = "; ".join(v if k == ka.SOURCE and len(errs) == 1 else f"{k}: {v}"
                     for k, v in errs.items()) or None
    return db.update_search_state(row["id"], max_seen_id=max_seen_id, error=text,
                                  empty=empty if source == ka.SOURCE else None)


async def poll_search(client: httpx.AsyncClient, row, limiter: RateLimiter, backoff: Backoff,
                      keyword: str | None = None, source: str = ka.SOURCE) -> int:
    """Fetch page 1 of one search keyword from one source. Returns the number of listings queued for push."""
    spec = json.loads(row["spec"] or "{}")
    mod = sources.get(source)
    is_ka = source == ka.SOURCE
    seeding = row["max_seen_id"] == 0 if is_ka else not db.is_seeded(row["id"], source)
    now = time.time()

    try:
        ads = await mod.fetch(client, spec, keyword)
    except sources.SourceError as exc:
        _note(row, source, str(exc))
        if getattr(exc, "quiet", False):         # e.g. no API key: nothing to back off from or alert on
            log.debug("[%s|%s] %s", row["name"], source, exc)
            return 0
        health.fail("deals", source, str(exc))
        backoff.hit()
        log.warning("[%s|%s] %s", row["name"], source, exc)
        if is_ka and exc.status in (403, 429) and not backoff.alerted:   # side sources (Vinted, Shpock, ...) fail often: log only
            backoff.alerted = True
            await notify.alert(client, f"{mod.LABEL} answers with HTTP {exc.status}. "
                                       f"Polling backs off for a while.")
        return 0
    except httpx.HTTPError as exc:
        _note(row, source, f"fetch: {exc}")
        health.fail("deals", source, f"fetch: {exc}")
        backoff.hit()
        log.warning("[%s|%s] fetch failed: %s", row["name"], source, exc)
        return 0
    except Exception as exc:                       # a parser bug in one source stays in that source
        _note(row, source, f"parse: {exc!r}")
        health.fail("deals", source, f"parse: {exc!r}")
        log.exception("[%s|%s] source crashed", row["name"], source)
        return 0

    backoff.ok()

    if isinstance(ads, sources.NoResults):
        # The site itself says "no results": fine, nothing to alert on.
        _note(row, source, None, empty=False)
        _empty_streaks.pop((row["id"], source), None)
        health.ok("deals", source, found=False)
        log.debug("[%s|%s] no results", row["name"], source)
        return 0

    if not ads:
        # 200 OK with zero ads is the signature of a markup change, and it is
        # exactly the failure that would otherwise go unnoticed for weeks.
        streak = _note(row, source, "parsed 0 ads", empty=True)
        if not is_ka:
            streak = _empty_streaks[(row["id"], source)] = _empty_streaks.get((row["id"], source), 0) + 1
        health.fail("deals", source, "parsed 0 ads")
        # the first few say it loudly; after that one line per 100 polls is enough
        lvl = logging.ERROR if streak <= EMPTY_PARSE_ALERT_AFTER or streak % 100 == 0 else logging.DEBUG
        log.log(lvl, "[%s|%s] parsed 0 ads (streak %d)", row["name"], source, streak)
        if is_ka and streak == EMPTY_PARSE_ALERT_AFTER:
            await notify.alert(client, f"Search \"{row['name']}\" got 0 ads from {mod.LABEL} "
                                       f"{streak} times in a row. The page layout probably changed.")
        return 0
    _empty_streaks.pop((row["id"], source), None)
    health.ok("deals", source)

    max_id = row["max_seen_id"]
    candidates: list[tuple[dict, bool]] = []       # (listing, is_new_since_last_poll)
    dropped: dict[str, list] = {}                  # reason -> [count, first title]; the same ads come back every poll
    for ad in ads:
        ad_id = ad["source_id"]
        if is_ka:
            max_id = max(max_id, int(ad_id))
        db.upsert_listing(ad)                      # keep everything: phase 4 prices itself off this
        keep, reason = filters.check(ad, spec)
        if not keep:
            d = dropped.setdefault(reason, [0, ad["title"][:60]])
            d[0] += 1
            continue
        if not db.record_match(row["id"], ad["source"], ad["source_id"]):
            continue                               # already known for this search
        candidates.append((ad, not seeding and _is_fresh(ad, row["max_seen_id"], now)))

    for reason, (n, first) in dropped.items():     # one line per reason per poll, not per ad
        log.debug("[%s|%s] rule-dropped %d: %s (e.g. %s)", row["name"], source, n, reason, first)

    # The model only ever sees what survived the free filters, and only the
    # handful that are new -- usually zero, so most polls never call it at all.
    intent = (spec.get("intent") or "").strip()
    min_score = int(spec.get("min_score") or ai.DEFAULT_MIN_SCORE)
    verdicts = await ai.judge(client, intent, [a for a, _ in candidates]) if candidates else {}

    queued = rejected = suspicious = 0
    for ad, is_new in candidates:
        v = verdicts.get(ad["source_id"])
        ok = ai.passes(v, min_score)
        if intent:
            db.set_verdict(row["id"], ad["source"], ad["source_id"], v, ok)
        if not ok:
            db.mark_notified(row["id"], ad["source"], ad["source_id"])   # filtered, stay quiet
            rejected += 1
        elif is_new and not is_ka:
            queued += 1                            # no seller-age check for the other sites
        elif is_new:
            # one ad-page read before anything is pushed: phishers post from fresh accounts
            await open_ad(client, limiter, backoff, ad["source"], ad["source_id"], ad["url"])
            li = db.get_listing(ad["source"], ad["source_id"])
            if li and ka.is_new_seller(li["seller_since"], li["first_seen_at"], NEW_SELLER_DAYS):
                db.mark_notified(row["id"], ad["source"], ad["source_id"])
                suspicious += 1
                log.warning("[%s] new seller account (%s) -> sorted out | %s", row["name"],
                            time.strftime("%d.%m.%Y", time.localtime(li["seller_since"])), ad["title"][:60])
            else:
                queued += 1
        else:
            db.mark_notified(row["id"], ad["source"], ad["source_id"])   # backfill, stay quiet

    _note(row, source, None, max_seen_id=max_id if is_ka else None)
    if not is_ka:
        db.mark_seeded(row["id"], source)
    # every poll lands here; only the ones that did something are worth a line
    lvl = logging.INFO if (queued or rejected or suspicious or seeding) else logging.DEBUG
    log.log(lvl, "[%s|%s|%s] %d ads, %d new to push, %d filtered by AI, %d new sellers%s", row["name"],
             source, keyword or "", len(ads), queued, rejected, suspicious, " (seeded)" if seeding else "")
    return queued


async def open_ad(client: httpx.AsyncClient, limiter: RateLimiter, backoff: Backoff,
                  source: str, source_id: str, url: str) -> str | None:
    """Open one ad page, record its status and the seller's account age.
    Returns the status, None when the page could not tell (or the fetch failed)."""
    await limiter.wait()
    if (pen := backoff.penalty()):
        await asyncio.sleep(pen)
    try:
        resp = await client.get(url, timeout=HTTP_TIMEOUT, follow_redirects=False)
        loc = resp.headers.get("location")
        if resp.is_redirect and loc and source_id in loc:   # slug changed, same ad
            resp = await client.get(resp.next_request.url, timeout=HTTP_TIMEOUT,
                                    follow_redirects=False)
            loc = resp.headers.get("location")
    except httpx.HTTPError as exc:
        log.warning("open %s failed: %s", source_id, exc)
        return None
    if resp.status_code in (403, 429):
        backoff.hit()
        return None
    status = ka.ad_status(source_id, resp.status_code, loc, resp.text)
    prev = db.set_status(source, source_id, status)
    if status is None:
        log.warning("open %s: unreadable page (http %s)", source_id, resp.status_code)
    elif status != (prev or "active"):
        log.info("recheck %s: %s -> %s", source_id, prev or "active", status)
    if resp.status_code == 200:
        db.set_seller_since(source, source_id, ka.seller_since(resp.text))
    return status


async def recheck(client: httpx.AsyncClient, limiter: RateLimiter, backoff: Backoff,
                  limit: int = RECHECKS_PER_SEARCH) -> None:
    """Re-open listings the feed still shows and record whether they sold.

    Plenty of good offers are gone within hours yet stayed in the feed forever,
    because the search page simply stops listing them and nothing told us.
    """
    for row in db.due_rechecks(limit):
        await open_ad(client, limiter, backoff, row["source"], row["source_id"], row["url"])


async def flush(client: httpx.AsyncClient) -> None:
    if not notify.configured():
        return
    for row in db.pending_notifications(MAX_NOTIFY_PER_FLUSH):
        if await notify.send(client, row):
            db.mark_notified(row["search_id"], row["source"], row["source_id"])
            await asyncio.sleep(0.4)
        else:
            break          # Discord is unhappy; leave the rest queued for next pass


async def run() -> None:
    db.init()
    limiter = RateLimiter(FETCH_MIN_INTERVAL, FETCH_JITTER)
    backoff = Backoff()
    log.info("poller up (interval %.1fs)", FETCH_MIN_INTERVAL)
    if not notify.configured():
        log.warning("No Discord #deals webhook in /etc/discord.json -- nothing will be pushed. "
                    "Set it on the dashboard (Metrics → Discord).")

    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True) as client:
        # same Kleinanzeigen, same limiter and backoff: flats must not double our footprint
        flats_task = asyncio.create_task(flats_poller.run(client, limiter, backoff))  # noqa: F841 -- kept alive
        # job portals: other hosts, own limiters, own client
        jobs_task = asyncio.create_task(jobs_poller.run())  # noqa: F841 -- kept alive
        # Kleinanzeigen keeps the shared limiter/backoff (flats use them too); every other
        # site gets its own, so a block or a slow site never holds up the rest
        limiters = {ka.SOURCE: limiter}
        backoffs = {ka.SOURCE: backoff}
        while True:
            searches = db.active_searches()
            if not searches:
                await asyncio.sleep(30)
                continue
            for row in searches:
                spec = json.loads(row["spec"] or "{}")
                for source in sources.of(spec):
                    # a side site that has only failed for days is tried once a day (health.PAUSE_AFTER);
                    # Kleinanzeigen is never paused: flats share it and its own backoff + alerts cover it
                    lim = limiters.setdefault(source, RateLimiter(sources.POLL_INTERVAL, FETCH_JITTER))
                    bo = backoffs.setdefault(source, Backoff())
                    for kw in ka.keywords(spec):
                        if source != ka.SOURCE and time.monotonic() < bo.until:
                            break                  # blocked site: skip it this round
                        if source != ka.SOURCE and health.skip("deals", source):
                            break
                        await lim.wait()
                        if source == ka.SOURCE and (pen := bo.penalty()):
                            log.info("backing off %.0fs", pen)
                            await asyncio.sleep(pen)
                        try:
                            await poll_search(client, row, lim, bo, kw, source)
                        except Exception:
                            log.exception("[%s|%s] unexpected error", row["name"], source)
                        await flush(client)
                try:
                    await recheck(client, limiter, backoff)
                except Exception:
                    log.exception("recheck failed")


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx logs every request URL at INFO, and webhook URLs carry their secret
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
