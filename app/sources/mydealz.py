"""Mydealz search.

Each result is a <article id="thread_<n>"> carrying its data as a
ThreadMainListItemNormalizer JSON blob in a data-vue3 attribute: title, price,
merchant, publish time, expiry. We read that JSON and ignore the markup.
"""
from __future__ import annotations

import html
import json
import re
from urllib.parse import quote_plus

from . import NoResults, SourceError, cents, listing

BASE = "https://www.mydealz.de"
SOURCE = "mydealz"
LABEL = "Mydealz"

_BLOB = re.compile(r"""data-vue3='(\{"name":"ThreadMainListItemNormalizer".*?\})'(?=[\s>])""", re.S)


def _image(img: dict | None) -> str | None:
    if not img or not img.get("path") or not img.get("name"):
        return None
    return f"https://static.mydealz.de/{img['path']}/{img['name']}/re/300x300/qt/60/{img['name']}.jpg"


def parse(page_html: str) -> list[dict]:
    out = []
    blobs = _BLOB.findall(page_html)
    expired = 0
    for raw in blobs:
        try:
            t = json.loads(html.unescape(raw))["props"]["thread"]
        except (ValueError, KeyError, TypeError):
            continue
        if t.get("isExpired"):
            expired += 1
            continue
        if not t.get("title") or not t.get("threadId"):
            continue
        shop = (t.get("merchant") or {}).get("merchantName")
        price = t.get("price") or None
        out.append(listing(
            SOURCE, t["threadId"], f"{BASE}/deals/{t.get('titleSlug')}-{t['threadId']}", t["title"],
            price_cents=cents(price) if price else None, image_url=_image(t.get("mainImage")),
            posted_at=t.get("publishedAt") or None, district=shop,
            description=f"{shop or ''} {t.get('temperature') or ''}°".strip()))
    if not out and blobs and expired == len(blobs):     # all results are over: the page works, there is just nothing live
        return NoResults()
    return out


async def fetch(client, spec: dict, keyword: str | None) -> list[dict]:
    from ..config import HTTP_TIMEOUT
    resp = await client.get(f"{BASE}/search?q={quote_plus(keyword or spec.get('keyword') or '')}",
                            timeout=HTTP_TIMEOUT)
    if resp.status_code != 200:
        raise SourceError(f"http {resp.status_code}", resp.status_code)
    return parse(resp.text)
