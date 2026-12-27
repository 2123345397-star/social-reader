import re
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
from yt_dlp import YoutubeDL
from yt_dlp.extractor.bilibili import BiliBiliIE as YtDlpBiliBiliIE
from yt_dlp.utils import DownloadError, ExtractorError

from ..config import Settings
from ..cookies import with_cookie_access
from ..schemas import ErrorInfo, ResolveResult, TranscriptResult
from ..url_guard import DOMAINS, Resolver, UrlGuardError, extract_url, resolve_redirects, validate_url
from ._fields import items, record, text
from ._subtitles import DEFAULT_LANGUAGES, SubtitleDownloader, read_tracks
from ._ytdlp import Extract, access_error, extract_info, options, resolve_metadata

VIDEO_ID = re.compile(r"BV[0-9A-Za-z]{10}|av[0-9]+")
VIDEO_PATH = re.compile(rf"/video/({VIDEO_ID.pattern})/?")
PAGE = re.compile(r"[0-9]+")
BILIBILI_HOSTS = {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}
SUBTITLE_DOMAINS = ("bilibili.com", "hdslb.com", "bilivideo.com", "bilivideo.cn")


def bilibili_target(
    url: str, *, settings: Settings, http_client: httpx.Client | None = None, resolver: Resolver | None = None,
) -> tuple[str, str]:
    domains = DOMAINS["bilibili"]
    url = validate_url(url, resolve_dns=False, domains=domains)
    if urlsplit(url).hostname.removesuffix(".") == "b23.tv":
        url = resolve_redirects(
            url, max_redirects=settings.max_redirects, timeout=settings.timeout_sec,
            client=http_client, resolver=resolver, user_agent=settings.user_agent, domains=domains,
            allow_fake_ip=settings.allow_fake_ip,
        )
        validate_url(url, resolve_dns=False, domains=domains)
    parts = urlsplit(url)
    match = VIDEO_PATH.fullmatch(parts.path)
    if parts.hostname.removesuffix(".") not in BILIBILI_HOSTS or match is None:
        raise UrlGuardError("invalid_input", "Provide a Bilibili video URL with a BV or av ID.")
    pages = parse_qs(parts.query, keep_blank_values=True).get("p", ["1"])
    if len(pages) != 1 or not PAGE.fullmatch(pages[0]):
        raise UrlGuardError("invalid_input", "The Bilibili page number must contain only digits.")
    page = pages[0].lstrip("0")
    video_id = match[1]
    suffix = f"?p={page}" if page not in {"", "1"} else ""
    return video_id, f"https://www.bilibili.com/video/{video_id}{suffix}"


class BiliBiliIE(YtDlpBiliBiliIE):
    # The upstream extractor eagerly fetches caption bodies. Return track URLs for guarded fetching.
    def _get_subtitles(self, video_id, cid, aid=None):
        response = self._download_json(
            "https://api.bilibili.com/x/player/wbi/v2", video_id,
            query={"aid": aid, "cid": cid} if aid else {"bvid": video_id, "cid": cid},
            note="Extracting subtitle metadata", headers=self._HEADERS, fatal=False,
        )
        subtitles = record(record(record(response).get("data")).get("subtitle"))
        tracks = {}
        for entry in items(subtitles.get("subtitles")):
            entry = record(entry)
            language = text(entry.get("lan"))
            url = text(entry.get("subtitle_url"))
            if language and url:
                tracks.setdefault(language, []).append({
                    "ext": "json", "url": f"https:{url}" if url.startswith("//") else url,
                })
        if not tracks and record(record(response).get("data")).get("need_login_subtitle"):
            raise ExtractorError("Bilibili requires login for these subtitles.", expected=True)
        return tracks


def _extract_subtitle_metadata(url: str, options: dict) -> dict:
    with YoutubeDL(options) as ydl:
        ydl.add_info_extractor(BiliBiliIE())
        # Process only this extractor so recursive results cannot fetch captions unguarded.
        info = record(ydl.extract_info(url, download=False, ie_key="BiliBili", process=False))
        if info.get("_type") == "multi_video" and (entries := items(info.get("entries"))):
            return record(entries[0])
        return info


def resolve_bilibili(
    url: str, *, settings: Settings | None = None, http_client: httpx.Client | None = None,
    resolver: Resolver | None = None, ytdlp_extract: Extract | None = None,
    use_byo_cookie: bool = False,
) -> ResolveResult:
    result = ResolveResult(ok=False, platform="bilibili")
    try:
        settings = settings or Settings.from_env()
        result.id, result.canonical_url = bilibili_target(
            extract_url(url), settings=settings, http_client=http_client, resolver=resolver,
        )
        result = resolve_metadata(result, settings, ytdlp_extract, use_byo_cookie)
        if result.ok and result.auth_mode_used == "no_login" and not any(
            media.height and media.height > 480 for media in result.media_urls if media.type == "video"
        ):
            result.warnings.append("Bilibili may cap playback at about 480p without sign-in.")
    except UrlGuardError as exc:
        result.error = ErrorInfo(code=exc.code, message=exc.message)
    except (DownloadError, ExtractorError, OSError, ValueError) as exc:
        result.error = access_error(exc, "bilibili")
    return result


def fetch_bilibili_subtitles(
    url_or_id: str, *, languages: Sequence[str] | None = None, settings: Settings | None = None,
    http_client: httpx.Client | None = None, resolver: Resolver | None = None,
    ytdlp_extract: Extract | None = None, subtitle_downloader: SubtitleDownloader | None = None,
    use_byo_cookie: bool = False,
) -> TranscriptResult:
    result = TranscriptResult(ok=False, platform="bilibili")
    try:
        settings = settings or Settings.from_env()
        url = f"https://www.bilibili.com/video/{url_or_id}" if VIDEO_ID.fullmatch(url_or_id) else extract_url(url_or_id)
        result.id, result.canonical_url = bilibili_target(
            url, settings=settings, http_client=http_client, resolver=resolver,
        )
    except UrlGuardError as exc:
        result.error = ErrorInfo(code=exc.code, message=exc.message)
        return result

    def attempt(cookie: Path | None) -> TranscriptResult:
        try:
            extract_options = options(settings, "bilibili", cookie) | {
                "writesubtitles": True, "writeautomaticsub": True, "ignore_no_formats_error": True,
            }
            info = (ytdlp_extract or _extract_subtitle_metadata)(result.canonical_url, extract_options)
        except (DownloadError, ExtractorError, OSError, ValueError) as exc:
            result.error = access_error(exc, "bilibili")
            return result
        return read_tracks(
            result, info, DEFAULT_LANGUAGES if languages is None else languages,
            settings=settings, domains=SUBTITLE_DOMAINS, headers=extract_options["http_headers"],
            client=http_client, resolver=resolver, downloader=subtitle_downloader, use_cookie=cookie is not None,
        )

    return with_cookie_access("bilibili", settings, use_byo_cookie, result, attempt)
