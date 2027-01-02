"""Search providers (Layer 1 search engines, Layer 2 opt-in sidecar, Layer 3 sug expansion).

All outbound HTTP requests pass through url_guard.py SSRF checks with zero built-in cookies,
zero reverse-engineered signatures, and strict deadline budgets.
"""
import base64
import html as _html
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from time import sleep
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlsplit

import httpx

from .._deadline import remaining
from ..config import Settings
from ..url_guard import REDIRECT_STATUSES, Resolver, UrlGuardError, classify_network_error, guarded_stream

SEARCH_BODY_LIMIT = 2 * 1024 * 1024
_MAX_SEARCH_REDIRECTS = 3
_TRANSIENT_HTTP_STATUSES = frozenset({500, 502, 503, 504})
_RETRY_DELAY_SEC = 0.35
_RETRY_MIN_REMAINING_SEC = 1.5
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_DDG_LINK_RE = re.compile(
    r'<a[^>]+class="[^"]*result__a[^"]*"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
    re.I | re.S,
)
_DDG_SNIP_RE = re.compile(
    r'class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</(?:a|div|span)>',
    re.I | re.S,
)
_TAG_RE = re.compile(r"<[^>]+>")
_YT_VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
_YT_INITIAL_DATA_RE = re.compile(r"(?:var\s+ytInitialData|window\[['\"]ytInitialData['\"]\])\s*=\s*")


@dataclass(frozen=True)
class RawHit:
    url: str
    title: str | None = None
    snippet: str | None = None
    source: str = ""
    channel: str | None = None
    duration_text: str | None = None
    view_count_text: str | None = None
    published_text: str | None = None


def _clean_html(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = " ".join(_html.unescape(_TAG_RE.sub(" ", raw)).split())
    return cleaned or None


def _parse_json_object(body: bytes, label: str) -> dict:
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise UrlGuardError("upstream_error", f"{label} returned invalid JSON.") from exc
    if not isinstance(data, dict):
        raise UrlGuardError("upstream_error", f"{label} returned unexpected JSON payload.")
    return data


def _read_bounded(
    method: str,
    url: str,
    *,
    domains: tuple[str, ...],
    settings: Settings,
    headers: dict[str, str],
    timeout_cap: float | None = None,
    client: httpx.Client | None = None,
    resolver: Resolver | None = None,
    proxy_url: str | None = None,
    json_body: dict | None = None,
    body_limit: int = SEARCH_BODY_LIMIT,
    max_redirects: int = 0,
) -> tuple[int, bytes]:
    current_method = method
    current_url = url
    payload_bytes = json.dumps(json_body, ensure_ascii=False).encode("utf-8") if json_body is not None else None
    hops = max(0, max_redirects)
    for hop in range(hops + 1):
        cap = remaining(min(timeout_cap, settings.timeout_sec) if timeout_cap else settings.timeout_sec)
        try:
            with guarded_stream(
                current_method, current_url, timeout=cap, domains=domains, client=client, resolver=resolver,
                headers=headers, content=payload_bytes, allow_fake_ip=settings.allow_fake_ip,
                trust_env_proxy=settings.trust_env_proxy, use_system_certs=settings.use_system_certs,
                proxy_url=proxy_url,
            ) as response:
                if hops > 0 and response.status_code in REDIRECT_STATUSES:
                    location = response.headers.get("location")
                    if location and hop < hops:
                        next_url = urljoin(current_url, location.strip())
                        if urlsplit(current_url).scheme.lower() == "https" and urlsplit(next_url).scheme.lower() != "https":
                            raise UrlGuardError(
                                "ssrf_blocked",
                                "Search provider attempted an insecure redirect downgrade from HTTPS.",
                            )
                        current_url = next_url
                        if response.status_code == 303 or (
                            response.status_code in {301, 302} and current_method.upper() == "POST"
                        ):
                            current_method = "GET"
                            payload_bytes = None
                        continue
                    if location:
                        raise UrlGuardError("redirect_limit", "Search provider exceeded redirect limit.")
                body = bytearray()
                for chunk in response.iter_bytes(chunk_size=64 * 1024):
                    remaining()
                    if len(body) + len(chunk) > body_limit:
                        break
                    body.extend(chunk)
                return response.status_code, bytes(body)
        except UrlGuardError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            err = classify_network_error(exc, label="search provider", trust_env_proxy=settings.trust_env_proxy,
                                         use_system_certs=settings.use_system_certs)
            raise UrlGuardError(err.code, err.message, err.hint) from None
    raise UrlGuardError("redirect_limit", "Search provider exceeded redirect limit.")


def _can_retry() -> bool:
    try:
        return remaining() > _RETRY_MIN_REMAINING_SEC
    except UrlGuardError:
        return False


def _read_bounded_retry(
    method: str,
    url: str,
    *,
    domains: tuple[str, ...],
    settings: Settings,
    headers: dict[str, str],
    timeout_cap: float | None = None,
    client: httpx.Client | None = None,
    resolver: Resolver | None = None,
    proxy_url: str | None = None,
    json_body: dict | None = None,
    body_limit: int = SEARCH_BODY_LIMIT,
    max_redirects: int = 0,
    retry_on_body: Callable[[int, bytes], bool] | None = None,
) -> tuple[int, bytes]:
    for attempt_idx in range(2):
        try:
            kwargs: dict[str, Any] = dict(
                domains=domains, settings=settings, headers=headers,
                timeout_cap=timeout_cap, client=client, resolver=resolver,
                proxy_url=proxy_url, json_body=json_body,
            )
            if body_limit != SEARCH_BODY_LIMIT:
                kwargs["body_limit"] = body_limit
            if max_redirects:
                kwargs["max_redirects"] = max_redirects
            status, body = _read_bounded(method, url, **kwargs)
        except UrlGuardError as exc:
            if attempt_idx == 0 and exc.code == "upstream_error" and _can_retry():
                sleep(_RETRY_DELAY_SEC)
                continue
            raise
        should_retry = status in _TRANSIENT_HTTP_STATUSES or (
            retry_on_body is not None and retry_on_body(status, body)
        )
        if attempt_idx == 0 and should_retry and _can_retry():
            sleep(_RETRY_DELAY_SEC)
            continue
        return status, body
    raise AssertionError("unreachable")


def _check_status(status: int, label: str) -> None:
    if status in {403, 429, 412}:
        raise UrlGuardError("rate_limited", f"{label} rate-limited or blocked the request (HTTP {status}).")
    if status == 401:
        raise UrlGuardError("auth_required", f"{label} rejected credentials (HTTP 401).")
    if status in REDIRECT_STATUSES:
        raise UrlGuardError("upstream_error", f"{label} returned unexpected redirect (HTTP {status}).")
    if status >= 400:
        raise UrlGuardError("upstream_error", f"{label} returned HTTP {status}.")


def search_searxng(
    query: str, limit: int, settings: Settings, *,
    client: httpx.Client | None = None, resolver: Resolver | None = None,
) -> list[RawHit]:
    if not settings.searxng_url:
        raise UrlGuardError("invalid_input", "SOCIAL_READER_SEARXNG_URL is not configured.")
    host = (urlsplit(settings.searxng_url).hostname or "").removesuffix(".")
    url = f"{settings.searxng_url}/search?{urlencode({'q': query, 'format': 'json'})}"
    status, body = _read_bounded(
        "GET", url, domains=(host,), settings=settings,
        headers={"User-Agent": settings.user_agent, "Accept": "application/json"},
        client=client, resolver=resolver,
    )
    _check_status(status, "SearXNG")
    payload = _parse_json_object(body, "SearXNG")
    raw_results = payload.get("results")
    hits: list[RawHit] = []
    for item in (raw_results if isinstance(raw_results, list) else [])[: max(limit * 3, 20)]:
        if isinstance(item, dict) and isinstance(item.get("url"), str):
            hits.append(RawHit(
                url=item["url"],
                title=item.get("title") if isinstance(item.get("title"), str) else None,
                snippet=item.get("content") if isinstance(item.get("content"), str) else None,
                source="searxng",
            ))
    return hits


def search_api(
    query: str, limit: int, settings: Settings, *,
    client: httpx.Client | None = None, resolver: Resolver | None = None,
) -> list[RawHit]:
    if not settings.search_api_key:
        raise UrlGuardError("invalid_input", "SOCIAL_READER_SEARCH_API_KEY is not configured.")
    kind = settings.search_api_provider
    count = max(1, min(20, limit * 2))
    if kind == "tavily":
        status, body = _read_bounded(
            "POST", "https://api.tavily.com/search", domains=("api.tavily.com",), settings=settings,
            headers={"User-Agent": settings.user_agent, "Content-Type": "application/json"},
            json_body={"api_key": settings.search_api_key, "query": query, "max_results": count},
            client=client, resolver=resolver,
        )
        _check_status(status, "Tavily")
        data = _parse_json_object(body, "Tavily")
        items = data.get("results")
        return [
            RawHit(
                url=r["url"],
                title=r.get("title") if isinstance(r.get("title"), str) else None,
                snippet=r.get("content") if isinstance(r.get("content"), str) else None,
                source="api:tavily",
            )
            for r in (items if isinstance(items, list) else []) if isinstance(r, dict) and isinstance(r.get("url"), str)
        ]
    if kind == "serper":
        status, body = _read_bounded(
            "POST", "https://google.serper.dev/search", domains=("google.serper.dev",), settings=settings,
            headers={"User-Agent": settings.user_agent, "X-API-KEY": settings.search_api_key, "Content-Type": "application/json"},
            json_body={"q": query, "num": count},
            client=client, resolver=resolver,
        )
        _check_status(status, "Serper")
        data = _parse_json_object(body, "Serper")
        items = data.get("organic")
        return [
            RawHit(
                url=r["link"],
                title=r.get("title") if isinstance(r.get("title"), str) else None,
                snippet=r.get("snippet") if isinstance(r.get("snippet"), str) else None,
                source="api:serper",
            )
            for r in (items if isinstance(items, list) else []) if isinstance(r, dict) and isinstance(r.get("link"), str)
        ]
    if kind == "brave":
        url = f"https://api.search.brave.com/res/v1/web/search?{urlencode({'q': query, 'count': count})}"
        status, body = _read_bounded(
            "GET", url, domains=("api.search.brave.com",), settings=settings,
            headers={"User-Agent": settings.user_agent, "Accept": "application/json", "X-Subscription-Token": settings.search_api_key},
            client=client, resolver=resolver,
        )
        _check_status(status, "Brave Search")
        data = _parse_json_object(body, "Brave Search")
        web_obj = data.get("web")
        web = web_obj.get("results") if isinstance(web_obj, dict) else []
        return [
            RawHit(
                url=r["url"],
                title=r.get("title") if isinstance(r.get("title"), str) else None,
                snippet=r.get("description") if isinstance(r.get("description"), str) else None,
                source="api:brave",
            )
            for r in (web if isinstance(web, list) else []) if isinstance(r, dict) and isinstance(r.get("url"), str)
        ]
    if kind == "bing":
        url = f"https://api.bing.microsoft.com/v7.0/search?{urlencode({'q': query, 'count': count})}"
        status, body = _read_bounded(
            "GET", url, domains=("api.bing.microsoft.com",), settings=settings,
            headers={"User-Agent": settings.user_agent, "Ocp-Apim-Subscription-Key": settings.search_api_key},
            client=client, resolver=resolver,
        )
        _check_status(status, "Bing Web Search API")
        data = _parse_json_object(body, "Bing Web Search API")
        pages = data.get("webPages")
        web = pages.get("value") if isinstance(pages, dict) else []
        return [
            RawHit(
                url=r["url"],
                title=r.get("name") if isinstance(r.get("name"), str) else None,
                snippet=r.get("snippet") if isinstance(r.get("snippet"), str) else None,
                source="api:bing",
            )
            for r in (web if isinstance(web, list) else []) if isinstance(r, dict) and isinstance(r.get("url"), str)
        ]
    raise UrlGuardError("invalid_input", f"Unsupported SOCIAL_READER_SEARCH_API_PROVIDER: {kind}")


def _unwrap_ddg_url(href: str) -> str:
    href = _html.unescape(href).strip()
    if href.startswith("//"):
        href = "https:" + href
    parts = urlsplit(href)
    if (not parts.hostname or parts.hostname.endswith("duckduckgo.com")) and parts.path.startswith("/l/"):
        uddg = parse_qs(parts.query).get("uddg")
        if uddg and uddg[0]:
            return unquote(uddg[0])
    return href


def search_ddg_html(
    query: str, limit: int, settings: Settings, *,
    client: httpx.Client | None = None, resolver: Resolver | None = None,
) -> list[RawHit]:
    url = f"https://html.duckduckgo.com/html/?{urlencode({'q': query})}"
    status, body = _read_bounded(
        "GET", url, domains=("html.duckduckgo.com", "duckduckgo.com"), settings=settings,
        headers={"User-Agent": BROWSER_UA, "Accept": "text/html,application/xhtml+xml"},
        timeout_cap=12.0, client=client, resolver=resolver,
    )
    _check_status(status, "DuckDuckGo HTML")
    page = body.decode("utf-8", errors="replace")
    if status == 202 or "anomaly-modal" in page.lower() or "bots use duckduckgo too" in page.lower():
        raise UrlGuardError("rate_limited", "DuckDuckGo HTML triggered bot/rate-limit challenge.")
    links = _DDG_LINK_RE.findall(page)
    snips = _DDG_SNIP_RE.findall(page)
    hits: list[RawHit] = []
    for idx, (href, raw_title) in enumerate(links[: max(limit * 3, 20)]):
        target = _unwrap_ddg_url(href)
        snip = _clean_html(snips[idx]) if idx < len(snips) else None
        hits.append(RawHit(url=target, title=_clean_html(raw_title), snippet=snip, source="ddg"))
    return hits


def _unwrap_bing_url(href: str) -> str:
    href = _html.unescape(href).strip()
    parts = urlsplit(href)
    host = (parts.hostname or "").removesuffix(".").lower()
    path_low = parts.path.lower()
    if host.endswith("bing.com") and (
        path_low.startswith("/ck/")
        or path_low.startswith("/alink/")
        or path_low.startswith("/news/apiclick")
    ):
        qs = parse_qs(parts.query)
        for key in ("u", "url"):
            vals = qs.get(key)
            if not vals or not vals[0]:
                continue
            raw_val = vals[0].strip()
            if raw_val.startswith("a1") and len(raw_val) > 2:
                b64 = raw_val[2:]
                pad = "=" * (-len(b64) % 4)
                try:
                    decoded = base64.urlsafe_b64decode(b64 + pad).decode("utf-8", errors="strict").strip()
                    if decoded.startswith(("http://", "https://")):
                        return decoded
                except (ValueError, UnicodeDecodeError):
                    pass
            unquoted = unquote(raw_val).strip()
            if unquoted.startswith(("http://", "https://")):
                return unquoted
    return href


def _is_transient_html(status: int, body: bytes) -> bool:
    if status != 200:
        return False
    head = body[:512].decode("utf-8", errors="replace").lstrip().lower()
    if "<!entity" in head or "<!doctype rss" in head:
        return False
    return head.startswith("<!doctype html") or head.startswith("<html") or "<html" in head[:128]


def _parse_bing_rss(body: bytes, limit: int, label: str) -> list[RawHit]:
    text_body = body.decode("utf-8", errors="replace").strip()
    low = text_body.lower()
    if "<!entity" in low or "<!doctype rss" in low:
        raise UrlGuardError("upstream_error", f"{label} returned disallowed XML content.")
    if not text_body.startswith("<") or "<!doctype" in low:
        raise UrlGuardError("upstream_error", f"{label} returned non-XML or disallowed XML content.")
    try:
        root = ET.fromstring(text_body)
    except ET.ParseError as exc:
        raise UrlGuardError("upstream_error", f"{label} XML could not be parsed.") from exc
    hits: list[RawHit] = []
    for item in root.findall(".//item")[: max(limit * 3, 20)]:
        link = _unwrap_bing_url(item.findtext("link") or "")
        if not link:
            continue
        hits.append(RawHit(
            url=link,
            title=_clean_html(item.findtext("title")),
            snippet=_clean_html(item.findtext("description")),
            source="bing",
        ))
    return hits


def search_bing_public(
    query: str, limit: int, settings: Settings, *,
    client: httpx.Client | None = None, resolver: Resolver | None = None,
) -> list[RawHit]:
    url = f"https://www.bing.com/search?{urlencode({'q': query, 'format': 'rss'})}"
    status, body = _read_bounded_retry(
        "GET", url, domains=("www.bing.com", "bing.com"), settings=settings,
        headers={"User-Agent": BROWSER_UA, "Accept": "application/rss+xml,application/xml,text/xml"},
        timeout_cap=12.0, client=client, resolver=resolver, max_redirects=_MAX_SEARCH_REDIRECTS,
    )
    _check_status(status, "Bing RSS")
    return _parse_bing_rss(body, limit, "Bing RSS")


def search_bing_news_rss(
    query: str, limit: int, settings: Settings, *,
    client: httpx.Client | None = None, resolver: Resolver | None = None,
) -> list[RawHit]:
    count = min(30, max(limit * 2, 15))
    url = f"https://www.bing.com/news/search?{urlencode({'q': query, 'format': 'rss', 'count': count})}"
    status, body = _read_bounded_retry(
        "GET", url, domains=("www.bing.com", "bing.com"), settings=settings,
        headers={"User-Agent": BROWSER_UA, "Accept": "application/rss+xml,application/xml,text/xml"},
        timeout_cap=12.0, client=client, resolver=resolver,
        max_redirects=_MAX_SEARCH_REDIRECTS, retry_on_body=_is_transient_html,
    )
    _check_status(status, "Bing News RSS")
    return _parse_bing_rss(body, limit, "Bing News RSS")


def _yt_text(node: Any) -> str | None:
    if isinstance(node, str):
        return node.strip() or None
    if isinstance(node, dict):
        simple = node.get("simpleText")
        if isinstance(simple, str) and simple.strip():
            return simple.strip()
        runs = node.get("runs")
        if isinstance(runs, list):
            joined = "".join(
                r["text"] for r in runs if isinstance(r, dict) and isinstance(r.get("text"), str)
            ).strip()
            return joined or None
    return None


def _extract_youtube_renderers(payload: Any, seen_ids: set[str]) -> tuple[list[RawHit], str | None]:
    hits: list[RawHit] = []
    continuation: str | None = None
    stack: list[Any] = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(reversed(node))
            continue
        if not isinstance(node, dict):
            continue
        vr = node.get("videoRenderer")
        if isinstance(vr, dict):
            vid = vr.get("videoId")
            if isinstance(vid, str) and _YT_VIDEO_ID_RE.fullmatch(vid) and vid not in seen_ids:
                seen_ids.add(vid)
                title = _yt_text(vr.get("title"))
                channel = (
                    _yt_text(vr.get("ownerText"))
                    or _yt_text(vr.get("longBylineText"))
                    or _yt_text(vr.get("shortBylineText"))
                )
                duration_text = _yt_text(vr.get("lengthText"))
                view_count_text = _yt_text(vr.get("viewCountText")) or _yt_text(vr.get("shortViewCountText"))
                published_text = _yt_text(vr.get("publishedTimeText"))
                desc_parts: list[str] = []
                dms = vr.get("detailedMetadataSnippets")
                if isinstance(dms, list):
                    for item in dms:
                        if isinstance(item, dict):
                            txt = _yt_text(item.get("snippetText"))
                            if txt:
                                desc_parts.append(txt)
                if not desc_parts:
                    desc_txt = _yt_text(vr.get("descriptionSnippet"))
                    if desc_txt:
                        desc_parts.append(desc_txt)
                meta_line = " · ".join(p for p in (channel, duration_text, view_count_text, published_text) if p)
                snippet = " ".join(desc_parts) if desc_parts else (meta_line or None)
                hits.append(RawHit(
                    url=f"https://www.youtube.com/watch?v={vid}",
                    title=title,
                    snippet=snippet,
                    source="youtube",
                    channel=channel,
                    duration_text=duration_text,
                    view_count_text=view_count_text,
                    published_text=published_text,
                ))
            continue
        cir = node.get("continuationItemRenderer")
        if isinstance(cir, dict) and continuation is None:
            ep = cir.get("continuationEndpoint")
            if isinstance(ep, dict):
                cmd = ep.get("continuationCommand")
                if isinstance(cmd, dict) and isinstance(cmd.get("token"), str) and cmd["token"].strip():
                    continuation = cmd["token"].strip()
            continue
        stack.extend(reversed(list(node.values())))
    return hits, continuation


def _parse_yt_initial_data(page: str) -> dict:
    m = _YT_INITIAL_DATA_RE.search(page)
    if not m:
        raise UrlGuardError("upstream_error", "YouTube search HTML did not contain ytInitialData.")
    try:
        data, _ = json.JSONDecoder().raw_decode(page, m.end())
    except ValueError as exc:
        raise UrlGuardError("upstream_error", "YouTube search HTML ytInitialData could not be parsed.") from exc
    if not isinstance(data, dict):
        raise UrlGuardError("upstream_error", "YouTube search HTML returned unexpected ytInitialData.")
    return data


def search_youtube_public(
    query: str, limit: int, settings: Settings, *,
    client: httpx.Client | None = None, resolver: Resolver | None = None,
) -> list[RawHit]:
    yt_domains = ("www.youtube.com", "youtube.com")
    proxy_url = settings.proxy_for("youtube")
    innertube_url = "https://www.youtube.com/youtubei/v1/search?prettyPrint=false"
    ctx = {
        "client": {
            "clientName": "WEB",
            "clientVersion": "2.20250101.00.00",
            "hl": "en",
            "gl": "US",
        }
    }
    post_headers = {
        "User-Agent": BROWSER_UA,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Origin": "https://www.youtube.com",
        "Referer": "https://www.youtube.com/",
    }
    seen_ids: set[str] = set()
    hits: list[RawHit] = []
    continuation: str | None = None
    innertube_err: UrlGuardError | None = None

    try:
        status, body = _read_bounded_retry(
            "POST", innertube_url, domains=yt_domains, settings=settings,
            headers=post_headers, timeout_cap=12.0, client=client, resolver=resolver,
            proxy_url=proxy_url, json_body={"context": ctx, "query": query, "params": "EgIQAQ=="},
            max_redirects=_MAX_SEARCH_REDIRECTS,
        )
        _check_status(status, "YouTube Innertube")
        data = _parse_json_object(body, "YouTube Innertube")
        hits, continuation = _extract_youtube_renderers(data, seen_ids)
    except UrlGuardError as exc:
        if exc.code in {"ssrf_blocked", "timeout"}:
            raise
        innertube_err = exc

    if hits and len(hits) < limit and continuation:
        try:
            can_continue = remaining() > 2.0
        except UrlGuardError:
            can_continue = False
        if can_continue:
            try:
                c_status, c_body = _read_bounded_retry(
                    "POST", innertube_url, domains=yt_domains, settings=settings,
                    headers=post_headers, timeout_cap=12.0, client=client, resolver=resolver,
                    proxy_url=proxy_url, json_body={"context": ctx, "continuation": continuation},
                    max_redirects=_MAX_SEARCH_REDIRECTS,
                )
                if c_status == 200:
                    c_data = _parse_json_object(c_body, "YouTube Innertube")
                    more_hits, _ = _extract_youtube_renderers(c_data, seen_ids)
                    hits.extend(more_hits)
            except UrlGuardError as exc:
                if exc.code in {"ssrf_blocked", "timeout"}:
                    raise

    if hits:
        return hits

    html_url = f"https://www.youtube.com/results?{urlencode({'search_query': query, 'sp': 'EgIQAQ=='})}"
    try:
        h_status, h_body = _read_bounded_retry(
            "GET", html_url, domains=yt_domains, settings=settings,
            headers={"User-Agent": BROWSER_UA, "Accept": "text/html,application/xhtml+xml"},
            timeout_cap=12.0, client=client, resolver=resolver, proxy_url=proxy_url,
            body_limit=3 * 1024 * 1024, max_redirects=_MAX_SEARCH_REDIRECTS,
        )
        _check_status(h_status, "YouTube Search HTML")
        yt_data = _parse_yt_initial_data(h_body.decode("utf-8", errors="replace"))
        html_hits, _ = _extract_youtube_renderers(yt_data, seen_ids)
        return html_hits
    except UrlGuardError as exc:
        if exc.code in {"ssrf_blocked", "timeout"}:
            raise
        if innertube_err is not None:
            raise innertube_err
        return []


def search_sidecar(
    platform: str, query: str, limit: int, settings: Settings, *,
    client: httpx.Client | None = None, resolver: Resolver | None = None,
) -> list[RawHit]:
    headers = {"User-Agent": settings.user_agent, "Accept": "application/json"}
    if platform == "douyin":
        if not settings.douyin_api_base_url:
            raise UrlGuardError("invalid_input", "DOUYIN_API_BASE_URL is not configured for Douyin sidecar search.")
        base = settings.douyin_api_base_url
        url = f"{base}{settings.douyin_search_path}?{urlencode({'keyword': query, 'limit': limit})}"
        if settings.douyin_api_token:
            headers["Authorization"] = f"Bearer {settings.douyin_api_token}"
    elif platform == "x":
        if not settings.x_search_api_url:
            raise UrlGuardError("invalid_input", "SOCIAL_READER_X_SEARCH_API_URL is not configured for X sidecar search.")
        base = settings.x_search_api_url
        url = f"{base}?{urlencode({'q': query, 'limit': limit})}"
    else:
        raise UrlGuardError("invalid_input", f"Sidecar search is unsupported for platform: {platform}")

    host = (urlsplit(base).hostname or "").removesuffix(".")
    status, body = _read_bounded(
        "GET", url, domains=(host,), settings=settings, headers=headers,
        timeout_cap=12.0, client=client, resolver=resolver,
    )
    _check_status(status, f"{platform} sidecar")
    try:
        payload = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise UrlGuardError("upstream_error", f"{platform} sidecar returned invalid JSON.") from exc
    items = (
        payload if isinstance(payload, list)
        else payload.get("hits") or payload.get("results") or payload.get("data") or payload.get("items") or []
    )
    if isinstance(items, dict):
        items = items.get("items") or items.get("list") or items.get("results") or []
    hits: list[RawHit] = []
    for entry in (items if isinstance(items, list) else [])[: max(limit * 2, 20)]:
        if not isinstance(entry, dict):
            continue
        raw_url = entry.get("url") or entry.get("canonical_url") or entry.get("share_url")
        if not raw_url and platform == "douyin" and (aid := entry.get("aweme_id") or entry.get("video_id") or entry.get("id")):
            raw_url = f"https://www.douyin.com/video/{str(aid).strip()}"
        if not raw_url and platform == "x" and (tid := entry.get("tweet_id") or entry.get("id")):
            raw_handle = entry.get("handle") or entry.get("screen_name") or "i"
            handle = str(raw_handle).strip().lstrip("@")
            if not re.fullmatch(r"[A-Za-z0-9_]{1,30}", handle):
                handle = "i"
            raw_url = f"https://x.com/{handle}/status/{str(tid).strip()}"
        if isinstance(raw_url, str) and raw_url.strip():
            title = next((v for v in (entry.get("title"), entry.get("desc")) if isinstance(v, str) and v.strip()), None)
            snippet = next((v for v in (entry.get("snippet"), entry.get("text"), entry.get("desc")) if isinstance(v, str) and v.strip()), None)
            hits.append(RawHit(url=raw_url.strip(), title=title, snippet=snippet, source="sidecar"))
    return hits


def fetch_douyin_sug(
    query: str, settings: Settings, *,
    client: httpx.Client | None = None, resolver: Resolver | None = None,
) -> tuple[list[str], str | None]:
    """Layer 3: lightweight 2-3s unauthenticated Douyin suggest expansion (soft-fail only)."""
    url = f"https://www.douyin.com/aweme/v1/web/search/sug/?{urlencode({'keyword': query, 'source': 'normal_search'})}"
    try:
        status, body = _read_bounded(
            "GET", url, domains=("www.douyin.com", "douyin.com"), settings=settings,
            headers={"User-Agent": BROWSER_UA, "Referer": "https://www.douyin.com/", "Accept": "application/json"},
            timeout_cap=3.0, client=client, resolver=resolver, proxy_url=settings.proxy_for("douyin"),
        )
        if status != 200:
            return [], f"Douyin sug expansion returned HTTP {status}; continued without query expansion."
        payload = _parse_json_object(body, "Douyin sug")
        sug_list = payload.get("sug_list") or payload.get("data") or []
        words: list[str] = []
        for entry in (sug_list if isinstance(sug_list, list) else []):
            if isinstance(entry, dict):
                w = entry.get("content") or entry.get("word")
            elif isinstance(entry, str):
                w = entry
            else:
                w = None
            if isinstance(w, str) and (clean := w.strip()) and clean not in words:
                words.append(clean)
        if not words:
            return [], "Douyin query suggest returned empty suggestions; continuing with the original query."
        return words[:5], None
    except (UrlGuardError, ValueError, OSError, TimeoutError) as exc:
        msg = exc.message if isinstance(exc, UrlGuardError) else type(exc).__name__
        return [], f"Douyin sug expansion skipped ({msg})."
