import json
import re
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
from yt_dlp import YoutubeDL
from yt_dlp.extractor.bilibili import BiliBiliIE as YtDlpBiliBiliIE
from yt_dlp.utils import DownloadError, ExtractorError

from .._deadline import remaining
from .._media_cache import short_link
from ..config import Settings
from ..cookies import with_cookie_access
from ..schemas import Author, ErrorInfo, MediaItem, ResolveResult, TranscriptResult
from ..url_guard import (
    DOMAINS,
    Resolver,
    UrlGuardError,
    extract_url,
    guarded_stream,
    retry_transient,
    resolve_redirects,
    validate_url,
)
from ._fields import epoch_utc, http_url, identifier, integer, items, record, text
from ._subtitles import DEFAULT_LANGUAGES, SubtitleDownloader, read_tracks
from ._ytdlp import BILIBILI_REFERER, Extract, access_error, extract_info, options, resolve_metadata

VIDEO_ID = re.compile(r"BV[0-9A-Za-z]{10}|av[0-9]+")
VIDEO_PATH = re.compile(rf"/video/({VIDEO_ID.pattern})/?")
PAGE = re.compile(r"[0-9]+")
BILIBILI_HOSTS = {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}
SUBTITLE_DOMAINS = ("bilibili.com", "hdslb.com", "bilivideo.com", "bilivideo.cn")
BILIBILI_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
VIEW_FALLBACK_WARNING = (
    "Bilibili rate-limited the full video page; fell back to the public view API "
    "(metadata and cover only, no direct video streams)."
)


def av_to_bv(aid: int) -> str:
    if not 0 < aid < 1 << 51:
        raise ValueError("Invalid Bilibili aid.")
    alphabet = "FcwAPNKTMug3GV5Lj7EJnHpWsx4tb8haYeviqBz6rkCy12mUSDQX9RdoZf"
    value = (aid | (1 << 51)) ^ 23442827791579
    chars = list("BV1000000000")
    for index in range(11, 2, -1):
        value, digit = divmod(value, 58)
        chars[index] = alphabet[digit]
    chars[3], chars[9] = chars[9], chars[3]
    chars[4], chars[7] = chars[7], chars[4]
    return "".join(chars)


def _bv_url(canonical_url: str) -> str | None:
    match = re.fullmatch(r"https://www\.bilibili\.com/video/av([0-9]{1,16})(\?p=[0-9]+)?", canonical_url)
    if match and 0 < (aid := int(match[1])) < 1 << 51:
        return f"https://www.bilibili.com/video/{av_to_bv(aid)}{match[2] or ''}"
    return None


def retry_bv(url, extract, *args):
    try:
        return extract(url, *args)
    except (KeyError, DownloadError, ExtractorError) as exc:
        if "bvid" not in str(exc).lower() or access_error(exc, "bilibili").code != "upstream_error":
            raise
        if not (alternate := _bv_url(url)):
            raise
        remaining()
        return extract(alternate, *args)


def bilibili_target(
    url: str, *, settings: Settings, http_client: httpx.Client | None = None, resolver: Resolver | None = None,
    use_byo_cookie=False,
) -> tuple[str, str]:
    domains = DOMAINS["bilibili"]
    url = validate_url(url, resolve_dns=False, domains=domains)
    if urlsplit(url).hostname.removesuffix(".") == "b23.tv":
        url = short_link(url, "bilibili", settings, http_client, resolver, resolve_redirects, DOMAINS["bilibili"],
                          use_byo_cookie=use_byo_cookie)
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
            note="Extracting subtitle metadata", headers=self._HEADERS,
        )
        data = record(record(response).get("data"))
        code = str(record(response).get("code"))
        voucher = bool(record(response).get("v_voucher") or data.get("v_voucher"))
        if code in {"-352", "-412", "412"} or voucher:
            tags = [*([] if code not in {"-352", "-412", "412"} else [f"code {code}" if code.startswith("-") else f"HTTP {code}"]),
                    *(["v_voucher"] if voucher else [])]
            raise ExtractorError(f"Bilibili risk control ({', '.join(tags)}).", expected=True)
        if str(record(response).get("code")) == "-404":
            raise ExtractorError("Bilibili confirmed missing video (-404).", expected=True)
        subtitles = record(data.get("subtitle"))
        tracks = {}
        for entry in items(subtitles.get("subtitles")):
            entry = record(entry)
            language = text(entry.get("lan"))
            url = text(entry.get("subtitle_url"))
            if language and url:
                tracks.setdefault(language, []).append({
                    "ext": "json", "url": f"https:{url}" if url.startswith("//") else url,
                })
        if not tracks and data.get("need_login_subtitle"):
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


def _public_view_fallback(
    video_id: str,
    canonical_url: str,
    *,
    settings: Settings,
    http_client: httpx.Client | None,
    resolver: Resolver | None,
) -> ResolveResult | None:
    query = f"bvid={video_id}" if video_id.startswith("BV") else f"aid={video_id[2:]}"
    view_url = f"https://api.bilibili.com/x/web-interface/view?{query}"
    headers = {
        "User-Agent": BILIBILI_BROWSER_UA,
        "Referer": BILIBILI_REFERER,
        "Origin": "https://www.bilibili.com",
        "Accept": "application/json",
        "Accept-Encoding": "identity",
    }

    def request():
        with guarded_stream(
            "GET", view_url, timeout=settings.timeout_sec, domains=("bilibili.com",),
            client=http_client, resolver=resolver, headers=headers,
            allow_fake_ip=settings.allow_fake_ip, trust_env_proxy=settings.trust_env_proxy,
            use_system_certs=settings.use_system_certs, proxy_url=settings.proxy_for("bilibili"),
        ) as response:
            if response.status_code != 200:
                response.raise_for_status()
            body = bytearray()
            for chunk in response.iter_bytes(chunk_size=64 * 1024):
                remaining()
                body.extend(chunk)
                if len(body) > 4 * 1024 * 1024:
                    return None
        return record(json.loads(body.decode(response.encoding or "utf-8", errors="replace")))

    def failure(error):
        return ResolveResult(ok=False, platform="bilibili", id=video_id, canonical_url=canonical_url, error=error)

    try:
        payload = retry_transient(request) or {}
    except (httpx.HTTPError, OSError, ValueError) as exc:
        error = access_error(exc, "bilibili", settings)
        return failure(error) if error.code != "upstream_error" else None
    code = str(payload.get("code"))
    voucher = bool(payload.get("v_voucher") or record(payload.get("data")).get("v_voucher"))
    if code in {"-412", "-352", "412"} or voucher:
        tags = [*([] if code not in {"-412", "-352", "412"} else [f"code {code}" if code.startswith("-") else f"HTTP {code}"]),
                *(["v_voucher"] if voucher else [])]
        return failure(access_error(ValueError(f"Bilibili risk control ({', '.join(tags)})"), "bilibili", settings))
    if code == "-404":
        return failure(ErrorInfo(code="not_found", message="Bilibili confirmed this video does not exist."))
    if code != "0":
        return None
    data = record(payload.get("data"))
    if not data:
        return None
    owner = record(data.get("owner"))
    mid = identifier(owner.get("mid"))
    author = Author(
        name=text(owner.get("name")),
        id=mid,
        url=f"https://space.bilibili.com/{mid}" if mid else None,
    )
    stat = record(data.get("stat"))
    metrics = {
        key: count
        for key, field in (
            ("views", "view"),
            ("likes", "like"),
            ("comments", "reply"),
            ("coins", "coin"),
            ("favorites", "favorite"),
            ("shares", "share"),
        )
        if (count := integer(stat.get(field))) is not None
    }
    pic = text(data.get("pic"))
    if pic and pic.startswith("http://"):
        pic = "https://" + pic[len("http://"):]
    cover = http_url(pic)
    media = [MediaItem(type="image", url=cover)] if cover else []
    tag = text(data.get("tname"))
    return ResolveResult(
        platform="bilibili",
        id=video_id,
        canonical_url=canonical_url,
        title=text(data.get("title")),
        author=author if any(author.model_dump().values()) else None,
        published_at=epoch_utc(data.get("pubdate")),
        text_content=text(data.get("desc")) or "",
        tags=[tag] if tag else [],
        public_metrics=metrics,
        media_urls=media,
        media_status="confirmed_av",
        warnings=[VIEW_FALLBACK_WARNING],
    )


def resolve_bilibili(
    url: str, *, settings: Settings | None = None, http_client: httpx.Client | None = None,
    resolver: Resolver | None = None, ytdlp_extract: Extract | None = None,
    use_byo_cookie: bool = False,
) -> ResolveResult:
    result = ResolveResult(ok=False, platform="bilibili")
    try:
        settings = settings or Settings.from_env()
        result.id, result.canonical_url = bilibili_target(
            extract_url(url), settings=settings, http_client=http_client, resolver=resolver, use_byo_cookie=use_byo_cookie,
        )
        def extract(target, opts):
            return retry_bv(target, ytdlp_extract or extract_info, opts)

        result = resolve_metadata(result, settings, extract, use_byo_cookie)
        if (
            not result.ok
            and result.error
            and (result.error.code == "rate_limited" or (result.error.code == "upstream_error" and
                 re.search("unavailable|not found|404|bvid", result.error.message, re.I)))
            and (ytdlp_extract is None or http_client is not None)
        ):
            fallback = _public_view_fallback(
                result.id, result.canonical_url, settings=settings, http_client=http_client, resolver=resolver,
            )
            if fallback is not None:
                return fallback
        if result.ok and result.auth_mode_used == "no_login" and not any(
            media.height and media.height > 480 for media in result.media_urls if media.type == "video"
        ):
            result.warnings.append("Bilibili may cap playback at about 480p without sign-in.")
    except UrlGuardError as exc:
        result.error = ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint)
    except (DownloadError, ExtractorError, OSError, ValueError, KeyError) as exc:
        result.error = access_error(exc, "bilibili", settings)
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
            url, settings=settings, http_client=http_client, resolver=resolver, use_byo_cookie=use_byo_cookie,
        )
    except UrlGuardError as exc:
        result.error = ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint)
        return result

    def attempt(cookie: Path | None) -> TranscriptResult:
        try:
            extract_options = options(settings, "bilibili", cookie) | {
                "writesubtitles": True, "writeautomaticsub": True, "ignore_no_formats_error": True,
            }
            info = retry_bv(result.canonical_url, ytdlp_extract or _extract_subtitle_metadata, extract_options)
        except UrlGuardError as exc:
            result.error = ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint)
            return result
        except (DownloadError, ExtractorError, OSError, ValueError, KeyError) as exc:
            result.error = access_error(exc, "bilibili", settings)
            return result
        return read_tracks(
            result, info, DEFAULT_LANGUAGES if languages is None else languages,
            settings=settings, domains=SUBTITLE_DOMAINS,
            headers={"User-Agent": BILIBILI_BROWSER_UA, **extract_options["http_headers"]},
            client=http_client, resolver=resolver, downloader=subtitle_downloader, use_cookie=cookie is not None,
        )

    return with_cookie_access("bilibili", settings, use_byo_cookie, result, attempt)
