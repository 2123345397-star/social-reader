import re
from collections.abc import Callable
from datetime import UTC, datetime
from logging import CRITICAL, Logger
from pathlib import Path
from typing import Any

from .._deadline import remaining
from ..config import Settings
from ..cookies import cookie_hint, with_cookie_access
from ..schemas import Author, ErrorInfo, MediaItem, Platform, ResolveResult
from ..url_guard import classify_network_error, exception_chain, resolve_proxy
from ._fields import epoch_utc, http_url, identifier, integer, items, number, record, text

Extract = Callable[[str, dict[str, Any]], dict[str, Any]]
PRIVATE_LOGGER = Logger("social-reader.private", level=CRITICAL + 1)
BILIBILI_REFERER = "https://www.bilibili.com/"
INSTAGRAM_REFERER = "https://www.instagram.com/"
BILIBILI_LIMIT_HINT = ("Bilibili frequently triggers HTTP 412 risk control on cloud/datacenter IPs. "
                       "Try residential or alternate egress, or a local BYO cookie file on your own machine.")
INSTAGRAM_LIMIT_HINT = (
    "Instagram frequently blocks or rate-limits anonymous requests from cloud/datacenter IPs. "
    f"Try from a residential network, or use a local cookie file. {cookie_hint('instagram')}"
)
HTTP_STATUS = re.compile(r"(?:^|\bhttp(?:/\d(?:\.\d)?)?(?: error)?\s+|\bstatus(?: code)?\s*[:=]?\s*|\()"
                         r"(401|403|404|410|412|429)\b", re.I)


def options(settings: Settings, platform: Platform, cookie: Path | None = None) -> dict[str, Any]:
    # Let yt-dlp send its native browser User-Agent to Bilibili instead of a custom bot UA.
    headers = (
        {"Referer": BILIBILI_REFERER} if platform == "bilibili"
        else {"Referer": INSTAGRAM_REFERER} if platform == "instagram"
        else {}
    )
    host = {"youtube": "www.youtube.com", "bilibili": "www.bilibili.com",
            "x": "x.com", "douyin": "www.douyin.com", "instagram": "www.instagram.com"}.get(platform)
    proxy = resolve_proxy(f"https://{host}/", ("http", "https", "socks5", "socks5h"),
                          proxy_url=settings.proxy_for(platform), trust_env_proxy=settings.trust_env_proxy)
    return {
        **({"cookiefile": str(cookie)} if cookie else {}),
        "logger": PRIVATE_LOGGER,
        "noprogress": True,
        "skip_download": True,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": remaining(settings.timeout_sec),
        "retries": 1,
        "fragment_retries": 1,
        "extractor_retries": 1,
        "file_access_retries": 1,
        "nocheckcertificate": False,
        **({"compat_opts": {"no-certifi"}} if settings.use_system_certs else {}),
        "proxy": proxy or "",
        "cachedir": False,
        "http_headers": headers,
    }


def extract_info(url: str, options: dict[str, Any]) -> dict[str, Any]:
    from yt_dlp import YoutubeDL

    with YoutubeDL(options) as ydl:
        return record(ydl.extract_info(url, download=False))


def _rate_limit_details(statuses: set[int], reason: str, platform: Platform) -> list[str]:
    details: list[str] = []
    if platform == "bilibili":
        if 412 in statuses or "precondition failed" in reason:
            details.append("HTTP 412")
        if -412 in statuses or re.search(r"(?<!\w)-412\b", reason):
            details.append("code -412")
        if -352 in statuses or re.search(r"(?<!\w)-352\b|\(352\)", reason):
            details.append("code -352")
        if "v_voucher" in reason:
            details.append("v_voucher")
    if 429 in statuses or "too many requests" in reason:
        details.append("HTTP 429")
    return details


def _auth_details(statuses: set[int], reason: str) -> list[str]:
    details: list[str] = []
    for status in (401, 403):
        if status in statuses:
            details.append(f"HTTP {status}")
    if any(term in reason for term in ("signature", "nsig", "expired", "expire", "po token", "po_token", "sabr")):
        details.append("signature/token expired or blocked")
    elif any(term in reason for term in ("not a bot", "bot detection", "sign in", "sign-in")):
        details.append("bot/sign-in check")
    return details


def access_error(exc: Exception, platform: Platform, settings: Settings | None = None) -> ErrorInfo:
    label = {
        "youtube": "YouTube", "bilibili": "Bilibili", "x": "X", "douyin": "Douyin", "instagram": "Instagram",
    }.get(platform, "The platform")
    settings = settings or Settings()
    failure = classify_network_error(exc, label=label, trust_env_proxy=settings.trust_env_proxy,
                                     use_system_certs=settings.use_system_certs)
    causes = list(exception_chain(exc))
    reason = " ".join(str(cause) for cause in causes).lower()
    if any(term in reason for term in ("exceeds the size limit", "larger than max-filesize", "exceeds the 256 mb")):
        return ErrorInfo(
            code="too_large",
            message=f"{label} video exceeds the {settings.max_download_mb} MiB download size limit.",
            hint="Try a lower-resolution stream or a shorter clip.",
        )
    if platform == "instagram" and "there is no video in this post" in reason:
        return ErrorInfo(
            code="invalid_input",
            message="This Instagram post is an image post with no video stream.",
            hint="Use resolve_link / social-reader read to inspect the image URLs directly.",
        )
    statuses = {value for cause in causes for value in (getattr(cause, "status", None), getattr(cause, "code", None),
                                                        getattr(getattr(cause, "response", None), "status_code", None))
                if isinstance(value, int)}
    statuses.update(int(match[1]) for cause in causes for match in HTTP_STATUS.finditer(str(cause)))
    risk_control = platform == "bilibili" and (
        statuses & {412, -412, -352} or re.search(r"precondition failed|(?<!\w)-(?:352|412)\b|\(352\)|风控|v_voucher|risk control", reason)
    )
    if risk_control or 429 in statuses or "too many requests" in reason or "rate limit" in reason:
        details = _rate_limit_details(statuses, reason, platform)
        suffix = f" ({', '.join(details)})" if details else ""
        rate_hint = (
            BILIBILI_LIMIT_HINT if platform == "bilibili"
            else INSTAGRAM_LIMIT_HINT if platform == "instagram"
            else None
        )
        return ErrorInfo(code="rate_limited", message=f"{label} is rate limiting requests{suffix}.",
                         hint=rate_hint)
    if failure.code in {"dns_error", "tls_error", "timeout"}:
        return failure
    if platform == "x" and "unsupported url" in reason and "/article/" in reason:
        return ErrorInfo(
            code="no_transcript",
            message="X Article pages do not have a downloadable video/audio stream.",
            hint="Use resolve_link / social-reader read to extract the article text.",
        )
    if statuses & {401, 403} or any(term in reason for term in (
        "sign in", "sign-in", "login", "log in", "private", "blocked", "cookies", "members-only", "not a bot", "bot detection",
    )):
        details = _auth_details(statuses, reason)
        suffix = f" ({', '.join(details)})" if details else ""
        message = (
            f"{label} requires sign-in to access subtitles for this video{suffix}."
            if "subtitle" in reason else f"{label} denied public access to this video{suffix}."
        )
        auth_hint = (
            "YouTube often blocks datacenter IPs. Residential connections work best." if platform == "youtube"
            else INSTAGRAM_LIMIT_HINT if platform == "instagram"
            else None
        )
        return ErrorInfo(code="auth_required", message=message, hint=auth_hint)
    if platform == "bilibili":
        if -404 not in statuses and not re.search(r"(?<!\w)-404\b", reason):
            return failure
    elif not (statuses & {404, 410} or any(term in reason for term in (
            "not found", "does not exist", "removed", "deleted"))):
        return failure
    return ErrorInfo(code="not_found", message=f"{label} could not find this video.")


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
    thumbnails = [record(entry) for entry in items(info.get("thumbnails")) if http_url(record(entry).get("url"))]
    best_thumb = next((entry for entry in reversed(thumbnails) if http_url(entry.get("url")) == thumbnail), None)
    if best_thumb is None and thumbnails:
        best_thumb = max(
            enumerate(thumbnails),
            key=lambda pair: (integer(pair[1].get("height")) or 0, integer(pair[1].get("width")) or 0, pair[0]),
        )[1]
    if thumbnail is None and best_thumb is not None:
        thumbnail = http_url(best_thumb.get("url"))

    video_lang = (text(info.get("language")) or "").casefold().split("-")[0]
    best_video: tuple[tuple[int, int, int, float], dict] | None = None
    best_audio: tuple[tuple[int, int, int, float], dict] | None = None
    for stream in [info, *items(info.get("requested_formats")), *items(info.get("formats"))]:
        stream = record(stream)
        if not http_url(stream.get("url")) or stream.get("ext") == "mhtml" or stream.get("protocol") == "mhtml":
            continue
        if stream.get("vcodec") == "none":
            if stream.get("acodec") == "none":
                continue
            note = " ".join(
                str(stream.get(k) or "") for k in ("format_note", "format", "format_id", "url")
            ).lower()
            dubbed = ("dubbed-auto" in note or "auto-dubbed" in note
                      or ("dubbed" in note and "original" not in note))
            original = (1 if (integer(stream.get("language_preference")) or 0) > 0
                        or "acont=original" in note or "original" in note else 0)
            stream_lang = (text(stream.get("language")) or "").casefold().split("-")[0]
            lang_match = 1 if (video_lang and stream_lang == video_lang) else 0
            bitrate = number(stream.get("abr")) or number(stream.get("tbr")) or 0.0
            score = (0 if dubbed else 1, original, lang_match, bitrate)
            if best_audio is None or score > best_audio[0]:
                best_audio = (score, stream)
        else:
            score = (
                integer(stream.get("height")) or 0,
                integer(stream.get("width")) or 0,
                1 if stream.get("acodec") not in {None, "none"} else 0,
                number(stream.get("tbr")) or 0.0,
            )
            if best_video is None or score > best_video[0]:
                best_video = (score, stream)

    media = []
    seen = set()
    for kind, picked in (("video", best_video[1] if best_video else None), ("audio", best_audio[1] if best_audio else None)):
        if picked is None:
            continue
        url = http_url(picked.get("url"))
        if url and url not in seen:
            seen.add(url)
            duration = number(picked.get("duration")) or number(info.get("duration"))
            media.append(MediaItem(
                type=kind,
                url=url,
                cover_url=thumbnail,
                width=integer(picked.get("width")),
                height=integer(picked.get("height")),
                duration_sec=duration,
                duration_source="metadata" if duration is not None else None,
            ))
    cover = best_thumb or ({"url": thumbnail} if thumbnail else None)
    if cover and (cover_url := http_url(cover.get("url"))) and cover_url not in seen:
        media.append(MediaItem(
            type="image", url=cover_url, width=integer(cover.get("width")), height=integer(cover.get("height")),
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
        media_status="confirmed_av",
    )


def resolve_metadata(result: ResolveResult, settings: Settings, extractor: Extract | None,
                     use_byo_cookie: bool) -> ResolveResult:
    from yt_dlp.utils import DownloadError, ExtractorError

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
