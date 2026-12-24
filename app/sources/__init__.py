"""Where a search looks. One module per marketplace, found by key.

A source module offers:
  SOURCE            the key stored in listings.source and in a search's spec["sources"]
  LABEL             human name
  async fetch(client, spec, keyword) -> list[dict]
                    listings shaped like kleinanzeigen.parse(); raises SourceError
                    when the site refuses or cannot be read
Only Kleinanzeigen also has ad_status / seller_since (sold + phishing checks).

Each source is imported on its own, so one broken module never takes down the rest.
"""
from __future__ import annotations

import importlib
import logging

log = logging.getLogger("sources")

DEFAULT = ["kleinanzeigen"]
# key -> module name, in the order the dashboard lists them
MODULES = {
    "kleinanzeigen": "kleinanzeigen",
    "vinted": "vinted",
    "mydealz": "mydealz",
    "shpock": "shpock",
}
KEYS = list(MODULES)
# Seconds between two requests to the same site (Kleinanzeigen uses config.FETCH_MIN_INTERVAL)
POLL_INTERVAL = 12.0


class NoResults(list):
    """An empty fetch result from a page that SAYS it has no results (not a markup change)."""


class SourceError(Exception):
    """A fetch that did not work. `status` is the HTTP status when there was one."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def get(key: str):
    """The module for a source key. Raises KeyError for an unknown key."""
    return importlib.import_module(f".{MODULES[key]}", __package__)


def normalize(keys) -> list[str]:
    """Registry keys only, de-duplicated, registry order. Empty/missing -> Kleinanzeigen."""
    wanted = {k for k in (keys or []) if isinstance(k, str)}
    return [k for k in KEYS if k in wanted] or list(DEFAULT)


def of(spec: dict) -> list[str]:
    """The sources a stored search polls; searches saved before this field existed read as Kleinanzeigen."""
    return normalize(spec.get("sources"))


def cents(text) -> int | None:
    """'1.299,00 €' / '290.00' / 290 -> euro cents; None when there is no number."""
    import re
    if isinstance(text, (int, float)):
        return round(float(text) * 100)
    t = str(text or "")
    if m := re.search(r"(\d+)\.(\d{1,2})(?!\d)", t):         # plain decimal point: 290.00
        return int(m.group(1)) * 100 + int(m.group(2).ljust(2, "0"))
    m = re.search(r"(\d{1,3}(?:\.\d{3})+|\d+)(?:,(\d{1,2}))?", t)   # 1.299,00
    if not m:
        return None
    return int(m.group(1).replace(".", "")) * 100 + int((m.group(2) or "0").ljust(2, "0"))


def listing(source: str, source_id: str, url: str, title: str, *, price_cents: int | None,
            description: str | None = None, image_url: str | None = None,
            posted_at: float | None = None, district: str | None = None,
            price_type: str | None = None, shipping: int = 1) -> dict:
    """A listing row for a site that is shipped-only: no PLZ, no distance, shipping on
    (unless the site says otherwise via `shipping`)."""
    return {
        "source": source, "source_id": str(source_id), "url": url, "title": title.strip(),
        "description": (description or "").strip() or None,
        "price_cents": price_cents,
        "price_type": price_type or ("fixed" if price_cents is not None else "none"),
        "postal_code": None, "district": district, "distance_km": None,
        "shipping": shipping, "posted_at": posted_at, "image_url": image_url, "raw": None,
    }
