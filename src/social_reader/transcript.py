import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable
from contextlib import contextmanager, redirect_stdout, suppress
from dataclasses import replace
from functools import lru_cache
from inspect import signature
from pathlib import Path
from threading import Lock, RLock
from time import perf_counter
from traceback import walk_tb
from urllib.parse import urlsplit

import httpx
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError, ExtractorError

from ._deadline import progress
from ._media_cache import has_cached_lookup, short_link, stage, timed
from .adapters import detect_platform, routed_url
from .adapters._fields import number, text
from .adapters._subtitles import DEFAULT_LANGUAGES, SubtitleDownloader, fill_transcript, read_tracks
from .adapters._ytdlp import Extract, access_error, extract_info, options
from .adapters.bilibili import VIDEO_ID as BILIBILI_ID
from .adapters.bilibili import bilibili_target, fetch_bilibili_subtitles
from .adapters.douyin import POST_ID, _canonical, _post_parts
from .adapters.x import STATUS_PATH, FetchJSON, fetch_x_subtitles
from .adapters.youtube import VIDEO_ID as YOUTUBE_ID
from .adapters.youtube import TranscriptFetcher, canonical_youtube, fetch_youtube_subtitles, youtube_video_id
from .config import Settings
from .cookies import cookie_hint, with_cookie_access
from .schemas import ErrorInfo, Platform, TranscriptResult, TranscriptSegment
from .url_guard import (DOMAINS, MEDIA_LIMIT, URL_PATTERN, Resolver, UrlGuardError, classify_network_error,
                        exception_chain, resolve_redirects)

AudioDownloader = Callable[[str, Path, dict], Path]
AsrTranscriber = Callable[..., tuple[Iterable[TranscriptSegment], str | None]]
ID_HINT = "Provide a supported video link, a Bilibili BV/av ID, or a platform-prefixed ID such as yt:<id>."
ASR_HINT = "Install social-reader[asr] for local faster-whisper support."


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
    http_client: httpx.Client | None, resolver: Resolver | None, use_byo_cookie=False,
) -> tuple[str, str]:
    if platform == "youtube":
        video_id = youtube_video_id(url)
        return video_id, canonical_youtube(video_id)
    if platform == "bilibili":
        return bilibili_target(url, settings=settings, use_byo_cookie=use_byo_cookie,
                               http_client=http_client, resolver=resolver)
    if platform == "douyin":
        if urlsplit(url).hostname.removesuffix(".") == "v.douyin.com":
            url = short_link(url, "douyin", settings, http_client, resolver, resolve_redirects, DOMAINS["douyin"],
                             use_byo_cookie=use_byo_cookie)
            if detect_platform(url) != platform:
                raise UrlGuardError("unsupported_domain", "The short link did not lead to Douyin.")
        if post := _post_parts(url):
            kind, video_id = post
            return video_id, _canonical(kind, video_id)
    if platform == "x" and (match := STATUS_PATH.fullmatch(urlsplit(url).path)):
        handle, video_id = match.group("handle", "id")
        return video_id, f"https://x.com/{handle or 'i'}/status/{video_id}"
    raise UrlGuardError("invalid_input", ID_HINT)


def _needs_redirect_network(raw: str, settings: Settings, http_client, resolver, use_byo_cookie: bool) -> bool:
    candidate = _id_url(raw)
    match = URL_PATTERN.search(candidate)
    if not match:
        return False
    url = match.group(0).rstrip(".,;:!?)]}")
    host = (urlsplit(url).hostname or "").removesuffix(".").lower()
    platform = {"t.co": "x", "b23.tv": "bilibili", "v.douyin.com": "douyin"}.get(host)
    if not platform:
        return False
    if http_client is None and resolver is None and not use_byo_cookie:
        return not has_cached_lookup("redirect", url, settings, platform)
    return True


def _route(raw, result, settings, http_client, resolver, use_byo_cookie):
    emit = _needs_redirect_network(raw, settings, http_client, resolver, use_byo_cookie)
    with stage(result, "resolve_ms", emit_progress=emit):
        url = routed_url(_id_url(raw), settings=settings, http_client=http_client, resolver=resolver,
                         use_byo_cookie=use_byo_cookie)
        result.platform = detect_platform(url)
        result.id, result.canonical_url = _target(url, result.platform, settings, http_client, resolver, use_byo_cookie)


_stdout_lock = RLock()


@contextmanager
def _native_stdout_to_stderr():
    # Native libraries can write straight to fd 1, bypassing Python streams.
    with _stdout_lock:
        for stream in (sys.stdout, sys.stderr):
            with suppress(AttributeError, OSError, ValueError):
                stream.flush()
        saved = None
        try:
            with suppress(AttributeError, OSError, ValueError):
                os.fstat(2)
                saved = os.dup(1)
                os.dup2(2, 1)
            with redirect_stdout(sys.stderr):
                yield
        finally:
            if saved is not None:
                try:
                    os.dup2(saved, 1)
                finally:
                    os.close(saved)


_model_lock = Lock()
_AUDIO_FORMAT = "bestaudio[filesize<=256M]/bestaudio/best[height<=720]/best"
_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}(?:/[A-Za-z0-9][A-Za-z0-9_.-]{0,95})?")


def _download_audio(url: str, directory: Path, extract_options: dict, result):
    from .keyframes import _download_video

    # Minimal downloader implementations may support only a single format name.
    fmt = _AUDIO_FORMAT if hasattr(YoutubeDL, "build_format_selector") else "bestaudio"
    opts = extract_options | {"skip_download": False, "format": fmt, "fixup": "never", "max_filesize": MEDIA_LIMIT}
    return _download_video(url, directory, opts, result, YoutubeDL)


@lru_cache(maxsize=2)
def _model(name, device, compute_type):
    from faster_whisper import WhisperModel

    return WhisperModel(name, device=device, compute_type=compute_type)


def clear_asr_model_cache():
    with _model_lock:
        _model.cache_clear()


class _NoAudioTrackError(Exception):
    pass


def _no_audio(result):
    result.asr_status = "no_audio_track"
    result.error = ErrorInfo(code="no_transcript", message="The video has no audio track.",
                             hint="Use extract_keyframes (contact_sheet=true) or OCR to inspect on-screen text.")
    return result


def _decode_audio(audio, settings, *, probe_only=False):
    from .audio import AUDIO_INPUT_OPTIONS
    from .keyframes import _binary, _run

    ffmpeg = _binary("ffmpeg", settings.ffmpeg_path)
    if not ffmpeg:
        return None
    if not probe_only:
        try:
            import numpy as np
        except ImportError:
            probe_only = True
    output = ["-t", "0", "-f", "null", "-"] if probe_only else [
        "-ac", "1", "-ar", "16000", "-f", "f32le", "-fs", str(MEDIA_LIMIT), "pipe:1"]
    try:
        pcm = _run([ffmpeg, "-nostdin", "-v", "error", *AUDIO_INPUT_OPTIONS, "-i", str(audio.resolve()),
                    "-map", "0:a:0", *output], max(60.0, settings.timeout_sec * 2)).stdout
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or b"").decode("utf-8", errors="replace").lower()
        if any(msg in detail for msg in ("matches no streams", "does not contain any stream",
                                         "stream specifier 'a:0'", "no audio")):
            raise _NoAudioTrackError from exc
        if probe_only:
            return None
        raise
    if probe_only:
        return None
    if len(pcm) >= MEDIA_LIMIT:
        raise ValueError("Decoded audio exceeds the memory limit.")
    return np.frombuffer(pcm, dtype="<f4")


def _disable_asr_telemetry():
    for key in ("HF_HUB_DISABLE_TELEMETRY", "DO_NOT_TRACK", "ORT_DISABLE_TELEMETRY",
                "HF_HUB_DISABLE_PROGRESS_BARS"):
        os.environ.setdefault(key, "1")
    with _native_stdout_to_stderr(), suppress(Exception):
        import onnxruntime as ort

        ort.disable_telemetry_events()


def _speech_seconds(samples):
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    chunks = get_speech_timestamps(samples, VadOptions(speech_pad_ms=0))
    return sum(chunk["end"] - chunk["start"] for chunk in chunks) / 16000


def _accepts(func, **kwargs):
    try:
        signature(func).bind_partial(**kwargs)
        return True
    except (TypeError, ValueError):
        return False


def _asr_error(exc, result, settings):
    if isinstance(exc, UrlGuardError):
        return ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint, stage=exc.stage)
    causes = list(exception_chain(exc))
    detail = " ".join(f"{type(e).__module__} {e}" for e in causes).lower()
    if "socksio" in detail or "socks proxy" in detail:
        return ErrorInfo(code="asr_unavailable", message="SOCKS support is missing for model downloads.",
                         hint="Install socksio in the ASR environment.")
    if (re.search(r"\b(?:pyav|av)\b|decode_audio|audioresampler|audioframe", detail)
            or any(frame.f_code.co_name == "decode_audio" for e in causes for frame, _ in walk_tb(e.__traceback__))):
        return ErrorInfo(code="asr_unavailable", message="PyAV could not load or decode this media.",
                         hint="Install external ffmpeg on PATH or pin av<17 (e.g. av==16.0.1).")
    if isinstance(exc, ImportError):
        return ErrorInfo(code="asr_unavailable", message="Could not import the local ASR backend.", hint=ASR_HINT)
    error = classify_network_error(exc, label="Hugging Face", trust_env_proxy=settings.trust_env_proxy,
                                   use_system_certs=settings.use_system_certs)
    step = next(reversed(result.timings_ms), "import").removesuffix("_ms")
    if error.code == "timeout":
        error.stage = step
        return error
    if error.code != "upstream_error" or any(isinstance(e, (httpx.HTTPError, ConnectionError, TimeoutError))
                                             for e in causes) or "huggingface" in detail:
        error.message = f"Hugging Face model download failed ({error.code})."
        return error
    hint = {
        "decode": "Check the audio track, FFmpeg and the decoded PCM size limit (256 MiB).",
        "vad": "Check the faster-whisper installation and bundled Silero ONNX runtime.",
        "model_load": "Check model access, available memory, device and compute type.",
        "transcribe": "Check the language, audio format and available memory.",
    }.get(step, ASR_HINT)
    return ErrorInfo(code="upstream_error", message=f"Local ASR failed during {step} ({type(exc).__name__}).",
                     hint=hint)


def _segments(items):
    for item in items:
        if ((getattr(item, "compression_ratio", None) or 0) > 2.4
                or ((getattr(item, "no_speech_prob", None) or 0) >= 0.85
                    and (getattr(item, "avg_logprob", None) or 0) <= -1)):
            continue
        start = number(getattr(item, "start_sec", getattr(item, "start", None)))
        if start is not None and (caption := text(item.text)):
            yield TranscriptSegment(start_sec=start, end_sec=getattr(item, "end_sec", getattr(item, "end", None)),
                                    text=caption)


@_native_stdout_to_stderr()
def _recognize(audio, result, settings, language, custom):
    try:
        if custom:
            with stage(result, "transcribe_ms"):
                kwargs = {"language": language} if _accepts(custom, language=language) else {}
                items, language = custom(audio, settings, **kwargs)
                segments = list(_segments(items))
        else:
            with stage(result, "decode_ms"):
                samples = _decode_audio(audio, settings)
            if samples is not None:
                result.duration_sec = result.media_duration_sec = len(samples) / 16000
                with stage(result, "vad_ms"):
                    if (not len(samples) or max(abs(samples.min()), abs(samples.max())) < 1e-4
                            or _speech_seconds(samples) < 0.5):
                        result.asr_status = "no_speech_vad"
                        result.error = ErrorInfo(
                            code="no_transcript",
                            message="No speech was detected in the audio track (skipped local ASR after VAD).",
                            hint="The audio appears to contain only music, ambient sound, or silence. "
                                 "Use extract_keyframes (contact_sheet=true) or OCR to inspect on-screen text.",
                        )
                        return result
            with stage(result, "model_load_ms"), _model_lock:
                model = _model(settings.asr_model, settings.asr_device, settings.asr_compute_type)
            with stage(result, "transcribe_ms"):
                opts = dict(language=language, vad_filter=True, condition_on_previous_text=False)
                items, info = model.transcribe(samples if samples is not None else str(audio),
                                               **(opts if _accepts(model.transcribe, **opts) else {}))
                language = info.language
                if samples is None:
                    result.duration_sec = result.media_duration_sec = number(getattr(info, "duration", None))
                segments = list(_segments(items))
    except _NoAudioTrackError:
        return _no_audio(result)
    except Exception as exc:
        result.error = _asr_error(exc, result, settings)
        return result
    if not segments:
        result.error = ErrorInfo(code="no_transcript", message="Local speech recognition found no reliable speech.",
                                 hint="Use extract_keyframes with contact_sheet=true or OCR.")
        return result
    return fill_transcript(result, language, segments, local=True)


@timed
def get_transcript(
    url_or_id: str, *, prefer_subtitles: bool = True, languages: list[str] | None = None,
    allow_local_asr: bool = False, use_byo_cookie: bool = False, settings: Settings | None = None,
    http_client: httpx.Client | None = None, resolver: Resolver | None = None,
    transcript_fetcher: TranscriptFetcher | None = None, ytdlp_extract: Extract | None = None,
    subtitle_downloader: SubtitleDownloader | None = None,
    audio_downloader: AudioDownloader | None = None, asr_transcriber: AsrTranscriber | None = None,
    prefer_muxed: bool = False, x_fetch_json: FetchJSON | None = None, asr_model: str | None = None,
) -> TranscriptResult:
    result = TranscriptResult(ok=False, platform="unknown")
    try:
        settings = settings or Settings.from_env()
        if asr_model is not None:
            if (not isinstance(asr_model, str) or not _MODEL_NAME.fullmatch(asr_model) or ".." in asr_model
                    or any(part.endswith((".", "-")) for part in asr_model.split("/"))):
                raise UrlGuardError("invalid_input", "Provide a model name or org/repo identifier.")
            settings = replace(settings, asr_model=asr_model)
        raw = url_or_id.strip()
        local = None
        if allow_local_asr and _id_url(raw) == raw and not URL_PATTERN.search(raw):
            from .keyframes import _local_path

            local = _local_path(url_or_id)
            if not local.is_file():
                raise UrlGuardError("not_found", "Provide an existing local media file.")
            platform = result.platform = "local"
            prefer_subtitles = False
        else:
            _route(raw, result, settings, http_client, resolver, use_byo_cookie)
            platform, video_id, canonical_url = result.platform, result.id, result.canonical_url
    except UrlGuardError as exc:
        result.error = ErrorInfo(
            code=exc.code, message=exc.message, hint=exc.hint or (ID_HINT if exc.code == "invalid_input" else None),
        )
        return result
    except (OSError, RuntimeError, ValueError):
        result.error = ErrorInfo(code="upstream_error", message="Could not load settings or open the media path.")
        return result

    if not local and use_byo_cookie and not getattr(settings, f"{platform}_cookies_file", None):
        result.error = ErrorInfo(code="auth_required", message="This request requires a local cookie file.",
                                 hint=cookie_hint(platform))
        return result

    if prefer_subtitles:
        routing_ms = result.timings_ms["resolve_ms"]
        started = perf_counter()
        progress("subtitles start")

        def record_timings(target):
            resolve_ms = result.timings_ms["resolve_ms"]
            target.timings_ms["resolve_ms"] = resolve_ms
            elapsed_ms = round((perf_counter() - started) * 1000)
            target.timings_ms["subtitles_ms"] = max(0, elapsed_ms - (resolve_ms - routing_ms))
            code = target.error.code if target.error else "no_transcript"
            target.subtitle_status = "ok" if target.ok else ("no_public_subtitles" if code == "no_transcript" else code)
            if target.error and code == "timeout":
                target.error.stage = "subtitles"
            progress(f"subtitles done {elapsed_ms}ms {target.subtitle_status}")

        if platform == "youtube":
            target = fetch_youtube_subtitles(
                video_id, languages=languages, settings=settings, use_byo_cookie=use_byo_cookie, transcript_fetcher=transcript_fetcher,
                ytdlp_extract=ytdlp_extract, subtitle_downloader=subtitle_downloader,
                http_client=http_client, resolver=resolver,
            )
        elif platform == "bilibili":
            target = fetch_bilibili_subtitles(
                canonical_url, languages=languages, settings=settings, use_byo_cookie=use_byo_cookie, ytdlp_extract=ytdlp_extract,
                subtitle_downloader=subtitle_downloader, http_client=http_client, resolver=resolver,
            )
        elif platform == "x":
            fx_result = None
            if not use_byo_cookie and (ytdlp_extract is None or x_fetch_json is not None):
                fx_result = fetch_x_subtitles(
                    canonical_url, languages=languages, settings=settings, fetch_json=x_fetch_json, timing_result=result,
                    http_client=http_client, resolver=resolver, subtitle_downloader=subtitle_downloader,
                )
                if fx_result is not None and (fx_result.ok or (fx_result.error and fx_result.error.code == "ssrf_blocked")):
                    record_timings(fx_result)
                    return fx_result
            if fx_result is not None and fx_result.error and fx_result.error.code == "no_transcript" and ytdlp_extract is None:
                target = fx_result
            else:
                if fx_result and fx_result.error and fx_result.error.code != "no_transcript":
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

                target = with_cookie_access(platform, settings, use_byo_cookie, result, x_tracks)
        else:
            result.warnings.append("The Douyin adapter does not expose public subtitle tracks.")
            target = result
        record_timings(target)
        result = target
        if result.ok or (result.error and (
            result.error.code in {"ssrf_blocked", "tls_error", "rate_limited", "not_found"} or
            (result.error.code == "auth_required" and "subtitle" not in result.error.message.lower())
        )):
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

    result.asr_status = "attempted"
    if asr_transcriber is None:
        try:
            with stage(result, "import_ms"), _native_stdout_to_stderr():
                _disable_asr_telemetry()
                from faster_whisper import WhisperModel  # noqa: F401 - fail before media download
        except Exception as exc:
            result.error = _asr_error(exc, result, settings)
            if local and result.error.code != "timeout":
                try:
                    with stage(result, "decode_ms"), suppress(OSError, subprocess.CalledProcessError):
                        _decode_audio(local, settings, probe_only=True)
                except _NoAudioTrackError:
                    return _no_audio(result)
                except UrlGuardError as timeout:
                    result.error = _asr_error(timeout, result, settings)
            return result

    preferred = next((tag.strip() for tag in languages or [] if tag.strip()), "")
    language = re.split("[-_]", preferred.lower())[0] or None

    def recognize(audio):
        return _recognize(audio, result, settings, language, asr_transcriber)

    if local:
        return recognize(local)
    from .keyframes import _remote_media

    try:
        muxed = prefer_muxed and platform in {"x", "youtube", "bilibili"} and not audio_downloader
        return _remote_media(result, settings, use_byo_cookie or result.auth_mode_used == "byo_cookie",
                             http_client, resolver, audio_downloader, "video" if muxed else "audio", recognize,
                             asr_download=None if muxed else _download_audio, x_fetch_json=x_fetch_json)
    except UrlGuardError as exc:
        result.error = ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint, stage=exc.stage)
    except Exception as exc:
        result.error = _asr_error(exc, result, settings)
    return result
