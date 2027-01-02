from urllib.parse import urlsplit

import httpx

from .._media_cache import short_link, timed
from ..config import Settings
from ..schemas import ErrorInfo, Platform, ResolveResult
from ..url_guard import DOMAINS, Resolver, UrlGuardError, extract_url, matches_domain, resolve_redirects, validate_url
from .douyin import resolve_douyin
from .x import resolve_x


def resolve_bilibili(*args, **kwargs):
    from .bilibili import resolve_bilibili

    return resolve_bilibili(*args, **kwargs)


def resolve_youtube(*args, **kwargs):
    from .youtube import resolve_youtube

    return resolve_youtube(*args, **kwargs)


def resolve_instagram(*args, **kwargs):
    from .instagram import resolve_instagram

    return resolve_instagram(*args, **kwargs)


def detect_platform(url: str) -> Platform:
    try:
        host = (urlsplit(url).hostname or "").removesuffix(".")
    except ValueError:
        return "unknown"
    for platform, domains in DOMAINS.items():
        if any(matches_domain(host, domain) for domain in domains):
            return platform
    return "unknown"


def routed_url(
    url_or_text: str, *, settings: Settings | None,
    http_client: httpx.Client | None = None, resolver: Resolver | None = None, use_byo_cookie=False,
) -> str:
    # Direct URLs supply IDs. Short-link requests validate DNS at each hop.
    url = validate_url(extract_url(url_or_text), resolve_dns=False)
    if urlsplit(url).hostname.removesuffix(".") == "t.co":
        settings = settings or Settings.from_env()
        return short_link(url, "x", settings, http_client, resolver, resolve_redirects,
                          use_byo_cookie=use_byo_cookie)
    return url


@timed
def resolve_link(
    url_or_text: str, *, include_thread: bool = False, use_byo_cookie: bool = False, settings: Settings | None = None
) -> ResolveResult:
    platform: Platform = "unknown"
    try:
        url = routed_url(url_or_text, settings=settings, use_byo_cookie=use_byo_cookie)
        platform = detect_platform(url)
        if platform == "x":
            return resolve_x(url, include_thread=include_thread, settings=settings, use_byo_cookie=use_byo_cookie)
        if platform == "douyin":
            return resolve_douyin(url, settings=settings, use_byo_cookie=use_byo_cookie)
        if platform == "youtube":
            return resolve_youtube(url, settings=settings, use_byo_cookie=use_byo_cookie)
        if platform == "bilibili":
            return resolve_bilibili(url, settings=settings, use_byo_cookie=use_byo_cookie)
        if platform == "instagram":
            return resolve_instagram(url, settings=settings, use_byo_cookie=use_byo_cookie)
        raise UrlGuardError("unsupported_domain", "The link host is outside the supported domains.")
    except UrlGuardError as exc:
        return ResolveResult(
            ok=False, platform="unknown", error=ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint),
        )
    except (OSError, ValueError) as exc:
        return ResolveResult(
            ok=False, platform=platform,
            error=ErrorInfo(
                code="upstream_error", message="The social-reader settings could not be loaded.",
                hint=str(exc) if isinstance(exc, ValueError) and str(exc).startswith(("DOUYIN_API_BASE_URL", "DOUYIN_API_TOKEN")) else None,
            ),
        )
