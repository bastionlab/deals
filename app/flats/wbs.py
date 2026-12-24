"""Does an ad say the flat needs a WBS (Wohnberechtigungsschein)? Pure code, no model.

The model-read `wbs` field misses ads that only say "nur mit WBS 140" in the title, so every
portal's title + description (+ structured attrs) also goes through this.
Fail-open: any mention that is negated ("ohne WBS", "WBS nicht erforderlich", "kein WBS")
means the ad does not clearly require one, e.g. "mit oder ohne WBS" is not rejected.
"""
from __future__ import annotations

import json
import re

_MENTION = re.compile(r"\bWBS\b|Wohnberechtigungsschein(?:e?s)?", re.I)
_BEFORE_NEG = re.compile(r"\b(?:ohne|kein\w*|nicht|no|without)\W+(?:\w+\W+){0,2}$", re.I)
_AFTER_NEG = re.compile(
    r"^\W*(?:ist\W+|wird\W+|wäre\W+|muss\W+|muß\W+|brauchen?\W+)?(?:nicht|kein\w*|unnötig|entfällt|entfaellt|not)\b", re.I)


def text_of(flat: dict) -> str:
    parts = [flat.get("title") or "", flat.get("description") or ""]
    attrs = flat.get("attrs")
    if attrs:
        parts.append(attrs if isinstance(attrs, str) else json.dumps(attrs, ensure_ascii=False))
    return "\n".join(parts)


def needs_wbs(text: str | None) -> bool:
    """True when the text mentions a WBS and no mention is negated."""
    t = text or ""
    positive = False
    for m in _MENTION.finditer(t):
        before = t[max(0, m.start() - 40):m.start()]
        after = t[m.end():m.end() + 30]
        if _BEFORE_NEG.search(before) or _AFTER_NEG.search(after):
            return False
        positive = True
    return positive
