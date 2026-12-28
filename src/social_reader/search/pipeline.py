"""Search normalization, deduplication, fallback orchestration, and --resolve pipeline."""
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from time import perf_counter
from urllib.parse import urlsplit

import httpx

from .._deadline import budget, progress, remaining
from .._media_cache import timed
from ..adapters.douyin import POST_ID as DOUYIN_POST_ID
from ..adapters.douyin import _canonical as douyin_canonical
from ..adapters.douyin import _post_parts as douyin_post_parts
from ..adapters.douyin import resolve_douyin
from ..adapters.x import STATUS_PATH as X_STATUS_PATH
from ..adapters.x import resolve_x
from ..config import Settings
from ..schemas import ErrorInfo, ResolveResult, SearchHit, SearchPlatform, SearchProvider, SearchResult
from ..url_guard import DOMAINS, Resolver, UrlGuardError, matches_domain, validate_url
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
_AT_HANDLE_RE = re.compile(r"^@([A-Za-z0-9_]{1,30})\b")
_LATIN_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{2,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_QUERY_STOPWORDS = frozenset({"the", "and", "for", "with", "from", "site", "status", "http", "https", "www", "com"})


def _extract_query_tokens(query: str) -> list[str]:
    """Extract lightweight casefolded matching tokens (handles, Latin words, CJK >=2-char bigrams)."""
    tokens: list[str] = []
    seen: set[str] = set()
    cleaned = query.strip()
    for tok in _LATIN_TOKEN_RE.findall(cleaned):
        low = tok.casefold()
        if low not in _QUERY_STOPWORDS and low not in seen:
            seen.add(low)
            tokens.append(low)
    for run in _CJK_RUN_RE.findall(cleaned):
        if run not in seen:
            seen.add(run)
            tokens.append(run)
        if len(run) > 2:
            for i in range(len(run) - 1):
                bg = run[i : i + 2]
                if bg not in seen:
                    seen.add(bg)
                    tokens.append(bg)
    return tokens


def _is_relevant_hit(hit: SearchHit, tokens: list[str]) -> bool:
    if not tokens:
        return True
    haystack = " ".join(part for part in (hit.title, hit.snippet, hit.canonical_url) if part).casefold()
    return any(tok in haystack for tok in tokens)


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
            return SearchHit(url=url, canonical_url=canonical, video_id=None,
                             title=raw.title, snippet=raw.snippet, source=raw.source)
        post = douyin_post_parts(url)
        if post is None:
            return None
        kind, video_id = post
        if not DOUYIN_POST_ID.fullmatch(video_id):
            return None
        return SearchHit(url=url, canonical_url=douyin_canonical(kind, video_id), video_id=video_id,
                         title=raw.title, snippet=raw.snippet, source=raw.source)

    if platform == "x":
        if not any(matches_domain(host, d) for d in X_SEARCH_DOMAINS):
            return None
        match = X_STATUS_PATH.fullmatch(parts.path)
        if match is None:
            return None
        handle, tweet_id = match.group("handle", "id")
        handle = handle if handle and handle.lower() != "i" else None
        canonical = f"https://x.com/{handle or 'i'}/status/{tweet_id}"
        return SearchHit(url=url, canonical_url=canonical, video_id=tweet_id,
                         title=raw.title, snippet=raw.snippet, source=raw.source)
    return None


def _build_queries(platform: SearchPlatform, query: str) -> list[str]:
    q = query.strip()
    if platform == "douyin":
        return [
            f"site:douyin.com/video {q}",
            f"site:v.douyin.com {q}",
            f"site:douyin.com/note {q}",
        ]
    # X/Twitter: support @handle shorthand cleanly alongside general keyword queries.
    m = _AT_HANDLE_RE.match(q)
    if m:
        handle = m.group(1)
        rest = q[m.end():].strip()
        primary = f'site:x.com/{handle}/status {rest}'.strip() if rest else f"site:x.com/{handle}/status"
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


@timed
def search_social(
    platform: SearchPlatform,
    query: str,
    *,
    limit: int = 10,
    resolve: bool = False,
    provider: SearchProvider = "auto",
    expand_sug: bool = False,
    settings: Settings | None = None,
    http_client: httpx.Client | None = None,
    resolver: Resolver | None = None,
    provider_fn: Callable[[str, str, int], list[RawHit]] | None = None,
    sug_fn: Callable[[str], tuple[list[str], str | None]] | None = None,
    resolve_fn: Callable[[str], ResolveResult] | None = None,
) -> SearchResult:
    result = SearchResult(ok=False, platform=platform, query=query.strip())
    if platform not in ("douyin", "x"):
        result.error = ErrorInfo(code="invalid_input", message="Search platform must be 'douyin' or 'x'.")
        return result
    if not result.query:
        result.error = ErrorInfo(code="invalid_input", message="Provide a non-empty search query.")
        return result
    if type(limit) is not int or not 1 <= limit <= 25:
        result.error = ErrorInfo(code="invalid_input", message="limit must be an integer from 1 to 25.")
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
    queries = _build_queries(platform, result.query)
    query_tokens = _extract_query_tokens(result.query)
    hits: list[SearchHit] = []
    seen_keys: set[str] = set()
    last_error: ErrorInfo | None = None
    bing_dropped_irrelevant = 0

    def collect(raw_hits: list[RawHit], *, check_relevance: bool = False, tokens: list[str] | None = None) -> int:
        nonlocal bing_dropped_irrelevant
        added = 0
        active_tokens = query_tokens if tokens is None else tokens
        for raw in raw_hits:
            norm = normalize_hit(raw, platform)
            if norm is None:
                continue
            if check_relevance and not _is_relevant_hit(norm, active_tokens):
                bing_dropped_irrelevant += 1
                continue
            dedup_key = norm.video_id or norm.canonical_url
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            hits.append(norm)
            added += 1
            if len(hits) >= limit:
                break
        return added

    for prov in chain:
        try:
            remaining()
        except TimeoutError:
            if hits:
                result.warnings.append("Search time budget expired; returning partial hits collected so far.")
                break
            result.timings_ms["search_ms"] = round((perf_counter() - search_started) * 1000)
            result.error = ErrorInfo(code="timeout", stage="search", message="Search stage exceeded its time budget.")
            return result
        prov_queries = [result.query] if prov == "sidecar" else queries
        prov_failed = False
        prov_added = 0
        for idx, q_str in enumerate(prov_queries):
            if len(hits) >= limit:
                break
            try:
                raw_hits = call_provider(prov, q_str)
            except TimeoutError:
                last_error = ErrorInfo(code="timeout", stage="search", message=f"Provider '{prov}' timed out.")
                if provider == "auto":
                    result.warnings.append(f"Provider '{prov}' timed out.")
                prov_failed = True
                break
            except UrlGuardError as exc:
                last_error = ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint, stage="search")
                if prov == "sidecar" and provider == "auto":
                    result.warnings.append(f"Sidecar search failed ({exc.code}); fell back to Layer 1 search engines.")
                elif provider == "auto":
                    result.warnings.append(f"Provider '{prov}' failed ({exc.code}): {exc.message}")
                prov_failed = True
                break
            if raw_hits:
                added = collect(raw_hits, check_relevance=(prov == "bing"))
                prov_added += added
                if added > 0:
                    result.provider_used = result.provider_used or prov
            if len(hits) >= limit or (idx == 0 and len(hits) >= max(3, limit // 2)):
                break
        if not prov_failed and prov_added > 0:
            # If --expand-sug returned suggestions and hits are sparse, run up to 2 expanded queries on the working provider.
            if expand_sug and result.expanded_queries and len(hits) < limit and prov != "sidecar":
                extras = [sq for sq in result.expanded_queries if sq.casefold() != result.query.casefold()][:2]
                for sq in extras:
                    if len(hits) >= limit:
                        break
                    try:
                        extra_q = _build_queries(platform, sq)[0]
                        extra_tokens = _extract_query_tokens(f"{result.query} {sq}")
                        collect(call_provider(prov, extra_q), check_relevance=(prov == "bing"), tokens=extra_tokens)
                    except (UrlGuardError, TimeoutError):
                        break
            break

    if bing_dropped_irrelevant > 0:
        if not hits:
            result.warnings.append(
                f"Bing RSS returned {bing_dropped_irrelevant} irrelevant result(s) (low_relevance) that did not match "
                f"the query and were filtered out. Configure SOCIAL_READER_SEARXNG_URL or SOCIAL_READER_SEARCH_API_KEY "
                f"for reliable cloud search."
            )
        else:
            result.warnings.append(
                f"Filtered {bing_dropped_irrelevant} low_relevance Bing RSS result(s) that did not match the query."
            )

    result.timings_ms["search_ms"] = round((perf_counter() - search_started) * 1000)

    if not hits and last_error is not None and not result.provider_used:
        result.error = last_error
        return result

    result.hits = hits[:limit]
    result.ok = True

    if resolve and result.hits:
        res_started = perf_counter()
        progress(f"resolve {len(result.hits)} search hits start")

        def resolve_one(hit: SearchHit) -> ResolveResult:
            per_cap = min(settings.resolve_timeout_sec, remaining())
            with budget(per_cap):
                if resolve_fn is not None:
                    return resolve_fn(hit.canonical_url)
                if platform == "douyin":
                    return resolve_douyin(hit.canonical_url, settings=settings, http_client=http_client, resolver=resolver)
                return resolve_x(hit.canonical_url, settings=settings)

        workers = max(1, min(3, len(result.hits)))
        timed_out_count = 0
        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            futures = [(hit, pool.submit(copy_context().run, resolve_one, hit)) for hit in result.hits]
            for hit, fut in futures:
                try:
                    rem = remaining()
                    hit.resolved = fut.result(timeout=rem)
                except (TimeoutError, UrlGuardError):
                    timed_out_count += 1
                except Exception:
                    continue
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        if timed_out_count:
            result.warnings.append(
                f"Resolved {len(result.hits) - timed_out_count} of {len(result.hits)} search hits before the time budget expired."
            )
        result.timings_ms["resolve_hits_ms"] = round((perf_counter() - res_started) * 1000)
        progress(f"resolve hits done {result.timings_ms['resolve_hits_ms']}ms")

    return result
