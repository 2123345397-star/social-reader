"""Read local Netscape exports and isolate the cookie jar used for each request."""

import re
import stat
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple, TypeVar
from urllib.parse import urlsplit

from .config import Settings
from .schemas import AudioResult, ErrorInfo, KeyframeResult, Platform, ResolveResult, TranscriptResult
from .url_guard import DOMAINS, HOST_LABEL, UrlGuardError, matches_domain

LIMIT = 2 * 1024 * 1024
Result = TypeVar("Result", ResolveResult, TranscriptResult, KeyframeResult, AudioResult)


class CookieConfigError(UrlGuardError):
    def __init__(self):
        super().__init__("auth_required", "The local cookie file must be a readable Netscape export of at most 2 MB.")


def cookie_hint(platform: Platform) -> str:
    return f"Configure SOCIAL_READER_{platform.upper()}_COOKIES_FILE locally with a Netscape cookies.txt file."


def cookie_file_for(platform: Platform, settings: Settings) -> Path | None:
    value = getattr(settings, f"{platform}_cookies_file", None)
    if not value:
        return None
    try:
        path = Path(value).expanduser()
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > LIMIT:
            raise CookieConfigError()
        with path.open("rb"):
            return path
    except (OSError, RuntimeError, ValueError):
        raise CookieConfigError() from None


class _Cookie(NamedTuple):
    domain: str
    subdomains: str
    path: str
    secure: str
    expires: str
    name: str
    value: str


def _cookies(path: Path, platform: Platform) -> Iterator[_Cookie]:
    domains = (
        ("x.com", "twitter.com") if platform == "x"
        else ("instagram.com",) if platform == "instagram"
        else DOMAINS[platform]
    )
    try:
        with path.open("rb") as stream:
            data = stream.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise CookieConfigError()
        lines = data.decode("utf-8-sig").split("\n")
        if lines[0].strip() not in {"# Netscape HTTP Cookie File", "# HTTP Cookie File"}:
            raise CookieConfigError()
        for line in lines[1:]:
            line = line.removesuffix("\r").removeprefix("#HttpOnly_")
            if not line or line.startswith("#"):
                continue
            cookie = _Cookie(*line.split("\t"))
            domain = cookie.domain.removeprefix(".").lower()
            if not any(matches_domain(domain, root) for root in domains):
                continue
            if (not all(HOST_LABEL.fullmatch(label) for label in domain.split("."))
                    or cookie.subdomains not in {"TRUE", "FALSE"} or cookie.secure not in {"TRUE", "FALSE"}
                    or not cookie.path.startswith("/") or not re.fullmatch(r"[0-9]*", cookie.expires)
                    or not re.fullmatch(r"[!#$%&'*+\-.^_\x60|~0-9A-Za-z]+", cookie.name)
                    or any(ord(c) < 32 or ord(c) >= 127 or c == ";" for c in cookie.value + cookie.path)):
                raise CookieConfigError()
            if cookie.expires and 0 < int(cookie.expires) <= time.time():
                continue
            yield cookie._replace(domain=("." if cookie.subdomains == "TRUE" else "") + domain)
    except (OSError, ValueError, TypeError):
        raise CookieConfigError() from None


def cookie_header_for(url: str, platform: Platform, settings: Settings) -> str | None:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme not in {"https", "http"} or not (path := cookie_file_for(platform, settings)):
        return None
    pairs = []
    request_path = parts.path or "/"
    for cookie in _cookies(path, platform):
        domain = cookie.domain.lstrip(".")
        if host != domain and not (cookie.subdomains == "TRUE" and matches_domain(host, domain)):
            continue
        if cookie.secure == "TRUE" and parts.scheme != "https":
            continue
        prefix = cookie.path if cookie.path.endswith("/") else cookie.path + "/"
        if request_path == cookie.path or request_path.startswith(prefix):
            pairs.append((len(cookie.path), f"{cookie.name}={cookie.value}"))
    pairs.sort(key=lambda item: -item[0])
    return "; ".join(value for _, value in pairs) or None


def with_cookie_access(platform: Platform, settings: Settings, explicit: bool, result: Result,
                       attempt: Callable[[Path | None], Result]) -> Result:
    if not explicit:
        result = attempt(None)
        if result.ok or not result.error or result.error.code not in {"auth_required", "rate_limited"}:
            return result
    try:
        source = cookie_file_for(platform, settings)
        if source is None:
            if explicit:
                result.ok = False
                result.error = ErrorInfo(code="auth_required", message="This request requires a local cookie file.",
                                         hint=cookie_hint(platform))
            elif result.error and cookie_hint(platform) not in (result.error.hint or ""):
                result.error.hint = " ".join(filter(None, [result.error.hint, cookie_hint(platform)]))
            return result
        # yt-dlp rewrites cookiefile on exit. Give it only current first-party rows in a private scratch jar.
        with TemporaryDirectory(prefix="social-reader-auth-") as directory:
            scoped = Path(directory) / "cookies.txt"
            with scoped.open("w", encoding="utf-8", newline="\n") as stream:
                stream.write("# Netscape HTTP Cookie File\n")
                for cookie in _cookies(source, platform):
                    stream.write("\t".join(cookie) + "\n")
            result.auth_mode_used = "byo_cookie"
            result = attempt(scoped)
            result.auth_mode_used = "byo_cookie"
    except CookieConfigError:
        result.ok = False
        result.error = ErrorInfo(code="auth_required", message=CookieConfigError().message, hint=cookie_hint(platform))
    except OSError:
        result.ok = False
        result.error = ErrorInfo(code="upstream_error", message="Could not complete the request using local storage.")
    return result
