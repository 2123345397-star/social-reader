"""Search normalization, relevance evaluation, fallback orchestration, and --resolve pipeline."""
import re
from collections.abc import Callable
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from contextvars import copy_context
from threading import BoundedSemaphore, Event, Lock, Thread
from time import perf_counter
from typing import Any
from urllib.parse import urlsplit

import httpx

from .._deadline import budget, cancel_event, progress, remaining
from .._media_cache import timed
from ..adapters.douyin import POST_ID as DOUYIN_POST_ID
from ..adapters.douyin import _canonical as douyin_canonical
from ..adapters.douyin import _post_parts as douyin_post_parts
from ..adapters.douyin import resolve_douyin
from ..adapters.x import STATUS_PATH as X_STATUS_PATH
from ..adapters.x import resolve_x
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
    search_bing_public,
    search_ddg_html,
    search_searxng,
    search_sidecar,
)

DOUYIN_SEARCH_DOMAINS = ("douyin.com", "v.douyin.com", "iesdouyin.com")
X_SEARCH_DOMAINS = ("x.com", "twitter.com")
_AT_HANDLE_RE = re.compile(r"@([A-Za-z0-9_]{1,30})\b")
_LATIN_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{2,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_X_VIDEO_PATH_RE = re.compile(r"/status(?:es)?/[0-9]+/video/[0-9]+/?$", re.I)
_X_PHOTO_PATH_RE = re.compile(r"/status(?:es)?/[0-9]+/photo/[0-9]+/?$", re.I)
_QUERY_STOPWORDS = frozenset({"the", "and", "for", "with", "from", "site", "status", "http", "https", "www", "com"})
_WEB_PROVIDERS = frozenset({"ddg", "bing", "searxng", "api"})

_status_lock = Lock()
_provider_last_status: dict[str, dict[str, Any]] = {}


def _record_provider_status(provider: str, attempt: ProviderAttempt) -> None:
    with _status_lock:
        _provider_last_status[provider] = {
            "ok": attempt.ok,
            "error_code": attempt.error_code,
            "duration_ms": attempt.duration_ms,
            "accepted_hits": attempt.accepted_hits,
            "filtered_irrelevant": attempt.filtered_irrelevant,
        }


def get_search_provider_statuses() -> dict[str, dict[str, Any]]:
    with _status_lock:
        return {k: dict(v) for k, v in _provider_last_status.items()}


def _extract_query_features(query: str) -> tuple[list[str], list[str], list[str], list[str]]:
    """Extract handles, exact CJK entities, CJK bigrams, and Latin tokens."""
    cleaned = query.strip()
    handles = list(dict.fromkeys(m.casefold() for m in _AT_HANDLE_RE.findall(cleaned)))
    latin: list[str] = []
    seen_latin: set[str] = set()
    for tok in _LATIN_TOKEN_RE.findall(cleaned):
        low = tok.casefold()
        if low not in _QUERY_STOPWORDS and low not in seen_latin:
            seen_latin.add(low)
            latin.append(low)
    cjk_exact: list[str] = []
    cjk_bigrams: list[str] = []
    seen_cjk: set[str] = set()
    seen_bg: set[str] = set()
    for run in _CJK_RUN_RE.findall(cleaned):
        if run not in seen_cjk:
            seen_cjk.add(run)
            cjk_exact.append(run)
        if len(run) > 2:
            for i in range(len(run) - 1):
                bg = run[i : i + 2]
                if bg not in seen_bg:
                    seen_bg.add(bg)
                    cjk_bigrams.append(bg)
    return handles, cjk_exact, cjk_bigrams, latin


def _extract_query_tokens(query: str) -> list[str]:
    """Compatibility helper returning flat matching tokens."""
    handles, cjk_exact, cjk_bigrams, latin = _extract_query_features(query)
    return list(dict.fromkeys([*handles, *latin, *cjk_exact, *cjk_bigrams]))


def _assess_relevance(
    hit: SearchHit,
    original_query: str,
    applied_query: str | None = None,
) -> tuple[str, str]:
    """Unified relevance evaluation across all providers.

    Distinguishes @handles, exact CJK entities, Latin words, CJK bigrams, and
    expanded queries without mechanically requiring every single token to match.
    """
    text_parts = [part for part in (hit.title, hit.snippet) if part and part.strip()]
    url_part = (hit.canonical_url or "").casefold()
    haystack = " ".join([*text_parts, url_part]).casefold()
    handles, cjk_exact, cjk_bigrams, latin = _extract_query_features(original_query)

    for handle in handles:
        if f"/{handle}/" in url_part or f"@{handle}" in haystack or re.search(rf"\b{re.escape(handle)}\b", haystack):
            return "high", "handle_match"

    norm_q = " ".join(original_query.strip().split()).casefold()
    if len(norm_q) >= 2 and norm_q in haystack:
        return "high", "exact_query_match"

    for ent in cjk_exact:
        if ent in haystack:
            return "high", "cjk_entity_match"

    for tok in latin:
        if re.search(rf"(?<![a-z0-9_]){re.escape(tok)}(?![a-z0-9_])", haystack) or (len(tok) >= 4 and tok in haystack):
            return "high", "latin_token_match"

    for bg in cjk_bigrams:
        if bg in haystack:
            return "medium", "cjk_partial_match"

    if applied_query and applied_query.casefold() != original_query.casefold():
        exp_handles, exp_cjk, exp_bg, exp_latin = _extract_query_features(applied_query)
        for tok in (*exp_handles, *exp_cjk, *exp_bg, *exp_latin):
            if tok in haystack:
                return "medium", "expanded_query_match"

    if not text_parts:
        return "unverified", "no_text_metadata"
    if not (handles or cjk_exact or cjk_bigrams or latin):
        return "unverified", "no_matchable_query_tokens"
    return "low", "no_query_overlap"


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
    return "unverified"


def _resolved_media_type(res: ResolveResult) -> str:
    if any(m.type == "video" for m in res.media_urls):
        return "video"
    if any(m.type == "image" for m in res.media_urls):
        return "image"
    return "text"


def normalize_hit(raw: RawHit, platform: SearchPlatform) -> SearchHit | None:
    """Validate allowlisted platform URL, strip tracking params, and extract canonical URL + ID."""
    url = (raw.url or "").strip()
    if not url:
        return None
    allowed = DOUYIN_SEARCH_DOMAINS if platform == "douyin" else X_SEARCH_DOMAINS
    try:
        validate_url(url, resolve_dns=False, domains=allowed)
    except UrlGuardError:
        return None
    parts = urlsplit(url)
    host = (parts.hostname or "").removesuffix(".").lower()
    if platform == "douyin":
        if not any(matches_domain(host, d) for d in DOUYIN_SEARCH_DOMAINS):
            return None
        if host == "v.douyin.com":
            clean_path = parts.path.rstrip("/")
            if not clean_path or clean_path == "/":
                return None
            canonical = f"https://v.douyin.com{clean_path}/"
            return SearchHit(
                url=url, canonical_url=canonical, video_id=None,
                title=raw.title, snippet=raw.snippet, source=raw.source,
                media_type="unverified", media_verified=False,
            )
        post = douyin_post_parts(url)
        if post is None:
            return None
        kind, video_id = post
        if not DOUYIN_POST_ID.fullmatch(video_id):
            return None
        return SearchHit(
            url=url, canonical_url=douyin_canonical(kind, video_id), video_id=video_id,
            title=raw.title, snippet=raw.snippet, source=raw.source,
            media_type=_infer_url_media_type(url, "douyin", kind), media_verified=False,
        )

    if platform == "x":
        if not any(matches_domain(host, d) for d in X_SEARCH_DOMAINS):
            return None
        match = X_STATUS_PATH.fullmatch(parts.path)
        if match is None:
            return None
        handle, tweet_id = match.group("handle", "id")
        handle = handle if handle and handle.lower() != "i" else None
        canonical = f"https://x.com/{handle or 'i'}/status/{tweet_id}"
        return SearchHit(
            url=url, canonical_url=canonical, video_id=tweet_id,
            title=raw.title, snippet=raw.snippet, source=raw.source,
            media_type=_infer_url_media_type(url, "x"), media_verified=False,
        )
    return None


def _build_queries(platform: SearchPlatform, query: str, media_type: SearchMediaType = "any") -> list[str]:
    q = query.strip()
    if platform == "douyin":
        qs = [
            f"site:douyin.com/video {q}",
            f"site:v.douyin.com {q}",
        ]
        if media_type != "video":
            qs.append(f"site:douyin.com/note {q}")
        return qs
    # X/Twitter: support @handle shorthand cleanly alongside general keyword queries.
    m = _AT_HANDLE_RE.match(q)
    if m and q.startswith("@"):
        handle = m.group(1)
        rest = q[m.end():].strip()
        primary = f"site:x.com/{handle}/status {rest}".strip() if rest else f"site:x.com/{handle}/status"
        return [primary, f'(site:x.com OR site:twitter.com) "/status/" {q}']
    return [
        f'(site:x.com OR site:twitter.com) "/status/" {q}',
        f"site:x.com {q} status",
    ]


def _provider_chain(provider: SearchProvider, platform: SearchPlatform, settings: Settings) -> list[str]:
    if provider != "auto":
        return [provider]
    chain: list[str] = []
    if platform == "douyin" and settings.douyin_api_base_url:
        chain.append("sidecar")
    elif platform == "x" and settings.x_search_api_url:
        chain.append("sidecar")
    if settings.searxng_url:
        chain.append("searxng")
    if settings.search_api_key:
        chain.append("api")
    chain.extend(["ddg", "bing"])
    return chain


def _select_expansions(original_query: str, suggestions: list[str], *, max_count: int = 2) -> list[str]:
    orig_low = original_query.strip().casefold()
    orig_tokens = set(_extract_query_tokens(original_query))
    candidates = [s.strip() for s in suggestions if isinstance(s, str) and s.strip() and s.strip().casefold() != orig_low]
    deduped = list(dict.fromkeys(candidates))
    if not orig_tokens:
        return deduped[:max_count]
    ranked = sorted(
        deduped,
        key=lambda sq: (
            0 if (orig_low in sq.casefold() or bool(orig_tokens & set(_extract_query_tokens(sq)))) else 1,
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
        # Keep unverified hits when resolve failed/timed out only if URL did not prove a conflicting type.
        return hit.media_type in (media_type, "unverified")
    # Pre-resolve: drop URLs whose path already proves a conflicting media type (e.g. /note/ or /photo/ for video).
    return hit.media_type in (media_type, "unverified")


def _sort_key_for_hit(hit: SearchHit, media_type: SearchMediaType) -> tuple[int, int]:
    rel_rank = {"high": 0, "medium": 1, "unverified": 2, "low": 3}.get(hit.relevance, 3)
    if media_type == "any":
        return (rel_rank, 0)
    if hit.media_verified and hit.media_type == media_type:
        media_rank = 0
    elif hit.media_type == media_type:
        media_rank = 1
    else:
        media_rank = 2
    return (media_rank, rel_rank)


def _enrich_hits(
    hits: list[SearchHit],
    platform: SearchPlatform,
    settings: Settings,
    *,
    http_client: httpx.Client | None,
    resolver: Resolver | None,
    resolve_fn: Callable[[str], ResolveResult] | None,
) -> dict[str, int]:
    """Resolve search hits concurrently with cooperative cancellation and daemon threads.

    Never leaves non-daemon ThreadPoolExecutor workers blocking CLI exit on timeout.
    """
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

    for hit, fut in futures:
        try:
            rem = remaining()
            res = fut.result(timeout=max(0.001, rem))
        except (FutureTimeoutError, TimeoutError):
            cancelled.set()
            hit.resolve_status = "timeout"
            hit.resolve_error_code = "timeout"
            hit.resolve_error_message = "Timed out while resolving metadata."
            continue
        except UrlGuardError as exc:
            hit.resolve_status = "timeout" if exc.code == "timeout" else "failed"
            hit.resolve_error_code = exc.code
            hit.resolve_error_message = exc.message
            continue
        except Exception as exc:
            hit.resolve_status = "failed"
            hit.resolve_error_code = "upstream_error"
            hit.resolve_error_message = f"Resolve failed ({type(exc).__name__}): {_safe_reason(exc)}"
            continue

        if isinstance(res, ResolveResult):
            hit.resolved = res
            if res.ok:
                hit.resolve_status = "ok"
                hit.media_type = _resolved_media_type(res)
                hit.media_verified = True
            else:
                err_code: ErrorCode = res.error.code if res.error else "upstream_error"
                hit.resolve_status = "timeout" if err_code == "timeout" else "failed"
                hit.resolve_error_code = err_code
                hit.resolve_error_message = res.error.message if res.error else "Resolve failed."
        else:
            hit.resolve_status = "failed"
            hit.resolve_error_code = "upstream_error"
            hit.resolve_error_message = "Resolve returned an unexpected payload."

    cancelled.set()
    return {
        "requested": total,
        "succeeded": sum(1 for h in hits if h.resolve_status == "ok"),
        "failed": sum(1 for h in hits if h.resolve_status == "failed"),
        "timed_out": sum(1 for h in hits if h.resolve_status == "timeout"),
        "skipped": sum(1 for h in hits if h.resolve_status == "skipped"),
    }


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
    if platform not in ("douyin", "x"):
        result.error = ErrorInfo(code="invalid_input", message="Search platform must be 'douyin' or 'x'.")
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
    search_started = perf_counter()

    # Optional Layer 3: query expansion via unauthenticated Douyin suggest (2-3s, soft-fail).
    if expand_sug:
        if platform == "douyin":
            sugs, warn = (sug_fn(result.query) if sug_fn else fetch_douyin_sug(
                result.query, settings, client=http_client, resolver=resolver
            ))
            result.expanded_queries = sugs
            if warn:
                result.warnings.append(warn)
        else:
            result.warnings.append("Query suggest expansion (--expand-sug) is currently Douyin-only; skipped for X.")

    def call_provider(name: str, q_str: str) -> list[RawHit]:
        if provider_fn is not None:
            return provider_fn(name, q_str, limit)
        if name == "sidecar":
            return search_sidecar(platform, q_str, limit, settings, client=http_client, resolver=resolver)
        if name == "searxng":
            return search_searxng(q_str, limit, settings, client=http_client, resolver=resolver)
        if name == "api":
            return search_api(q_str, limit, settings, client=http_client, resolver=resolver)
        if name == "ddg":
            return search_ddg_html(q_str, limit, settings, client=http_client, resolver=resolver)
        if name == "bing":
            return search_bing_public(q_str, limit, settings, client=http_client, resolver=resolver)
        raise UrlGuardError("invalid_input", f"Unknown search provider: {name}")

    chain = _provider_chain(provider, platform, settings)
    queries = _build_queries(platform, result.query, media_type=media_type)
    result.applied_queries.append(result.query)
    hits: list[SearchHit] = []
    seen_keys: set[str] = set()
    last_error: ErrorInfo | None = None
    attempts: list[ProviderAttempt] = []
    total_filtered_irrelevant = 0
    total_filtered_media = 0

    def collect(raw_hits: list[RawHit], prov_name: str, attempt: ProviderAttempt, *, applied_q: str) -> int:
        nonlocal total_filtered_irrelevant, total_filtered_media
        attempt.raw_hits += len(raw_hits)
        added = 0
        for raw in raw_hits:
            norm = normalize_hit(raw, platform)
            if norm is None:
                continue
            attempt.normalized_hits += 1
            norm.applied_query = applied_q
            rel, reason = _assess_relevance(norm, result.query, applied_q)
            if prov_name == "sidecar" and rel == "low":
                norm.relevance = "low"
                norm.relevance_reason = "sidecar_native_match"
            else:
                norm.relevance = rel
                norm.relevance_reason = reason
                if prov_name in _WEB_PROVIDERS and rel == "low":
                    attempt.filtered_irrelevant += 1
                    total_filtered_irrelevant += 1
                    continue
            if not _matches_media_filter(norm, media_type, post_resolve=False):
                attempt.filtered_media_type += 1
                total_filtered_media += 1
                continue
            dedup_key = norm.video_id or norm.canonical_url
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            hits.append(norm)
            attempt.accepted_hits += 1
            added += 1
            if len(hits) >= limit:
                break
        return added

    for prov in chain:
        try:
            remaining()
        except (TimeoutError, UrlGuardError):
            if hits:
                result.warnings.append("Search time budget expired; returning partial hits collected so far.")
                break
            result.timings_ms["search_ms"] = round((perf_counter() - search_started) * 1000)
            result.provider_attempts = attempts
            result.status = "timeout"
            result.error = ErrorInfo(code="timeout", stage="search", message="Search stage exceeded its time budget.")
            return result

        prov_started = perf_counter()
        attempt = ProviderAttempt(provider=prov)
        prov_queries = [result.query] if prov == "sidecar" else queries
        prov_failed = False
        prov_added = 0

        for idx, q_str in enumerate(prov_queries):
            if len(hits) >= limit:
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
            if raw_hits:
                added = collect(raw_hits, prov, attempt, applied_q=result.query)
                prov_added += added
                if added > 0:
                    result.provider_used = result.provider_used or prov
            if len(hits) >= limit or (idx == 0 and len(hits) >= max(3, limit // 2)):
                break

        # Query expansion runs even when the original query yielded 0 hits on a working provider.
        if not prov_failed and expand_sug and result.expanded_queries and len(hits) < limit and prov != "sidecar":
            extras = _select_expansions(result.query, result.expanded_queries, max_count=2)
            for sq in extras:
                if len(hits) >= limit:
                    break
                try:
                    remaining()
                except (TimeoutError, UrlGuardError):
                    break
                if sq not in result.applied_queries:
                    result.applied_queries.append(sq)
                extra_q = _build_queries(platform, sq, media_type=media_type)[0]
                attempt.queries_run += 1
                try:
                    extra_raw = call_provider(prov, extra_q)
                except (UrlGuardError, TimeoutError):
                    break
                if extra_raw:
                    added = collect(extra_raw, prov, attempt, applied_q=sq)
                    prov_added += added
                    if added > 0:
                        result.provider_used = result.provider_used or prov

        attempt.duration_ms = round((perf_counter() - prov_started) * 1000)
        attempts.append(attempt)
        _record_provider_status(prov, attempt)

        # Stop falling back once a provider has produced relevant (non-low) hits.
        if not prov_failed and prov_added > 0:
            has_usable = any(h.relevance != "low" for h in hits)
            if has_usable or prov == "sidecar":
                break

    result.provider_attempts = attempts
    result.timings_ms["search_ms"] = round((perf_counter() - search_started) * 1000)

    if total_filtered_irrelevant > 0:
        if not hits:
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

    if not hits:
        if not succeeded_providers:
            result.ok = False
            result.error = last_error or ErrorInfo(code="upstream_error", stage="search", message="All search providers failed.")
            result.status = "timeout" if result.error.code == "timeout" else "provider_blocked"
            return result
        # At least one provider succeeded cleanly: never mask clean zero-results with an earlier provider's rate_limited!
        result.ok = True
        result.error = None
        result.status = "no_results"
        result.partial_success = bool(failed_providers)
        result.provider_used = result.provider_used or succeeded_providers[0]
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
    result.partial_success = bool(failed_providers)
    result.status = "partial_success" if result.partial_success else "ok"

    if resolve and result.hits:
        res_started = perf_counter()
        progress(f"resolve {len(result.hits)} search hits start")
        summary = _enrich_hits(
            result.hits, platform, settings,
            http_client=http_client, resolver=resolver, resolve_fn=resolve_fn,
        )
        result.resolve_summary = summary
        if summary["timed_out"] or summary["failed"]:
            result.partial_success = True
            result.status = "partial_success"
            result.warnings.append(
                f"Resolved {summary['succeeded']} of {summary['requested']} search hits "
                f"({summary['failed']} failed, {summary['timed_out']} timed out)."
            )
        if media_type != "any":
            before = len(result.hits)
            result.hits = [h for h in result.hits if _matches_media_filter(h, media_type, post_resolve=True)]
            dropped = before - len(result.hits)
            if dropped:
                result.warnings.append(f"Filtered {dropped} resolved hit(s) whose media_type was not '{media_type}'.")
            result.hits.sort(key=lambda h: _sort_key_for_hit(h, media_type))
            unverified = sum(1 for h in result.hits if not h.media_verified)
            if unverified:
                result.warnings.append(
                    f"{unverified} hit(s) could not be stream-verified as '{media_type}' (media_verified=false)."
                )
            if not result.hits:
                result.status = "no_results"
        result.timings_ms["resolve_hits_ms"] = round((perf_counter() - res_started) * 1000)
        progress(f"resolve hits done {result.timings_ms['resolve_hits_ms']}ms")
    elif media_type != "any" and result.hits:
        unverified = sum(1 for h in result.hits if not h.media_verified)
        if unverified:
            result.warnings.append(
                f"media_type='{media_type}' was inferred from URLs without stream verification ({unverified} unverified); "
                f"pass --resolve to verify actual media streams."
            )

    return result
