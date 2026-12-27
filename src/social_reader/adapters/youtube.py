import re
from collections.abc import Callable, Sequence
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
from requests import RequestException, Session
from youtube_transcript_api import FetchedTranscript, RequestBlocked, YouTubeTranscriptApi, YouTubeTranscriptApiException
from yt_dlp.utils import DownloadError, ExtractorError

from ..config import Settings
from ..cookies import with_cookie_access
from ..schemas import ErrorInfo, ResolveResult, TranscriptResult, TranscriptSegment
from ..url_guard import Resolver, UrlGuardError, extract_url, validate_url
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
    except UrlGuardError as exc:
        result.error = ErrorInfo(code=exc.code, message=exc.message)
    except (DownloadError, ExtractorError, OSError, ValueError) as exc:
        result.error = access_error(exc, "youtube")
    return result


def _fetch_transcript(video_id: str, languages: Sequence[str], settings: Settings) -> FetchedTranscript | None:
    class TimedSession(Session):
        def request(self, method, url, **kwargs):
            kwargs.setdefault("timeout", settings.timeout_sec)
            return super().request(method, url, **kwargs)

    with TimedSession() as session:
        tracks = list(YouTubeTranscriptApi(http_client=session).list(video_id))
        for language in languages:
            for track in tracks:
                if track.language_code.casefold() == language.casefold():
                    return track.fetch()
        return tracks[0].fetch() if tracks else None


def _public_captions(video_id: str, languages: Sequence[str], settings: Settings,
                     transcript_fetcher: TranscriptFetcher | None, result: TranscriptResult) -> bool:
    try:
        fetched = (transcript_fetcher(video_id, languages) if transcript_fetcher
                   else _fetch_transcript(video_id, languages, settings))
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
    except (YouTubeTranscriptApiException, RequestException, ValueError, KeyError):
        pass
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
        if cookie is None and _public_captions(video_id, languages, settings, transcript_fetcher, result):
            return result
        try:
            info = (ytdlp_extract or extract_info)(result.canonical_url, options(settings, "youtube", cookie) | {
                "writesubtitles": True, "writeautomaticsub": True, "ignore_no_formats_error": True,
            })
        except (DownloadError, ExtractorError, OSError, ValueError) as exc:
            result.error = access_error(exc, "youtube")
            if result.error.hint and result.error.hint not in result.warnings:
                result.warnings.append(result.error.hint)
            return result
        tracks = read_tracks(
            result, info, languages, settings=settings, domains=SUBTITLE_DOMAINS,
            headers={"User-Agent": settings.user_agent}, client=http_client, resolver=resolver,
            downloader=subtitle_downloader, use_cookie=cookie is not None,
        )

        if (cookie is None and tracks.error and tracks.error.code == "no_transcript"
                and DATACENTER_WARNING in result.warnings):
            tracks.error = ErrorInfo(code="rate_limited", message="YouTube blocked the public subtitle request.",
                                     hint=DATACENTER_WARNING)
        return tracks

    return with_cookie_access("youtube", settings, use_byo_cookie, result, attempt)
