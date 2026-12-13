"""Time helpers. Everything is stored in UTC and shown in Asia/Jerusalem."""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc
LOCAL_TZ = ZoneInfo("Asia/Jerusalem")


def utcnow() -> datetime:
    return datetime.now(UTC)


def ensure_utc(dt: datetime) -> datetime:
    """Return ``dt`` as an aware UTC datetime. Naive values are taken to be UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def parse_iso(value: str | None) -> datetime | None:
    """Parse an ISO 8601 string (``Z`` suffix allowed) into an aware UTC datetime."""
    if not value:
        return None
    return ensure_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))


def to_iso(dt: datetime | None) -> str | None:
    """Serialize to ISO 8601 UTC with a ``Z`` suffix (the storage format)."""
    if dt is None:
        return None
    return ensure_utc(dt).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def to_local(dt: datetime) -> datetime:
    return ensure_utc(dt).astimezone(LOCAL_TZ)


def fmt_local(dt: datetime | None, fmt: str = "%a %d %b %Y %H:%M") -> str:
    if dt is None:
        return "-"
    return to_local(dt).strftime(fmt) + " (Israel)"
