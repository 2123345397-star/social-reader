import json
import re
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

POST_PATH = re.compile(r"/(?:share/)?(video|note|slides)/([0-9]+)/?")
POST_ID = re.compile(r"[0-9]+")
ROUTER_DATA = re.compile(r"window\._ROUTER_DATA\s*=\s*")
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
        return ("note" if parts.path.rstrip("/").endswith(("/note", "/slides")) else "video"), modal_id
    return None


def _canonical(kind: str, post_id: str) -> str:
    return f"https://www.douyin.com/{kind}/{post_id}"


def _media_url(value) -> str | None:
    if url := http_url(value):
        return url
    data = record(value)
    for candidate in items(data.get("url_list")):
        if url := http_url(candidate):
            return url
    return None


def _normalize(post: dict, kind: str, post_id: str, *, settings: Settings | None = None) -> ResolveResult:
    caption = text(post.get("desc")) or ""
    author_data = record(post.get("author"))
    author_handle = identifier(author_data.get("unique_id")) or identifier(author_data.get("short_id"))
    author_url = http_url(author_data.get("url"))
    if not author_url and (sec_id := text(author_data.get("sec_uid"))):
        if re.fullmatch(r"[A-Za-z0-9_-]+", sec_id):
            author_url = f"https://www.douyin.com/user/{sec_id}"
    raw_tags = [text(record(tag).get("hashtag_name")) for tag in items(post.get("text_extra"))]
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

    raw_images = items(post.get("images")) or items(record(post.get("image_post_info")).get("images"))
    media = []
    if raw_images:
        kind = "note"
        for item in raw_images:
            image = record(item)
            if url := _media_url(item) or _media_url(image.get("display_image")):
                media.append(MediaItem(
                    type="image", url=url, width=integer(image.get("width")),
                    height=integer(image.get("height")),
                ))
    elif kind == "video":
        video = record(post.get("video"))
        url = _media_url(video.get("play_addr")) or _media_url(video.get("play_addr_h264"))
        width, height = integer(video.get("width")), integer(video.get("height"))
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
        if url:
            duration = number(video.get("duration"))
            if duration is None:
                duration = number(post.get("duration"))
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
        title=text(post.get("title")) or caption or None,
        author=Author(
            name=text(author_data.get("nickname")),
            handle=author_handle,
            id=identifier(author_data.get("uid") or author_data.get("sec_uid")),
            url=author_url,
        ) if author_data else None,
        published_at=epoch_utc(post.get("create_time")),
        text_content=caption,
        tags=hashtags(raw_tags, caption),
        public_metrics=metrics,
        media_urls=media,
        media_status="confirmed_av" if kind == "video" else "confirmed_non_av",
    )


def _mobile_post(html: str) -> dict:
    decoder = json.JSONDecoder()
    for match in ROUTER_DATA.finditer(html):
        try:
            data, _ = decoder.raw_decode(html, match.end())
        except ValueError:
            continue
        for page, value in record(record(data).get("loaderData")).items():
            if page.startswith(("video_", "note_", "slides_")):
                loader = record(value)
                info = record(loader.get("videoInfoRes") or loader.get("noteInfoRes"))
                posts = items(info.get("item_list"))
                if posts and record(posts[0]):
                    return posts[0]
    return {}


def _api_post(
    target: str, post_id: str, settings: Settings, http_client: httpx.Client | None
) -> tuple[int, dict]:
    # The base address is trusted operator configuration. Redirects stay disabled
    # so the one configured endpoint cannot send the request somewhere else.
    api_headers = {"User-Agent": settings.user_agent}
    if settings.douyin_api_token:
        api_headers["Authorization"] = f"Bearer {settings.douyin_api_token}"
    options = {
        "headers": api_headers,
        "follow_redirects": False,
        "timeout": time_left(settings.timeout_sec),
    }
    base = settings.douyin_api_base_url

    def fetch(client: httpx.Client) -> tuple[int, dict]:
        deadline = monotonic() + time_left(settings.timeout_sec)
        response = client.get(
            f"{base}/api/v1/douyin/video",
            params={"aweme_id": post_id, "include_raw": "true", "wait": min(10, settings.timeout_sec / 2)},
            **options,
        )
        if response.status_code in {404, 405}:
            response = client.get(
                f"{base}/api/hybrid/video_data", params={"url": target, "minimal": "false"}, **options,
            )
        if response.status_code == 202:
            task = record(response.json())
            task_id = text(task.get("task_id"))
            if not task_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", task_id):
                return 202, {}
            while (remaining := deadline - monotonic()) > 0:
                response = client.get(f"{base}/api/v1/tasks/{task_id}", **(options | {"timeout": time_left(remaining)}))
                if response.status_code != 200:
                    return response.status_code, {}
                task = record(record(response.json()).get("data"))
                if task.get("state") == "done":
                    return 200, unpack(record(task.get("data")))
                if task.get("state") not in {"queued", "running"}:
                    code = record(task.get("error")).get("code")
                    return {"NOT_FOUND": 404, "RATE_LIMITED": 429, "LOGIN_REQUIRED": 403}.get(code, 502), {}
                sleep(min(0.25, max(0, deadline - monotonic())))
            return 202, {}
        if response.status_code != 200:
            return response.status_code, {}
        payload = record(response.json())
        return integer(payload.get("code")) or 200, unpack(record(payload.get("data")))

    def unpack(data: dict) -> dict:
        raw = record(data.get("raw"))
        return record(data.get("aweme_detail")) or record(raw.get("aweme_detail")) or raw or data

    if http_client is not None:
        return fetch(http_client)
    verify = {"verify": system_ssl_context()} if settings.use_system_certs else {}
    with httpx.Client(trust_env=False, **verify) as client:
        return fetch(client)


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
        body = bytearray()
        for chunk in response.iter_bytes(chunk_size=64 * 1024):
            time_left()
            body.extend(chunk)
            if len(body) > 4 * 1024 * 1024:
                raise ValueError("The mobile share page exceeded the response size limit.")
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
                status, html = retry_transient(lambda: _mobile_page(
                    kind, post_id, settings, http_client, resolver, cookie is not None))
                if status in {404, 410}:
                    return error("not_found", "The Douyin mobile share page could not find the post.")
                if status == 429:
                    return error("rate_limited", "The Douyin mobile share page is rate limiting requests.")
                if status >= 400 and status not in {401, 403}:
                    return error("upstream_error", f"The Douyin mobile share page returned HTTP {status}.")
                post = _mobile_post(html)
                if not post:
                    if re.search(r"captcha|访问频繁|安全验证|人机验证", html, re.IGNORECASE):
                        return error("rate_limited", "The Douyin mobile share page presented a rate limit or challenge.")
                    return error("auth_required", "The Douyin mobile share page did not expose public post data.")
        except UrlGuardError as exc:
            return error(exc.code, exc.message, exc.hint)
        except (httpx.HTTPError, OSError) as exc:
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
    if any(media.type == "image" for media in post.media_urls):
        raise UrlGuardError("invalid_input", "This Douyin post is an image note rather than a video.")
    raise UrlGuardError("not_found", "The Douyin post has no video stream.")
