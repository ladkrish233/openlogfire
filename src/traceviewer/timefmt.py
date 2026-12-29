"""Display time zone, as Logfire shows times: the viewer's browser time zone (cookie ``olf_tz``, set by theme.js from
Intl), or UTC when the user picks it in the profile menu. Only what people read changes; storage and day boundaries
(cold days, shard months, issue days) stay UTC."""

from __future__ import annotations

import contextvars
from datetime import datetime, timezone, tzinfo
from functools import lru_cache

TZ = contextvars.ContextVar("olf_tz", default="UTC")


# Old names browsers still report (Chrome says Asia/Calcutta) that newer tz databases may only know by their new name.
ALIASES = {"Asia/Calcutta": "Asia/Kolkata", "Asia/Saigon": "Asia/Ho_Chi_Minh", "Asia/Katmandu": "Asia/Kathmandu", "Asia/Rangoon": "Asia/Yangon",
           "Asia/Dacca": "Asia/Dhaka", "Asia/Thimbu": "Asia/Thimphu", "Asia/Ulan_Bator": "Asia/Ulaanbaatar", "Asia/Macao": "Asia/Macau",
           "Europe/Kiev": "Europe/Kyiv", "Atlantic/Faeroe": "Atlantic/Faroe", "Pacific/Truk": "Pacific/Chuuk", "Pacific/Ponape": "Pacific/Pohnpei",
           "America/Buenos_Aires": "America/Argentina/Buenos_Aires", "America/Indianapolis": "America/Indiana/Indianapolis",
           "America/Louisville": "America/Kentucky/Louisville", "America/Godthab": "America/Nuuk", "Africa/Asmera": "Africa/Asmara",
           "US/Eastern": "America/New_York", "US/Central": "America/Chicago", "US/Mountain": "America/Denver", "US/Pacific": "America/Los_Angeles",
           "Etc/UTC": "UTC", "Etc/GMT": "UTC", "GMT": "UTC", "Universal": "UTC", "Zulu": "UTC"}


@lru_cache(maxsize=256)
def _zone(name: str) -> tzinfo:
    if not name or name == "UTC":
        return timezone.utc
    from zoneinfo import ZoneInfo
    for candidate in (name, ALIASES.get(name)):
        if not candidate:
            continue
        if candidate == "UTC":
            return timezone.utc
        try:
            return ZoneInfo(candidate)
        except Exception:  # not in this tz database (Windows needs the tzdata package, a dependency there)
            continue
    return timezone.utc


def valid(name: str) -> str:
    name = (name or "")[:64]
    if not name or not all(c.isalnum() or c in "/_+-" for c in name):
        return "UTC"
    return name if _zone(name) is not timezone.utc else "UTC"


def tz() -> tzinfo:
    return _zone(TZ.get())


def at(seconds: float) -> datetime:
    """A unix time in the viewer's time zone."""
    return datetime.fromtimestamp(seconds, timezone.utc).astimezone(tz())


def strf(seconds: float, fmt: str) -> str:
    return at(seconds).strftime(fmt)
