"""Vinted.de search.

The JSON catalog API (/api/v2/catalog/items) needs the session cookies the
homepage hands out. It answered 404 for every request when this was written
(2026-11), so the module tries it first and, when it is not JSON, remembers
that for a few hours and reads the server-rendered catalog page instead --
that page carries one data-testid="product-item-id-<n>" card per item.
"""
from __future__ import annotations

import html
import json
import logging
import re
import time
from urllib.parse import quote_plus

from . import NoResults, SourceError, cents, listing

log = logging.getLogger("vinted")

BASE = "https://www.vinted.de"
SOURCE = "vinted"
LABEL = "Vinted"
API_RETRY = 6 * 3600
_api_dead_until = 0.0
_cookie_at = 0.0

_CARD = re.compile(r'data-testid="product-item-id-(\d+)"')
_LINK = re.compile(r'href="(/items/\d+-[^"?#]*)[^"]*"[^>]*?title="([^"]*)"')
_IMG = re.compile(r'<img[^>]+src="([^"]+)"')
_PRICE = re.compile(r'--price-text"[^>]*>([^<]+)<')


def _item_url(path: str) -> str:
    return BASE + path


def parse_api(data: dict) -> list[dict]:
    out = []
    for it in data.get("items") or []:
        price = it.get("price")
        amount = price.get("amount") if isinstance(price, dict) else price
        photo = it.get("photo") or {}
        out.append(listing(
            SOURCE, it["id"], it.get("url") or f"{BASE}/items/{it['id']}", it.get("title") or "",
            price_cents=cents(amount), image_url=photo.get("url"),
            posted_at=(photo.get("high_resolution") or {}).get("timestamp")))
    return [x for x in out if x["title"]]


def parse(page_html: str) -> list[dict]:
    """Catalog page -> listings."""
    marks = [(m.start(), m.group(1)) for m in _CARD.finditer(page_html)]
    out, seen = [], set()
    for i, (pos, item_id) in enumerate(marks):
        if item_id in seen:
            continue
        seen.add(item_id)
        end = marks[i + 1][0] if i + 1 < len(marks) else len(page_html)
        # every card repeats its id on several elements; the block ends where another id starts
        body = page_html[pos:pos + 12000] if end - pos > 12000 else page_html[pos:end]
        link = _LINK.search(body)
        if not link:
            continue
        # title attr reads "Name, Marke: X, Zustand: Y, 290.00 €, 305.20 €"
        label = html.unescape(link.group(2))
        title = re.split(r",\s*(?:Marke|Größe|Zustand):", label)[0].strip()
        price = _PRICE.search(body)
        img = _IMG.search(body)
        out.append(listing(SOURCE, item_id, _item_url(link.group(1)), title,
                           price_cents=cents(html.unescape(price.group(1))) if price else None,
                           description=label, image_url=html.unescape(img.group(1)) if img else None))
    return out


async def fetch(client, spec: dict, keyword: str | None) -> list[dict]:
    global _api_dead_until, _cookie_at
    from ..config import HTTP_TIMEOUT
    text = quote_plus(keyword or spec.get("keyword") or "")
    price = ""
    if spec.get("min_price") is not None:
        price += f"&price_from={int(spec['min_price'])}"
    if spec.get("max_price") is not None:
        price += f"&price_to={int(spec['max_price'])}"
    if time.time() >= _api_dead_until:
        if time.time() - _cookie_at > 3600:           # session cookie lands in the client's jar
            await client.get(BASE + "/", timeout=HTTP_TIMEOUT)
            _cookie_at = time.time()
        resp = await client.get(
            f"{BASE}/api/v2/catalog/items?search_text={text}&order=newest_first&per_page=48{price}",
            headers={"Accept": "application/json, text/plain, */*", "Referer": BASE + "/catalog"},
            timeout=HTTP_TIMEOUT)
        try:
            if resp.status_code == 200:
                data = resp.json()
                if not data.get("items"):
                    return NoResults()
                return parse_api(data)
        except (ValueError, KeyError, AttributeError):
            pass
        log.info("vinted JSON API unavailable (http %s), using catalog pages for %dh",
                 resp.status_code, API_RETRY // 3600)
        _api_dead_until = time.time() + API_RETRY
    resp = await client.get(f"{BASE}/catalog?search_text={text}&order=newest_first{price}",
                            timeout=HTTP_TIMEOUT)
    if resp.status_code != 200:
        raise SourceError(f"http {resp.status_code}", resp.status_code)
    if 'data-testid="search-empty-state--title"' in resp.text:   # not the i18n "Keine Artikel": that is on every page
        return NoResults()
    return parse(resp.text)
