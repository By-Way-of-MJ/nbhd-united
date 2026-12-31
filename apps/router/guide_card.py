"""Turn the app's walk card into plain map links for channels that can't draw it.

The assistant sends a walk as a fenced ``nbhd-guide`` JSON block, which the iOS
app renders as a card. Telegram and LINE would show the raw JSON, so their
outbound paths call ``guide_cards_to_links`` first.
"""

from __future__ import annotations

import json
import re
from urllib.parse import urlencode

_GUIDE_FENCE = re.compile(r"```[ \t]*nbhd-guide[ \t]*\n?(.*?)(?:```|\Z)", re.DOTALL | re.IGNORECASE)
# ``PLACE_1`` written without its brackets is swapped back too.
_BARE_TOKEN = re.compile(r"[A-Z]_\d")
_MAPS_URL = "https://maps.apple.com/"


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _stop_line(number: int, name: str, note: str, stop: dict) -> str:
    """One numbered stop. A masked name (``[PLACE_1]``) stays out of the address,
    because it is swapped back for the real one later and would break the link."""
    masked = "[" in name or "]" in name or _BARE_TOKEN.search(name) is not None
    query = {} if masked else {"q": name}
    if _is_number(stop.get("lat")) and _is_number(stop.get("lon")):
        query["ll"] = f"{stop['lat']},{stop['lon']}"
    link = f"{_MAPS_URL}?{urlencode(query)}" if query else ""
    if not link:
        label = name
    elif masked:
        label = f"{name} ([map]({link}))"
    else:
        label = f"[{name}]({link})"
    return f"{number}. {label}{f': {note}' if note else ''}"


def _as_links(match: re.Match) -> str:
    try:
        payload = json.loads(match.group(1))
    except ValueError:
        return ""  # unreadable card: the prose around it still stands
    stops = payload.get("stops") if isinstance(payload, dict) else None
    lines: list[str] = []
    title = payload.get("title") if isinstance(payload, dict) else None
    for stop in stops if isinstance(stops, list) else []:
        name = str(stop.get("name") or "").strip() if isinstance(stop, dict) else ""
        if not name:
            continue
        note = str(stop.get("note") or "").strip()
        lines.append(_stop_line(len(lines) + 1, name, note, stop))
    if not lines:
        return ""
    if isinstance(title, str) and title.strip():
        lines.insert(0, f"**{title.strip()}**")
    return "\n".join(lines)


def guide_cards_to_links(text: str) -> str:
    """Replace every walk card with its stops as numbered map links."""
    if not text or "nbhd-guide" not in text.casefold():
        return text
    return re.sub(r"\n{3,}", "\n\n", _GUIDE_FENCE.sub(_as_links, text)).strip()
