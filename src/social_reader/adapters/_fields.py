import math
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit


def record(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def items(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def text(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def identifier(value: Any) -> str | None:
    return str(value) if type(value) is int else text(value)


def integer(value: Any) -> int | None:
    if type(value) is int or isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        return int(value) if int(value) >= 0 else None
    return None


def number(value: Any) -> float | None:
    if not isinstance(value, (str, float, int)) or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) and parsed >= 0 else None


def epoch_utc(value: Any) -> str | None:
    timestamp = number(value)
    if timestamp is not None:
        try:
            return datetime.fromtimestamp(timestamp, tz=UTC).isoformat()
        except (ValueError, OverflowError, OSError):
            pass
    return None


def http_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if (
        parts.scheme in {"http", "https"}
        and parts.hostname
        and parts.username is None
        and not any(char.isspace() for char in value)
    ):
        return value
    return None


def hashtags(explicit: list[str | None], content: str) -> list[str]:
    tags = (tag.strip("#") for tag in [*filter(None, explicit), *re.findall(r"#(\w+)", content)])
    return list(dict.fromkeys(tag for tag in tags if tag))
