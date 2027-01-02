import http.client
import json
import re
import zlib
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
    Resolver, UrlGuardError, _safe_reason, classify_network_error, exception_chain,
    guarded_public_media_download, resolve_proxy, retry_transient, system_ssl_context,
)
from ._fields import epoch_utc, hashtags, http_url, identifier, integer, items, number, record, text
from ._subtitles import DEFAULT_LANGUAGES, SubtitleDownloader, read_tracks

API = "https://api.fxtwitter.com"
MAX_JSON_BYTES = 4 * 1024 * 1024
READ_CHUNK_BYTES = 64 * 1024
STATUS_PATH = re.compile(
    r"/(?:(?P<handle>[A-Za-z0-9_]{1,30})/(?P<kind>status(?:es)?|article)/|i/web/status/)"
    r"(?P<id>[0-9]+)(?:/(?:photo|video)/[0-9]+)?/?"
)
_MEDIA_SUFFIX_RE = re.compile(r"/(?:photo|video)/[0-9]+/?$")
_ARTICLE_STUB_URL = re.compile(
    r"https?://(?:t\.co/[A-Za-z0-9]+|(?:(?:www|mobile)\.)?(?:x|twitter)\.com/(?:i|[A-Za-z0-9_]{1,30})/article/[0-9]+/?)(?:\?[^\s]*)?",
    re.IGNORECASE,
)
HANDLE = re.compile(r"[A-Za-z0-9_]{1,30}")
FetchJSON = Callable[[str, float], tuple[int, dict | None]]


def parse_x_post_path(path: str) -> tuple[str | None, str, bool] | None:
    """Parse an X post/article path into (handle_or_None, post_id, is_article_path)."""
    match = STATUS_PATH.fullmatch(path)
    if match is None:
        return None
    is_article = match.group("kind") == "article"
    if is_article and _MEDIA_SUFFIX_RE.search(path):
        return None
    handle = match.group("handle")
    handle = handle if handle and handle.lower() != "i" else None
    return handle, match.group("id"), is_article


def _i_article_not_found_error() -> ErrorInfo:
    return ErrorInfo(
        code="not_found",
        message="FxEmbed could not find this X Article by its /i/article/ ID.",
        hint="x.com/i/article/<article_id> URLs use an internal article ID that requires X login and cannot be mapped "
             "publicly. Open the article's X post and pass its https://x.com/<handle>/status/<tweet_id> or "
             "https://x.com/<handle>/article/<tweet_id> URL instead.",
    )


def _fxembed_error(exc: BaseException, settings: Settings) -> ErrorInfo:
    err = classify_network_error(
        exc,
        label="FxEmbed (X)",
        trust_env_proxy=settings.trust_env_proxy,
        use_system_certs=settings.use_system_certs,
    )
    if err.code == "upstream_error" and any(
        isinstance(e, (http.client.IncompleteRead, json.JSONDecodeError, zlib.error, EOFError))
        for e in exception_chain(exc)
    ):
        return ErrorInfo(
            code="upstream_error",
            message=f"FxEmbed (X) returned a truncated or unreadable response after retries: {_safe_reason(exc)}",
            hint="The upstream response was cut off in transit. Retry the request or check connectivity to api.fxtwitter.com.",
        )
    return err


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _header_value(headers, name: str) -> str | None:
    if headers is None:
        return None
    value = headers.get(name)
    if value is not None:
        return str(value)
    target = name.lower()
    if hasattr(headers, "items"):
        for key, val in headers.items():
            if str(key).lower() == target:
                return str(val)
    return None


def _decompress_limited(raw: bytes, encoding: str, limit: int) -> bytes | None:
    if encoding in {"gzip", "x-gzip"}:
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif encoding == "deflate":
        decompressor = zlib.decompressobj()
    else:
        return raw
    out = bytearray()
    view = memoryview(raw)
    for offset in range(0, len(raw), READ_CHUNK_BYTES):
        chunk = decompressor.decompress(view[offset : offset + READ_CHUNK_BYTES], limit - len(out) + 1)
        out.extend(chunk)
        if len(out) > limit or decompressor.unconsumed_tail:
            return None
    tail = decompressor.flush(limit - len(out) + 1)
    out.extend(tail)
    if len(out) > limit:
        return None
    if not decompressor.eof:
        raise EOFError("Truncated compressed response stream.")
    return bytes(out)


def _fetch_json(url: str, timeout: float, user_agent: str, *, trust_env_proxy: bool = False,
                use_system_certs: bool = False, proxy_url: str | None = None) -> tuple[int, dict | None]:
    proxy = resolve_proxy(url, ("http", "https"), proxy_url=proxy_url, trust_env_proxy=trust_env_proxy)
    # Pass only the validated proxy so urllib does not read OS registry proxies or skip ALL_PROXY.
    handler = ProxyHandler({urlsplit(url).scheme: proxy}) if proxy else ProxyHandler({})
    tls = [HTTPSHandler(context=system_ssl_context())] if use_system_certs else []
    opener = build_opener(handler, _NoRedirects(), *tls)
    request = Request(
        url,
        headers={
            "User-Agent": user_agent,
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        },
    )
    return retry_transient(lambda: _open_json(opener, request, remaining(timeout)))


def _open_json(opener, request, timeout):
    try:
        with opener.open(request, timeout=timeout) as response:
            headers = getattr(response, "headers", None)
            expected_len: int | None = None
            raw_len = _header_value(headers, "Content-Length")
            if raw_len is not None:
                try:
                    parsed_len = int(raw_len.strip())
                    if parsed_len >= 0:
                        expected_len = parsed_len
                except ValueError:
                    expected_len = None
            if expected_len is not None and expected_len > MAX_JSON_BYTES:
                return response.status, None
            buf = bytearray()
            while True:
                chunk = response.read(READ_CHUNK_BYTES)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > MAX_JSON_BYTES:
                    return response.status, None
            raw = bytes(buf)
            if expected_len is not None and len(raw) < expected_len:
                raise http.client.IncompleteRead(raw, expected_len - len(raw))
            encoding = (_header_value(headers, "Content-Encoding") or "").strip().lower()
            if encoding in {"gzip", "x-gzip", "deflate"}:
                raw = _decompress_limited(raw, encoding, MAX_JSON_BYTES)
                if raw is None:
                    return response.status, None
            try:
                body = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                if exc.end == len(raw):
                    raise http.client.IncompleteRead(raw) from exc
                raise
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


def _entity_map(content: dict) -> dict[str, dict]:
    raw = content.get("entityMap") or content.get("entity_map")
    mapping: dict[str, dict] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            val = record(v)
            mapping[str(k)] = record(val.get("value")) if isinstance(val.get("value"), dict) else val
    elif isinstance(raw, list):
        for entry in raw:
            item = record(entry)
            key = item.get("key")
            if key is not None:
                val = record(item.get("value")) or item
                mapping[str(key)] = val
    return mapping


def _format_block(block: dict, entities: dict[str, dict] | None = None) -> str | None:
    kind = text(block.get("type"))
    body = text(block.get("text"))
    if kind == "atomic" or not body:
        snippets: list[str] = []
        seen_keys: set[str] = set()
        for entry in items(block.get("entityRanges") or block.get("entity_ranges")):
            key = record(entry).get("key")
            if key is None:
                continue
            key_str = str(key)
            if key_str in seen_keys:
                continue
            seen_keys.add(key_str)
            entity = (entities or {}).get(key_str)
            if not entity:
                continue
            etype = (text(entity.get("type")) or "").upper()
            data = record(entity.get("data"))
            if etype == "MARKDOWN":
                if md := text(data.get("markdown")):
                    snippets.append(md)
            elif etype == "TWEET":
                if tid := identifier(data.get("tweetId") or data.get("tweet_id")):
                    snippets.append(f"https://x.com/i/status/{tid}")
        if snippets:
            return "\n\n".join(snippets)
        if not body:
            return None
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
    content_rec = record(content)
    blocks = items(content_rec.get("blocks") or content or article.get("blocks"))
    entities = _entity_map(content_rec)
    paragraphs = [_format_block(record(block), entities) for block in blocks]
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
    article_body = _article_text(article)
    if article_body and body and _ARTICLE_STUB_URL.fullmatch(body):
        body = None
    parts = [body, article_body]
    return "\n\n".join(dict.fromkeys(filter(None, parts)))


def _article_media_item(entity: dict) -> MediaItem | None:
    info = record(entity.get("media_info")) or entity
    orig = record(info.get("original_info"))
    typename = text(info.get("__typename"))
    video_info = record(info.get("video_info"))
    raw_variants = items(video_info.get("variants")) or items(info.get("variants"))
    if typename in {"ApiVideo", "ApiGif"} or raw_variants:
        variants = [
            record(v) for v in raw_variants
            if http_url(record(v).get("url")) and "mp4" in (text(record(v).get("content_type")) or "mp4").lower()
        ]
        if variants:
            best = max(variants, key=lambda v: integer(v.get("bitrate") or v.get("bit_rate")) or 0)
            ms = number(video_info.get("duration_millis"))
            if ms is None:
                ms = number(info.get("duration_millis"))
            return MediaItem(
                type="video",
                url=best["url"],
                cover_url=http_url(
                    info.get("preview_image_url")
                    or info.get("thumbnail_url")
                    or info.get("media_url_https")
                    or info.get("original_img_url")
                ),
                width=integer(orig.get("width") or info.get("width")),
                height=integer(orig.get("height") or info.get("height")),
                duration_sec=(ms / 1000) if ms is not None else None,
                duration_source="metadata" if ms is not None else None,
            )
        return None
    if url := http_url(info.get("original_img_url") or info.get("media_url_https") or info.get("url")):
        return MediaItem(
            type="image",
            url=url,
            alt_text=text(info.get("alt_text") or info.get("altText")),
            width=integer(info.get("original_img_width") or orig.get("width") or info.get("width")),
            height=integer(info.get("original_img_height") or orig.get("height") or info.get("height")),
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


def _is_player_card(card: object) -> bool:
    if not card:
        return False
    if isinstance(card, str):
        return any(k in card.lower() for k in ("player", "video", "audio", "broadcast", "amplify"))
    if isinstance(card, dict):
        for key in ("name", "card_name", "type", "binding_values"):
            val = card.get(key)
            if isinstance(val, str) and any(k in val.lower() for k in ("player", "video", "audio", "broadcast", "amplify")):
                return True
        return False
    return True


def _has_unknown_media_hint(post: dict) -> bool:
    if not post:
        return False
    media = record(post.get("media"))
    is_article_post = bool(_article_text(record(post.get("article"))))
    card_val = post.get("card") or media.get("card")
    has_ambiguous_card = _is_player_card(card_val) if is_article_post else bool(card_val)
    return bool(
        has_ambiguous_card
        or media.get("external")
        or (post.get("media") and not isinstance(post["media"], dict))
        or any(media.get(k) for k in ("videos", "gifs", "audio"))
        or any(record(m).get("type") == "unknown" for m in items(media.get("all")))
    )


def resolve_x(
    url: str,
    *,
    include_thread: bool = False,
    use_byo_cookie: bool = False,
    settings: Settings | None = None,
    fetch_json: FetchJSON | None = None,
    cache_enabled: bool = True,
) -> ResolveResult:
    parsed = parse_x_post_path(urlsplit(url).path)
    if parsed is None:
        return ResolveResult(
            ok=False,
            platform="x",
            error=ErrorInfo(code="invalid_input", message="Provide an X/Twitter post URL with a numeric ID."),
        )
    handle, tweet_id, is_article_path = parsed
    settings = settings or Settings.from_env()
    canonical_url = (
        f"https://x.com/i/article/{tweet_id}"
        if is_article_path and handle is None
        else f"https://x.com/{handle or 'i'}/status/{tweet_id}"
    )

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
        except (httpx.HTTPError, http.client.HTTPException, OSError, ValueError, zlib.error) as exc:
            err = _fxembed_error(exc, settings)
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
        if code == "not_found" and is_article_path and handle is None:
            return ResolveResult(
                ok=False, platform="x", id=tweet_id, canonical_url=canonical_url,
                error=_i_article_not_found_error(),
            )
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
    else:
        canonical_url = f"https://x.com/{handle or 'i'}/status/{tweet_id}"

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
        _has_unknown_media_hint(p) for p in (tweet, quote, *thread_posts)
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
    parsed = parse_x_post_path(urlsplit(url).path)
    if parsed is None:
        return None
    handle, tweet_id, is_article_path = parsed
    settings = settings or Settings.from_env()
    canonical_url = (
        f"https://x.com/i/article/{tweet_id}"
        if is_article_path and handle is None
        else f"https://x.com/{handle or 'i'}/status/{tweet_id}"
    )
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
    except HTTPError as exc:
        with exc:
            status, payload = exc.code, {}
    except (httpx.HTTPError, http.client.HTTPException, OSError, ValueError, zlib.error) as exc:
        err = _fxembed_error(exc, settings)
        return TranscriptResult(ok=False, platform="x", id=tweet_id, canonical_url=canonical_url, error=err)
    payload = record(payload)
    effective_status = integer(payload.get("code")) or status if status == 200 else status
    tweet = record(payload.get("tweet") or payload.get("status"))
    if effective_status != 200 or not tweet:
        if effective_status in {404, 410} and is_article_path and handle is None:
            return TranscriptResult(
                ok=False, platform="x", id=tweet_id, canonical_url=canonical_url,
                error=_i_article_not_found_error(),
            )
        return None

    author_handle = text(record(tweet.get("author")).get("screen_name") or record(tweet.get("author")).get("username"))
    if author_handle and HANDLE.fullmatch(author_handle):
        canonical_url = f"https://x.com/{author_handle}/status/{tweet_id}"
    else:
        canonical_url = f"https://x.com/{handle or 'i'}/status/{tweet_id}"

    duration = None
    manual: dict[str, list[dict]] = {}
    auto: dict[str, list[dict]] = {}
    quote = record(tweet.get("quote") or tweet.get("quoted_tweet"))
    for source in (tweet, quote):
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
        has_video = any(
            items(record(src.get("media")).get("videos"))
            for src in (tweet, quote)
        ) or any(m.type == "video" for m in _media(tweet))
        if record(tweet.get("article")) and not has_video:
            return TranscriptResult(
                ok=False, platform="x", id=tweet_id, canonical_url=canonical_url,
                error=ErrorInfo(
                    code="no_transcript",
                    message="This X Article has no video or audio track.",
                    hint="Read the article text from resolve_link / social-reader resolve.",
                ),
            )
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
