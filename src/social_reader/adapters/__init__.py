from urllib.parse import urlsplit

from ..config import Settings
from ..schemas import ErrorInfo, Platform, ResolveResult
from ..url_guard import DOMAINS, UrlGuardError, extract_url, matches_domain, resolve_redirects, validate_url
from .douyin import resolve_douyin
from .x import resolve_x


def detect_platform(url: str) -> Platform:
    try:
        host = (urlsplit(url).hostname or "").removesuffix(".")
    except ValueError:
        return "unknown"
    for platform, domains in DOMAINS.items():
        if any(matches_domain(host, domain) for domain in domains):
            return platform
    return "unknown"


def resolve_link(
    url_or_text: str, *, include_thread: bool = False, settings: Settings | None = None
) -> ResolveResult:
    platform: Platform = "unknown"
    try:
        # DNS is checked at the actual requests. Direct post URLs only supply IDs.
        url = validate_url(extract_url(url_or_text), resolve_dns=False)
        if (urlsplit(url).hostname or "").removesuffix(".") == "t.co":
            settings = settings or Settings.from_env()
            url = resolve_redirects(
                url, max_redirects=settings.max_redirects, timeout=settings.timeout_sec,
                user_agent=settings.user_agent,
            )
        platform = detect_platform(url)
        if platform == "x":
            return resolve_x(url, include_thread=include_thread, settings=settings)
        if platform == "douyin":
            return resolve_douyin(url, settings=settings)
        return ResolveResult(
            ok=False,
            platform=platform,
            canonical_url=url,
            error=ErrorInfo(
                code="not_implemented_phase",
                message=f"{platform} adapter is scheduled for Phase 2.",
                hint="Phase 1 supports X/Twitter and Douyin.",
            ),
        )
    except UrlGuardError as exc:
        return ResolveResult(
            ok=False, platform="unknown", error=ErrorInfo(code=exc.code, message=exc.message),
        )
    except (OSError, ValueError) as exc:
        return ResolveResult(
            ok=False, platform=platform,
            error=ErrorInfo(
                code="upstream_error", message="The social-reader settings could not be loaded.",
                hint=str(exc) if isinstance(exc, ValueError) and str(exc).startswith("DOUYIN_API_BASE_URL") else None,
            ),
        )
