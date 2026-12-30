import json
import re
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

import httpx

from .._media_cache import cached_lookup, has_cached_lookup, stage
from .._deadline import remaining
from ..config import Settings
from ..cookies import cookie_hint
from ..schemas import Author, ErrorCode, ErrorInfo, MediaItem, ResolveResult, TranscriptResult
from ..url_guard import (
    Resolver, UrlGuardError, retry_transient, classify_network_error, guarded_public_media_download, resolve_proxy, system_ssl_context,
)
from ._fields import epoch_utc, hashtags, http_url, identifier, integer, items, number, record, text
from ._subtitles import DEFAULT_LANGUAGES, SubtitleDownloader, read_tracks

API = "https://api.fxtwitter.com"
STATUS_PATH = re.compile(
    r"/(?:(?P<handle>[A-Za-z0-9_]{1,30})/status(?:es)?/|i/web/status/)"
    r"(?P<id>[0-9]+)(?:/(?:photo|video)/[0-9]+)?/?"
)
HANDLE = re.compile(r"[A-Za-z0-9_]{1,30}")
FetchJSON = Callable[[str, float], tuple[int, dict | None]]


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch_json(url: str, timeout: float, user_agent: str, *, trust_env_proxy: bool = False,
                use_system_certs: bool = False, proxy_url: str | None = None) -> tuple[int, dict | None]:
    proxy = resolve_proxy(url, ("http", "https"), proxy_url=proxy_url, trust_env_proxy=trust_env_proxy)
    # Pass only the validated proxy so urllib does not read OS registry proxies or skip ALL_PROXY.
    handler = ProxyHandler({urlsplit(url).scheme: proxy}) if proxy else ProxyHandler({})
    tls = [HTTPSHandler(context=system_ssl_context())] if use_system_certs else []
    opener = build_opener(handler, _NoRedirects(), *tls)
    request = Request(url, headers={"User-Agent": user_agent, "Accept": "application/json"})
    return retry_transient(lambda: _open_json(opener, request, remaining(timeout)))


def _open_json(opener, request, timeout):
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read(4 * 1024 * 1024 + 1)
            if len(body) > 4 * 1024 * 1024:
                return response.status, None
            return response.status, record(json.loads(body))
    except HTTPError as exc:
        with exc:
            return exc.code, None


def _published_at(tweet: dict) -> str | None:
    timestamp = epoch_utc(tweet.get("created_timestamp"))
    if timestamp:
        return timestamp
    created_at = text(tweet.get("created_at"))
    if created_at:
        try:
            date = datetime.fromisoformat(created_at)
        except ValueError:
            try:
                date = parsedate_to_datetime(created_at)
            except (TypeError, ValueError, OverflowError):
                return None
        if date.tzinfo is None:
            date = date.replace(tzinfo=UTC)
        return date.astimezone(UTC).isoformat()
    return None


def _format_block(block: dict) -> str | None:
    body = text(block.get("text"))
    if not body:
        return None
    kind = text(block.get("type"))
    if kind == "header-one":
        return f"# {body}"
    if kind == "header-two":
        return f"## {body}"
    if kind == "header-three":
        return f"### {body}"
    if kind == "unordered-list-item":
        return f"- {body}"
    if kind == "ordered-list-item":
        return f"1. {body}"
    if kind == "blockquote":
        return "\n".join(f"> {line}" for line in body.splitlines())
    if kind == "code-block":
        return f"```\n{body}\n```"
    return body


def _article_text(article: dict) -> str | None:
    content = article.get("content")
    blocks = items(record(content).get("blocks") or content or article.get("blocks"))
    paragraphs = [_format_block(record(block)) for block in blocks]
    return (
        "\n\n".join(filter(None, paragraphs))
        or text(content)
        or text(article.get("text"))
        or text(article.get("preview_text"))
    )


def _tweet_text(tweet: dict) -> str:
    article = record(tweet.get("article"))
    base = text(tweet.get("text"))
    raw = text(record(tweet.get("raw_text")).get("text"))
    body = raw if raw and (not base or len(raw) > len(base)) else base
    parts = [body, _article_text(article)]
    return "\n\n".join(dict.fromkeys(filter(None, parts)))


def _article_media_item(entity: dict) -> MediaItem | None:
    info = record(entity.get("media_info")) or entity
    if url := http_url(info.get("original_img_url") or info.get("url")):
        return MediaItem(
            type="image",
            url=url,
            alt_text=text(info.get("alt_text") or info.get("altText")),
            width=integer(info.get("original_img_width") or info.get("width")),
            height=integer(info.get("original_img_height") or info.get("height")),
        )
    variants = [
        record(v) for v in items(info.get("variants"))
        if http_url(record(v).get("url")) and "mp4" in (text(record(v).get("content_type")) or "mp4").lower()
    ]
    if variants:
        best = max(variants, key=lambda v: integer(v.get("bit_rate")) or 0)
        return MediaItem(
            type="video",
            url=best["url"],
            cover_url=http_url(info.get("preview_image_url") or info.get("thumbnail_url")),
            width=integer(info.get("width")),
            height=integer(info.get("height")),
            duration_sec=(ms / 1000) if (ms := number(info.get("duration_millis"))) is not None else None,
            duration_source="metadata" if ms is not None else None,
        )
    return None


def _collect_media(tweet: dict, by_url: dict[str, MediaItem]) -> None:
    media = record(tweet.get("media"))
    external = [media["external"]] if isinstance(media.get("external"), dict) else []
    groups = (
        ("image", items(media.get("photos"))),
        ("video", items(media.get("videos"))),
        ("video", items(media.get("gifs"))),
        ("audio", items(media.get("audio"))),
        ("unknown", external),
        ("unknown", items(media.get("all"))),
    )
    for kind, entries in groups:
        for entry in entries:
            item = record(entry)
            url = http_url(item.get("url"))
            if not url or url in by_url:
                continue
            media_type = {
                "photo": "image", "image": "image", "video": "video", "gif": "video",
                "animated_gif": "video", "audio": "audio",
            }.get(text(item.get("type")), kind)
            if entries is external or item.get("type") == "unknown":
                media_type = "unknown"
            duration = number(item.get("duration"))
            duration_ms = number(item.get("duration_ms"))
            dur_val = duration if duration is not None else (duration_ms / 1000 if duration_ms is not None else None)
            cover = http_url(item.get("thumbnail_url") or item.get("thumbnail"))
            alt = text(item.get("altText") or item.get("alt_text"))
            by_url[url] = MediaItem(
                type=media_type,
                url=url,
                cover_url=cover,
                alt_text=alt,
                width=integer(item.get("width")),
                height=integer(item.get("height")),
                duration_source="metadata" if duration is not None or duration_ms is not None else None,
                duration_sec=dur_val,
            )
            if media_type == "video":
                mp4s = [
                    record(v) for v in items(item.get("variants"))
                    if http_url(record(v).get("url")) and "mp4" in (text(record(v).get("content_type")) or "mp4").lower()
                ]
                for v in sorted(mp4s, key=lambda v: integer(v.get("bitrate") or v.get("bit_rate")) or 0, reverse=True):
                    v_url = http_url(v.get("url"))
                    if v_url and v_url not in by_url:
                        by_url[v_url] = MediaItem(type="video", url=v_url, cover_url=cover, duration_sec=dur_val,
                                                  duration_source="metadata" if dur_val is not None else None)
    article = record(tweet.get("article"))
    if article:
        for entity in [record(article.get("cover_media")), *items(article.get("media_entities"))]:
            parsed = _article_media_item(record(entity))
            if parsed and parsed.url not in by_url:
                by_url[parsed.url] = parsed


def _media(tweet: dict) -> list[MediaItem]:
    by_url: dict[str, MediaItem] = {}
    _collect_media(tweet, by_url)
    quote = record(tweet.get("quote") or tweet.get("quoted_tweet"))
    if quote:
        _collect_media(quote, by_url)
    return list(by_url.values())


def _thread_entries(payload: dict, tweet_id: str) -> tuple[str, list[dict]]:
    containers = [payload, record(payload.get("data")), record(payload.get("tweet")), record(payload.get("status"))]
    containers.append(record(containers[1].get("post")))
    context = []
    posts = []
    seen = {tweet_id}
    for container in containers:
        for key in ("thread", "replies", "conversation"):
            value = container.get(key)
            entries = (
                items(value)
                or items(record(value).get("statuses"))
                or items(record(value).get("posts"))
                or items(record(value).get("tweets"))
            )
            for entry in entries:
                post = record(entry)
                if "status" in post and isinstance(post["status"], dict):
                    post = record(post["status"])
                post_id = identifier(post.get("id"))
                content = _tweet_text(post)
                if not content or (post_id or content) in seen:
                    continue
                seen.add(post_id or content)
                posts.append(post)
                handle = text(record(post.get("author")).get("screen_name"))
                context.append(f"@{handle}: {content}" if handle else content)
    return "\n\n".join(context), posts


def _post_cache_key(path: str, tweet_id: str | None = None) -> str:
    return f"{API}/status/{tweet_id}" if tweet_id else f"{API}{path}"


def _public_post(path, settings, enabled=True, *, tweet_id: str | None = None):
    url = f"{API}{path}"
    return cached_lookup("post", _post_cache_key(path, tweet_id), settings, "x", lambda: _fetch_json(
        url, settings.timeout_sec, settings.user_agent, trust_env_proxy=settings.trust_env_proxy,
        use_system_certs=settings.use_system_certs, proxy_url=settings.proxy_for("x"),
    ), enabled=enabled)


def resolve_x(
    url: str,
    *,
    include_thread: bool = False,
    use_byo_cookie: bool = False,
    settings: Settings | None = None,
    fetch_json: FetchJSON | None = None,
    cache_enabled: bool = True,
) -> ResolveResult:
    match = STATUS_PATH.fullmatch(urlsplit(url).path)
    if match is None:
        return ResolveResult(
            ok=False,
            platform="x",
            error=ErrorInfo(code="invalid_input", message="Provide an X/Twitter post URL with a numeric ID."),
        )
    handle, tweet_id = match.group("handle", "id")
    handle = handle if handle and handle.lower() != "i" else None
    settings = settings or Settings.from_env()
    canonical_url = f"https://x.com/{handle or 'i'}/status/{tweet_id}"

    if use_byo_cookie:
        message = ("resolve_link reads X through public FxEmbed without cookies. "
                   "get_transcript and extract_keyframes use SOCIAL_READER_X_COOKIES_FILE with yt-dlp.")
        return ResolveResult(ok=False, platform="x", id=tweet_id, canonical_url=canonical_url,
                             error=ErrorInfo(code="auth_required", message=message, hint=cookie_hint("x")))

    def fetch(path: str, *, key_id: str | None = None) -> tuple[int, dict]:
        try:
            if fetch_json is None:
                status, payload = _public_post(path, settings, cache_enabled, tweet_id=key_id)
            else:
                status, payload = retry_transient(lambda: fetch_json(f"{API}{path}", remaining(settings.timeout_sec)))
        except HTTPError as exc:
            with exc:
                return exc.code, {}
        except (httpx.HTTPError, OSError, ValueError) as exc:
            err = classify_network_error(exc, label="FxEmbed (X)", trust_env_proxy=settings.trust_env_proxy,
                                         use_system_certs=settings.use_system_certs)
            raise UrlGuardError(err.code, err.message, err.hint) from None
        payload = record(payload)
        return (integer(payload.get("code")) or status if status == 200 else status), payload

    try:
        status, payload = fetch(f"/{handle}/status/{tweet_id}" if handle else f"/status/{tweet_id}", key_id=tweet_id)
    except UrlGuardError as exc:
        return ResolveResult(ok=False, platform="x", id=tweet_id, canonical_url=canonical_url,
                             error=ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint))
    tweet = record(payload.get("tweet"))
    if status != 200 or not tweet:
        code: ErrorCode = {
            401: "auth_required", 403: "auth_required", 404: "not_found", 410: "not_found", 412: "rate_limited", 429: "rate_limited",
        }.get(status, "upstream_error")
        message = {
            "auth_required": "FxEmbed could not access this post without a login.",
            "not_found": "FxEmbed could not find this post.",
            "rate_limited": "FxEmbed is rate limiting requests.",
            "upstream_error": f"FxEmbed returned HTTP {status} without usable post data.",
        }[code]
        return ResolveResult(
            ok=False, platform="x", id=tweet_id, canonical_url=canonical_url,
            error=ErrorInfo(code=code, message=message),
        )

    author_data = record(tweet.get("author"))
    author_handle = text(author_data.get("screen_name") or author_data.get("username"))
    author_url = http_url(author_data.get("url"))
    if author_handle and HANDLE.fullmatch(author_handle):
        canonical_url = f"https://x.com/{author_handle}/status/{tweet_id}"
        author_url = author_url or f"https://x.com/{author_handle}"

    content = _tweet_text(tweet)
    explicit_tags = items(tweet.get("hashtags")) or items(record(tweet.get("entities")).get("hashtags"))
    tags = hashtags(
        [text(tag) or text(record(tag).get("text") or record(tag).get("tag")) for tag in explicit_tags],
        content,
    )
    quote = record(tweet.get("quote") or tweet.get("quoted_tweet"))
    quoted_text = _tweet_text(quote)
    if quoted_text:
        quoted_handle = text(record(quote.get("author")).get("screen_name"))
        label = f"Quoted post by @{quoted_handle}" if quoted_handle else "Quoted post"
        content = "\n\n".join(filter(None, [content, f"{label}:\n{quoted_text}"]))

    result = ResolveResult(
        platform="x",
        id=tweet_id,
        canonical_url=canonical_url,
        title=text(record(tweet.get("article")).get("title")),
        author=Author(
            name=text(author_data.get("name")),
            handle=author_handle,
            id=identifier(author_data.get("id")),
            url=author_url,
        ) if author_data else None,
        published_at=_published_at(tweet),
        text_content=content,
        tags=tags,
        public_metrics={
            field: count
            for field in ("likes", "retweets", "replies", "views", "bookmarks")
            if (count := integer(tweet.get(field))) is not None
        },
        media_urls=_media(tweet),
    )
    thread_posts = []
    if include_thread:
        context = ""
        for path in (f"/2/thread/{tweet_id}", f"/2/status/{tweet_id}"):
            try:
                status, payload = fetch(path)
            except UrlGuardError as exc:
                warning = " ".join(filter(None, [exc.message, exc.hint]))
                if warning not in result.warnings:
                    result.warnings.append(warning)
                continue
            if status == 200:
                context, thread_posts = _thread_entries(payload, tweet_id)
                if context:
                    break
        if context:
            result.text_content = "\n\n".join(filter(None, [content, f"Thread and replies:\n{context}"]))
            media_by_url = {item.url: item for item in result.media_urls}
            for post in thread_posts:
                _collect_media(post, media_by_url)
            result.media_urls = list(media_by_url.values())
        else:
            result.warnings.append("FxEmbed v2 did not return thread or reply context. The original post is included.")
    if any(m.type in {"video", "audio"} for m in result.media_urls):
        result.media_status = "confirmed_av"
    elif not any(m.type == "unknown" for m in result.media_urls) and not any(
        p.get("card") or record(p.get("media")).get("external") or
        (p.get("media") and not isinstance(p["media"], dict)) or
        any(record(p.get("media")).get(k) for k in ("videos", "gifs", "audio", "card")) or
        any(record(m).get("type") == "unknown" for m in items(record(p.get("media")).get("all")))
        for p in (tweet, quote, *thread_posts)
    ):
        result.media_status = "confirmed_non_av"
    return result


X_CAPTION_DOMAINS = ("x.com", "twitter.com", "twimg.com", "fxtwitter.com")


def fetch_x_subtitles(
    url: str,
    *,
    languages: Sequence[str] | None = None,
    settings: Settings | None = None,
    fetch_json: FetchJSON | None = None,
    http_client: httpx.Client | None = None,
    resolver: Resolver | None = None,
    subtitle_downloader: SubtitleDownloader | None = None,
    timing_result: TranscriptResult | None = None,
) -> TranscriptResult | None:
    """Try FxEmbed video captions without login before falling back to yt-dlp."""
    match = STATUS_PATH.fullmatch(urlsplit(url).path)
    if match is None:
        return None
    handle, tweet_id = match.group("handle", "id")
    handle = handle if handle and handle.lower() != "i" else None
    settings = settings or Settings.from_env()
    canonical_url = f"https://x.com/{handle or 'i'}/status/{tweet_id}"
    path = f"/{handle}/status/{tweet_id}" if handle else f"/status/{tweet_id}"
    cache_enabled = fetch_json is None and http_client is None and resolver is None
    cached = cache_enabled and has_cached_lookup("post", _post_cache_key(path, tweet_id), settings, "x")
    try:
        with stage(timing_result, "resolve_ms", emit_progress=not cached) if timing_result is not None else nullcontext():
            if fetch_json is None:
                status, payload = _public_post(path, settings, http_client is None and resolver is None, tweet_id=tweet_id)
            else:
                status, payload = retry_transient(lambda: fetch_json(f"{API}{path}", remaining(settings.timeout_sec)))
    except UrlGuardError as exc:
        return TranscriptResult(ok=False, platform="x", id=tweet_id, canonical_url=canonical_url,
                                error=ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint))
    except (httpx.HTTPError, OSError, ValueError) as exc:
        err = classify_network_error(exc, label="FxEmbed (X)", trust_env_proxy=settings.trust_env_proxy,
                                     use_system_certs=settings.use_system_certs)
        return TranscriptResult(ok=False, platform="x", id=tweet_id, canonical_url=canonical_url, error=err)
    payload = record(payload)
    tweet = record(payload.get("tweet") or payload.get("status"))
    if status != 200 or not tweet:
        return None

    duration = None
    manual: dict[str, list[dict]] = {}
    auto: dict[str, list[dict]] = {}
    for source in (tweet, record(tweet.get("quote") or tweet.get("quoted_tweet"))):
        for video in items(record(source.get("media")).get("videos")):
            for cap in items(record(video).get("captions")):
                if duration is None:
                    duration = number(video.get("duration"))
                    if duration is None and (ms := number(video.get("duration_ms"))) is not None:
                        duration = ms / 1000
                cap = record(cap)
                lang = text(cap.get("language")) or "und"
                fmt = (text(cap.get("format")) or "vtt").lower()
                target_bucket = auto if cap.get("auto_generated") else manual
                if cap_url := http_url(cap.get("url")):
                    target_bucket.setdefault(lang, []).append({"ext": fmt, "url": cap_url})
    if not manual and not auto:
        return TranscriptResult(
            ok=False, platform="x", id=tweet_id, canonical_url=canonical_url,
            error=ErrorInfo(code="no_transcript", message="No public captions were found in FxEmbed metadata."),
        )

    result = TranscriptResult(ok=False, platform="x", id=tweet_id, canonical_url=canonical_url)
    return read_tracks(
        result, {"subtitles": manual, "automatic_captions": auto, "duration": duration},
        DEFAULT_LANGUAGES if languages is None else languages,
        settings=settings, domains=X_CAPTION_DOMAINS,
        headers={"User-Agent": settings.user_agent}, client=http_client, resolver=resolver,
        downloader=subtitle_downloader,
    )


def download_x_video(
    post: ResolveResult, directory: Path, settings: Settings,
    client: httpx.Client | None, resolver: Resolver | None,
) -> Path:
    videos = [media for media in post.media_urls if media.type == "video"]
    if not videos:
        raise UrlGuardError("not_found", "The X post has no direct video stream.")
    last_too_large: UrlGuardError | None = None
    for idx, media in enumerate(videos):
        target = directory / ("video.mp4" if idx == 0 else f"video-{idx}.mp4")
        try:
            return guarded_public_media_download(
                media.url, target, timeout=settings.timeout_sec, max_redirects=settings.max_redirects,
                max_download_bytes=settings.max_download_bytes,
                headers={"User-Agent": settings.user_agent, "Referer": "https://x.com/"},
                client=client, resolver=resolver, allow_fake_ip=settings.allow_fake_ip,
                trust_env_proxy=settings.trust_env_proxy, use_system_certs=settings.use_system_certs,
                proxy_url=settings.proxy_for("x"),
            )
        except UrlGuardError as exc:
            if exc.code == "too_large" and idx < len(videos) - 1:
                last_too_large = exc
                continue
            raise
    assert last_too_large is not None
    raise last_too_large
