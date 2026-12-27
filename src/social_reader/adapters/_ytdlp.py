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
from ._fields import epoch_utc, http_url, identifier, integer, items, number, record, text

Extract = Callable[[str, dict[str, Any]], dict[str, Any]]
PRIVATE_LOGGER = Logger("social-reader.private", level=CRITICAL + 1)
BILIBILI_REFERER = "https://www.bilibili.com/"


def options(settings: Settings, platform: Platform, cookie: Path | None = None) -> dict[str, Any]:
    headers = {"User-Agent": settings.user_agent} if platform == "bilibili" else {}
    if platform == "bilibili":
        headers["Referer"] = BILIBILI_REFERER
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
        "cachedir": False,
        "http_headers": headers,
    }


def extract_info(url: str, options: dict[str, Any]) -> dict[str, Any]:
    with YoutubeDL(options) as ydl:
        return record(ydl.extract_info(url, download=False))


def access_error(exc: Exception, platform: Platform) -> ErrorInfo:
    reason = str(exc).lower()
    label = {"youtube": "YouTube", "bilibili": "Bilibili", "x": "X", "douyin": "Douyin"}.get(
        platform, "The platform",
    )
    if any(term in reason for term in ("429", "too many requests", "rate limit", "412", "risk control")):
        return ErrorInfo(code="rate_limited", message=f"{label} is rate limiting requests.")
    if any(term in reason for term in ("sign in", "sign-in", "login", "log in", "private", "401", "403", "blocked", "cookies", "members-only")):
        message = (
            f"{label} requires sign-in to access subtitles for this video."
            if "subtitle" in reason else f"{label} denied public access to this video."
        )
        return ErrorInfo(
            code="auth_required", message=message,
            hint="YouTube often blocks datacenter IPs. Residential connections work best." if platform == "youtube" else None,
        )
    if any(term in reason for term in ("404", "410", "not found", "unavailable", "does not exist", "removed", "deleted")):
        return ErrorInfo(code="not_found", message=f"{label} could not find this video.")
    return ErrorInfo(code="upstream_error", message=f"Could not read usable video data from {label}.")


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
            result.error = access_error(exc, result.platform)
        return result

    return with_cookie_access(result.platform, settings, use_byo_cookie, result, attempt)
