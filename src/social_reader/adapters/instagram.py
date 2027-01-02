import html as html_lib
import http.client
import json
import re
import zlib
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .._deadline import remaining as time_left
from .._media_cache import cached_lookup, short_link
from ..config import Settings
from ..cookies import cookie_header_for, cookie_hint, with_cookie_access
from ..schemas import Author, ErrorCode, ErrorInfo, MediaItem, ResolveResult
from ..url_guard import (
    DOMAINS,
    Resolver,
    UrlGuardError,
    classify_network_error,
    extract_url,
    guarded_public_media_download,
    guarded_stream,
    matches_domain,
    resolve_redirects,
    retry_transient,
    validate_url,
)
from ._fields import epoch_utc, hashtags, http_url, identifier, integer, items, number, record, text

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
IG_APP_ID = "936619743392459"
MAX_BODY_BYTES = 4 * 1024 * 1024
SHORTCODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
SHORTCODE_RE = re.compile(r"[A-Za-z0-9_-]{5,40}")
POST_PATH_RE = re.compile(
    r"^/(?:(?P<user>[A-Za-z0-9._]{1,30})/)?(?P<kind>p|reel|reels|tv)/(?P<id>[A-Za-z0-9_-]{5,40})(?:/.*)?$",
    re.IGNORECASE,
)
RESERVED_USERS = frozenset({
    "accounts", "explore", "share", "stories", "api", "graphql", "static", "oembed",
    "developer", "about", "legal", "direct", "emails", "challenge", "session", "web",
    "p", "reel", "reels", "tv", "audio",
})
AUDIO_PATH_RE = re.compile(r"^/(?:reels?|audio)/audio(?:/|$)", re.IGNORECASE)
STORIES_PATH_RE = re.compile(r"^/stories(?:/|$)", re.IGNORECASE)
ACCOUNTS_LOGIN_RE = re.compile(r"^/accounts/login(?:/|$)", re.IGNORECASE)
ADDITIONAL_DATA_RE = re.compile(r"window\.__additionalDataLoaded\s*\(\s*['\"][^'\"]*['\"]\s*,\s*")
CONTEXT_JSON_RE = re.compile(r'"contextJSON"\s*:\s*"')
JSON_MEDIA_KEYS_RE = re.compile(
    r'"(?P<key>xdt_shortcode_media|shortcode_media|xig_polaris_media|xdt_api__v1__media__shortcode__web_info)"\s*:\s*\{'
)
LD_JSON_RE = re.compile(
    r"""<script\b[^>]*\btype\s*=\s*["']application/ld\+json["'][^>]*>(.*?)</script>""",
    re.IGNORECASE | re.DOTALL,
)
ISO_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<mins>\d+)M)?(?:(?P<secs>\d+(?:\.\d+)?)S)?)?$",
    re.IGNORECASE,
)
STATIC_LOGO_RE = re.compile(r"(?:/rsrc\.php/|/static/images/|instagram[_-]logo|ig[_-]logo)", re.IGNORECASE)
GENERIC_SHELL_TEXT = frozenset({
    "instagram",
    "login • instagram",
    "login · instagram",
    "log in • instagram",
    "instagram photo",
    "instagram video",
    "view this post on instagram",
    "view this reel on instagram",
    "view this photo on instagram",
    "create an account or log in to instagram",
})
OG_TITLE_RE = re.compile(
    r'^(?P<name>.+?)(?:\s*\(@(?P<handle>[A-Za-z0-9._]{1,30})\))?\s+on\s+Instagram\s*:\s*["“](?P<caption>.*)["”]\s*$',
    re.IGNORECASE | re.DOTALL,
)
OG_DESC_RE = re.compile(
    r'^(?:(?P<likes>[0-9,]+)\s+likes?,\s*(?P<comments>[0-9,]+)\s+comments?\s*[-–—]\s*)?'
    r'(?P<handle>[A-Za-z0-9._]{1,30})\s+on\s+[^:]+:\s*["“](?P<caption>.*)["”]\.?\s*$',
    re.IGNORECASE | re.DOTALL,
)

INSTAGRAM_CLOUD_HINT = (
    "Instagram frequently blocks unauthenticated access from cloud/datacenter IPs. "
    f"Try from a residential network, or use a local cookie file. {cookie_hint('instagram')}"
)
INSTAGRAM_NOT_FOUND_HINT = "Verify that the Instagram post URL is complete and has not been deleted."
INSTAGRAM_UNSUPPORTED_MSG = (
    "Instagram profile, explore, and audio pages are not supported as single posts. "
    "Provide a specific /p/<shortcode>/, /reel/<shortcode>/, or /tv/<shortcode>/ URL."
)
MAX_MEDIA_PK = (1 << 64) - 1


def shortcode_to_pk(shortcode: str) -> int | None:
    """Decode a standard Instagram shortcode (<= 28 chars) to its 64-bit unsigned media ID."""
    if not shortcode or len(shortcode) > 28:
        return None
    pk = 0
    for ch in shortcode:
        idx = SHORTCODE_ALPHABET.find(ch)
        if idx < 0:
            return None
        pk = pk * 64 + idx
    return pk if 1 <= pk <= MAX_MEDIA_PK else None


def _canonical(kind: str, shortcode: str) -> str:
    norm = "reel" if kind in {"reel", "reels"} else ("tv" if kind == "tv" else "p")
    return f"https://www.instagram.com/{norm}/{shortcode}/"


def _parse_post_path(path: str) -> tuple[str, str, str | None] | None:
    """Parse an Instagram post path into (norm_kind, shortcode, optional_username)."""
    if AUDIO_PATH_RE.match(path):
        return None
    match = POST_PATH_RE.match(path)
    if match is None:
        return None
    user = match.group("user")
    if user and user.lower() in RESERVED_USERS:
        return None
    kind = match.group("kind").lower()
    shortcode = match.group("id")
    if kind in {"reel", "reels"} and shortcode.lower() == "audio":
        return None
    norm_kind = "reel" if kind in {"reel", "reels"} else ("tv" if kind == "tv" else "p")
    return norm_kind, shortcode, user


def _is_short_or_share_url(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").removesuffix(".").lower()
    path = (parts.path or "/").lower()
    return matches_domain(host, "instagr.am") or path.startswith("/share/") or path == "/share"


def _instagram_parts(
    url: str,
    *,
    settings: Settings,
    http_client: httpx.Client | None = None,
    resolver: Resolver | None = None,
    use_byo_cookie: bool = False,
) -> tuple[str, str, str, str | None]:
    """Validate, expand short/share links, and return (norm_kind, shortcode, canonical_url, user_hint)."""
    url = validate_url(url, resolve_dns=False, domains=DOMAINS["instagram"])
    expanded_from_short = False
    if _is_short_or_share_url(url):
        expanded_from_short = True
        url = short_link(
            url, "instagram", settings, http_client, resolver, resolve_redirects, DOMAINS["instagram"],
            use_byo_cookie=use_byo_cookie,
        )
        url = validate_url(url, resolve_dns=False, domains=DOMAINS["instagram"])
    parts = urlsplit(url)
    path = parts.path or "/"
    if ACCOUNTS_LOGIN_RE.match(path):
        if expanded_from_short:
            raise UrlGuardError(
                "auth_required",
                "Instagram redirected this short/share link to the login wall before exposing the post.",
                INSTAGRAM_CLOUD_HINT,
            )
        raise UrlGuardError(
            "auth_required",
            "This URL points to Instagram's login wall rather than a public post.",
            f"Provide a direct /p/<shortcode>/, /reel/<shortcode>/, or /tv/<shortcode>/ URL. {cookie_hint('instagram')}",
        )
    if STORIES_PATH_RE.match(path):
        raise UrlGuardError(
            "auth_required",
            "Instagram Stories require authentication and cannot be read publicly.",
            "Provide a public /p/<shortcode>/, /reel/<shortcode>/, or /tv/<shortcode>/ post link instead.",
        )
    parsed = _parse_post_path(path)
    if parsed is None:
        raise UrlGuardError("invalid_input", INSTAGRAM_UNSUPPORTED_MSG)
    norm_kind, shortcode, user_hint = parsed
    return norm_kind, shortcode, _canonical(norm_kind, shortcode), user_hint


def instagram_target(
    url: str,
    *,
    settings: Settings,
    http_client: httpx.Client | None = None,
    resolver: Resolver | None = None,
    use_byo_cookie: bool = False,
) -> tuple[str, str]:
    _, shortcode, canonical_url, _ = _instagram_parts(
        url, settings=settings, http_client=http_client, resolver=resolver, use_byo_cookie=use_byo_cookie,
    )
    return shortcode, canonical_url


def _has_incomplete_compressed_stream(response: httpx.Response) -> bool:
    pending = [getattr(response, "_decoder", None)]
    while pending:
        decoder = pending.pop()
        if decoder is None:
            continue
        children = getattr(decoder, "children", None)
        if children:
            pending.extend(children)
        decompressor = getattr(decoder, "decompressor", None)
        if decompressor is not None and getattr(decompressor, "eof", True) is False:
            return True
    return False


def _fetch_instagram(
    url: str,
    *,
    headers: dict[str, str],
    settings: Settings,
    http_client: httpx.Client | None,
    resolver: Resolver | None,
) -> tuple[int, str, str]:
    """Fetch an instagram.com URL with guarded_stream, follow_redirects=False, and 4 MiB body cap."""
    def request() -> tuple[int, str, str]:
        with guarded_stream(
            "GET",
            url,
            timeout=settings.timeout_sec,
            client=http_client,
            resolver=resolver,
            headers=headers,
            domains=("instagram.com",),
            allow_fake_ip=settings.allow_fake_ip,
            trust_env_proxy=settings.trust_env_proxy,
            use_system_certs=settings.use_system_certs,
            proxy_url=settings.proxy_for("instagram"),
        ) as response:
            status = response.status_code
            location = response.headers.get("Location") or ""
            if status in {301, 302, 303, 307, 308}:
                return status, location, ""
            expected_length = None
            encoding = (response.headers.get("Content-Encoding") or "").strip().lower()
            if encoding in {"", "identity"}:
                raw_len = response.headers.get("Content-Length")
                if raw_len is not None:
                    try:
                        parsed_len = int(raw_len.strip())
                        if parsed_len >= 0:
                            expected_length = parsed_len
                    except ValueError:
                        pass
                if expected_length is not None and expected_length > MAX_BODY_BYTES:
                    raise ValueError("The Instagram response exceeded the 4 MiB size limit.")
            body = bytearray()
            for chunk in response.iter_bytes(chunk_size=64 * 1024):
                time_left()
                body.extend(chunk)
                if len(body) > MAX_BODY_BYTES:
                    raise ValueError("The Instagram response exceeded the 4 MiB size limit.")
            if expected_length is not None and len(body) < expected_length:
                raise http.client.IncompleteRead(bytes(body), expected_length - len(body))
            if _has_incomplete_compressed_stream(response):
                raise httpx.DecodingError("Truncated compressed response stream.")
            return status, location, body.decode(response.encoding or "utf-8", errors="replace")

    return retry_transient(request)


def _is_login_redirect(status: int, location: str) -> bool:
    if status not in {301, 302, 303, 307, 308} or not location:
        return False
    lowered = location.lower()
    return "/accounts/login" in lowered or "/challenge/" in lowered


def _is_generic_shell_text(value: str | None) -> bool:
    if not value:
        return True
    cleaned = " ".join(value.split()).strip().lower()
    return cleaned in GENERIC_SHELL_TEXT


def _is_static_asset_url(url: str | None) -> bool:
    if not url:
        return True
    return bool(STATIC_LOGO_RE.search(url))


def _has_usable_content(result: ResolveResult) -> bool:
    has_text = bool(result.text_content and not _is_generic_shell_text(result.text_content))
    has_media = any(not _is_static_asset_url(m.url) for m in result.media_urls)
    has_author = bool(
        result.author
        and (
            (result.author.handle and result.author.handle.lower() != "instagram")
            or (result.author.name and not _is_generic_shell_text(result.author.name))
        )
    )
    return has_text or has_media or has_author


def _iso_duration_seconds(raw: str | None) -> float | None:
    if not isinstance(raw, str):
        return None
    match = ISO_DURATION_RE.fullmatch(raw.strip())
    if not match:
        return None
    days = int(match.group("days") or 0)
    hours = int(match.group("hours") or 0)
    mins = int(match.group("mins") or 0)
    secs = float(match.group("secs") or 0.0)
    total = days * 86400 + hours * 3600 + mins * 60 + secs
    return total if total > 0 else None


def _iso_timestamp(value: Any) -> str | None:
    if ts := epoch_utc(value):
        return ts
    raw = text(value)
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC).isoformat()
    except ValueError:
        return None


def _gql_caption(media: dict) -> str:
    edges = items(record(media.get("edge_media_to_caption")).get("edges"))
    for edge in edges:
        if caption := text(record(record(edge).get("node")).get("text")):
            return caption
    cap = media.get("caption")
    if isinstance(cap, dict):
        return text(cap.get("text")) or ""
    return text(cap) or ""


def _normalize_gql_media(media: dict, kind: str, shortcode: str, canonical_url: str) -> ResolveResult | None:
    returned_code = text(media.get("shortcode")) or text(media.get("code"))
    if returned_code and returned_code != shortcode:
        return None

    caption = _gql_caption(media)
    title = text(media.get("title"))
    owner = record(media.get("owner") or media.get("user"))
    handle = text(owner.get("username"))
    name = text(owner.get("full_name")) or handle
    author_id = identifier(owner.get("id") or owner.get("pk"))
    author = (
        Author(
            name=name,
            handle=handle,
            id=author_id,
            url=f"https://www.instagram.com/{handle}/" if handle else None,
        )
        if (handle or name or author_id)
        else None
    )
    published_at = _iso_timestamp(media.get("taken_at_timestamp") or media.get("taken_at"))

    metrics: dict[str, int] = {}
    for metric_key, candidates in (
        (
            "likes",
            (
                record(media.get("edge_media_preview_like")).get("count"),
                record(media.get("edge_liked_by")).get("count"),
                media.get("like_count"),
            ),
        ),
        (
            "comments",
            (
                record(media.get("edge_media_to_comment")).get("count"),
                record(media.get("edge_media_preview_comment")).get("count"),
                record(media.get("edge_media_to_parent_comment")).get("count"),
                media.get("comment_count"),
            ),
        ),
        (
            "views",
            (
                media.get("video_play_count"),
                media.get("video_view_count"),
                media.get("play_count"),
                media.get("view_count"),
            ),
        ),
    ):
        for candidate in candidates:
            if (count := integer(candidate)) is not None:
                metrics[metric_key] = count
                break

    media_items: list[MediaItem] = []
    has_video = False
    sidecar_edges = items(record(media.get("edge_sidecar_to_children")).get("edges"))
    typename = text(media.get("__typename")) or ""
    product_type = (text(media.get("product_type")) or "").lower()

    if sidecar_edges:
        for edge in sidecar_edges:
            node = record(record(edge).get("node"))
            if not node:
                continue
            dims = record(node.get("dimensions"))
            w = integer(dims.get("width")) or integer(node.get("original_width"))
            h = integer(dims.get("height")) or integer(node.get("original_height"))
            display_url = http_url(node.get("display_url") or node.get("thumbnail_src") or node.get("display_src"))
            video_url = http_url(node.get("video_url"))
            node_is_video = bool(node.get("is_video")) or bool(video_url) or text(node.get("__typename")) == "GraphVideo"
            if node_is_video:
                has_video = True
                dur = number(node.get("video_duration"))
                if video_url:
                    media_items.append(MediaItem(
                        type="video",
                        url=video_url,
                        cover_url=display_url if not _is_static_asset_url(display_url) else None,
                        width=w,
                        height=h,
                        duration_sec=dur,
                        duration_source="metadata" if dur is not None else None,
                    ))
                elif display_url and not _is_static_asset_url(display_url):
                    media_items.append(MediaItem(type="image", url=display_url, width=w, height=h))
            elif display_url and not _is_static_asset_url(display_url):
                media_items.append(MediaItem(
                    type="image",
                    url=display_url,
                    alt_text=text(node.get("accessibility_caption")),
                    width=w,
                    height=h,
                ))
        confirmed_type = True
    else:
        dims = record(media.get("dimensions"))
        w = integer(dims.get("width")) or integer(media.get("original_width"))
        h = integer(dims.get("height")) or integer(media.get("original_height"))
        display_url = http_url(media.get("display_url") or media.get("thumbnail_src") or media.get("display_src"))
        video_url = http_url(media.get("video_url"))
        is_video_flag = media.get("is_video")
        node_is_video = (
            bool(is_video_flag)
            or bool(video_url)
            or typename == "GraphVideo"
            or product_type in {"clips", "igtv"}
        )
        if node_is_video:
            has_video = True
            dur = number(media.get("video_duration"))
            if video_url:
                media_items.append(MediaItem(
                    type="video",
                    url=video_url,
                    cover_url=display_url if not _is_static_asset_url(display_url) else None,
                    width=w,
                    height=h,
                    duration_sec=dur,
                    duration_source="metadata" if dur is not None else None,
                ))
            elif display_url and not _is_static_asset_url(display_url):
                media_items.append(MediaItem(type="image", url=display_url, width=w, height=h))
        elif display_url and not _is_static_asset_url(display_url):
            media_items.append(MediaItem(
                type="image",
                url=display_url,
                alt_text=text(media.get("accessibility_caption")),
                width=w,
                height=h,
            ))
        confirmed_type = is_video_flag is False or typename == "GraphImage"

    if has_video or kind in {"reel", "tv"}:
        media_status = "confirmed_av"
    elif confirmed_type and media_items and not has_video:
        media_status = "confirmed_non_av"
    else:
        media_status = "unknown"

    result = ResolveResult(
        platform="instagram",
        id=shortcode,
        canonical_url=canonical_url,
        title=title,
        author=author,
        published_at=published_at,
        text_content=caption,
        tags=hashtags([], caption),
        public_metrics=metrics,
        media_urls=media_items,
        media_status=media_status,
    )
    return result if _has_usable_content(result) else None


def _best_rest_image(item: dict) -> tuple[str | None, int | None, int | None]:
    candidates = items(record(item.get("image_versions2")).get("candidates"))
    best: tuple[int, str, int | None, int | None] | None = None
    for entry in candidates:
        cand = record(entry)
        url = http_url(cand.get("url"))
        if not url or _is_static_asset_url(url):
            continue
        w, h = integer(cand.get("width")), integer(cand.get("height"))
        area = (w or 0) * (h or 0)
        if best is None or area > best[0]:
            best = (area, url, w, h)
    if best:
        return best[1], best[2], best[3]
    fallback = http_url(item.get("display_url") or item.get("thumbnail_url"))
    if fallback and not _is_static_asset_url(fallback):
        return fallback, integer(item.get("original_width")), integer(item.get("original_height"))
    return None, None, None


def _best_rest_video(item: dict, settings: Settings | None = None) -> tuple[str | None, int | None, int | None]:
    versions = items(item.get("video_versions"))
    valid: list[tuple[int, int, str, int | None, int | None]] = []
    for entry in versions:
        cand = record(entry)
        url = http_url(cand.get("url"))
        if not url:
            continue
        w, h = integer(cand.get("width")), integer(cand.get("height"))
        valid.append((h or 0, w or 0, url, w, h))
    if not valid:
        fallback = http_url(item.get("video_url"))
        return (fallback, integer(item.get("original_width")), integer(item.get("original_height"))) if fallback else (None, None, None)
    if settings and settings.preview_max_height:
        fitting = [v for v in valid if 0 < v[0] <= settings.preview_max_height]
        if fitting:
            picked = max(fitting, key=lambda v: (v[0], v[1]))
            return picked[2], picked[3], picked[4]
    picked = max(valid, key=lambda v: (v[0], v[1]))
    return picked[2], picked[3], picked[4]


def _normalize_rest_media(
    item: dict, kind: str, shortcode: str, canonical_url: str, *, settings: Settings | None = None,
) -> ResolveResult | None:
    returned_code = text(item.get("code")) or text(item.get("shortcode"))
    if returned_code and returned_code != shortcode:
        return None

    cap_obj = item.get("caption")
    caption = text(record(cap_obj).get("text")) if isinstance(cap_obj, dict) else (text(cap_obj) or "")
    caption = caption or ""
    title = text(item.get("title"))

    user = record(item.get("user") or item.get("owner"))
    handle = text(user.get("username"))
    name = text(user.get("full_name")) or handle
    author_id = identifier(user.get("pk") or user.get("id"))
    author = (
        Author(
            name=name,
            handle=handle,
            id=author_id,
            url=f"https://www.instagram.com/{handle}/" if handle else None,
        )
        if (handle or name or author_id)
        else None
    )
    published_at = _iso_timestamp(item.get("taken_at"))

    metrics: dict[str, int] = {}
    for metric_key, fields in (
        ("likes", ("like_count",)),
        ("comments", ("comment_count",)),
        ("views", ("play_count", "ig_play_count", "view_count")),
    ):
        for field in fields:
            if (count := integer(item.get(field))) is not None:
                metrics[metric_key] = count
                break

    media_type = integer(item.get("media_type"))
    media_items: list[MediaItem] = []
    has_video = False

    if media_type == 8 or items(item.get("carousel_media")):
        for sub_raw in items(item.get("carousel_media")):
            sub = record(sub_raw)
            if not sub:
                continue
            sub_type = integer(sub.get("media_type"))
            img_url, img_w, img_h = _best_rest_image(sub)
            vid_url, vid_w, vid_h = _best_rest_video(sub, settings)
            if sub_type == 2 or vid_url:
                has_video = True
                dur = number(sub.get("video_duration"))
                if vid_url:
                    media_items.append(MediaItem(
                        type="video",
                        url=vid_url,
                        cover_url=img_url,
                        width=vid_w,
                        height=vid_h,
                        duration_sec=dur,
                        duration_source="metadata" if dur is not None else None,
                    ))
                elif img_url:
                    media_items.append(MediaItem(type="image", url=img_url, width=img_w, height=img_h))
            elif img_url:
                media_items.append(MediaItem(
                    type="image",
                    url=img_url,
                    alt_text=text(sub.get("accessibility_caption")),
                    width=img_w,
                    height=img_h,
                ))
    elif media_type == 2 or items(item.get("video_versions")) or http_url(item.get("video_url")):
        has_video = True
        img_url, img_w, img_h = _best_rest_image(item)
        vid_url, vid_w, vid_h = _best_rest_video(item, settings)
        dur = number(item.get("video_duration"))
        if vid_url:
            media_items.append(MediaItem(
                type="video",
                url=vid_url,
                cover_url=img_url,
                width=vid_w,
                height=vid_h,
                duration_sec=dur,
                duration_source="metadata" if dur is not None else None,
            ))
        elif img_url:
            media_items.append(MediaItem(type="image", url=img_url, width=img_w, height=img_h))
    else:
        img_url, img_w, img_h = _best_rest_image(item)
        if img_url:
            media_items.append(MediaItem(
                type="image",
                url=img_url,
                alt_text=text(item.get("accessibility_caption")),
                width=img_w,
                height=img_h,
            ))

    if has_video or media_type == 2 or kind in {"reel", "tv"}:
        media_status = "confirmed_av"
    elif media_type in {1, 8} and not has_video:
        media_status = "confirmed_non_av"
    else:
        media_status = "unknown"

    result = ResolveResult(
        platform="instagram",
        id=shortcode,
        canonical_url=canonical_url,
        title=title,
        author=author,
        published_at=published_at,
        text_content=caption,
        tags=hashtags([], caption),
        public_metrics=metrics,
        media_urls=media_items,
        media_status=media_status,
    )
    return result if _has_usable_content(result) else None


def _extract_embedded_json_result(
    html: str, kind: str, shortcode: str, canonical_url: str, *, settings: Settings | None = None,
) -> ResolveResult | None:
    decoder = json.JSONDecoder()

    # 1. window.__additionalDataLoaded('extra', {...})
    for match in ADDITIONAL_DATA_RE.finditer(html):
        try:
            data, _ = decoder.raw_decode(html, match.end())
        except json.JSONDecodeError:
            continue
        obj = record(data)
        media = (
            record(obj.get("shortcode_media"))
            or record(record(obj.get("graphql")).get("shortcode_media"))
            or (obj if any(k in obj for k in ("shortcode", "display_url", "video_url", "edge_media_to_caption")) else {})
        )
        if media and (res := _normalize_gql_media(media, kind, shortcode, canonical_url)):
            return res

    # 2. "contextJSON": "{...}"
    for match in CONTEXT_JSON_RE.finditer(html):
        quote_start = match.end() - 1
        try:
            raw_str, _ = decoder.raw_decode(html, quote_start)
            if not isinstance(raw_str, str):
                continue
            ctx = record(json.loads(raw_str))
        except json.JSONDecodeError:
            continue
        media = (
            record(record(ctx.get("gql_data")).get("shortcode_media"))
            or record(ctx.get("shortcode_media"))
            or record(record(ctx.get("context")).get("media"))
            or record(ctx.get("media"))
        )
        if media:
            if media.get("media_type") is not None or media.get("image_versions2") or media.get("video_versions"):
                if res := _normalize_rest_media(media, kind, shortcode, canonical_url, settings=settings):
                    return res
            if res := _normalize_gql_media(media, kind, shortcode, canonical_url):
                return res

    # 3. Direct GraphQL / Relay / Polaris keys
    for match in JSON_MEDIA_KEYS_RE.finditer(html):
        key = match.group("key")
        obj_start = match.end() - 1
        try:
            data, _ = decoder.raw_decode(html, obj_start)
        except json.JSONDecodeError:
            continue
        obj = record(data)
        if not obj:
            continue
        if key == "xig_polaris_media":
            candidate = record(obj.get("if_not_gated_logged_out")) or obj
        elif key == "xdt_api__v1__media__shortcode__web_info":
            media_list = items(obj.get("items"))
            candidate = record(media_list[0]) if media_list else {}
        else:
            candidate = obj
        if not candidate:
            continue
        if candidate.get("media_type") is not None or candidate.get("image_versions2") or candidate.get("video_versions"):
            if res := _normalize_rest_media(candidate, kind, shortcode, canonical_url, settings=settings):
                return res
        if res := _normalize_gql_media(candidate, kind, shortcode, canonical_url):
            return res

    return None


_VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"})


class _EmbedDomParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.username: str | None = None
        self.caption_parts: list[str] = []
        self.images: list[tuple[str, str | None]] = []
        self.videos: list[str] = []
        self.has_video_marker: bool = False
        self._in_username = 0
        self._in_caption = 0
        self._skip_caption_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = set(attr_map.get("class", "").split())
        tag_lower = tag.lower()

        if classes & {"VideoSpritePlayButton", "EmbedVideo", "WatchOnInstagram", "VideoIndicator"}:
            self.has_video_marker = True

        if tag_lower == "video":
            self.has_video_marker = True
            if src := http_url(attr_map.get("src")):
                self.videos.append(src)
        elif tag_lower == "source":
            if src := http_url(attr_map.get("src")):
                if "video" in attr_map.get("type", "").lower() or self.has_video_marker:
                    self.videos.append(src)
        elif tag_lower == "img":
            if "EmbeddedMediaImage" in classes:
                src = http_url(attr_map.get("src"))
                if src and not _is_static_asset_url(src):
                    self.images.append((src, text(attr_map.get("alt"))))

        if tag_lower == "br" and self._in_caption > 0 and self._skip_caption_depth == 0:
            self.caption_parts.append("\n")

        if tag_lower in _VOID_TAGS:
            return

        if self._in_caption > 0:
            if self._skip_caption_depth > 0 or (classes & {"CaptionUsername", "CaptionComments"}):
                self._skip_caption_depth += 1
            else:
                self._in_caption += 1
        elif "Caption" in classes:
            self._in_caption = 1

        if self._in_username > 0:
            self._in_username += 1
        elif classes & {"UsernameText", "Username"}:
            self._in_username = 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in _VOID_TAGS:
            return
        if self._in_username > 0:
            self._in_username -= 1
        if self._skip_caption_depth > 0:
            self._skip_caption_depth -= 1
        elif self._in_caption > 0:
            self._in_caption -= 1

    def handle_data(self, data: str) -> None:
        if self._in_username > 0 and not self.username:
            cleaned = data.strip().lstrip("@")
            if cleaned and cleaned.lower() != "instagram":
                self.username = cleaned
        if self._in_caption > 0 and self._skip_caption_depth == 0:
            self.caption_parts.append(data)


def _parse_embed_dom(html: str, kind: str, shortcode: str, canonical_url: str) -> ResolveResult | None:
    parser = _EmbedDomParser()
    parser.feed(html)
    parser.close()

    caption = "\n".join(line.strip() for line in "".join(parser.caption_parts).splitlines()).strip()
    if _is_generic_shell_text(caption):
        caption = ""

    handle = parser.username
    author = Author(name=handle, handle=handle, url=f"https://www.instagram.com/{handle}/") if handle else None

    media_items: list[MediaItem] = []
    seen: set[str] = set()
    cover = parser.images[0][0] if parser.images else None
    for vid in parser.videos:
        if vid not in seen:
            seen.add(vid)
            media_items.append(MediaItem(type="video", url=vid, cover_url=cover))
    if not media_items:
        for img_url, alt in parser.images:
            if img_url not in seen:
                seen.add(img_url)
                media_items.append(MediaItem(type="image", url=img_url, alt_text=alt))

    if parser.videos or parser.has_video_marker or kind in {"reel", "tv"}:
        media_status = "confirmed_av"
    elif parser.images and kind == "p":
        media_status = "confirmed_non_av"
    else:
        media_status = "unknown"

    result = ResolveResult(
        platform="instagram",
        id=shortcode,
        canonical_url=canonical_url,
        author=author,
        text_content=caption,
        tags=hashtags([], caption),
        media_urls=media_items,
        media_status=media_status,
    )
    return result if _has_usable_content(result) else None


def _parse_embed_captioned(
    html: str, kind: str, shortcode: str, canonical_url: str, *, settings: Settings | None = None,
) -> ResolveResult | None:
    return (
        _extract_embedded_json_result(html, kind, shortcode, canonical_url, settings=settings)
        or _parse_embed_dom(html, kind, shortcode, canonical_url)
    )


def _parse_ld_json(html: str, kind: str, shortcode: str, canonical_url: str) -> ResolveResult | None:
    for match in LD_JSON_RE.finditer(html):
        raw = html_lib.unescape(match.group(1)).strip()
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        entries = parsed if isinstance(parsed, list) else [parsed]
        for entry_raw in entries:
            entry = record(entry_raw)
            if not entry:
                continue
            ld_type = str(entry.get("@type") or "").lower()
            if ld_type and ld_type not in {"socialmediaposting", "videoobject", "imageobject", "mediaobject"}:
                continue

            caption = (
                text(entry.get("caption"))
                or text(entry.get("articleBody"))
                or text(entry.get("description"))
                or ""
            )
            if _is_generic_shell_text(caption):
                caption = ""
            title = text(entry.get("headline")) or text(entry.get("name"))
            if _is_generic_shell_text(title):
                title = None

            author_raw = entry.get("author")
            if isinstance(author_raw, list) and author_raw:
                author_raw = author_raw[0]
            author_obj = record(author_raw)
            handle = (text(author_obj.get("alternateName")) or "").lstrip("@") or None
            name = text(author_obj.get("name")) or handle
            if _is_generic_shell_text(name):
                name = None
            author_url = http_url(author_obj.get("url")) or (f"https://www.instagram.com/{handle}/" if handle else None)
            author = Author(name=name, handle=handle, url=author_url) if (name or handle or author_url) else None

            published_at = _iso_timestamp(
                entry.get("uploadDate") or entry.get("datePublished") or entry.get("dateCreated")
            )

            metrics: dict[str, int] = {}
            stats_raw = entry.get("interactionStatistic")
            stats_list = stats_raw if isinstance(stats_raw, list) else ([stats_raw] if isinstance(stats_raw, dict) else [])
            for stat_raw in stats_list:
                stat = record(stat_raw)
                itype = str(stat.get("interactionType") or "").lower()
                count = integer(stat.get("userInteractionCount"))
                if count is None:
                    continue
                if "like" in itype:
                    metrics["likes"] = count
                elif "comment" in itype:
                    metrics["comments"] = count
                elif "watch" in itype or "view" in itype:
                    metrics["views"] = count

            media_items: list[MediaItem] = []
            has_video = ld_type == "videoobject"
            content_url = http_url(entry.get("contentUrl"))
            thumb_raw = entry.get("thumbnailUrl")
            thumb = http_url(thumb_raw[0] if isinstance(thumb_raw, list) and thumb_raw else thumb_raw)
            if _is_static_asset_url(thumb):
                thumb = None
            dur = _iso_duration_seconds(entry.get("duration")) or number(entry.get("duration"))

            if has_video:
                if content_url:
                    media_items.append(MediaItem(
                        type="video",
                        url=content_url,
                        cover_url=thumb,
                        duration_sec=dur,
                        duration_source="metadata" if dur is not None else None,
                    ))
                elif thumb:
                    media_items.append(MediaItem(type="image", url=thumb))
            else:
                img_candidates: list[str] = []
                if content_url and not _is_static_asset_url(content_url):
                    img_candidates.append(content_url)
                img_field = entry.get("image")
                img_list = img_field if isinstance(img_field, list) else ([img_field] if img_field is not None else [])
                for img_entry in img_list:
                    img_url = http_url(record(img_entry).get("url")) if isinstance(img_entry, dict) else http_url(img_entry)
                    if img_url and not _is_static_asset_url(img_url) and img_url not in img_candidates:
                        img_candidates.append(img_url)
                if not img_candidates and thumb:
                    img_candidates.append(thumb)
                for img_url in img_candidates:
                    media_items.append(MediaItem(type="image", url=img_url))

            if has_video or kind in {"reel", "tv"}:
                media_status = "confirmed_av"
            elif ld_type == "imageobject" and kind == "p" and media_items:
                media_status = "confirmed_non_av"
            else:
                media_status = "unknown"

            result = ResolveResult(
                platform="instagram",
                id=shortcode,
                canonical_url=canonical_url,
                title=title,
                author=author,
                published_at=published_at,
                text_content=caption,
                tags=hashtags([], caption),
                public_metrics=metrics,
                media_urls=media_items,
                media_status=media_status,
            )
            if _has_usable_content(result):
                return result
    return None


class _MetaTagParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "meta":
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        key = (attr_map.get("property") or attr_map.get("name") or "").strip().lower()
        content = attr_map.get("content", "").strip()
        if key and content and key not in self.meta:
            self.meta[key] = content


def _parse_open_graph(html: str, kind: str, shortcode: str, canonical_url: str) -> ResolveResult | None:
    parser = _MetaTagParser()
    parser.feed(html)
    parser.close()
    meta = parser.meta
    if not meta:
        return None

    og_title = meta.get("og:title") or ""
    og_desc = meta.get("og:description") or ""
    meta_desc = meta.get("description") or ""
    og_type = (meta.get("og:type") or "").lower()
    og_image = http_url(meta.get("og:image"))
    if _is_static_asset_url(og_image):
        og_image = None
    og_video = http_url(meta.get("og:video:secure_url") or meta.get("og:video"))

    handle: str | None = None
    name: str | None = None
    caption = ""
    metrics: dict[str, int] = {}

    if match := OG_DESC_RE.match(meta_desc or og_desc):
        handle = text(match.group("handle"))
        caption = text(match.group("caption")) or ""
        if raw_likes := match.group("likes"):
            if (likes := integer(raw_likes.replace(",", ""))) is not None:
                metrics["likes"] = likes
        if raw_comments := match.group("comments"):
            if (comments := integer(raw_comments.replace(",", ""))) is not None:
                metrics["comments"] = comments

    if match := OG_TITLE_RE.match(og_title):
        name = text(match.group("name"))
        handle = handle or text(match.group("handle"))
        if not caption:
            caption = text(match.group("caption")) or ""

    if not caption:
        for candidate in (og_desc, meta_desc):
            if candidate and not _is_generic_shell_text(candidate):
                caption = candidate
                break

    if _is_generic_shell_text(caption):
        caption = ""
    if _is_generic_shell_text(name):
        name = None

    title = None
    if og_title and not _is_generic_shell_text(og_title) and not OG_TITLE_RE.match(og_title):
        title = og_title

    author = (
        Author(
            name=name or handle,
            handle=handle,
            url=f"https://www.instagram.com/{handle}/" if handle else None,
        )
        if (name or handle)
        else None
    )

    media_items: list[MediaItem] = []
    if og_video:
        media_items.append(MediaItem(type="video", url=og_video, cover_url=og_image))
    elif og_image:
        media_items.append(MediaItem(type="image", url=og_image))

    if og_video or og_type.startswith("video") or kind in {"reel", "tv"}:
        media_status = "confirmed_av"
    else:
        media_status = "unknown"

    result = ResolveResult(
        platform="instagram",
        id=shortcode,
        canonical_url=canonical_url,
        title=title,
        author=author,
        text_content=caption,
        tags=hashtags([], caption),
        public_metrics=metrics,
        media_urls=media_items,
        media_status=media_status,
    )
    return result if _has_usable_content(result) else None


def _parse_public_page(
    html: str, kind: str, shortcode: str, canonical_url: str, *, settings: Settings | None = None,
) -> ResolveResult | None:
    return (
        _extract_embedded_json_result(html, kind, shortcode, canonical_url, settings=settings)
        or _parse_ld_json(html, kind, shortcode, canonical_url)
        or _parse_open_graph(html, kind, shortcode, canonical_url)
    )


def _diagnose_ruling(
    kind: str,
    shortcode: str,
    primary_status: int,
    primary_location: str,
    *,
    settings: Settings,
    http_client: httpx.Client | None,
    resolver: Resolver | None,
) -> ErrorInfo:
    """Use Instagram's fast login-free get_ruling_for_content endpoint to distinguish 404 vs restricted vs login wall."""
    pk = shortcode_to_pk(shortcode)
    if pk is None and len(shortcode) <= 28:
        return ErrorInfo(
            code="not_found",
            message="Instagram could not find this post (it may have been deleted or the shortcode is invalid).",
            hint=INSTAGRAM_NOT_FOUND_HINT,
        )
    if pk is not None:
        ruling_url = f"https://www.instagram.com/api/v1/web/get_ruling_for_content/?content_type=MEDIA&target_id={pk}"
        ruling_headers = {
            "User-Agent": BROWSER_UA,
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "X-IG-App-ID": IG_APP_ID,
            "Referer": _canonical(kind, shortcode),
        }
        try:
            r_status, _, r_body = _fetch_instagram(
                ruling_url, headers=ruling_headers, settings=settings, http_client=http_client, resolver=resolver,
            )
            if r_status == 404:
                return ErrorInfo(
                    code="not_found",
                    message="Instagram could not find this post (it may have been deleted or the shortcode is invalid).",
                    hint=INSTAGRAM_NOT_FOUND_HINT,
                )
            if r_status == 200 and r_body:
                payload = record(json.loads(r_body))
                r_title = text(payload.get("title"))
                r_desc = text(payload.get("description"))
                if r_title or r_desc:
                    detail = f"{r_title}: {r_desc}" if (r_title and r_desc) else (r_title or r_desc)
                    return ErrorInfo(
                        code="auth_required",
                        message=f"Instagram restricted public access to this post ({detail}).",
                        hint=f"This post has age, region, or visibility restrictions. {cookie_hint('instagram')}",
                    )
        except (UrlGuardError, httpx.HTTPError, http.client.HTTPException, OSError, zlib.error, EOFError, ValueError):
            pass

    if primary_status == 429:
        return ErrorInfo(
            code="rate_limited",
            message="Instagram rate-limited anonymous requests from this network (HTTP 429).",
            hint=INSTAGRAM_CLOUD_HINT,
        )
    if primary_status in {404, 410}:
        return ErrorInfo(
            code="not_found",
            message="Instagram could not find this post (it may have been deleted or the shortcode is invalid).",
            hint=INSTAGRAM_NOT_FOUND_HINT,
        )
    long_note = (
        " This long shortcode may also belong to a private or restricted post."
        if len(shortcode) > 28
        else ""
    )
    if _is_login_redirect(primary_status, primary_location):
        return ErrorInfo(
            code="auth_required",
            message=(
                "Instagram redirected this public post to the login wall "
                f"(anonymous/datacenter IP access is restricted by Instagram).{long_note}"
            ),
            hint=INSTAGRAM_CLOUD_HINT,
        )
    if primary_status in {401, 403}:
        return ErrorInfo(
            code="auth_required",
            message=(
                f"Instagram required authentication for this post (HTTP {primary_status}; "
                f"anonymous/datacenter IP access is restricted by Instagram).{long_note}"
            ),
            hint=INSTAGRAM_CLOUD_HINT,
        )
    if primary_status >= 400:
        return ErrorInfo(
            code="upstream_error",
            message=f"Instagram returned HTTP {primary_status} without usable post metadata.",
            hint=INSTAGRAM_CLOUD_HINT,
        )
    return ErrorInfo(
        code="auth_required",
        message=(
            "Instagram returned an empty or login-gated page without usable post metadata "
            f"(anonymous/datacenter IP access is restricted by Instagram).{long_note}"
        ),
        hint=INSTAGRAM_CLOUD_HINT,
    )


def resolve_instagram(
    url: str,
    *,
    settings: Settings | None = None,
    http_client: httpx.Client | None = None,
    resolver: Resolver | None = None,
    use_byo_cookie: bool = False,
) -> ResolveResult:
    settings = settings or Settings.from_env()
    shortcode: str | None = None
    canonical_url: str | None = None

    def error(code: ErrorCode, message: str, hint: str | None = None) -> ResolveResult:
        return ResolveResult(
            ok=False,
            platform="instagram",
            id=shortcode,
            canonical_url=canonical_url,
            error=ErrorInfo(code=code, message=message, hint=hint),
        )

    try:
        kind, shortcode, canonical_url, _ = _instagram_parts(
            extract_url(url),
            settings=settings,
            http_client=http_client,
            resolver=resolver,
            use_byo_cookie=use_byo_cookie,
        )
    except UrlGuardError as exc:
        return error(exc.code, exc.message, exc.hint)

    html_headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }

    def attempt_unauthenticated() -> ResolveResult:
        embed_url = f"https://www.instagram.com/{kind}/{shortcode}/embed/captioned/"
        status, location, body = _fetch_instagram(
            embed_url, headers=html_headers, settings=settings, http_client=http_client, resolver=resolver,
        )
        if status == 200 and body:
            if parsed := _parse_embed_captioned(body, kind, shortcode, canonical_url, settings=settings):
                return parsed

        # Skip redundant public-page fetch if Step 1 already hit login wall (e.g. is_from_rle) or 429/401.
        login_or_limited = _is_login_redirect(status, location) or status in {401, 429}
        if not login_or_limited:
            page_status, page_location, page_body = _fetch_instagram(
                canonical_url, headers=html_headers, settings=settings, http_client=http_client, resolver=resolver,
            )
            if page_status == 200 and page_body:
                if parsed := _parse_public_page(page_body, kind, shortcode, canonical_url, settings=settings):
                    return parsed
            status, location = page_status, page_location

        diag = _diagnose_ruling(
            kind, shortcode, status, location,
            settings=settings, http_client=http_client, resolver=resolver,
        )
        return error(diag.code, diag.message, diag.hint)

    def attempt_authenticated() -> ResolveResult:
        pk = shortcode_to_pk(shortcode)
        api_url = f"https://www.instagram.com/api/v1/media/{pk}/info/" if pk is not None else None
        api_cookie = cookie_header_for(api_url, "instagram", settings) if api_url is not None else None
        page_cookie = cookie_header_for(canonical_url, "instagram", settings)
        if not api_cookie and not page_cookie:
            return error(
                "auth_required",
                "The provided cookie file contains no valid instagram.com session cookies.",
                cookie_hint("instagram"),
            )

        if api_url is not None and api_cookie:
            api_headers = {
                "User-Agent": BROWSER_UA,
                "Accept": "application/json, */*",
                "Accept-Language": "en-US,en;q=0.9",
                "X-IG-App-ID": IG_APP_ID,
                "Referer": "https://www.instagram.com/",
                "Cookie": api_cookie,
            }
            status, location, body = _fetch_instagram(
                api_url, headers=api_headers, settings=settings, http_client=http_client, resolver=resolver,
            )
            if _is_login_redirect(status, location) or status == 401:
                return error(
                    "auth_required",
                    "Instagram rejected the provided cookie file or the session has expired.",
                    cookie_hint("instagram"),
                )
            if status == 429:
                return error(
                    "rate_limited",
                    "Instagram rate-limited the authenticated request (HTTP 429).",
                    cookie_hint("instagram"),
                )
            if status == 200 and body:
                try:
                    payload = record(json.loads(body))
                except json.JSONDecodeError:
                    payload = {}
                if payload.get("require_login"):
                    return error(
                        "auth_required",
                        "Instagram rejected the provided cookie file or the session has expired.",
                        cookie_hint("instagram"),
                    )
                media_list = items(payload.get("items"))
                if media_list and (item := record(media_list[0])):
                    if parsed := _normalize_rest_media(item, kind, shortcode, canonical_url, settings=settings):
                        return parsed

        # Step 2 (Authenticated fallback): fetch post webpage using only cookies scoped to canonical_url
        if not page_cookie:
            return error(
                "auth_required",
                "The provided cookie file contains no valid instagram.com cookies for this post URL.",
                cookie_hint("instagram"),
            )
        auth_html_headers = {**html_headers, "Referer": "https://www.instagram.com/", "Cookie": page_cookie}
        p_status, p_location, p_body = _fetch_instagram(
            canonical_url, headers=auth_html_headers, settings=settings, http_client=http_client, resolver=resolver,
        )
        if _is_login_redirect(p_status, p_location) or p_status in {401, 403}:
            return error(
                "auth_required",
                "Instagram rejected the provided cookie file or the session has expired.",
                cookie_hint("instagram"),
            )
        if p_status == 429:
            return error(
                "rate_limited",
                "Instagram rate-limited the authenticated request (HTTP 429).",
                cookie_hint("instagram"),
            )
        if p_status in {404, 410}:
            return error(
                "not_found",
                "Instagram could not find this post (it may have been deleted or the shortcode is invalid).",
                INSTAGRAM_NOT_FOUND_HINT,
            )
        if p_status == 200 and p_body:
            if parsed := _parse_public_page(p_body, kind, shortcode, canonical_url, settings=settings):
                return parsed
            return error(
                "auth_required",
                "Instagram rejected the provided cookie file or the session has expired.",
                cookie_hint("instagram"),
            )
        return error(
            "upstream_error",
            f"Instagram returned HTTP {p_status} for the authenticated request.",
            cookie_hint("instagram"),
        )

    def attempt(cookie: Path | None) -> ResolveResult:
        try:
            return attempt_unauthenticated() if cookie is None else attempt_authenticated()
        except UrlGuardError as exc:
            return error(exc.code, exc.message, exc.hint)
        except (httpx.HTTPError, http.client.HTTPException, OSError, zlib.error, EOFError) as exc:
            err = classify_network_error(
                exc, label="Instagram",
                trust_env_proxy=settings.trust_env_proxy,
                use_system_certs=settings.use_system_certs,
            )
            return error(err.code, err.message, err.hint)
        except (httpx.InvalidURL, ValueError):
            return error(
                "upstream_error",
                "Could not read usable data from the Instagram upstream.",
                INSTAGRAM_CLOUD_HINT,
            )

    def resolve(cookie: Path | None) -> ResolveResult:
        return cached_lookup(
            "post",
            canonical_url,
            settings,
            "instagram",
            lambda: attempt(cookie),
            enabled=cookie is None and http_client is None and resolver is None,
        )

    return with_cookie_access(
        "instagram",
        settings,
        use_byo_cookie,
        ResolveResult(ok=False, platform="instagram", id=shortcode, canonical_url=canonical_url),
        resolve,
    )


def download_instagram_video(
    post: ResolveResult,
    directory: Path,
    settings: Settings,
    client: httpx.Client | None,
    resolver: Resolver | None,
) -> Path:
    for media in post.media_urls:
        if media.type == "video":
            return guarded_public_media_download(
                media.url,
                directory / "video",
                timeout=settings.timeout_sec,
                max_redirects=settings.max_redirects,
                max_download_bytes=settings.max_download_bytes,
                headers={"User-Agent": BROWSER_UA, "Referer": "https://www.instagram.com/"},
                client=client,
                resolver=resolver,
                allow_fake_ip=settings.allow_fake_ip,
                trust_env_proxy=settings.trust_env_proxy,
                use_system_certs=settings.use_system_certs,
                proxy_url=settings.proxy_for("instagram"),
            )
    if post.media_status == "confirmed_non_av" or any(media.type == "image" for media in post.media_urls):
        raise UrlGuardError(
            "invalid_input",
            "This Instagram post is an image post with no video stream.",
            "Use resolve_link to inspect the image URLs directly.",
        )
    raise UrlGuardError("not_found", "The Instagram post has no video stream.")
