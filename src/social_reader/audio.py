import array
import math
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import httpx
from yt_dlp.utils import DownloadError, ExtractorError

from .adapters import detect_platform, routed_url
from .adapters._ytdlp import access_error, options
from .adapters.douyin import download_douyin_video, resolve_douyin
from .adapters.x import download_x_video, resolve_x
from .config import Settings
from .cookies import with_cookie_access
from .keyframes import (
    VIDEO_FORMAT,
    DurationProber,
    VideoDownloader,
    _binary,
    _download_video,
    _duration,
    _local_path,
    _run,
    _time_bound,
)
from .schemas import AudioAnalysis, AudioResult, ErrorInfo, SyncEvent
from .transcript import _id_url, _target
from .url_guard import MEDIA_LIMIT, URL_PATTERN, Resolver, UrlGuardError

Mp3Extractor = Callable[[str, Path, Path, float | None, float | None, float], None]
PcmDecoder = Callable[[str, Path, float | None, float | None, float], bytes]
SceneDetector = Callable[[str, Path, float | None, float | None, float], list[float]]

AUDIO_INPUT_OPTIONS = [
    "-protocol_whitelist", "file",
    "-format_whitelist", "mov,matroska,webm,avi,mpeg,mpegts,flv,ogg,asf,h264,hevc,m4v,mjpeg,mp3,wav,flac,aac,m4a",
]
AUDIO_ONLY_FORMAT = "bestaudio/best"
MAX_ANALYSIS_SEC = 180.0
ON_BEAT_TOLERANCE_SEC = 0.15
MAX_AUDIO_EMBED_BYTES = 5 * 1024 * 1024
PTS_TIME_RE = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")


def _extract_mp3(
    ffmpeg: str, source: Path, output: Path, start_sec: float | None, duration_sec: float | None, timeout: float,
) -> None:
    args = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error"]
    if start_sec is not None:
        args += ["-ss", f"{start_sec:.3f}"]
    args += [*AUDIO_INPUT_OPTIONS, "-i", str(source.resolve())]
    if duration_sec is not None:
        args += ["-t", f"{duration_sec:.3f}"]
    args += ["-vn", "-ac", "1", "-ar", "22050", "-c:a", "libmp3lame", "-b:a", "64k", "-y", str(output)]
    _run(args, timeout)


def _decode_pcm(
    ffmpeg: str, source: Path, start_sec: float | None, duration_sec: float | None, timeout: float,
) -> bytes:
    args = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error"]
    if start_sec is not None:
        args += ["-ss", f"{start_sec:.3f}"]
    args += [*AUDIO_INPUT_OPTIONS, "-i", str(source.resolve())]
    cap = min(duration_sec, MAX_ANALYSIS_SEC) if duration_sec is not None else MAX_ANALYSIS_SEC
    args += ["-t", f"{cap:.3f}", "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1"]
    completed = _run(args, timeout)
    return completed.stdout


def _detect_scene_cuts(
    ffmpeg: str, source: Path, start_sec: float | None, duration_sec: float | None, timeout: float,
) -> list[float]:
    args = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "info"]
    if start_sec is not None:
        args += ["-ss", f"{start_sec:.3f}"]
    args += [*AUDIO_INPUT_OPTIONS, "-i", str(source.resolve())]
    cap = min(duration_sec, MAX_ANALYSIS_SEC) if duration_sec is not None else MAX_ANALYSIS_SEC
    args += ["-t", f"{cap:.3f}", "-vf", "select='gt(scene,0.18)',showinfo", "-an", "-f", "null", "-"]
    try:
        completed = subprocess.run(
            args, shell=False, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    stderr = completed.stderr.decode("utf-8", errors="replace")
    base = start_sec or 0.0
    cuts: list[float] = []
    for raw in PTS_TIME_RE.findall(stderr):
        ts = round(base + float(raw), 3)
        if not cuts or ts - cuts[-1] >= 0.25:
            cuts.append(ts)
    return cuts[:200]


def _estimate_bpm(beats: list[float]) -> float | None:
    if len(beats) < 3:
        return None
    bins: dict[int, float] = {}
    for i in range(len(beats) - 1):
        for step in (1, 2):
            if i + step >= len(beats):
                break
            dt = beats[i + step] - beats[i]
            if dt <= 0.15 or dt > 2.5:
                continue
            bpm = 60.0 / dt
            while bpm < 75.0:
                bpm *= 2.0
            while bpm > 165.0:
                bpm /= 2.0
            bucket = int(round(bpm))
            weight = 1.0 if step == 1 else 0.5
            for neighbor, w in ((bucket - 1, 0.35), (bucket, 1.0), (bucket + 1, 0.35)):
                if 75 <= neighbor <= 165:
                    bins[neighbor] = bins.get(neighbor, 0.0) + weight * w
    if not bins:
        return None
    best_bpm = max(bins.items(), key=lambda item: item[1])[0]
    return float(best_bpm)


def analyze_pcm(
    pcm_bytes: bytes,
    sample_rate: int = 8000,
    *,
    offset_sec: float = 0.0,
    scene_cuts: list[float] | None = None,
    include_events: bool = True,
) -> AudioAnalysis:
    usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
    cuts = list(scene_cuts or [])
    if usable < 2:
        return AudioAnalysis(
            scene_cut_count=len(cuts),
            scene_cut_timestamps_sec=cuts if include_events else [],
        )

    samples = array.array("h")
    samples.frombytes(pcm_bytes[:usable])
    if sys.byteorder != "little":
        samples.byteswap()

    frame_size = max(1, int(sample_rate * 0.02))  # 20 ms frames (50 fps)
    hop_sec = frame_size / sample_rate
    energies: list[float] = []
    peak_val = 0
    total_sq = 0.0
    silent_frames = 0

    for idx in range(0, len(samples) - frame_size + 1, frame_size):
        chunk = samples[idx : idx + frame_size]
        sq = 0.0
        for s in chunk:
            a = abs(s)
            if a > peak_val:
                peak_val = a
            sq += s * s
        total_sq += sq
        rms = math.sqrt(sq / frame_size) / 32768.0
        energies.append(rms)
        if rms < 0.01:
            silent_frames += 1

    if not energies:
        return AudioAnalysis(
            scene_cut_count=len(cuts),
            scene_cut_timestamps_sec=cuts if include_events else [],
        )

    overall_rms = math.sqrt(total_sq / (len(energies) * frame_size)) / 32768.0
    rms_db = round(20.0 * math.log10(max(overall_rms, 1e-6)), 1)
    peak_db = round(20.0 * math.log10(max(peak_val / 32768.0, 1e-6)), 1)
    silent_ratio = round(silent_frames / len(energies), 3)

    flux = [0.0] + [max(0.0, energies[i] - energies[i - 1]) for i in range(1, len(energies))]
    max_flux = max(flux) or 1.0
    norm_flux = [v / max_flux for v in flux]

    window = 20  # +/- 0.4s
    min_gap = max(1, int(round(0.22 / hop_sec)))
    beats: list[float] = []
    last_idx = -min_gap
    for i in range(1, len(norm_flux) - 1):
        val = norm_flux[i]
        if val < 0.14 or val < norm_flux[i - 1] or val < norm_flux[i + 1]:
            continue
        lo = max(0, i - window)
        hi = min(len(norm_flux), i + window + 1)
        local_mean = sum(norm_flux[lo:hi]) / (hi - lo)
        if val > max(0.16, local_mean * 1.65) and (i - last_idx) >= min_gap:
            beats.append(round(offset_sec + i * hop_sec, 3))
            last_idx = i
            if len(beats) >= 200:
                break

    bpm = _estimate_bpm(beats)
    sync_events: list[SyncEvent] = []
    on_beat_count = 0
    for cut in cuts:
        if beats:
            nearest = min(beats, key=lambda b: abs(b - cut))
            delta = round(cut - nearest, 3)
            on_beat = abs(delta) <= ON_BEAT_TOLERANCE_SEC
            if on_beat:
                on_beat_count += 1
            sync_events.append(SyncEvent(cut_sec=cut, nearest_beat_sec=nearest, offset_sec=delta, on_beat=on_beat))
        else:
            sync_events.append(SyncEvent(cut_sec=cut))

    sync_ratio = round(on_beat_count / len(cuts), 3) if cuts and beats else None
    parts: list[str] = []
    if bpm is not None:
        parts.append(f"~{int(round(bpm))} BPM")
    if beats:
        parts.append(f"{len(beats)} detected {'beat' if len(beats) == 1 else 'beats'}")
    if cuts:
        avg_shot = round((len(energies) * hop_sec) / max(1, len(cuts) + 1), 2)
        parts.append(f"{len(cuts)} scene {'cut' if len(cuts) == 1 else 'cuts'} (~{avg_shot}s/shot)")
    if sync_ratio is not None:
        parts.append(f"{int(round(sync_ratio * 100))}% aligned within ±{int(ON_BEAT_TOLERANCE_SEC * 1000)}ms of a beat")
    elif silent_ratio >= 0.95:
        parts.append("mostly silent audio")

    return AudioAnalysis(
        estimated_bpm=bpm,
        rms_db=rms_db,
        peak_db=peak_db,
        silent_ratio=silent_ratio,
        beat_count=len(beats),
        scene_cut_count=len(cuts),
        beat_timestamps_sec=beats if include_events else [],
        scene_cut_timestamps_sec=cuts if include_events else [],
        av_sync_events=sync_events if include_events else [],
        av_sync_ratio=sync_ratio,
        pacing_summary=", ".join(parts) if parts else None,
    )


def extract_audio(
    url_or_local_path: str,
    *,
    start_sec: float | None = None,
    end_sec: float | None = None,
    analyze_sync: bool = True,
    include_events: bool = False,
    output_dir: str | None = None,
    use_byo_cookie: bool = False,
    settings: Settings | None = None,
    http_client: httpx.Client | None = None,
    resolver: Resolver | None = None,
    media_downloader: VideoDownloader | None = None,
    probe_duration: DurationProber | None = None,
    mp3_extractor: Mp3Extractor | None = None,
    pcm_decoder: PcmDecoder | None = None,
    scene_detector: SceneDetector | None = None,
) -> AudioResult:
    result = AudioResult(ok=False)
    try:
        start_val = _time_bound(start_sec, "start_sec")
        end_val = _time_bound(end_sec, "end_sec")
        if start_val is not None and end_val is not None and end_val <= start_val:
            raise UrlGuardError("invalid_input", "end_sec must be greater than start_sec.")
        settings = settings or Settings.from_env()
        raw = url_or_local_path.strip()
        remote = bool(URL_PATTERN.search(raw)) or _id_url(raw) != raw
        if remote:
            result.source_type = "url"
            url = routed_url(_id_url(raw), settings=settings, http_client=http_client, resolver=resolver)
            platform = result.platform = detect_platform(url)
            result.id, result.canonical_url = _target(url, platform, settings, http_client, resolver)
        else:
            result.source_type, result.platform = "local_file", "local"
            media_file = _local_path(url_or_local_path)
            if not media_file.exists():
                raise UrlGuardError("not_found", "The local media file was not found.")
            if not media_file.is_file():
                raise UrlGuardError("invalid_input", "The local media path must be a regular file.")

        ffmpeg = _binary("ffmpeg", settings.ffmpeg_path)
        if not ffmpeg:
            result.error = ErrorInfo(
                code="ffmpeg_unavailable",
                message="ffmpeg was not found on PATH.",
                hint="Install FFmpeg locally and ensure `ffmpeg` is on PATH, or set SOCIAL_READER_FFMPEG_PATH.",
            )
            return result
        if settings.ffprobe_path:
            ffprobe = _binary("ffprobe", settings.ffprobe_path)
        else:
            sibling = Path(ffmpeg).with_name("ffprobe" + Path(ffmpeg).suffix)
            ffprobe = _binary("ffprobe", str(sibling)) or _binary("ffprobe", None)

        run_id = uuid4().hex
        if output_dir is not None:
            destination = _local_path(output_dir)
        else:
            root = (
                _local_path(settings.keyframes_dir)
                if settings.keyframes_dir
                else Path(tempfile.gettempdir()) / "social-reader" / "audio"
            )
            destination = root / run_id
        if destination.exists() and not destination.is_dir():
            raise UrlGuardError("invalid_input", "The output directory path is already a file.")

        timeout = max(30.0, settings.timeout_sec * 2)

        def process(source: Path) -> AudioResult:
            if ffprobe:
                try:
                    duration = (probe_duration or _duration)(ffprobe, source, timeout)
                    if duration and math.isfinite(duration) and duration > 0:
                        result.duration_sec = duration
                except (OSError, subprocess.SubprocessError, ValueError):
                    pass
            if result.duration_sec is not None and start_val is not None and start_val >= result.duration_sec:
                raise UrlGuardError("invalid_input", "start_sec exceeds the media duration.")
            clip_duration = (end_val - (start_val or 0.0)) if end_val is not None else None
            if result.duration_sec is not None and clip_duration is None and start_val is not None:
                clip_duration = max(0.1, result.duration_sec - start_val)

            destination.mkdir(parents=True, exist_ok=True)
            mp3_path = destination / f"{run_id}-audio.mp3"
            (mp3_extractor or _extract_mp3)(ffmpeg, source, mp3_path, start_val, clip_duration, timeout)
            if not mp3_path.is_file() or mp3_path.stat().st_size == 0:
                raise UrlGuardError("upstream_error", "FFmpeg produced no readable audio track.")
            result.audio_path = str(mp3_path)
            result.size_bytes = mp3_path.stat().st_size

            if analyze_sync:
                pcm = (pcm_decoder or _decode_pcm)(ffmpeg, source, start_val, clip_duration, timeout)
                cuts = (scene_detector or _detect_scene_cuts)(ffmpeg, source, start_val, clip_duration, timeout)
                result.analysis = analyze_pcm(
                    pcm, 8000, offset_sec=start_val or 0.0, scene_cuts=cuts, include_events=include_events,
                )
                if result.duration_sec and result.duration_sec > MAX_ANALYSIS_SEC and clip_duration is None:
                    result.warnings.append(
                        f"Audio beat and scene-cut analysis was capped to the first {int(MAX_ANALYSIS_SEC)} seconds."
                    )
            result.ok, result.error = True, None
            return result

        if not remote:
            return process(media_file)

        with tempfile.TemporaryDirectory(prefix="social-reader-audio-") as directory:
            tmp = Path(directory)
            if platform == "douyin":
                post = resolve_douyin(
                    result.canonical_url, settings=settings, http_client=http_client,
                    resolver=resolver, use_byo_cookie=use_byo_cookie,
                )
                result.auth_mode_used = post.auth_mode_used
                result.warnings.extend(post.warnings)
                if not post.ok:
                    result.error = post.error
                    return result
                return process(download_douyin_video(post, tmp, settings, http_client, resolver))

            def download(cookie: Path | None) -> AudioResult:
                fmt = VIDEO_FORMAT if analyze_sync else AUDIO_ONLY_FORMAT
                opts = options(settings, platform, cookie) | {
                    "format": fmt, "skip_download": False, "max_filesize": MEDIA_LIMIT, "fixup": "never",
                }
                try:
                    attempt_dir = tmp / ("authenticated" if cookie else "public")
                    attempt_dir.mkdir(exist_ok=True)
                    media = (media_downloader or _download_video)(result.canonical_url, attempt_dir, opts)
                except (DownloadError, ExtractorError, OSError, ValueError) as exc:
                    if platform == "x" and media_downloader is None and cookie is None:
                        post = resolve_x(result.canonical_url, settings=settings)
                        if post.ok and any(m.type == "video" for m in post.media_urls):
                            try:
                                media = download_x_video(post, attempt_dir, settings, http_client, resolver)
                                return process(media)
                            except UrlGuardError as fallback:
                                result.warnings.extend(filter(None, [fallback.message, fallback.hint]))
                    result.error = access_error(exc, platform, settings)
                    return result
                return process(media)

            return with_cookie_access(platform, settings, use_byo_cookie, result, download)
    except UrlGuardError as exc:
        hint = "Use resolve_link to inspect the image URLs directly." if "image note" in exc.message else None
        result.error = ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint or hint)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        result.error = ErrorInfo(code="upstream_error", message="Could not extract or analyze the audio track.")
    return result
