import os
from collections.abc import Callable, Iterable
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import httpx
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError, ExtractorError

from .adapters import detect_platform, routed_url
from .adapters._fields import number, text
from .adapters._subtitles import DEFAULT_LANGUAGES, SubtitleDownloader, fill_transcript, read_tracks
from .adapters._ytdlp import Extract, access_error, extract_info, options
from .adapters.bilibili import VIDEO_ID as BILIBILI_ID
from .adapters.bilibili import bilibili_target, fetch_bilibili_subtitles
from .adapters.douyin import POST_ID, _canonical, _post_parts, download_douyin_video, resolve_douyin
from .adapters.x import STATUS_PATH, FetchJSON, download_x_video, fetch_x_subtitles, resolve_x
from .adapters.youtube import VIDEO_ID as YOUTUBE_ID
from .adapters.youtube import TranscriptFetcher, canonical_youtube, fetch_youtube_subtitles, youtube_video_id
from .config import Settings
from .cookies import cookie_hint, with_cookie_access
from .schemas import ErrorInfo, Platform, TranscriptResult, TranscriptSegment
from .url_guard import DOMAINS, Resolver, UrlGuardError, resolve_redirects

AudioDownloader = Callable[[str, Path, dict], Path]
AsrTranscriber = Callable[[Path, Settings], tuple[Iterable[TranscriptSegment], str | None]]
ID_HINT = "Provide a supported video link, a Bilibili BV/av ID, or a platform-prefixed ID such as yt:<id>."
ASR_HINT = "Local ASR requires a separately installed faster-whisper backend."


def _id_url(value: str) -> str:
    if BILIBILI_ID.fullmatch(value):
        return f"https://www.bilibili.com/video/{value}"
    prefix, _, video_id = value.partition(":")
    if prefix in {"yt", "youtube"} and YOUTUBE_ID.fullmatch(video_id):
        return canonical_youtube(video_id)
    if prefix == "bilibili" and BILIBILI_ID.fullmatch(video_id):
        return f"https://www.bilibili.com/video/{video_id}"
    if POST_ID.fullmatch(video_id):
        if prefix == "douyin":
            return _canonical("video", video_id)
        if prefix == "x":
            return f"https://x.com/i/status/{video_id}"
    return value


def _target(
    url: str, platform: Platform, settings: Settings,
    http_client: httpx.Client | None, resolver: Resolver | None,
) -> tuple[str, str]:
    if platform == "youtube":
        video_id = youtube_video_id(url)
        return video_id, canonical_youtube(video_id)
    if platform == "bilibili":
        return bilibili_target(url, settings=settings, http_client=http_client, resolver=resolver)
    if platform == "douyin":
        if urlsplit(url).hostname.removesuffix(".") == "v.douyin.com":
            url = resolve_redirects(
                url, max_redirects=settings.max_redirects, timeout=settings.timeout_sec,
                client=http_client, resolver=resolver, user_agent=settings.user_agent, domains=DOMAINS["douyin"],
                allow_fake_ip=settings.allow_fake_ip,
                trust_env_proxy=settings.trust_env_proxy, use_system_certs=settings.use_system_certs,
                proxy_url=settings.proxy_for("douyin"),
            )
            if detect_platform(url) != platform:
                raise UrlGuardError("unsupported_domain", "The short link did not lead to Douyin.")
        if post := _post_parts(url):
            kind, video_id = post
            return video_id, _canonical(kind, video_id)
    if platform == "x" and (match := STATUS_PATH.fullmatch(urlsplit(url).path)):
        handle, video_id = match.group("handle", "id")
        return video_id, f"https://x.com/{handle or 'i'}/status/{video_id}"
    raise UrlGuardError("invalid_input", ID_HINT)


def _download_audio(url: str, directory: Path, extract_options: dict) -> Path:
    with YoutubeDL(extract_options | {
        "skip_download": False, "format": "bestaudio", "outtmpl": str(directory / "audio.%(ext)s"),
        "fixup": "never",
    }) as ydl:
        info = ydl.extract_info(url, download=True)
        if not info or not (audio := Path(ydl.prepare_filename(info))).is_file():
            raise OSError("The audio download did not create a file.")
        return audio


def _load_transcriber() -> AsrTranscriber:
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    from faster_whisper import WhisperModel

    def transcribe(audio: Path, settings: Settings) -> tuple[Iterable[TranscriptSegment], str | None]:
        model = WhisperModel(settings.asr_model, device=settings.asr_device, compute_type=settings.asr_compute_type)
        segments, info = model.transcribe(str(audio))
        return (
            (TranscriptSegment(start_sec=item.start, end_sec=item.end, text=item.text) for item in segments),
            info.language,
        )

    return transcribe


def get_transcript(
    url_or_id: str, *, prefer_subtitles: bool = True, languages: list[str] | None = None,
    allow_local_asr: bool = False, use_byo_cookie: bool = False, settings: Settings | None = None,
    http_client: httpx.Client | None = None, resolver: Resolver | None = None,
    transcript_fetcher: TranscriptFetcher | None = None, ytdlp_extract: Extract | None = None,
    subtitle_downloader: SubtitleDownloader | None = None,
    audio_downloader: AudioDownloader | None = None, asr_transcriber: AsrTranscriber | None = None,
    x_fetch_json: FetchJSON | None = None,
) -> TranscriptResult:
    result = TranscriptResult(ok=False, platform="unknown")
    try:
        settings = settings or Settings.from_env()
        url = routed_url(_id_url(url_or_id.strip()), settings=settings, http_client=http_client, resolver=resolver)
        platform = result.platform = detect_platform(url)
        video_id, canonical_url = _target(url, platform, settings, http_client, resolver)
        result.id, result.canonical_url = video_id, canonical_url
    except UrlGuardError as exc:
        result.error = ErrorInfo(
            code=exc.code, message=exc.message, hint=exc.hint or (ID_HINT if exc.code == "invalid_input" else None),
        )
        return result
    except (OSError, ValueError):
        result.error = ErrorInfo(code="upstream_error", message="The social-reader settings could not be loaded.")
        return result

    if use_byo_cookie and not getattr(settings, f"{platform}_cookies_file", None):
        result.error = ErrorInfo(code="auth_required", message="This request requires a local cookie file.",
                                 hint=cookie_hint(platform))
        return result

    if prefer_subtitles:
        if platform == "youtube":
            result = fetch_youtube_subtitles(
                video_id, languages=languages, settings=settings, use_byo_cookie=use_byo_cookie, transcript_fetcher=transcript_fetcher,
                ytdlp_extract=ytdlp_extract, subtitle_downloader=subtitle_downloader,
                http_client=http_client, resolver=resolver,
            )
        elif platform == "bilibili":
            result = fetch_bilibili_subtitles(
                canonical_url, languages=languages, settings=settings, use_byo_cookie=use_byo_cookie, ytdlp_extract=ytdlp_extract,
                subtitle_downloader=subtitle_downloader, http_client=http_client, resolver=resolver,
            )
        elif platform == "x":
            if not use_byo_cookie and (ytdlp_extract is None or x_fetch_json is not None):
                fx_result = fetch_x_subtitles(
                    canonical_url, languages=languages, settings=settings, fetch_json=x_fetch_json,
                    http_client=http_client, resolver=resolver, subtitle_downloader=subtitle_downloader,
                )
                if fx_result is not None and (fx_result.ok or (fx_result.error and fx_result.error.code == "ssrf_blocked")):
                    return fx_result
                if fx_result and fx_result.error:
                    result.warnings.extend(filter(None, [fx_result.error.message, fx_result.error.hint]))

            def x_tracks(cookie: Path | None) -> TranscriptResult:
                try:
                    info = (ytdlp_extract or extract_info)(canonical_url, options(settings, platform, cookie) | {
                        "writesubtitles": True, "writeautomaticsub": True, "ignore_no_formats_error": True,
                    })
                    return read_tracks(
                        result, info, DEFAULT_LANGUAGES if languages is None else languages,
                        settings=settings, domains=("x.com", "twitter.com", "twimg.com"),
                        headers={"User-Agent": settings.user_agent}, client=http_client, resolver=resolver,
                        downloader=subtitle_downloader, use_cookie=cookie is not None,
                    )
                except UrlGuardError as exc:
                    result.error = ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint)
                    return result
                except (DownloadError, ExtractorError, OSError, ValueError) as exc:
                    result.error = access_error(exc, platform, settings)
                    return result

            result = with_cookie_access(platform, settings, use_byo_cookie, result, x_tracks)
        else:
            result.warnings.append("The Douyin adapter does not expose public subtitle tracks.")
        if result.ok or (result.error and result.error.code == "ssrf_blocked"):
            return result
        if not allow_local_asr and result.error and result.error.code != "no_transcript":
            return result
        if result.error and result.error.code != "no_transcript":
            result.warnings.extend(filter(None, [result.error.message, result.error.hint]))

    if not allow_local_asr:
        result.error = ErrorInfo(
            code="no_transcript",
            message="No usable public subtitles were found." if prefer_subtitles else "Subtitles were skipped.",
            hint=f"Set allow_local_asr=True to transcribe audio locally. {ASR_HINT}",
        )
        if use_byo_cookie and (not prefer_subtitles or platform == "douyin"):
            return with_cookie_access(platform, settings, True, result, lambda _: result)
        return result

    def recognize(cookie: Path | None) -> TranscriptResult:
        try:
            transcribe = asr_transcriber or _load_transcriber()
        except ImportError:
            result.error = ErrorInfo(
                code="asr_unavailable", message="Local ASR dependency faster-whisper is not installed.", hint=ASR_HINT,
            )
            return result
        try:
            with TemporaryDirectory(prefix="social-reader-") as directory:
                if platform == "douyin" and audio_downloader is None:
                    resolved = resolve_douyin(canonical_url, settings=settings, http_client=http_client,
                                              resolver=resolver, use_byo_cookie=cookie is not None)
                    result.auth_mode_used = resolved.auth_mode_used
                    result.warnings.extend(resolved.warnings)
                    if not resolved.ok:
                        result.error = resolved.error
                        return result
                    audio = download_douyin_video(resolved, Path(directory), settings, http_client, resolver)
                elif platform == "x" and audio_downloader is None:
                    try:
                        audio = _download_audio(canonical_url, Path(directory), options(settings, platform, cookie))
                    except (DownloadError, ExtractorError, OSError, ValueError):
                        resolved = resolve_x(canonical_url, settings=settings, fetch_json=x_fetch_json)
                        if not resolved.ok:
                            raise
                        audio = download_x_video(resolved, Path(directory), settings, http_client, resolver)
                else:
                    audio = (audio_downloader or _download_audio)(
                        canonical_url, Path(directory), options(settings, platform, cookie),
                    )
                try:
                    raw_segments, language = transcribe(audio, settings)
                    segments = [
                        segment.model_copy(update={"text": caption}) for segment in raw_segments
                        if number(segment.start_sec) is not None and (caption := text(segment.text))
                    ]
                except (OSError, RuntimeError, ValueError):
                    result.error = ErrorInfo(code="upstream_error", message="Local speech recognition failed.")
                    return result
        except UrlGuardError as exc:
            result.error = ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint)
            return result
        except (DownloadError, ExtractorError, OSError, ValueError) as exc:
            result.error = access_error(exc, platform, settings)
            return result
        if not segments:
            result.error = ErrorInfo(code="no_transcript", message="Local speech recognition found no speech.")
            return result
        return fill_transcript(result, language, segments, local=True)

    return with_cookie_access(platform, settings, use_byo_cookie or result.auth_mode_used == "byo_cookie",
                              result, recognize)
