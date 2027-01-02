import http.client
import json
import re
import zlib
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import parse_qs, urlsplit

import httpx

from .._media_cache import cached_lookup, short_link
from .._deadline import remaining as time_left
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
    system_ssl_context,
    validate_url,
)
from ._fields import epoch_utc, hashtags, http_url, identifier, integer, items, number, record, text

POST_PATH = re.compile(r"/(?:share/)?(video|note|slides|article|gallery)/([0-9]+)/?")
NOTE_MODAL_SUFFIXES = ("/note", "/slides", "/article", "/gallery")
POST_ID = re.compile(r"[0-9]+")
ROUTER_DATA = re.compile(r"window\._ROUTER_DATA\s*=\s*")
AUDIO_EXTENSIONS = (".mp3", ".m4a", ".aac")
NOTE_AWEME_TYPES = {2, 68, 150}
NOT_FOUND_FILTER_TOKENS = ("NOT_EXIST", "NOT_FOUND", "DELETE", "REMOVED")
MOBILE_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
API_HINT = (
    "Set DOUYIN_API_BASE_URL to a trusted self-hosted Evil0ctal/Douyin_TikTok_Download_API "
    "(Apache-2.0) deployment with public access to /api/v1/douyin/video or /api/hybrid/video_data."
)
MOBILE_HINT = f"{API_HINT} {cookie_hint('douyin')}"
MOBILE_WARNING = "Used the Douyin mobile share page. DOUYIN_API_BASE_URL can provide fuller metadata."


def _post_parts(url: str) -> tuple[str, str] | None:
    parts = urlsplit(url)
    match = POST_PATH.fullmatch(parts.path)
    if match:
        kind, post_id = match.groups()
        return ("video" if kind == "video" else "note"), post_id
    modal_id = parse_qs(parts.query).get("modal_id", [""])[0]
    if POST_ID.fullmatch(modal_id):
        return ("note" if parts.path.rstrip("/").endswith(NOTE_MODAL_SUFFIXES) else "video"), modal_id
    return None


def _canonical(kind: str, post_id: str) -> str:
    return f"https://www.douyin.com/{kind}/{post_id}"


def _media_url(value) -> str | None:
    if url := http_url(value):
        return url
    if isinstance(value, list):
        for candidate in value:
            if url := http_url(candidate):
                return url
        return None
    data = record(value)
    for candidate in items(data.get("url_list")):
        if url := http_url(candidate):
            return url
    return None


def _image_url(item) -> str | None:
    image = record(item)
    return (
        _media_url(item)
        or _media_url(image.get("display_image"))
        or _media_url(image.get("watermark_free_download_url_list"))
        or _media_url(image.get("download_url_list"))
        or _media_url(image.get("label_large"))
    )


def _text_extra_title(raw_desc: str, text_extra: list) -> str | None:
    if not raw_desc:
        return None
    for entry in text_extra:
        span = record(entry)
        if integer(span.get("type")) != 7:
            continue
        start = integer(span.get("start"))
        end = integer(span.get("end"))
        if start is not None and end is not None and 0 <= start < end <= len(raw_desc):
            if extracted := text(raw_desc[start:end]):
                return extracted
    return None


def _looks_like_audio_uri(value: str | None) -> bool:
    if not value:
        return False
    lowered = value.lower()
    path = urlsplit(lowered).path if "://" in lowered else lowered.split("?", 1)[0]
    return path.endswith(AUDIO_EXTENSIONS) or "/ies-music-" in lowered or "ies-music-" in path


def _is_audio_placeholder_video(
    video: dict, url: str | None, duration: float | None, width: int | None, height: int | None,
) -> bool:
    if (duration or 0) > 0 or (width or 0) > 0 or (height or 0) > 0:
        return False
    play_addr = record(video.get("play_addr"))
    play_addr_h264 = record(video.get("play_addr_h264"))
    candidates = [
        url,
        text(play_addr.get("uri")),
        text(play_addr_h264.get("uri")),
        *(text(candidate) for candidate in items(play_addr.get("url_list"))),
        *(text(candidate) for candidate in items(play_addr_h264.get("url_list"))),
    ]
    return any(_looks_like_audio_uri(candidate) for candidate in candidates)


def _normalize(post: dict, kind: str, post_id: str, *, settings: Settings | None = None) -> ResolveResult:
    raw_desc = post.get("desc") if isinstance(post.get("desc"), str) else ""
    caption = text(raw_desc) or text(post.get("caption")) or ""
    article_info = record(post.get("article_info"))
    image_post_info = record(post.get("image_post_info"))
    text_extra = items(post.get("text_extra"))

    text_content = caption
    article_body = (
        text(article_info.get("article_content"))
        or text(article_info.get("content"))
        or text(article_info.get("abstract"))
    )
    if article_body and article_body not in text_content:
        text_content = f"{text_content}\n\n{article_body}" if text_content else article_body
    if not text_content:
        text_content = text(record(post.get("seo_info")).get("ocr_content")) or ""

    explicit_title = (
        text(post.get("title"))
        or text(post.get("item_title"))
        or text(post.get("preview_title"))
        or text(post.get("long_title"))
        or text(article_info.get("title"))
        or text(image_post_info.get("title"))
        or _text_extra_title(raw_desc, text_extra)
    )
    if explicit_title:
        title = explicit_title
    elif caption and len(caption) <= 120 and "\n" not in caption:
        title = caption
    else:
        title = None

    author_data = record(post.get("author"))
    author_handle = identifier(author_data.get("unique_id")) or identifier(author_data.get("short_id"))
    author_url = http_url(author_data.get("url"))
    if not author_url and (sec_id := text(author_data.get("sec_uid"))):
        if re.fullmatch(r"[A-Za-z0-9_-]+", sec_id):
            author_url = f"https://www.douyin.com/user/{sec_id}"
    raw_tags = [text(record(tag).get("hashtag_name")) for tag in text_extra]
    stats = record(post.get("statistics"))
    metrics = {
        key: count
        for key, field in (
            ("likes", "digg_count"),
            ("comments", "comment_count"),
            ("shares", "share_count"),
            ("collects", "collect_count"),
            ("plays", "play_count"),
        )
        if (count := integer(stats.get(field))) is not None
    }

    raw_images = (
        items(post.get("images"))
        or items(image_post_info.get("images"))
        or items(post.get("image_infos"))
    )
    aweme_type = integer(post.get("aweme_type"))
    is_note = bool(raw_images) or aweme_type in NOTE_AWEME_TYPES or bool(article_info)
    media = []
    if is_note:
        kind = "note"
        for item in raw_images:
            image = record(item)
            if url := _image_url(item):
                display = record(image.get("display_image"))
                media.append(MediaItem(
                    type="image",
                    url=url,
                    width=integer(image.get("width")) or integer(display.get("width")),
                    height=integer(image.get("height")) or integer(display.get("height")),
                ))
    else:
        video = record(post.get("video"))
        url = _media_url(video.get("play_addr")) or _media_url(video.get("play_addr_h264"))
        width, height = integer(video.get("width")), integer(video.get("height"))
        duration = number(video.get("duration"))
        if duration is None:
            duration = number(post.get("duration"))
        if settings and (not url or (height and height > settings.preview_max_height)):
            # Prefer the largest fitting rendition. Keep the public source if no variant is known.
            choices = []
            for variant in items(video.get("bit_rate")):
                addr = record(record(variant).get("play_addr"))
                h = integer(addr.get("height"))
                size = integer(addr.get("data_size"))
                if h and h <= settings.preview_max_height and (size or 0) <= settings.max_download_bytes:
                    if candidate := _media_url(addr):
                        choices.append((h, integer(addr.get("width")), candidate))
            if choices:
                height, width, url = max(choices, key=lambda item: item[0])
        if _is_audio_placeholder_video(video, url, duration, width, height):
            kind = "note"
        elif url:
            kind = "video"
            media.append(MediaItem(
                type="video",
                url=url,
                cover_url=_media_url(video.get("cover") or video.get("origin_cover")),
                width=width, height=height,
                duration_sec=duration / 1000 if duration is not None else None,
                duration_source="metadata" if duration is not None else None,
            ))

    return ResolveResult(
        platform="douyin",
        id=post_id,
        canonical_url=_canonical(kind, post_id),
        title=title,
        author=Author(
            name=text(author_data.get("nickname")),
            handle=author_handle,
            id=identifier(author_data.get("uid") or author_data.get("sec_uid")),
            url=author_url,
        ) if author_data else None,
        published_at=epoch_utc(post.get("create_time")),
        text_content=text_content,
        tags=hashtags(raw_tags, text_content),
        public_metrics=metrics,
        media_urls=media,
        media_status="confirmed_av" if kind == "video" else "confirmed_non_av",
    )


def _is_not_found_filter(entries: list) -> bool:
    for entry in entries:
        reason = (text(record(entry).get("filter_reason")) or "").upper()
        if reason and any(token in reason for token in NOT_FOUND_FILTER_TOKENS):
            return True
    return False


def _parse_mobile_post(html: str) -> tuple[dict, bool]:
    decoder = json.JSONDecoder()
    last_json_error: json.JSONDecodeError | None = None
    not_found = False
    for match in ROUTER_DATA.finditer(html):
        try:
            data, _ = decoder.raw_decode(html, match.end())
        except json.JSONDecodeError as exc:
            last_json_error = exc
            continue
        for page, value in record(record(data).get("loaderData")).items():
            if page.startswith(("video_", "note_", "slides_", "article_")):
                loader = record(value)
                if detail := record(loader.get("aweme_detail")):
                    return detail, False
                if _is_not_found_filter(items(loader.get("filter_list"))):
                    not_found = True
                for key in ("videoInfoRes", "noteInfoRes", "articleInfoRes"):
                    info = record(loader.get(key))
                    if not info:
                        continue
                    posts = items(info.get("item_list"))
                    if posts and record(posts[0]):
                        return posts[0], False
                    if detail := record(info.get("aweme_detail")):
                        return detail, False
                    if _is_not_found_filter(items(info.get("filter_list"))):
                        not_found = True
    if not_found:
        return {}, True
    if last_json_error is not None:
        raise last_json_error
    return {}, False


def _mobile_post(html: str) -> dict:
    post, _ = _parse_mobile_post(html)
    return post


def _api_post(
    target: str, post_id: str, settings: Settings, http_client: httpx.Client | None
) -> tuple[int, dict]:
    # The base address is trusted operator configuration. Redirects stay disabled
    # so the one configured endpoint cannot send the request somewhere else.
    api_headers = {"User-Agent": settings.user_agent}
    if settings.douyin_api_token:
        api_headers["Authorization"] = f"Bearer {settings.douyin_api_token}"
    base_options = {
        "headers": api_headers,
        "follow_redirects": False,
    }
    base = settings.douyin_api_base_url

    def fetch(client: httpx.Client) -> tuple[int, dict]:
        deadline = monotonic() + time_left(settings.timeout_sec)

        def get_json(url: str, *, params: dict | None = None, timeout: float | None = None) -> tuple[int, dict | None]:
            req_timeout = time_left(settings.timeout_sec) if timeout is None else time_left(timeout)
            response = client.get(url, params=params, timeout=req_timeout, **base_options)
            if response.status_code not in {200, 202}:
                return response.status_code, None
            return response.status_code, record(response.json())

        status, payload = retry_transient(lambda: get_json(
            f"{base}/api/v1/douyin/video",
            params={"aweme_id": post_id, "include_raw": "true", "wait": min(10, settings.timeout_sec / 2)},
        ))
        if status in {404, 405}:
            status, payload = retry_transient(lambda: get_json(
                f"{base}/api/hybrid/video_data", params={"url": target, "minimal": "false"},
            ))
        if status == 202:
            task = record(payload)
            task_id = text(task.get("task_id"))
            if not task_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", task_id):
                return 202, {}
            while (remaining := deadline - monotonic()) > 0:
                poll_status, poll_payload = retry_transient(lambda: get_json(
                    f"{base}/api/v1/tasks/{task_id}", timeout=max(0.001, deadline - monotonic()),
                ))
                if poll_status != 200:
                    return poll_status, {}
                task = record(record(poll_payload).get("data"))
                if task.get("state") == "done":
                    return 200, unpack(record(task.get("data")))
                if task.get("state") not in {"queued", "running"}:
                    code = record(task.get("error")).get("code")
                    return {"NOT_FOUND": 404, "RATE_LIMITED": 429, "LOGIN_REQUIRED": 403}.get(code, 502), {}
                sleep(min(0.25, max(0, deadline - monotonic())))
            return 202, {}
        if status != 200:
            return status, {}
        payload = record(payload)
        return integer(payload.get("code")) or 200, unpack(record(payload.get("data")))

    def unpack(data: dict) -> dict:
        raw = record(data.get("raw"))
        return record(data.get("aweme_detail")) or record(raw.get("aweme_detail")) or raw or data

    if http_client is not None:
        return fetch(http_client)
    verify = {"verify": system_ssl_context()} if settings.use_system_certs else {}
    with httpx.Client(trust_env=False, **verify) as client:
        return fetch(client)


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


def _mobile_page(
    kind: str, post_id: str, settings: Settings, http_client: httpx.Client | None, resolver: Resolver | None,
    use_cookie: bool,
) -> tuple[int, str]:
    url = f"https://www.iesdouyin.com/share/{kind}/{post_id}/"
    headers = {
        "User-Agent": MOBILE_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if use_cookie and (header := cookie_header_for(url, "douyin", settings)):
        headers["Cookie"] = header
    with guarded_stream(
        "GET", url, timeout=settings.timeout_sec, client=http_client, resolver=resolver,
        headers=headers, allow_fake_ip=settings.allow_fake_ip,
        trust_env_proxy=settings.trust_env_proxy, use_system_certs=settings.use_system_certs,
        proxy_url=settings.proxy_for("douyin"),
    ) as response:
        if response.status_code != 200:
            return response.status_code, ""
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
        body = bytearray()
        for chunk in response.iter_bytes(chunk_size=64 * 1024):
            time_left()
            body.extend(chunk)
            if len(body) > 4 * 1024 * 1024:
                raise ValueError("The mobile share page exceeded the response size limit.")
        if expected_length is not None and len(body) < expected_length:
            raise http.client.IncompleteRead(bytes(body), expected_length - len(body))
        if _has_incomplete_compressed_stream(response):
            raise httpx.DecodingError("Truncated compressed response stream.")
        return response.status_code, body.decode(response.encoding or "utf-8", errors="replace")


def resolve_douyin(
    url: str,
    *,
    settings: Settings | None = None,
    http_client: httpx.Client | None = None,
    resolver: Resolver | None = None,
    use_byo_cookie: bool = False,
) -> ResolveResult:
    settings = settings or Settings.from_env()
    post_id = None
    canonical_url = None
    hint = API_HINT if settings.douyin_api_base_url else MOBILE_HINT

    def error(code: ErrorCode, message: str, network_hint: str | None = None) -> ResolveResult:
        return ResolveResult(
            ok=False, platform="douyin", id=post_id, canonical_url=canonical_url,
            error=ErrorInfo(code=code, message=message, hint=network_hint or (hint if canonical_url else None)),
        )

    try:
        url = validate_url(extract_url(url), resolve_dns=False)
        host = (urlsplit(url).hostname or "").removesuffix(".")
        if host == "v.douyin.com":
            url = short_link(url, "douyin", settings, http_client, resolver, resolve_redirects, DOMAINS["douyin"],
                          use_byo_cookie=use_byo_cookie)
            host = (urlsplit(url).hostname or "").removesuffix(".")
        if not any(matches_domain(host, domain) for domain in DOMAINS["douyin"]):
            return error("unsupported_domain", "The link did not lead to a Douyin post.")
        post_parts = _post_parts(url)
        if post_parts is None:
            return error("invalid_input", "Provide a Douyin video or image note link with a numeric ID.")
        kind, post_id = post_parts
        canonical_url = _canonical(kind, post_id)
    except UrlGuardError as exc:
        return error(exc.code, exc.message, exc.hint)

    def attempt(cookie: Path | None) -> ResolveResult:
        def fetch_mobile() -> tuple[int, str, dict, bool]:
            status, html = _mobile_page(
                kind, post_id, settings, http_client, resolver, cookie is not None
            )
            if status != 200:
                return status, html, {}, False
            parsed_post, is_not_found = _parse_mobile_post(html)
            return status, html, parsed_post, is_not_found

        try:
            if settings.douyin_api_base_url and cookie is None:
                status, post = _api_post(canonical_url, post_id, settings, http_client)
                if status == 404:
                    return error("not_found", "The configured Douyin API could not find the post or endpoint.")
                if status in {401, 403}:
                    return error("auth_required", "The configured Douyin API denied the request.")
                if status == 429:
                    return error("rate_limited", "The configured Douyin API is rate limiting requests.")
                if status != 200 or not post:
                    return error("upstream_error", f"The configured Douyin API returned HTTP {status} without usable post data.")
            else:
                status, html, post, not_found = retry_transient(fetch_mobile)
                if status in {404, 410} or not_found:
                    return error("not_found", "The Douyin mobile share page could not find the post.")
                if status == 429:
                    return error("rate_limited", "The Douyin mobile share page is rate limiting requests.")
                if status >= 400 and status not in {401, 403}:
                    return error("upstream_error", f"The Douyin mobile share page returned HTTP {status}.")
                if not post:
                    if re.search(r"captcha|访问频繁|安全验证|人机验证", html, re.IGNORECASE):
                        return error("rate_limited", "The Douyin mobile share page presented a rate limit or challenge.")
                    return error("auth_required", "The Douyin mobile share page did not expose public post data.")
        except UrlGuardError as exc:
            return error(exc.code, exc.message, exc.hint)
        except (httpx.HTTPError, http.client.HTTPException, OSError, zlib.error, EOFError) as exc:
            err = classify_network_error(exc, label="Douyin", trust_env_proxy=settings.trust_env_proxy,
                                         use_system_certs=settings.use_system_certs)
            return error(err.code, err.message, err.hint)
        except (httpx.InvalidURL, ValueError):
            return error("upstream_error", "Could not read usable data from the Douyin upstream.")

        if (returned_id := identifier(post.get("aweme_id"))) and returned_id != post_id:
            return error("upstream_error", "Douyin returned data for a different post.")
        result = _normalize(post, kind, post_id, settings=settings)
        if cookie or not settings.douyin_api_base_url:
            result.warnings.append(MOBILE_WARNING)
        return result

    def resolve(cookie):
        return cached_lookup("post", canonical_url, settings, "douyin", lambda: attempt(cookie),
                             enabled=cookie is None and http_client is None and resolver is None)

    return with_cookie_access("douyin", settings, use_byo_cookie,
                              ResolveResult(ok=False, platform="douyin", id=post_id, canonical_url=canonical_url),
                              resolve)


def download_douyin_video(post: ResolveResult, directory: Path, settings: Settings,
                          client: httpx.Client | None, resolver: Resolver | None) -> Path:
    for media in post.media_urls:
        if media.type == "video":
            return guarded_public_media_download(
                media.url, directory / "video", timeout=settings.timeout_sec, max_redirects=settings.max_redirects,
                max_download_bytes=settings.max_download_bytes,
                headers={"User-Agent": MOBILE_USER_AGENT, "Referer": "https://www.douyin.com/"},
                client=client, resolver=resolver, allow_fake_ip=settings.allow_fake_ip,
                trust_env_proxy=settings.trust_env_proxy, use_system_certs=settings.use_system_certs,
                proxy_url=settings.proxy_for("douyin"),
            )
    if post.media_status == "confirmed_non_av" or any(media.type == "image" for media in post.media_urls):
        raise UrlGuardError("invalid_input", "This Douyin post is a text/image note rather than a video.")
    raise UrlGuardError("not_found", "The Douyin post has no video stream.")
