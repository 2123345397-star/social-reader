import os
import re
import subprocess
from collections.abc import Callable, Iterable
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import replace
from functools import lru_cache
from importlib.util import find_spec
from inspect import signature
from pathlib import Path
from tempfile import gettempdir
from threading import Lock
from time import perf_counter, sleep
from traceback import walk_tb
from urllib.parse import urlsplit

import httpx
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError, ExtractorError

from ._native import _disable_asr_telemetry, _native_stdout_to_stderr
from ._deadline import progress, remaining, run_with_timeout
from ._media_cache import has_cached_lookup, short_link, stage, timed
from .adapters import detect_platform, routed_url
from .adapters._fields import number, text
from .adapters._subtitles import DEFAULT_LANGUAGES, SubtitleDownloader, fill_transcript, read_tracks
from .adapters._ytdlp import Extract, access_error, extract_info, options
from .adapters.bilibili import VIDEO_ID as BILIBILI_ID
from .adapters.bilibili import bilibili_target, fetch_bilibili_subtitles
from .adapters.douyin import POST_ID, _canonical, _post_parts
from .adapters.instagram import SHORTCODE_RE as INSTAGRAM_ID, instagram_target
from .adapters.x import STATUS_PATH, FetchJSON, fetch_x_subtitles, parse_x_post_path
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
    if prefix in {"ig", "instagram"} and INSTAGRAM_ID.fullmatch(video_id):
        return f"https://www.instagram.com/p/{video_id}/"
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
    if platform == "instagram":
        return instagram_target(url, settings=settings, http_client=http_client, resolver=resolver,
                                use_byo_cookie=use_byo_cookie)
    if platform == "douyin":
        if urlsplit(url).hostname.removesuffix(".") == "v.douyin.com":
            url = short_link(url, "douyin", settings, http_client, resolver, resolve_redirects, DOMAINS["douyin"],
                             use_byo_cookie=use_byo_cookie)
            if detect_platform(url) != platform:
                raise UrlGuardError("unsupported_domain", "The short link did not lead to Douyin.")
        if post := _post_parts(url):
            kind, video_id = post
            return video_id, _canonical(kind, video_id)
    if platform == "x" and (parsed := parse_x_post_path(urlsplit(url).path)):
        handle, video_id, is_article_path = parsed
        canonical = (
            f"https://x.com/i/article/{video_id}"
            if is_article_path and handle is None
            else f"https://x.com/{handle or 'i'}/status/{video_id}"
        )
        return video_id, canonical
    raise UrlGuardError("invalid_input", ID_HINT)


def _needs_redirect_network(raw: str, settings: Settings, http_client, resolver, use_byo_cookie: bool) -> bool:
    candidate = _id_url(raw)
    match = URL_PATTERN.search(candidate)
    if not match:
        return False
    url = match.group(0).rstrip(".,;:!?)]}")
    parts = urlsplit(url)
    host = (parts.hostname or "").removesuffix(".").lower()
    platform = {"t.co": "x", "b23.tv": "bilibili", "v.douyin.com": "douyin"}.get(host)
    if not platform and (
        host == "instagr.am" or host.endswith(".instagr.am")
        or ((host == "instagram.com" or host.endswith(".instagram.com"))
            and (parts.path or "").lower().startswith("/share/"))
    ):
        platform = "instagram"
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


_model_lock = Lock()
_AUDIO_FORMAT = "bestaudio[filesize<={mb}M]/bestaudio/best[height<={height}]"
_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}(?:/[A-Za-z0-9][A-Za-z0-9_.-]{0,95})?")
_SIMPLIFIED_ZH_PROMPT = "以下是简体中文内容。"
_MODEL_SIZE_HINT = {
    "tiny": "~75 MB", "base": "~142 MB", "small": "~466 MB",
    "medium": "~1.5 GB", "large-v3": "~3.1 GB", "large-v3-turbo": "~1.6 GB",
}


def _effective_cpu_threads(configured: int = 0, concurrent: int = 1) -> int:
    if configured > 0:
        return configured
    cpus = float(os.cpu_count() or 2)
    try:
        raw = Path("/sys/fs/cgroup/cpu.max").read_text(encoding="utf-8").strip().split()
        if len(raw) == 2 and raw[0] != "max" and int(raw[1]) > 0:
            cpus = min(cpus, int(raw[0]) / int(raw[1]))
    except (OSError, ValueError):
        try:
            quota = int(Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us").read_text(encoding="utf-8").strip())
            period = int(Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us").read_text(encoding="utf-8").strip())
            if quota > 0 and period > 0:
                cpus = min(cpus, quota / period)
        except (OSError, ValueError):
            pass
    return max(1, min(4, int(cpus / concurrent)))


@contextmanager
def _asr_slot(limit):
    directory = Path(gettempdir()) / "social-reader" / "asr-locks"
    directory.mkdir(parents=True, exist_ok=True)
    while True:
        remaining()
        for i in range(limit):
            with (directory / f"slot-{i}.lock").open("a+b") as slot:
                slot.seek(0)
                try:
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(slot.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except (BlockingIOError, PermissionError):
                    continue
                yield
                return
        sleep(remaining(0.05))


def _is_simplified_chinese(preferred_tag: str) -> bool:
    return preferred_tag.strip().lower().replace("_", "-") in {"zh", "zh-cn", "zh-hans", "zh-sg"}


def _download_audio(url: str, directory: Path, extract_options: dict, result, *, max_height=720):
    from .keyframes import _download_video

    # Minimal downloader implementations may support only a single format name.
    limit = min(MEDIA_LIMIT, extract_options.get("max_filesize", MEDIA_LIMIT))
    fmt = _AUDIO_FORMAT.format(mb=limit // 1024**2, height=max_height)
    if not hasattr(YoutubeDL, "build_format_selector"):
        fmt = "bestaudio"
    opts = extract_options | {"skip_download": False, "format": fmt, "fixup": "never", "max_filesize": limit}
    return _download_video(url, directory, opts, result, YoutubeDL)


@lru_cache(maxsize=2)
def _model(name, device, compute_type, cpu_threads=0):
    from faster_whisper import WhisperModel

    extra = {"cpu_threads": cpu_threads} if cpu_threads > 0 and _accepts(WhisperModel, cpu_threads=cpu_threads) else {}
    return WhisperModel(name, device=device, compute_type=compute_type, **extra)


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


def _speech_seconds(samples):
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    chunks = get_speech_timestamps(samples, VadOptions(speech_pad_ms=0))
    intervals = _merged((c["start"] / 16000, c["end"] / 16000) for c in chunks)
    return sum(b - a for a, b in intervals), intervals


def _merged(intervals):
    merged = []
    for start, end in sorted(intervals):
        start = max(0, start)
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _coverage(segments, vad, speech_sec, duration):
    if not duration or duration <= 0:
        return {"segment_coverage_ratio": None, "effective_speech_coverage_ratio": None}
    spans = _merged((s.start_sec, min(duration, s.end_sec)) for s in segments if s.end_sec is not None)
    covered = sum(b - a for a, b in spans)
    metrics = {"segment_coverage_ratio": round(covered / duration, 3), "effective_speech_coverage_ratio": None}
    if vad is not None:
        overlap = 0.0
        i = 0
        for a, b in vad:
            while i < len(spans) and spans[i][0] < b:
                start, end = spans[i]
                overlap += max(0, min(b, end) - max(a, start))
                if end > b:
                    break
                i += 1
        metrics.update(effective_speech_coverage_method="interval_intersection",
                       speech_overlap_seconds=round(overlap, 2),
                       vad_speech_overlap_ratio=round(overlap / speech_sec, 3) if speech_sec else None,
                       effective_speech_coverage_ratio=round(overlap / duration, 3))
    elif speech_sec is not None:
        metrics.update(effective_speech_coverage_method="upper_bound_estimate",
                       effective_speech_coverage_ratio=round(min(speech_sec, covered) / duration, 3))
    return metrics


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
    step = next(reversed(result.timings_ms), "import").removesuffix("_ms")
    is_hf_stage = step in {"model_load", "import"} or "huggingface" in detail
    label = "Hugging Face" if is_hf_stage else step
    error = classify_network_error(exc, label=label, trust_env_proxy=settings.trust_env_proxy,
                                   use_system_certs=settings.use_system_certs)
    error.stage = error.stage or step
    if error.code == "timeout":
        return error
    has_net_cause = any(isinstance(e, (httpx.HTTPError, ConnectionError, TimeoutError)) for e in causes)
    if is_hf_stage and (error.code != "upstream_error" or has_net_cause or "huggingface" in detail):
        error.message = f"Hugging Face model download failed ({error.code})."
        return error
    if not is_hf_stage and (error.code != "upstream_error" or has_net_cause):
        error.message = f"Media {step} failed ({error.code}: {type(exc).__name__})."
        return error
    hint = {
        "decode": "Check the audio track, FFmpeg and the decoded PCM size limit (256 MiB).",
        "vad": "Check the faster-whisper installation and bundled Silero ONNX runtime.",
        "model_load": "Check model access, available memory, device and compute type.",
        "transcribe": "Check the language, audio format and available memory.",
    }.get(step, ASR_HINT)
    return ErrorInfo(code="upstream_error", message=f"Local ASR failed during {step} ({type(exc).__name__}).",
                     hint=hint)


_REPEAT_CHAR_RE = re.compile(r"([^\s，。,.!！?？]{1,4})(?:[\s，,、]*\1){5,}")
_REPEAT_WORD_RE = re.compile(r"\b(\w+(?:\s+\w+){0,2})(?:[\s,.;:!?]+\1){5,}\b", re.I)


def _trim_repetition(caption: str) -> tuple[str, bool]:
    for pattern in (_REPEAT_WORD_RE, _REPEAT_CHAR_RE):
        match = pattern.search(caption)
        if match:
            prefix = caption[:match.start()].rstrip(" ，,、;；")
            unit = match.group(1).strip()
            if not prefix:
                return "", True
            # Keep one occurrence of a short CJK token if the prefix leads directly into it (e.g. "碗中放鸡 鸡 鸡...").
            if pattern is _REPEAT_CHAR_RE and len(unit) <= 2 and not prefix.endswith(unit):
                return f"{prefix}{unit}".strip(), True
            return prefix.strip(), True
    return caption, False


def _segments(items, *, flags: dict | None = None):
    for item in items:
        if ((getattr(item, "compression_ratio", None) or 0) > 2.4
                or ((getattr(item, "no_speech_prob", None) or 0) >= 0.85
                    and (getattr(item, "avg_logprob", None) or 0) <= -1)):
            continue
        start = number(getattr(item, "start_sec", getattr(item, "start", None)))
        if start is not None and (caption := text(item.text)):
            cleaned, repeated = _trim_repetition(caption)
            if repeated and flags is not None:
                flags["repetition_detected"] = True
            if cleaned:
                yield TranscriptSegment(start_sec=start, end_sec=getattr(item, "end_sec", getattr(item, "end", None)),
                                        text=cleaned)


@_native_stdout_to_stderr()
def _recognize(audio, result, settings, language, custom, *, simplified_zh: bool = False, report=None):
    @contextmanager
    def step(name):
        if report:
            report(name)
        with stage(result, name + "_ms"):
            yield
        if report:
            report(name, done=True)

    try:
        if custom:
            with step("transcribe"):
                kwargs = {"language": language} if _accepts(custom, language=language) else {}
                items, language = custom(audio, settings, **kwargs)
                segments = list(_segments(items))
        else:
            with step("decode"):
                samples = _decode_audio(audio, settings)
            vad = None
            speech_sec: float | None = None
            if samples is not None:
                result.duration_sec = result.media_duration_sec = len(samples) / 16000
                with step("vad"):
                    if not len(samples) or max(abs(samples.min()), abs(samples.max())) < 1e-4:
                        speech_sec = 0.0
                    else:
                        detected = _speech_seconds(samples)
                        if isinstance(detected, tuple):
                            speech_sec, vad = detected
                        else:
                            speech_sec = detected
                    if speech_sec < 0.5:
                        dur = result.media_duration_sec or result.duration_sec
                        result.asr_status = "no_speech_vad"
                        result.asr_metrics = {
                            "model": settings.asr_model,
                            "audio_duration_sec": round(dur, 2) if dur else None,
                            "speech_seconds": round(speech_sec, 2),
                            "speech_ratio": round(speech_sec / dur, 3) if dur and dur > 0 else None,
                            "asr_skipped_reason": "no_speech_vad",
                            "model_confidence": "none",
                            "quality": "none",
                        }
                        result.error = ErrorInfo(
                            code="no_transcript",
                            message="No speech was detected in the audio track (skipped local ASR after VAD).",
                            hint="The audio appears to contain only music, ambient sound, or silence. "
                                 "Use extract_keyframes (contact_sheet=true) or OCR to inspect on-screen text.",
                        )
                        return result
            cpu_threads = _effective_cpu_threads(settings.asr_cpu_threads, settings.asr_max_concurrent)
            with ExitStack() as stack:
                with step("asr_queue"):
                    stack.enter_context(_asr_slot(settings.asr_max_concurrent))
                queue_wait_ms = result.timings_ms["asr_queue_ms"]
                if _model.cache_info().currsize == 0:
                    approx = _MODEL_SIZE_HINT.get(settings.asr_model, "model weights")
                    progress(f"model_load note: loading {settings.asr_model} (first run may download {approx} from Hugging Face)")
                with step("model_load"), _model_lock:
                    hits_before = _model.cache_info().hits
                    model = _model(settings.asr_model, settings.asr_device, settings.asr_compute_type, cpu_threads)
                    model_cache_hit = _model.cache_info().hits > hits_before
                logprobs: list[float] = []
                no_speech_probs: list[float] = []
                with step("transcribe"):
                    opts: dict = dict(language=language, vad_filter=True, condition_on_previous_text=False)
                    if simplified_zh and _accepts(model.transcribe, initial_prompt=_SIMPLIFIED_ZH_PROMPT):
                        opts["initial_prompt"] = _SIMPLIFIED_ZH_PROMPT
                    items, info = model.transcribe(samples if samples is not None else str(audio),
                                                   **(opts if _accepts(model.transcribe, **opts) else {}))
                    language = info.language
                    if samples is None:
                        result.duration_sec = result.media_duration_sec = number(getattr(info, "duration", None))
                    raw_items = list(items)
                    for raw_item in raw_items:
                        if isinstance(lp := getattr(raw_item, "avg_logprob", None), (int, float)):
                            logprobs.append(float(lp))
                        if isinstance(nsp := getattr(raw_item, "no_speech_prob", None), (int, float)):
                            no_speech_probs.append(float(nsp))
                    rep_flags: dict[str, bool] = {}
                    segments = list(_segments(raw_items, flags=rep_flags))
                dur = result.media_duration_sec or result.duration_sec
                t_ms = result.timings_ms.get("transcribe_ms", 0)
                avg_lp = round(sum(logprobs) / len(logprobs), 3) if logprobs else None
                avg_nsp = round(sum(no_speech_probs) / len(no_speech_probs), 3) if no_speech_probs else None
                rep_detected = bool(rep_flags.get("repetition_detected"))
                quality = ("none" if not segments else
                           "low" if rep_detected or avg_lp is None or avg_lp < -0.7 else
                           "medium" if avg_lp < -0.4 else "high")
                result.asr_metrics = {
                    "model": settings.asr_model,
                    "model_cache_hit": model_cache_hit,
                    "cpu_threads": cpu_threads,
                    "queue_wait_ms": queue_wait_ms,
                    "audio_duration_sec": round(dur, 2) if dur else None,
                    "speech_seconds": round(speech_sec, 2) if speech_sec is not None else None,
                    "speech_ratio": round(speech_sec / dur, 3) if speech_sec is not None and dur and dur > 0 else None,
                    **_coverage(segments, vad, speech_sec, dur),
                    "accuracy_verified": False,
                    "transcribe_ms": t_ms,
                    "rtf": round((t_ms / 1000.0) / dur, 3) if dur and dur > 0 else None,
                    "avg_logprob": avg_lp,
                    "avg_no_speech_prob": avg_nsp,
                    "repetition_detected": rep_detected,
                    "model_confidence": quality,
                    "quality": quality,
                    "confidence_note": "avg_logprob reflects internal model confidence, not transcription accuracy.",
                    **({"model_hint": "tiny model prioritizes speed and may misrecognize domain terms; use --asr-model base or small for higher accuracy."}
                       if settings.asr_model == "tiny" else {}),
                }
                if rep_detected:
                    result.warnings.append(
                        "Whisper repetition hallucination detected and truncated; model confidence downgraded to low."
                    )
                elif quality == "low":
                    result.warnings.append(
                        f"Local ASR model confidence is low (model={settings.asr_model}, avg_logprob={avg_lp}); "
                        "consider --asr-model base/small or cross-checking on-screen OCR."
                    )
    except _NoAudioTrackError:
        return _no_audio(result)
    except Exception as exc:
        result.error = _asr_error(exc, result, settings)
        return result
    if not segments:
        result.error = ErrorInfo(code="no_transcript", message="Local speech recognition found no reliable speech.",
                                 hint="Use extract_keyframes with contact_sheet=true or OCR.")
        return result
    result.asr_status = "ok"
    return fill_transcript(result, language, segments, local=True)


@timed
def get_transcript(
    url_or_id: str, *, prefer_subtitles: bool = True, languages: list[str] | None = None,
    allow_local_asr: bool = False, use_byo_cookie: bool = False, settings: Settings | None = None,
    http_client: httpx.Client | None = None, resolver: Resolver | None = None,
    transcript_fetcher: TranscriptFetcher | None = None, ytdlp_extract: Extract | None = None,
    subtitle_downloader: SubtitleDownloader | None = None,
    audio_downloader: AudioDownloader | None = None, asr_transcriber: AsrTranscriber | None = None,
    _state=None, prefer_muxed: bool = False, x_fetch_json: FetchJSON | None = None, asr_model: str | None = None,
) -> TranscriptResult:
    result = TranscriptResult(ok=False, platform="unknown")
    if _state:
        _state.result = result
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

    sub_fallback_code: str | None = None
    sub_warning_start = len(result.warnings)
    if prefer_subtitles:
        if _state:
            _state.stage = "subtitles"
        routing_ms = result.timings_ms["resolve_ms"]
        started = perf_counter()
        progress("subtitles start")

        sub_timings: dict[str, int] = {}

        def record_timings(target):
            resolve_ms = result.timings_ms["resolve_ms"]
            target.timings_ms["resolve_ms"] = resolve_ms
            if "queue_wait_ms" in sub_timings:
                target.timings_ms["subtitles_queue_ms"] = sub_timings["queue_wait_ms"]
            if "worker_run_ms" in sub_timings:
                target.timings_ms["subtitles_worker_wait_ms"] = sub_timings["worker_run_ms"]
            elapsed_ms = round((perf_counter() - started) * 1000)
            target.timings_ms["subtitles_ms"] = max(0, elapsed_ms - (resolve_ms - routing_ms))
            code = target.error.code if target.error else "no_transcript"
            target.subtitle_status = "ok" if target.ok else ("no_public_subtitles" if code == "no_transcript" else code)
            if target.error and code == "timeout":
                target.error.stage = "subtitles"
                target.timeout_stage = "subtitles"
            progress(f"subtitles done {elapsed_ms}ms {target.subtitle_status}")

        def lookup_subtitles():
            if platform == "youtube":
                return fetch_youtube_subtitles(
                    video_id, languages=languages, settings=settings, use_byo_cookie=use_byo_cookie, transcript_fetcher=transcript_fetcher,
                    ytdlp_extract=ytdlp_extract, subtitle_downloader=subtitle_downloader,
                    http_client=http_client, resolver=resolver,
                )
            if platform == "bilibili":
                return fetch_bilibili_subtitles(
                    canonical_url, languages=languages, settings=settings, use_byo_cookie=use_byo_cookie, ytdlp_extract=ytdlp_extract,
                    subtitle_downloader=subtitle_downloader, http_client=http_client, resolver=resolver,
                )
            if platform == "x":
                fx_result = None
                if not use_byo_cookie and (ytdlp_extract is None or x_fetch_json is not None):
                    fx_result = fetch_x_subtitles(
                        canonical_url, languages=languages, settings=settings, fetch_json=x_fetch_json, timing_result=result,
                        http_client=http_client, resolver=resolver, subtitle_downloader=subtitle_downloader,
                    )
                    if fx_result is not None and (
                        fx_result.ok
                        or (fx_result.error and (
                            fx_result.error.code == "ssrf_blocked"
                            or (fx_result.error.code == "not_found" and "/article/" in (fx_result.canonical_url or ""))
                        ))
                    ):
                        return fx_result
                if fx_result is not None and fx_result.error and fx_result.error.code == "no_transcript" and (
                    ytdlp_extract is None or fx_result.error.hint is not None
                ):
                    return fx_result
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
                        result.error = ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint, stage=exc.stage)
                        return result
                    except (DownloadError, ExtractorError, OSError, ValueError) as exc:
                        result.error = access_error(exc, platform, settings)
                        return result

                return with_cookie_access(platform, settings, use_byo_cookie, result, x_tracks)
            if platform == "instagram":
                result.warnings.append("The Instagram adapter does not expose public subtitle tracks.")
                return result
            result.warnings.append("The Douyin adapter does not expose public subtitle tracks.")
            return result

        try:
            target = run_with_timeout(lookup_subtitles, settings.subtitles_timeout_sec, "subtitles", timings=sub_timings)
        except UrlGuardError as exc:
            result.ok = False
            result.error = ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint, stage=exc.stage or "subtitles")
            target = result
        record_timings(target)
        result = target
        if _state:
            _state.result = result
        if result.ok or (result.error and (
            result.error.code in {"ssrf_blocked", "tls_error", "rate_limited", "not_found"} or
            (result.error.code == "auth_required" and "subtitle" not in result.error.message.lower())
        )):
            return result
        if not allow_local_asr and result.error and result.error.code != "no_transcript":
            return result
        if result.error and result.error.code != "no_transcript":
            sub_fallback_code = result.error.code
            sub_warning_start = len(result.warnings)
            result.warnings.extend(filter(None, [result.error.message, result.error.hint]))

    if not allow_local_asr:
        if not (result.error and result.error.code == "no_transcript" and result.error.hint):
            if platform == "douyin" and "/note/" in (result.canonical_url or ""):
                hint = (
                    "Douyin /note/ links are usually image/text notes; use social-reader read or resolve instead. "
                    f"If this link is a video, set allow_local_asr=True to transcribe audio locally. {ASR_HINT}"
                )
            else:
                hint = f"Set allow_local_asr=True to transcribe audio locally. {ASR_HINT}"
            result.error = ErrorInfo(
                code="no_transcript",
                message="No usable public subtitles were found." if prefer_subtitles else "Subtitles were skipped.",
                hint=hint,
            )
        if use_byo_cookie and (not prefer_subtitles or platform in {"douyin", "instagram"}):
            return with_cookie_access(platform, settings, True, result, lambda _: result)
        return result

    result.asr_status = "attempted"
    if asr_transcriber is None:
        try:
            if _state:
                _state.stage = "decode" if local else "download"
                if find_spec("faster_whisper") is None:
                    raise ImportError
            else:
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
    simplified_zh = _is_simplified_chinese(preferred)

    def recognize(audio):
        if _state and asr_transcriber is None:
            out = _state.recognize(audio, settings, language, simplified_zh)
        else:
            out = _recognize(audio, result, settings, language, asr_transcriber, simplified_zh=simplified_zh)
        if out.ok and out.source == "local_asr" and sub_fallback_code:
            out.warnings[sub_warning_start:] = [
                f"Public subtitles were unavailable ({sub_fallback_code}); transcribed locally via ASR (no cookies needed)."
            ]
            out.timeout_stage = None
        return out

    if local:
        return recognize(local)
    from .keyframes import _remote_media
    from ._media_cache import has_cached_media

    try:
        muxed = prefer_muxed and platform in {"x", "youtube", "bilibili", "instagram"} and not audio_downloader
        if muxed and not use_byo_cookie and has_cached_media(result, settings, "audio"):
            muxed = False
        return _remote_media(result, settings, use_byo_cookie or result.auth_mode_used == "byo_cookie",
                             http_client, resolver, audio_downloader, "video" if muxed else "audio", recognize,
                             asr_download=None if muxed else _download_audio, x_fetch_json=x_fetch_json,
                             compare_tracks=muxed)
    except UrlGuardError as exc:
        result.error = ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint, stage=exc.stage)
    except Exception as exc:
        result.error = _asr_error(exc, result, settings)
    return result
