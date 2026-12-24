"""Push a deal to Discord #deals, operational alerts to #alerts (webhooks from the dashboard, /etc/discord.json).
Phase 1 has no score yet, so a card is title/price/where/when."""
from __future__ import annotations

import logging
from datetime import datetime

import httpx

from . import discord
from .filters import is_shipped

log = logging.getLogger("notify")


def configured() -> bool:
    return bool(discord.hook("deals"))


def _price(row) -> str:
    cents, kind = row["price_cents"], row["price_type"]
    if kind == "free":
        return "Free"
    if cents is None:
        return "Negotiable"
    euros = f"{cents // 100:,}".replace(",", ".")
    return f"{euros} €" + (" negotiable" if kind == "negotiable" else "")


def _when(row) -> str:
    ts = row["posted_at"]
    if not ts:
        return ""
    dt = datetime.fromtimestamp(ts)
    return dt.strftime("today %H:%M") if dt.date() == datetime.now().date() else dt.strftime("%d %b %H:%M")


# the first message to a seller, in the seller's language; the dashboard's DealCard copies the same text
INQUIRY = "Hallo, ist es noch verfügbar?"
ASK_SELLER = {"kleinanzeigen", "vinted", "shpock"}
# footer tag for everything not from Kleinanzeigen
SITES = {"vinted": "Vinted", "mydealz": "Mydealz", "shpock": "Shpock"}


def _where(row) -> str:
    return " · ".join(x for x in [
        row["district"] or "",
        f"{row['distance_km']:.0f} km" if row["distance_km"] is not None else "",
        "Shipping" if is_shipped(dict(row)) else "Pickup",
    ] if x)


def embed(row) -> dict:
    when = _when(row)
    site = SITES.get(row["source"], "")
    ask = f"\n```\n{INQUIRY}\n```" if row["source"] in ASK_SELLER else ""     # a deal page has no seller to ask
    e = {"title": discord.clip(row["title"], 250), "url": row["url"], "color": 0x2ECC71,
         "description": f"**{_price(row)}**   {_where(row)}{ask}",
         "footer": {"text": " · ".join(x for x in (site, when, row["search_name"]) if x)}}
    if row["image_url"]:
        e["image"] = {"url": row["image_url"]}
    return e


async def send(client: httpx.AsyncClient, row) -> bool:
    ok = await discord.post(client, "deals", {"embeds": [embed(row)]})
    if not ok:
        log.warning("#deals push failed for %s/%s (kept queued)", row["source"], row["source_id"])
    return ok


async def alert(client: httpx.AsyncClient, text: str) -> bool:
    """Operational alerts (parser broke, source unreachable)."""
    ok = await discord.post(client, "alerts", {"content": f"Deals: {text}"})
    if not ok:
        log.warning("#alerts push failed (%s): %s", "no webhook" if not discord.hook("alerts") else "Discord refused", text)
    return ok
