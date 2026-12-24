"""The free half of the matching: everything decidable without a model.

Kleinanzeigen already applied location, radius, price band and shipping
server-side, so this is mostly about keyword precision -- the noise that
actually ruins a feed is accessories and wanted-ads, not distant sellers.
"""
from __future__ import annotations

import re
import unicodedata

from .config import NEARBY_KM

# "Suche Playstation" is a wanted-ad; anzeige:angebote misses some of them.
_WANTED = re.compile(r"^\s*(suche|gesucht|ankauf|kaufe)\b", re.I)


def is_shipped(listing: dict, nearby_km: float = NEARBY_KM) -> bool:
    """Does this listing actually need shipping?

    Kleinanzeigen's own flag says only that the seller is willing to post it,
    and most nearby sellers tick it too. Something 4 km away you simply collect,
    so it is not a Versand listing however the seller labelled it. An unknown
    distance counts as far unless the postcode is in Berlin.
    """
    if not listing.get("shipping"):
        return False
    dist = listing.get("distance_km")
    if dist is not None:
        return float(dist) > nearby_km
    return not is_berlin_plz(listing.get("postal_code"))


def is_berlin_plz(plz: str | None) -> bool:
    """Berlin's own postcodes, 10115-14199. The fallback when a card shows no
    distance: an ad in Berlin is something you collect, not something posted."""
    return bool(plz) and "10115" <= plz <= "14199"


def fold(text: str | None) -> str:
    """Lower-case, umlauts and accents flattened: Gehäuse / Gehaeuse / gehause all read 'gehause'.
    Applied to the listing AND to the search's words, so both sides fold the same way."""
    t = (text or "").lower().replace("ß", "ss")
    t = "".join(c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c))
    return t.replace("ae", "a").replace("oe", "o").replace("ue", "u")


def _haystack(listing: dict) -> str:
    return fold(f"{listing.get('title') or ''} {listing.get('description') or ''}")


def check(listing: dict, spec: dict) -> tuple[bool, str | None]:
    """Return (keep, reason_if_dropped)."""
    hay = _haystack(listing)

    if _WANTED.match(fold(listing.get("title"))):
        return False, "wanted-ad"

    title = fold(listing.get("title"))
    for bad in (spec.get("exclude") or []):      # title only: the description is left to the AI
        if fold(bad) in title:
            return False, f"excluded:{bad}"

    terms = [fold(t) for t in (spec.get("terms") or []) if t.strip()]
    if terms and not any(t in hay for t in terms):
        return False, "no-term-match"

    for need in (spec.get("require") or []):
        if fold(need) not in hay:
            return False, f"missing:{need}"

    radius = spec.get("radius_km")
    dist = listing.get("distance_km")
    shipping_ok = bool(listing.get("shipping"))

    # The mode is judged on the derived meaning, not on the raw flag: a seller
    # 4 km away who also posts is still something you collect.
    mode = spec.get("shipping", "any")
    shipped = is_shipped(listing)
    if mode in ("only", "ship") and not shipped:
        return False, "collectable-not-shipped"
    if mode == "pickup" and shipped:
        return False, "too-far-shipped-only"

    if radius is not None and dist is not None and dist > float(radius) and not shipping_ok:
        return False, "too-far-and-no-shipping"

    price = listing.get("price_cents")
    if price is not None:
        lo, hi = spec.get("min_price"), spec.get("max_price")
        if lo is not None and price < int(lo) * 100:
            return False, "below-min-price"
        if hi is not None and price > int(hi) * 100:
            return False, "above-max-price"
    elif spec.get("require_price"):
        return False, "no-price"

    return True, None
