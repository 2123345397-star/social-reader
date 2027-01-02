"""Search normalization, relevance evaluation, fallback orchestration, and --resolve pipeline."""
import re
from collections.abc import Callable
from concurrent.futures import Future, TimeoutError as FutureTimeoutError, wait
from contextvars import copy_context
from threading import BoundedSemaphore, Event, Lock, Thread
from time import monotonic, perf_counter
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

from .._deadline import budget, cancel_event, progress, remaining
from .._media_cache import timed
from ..adapters.douyin import POST_ID as DOUYIN_POST_ID
from ..adapters.douyin import _canonical as douyin_canonical
from ..adapters.douyin import _post_parts as douyin_post_parts
from ..adapters.douyin import resolve_douyin
from ..adapters.x import STATUS_PATH as X_STATUS_PATH, parse_x_post_path, resolve_x
from ..config import Settings
from ..schemas import (
    ErrorCode,
    ErrorInfo,
    ProviderAttempt,
    ResolveResult,
    SearchHit,
    SearchMediaType,
    SearchPlatform,
    SearchProvider,
    SearchResult,
)
from ..url_guard import Resolver, UrlGuardError, _safe_reason, matches_domain, validate_url
from .providers import (
    RawHit,
    fetch_douyin_sug,
    search_api,
    search_bing_news_rss,
    search_bing_public,
    search_ddg_html,
    search_searxng,
    search_sidecar,
    search_youtube_public,
)

DOUYIN_SEARCH_DOMAINS = ("douyin.com", "v.douyin.com", "iesdouyin.com")
X_SEARCH_DOMAINS = ("x.com", "twitter.com")
YOUTUBE_SEARCH_DOMAINS = ("youtube.com", "youtu.be")
INSTAGRAM_SEARCH_DOMAINS = ("instagram.com", "instagr.am")
_YOUTUBE_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com")
_YOUTUBE_VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
_INSTAGRAM_RESERVED_USERS = frozenset({
    "accounts", "explore", "share", "stories", "api", "graphql",
    "static", "oembed", "direct", "reels", "reel", "p", "tv",
})
_INSTAGRAM_POST_PATH_RE = re.compile(
    r"^/(?:(?P<user>[A-Za-z0-9._]{1,30})/)?(?P<kind>p|reel|reels|tv)/(?P<id>[A-Za-z0-9_-]{5,40})(?:/.*)?$",
    re.I,
)
_AT_HANDLE_RE = re.compile(r"(?<![A-Za-z0-9_])@([A-Za-z0-9_]{1,30})(?![A-Za-z0-9_])")
_LATIN_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{2,}")
_CJK_RUN_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]{2,}")
_X_VIDEO_PATH_RE = re.compile(r"/status(?:es)?/[0-9]+/video/[0-9]+/?$", re.I)
_X_PHOTO_PATH_RE = re.compile(r"/status(?:es)?/[0-9]+/photo/[0-9]+/?$", re.I)
_QUERY_STOPWORDS = frozenset({"the", "and", "for", "with", "from", "site", "status", "http", "https", "www", "com"})
_WEAK_GENRE_TOKENS = frozenset({
    "video", "videos", "clip", "clips", "short", "shorts", "reel", "reels",
    "photo", "photos", "image", "images", "pic", "pics", "post", "posts",
    "tweet", "tweets", "thread", "news", "update", "official", "live",
    "tutorial", "guide", "review", "demo", "vlog", "funny", "viral",
    "视频", "短视频", "图文", "笔记", "教程", "攻略", "合集", "实拍", "评测", "测评", "分享", "推荐", "直播", "官方",
})
_WEB_PROVIDERS = frozenset({"ddg", "bing", "searxng", "api"})
_EXACT_REASONS = frozenset({"exact_query_match", "handle_match"})
_DDG_COOLDOWN_SEC = 60.0

_status_lock = Lock()
_provider_last_status: dict[str, dict[str, Any]] = {}
_ddg_cooldown_until: float = 0.0


def _ddg_in_cooldown() -> bool:
    with _status_lock:
        return monotonic() < _ddg_cooldown_until


def _trip_ddg_cooldown() -> None:
    global _ddg_cooldown_until
    with _status_lock:
        _ddg_cooldown_until = monotonic() + _DDG_COOLDOWN_SEC


def _reset_ddg_cooldown() -> None:
    global _ddg_cooldown_until
    with _status_lock:
        _ddg_cooldown_until = 0.0


def _record_provider_status(provider: str, attempt: ProviderAttempt) -> None:
    with _status_lock:
        _provider_last_status[provider] = {
            "ok": attempt.ok,
            "error_code": attempt.error_code,
            "duration_ms": attempt.duration_ms,
            "normalized_hits": attempt.normalized_hits,
            "queries_succeeded": attempt.queries_succeeded,
            "verified_hits": attempt.verified_hits,
            "accepted_hits": attempt.accepted_hits,
            "filtered_irrelevant": attempt.filtered_irrelevant,
            "filtered_invalid_url": attempt.filtered_invalid_url,
            "filtered_wrong_platform": attempt.filtered_wrong_platform,
            "filtered_unsupported_path": attempt.filtered_unsupported_path,
        }


def get_search_provider_statuses() -> dict[str, dict[str, Any]]:
    with _status_lock:
        return {k: dict(v) for k, v in _provider_last_status.items()}


def _base_provider(source: str) -> str:
    return source.split(":", 1)[0] if source else ""


def _extract_query_features(query: str) -> tuple[list[str], list[str], list[str], list[str], list[str]]:
    """Extract handles, core CJK entities, CJK bigrams, core Latin tokens, and weak genre tokens."""
    cleaned = query.strip()
    handles = list(dict.fromkeys(m.casefold() for m in _AT_HANDLE_RE.findall(cleaned)))
    handle_set = set(handles)
    latin_core: list[str] = []
    weak_tokens: list[str] = []
    seen_latin: set[str] = set()
    seen_weak: set[str] = set()
    for tok in _LATIN_TOKEN_RE.findall(cleaned):
        low = tok.casefold()
        if low in _QUERY_STOPWORDS or low in handle_set:
            continue
        if low in _WEAK_GENRE_TOKENS:
            if low not in seen_weak:
                seen_weak.add(low)
                weak_tokens.append(low)
            continue
        if low not in seen_latin:
            seen_latin.add(low)
            latin_core.append(low)
    cjk_core: list[str] = []
    cjk_bigrams: list[str] = []
    seen_cjk: set[str] = set()
    seen_bg: set[str] = set()
    for run in _CJK_RUN_RE.findall(cleaned):
        if run in _WEAK_GENRE_TOKENS:
            if run not in seen_weak:
                seen_weak.add(run)
                weak_tokens.append(run)
            continue
        if run not in seen_cjk:
            seen_cjk.add(run)
            cjk_core.append(run)
        if len(run) > 2:
            for i in range(len(run) - 1):
                bg = run[i : i + 2]
                if bg not in _WEAK_GENRE_TOKENS and bg not in seen_bg:
                    seen_bg.add(bg)
                    cjk_bigrams.append(bg)
    return handles, cjk_core, cjk_bigrams, latin_core, weak_tokens


def _extract_query_tokens(query: str) -> list[str]:
    """Compatibility helper returning flat core matching tokens."""
    handles, cjk_core, cjk_bigrams, latin_core, weak_tokens = _extract_query_features(query)
    core = list(dict.fromkeys([*handles, *latin_core, *cjk_core, *cjk_bigrams]))
    return core if core else list(weak_tokens)


def _match_handle_exact(handle: str, url_part: str, text_haystack: str) -> bool:
    """Match an exact @handle in URL author path or standalone mention/token."""
    esc = re.escape(handle)
    if re.search(rf"/{esc}/(?:status(?:es)?|article|p|reel|reels|tv)/", url_part):
        return True
    if re.search(rf"(?<![a-z0-9_])@{esc}(?![a-z0-9_])", text_haystack):
        return True
    if len(handle) >= 3 and re.search(rf"(?<![a-z0-9_]){esc}(?![a-z0-9_])", text_haystack):
        return True
    return False


def _assess_relevance_text(
    text_parts: list[str],
    url_part: str,
    original_query: str,
    applied_query: str | None = None,
) -> tuple[str, str]:
    """Evaluate query relevance over text metadata and canonical URL."""
    text_haystack = " ".join(text_parts).casefold()
    url_low = url_part.casefold()
    haystack = f"{text_haystack} {url_low}".strip()
    handles, cjk_core, cjk_bigrams, latin_core, weak_tokens = _extract_query_features(original_query)
    has_core = bool(handles or cjk_core or cjk_bigrams or latin_core)

    for handle in handles:
        if _match_handle_exact(handle, url_low, text_haystack):
            return "high", "handle_match"

    norm_q = " ".join(original_query.strip().split()).casefold()
    if len(norm_q) >= 2 and not handles and norm_q in haystack:
        if has_core or norm_q not in _WEAK_GENRE_TOKENS:
            return "high", "exact_query_match"

    for ent in cjk_core:
        if ent in haystack:
            return "high", "cjk_entity_match"

    for tok in latin_core:
        if re.search(rf"(?<![a-z0-9_]){re.escape(tok)}(?![a-z0-9_])", haystack) or (len(tok) >= 4 and tok in haystack):
            return "high", "latin_token_match"

    for bg in cjk_bigrams:
        if bg in haystack:
            return "medium", "cjk_partial_match"

    if not has_core and weak_tokens:
        for tok in weak_tokens:
            if re.search(rf"(?<![a-z0-9_]){re.escape(tok)}(?![a-z0-9_])", haystack) or tok in haystack:
                return "medium", "weak_genre_query_match"

    if has_core and weak_tokens:
        matched_weak = any(
            re.search(rf"(?<![a-z0-9_]){re.escape(tok)}(?![a-z0-9_])", text_haystack) or tok in text_haystack
            for tok in weak_tokens
        )
        if matched_weak and text_parts:
            return "low", "weak_genre_token_only"

    if not text_parts:
        return "unverified", "no_text_metadata"
    if not (has_core or weak_tokens):
        return "unverified", "no_matchable_query_tokens"
    return "low", "no_query_overlap"


def _assess_relevance(
    hit: SearchHit,
    original_query: str,
    applied_query: str | None = None,
) -> tuple[str, str]:
    text_parts = [part for part in (hit.title, hit.snippet, hit.channel) if part and part.strip()]
    url_parts = [u for u in dict.fromkeys((hit.canonical_url or "", hit.url or "")) if u]
    return _assess_relevance_text(text_parts, " ".join(url_parts), original_query, applied_query)


def _assess_post_resolve_relevance(
    hit: SearchHit,
    res: ResolveResult,
    original_query: str,
) -> tuple[str, str]:
    """Re-evaluate relevance using verified resolved metadata as primary evidence.

    Stale search engine titles/snippets are only consulted when resolved metadata is empty,
    so an irrelevant post cannot hide behind a stale search snippet.
    """
    body = [part.strip() for part in (res.title, res.text_content, *res.tags) if part and part.strip()]
    author = []
    if res.author:
        if res.author.name:
            author.append(res.author.name)
        if res.author.handle:
            author.append("@" + res.author.handle.lstrip("@"))
    url = res.canonical_url or hit.canonical_url or ""
    rel, reason = _assess_relevance_text(body + author, url, original_query, hit.applied_query)
    if body:
        return rel, "post_resolve_no_query_overlap" if reason == "no_query_overlap" else reason
    if rel in {"high", "medium"}:
        return "medium", reason
    clue, _ = _assess_relevance(hit, original_query, hit.applied_query)
    return ("medium" if clue in {"high", "medium"} else "unverified"), "index_metadata_fallback"


def _infer_url_media_type(url: str, platform: SearchPlatform, kind: str | None = None) -> str:
    if platform == "douyin":
        if kind == "video":
            return "video"
        if kind == "note":
            return "image"
        return "unverified"
    if platform == "x":
        path = urlsplit(url).path
        if _X_VIDEO_PATH_RE.search(path):
            return "video"
        if _X_PHOTO_PATH_RE.search(path):
            return "image"
        return "unverified"
    if platform == "youtube":
        return "video"
    if platform == "instagram":
        return "video" if kind in ("reel", "reels", "tv") else "unverified"
    return "unverified"


def _resolved_media_type(res: ResolveResult) -> str:
    if any(m.type == "video" for m in res.media_urls):
        return "video"
    if any(m.type == "image" for m in res.media_urls):
        return "image"
    return "text"


def _parse_youtube_id(host: str, path: str, query: str) -> str | None:
    clean_path = path.removesuffix("/")
    if host in ("youtu.be", "www.youtu.be"):
        video_id = clean_path.removeprefix("/") if clean_path.startswith("/") else ""
    elif host in _YOUTUBE_HOSTS and clean_path == "/watch":
        values = parse_qs(query, keep_blank_values=True).get("v", [])
        video_id = values[0] if len(values) == 1 else ""
    elif host in _YOUTUBE_HOSTS:
        match = re.fullmatch(r"/(?:shorts|live|embed)/([^/]+)", clean_path)
        video_id = match[1] if match else ""
    else:
        return None
    return video_id if _YOUTUBE_VIDEO_ID_RE.fullmatch(video_id) else None


def _normalize_hit_with_reason(raw: RawHit, platform: SearchPlatform) -> tuple[SearchHit | None, str | None]:
    """Validate allowlisted platform URL, strip tracking params, and return (SearchHit, rejection_reason)."""
    url = (raw.url or "").strip()
    if not url:
        return None, "invalid_url"
    allowed_map: dict[str, tuple[str, ...]] = {
        "douyin": DOUYIN_SEARCH_DOMAINS,
        "x": X_SEARCH_DOMAINS,
        "youtube": YOUTUBE_SEARCH_DOMAINS,
        "instagram": INSTAGRAM_SEARCH_DOMAINS,
    }
    allowed = allowed_map.get(platform)
    if allowed is None:
        return None, "wrong_platform"
    try:
        validate_url(url, resolve_dns=False, domains=allowed)
    except UrlGuardError as exc:
        if exc.code == "unsupported_domain":
            return None, "wrong_platform"
        return None, "invalid_url"
    parts = urlsplit(url)
    host = (parts.hostname or "").removesuffix(".").lower()
    meta_kwargs = dict(
        channel=raw.channel,
        duration_text=raw.duration_text,
        view_count_text=raw.view_count_text,
        published_text=raw.published_text,
    )
    if platform == "douyin":
        if not any(matches_domain(host, d) for d in DOUYIN_SEARCH_DOMAINS):
            return None, "wrong_platform"
        if host == "v.douyin.com":
            clean_path = parts.path.rstrip("/")
            if not clean_path or clean_path == "/":
                return None, "unsupported_path"
            canonical = f"https://v.douyin.com{clean_path}/"
            return (
                SearchHit(
                    url=url, canonical_url=canonical, video_id=None,
                    title=raw.title, snippet=raw.snippet, source=raw.source,
                    media_type="unverified", media_verified=False, **meta_kwargs,
                ),
                None,
            )
        post = douyin_post_parts(url)
        if post is None:
            return None, "unsupported_path"
        kind, video_id = post
        if not DOUYIN_POST_ID.fullmatch(video_id):
            return None, "unsupported_path"
        return (
            SearchHit(
                url=url, canonical_url=douyin_canonical(kind, video_id), video_id=video_id,
                title=raw.title, snippet=raw.snippet, source=raw.source,
                media_type=_infer_url_media_type(url, "douyin", kind), media_verified=False, **meta_kwargs,
            ),
            None,
        )

    if platform == "x":
        if not any(matches_domain(host, d) for d in X_SEARCH_DOMAINS):
            return None, "wrong_platform"
        parsed = parse_x_post_path(parts.path)
        if parsed is None:
            return None, "unsupported_path"
        handle, tweet_id, is_article_path = parsed
        if is_article_path and handle is None:
            return None, "unsupported_path"
        canonical = f"https://x.com/{handle or 'i'}/status/{tweet_id}"
        media_type = "text" if is_article_path else _infer_url_media_type(url, "x")
        return (
            SearchHit(
                url=url, canonical_url=canonical, video_id=tweet_id,
                title=raw.title, snippet=raw.snippet, source=raw.source,
                media_type=media_type, media_verified=False, **meta_kwargs,
            ),
            None,
        )

    if platform == "youtube":
        if not any(matches_domain(host, d) for d in YOUTUBE_SEARCH_DOMAINS):
            return None, "wrong_platform"
        vid = _parse_youtube_id(host, parts.path, parts.query)
        if vid is None:
            return None, "unsupported_path"
        return (
            SearchHit(
                url=url, canonical_url=f"https://www.youtube.com/watch?v={vid}", video_id=vid,
                title=raw.title, snippet=raw.snippet, source=raw.source,
                media_type="video", media_verified=False, **meta_kwargs,
            ),
            None,
        )

    if platform == "instagram":
        if not any(matches_domain(host, d) for d in INSTAGRAM_SEARCH_DOMAINS):
            return None, "wrong_platform"
        if parts.path.lower().startswith("/reels/audio/"):
            return None, "unsupported_path"
        m = _INSTAGRAM_POST_PATH_RE.match(parts.path)
        if m is None:
            return None, "unsupported_path"
        user = m.group("user")
        if user and user.lower() in _INSTAGRAM_RESERVED_USERS:
            return None, "unsupported_path"
        kind = m.group("kind").lower()
        shortcode = m.group("id")
        if kind == "reels" and shortcode.lower() == "audio":
            return None, "unsupported_path"
        norm_kind = "reel" if kind in ("reel", "reels") else kind
        canonical = f"https://www.instagram.com/{norm_kind}/{shortcode}/"
        return (
            SearchHit(
                url=url, canonical_url=canonical, video_id=shortcode,
                title=raw.title, snippet=raw.snippet, source=raw.source,
                media_type=_infer_url_media_type(url, "instagram", norm_kind), media_verified=False, **meta_kwargs,
            ),
            None,
        )

    return None, "wrong_platform"


def normalize_hit(raw: RawHit, platform: SearchPlatform) -> SearchHit | None:
    """Validate allowlisted platform URL, strip tracking params, and extract canonical URL + ID."""
    hit, _ = _normalize_hit_with_reason(raw, platform)
    return hit


def _bing_news_x_query(query: str) -> str:
    q = query.strip()
    m = _AT_HANDLE_RE.match(q)
    if m and q.startswith("@"):
        handle = m.group(1)
        rest = q[m.end():].strip()
        return f"site:x.com/{handle}/status {rest}".strip() if rest else f"site:x.com/{handle}/status"
    return f"site:x.com {q}"


def _build_queries(platform: SearchPlatform, query: str, media_type: SearchMediaType = "any") -> list[str]:
    q = query.strip()
    if platform == "douyin":
        qs = [
            f"site:douyin.com/video {q}",
            f"site:v.douyin.com {q}",
        ]
        if media_type != "video":
            qs.append(f"site:douyin.com/note {q}")
        return [*qs, f"site:douyin.com {q}"]
    if platform == "youtube":
        return [
            f"site:youtube.com/watch {q}",
            f"site:youtube.com {q}",
        ]
    if platform == "instagram":
        m = _AT_HANDLE_RE.match(q)
        if m and q.startswith("@"):
            handle = m.group(1)
            rest = q[m.end():].strip()
            primary = f"site:instagram.com/{handle}/ {rest}".strip()
            return [primary, f"site:instagram.com/reel {q}", f"site:instagram.com/p {q}", f"site:instagram.com {q}"]
        if media_type == "video":
            return [f"site:instagram.com/reel {q}", f"site:instagram.com/p {q}", f"site:instagram.com {q}"]
        return [f"site:instagram.com/p {q}", f"site:instagram.com/reel {q}", f"site:instagram.com {q}"]
    m = _AT_HANDLE_RE.match(q)
    if m and q.startswith("@"):
        handle = m.group(1)
        rest = q[m.end():].strip()
        primary = f"site:x.com/{handle}/status {rest}".strip() if rest else f"site:x.com/{handle}/status"
        return [primary, f'(site:x.com OR site:twitter.com) "/status/" {q}', f"site:x.com {q}"]
    return [
        f'(site:x.com OR site:twitter.com) "/status/" {q}',
        f"site:x.com {q}",
    ]


def _provider_chain(provider: SearchProvider, platform: SearchPlatform, settings: Settings) -> list[str]:
    if provider != "auto":
        return [provider]
    chain: list[str] = []
    if platform == "youtube":
        chain.append("youtube")
    elif platform == "douyin" and settings.douyin_api_base_url:
        chain.append("sidecar")
    elif platform == "x" and settings.x_search_api_url:
        chain.append("sidecar")
    if settings.searxng_url:
        chain.append("searxng")
    if settings.search_api_key:
        chain.append("api")
    chain.extend(["bing", "ddg"])
    return chain


def _select_expansions(original_query: str, suggestions: list[str], *, max_count: int = 2) -> list[str]:
    """Select only suggestions anchored to the original query's core entity tokens."""
    orig_low = original_query.strip().casefold()
    handles, cjk_core, cjk_bigrams, latin_core, _ = _extract_query_features(original_query)
    core_tokens = set([*handles, *cjk_core, *cjk_bigrams, *latin_core])
    candidates = [s.strip() for s in suggestions if isinstance(s, str) and s.strip() and s.strip().casefold() != orig_low]
    deduped = list(dict.fromkeys(candidates))
    if not core_tokens:
        return []

    def is_anchored(sq: str) -> bool:
        sq_low = sq.casefold()
        if orig_low in sq_low:
            return True
        sq_handles, sq_cjk, sq_bg, sq_latin, _ = _extract_query_features(sq)
        sq_core = set([*sq_handles, *sq_cjk, *sq_bg, *sq_latin])
        if core_tokens & sq_core:
            return True
        return any(tok in sq_low for tok in (*cjk_core, *latin_core) if len(tok) >= 2)

    anchored = [sq for sq in deduped if is_anchored(sq)]
    ranked = sorted(
        anchored,
        key=lambda sq: (
            0 if orig_low in sq.casefold() else 1,
            len(sq),
        ),
    )
    return ranked[:max_count]


def _matches_media_filter(hit: SearchHit, media_type: SearchMediaType, *, post_resolve: bool) -> bool:
    if media_type == "any":
        return True
    if post_resolve:
        if hit.media_verified:
            return hit.media_type == media_type
        return hit.media_type in (media_type, "unverified")
    return hit.media_type in (media_type, "unverified")


def _sort_key_for_hit(hit: SearchHit, media_type: SearchMediaType) -> tuple[int, int, int]:
    rel_rank = {"high": 0, "medium": 1, "unverified": 2, "low": 3}.get(hit.relevance, 3)
    exact_rank = 0 if hit.relevance_reason in _EXACT_REASONS else 1
    if media_type == "any":
        return (rel_rank, exact_rank, 0)
    if hit.media_verified and hit.media_type == media_type:
        media_rank = 0
    elif hit.media_type == media_type:
        media_rank = 1
    else:
        media_rank = 2
    return (media_rank, rel_rank, exact_rank)


def _apply_future_result(
    hit: SearchHit,
    fut: Future,
    original_query: str,
) -> None:
    hit.pre_resolve_relevance = hit.pre_resolve_relevance or hit.relevance
    try:
        res = fut.result(timeout=0)
    except (FutureTimeoutError, TimeoutError):
        hit.resolve_status = "timeout"
        hit.resolve_error_code = "timeout"
        hit.resolve_error_message = "Timed out while resolving metadata."
        return
    except UrlGuardError as exc:
        hit.resolve_status = "timeout" if exc.code == "timeout" else "failed"
        hit.resolve_error_code = exc.code
        hit.resolve_error_message = exc.message
        return
    except Exception as exc:
        hit.resolve_status = "failed"
        hit.resolve_error_code = "upstream_error"
        hit.resolve_error_message = f"Resolve failed ({type(exc).__name__}): {_safe_reason(exc)}"
        return

    if isinstance(res, ResolveResult):
        hit.resolved = res
        if res.ok:
            hit.resolve_status = "ok"
            hit.media_type = _resolved_media_type(res)
            hit.media_verified = True
            rel, reason = _assess_post_resolve_relevance(hit, res, original_query)
            hit.post_resolve_relevance = rel
            hit.relevance = rel
            hit.relevance_reason = reason
        else:
            err_code: ErrorCode = res.error.code if res.error else "upstream_error"
            hit.resolve_status = "timeout" if err_code == "timeout" else "failed"
            hit.resolve_error_code = err_code
            hit.resolve_error_message = res.error.message if res.error else "Resolve failed."
    else:
        hit.resolve_status = "failed"
        hit.resolve_error_code = "upstream_error"
        hit.resolve_error_message = "Resolve returned an unexpected payload."


def _enrich_hits(
    hits: list[SearchHit],
    platform: SearchPlatform,
    settings: Settings,
    *,
    original_query: str,
    http_client: httpx.Client | None,
    resolver: Resolver | None,
    resolve_fn: Callable[[str], ResolveResult] | None,
) -> dict[str, int]:
    """Resolve search hits concurrently, preserving every hit completed before the deadline."""
    total = len(hits)
    workers = max(1, min(3, total))
    sem = BoundedSemaphore(workers)
    cancelled = Event()
    futures: list[tuple[SearchHit, Future]] = []

    def run_one(hit: SearchHit, fut: Future) -> None:
        tok = cancel_event.set(cancelled)
        acquired = False
        try:
            rem = remaining()
            acquired = sem.acquire(timeout=max(0.0, rem))
            if not acquired or cancelled.is_set():
                if not fut.done():
                    fut.set_exception(TimeoutError("Resolve stage time budget expired."))
                return
            per_cap = min(settings.resolve_timeout_sec, remaining())
            with budget(per_cap):
                if resolve_fn is not None:
                    res = resolve_fn(hit.canonical_url)
                elif platform == "douyin":
                    res = resolve_douyin(hit.canonical_url, settings=settings, http_client=http_client, resolver=resolver)
                elif platform == "youtube":
                    from ..adapters.youtube import resolve_youtube

                    res = resolve_youtube(hit.canonical_url, settings=settings)
                elif platform == "instagram":
                    from ..adapters.instagram import resolve_instagram

                    res = resolve_instagram(hit.canonical_url, settings=settings, http_client=http_client, resolver=resolver)
                else:
                    res = resolve_x(hit.canonical_url, settings=settings)
            if not fut.done():
                fut.set_result(res)
        except BaseException as exc:
            if not fut.done():
                fut.set_exception(exc)
        finally:
            if acquired:
                sem.release()
            cancel_event.reset(tok)

    for hit in hits:
        hit.pre_resolve_relevance = hit.pre_resolve_relevance or hit.relevance
        try:
            remaining()
        except (TimeoutError, UrlGuardError):
            hit.resolve_status = "timeout"
            hit.resolve_error_code = "timeout"
            hit.resolve_error_message = "Time budget expired before resolving this hit."
            continue
        fut: Future = Future()
        ctx = copy_context()
        Thread(target=ctx.run, args=(run_one, hit, fut), daemon=True, name="sr-search-resolve").start()
        futures.append((hit, fut))

    if futures:
        try:
            rem = remaining()
        except (TimeoutError, UrlGuardError):
            rem = 0.0
        fut_to_hit = {fut: hit for hit, fut in futures}
        done, pending = wait(list(fut_to_hit.keys()), timeout=max(0.0, rem))
        if pending:
            cancelled.set()
        for fut in done:
            _apply_future_result(fut_to_hit[fut], fut, original_query)
        for fut in pending:
            hit = fut_to_hit[fut]
            if fut.done():
                _apply_future_result(hit, fut, original_query)
            else:
                fut.cancel()
                hit.resolve_status = "timeout"
                hit.resolve_error_code = "timeout"
                hit.resolve_error_message = "Timed out while resolving metadata."

    cancelled.set()
    return {
        "requested": total,
        "succeeded": sum(1 for h in hits if h.resolve_status == "ok"),
        "failed": sum(1 for h in hits if h.resolve_status == "failed"),
        "timed_out": sum(1 for h in hits if h.resolve_status == "timeout"),
        "skipped": sum(1 for h in hits if h.resolve_status == "skipped"),
    }


def _finalize_providers(result: SearchResult, discovery_provider: str | None, succeeded_providers: list[str]) -> None:
    """Derive providers_used and provider_used from the actual returned hits."""
    result.discovery_provider = discovery_provider
    used = list(dict.fromkeys(_base_provider(h.source) for h in result.hits if h.source))
    result.providers_used = used
    if used:
        result.provider_used = used[0]
    else:
        result.provider_used = discovery_provider or (succeeded_providers[0] if succeeded_providers else None)


@timed
def search_social(
    platform: SearchPlatform,
    query: str,
    *,
    limit: int = 10,
    resolve: bool = False,
    provider: SearchProvider = "auto",
    expand_sug: bool = False,
    media_type: SearchMediaType = "any",
    settings: Settings | None = None,
    http_client: httpx.Client | None = None,
    resolver: Resolver | None = None,
    provider_fn: Callable[[str, str, int], list[RawHit]] | None = None,
    sug_fn: Callable[[str], tuple[list[str], str | None]] | None = None,
    resolve_fn: Callable[[str], ResolveResult] | None = None,
) -> SearchResult:
    cleaned_query = query.strip()
    result = SearchResult(
        ok=False,
        status="invalid_input",
        platform=platform,
        query=cleaned_query,
        original_query=cleaned_query or None,
        media_type_filter=media_type,
    )
    if platform not in ("douyin", "x", "youtube", "instagram"):
        result.error = ErrorInfo(
            code="invalid_input",
            message="Search platform must be one of 'douyin', 'x', 'youtube', or 'instagram'.",
        )
        return result
    if provider == "youtube" and platform != "youtube":
        result.error = ErrorInfo(
            code="invalid_input",
            message="Provider 'youtube' is only supported for platform='youtube'.",
        )
        return result
    if not result.query:
        result.error = ErrorInfo(code="invalid_input", message="Provide a non-empty search query.")
        return result
    if type(limit) is not int or not 1 <= limit <= 25:
        result.error = ErrorInfo(code="invalid_input", message="limit must be an integer from 1 to 25.")
        return result
    if media_type not in ("any", "video", "image", "text"):
        result.error = ErrorInfo(code="invalid_input", message="media_type must be one of any, video, image, text.")
        return result

    settings = settings or Settings.from_env()
    is_live = http_client is None and provider_fn is None
    pure_search_ms = 0

    if resolve and media_type != "any":
        candidate_cap = min(25, max(limit * 3, limit + 4))
    elif resolve:
        candidate_cap = min(25, limit + 2)
    else:
        candidate_cap = limit

    # Optional Layer 3: query expansion via unauthenticated Douyin suggest (2-3s, soft-fail).
    if expand_sug:
        if platform == "douyin":
            t_sug = perf_counter()
            sugs, warn = (sug_fn(result.query) if sug_fn else fetch_douyin_sug(
                result.query, settings, client=http_client, resolver=resolver
            ))
            pure_search_ms += round((perf_counter() - t_sug) * 1000)
            result.expanded_queries = sugs
            if warn:
                result.warnings.append(warn)
        else:
            result.warnings.append(
                f"Query suggest expansion (--expand-sug) is currently Douyin-only; skipped for {platform}."
            )

    def call_provider(name: str, q_str: str) -> list[RawHit]:
        nonlocal pure_search_ms
        t_q = perf_counter()
        try:
            if provider_fn is not None:
                return provider_fn(name, q_str, candidate_cap)
            if name == "youtube":
                return search_youtube_public(q_str, candidate_cap, settings, client=http_client, resolver=resolver)
            if name == "sidecar":
                return search_sidecar(platform, q_str, candidate_cap, settings, client=http_client, resolver=resolver)
            if name == "searxng":
                return search_searxng(q_str, candidate_cap, settings, client=http_client, resolver=resolver)
            if name == "api":
                return search_api(q_str, candidate_cap, settings, client=http_client, resolver=resolver)
            if name == "ddg":
                return search_ddg_html(q_str, candidate_cap, settings, client=http_client, resolver=resolver)
            if name == "bing":
                return search_bing_public(q_str, candidate_cap, settings, client=http_client, resolver=resolver)
            raise UrlGuardError("invalid_input", f"Unknown search provider: {name}")
        finally:
            pure_search_ms += round((perf_counter() - t_q) * 1000)

    chain = _provider_chain(provider, platform, settings)
    queries = _build_queries(platform, result.query, media_type=media_type)
    result.applied_queries.append(result.query)
    hits: list[SearchHit] = []
    seen_keys: set[str] = set()
    last_error: ErrorInfo | None = None
    attempts: list[ProviderAttempt] = []
    total_filtered_irrelevant = 0
    total_filtered_media = 0
    discovery_provider: str | None = None

    # Separate verified hits from unverified fallbacks so failed/unverified items never consume verified video quota.
    verified_hits: list[SearchHit] = []
    unverified_fallback_hits: list[SearchHit] = []
    agg_summary = {"requested": 0, "succeeded": 0, "failed": 0, "timed_out": 0, "skipped": 0}
    dropped_post_resolve_media = 0
    dropped_post_resolve_irrelevant = 0
    resolve_total_ms = 0
    budget_exhausted = False

    def collect(
        raw_hits: list[RawHit],
        prov_name: str,
        attempt: ProviderAttempt,
        *,
        applied_q: str,
        target_list: list[SearchHit],
        cap: int,
    ) -> int:
        nonlocal total_filtered_irrelevant, total_filtered_media, discovery_provider
        attempt.raw_hits += len(raw_hits)
        added = 0
        for raw in raw_hits:
            norm, reject_reason = _normalize_hit_with_reason(raw, platform)
            if norm is None:
                if reject_reason == "invalid_url":
                    attempt.filtered_invalid_url += 1
                elif reject_reason == "wrong_platform":
                    attempt.filtered_wrong_platform += 1
                else:
                    attempt.filtered_unsupported_path += 1
                continue
            attempt.normalized_hits += 1
            if len(target_list) >= cap:
                continue
            norm.applied_query = applied_q
            rel, reason = _assess_relevance(norm, result.query, applied_q)
            if prov_name == "sidecar" and rel == "low":
                norm.relevance = "low"
                norm.relevance_reason = "sidecar_native_match"
            elif prov_name == "youtube" and rel == "low":
                norm.relevance = "low"
                norm.relevance_reason = "youtube_native_match"
            else:
                norm.relevance = rel
                norm.relevance_reason = reason
                if prov_name in _WEB_PROVIDERS and rel == "low":
                    attempt.filtered_irrelevant += 1
                    total_filtered_irrelevant += 1
                    continue
            norm.pre_resolve_relevance = norm.relevance
            if not _matches_media_filter(norm, media_type, post_resolve=False):
                attempt.filtered_media_type += 1
                total_filtered_media += 1
                continue
            dedup_key = norm.video_id or norm.canonical_url
            if dedup_key in seen_keys:
                attempt.filtered_duplicate += 1
                continue
            seen_keys.add(dedup_key)
            target_list.append(norm)
            attempt.accepted_hits += 1
            added += 1
            if discovery_provider is None:
                discovery_provider = prov_name
        return added

    def resolve_and_backfill(batch_pool: list[SearchHit], prov_name: str) -> None:
        nonlocal dropped_post_resolve_media, dropped_post_resolve_irrelevant, resolve_total_ms, budget_exhausted
        if not batch_pool:
            return
        batch_pool.sort(key=lambda h: _sort_key_for_hit(h, media_type))
        idx = 0
        while idx < len(batch_pool) and len(verified_hits) < limit:
            try:
                remaining()
            except (TimeoutError, UrlGuardError):
                budget_exhausted = True
                # Preserve already-discovered candidates as skipped/unverified fallbacks rather than dropping them.
                for leftover in batch_pool[idx:]:
                    leftover.resolve_status = "skipped"
                    leftover.resolve_error_code = "timeout"
                    leftover.resolve_error_message = "Time budget expired before metadata resolve could start."
                    agg_summary["skipped"] += 1
                    unverified_fallback_hits.append(leftover)
                break
            needed = limit - len(verified_hits)
            step = max(1, min(3, needed))
            chunk = batch_pool[idx : idx + step]
            idx += step
            t0 = perf_counter()
            progress(f"resolve {len(chunk)} search hits start")
            summary = _enrich_hits(
                chunk, platform, settings,
                original_query=result.query,
                http_client=http_client, resolver=resolver, resolve_fn=resolve_fn,
            )
            resolve_total_ms += round((perf_counter() - t0) * 1000)
            for k in agg_summary:
                agg_summary[k] += summary[k]
            for h in chunk:
                if h.resolve_status == "ok":
                    attempt.resolved_hits += 1
                else:
                    code = h.resolve_error_code or h.resolve_status or "unknown"
                    attempt.resolve_errors[code] = attempt.resolve_errors.get(code, 0) + 1
                if prov_name in _WEB_PROVIDERS and h.resolve_status == "ok" and h.relevance == "low":
                    dropped_post_resolve_irrelevant += 1
                    continue
                if media_type != "any":
                    if not _matches_media_filter(h, media_type, post_resolve=True):
                        dropped_post_resolve_media += 1
                        continue
                    if h.media_verified and h.media_type == media_type:
                        verified_hits.append(h)
                    else:
                        unverified_fallback_hits.append(h)
                else:
                    if h.resolve_status == "ok":
                        verified_hits.append(h)
                    else:
                        unverified_fallback_hits.append(h)

    for prov in chain:
        try:
            remaining()
        except (TimeoutError, UrlGuardError):
            budget_exhausted = True
            if hits or verified_hits or unverified_fallback_hits:
                result.warnings.append("Search time budget expired; returning partial hits collected so far.")
                break
            result.timings_ms["search_ms"] = pure_search_ms
            result.provider_attempts = attempts
            result.status = "timeout"
            result.error = ErrorInfo(code="timeout", stage="search", message="Search stage exceeded its time budget.")
            return result

        if prov == "ddg" and provider == "auto" and is_live and _ddg_in_cooldown():
            skip_msg = "Skipped DuckDuckGo HTML during rate-limit cooldown."
            attempt = ProviderAttempt(provider="ddg", ok=False, error_code="rate_limited", error_message=skip_msg)
            attempts.append(attempt)
            _record_provider_status("ddg", attempt)
            last_error = ErrorInfo(code="rate_limited", message=skip_msg, stage="search")
            result.warnings.append(skip_msg)
            continue

        before_search = pure_search_ms
        before_verified = len(verified_hits)
        attempt = ProviderAttempt(provider=prov)
        prov_queries = [result.query] if prov in ("sidecar", "youtube") else queries
        prov_failed = False
        prov_added = 0
        prov_candidates: list[SearchHit] = []
        target_buf = prov_candidates if resolve else hits
        target_cap = candidate_cap if resolve else limit

        if prov == "bing" and platform == "x" and provider_fn is None:
            news_q = _bing_news_x_query(result.query)
            if not budget_exhausted and len(verified_hits) < limit and len(target_buf) < target_cap:
                try:
                    remaining()
                except (TimeoutError, UrlGuardError):
                    budget_exhausted = True
                else:
                    attempt.queries_run += 1
                    t_news = perf_counter()
                    try:
                        news_hits = search_bing_news_rss(
                            news_q, candidate_cap, settings, client=http_client, resolver=resolver
                        )
                    except TimeoutError:
                        pure_search_ms += round((perf_counter() - t_news) * 1000)
                        attempt.ok = False
                        attempt.error_code = "timeout"
                        attempt.error_message = "Provider 'bing' timed out."
                        last_error = ErrorInfo(code="timeout", stage="search", message=attempt.error_message)
                        if provider == "auto":
                            result.warnings.append(attempt.error_message)
                        prov_failed = True
                    except UrlGuardError as exc:
                        pure_search_ms += round((perf_counter() - t_news) * 1000)
                        if (
                            exc.code in {"ssrf_blocked", "timeout", "dns_error", "tls_error"}
                            or "disallowed xml" in exc.message.lower()
                        ):
                            attempt.ok = False
                            attempt.error_code = exc.code
                            attempt.error_message = exc.message
                            last_error = ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint, stage="search")
                            if provider == "auto":
                                result.warnings.append(f"Provider 'bing' failed ({exc.code}): {exc.message}")
                            prov_failed = True
                    else:
                        pure_search_ms += round((perf_counter() - t_news) * 1000)
                        attempt.queries_succeeded += 1
                        prov_added += collect(
                            news_hits, prov, attempt, applied_q=result.query, target_list=target_buf, cap=target_cap
                        )
                        if resolve and len(prov_candidates) >= limit - len(verified_hits):
                            resolve_and_backfill(prov_candidates, prov)
                            target_cap -= len(prov_candidates)
                            prov_candidates.clear()

        plan = [(q, result.query) for q in prov_queries]
        if expand_sug and result.expanded_queries and prov not in ("sidecar", "youtube"):
            for sq in _select_expansions(result.query, result.expanded_queries, max_count=2):
                plan.append((_build_queries(platform, sq, media_type=media_type)[0], sq))

        for q_str, applied_q in plan:
            if prov_failed or budget_exhausted or len(verified_hits) >= limit or len(target_buf) >= target_cap:
                break
            if applied_q not in result.applied_queries:
                result.applied_queries.append(applied_q)
            try:
                remaining()
            except (TimeoutError, UrlGuardError):
                budget_exhausted = True
                break
            attempt.queries_run += 1
            try:
                raw_hits = call_provider(prov, q_str)
            except TimeoutError:
                attempt.ok = False
                attempt.error_code = "timeout"
                attempt.error_message = f"Provider '{prov}' timed out."
                last_error = ErrorInfo(code="timeout", stage="search", message=attempt.error_message)
                if provider == "auto":
                    result.warnings.append(attempt.error_message)
                prov_failed = True
                break
            except UrlGuardError as exc:
                if prov == "ddg" and exc.code == "rate_limited" and is_live:
                    _trip_ddg_cooldown()
                if (
                    prov == "bing"
                    and prov_added > 0
                    and exc.code not in {"ssrf_blocked", "timeout"}
                    and "disallowed xml" not in exc.message.lower()
                ):
                    break
                attempt.ok = False
                attempt.error_code = exc.code
                attempt.error_message = exc.message
                last_error = ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint, stage="search")
                if prov == "sidecar" and provider == "auto":
                    result.warnings.append(f"Sidecar search failed ({exc.code}); fell back to Layer 1 search engines.")
                elif provider == "auto":
                    result.warnings.append(f"Provider '{prov}' failed ({exc.code}): {exc.message}")
                prov_failed = True
                break
            attempt.queries_succeeded += 1
            prov_added += collect(raw_hits, prov, attempt, applied_q=applied_q, target_list=target_buf, cap=target_cap)
            # Verify before issuing another query. Keep the original per-provider cap.
            if resolve and len(prov_candidates) >= limit - len(verified_hits):
                resolve_and_backfill(prov_candidates, prov)
                target_cap -= len(prov_candidates)
                prov_candidates.clear()

        if resolve and prov_candidates:
            resolve_and_backfill(prov_candidates, prov)
        attempt.duration_ms = pure_search_ms - before_search
        attempt.verified_hits = len(verified_hits) - before_verified
        attempts.append(attempt)
        _record_provider_status(prov, attempt)

        if attempt.ok and attempt.raw_hits > 0 and attempt.normalized_hits == 0:
            result.warnings.append(
                f"Provider '{prov}' returned {attempt.raw_hits} raw result(s) but 0 passed {platform} URL normalization "
                f"(wrong_platform={attempt.filtered_wrong_platform}, unsupported_path={attempt.filtered_unsupported_path}, "
                f"invalid_url={attempt.filtered_invalid_url})."
            )

        if resolve:
            if len(verified_hits) >= limit:
                break
        elif not resolve and not prov_failed and prov_added > 0:
            has_usable = any(h.relevance != "low" for h in hits)
            if has_usable or prov in ("sidecar", "youtube"):
                break
        if budget_exhausted:
            break

    result.provider_attempts = attempts
    result.timings_ms["search_ms"] = pure_search_ms

    combined_hits = (verified_hits + unverified_fallback_hits) if resolve else hits

    if total_filtered_irrelevant > 0:
        high_irrelevant = any(
            a.provider == "bing" and a.filtered_irrelevant >= 3 and a.accepted_hits == 0
            for a in attempts
        )
        if not combined_hits or high_irrelevant:
            result.warnings.append(
                f"Filtered {total_filtered_irrelevant} low_relevance result(s) that did not match the query. "
                f"Configure SOCIAL_READER_SEARXNG_URL or SOCIAL_READER_SEARCH_API_KEY for reliable cloud search."
            )
        else:
            result.warnings.append(
                f"Filtered {total_filtered_irrelevant} low_relevance result(s) that did not match the query."
            )

    succeeded_providers = [a.provider for a in attempts if a.ok]
    failed_providers = [a.provider for a in attempts if not a.ok]
    if succeeded_providers and not combined_hits and all(
        a.normalized_hits == 0 and a.filtered_wrong_platform > 0 for a in attempts if a.ok
    ):
        result.ok = True
        result.error = None
        result.status = "no_upstream_coverage"
        result.partial_success = bool(failed_providers or budget_exhausted)
        result.warnings.append(
            f"Upstream public search indexes returned zero links on {platform}. Configure "
            "SOCIAL_READER_SEARXNG_URL, SOCIAL_READER_SEARCH_API_KEY or a search sidecar."
        )
        _finalize_providers(result, discovery_provider, succeeded_providers)
        return result

    if resolve:
        if agg_summary["requested"] > 0 or agg_summary["skipped"] > 0:
            result.timings_ms["resolve_hits_ms"] = resolve_total_ms
            progress(f"resolve hits done {resolve_total_ms}ms")
        if dropped_post_resolve_irrelevant:
            result.warnings.append(
                f"Filtered {dropped_post_resolve_irrelevant} resolved hit(s) whose verified content did not match the query (low_relevance)."
            )
        if dropped_post_resolve_media:
            result.warnings.append(
                f"Filtered {dropped_post_resolve_media} resolved hit(s) whose media_type was not '{media_type}'."
            )

        if not combined_hits:
            if agg_summary["requested"] > 0 or agg_summary["skipped"] > 0:
                result.resolve_summary = {**agg_summary, "limit_returned": 0}
            if not succeeded_providers:
                result.ok = False
                result.error = last_error or ErrorInfo(code="upstream_error", stage="search", message="All search providers failed.")
                result.status = "timeout" if result.error.code == "timeout" else "provider_blocked"
                _finalize_providers(result, discovery_provider, succeeded_providers)
                return result
            result.ok = True
            result.error = None
            result.status = "no_results"
            result.partial_success = bool(failed_providers or agg_summary["timed_out"] or agg_summary["failed"] or budget_exhausted)
            _finalize_providers(result, discovery_provider, succeeded_providers)
            if agg_summary["timed_out"] or agg_summary["failed"]:
                result.warnings.append(
                    f"Resolved {agg_summary['succeeded']} of {agg_summary['requested']} search hits "
                    f"({agg_summary['failed']} failed, {agg_summary['timed_out']} timed out)."
                )
            elif not (dropped_post_resolve_media or dropped_post_resolve_irrelevant):
                result.warnings.append(
                    f"No matching results from {', '.join(succeeded_providers)}; empty results do not prove no content exists on {platform}."
                )
            return result

        verified_hits.sort(key=lambda h: _sort_key_for_hit(h, media_type))
        unverified_fallback_hits.sort(key=lambda h: _sort_key_for_hit(h, media_type))
        result.hits = (verified_hits + unverified_fallback_hits)[:limit]
        if agg_summary["requested"] > 0 or agg_summary["skipped"] > 0:
            result.resolve_summary = {**agg_summary, "limit_returned": len(result.hits)}
        result.ok = True
        result.partial_success = bool(
            failed_providers or agg_summary["timed_out"] or agg_summary["failed"] or agg_summary["skipped"] or budget_exhausted
        )
        result.status = "partial_success" if result.partial_success else "ok"
        _finalize_providers(result, discovery_provider, succeeded_providers)
        if agg_summary["timed_out"] or agg_summary["failed"] or agg_summary["skipped"]:
            result.warnings.append(
                f"Resolved {agg_summary['succeeded']} of {agg_summary['requested']} search hits "
                f"({agg_summary['failed']} failed, {agg_summary['timed_out']} timed out, {agg_summary['skipped']} skipped)."
            )
        if media_type != "any":
            unverified = sum(1 for h in result.hits if not h.media_verified)
            if unverified:
                result.warnings.append(
                    f"{unverified} hit(s) could not be stream-verified as '{media_type}' (media_verified=false)."
                )
        return result

    if not hits:
        if not succeeded_providers:
            result.ok = False
            result.error = last_error or ErrorInfo(code="upstream_error", stage="search", message="All search providers failed.")
            result.status = "timeout" if result.error.code == "timeout" else "provider_blocked"
            _finalize_providers(result, discovery_provider, succeeded_providers)
            return result
        result.ok = True
        result.error = None
        result.status = "no_results"
        result.partial_success = bool(failed_providers or budget_exhausted)
        _finalize_providers(result, discovery_provider, succeeded_providers)
        if failed_providers:
            result.warnings.append(
                f"No matching results from {', '.join(succeeded_providers)} (earlier provider(s) failed: {', '.join(failed_providers)}); "
                f"empty search results do not prove no content exists on {platform}."
            )
        else:
            result.warnings.append(
                f"No matching results from {', '.join(succeeded_providers)}; empty results do not prove no content exists on {platform}."
            )
        return result

    hits.sort(key=lambda h: _sort_key_for_hit(h, media_type))
    result.hits = hits[:limit]
    result.ok = True
    result.partial_success = bool(failed_providers or budget_exhausted)
    result.status = "partial_success" if result.partial_success else "ok"
    _finalize_providers(result, discovery_provider, succeeded_providers)
    if media_type != "any" and result.hits:
        unverified = sum(1 for h in result.hits if not h.media_verified)
        if unverified:
            result.warnings.append(
                f"media_type='{media_type}' was inferred from URLs without stream verification ({unverified} unverified); "
                f"pass --resolve to verify actual media streams."
            )
    return result
