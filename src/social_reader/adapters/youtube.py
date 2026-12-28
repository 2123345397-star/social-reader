import os
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from time import perf_counter
from urllib.parse import parse_qs, urlsplit

import httpx
from requests import RequestException, Session
from requests.adapters import HTTPAdapter
from youtube_transcript_api import FetchedTranscript, RequestBlocked, YouTubeTranscriptApi, YouTubeTranscriptApiException
from yt_dlp.utils import DownloadError, ExtractorError

from .._deadline import budget, remaining
from .._media_cache import remember_lookup
from ..config import Settings
from ..cookies import with_cookie_access
from ..schemas import ErrorInfo, ResolveResult, TranscriptResult, TranscriptSegment
from ..url_guard import (
    Resolver, UrlGuardError, classify_network_error, extract_url, resolve_proxy, system_ssl_context, validate_url,
)
from ._fields import number, text
from ._subtitles import DEFAULT_LANGUAGES, SubtitleDownloader, fill_transcript, read_tracks
from ._ytdlp import Extract, access_error, extract_info, options, resolve_metadata

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
YOUTUBE_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com")
SUBTITLE_DOMAINS = ("youtube.com", "googlevideo.com")
DATACENTER_WARNING = "YouTube often blocks datacenter IPs. Residential connections work best."
TranscriptFetcher = Callable[[str, Sequence[str]], FetchedTranscript]


def canonical_youtube(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def youtube_video_id(url: str) -> str:
    validate_url(url, resolve_dns=False, domains=("youtube.com", "youtu.be"))
    parts = urlsplit(url)
    host = parts.hostname.removesuffix(".")
    path = parts.path.removesuffix("/")
    if host == "youtu.be":
        video_id = path.removeprefix("/") if path.startswith("/") else ""
    elif host in YOUTUBE_HOSTS and path == "/watch":
        values = parse_qs(parts.query, keep_blank_values=True).get("v", [])
        video_id = values[0] if len(values) == 1 else ""
    elif host in YOUTUBE_HOSTS:
        match = re.fullmatch(r"/(?:shorts|live|embed)/([^/]+)", path)
        video_id = match[1] if match else ""
    else:
        video_id = ""
    if not VIDEO_ID.fullmatch(video_id):
        raise UrlGuardError("invalid_input", "Provide a YouTube video URL with an 11-character ID.")
    return video_id


def resolve_youtube(
    url: str, *, settings: Settings | None = None, ytdlp_extract: Extract | None = None,
    use_byo_cookie: bool = False,
) -> ResolveResult:
    result = ResolveResult(ok=False, platform="youtube")
    try:
        result.id = youtube_video_id(extract_url(url))
        result.canonical_url = canonical_youtube(result.id)
        settings = settings or Settings.from_env()
        result = resolve_metadata(result, settings, ytdlp_extract, use_byo_cookie)
        if result.ok and result.canonical_url:
            cover = next((m.url for m in result.media_urls if m.type == "image"), None) or next(
                (m.cover_url for m in result.media_urls if m.cover_url), None
            )
            if cover:
                remember_lookup("cover", result.canonical_url, settings, "youtube", cover)
    except UrlGuardError as exc:
        result.error = ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint)
    except (DownloadError, ExtractorError, OSError, ValueError) as exc:
        result.error = access_error(exc, "youtube", settings)
    return result


def _fetch_transcript(video_id: str, languages: Sequence[str], settings: Settings) -> FetchedTranscript | None:
    sub_cap = min(settings.subtitles_timeout_sec, settings.timeout_sec)

    class TimedSession(Session):
        def request(self, method, url, **kwargs):
            rem = remaining(sub_cap)
            kwargs["timeout"] = (min(10.0, rem), rem)
            return super().request(method, url, **kwargs)

        def send(self, request, **kwargs):
            rem = remaining(sub_cap)
            kwargs["timeout"] = (min(10.0, rem), rem)
            proxy = resolve_proxy(
                request.url, ("http", "https", "socks5", "socks5h"),
                proxy_url=settings.proxy_for("youtube"), trust_env_proxy=settings.trust_env_proxy,
            )
            if proxy:
                kwargs["proxies"] = {"all": proxy}
            return super().send(request, **kwargs)

    with TimedSession() as session:
        # Select only the environment proxy for each hop; requests' trust_env also reads .netrc credentials.
        session.trust_env = False
        if settings.use_system_certs:
            bundle = os.getenv("REQUESTS_CA_BUNDLE") or os.getenv("CURL_CA_BUNDLE") or os.getenv("SSL_CERT_FILE")
            if bundle:
                session.verify = bundle
            else:
                context = system_ssl_context()

                class SystemCAAdapter(HTTPAdapter):
                    def build_connection_pool_key_attributes(self, request, verify, cert=None):
                        host, pool = super().build_connection_pool_key_attributes(request, verify, cert)
                        pool["ssl_context"] = context
                        return host, pool

                    def proxy_manager_for(self, proxy, **kwargs):
                        if urlsplit(proxy).scheme == "https":
                            kwargs["proxy_ssl_context"] = context
                        return super().proxy_manager_for(proxy, **kwargs)

                session.mount("https://", SystemCAAdapter())
        remaining()
        tracks = list(YouTubeTranscriptApi(http_client=session).list(video_id))
        for language in languages:
            for track in tracks:
                if track.language_code.casefold() == language.casefold():
                    remaining()
                    return track.fetch()
        remaining()
        return tracks[0].fetch() if tracks else None


def _public_captions(video_id: str, languages: Sequence[str], settings: Settings,
                     transcript_fetcher: TranscriptFetcher | None, result: TranscriptResult) -> bool:
    started = perf_counter()
    try:
        fetched = (transcript_fetcher(video_id, languages) if transcript_fetcher
                   else _fetch_transcript(video_id, languages, settings))
        remaining()
        if fetched is not None:
            segments = []
            for snippet in fetched:
                start = number(snippet.start)
                duration = number(snippet.duration)
                if start is not None and (caption := text(snippet.text)):
                    segments.append(TranscriptSegment(
                        start_sec=start, end_sec=start + duration if duration is not None else None, text=caption,
                    ))
            if segments:
                fill_transcript(result, fetched.language_code, segments)
                return True
    except RequestBlocked:
        result.warnings.append(DATACENTER_WARNING)
    except UrlGuardError as exc:
        result.error = ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint)
    except (RequestException, OSError) as exc:
        result.error = classify_network_error(exc, label="YouTube subtitles", trust_env_proxy=settings.trust_env_proxy,
                                              use_system_certs=settings.use_system_certs)
    except (YouTubeTranscriptApiException, ValueError, KeyError):
        pass
    finally:
        result.timings_ms["subtitle_lookup_ms"] = round((perf_counter() - started) * 1000)
    return False


def fetch_youtube_subtitles(
    video_id: str, *, languages: Sequence[str] | None = None, settings: Settings | None = None,
    transcript_fetcher: TranscriptFetcher | None = None, ytdlp_extract: Extract | None = None,
    subtitle_downloader: SubtitleDownloader | None = None, http_client: httpx.Client | None = None,
    resolver: Resolver | None = None,
    use_byo_cookie: bool = False,
) -> TranscriptResult:
    result = TranscriptResult(ok=False, platform="youtube")
    if not VIDEO_ID.fullmatch(video_id):
        result.error = ErrorInfo(code="invalid_input", message="Provide an 11-character YouTube video ID.")
        return result
    result.id = video_id
    result.canonical_url = canonical_youtube(video_id)
    settings = settings or Settings.from_env()
    languages = DEFAULT_LANGUAGES if languages is None else languages

    def attempt(cookie: Path | None) -> TranscriptResult:
        with budget(min(settings.subtitles_timeout_sec, settings.timeout_sec)):
            if cookie is None and _public_captions(video_id, languages, settings, transcript_fetcher, result):
                return result
            if result.error and result.error.code in {"ssrf_blocked", "timeout"}:
                return result
            fb_started = perf_counter()
            try:
                remaining()
                info = (ytdlp_extract or extract_info)(result.canonical_url, options(settings, "youtube", cookie) | {
                    "writesubtitles": True, "writeautomaticsub": True, "ignore_no_formats_error": True,
                })
            except UrlGuardError as exc:
                result.error = ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint, stage=exc.stage)
                return result
            except (DownloadError, ExtractorError, OSError, ValueError) as exc:
                result.error = access_error(exc, "youtube", settings)
                if result.error.hint and result.error.hint not in result.warnings:
                    result.warnings.append(result.error.hint)
                return result
            finally:
                result.timings_ms["subtitle_fallback_ms"] = round((perf_counter() - fb_started) * 1000)
            fast_path_error = result.error if cookie is None else None
            tracks = read_tracks(
                result, info, languages, settings=settings, domains=SUBTITLE_DOMAINS,
                headers={"User-Agent": settings.user_agent}, client=http_client, resolver=resolver,
                downloader=subtitle_downloader, use_cookie=cookie is not None,
            )

            if (cookie is None and tracks.error and tracks.error.code == "no_transcript"
                    and DATACENTER_WARNING in result.warnings):
                tracks.error = ErrorInfo(code="rate_limited", message="YouTube blocked the public subtitle request.",
                                         hint=DATACENTER_WARNING)
            elif fast_path_error and tracks.error and tracks.error.code == "no_transcript":
                tracks.error = fast_path_error
            return tracks

    return with_cookie_access("youtube", settings, use_byo_cookie, result, attempt)
