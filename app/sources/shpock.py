"""Shpock search.

The results page ships its data as Next.js JSON (__NEXT_DATA__ -> apolloState);
the matching ItemSummary records are listed under ROOT_QUERY.itemSearch(...).
"""
from __future__ import annotations

import json
import re
from urllib.parse import quote_plus

from . import NoResults, SourceError, cents, listing

BASE = "https://www.shpock.com"
SOURCE = "shpock"
LABEL = "Shpock"

_NEXT = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


def parse(page_html: str, status: int | None = None) -> list[dict]:
    m = _NEXT.search(page_html)
    if not m:
        raise SourceError(f"no __NEXT_DATA__ in page (http {status}): block page or markup change", status)
    try:
        state = json.loads(m.group(1))["props"]["pageProps"]["apolloState"]
    except (ValueError, KeyError, TypeError):
        return []
    counts = [q.get("count") for k, q in (state.get("ROOT_QUERY") or {}).items()
              if k.startswith("itemSearch(") and isinstance(q, dict)]
    if counts and all(c == 0 for c in counts):          # the page says: no results
        return NoResults()
    out = []
    for key, it in state.items():
        if not key.startswith("ItemSummary:") or not isinstance(it, dict):
            continue
        if it.get("isSold") or it.get("isExpired") or not it.get("title"):
            continue
        media = (it.get("media") or [{}])[0].get("__ref", "")
        image = f"https://m1.secondhandapp.at/2.0/{media.split(':')[-1]}?height=512&width=512" if media else None
        price = 0 if it.get("isFree") else cents(it.get("price"))
        url = it.get("canonicalURL") or BASE + (it.get("path") or "")
        # isShippable is an explicit flag: false = collect only (the card's locality is where from)
        ship = 0 if it.get("isShippable") is False else 1
        out.append(listing(SOURCE, it["id"], url, it["title"], price_cents=price, shipping=ship,
                           description=it.get("description"), image_url=image,
                           district=it.get("locality"), price_type="free" if it.get("isFree") else None))
    return out


async def fetch(client, spec: dict, keyword: str | None) -> list[dict]:
    from ..config import HTTP_TIMEOUT
    resp = await client.get(f"{BASE}/de-de/results?q={quote_plus(keyword or spec.get('keyword') or '')}",
                            timeout=HTTP_TIMEOUT)
    if resp.status_code != 200:
        raise SourceError(f"http {resp.status_code}", resp.status_code)
    return parse(resp.text, resp.status_code)
