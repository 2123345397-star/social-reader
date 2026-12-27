import re
from collections.abc import Callable
from datetime import UTC, datetime
from logging import CRITICAL, Logger
from pathlib import Path
from typing import Any

from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError, ExtractorError

from ..config import Settings
from ..cookies import with_cookie_access
from ..schemas import Author, ErrorInfo, MediaItem, Platform, ResolveResult
from ..url_guard import classify_network_error, exception_chain, validate_proxy_url
from ._fields import epoch_utc, http_url, identifier, integer, items, number, record, text

Extract = Callable[[str, dict[str, Any]], dict[str, Any]]
PRIVATE_LOGGER = Logger("social-reader.private", level=CRITICAL + 1)
BILIBILI_REFERER = "https://www.bilibili.com/"
BILIBILI_LIMIT_HINT = ("Bilibili frequently triggers HTTP 412 risk control on cloud/datacenter IPs. "
                       "Try residential or alternate egress, or a local BYO cookie file on your own machine.")
HTTP_STATUS = re.compile(r"(?:^|\bhttp(?:/\d(?:\.\d)?)?(?: error)?\s+|\bstatus(?: code)?\s*[:=]?\s*|\()"
                         r"(401|403|404|410|412|429)\b", re.I)


def options(settings: Settings, platform: Platform, cookie: Path | None = None) -> dict[str, Any]:
    # Let yt-dlp send its native browser User-Agent to Bilibili instead of a custom bot UA.
    headers = {"Referer": BILIBILI_REFERER} if platform == "bilibili" else {}
    explicit_proxy = settings.proxy_for(platform)
    if explicit_proxy:
        proxy_opts = {"proxy": validate_proxy_url(explicit_proxy, ("http", "https", "socks5", "socks5h"))}
    elif settings.trust_env_proxy:
        proxy_opts = {}
    else:
        proxy_opts = {"proxy": ""}
    return {
        **({"cookiefile": str(cookie)} if cookie else {}),
        "logger": PRIVATE_LOGGER,
        "noprogress": True,
        "skip_download": True,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": settings.timeout_sec,
        "nocheckcertificate": False,
        **({"compat_opts": {"no-certifi"}} if settings.use_system_certs else {}),
        **proxy_opts,
        "cachedir": False,
        "http_headers": headers,
    }


def extract_info(url: str, options: dict[str, Any]) -> dict[str, Any]:
    with YoutubeDL(options) as ydl:
        return record(ydl.extract_info(url, download=False))


def access_error(exc: Exception, platform: Platform, settings: Settings | None = None) -> ErrorInfo:
    label = {"youtube": "YouTube", "bilibili": "Bilibili", "x": "X", "douyin": "Douyin"}.get(
        platform, "The platform",
    )
    settings = settings or Settings()
    failure = classify_network_error(exc, label=label, trust_env_proxy=settings.trust_env_proxy,
                                     use_system_certs=settings.use_system_certs)
    if failure.code in {"dns_error", "tls_error"}:
        return failure
    causes = list(exception_chain(exc))
    reason = " ".join(str(cause) for cause in causes).lower()
    statuses = {value for cause in causes for value in (getattr(cause, "status", None), getattr(cause, "code", None),
                                                        getattr(getattr(cause, "response", None), "status_code", None))
                if isinstance(value, int)}
    if not statuses:
        statuses = {int(match[1]) for cause in causes for match in HTTP_STATUS.finditer(str(cause))}
    risk_control = platform == "bilibili" and (
        statuses & {412, -352} or re.search(r"precondition failed|(?<!\w)-352\b|\(352\)|风控|v_voucher|risk control", reason)
    )
    if risk_control or 429 in statuses or "too many requests" in reason or "rate limit" in reason:
        return ErrorInfo(code="rate_limited", message=f"{label} is rate limiting requests.",
                         hint=BILIBILI_LIMIT_HINT if platform == "bilibili" else None)
    if statuses & {401, 403} or any(term in reason for term in (
        "sign in", "sign-in", "login", "log in", "private", "blocked", "cookies", "members-only",
    )):
        message = (
            f"{label} requires sign-in to access subtitles for this video."
            if "subtitle" in reason else f"{label} denied public access to this video."
        )
        return ErrorInfo(
            code="auth_required", message=message,
            hint="YouTube often blocks datacenter IPs. Residential connections work best." if platform == "youtube" else None,
        )
    if statuses & {404, 410} or any(term in reason for term in ("not found", "unavailable", "does not exist", "removed", "deleted")):
        return ErrorInfo(code="not_found", message=f"{label} could not find this video.")
    return failure


def normalize(info: dict, platform: Platform, video_id: str, canonical_url: str) -> ResolveResult:
    author = Author(
        name=text(info.get("uploader")) or text(info.get("channel")),
        handle=text(info.get("uploader_id")),
        id=identifier(info.get("channel_id")) or identifier(info.get("uploader_id")),
        url=http_url(info.get("channel_url")) or http_url(info.get("uploader_url")),
    )
    published = epoch_utc(info.get("timestamp"))
    upload_date = text(info.get("upload_date"))
    if published is None and upload_date and len(upload_date) == 8:
        try:
            published = datetime.strptime(upload_date, "%Y%m%d").replace(tzinfo=UTC).isoformat()
        except ValueError:
            pass
    metrics = {}
    for key, fields in (
        ("views", ("view_count",)),
        ("likes", ("like_count",)),
        ("comments", ("comment_count",)),
        ("coins", ("coin_count", "coins")),
        ("favorites", ("favorite_count", "favorites")),
        ("shares", ("repost_count", "share_count", "shares")),
    ):
        for field in fields:
            if (count := integer(info.get(field))) is not None:
                metrics[key] = count
                break

    thumbnail = http_url(info.get("thumbnail"))
    thumbnails = items(info.get("thumbnails"))
    if thumbnail is None:
        thumbnail = next(
            (url for entry in reversed(thumbnails) if (url := http_url(record(entry).get("url")))), None,
        )
    media = []
    seen = set()
    for stream in [info, *items(info.get("requested_formats")), *items(info.get("formats"))]:
        stream = record(stream)
        if (url := http_url(stream.get("url"))) and url not in seen:
            seen.add(url)
            media.append(MediaItem(
                type="audio" if stream.get("vcodec") == "none" else "video",
                url=url,
                cover_url=thumbnail,
                width=integer(stream.get("width")),
                height=integer(stream.get("height")),
                duration_sec=number(stream.get("duration")) or number(info.get("duration")),
            ))
    for image in [*thumbnails, {"url": thumbnail}]:
        image = record(image)
        if (url := http_url(image.get("url"))) and url not in seen:
            seen.add(url)
            media.append(MediaItem(
                type="image", url=url, width=integer(image.get("width")), height=integer(image.get("height")),
            ))
    return ResolveResult(
        platform=platform,
        id=video_id,
        canonical_url=canonical_url,
        title=text(info.get("title")),
        author=author if any(author.model_dump().values()) else None,
        published_at=published,
        text_content=text(info.get("description")) or "",
        tags=[tag for value in items(info.get("tags")) if (tag := text(value))],
        public_metrics=metrics,
        media_urls=media,
    )


def resolve_metadata(result: ResolveResult, settings: Settings, extractor: Extract | None,
                     use_byo_cookie: bool) -> ResolveResult:
    def attempt(cookie: Path | None) -> ResolveResult:
        try:
            info = (extractor or extract_info)(result.canonical_url, options(settings, result.platform, cookie))
            if info:
                return normalize(info, result.platform, result.id, result.canonical_url)
            result.error = ErrorInfo(code="upstream_error", message="The platform returned no video metadata.")
        except (DownloadError, ExtractorError, OSError, ValueError) as exc:
            result.error = access_error(exc, result.platform, settings)
        return result

    return with_cookie_access(result.platform, settings, use_byo_cookie, result, attempt)
