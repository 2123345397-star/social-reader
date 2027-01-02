import math
import struct
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError, ExtractorError

from ._native import _binary
from ._deadline import downloaded, remaining
from ._media_cache import cached_media, has_cached_lookup, has_cached_media, peek_lookup, remember_lookup, stage as measure, timed
from .adapters._fields import integer, number
from .adapters._ytdlp import access_error, options
from .adapters.bilibili import retry_bv
from .adapters.douyin import download_douyin_video, resolve_douyin
from .adapters.instagram import download_instagram_video, resolve_instagram
from .adapters.x import API as X_API, STATUS_PATH as X_STATUS_PATH, download_x_video, parse_x_post_path, resolve_x
from .config import Settings
from .cookies import with_cookie_access
from .ocr import read_frames
from .schemas import ErrorInfo, KeyframeItem, KeyframeResult
from .transcript import _id_url, _route
from .url_guard import MEDIA_LIMIT, URL_PATTERN, Resolver, UrlGuardError

VideoDownloader = Callable[[str, Path, dict], Path]
DurationProber = Callable[[str, Path, float], float | None]
FrameExtractor = Callable[[str, Path, Path, int, float | None, int, float], None]
SheetComposer = Callable[[str, list[Path], Path, int, float], None]
_FORMATS = {
    "video": "best[height<={height}]/bestaudio",
    "frames": "best[height<={height}][ext=mp4]/best[height<={height}]/bestvideo[height<={height}]",
    "audio": "bestaudio/best[height<={height}]",
}
VIDEO_FORMAT = _FORMATS["frames"].format(height=720)
MUXED_FORMAT = _FORMATS["video"].format(height=720)
# Decode self-contained video containers only. Playlist/concat demuxers can open additional inputs.
INPUT_OPTIONS = ["-protocol_whitelist", "file", "-format_whitelist",
                 "mov,matroska,webm,avi,mpeg,mpegts,flv,ogg,asf,h264,hevc,m4v,mjpeg"]


def _probe_stream_kind(path: Path) -> str | None:
    ffprobe = _binary("ffprobe", None)
    if not ffprobe:
        return None
    try:
        completed = _run(
            [ffprobe, "-v", "error", *INPUT_OPTIONS, "-show_entries", "stream=codec_type",
             "-of", "csv=p=0", "-i", str(path.resolve())],
            10.0,
        )
        types = {line.strip().lower() for line in completed.stdout.decode("utf-8", errors="replace").splitlines() if line.strip()}
        if "video" in types and "audio" in types:
            return "video"
        if "video" in types:
            return "frames"
        if "audio" in types:
            return "audio"
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _cost_selector(ydl, height, limit, *, audio_cached):
    """Use separate tracks only with comparable visuals and a known transfer saving."""
    default = ydl.format_selector
    video_only = ydl.build_format_selector(f"bestvideo[height<={height}]")
    audio_only = ydl.build_format_selector("bestaudio")

    def size(fmt):
        return number(fmt.get("filesize") or fmt.get("filesize_approx")) or 0

    def select(ctx):
        preferred = list(default(ctx))
        if len(preferred) != 1 or not preferred[0].get("height"):
            return preferred
        muxed = preferred[0]
        video = next(iter(video_only(ctx)), None)
        if not video or (video.get("height") or 0) < muxed["height"]:
            return preferred
        audio = {} if audio_cached else next(iter(audio_only(ctx)), None)
        if audio is None or not (audio_cached or size(audio)):
            return preferred
        if 0 < size(video) <= limit and size(audio) <= limit and size(video) + size(audio) < size(muxed):
            return [video if audio_cached else audio]
        return preferred

    return select


def _download_video(url: str, directory: Path, opts: dict, result, factory=None):
    limit = min(opts.get("max_filesize", MEDIA_LIMIT), MEDIA_LIMIT)

    def check_size(progress: dict) -> None:
        downloaded(progress.get("downloaded_bytes") or 0)
        if (progress.get("downloaded_bytes") or 0) > limit:
            raise DownloadError("The video exceeds the size limit.")

    opts = opts.copy()
    compare_height = opts.pop("_compare_height", None)
    audio_cached = opts.pop("_audio_cached", False)
    with (factory or YoutubeDL)(opts | {"progress_hooks": [check_size], "outtmpl": str(directory / "video.%(ext)s")}) as ydl:
        if compare_height and callable(getattr(ydl, "format_selector", None)):
            ydl.format_selector = _cost_selector(ydl, compare_height, limit, audio_cached=audio_cached)
        info = ydl.extract_info(url, download=True)
        if info:
            size_est = info.get("filesize") or info.get("filesize_approx") or 0
            if isinstance(size_est, (int, float)) and size_est > limit:
                raise DownloadError("The video exceeds the size limit.")
            path = Path(ydl.prepare_filename(info))
            if path.resolve().parent == directory.resolve() and path.is_file():
                if path.stat().st_size > limit:
                    raise DownloadError("The video exceeds the size limit.")
                if path.stat().st_size > 0:
                    if (duration := number(info.get("duration"))) is not None:
                        result.metadata_duration_sec = duration
                    result.media_width = integer(info.get("width"))
                    result.media_height = integer(info.get("height"))
                    probed = _probe_stream_kind(path)
                    if probed:
                        kind = probed
                    else:
                        vcodec, acodec = info.get("vcodec"), info.get("acodec")
                        kind = "frames" if acodec == "none" and vcodec != "none" else (
                            "audio" if vcodec == "none" and acodec != "none" else "video"
                        )
                    return path, kind
            raise OSError(f"Downloaded media file was not created ({path.name}).")
    raise OSError("No media file was downloaded.")


def _remote_media(result, settings, use_cookie, client, resolver, downloader, kind, process,
                  *, asr_download=None, x_fetch_json=None, douyin_resolver=None, compare_tracks=False):
    platform, url = result.platform, result.canonical_url
    fmt = _FORMATS[kind].format(height=settings.preview_max_height)
    limit = settings.max_download_bytes

    def attempt(cookie):
        with tempfile.TemporaryDirectory(prefix="social-reader-") as directory:
            tmp = Path(directory)

            def direct(post, fetch):
                result.auth_mode_used = post.auth_mode_used
                result.warnings.extend(post.warnings)
                if not post.ok:
                    result.error = post.error
                    return None
                result.metadata_duration_sec = next(
                    (m.duration_sec for m in post.media_urls if m.type == "video" and m.duration_sec is not None), None
                )
                path = fetch(post, tmp, settings, client, resolver)
                videos = [m for m in post.media_urls if m.type == "video"]
                if len(videos) == 1:
                    result.media_width, result.media_height = videos[0].width, videos[0].height
                return path, "video"

            def download():
                if platform == "douyin" and not (asr_download and downloader):
                    dy_cached = (cookie is None and client is None and resolver is None
                                 and douyin_resolver is None
                                 and has_cached_lookup("post", url, settings, "douyin"))
                    with measure(result, "resolve_ms", emit_progress=not dy_cached):
                        post = (douyin_resolver or resolve_douyin)(
                            url, settings=settings, http_client=client, resolver=resolver, use_byo_cookie=cookie is not None,
                        )
                    return direct(post, download_douyin_video)
                opts = options(settings, platform, cookie) | {"max_filesize": limit}

                # Different selectors can end up on the same signed YouTube stream.
                # Compare only the final selection, never subtitle or page failures.
                stream_key = None

                def check_stream(info, *, incomplete=False):
                    nonlocal stream_key
                    if incomplete or not info.get("url"):
                        return None
                    stream_key = repr((url, info["url"], info.get("format_id"), info.get("http_headers")))
                    denied = peek_lookup("stream_denied", stream_key, settings, platform)
                    if denied:
                        result.error = denied
                        result.negative_cache_hit = True
                        result.media_cache_hit = False
                        result.download_count = result.downloaded_bytes = 0
                        raise DownloadError("Recently denied media stream")
                    return None

                if platform == "youtube" and neg_cache_on and settings.media_cache_ttl_sec:
                    opts["match_filter"] = check_stream

                def fetch(url):
                    if asr_download:
                        return downloader(url, tmp, opts) if downloader else asr_download(
                            url, tmp, opts, result, max_height=settings.preview_max_height,
                        )
                    opts.update(format=fmt, skip_download=False, fixup="never")
                    if media_cache_on and settings.media_cache_ttl_sec and kind in {"video", "frames"}:
                        audio_cached = kind == "frames" and has_cached_media(result, settings, "audio")
                        if compare_tracks or audio_cached:
                            opts.update(_compare_height=settings.preview_max_height, _audio_cached=audio_cached)
                    return downloader(url, tmp, opts) if downloader else _download_video(url, tmp, opts, result)

                try:
                    return retry_bv(url, fetch) if platform == "bilibili" else fetch(url)
                except (DownloadError, ExtractorError, OSError, ValueError, KeyError) as exc:
                    if result.negative_cache_hit:
                        return None
                    error = access_error(exc, platform, settings)
                    if stream_key and error.code == "auth_required" and "HTTP 403" in error.message:
                        remember_lookup("stream_denied", stream_key, settings, platform, error, max_ttl=30.0)
                    if (platform == "x" and downloader is None and cookie is None
                            and error.code not in {"tls_error", "rate_limited"}):
                        cache_on = client is None and resolver is None and x_fetch_json is None
                        x_cached = False
                        if cache_on and (parsed := parse_x_post_path(urlsplit(url).path)):
                            tid = parsed[1]
                            x_cached = has_cached_lookup("post", f"{X_API}/status/{tid}", settings, "x")
                        with measure(result, "resolve_ms", emit_progress=not x_cached):
                            post = resolve_x(url, settings=settings, fetch_json=x_fetch_json,
                                             cache_enabled=client is None and resolver is None)
                        if post.ok and any(m.type == "video" for m in post.media_urls):
                            return direct(post, download_x_video)
                        if post.ok and post.media_status == "confirmed_non_av":
                            result.error = ErrorInfo(
                                code="no_transcript" if (asr_download or kind == "audio") else "not_found",
                                message="This X post/article has no video stream.",
                                hint="Use resolve_link / social-reader read to read its text and images.",
                            )
                            return None
                        if not post.ok and post.error and post.error.code == "not_found" and "/article/" in (post.canonical_url or url):
                            result.error = post.error
                            return None
                    if platform == "instagram" and downloader is None and error.code not in {"tls_error", "too_large"}:
                        ig_cached = (cookie is None and client is None and resolver is None
                                     and has_cached_lookup("post", url, settings, "instagram"))
                        with measure(result, "resolve_ms", emit_progress=not ig_cached):
                            post = resolve_instagram(
                                url, settings=settings, http_client=client, resolver=resolver,
                                use_byo_cookie=cookie is not None,
                            )
                        if post.ok and any(m.type == "video" for m in post.media_urls):
                            return direct(post, download_instagram_video)
                        if post.ok and post.media_status == "confirmed_non_av":
                            raise UrlGuardError(
                                "invalid_input",
                                "This Instagram post is an image post with no video stream.",
                                "Use resolve_link to inspect the image URLs directly.",
                            )
                        if not post.ok and post.error and post.error.code in {"not_found", "invalid_input"}:
                            result.error = post.error
                            return None
                        if (error.code != "invalid_input" and not post.ok and post.error
                                and post.error.code in {"auth_required", "rate_limited"}):
                            result.error = post.error
                            return None
                    result.error = error
                    return None

            media_cache_on = downloader is None and client is None and resolver is None and x_fetch_json is None
            neg_cache_on = media_cache_on and cookie is None and bool(url)
            req_fmt = f"asr_audio:{settings.preview_max_height}" if asr_download else fmt
            neg_key = f"{url}\0{kind}\0{req_fmt}\0{limit}" if url else ""
            if neg_cache_on and not has_cached_media(result, settings, kind):
                cached_err = peek_lookup("neg_fail", neg_key, settings, platform)
                if cached_err is not None:
                    result.error = cached_err
                    result.negative_cache_hit = True
                    result.media_cache_hit = False
                    result.download_count = 0
                    return result
            try:
                path = cached_media(result, settings, tmp, kind, download, enabled=media_cache_on)
            except UrlGuardError as exc:
                hint = exc.hint or ("Use resolve_link to inspect the image URLs directly." if "image note" in exc.message else None)
                result.error = ErrorInfo(code=exc.code, message=exc.message, hint=hint, stage=exc.stage)
                path = None
            if not path and neg_cache_on and result.error and not result.negative_cache_hit:
                if result.error.code == "too_large" or (platform == "youtube" and result.error.code == "rate_limited"):
                    remember_lookup("neg_fail", neg_key, settings, platform, result.error, max_ttl=60.0)
            return process(path) if path else result

    final = with_cookie_access(platform, settings, use_cookie, result, attempt)
    if (not final.ok and platform == "youtube" and final.error
            and final.error.code in {"auth_required", "rate_limited", "upstream_error"}):
        cover = (peek_lookup("cover", url, settings, "youtube") if url else None) or (
            f"https://i.ytimg.com/vi/{final.id}/hqdefault.jpg" if final.id else None
        )
        if cover:
            prefix = "Keyframe" if kind == "frames" else "Media"
            warn = f"{prefix} download failed; cover thumbnail is still available: {cover}"
            if warn not in final.warnings:
                final.warnings.append(warn)
            hint_suffix = f"Cover thumbnail available: {cover}"
            if not final.error.hint:
                final.error.hint = hint_suffix
            elif cover not in final.error.hint:
                final.error.hint = f"{final.error.hint} {hint_suffix}"
    return final


def _run(args: list[str], timeout: float, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, shell=False, stdin=subprocess.DEVNULL, capture_output=True,
                          timeout=remaining(timeout), cwd=cwd, check=True)


def _duration(ffprobe: str, video: Path, timeout: float) -> float | None:
    completed = _run([ffprobe, "-v", "error", *INPUT_OPTIONS, "-show_entries", "format=duration",
                      "-of", "default=noprint_wrappers=1:nokey=1", "-i", str(video.resolve())], timeout)
    return float(completed.stdout.strip())


def _extract(ffmpeg: str, video: Path, output: Path, width: int, timestamp: float | None,
             count: int, timeout: float) -> None:
    args = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error"]
    if timestamp is not None:
        args += ["-ss", f"{timestamp:.3f}"]
    args += [*INPUT_OPTIONS, "-i", str(video.resolve()), "-map", "0:v:0", "-frames:v", str(count)]
    scale = f"scale='min({width},iw)':-2" if width else "null"
    pattern = ["-q:v", "4", "-y", output.name]
    if timestamp is None:
        try:
            _run(args + ["-vf", f"thumbnail=n=30,{scale}", "-fps_mode", "vfr", *pattern], timeout, output.parent)
        except subprocess.CalledProcessError:
            pass
        if len(list(output.parent.glob("frame-*.jpg"))) >= count:
            return
    _run(args + ["-vf", scale, *pattern], timeout, output.parent)


def _jpeg_size(path: Path) -> tuple[int, int] | None:
    with path.open("rb") as stream:
        if stream.read(2) != b"\xff\xd8":
            return None
        while stream.read(1) == b"\xff":
            marker = stream.read(1)
            while marker == b"\xff":
                marker = stream.read(1)
            if marker in {b"", b"\xda", b"\xd9"}:
                break
            length = int.from_bytes(stream.read(2), "big")
            if length < 2:
                break
            if marker in {b"\xc0", b"\xc2"}:
                data = stream.read(5)
                if length >= 7 and len(data) == 5:
                    height, width = struct.unpack(">HH", data[1:])
                    if width and height:
                        return width, height
                break
            stream.seek(length - 2, 1)
    return None


def _pixels(ffmpeg, paths, timeout):
    # Staged JPEGs share dimensions. Feed one MJPEG stream without opening any URLs.
    if not paths or any(path.stat().st_size <= 100 for path in paths):
        return []
    try:
        raw = subprocess.run(
            [ffmpeg, "-v", "error", "-protocol_whitelist", "pipe", "-f", "mjpeg", "-i", "pipe:0",
             "-vf", "scale=64:36,format=gray", "-f", "rawvideo", "pipe:1"],
            input=b"".join(path.read_bytes() for path in paths), capture_output=True,
            timeout=remaining(timeout), check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return []
    n = 64 * 36
    return [raw[i:i+n] for i in range(0, len(raw), n)] if len(raw) == n * len(paths) else []


def _quality(pixels, previous):
    mean = sum(pixels) / len(pixels)
    std = math.sqrt(max(0, sum(x*x for x in pixels) / len(pixels) - mean*mean))
    edges = sum(abs(pixels[i] - pixels[i-1]) + abs(pixels[i] - pixels[i-64]) > 18
                for i in range(65, len(pixels)) if i % 64) / (63 * 35)
    diff = sum(abs(a-b) for a, b in zip(pixels, previous)) / len(pixels) if previous else 255
    bad = std < 18 or edges < .05 or ((mean >= 235 or mean <= 20) and edges < .12) or diff < 7
    return not bad, edges * 100 + std - abs(mean - 128) / 4 + min(diff, 50)


def _avoid_blank(frames, start, slot, extract, ffmpeg, video, width, timeout):
    samples = _pixels(ffmpeg, [frame[2] for frame in frames], timeout)
    previous = None
    step = min(.8, slot / 5)
    for pos, pixels in enumerate(samples):
        index, timestamp, path, size = frames[pos]
        if not _quality(pixels, previous)[0]:
            trials = []
            for offset in (step, -step, 2 * step, -2 * step):
                alt = round(timestamp + offset, 3)
                if alt == timestamp or not start + (index-1)*slot < alt < start + index*slot:
                    continue
                trial = path.with_suffix(f".{alt}.jpg")
                try:
                    extract(ffmpeg, video, trial, width, alt, 1, remaining(timeout))
                    if trial_size := _jpeg_size(trial):
                        trials.append((alt, trial, trial_size))
                except (OSError, subprocess.CalledProcessError):
                    continue
            alternatives = _pixels(ffmpeg, [trial for _, trial, _ in trials], timeout)
            if alternatives:
                best = max(range(len(alternatives)), key=lambda i: _quality(alternatives[i], previous))
                if _quality(alternatives[best], previous)[0]:
                    alt, trial, size = trials[best]
                    trial.replace(path)
                    frames[pos] = (index, alt, path, size)
                    pixels = alternatives[best]
        previous = pixels


def _compose_sheet(ffmpeg: str, frames: list[Path], output: Path, max_width: int, timeout: float) -> None:
    n = len(frames)
    cols = math.ceil(math.sqrt(n))
    rows = math.ceil(n / cols)
    padding = margin = 4
    chrome_w = 2 * margin + (cols - 1) * padding
    available_w = max(cols * 2, max_width - chrome_w)
    tile_w = min(available_w // cols, 480)
    tile_w -= tile_w % 2
    first_size = _jpeg_size(frames[0])
    if first_size and first_size[0] > 0 and first_size[1] > 0:
        tile_h = max(90, int(round(tile_w * first_size[1] / first_size[0])))
    else:
        tile_h = int(round(tile_w * 9 / 16))
    if tile_h % 2:
        tile_h += 1
    stage_dir = frames[0].parent
    for idx, src in enumerate(frames, 1):
        dst = stage_dir / f"tile-{idx:02d}.jpg"
        if src != dst:
            src.rename(dst)
    vf = (
        f"scale={tile_w}:{tile_h}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
        f"pad={tile_w}:{tile_h}:(ow-iw)/2:(oh-ih)/2:black,"
        f"tile={cols}x{rows}:padding={padding}:margin={margin}"
    )
    _run(
        [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "file",
         "-f", "image2", "-i", "tile-%02d.jpg", "-vf", vf, "-frames:v", "1", "-q:v", "4", "-y", output.name],
        timeout, stage_dir,
    )


def _time_bound(value: float | None, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise UrlGuardError("invalid_input", f"{name} must be a non-negative finite number.")
    return float(value)


def _local_path(raw: str) -> Path:
    if not raw.strip() or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise UrlGuardError("invalid_input", "Provide a local path without control characters.")
    if raw.replace("\\", "/").startswith("//"):
        raise UrlGuardError("invalid_input", "Provide a path on the local filesystem.")
    return Path(raw).expanduser().resolve()


def _write_frames(video: Path, result: KeyframeResult, *, ffmpeg: str, ffprobe: str | None, count: int,
                  max_width: int, destination: Path, run_id: str, timeout: float,
                  start_sec: float | None, end_sec: float | None, contact_sheet: bool,
                  probe_duration: DurationProber | None, frame_extractor: FrameExtractor | None,
                  ocr: bool, ocr_region: str, ocr_languages: list[str] | None, tesseract_path: str | None,
                  sheet_composer: SheetComposer | None, ocr_max_workers: int = 2, ocr_debug: bool = False,
                  fast_visual: bool = False) -> KeyframeResult:
    if ffprobe:
        try:
            with measure(result, "probe_ms"):
                duration = (probe_duration or _duration)(ffprobe, video, remaining(timeout))
            if duration and math.isfinite(duration) and duration > 0:
                result.duration_sec = result.media_duration_sec = duration
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    if result.duration_sec is None:
        result.warnings.append("FFprobe could not provide a duration. Frames were sampled without timestamps.")
    elif start_sec is not None and start_sec >= result.duration_sec:
        raise UrlGuardError("invalid_input", "start_sec exceeds the video duration.")
    destination.mkdir(parents=True, exist_ok=True)
    extract = frame_extractor or _extract
    # OCR sees native pixels before tiling, even for narrow contact sheets.
    width = 0 if ocr and contact_sheet and not frame_extractor else max_width
    # Stage each run separately so concurrent calls and existing JPEGs cannot interfere.
    with tempfile.TemporaryDirectory(dir=destination) as stage:
        stage = Path(stage)
        with measure(result, "extract_ms"):
            if result.duration_sec:
                window_start = start_sec or 0.0
                effective_duration = result.duration_sec
                if (
                    end_sec is None
                    and result.platform == "douyin"
                    and result.metadata_duration_sec is not None
                    and math.isfinite(result.metadata_duration_sec)
                    and 0 < result.metadata_duration_sec < result.duration_sec - 1.0
                ):
                    effective_duration = result.metadata_duration_sec
                window_end = min(end_sec, result.duration_sec) if end_sec is not None else effective_duration
                if window_end <= window_start:
                    raise UrlGuardError("invalid_input", "end_sec must be greater than start_sec.")
                if fast_visual and window_end - window_start < 10:
                    count = min(count, 2 if window_end - window_start < 4 else 3)
                slot = (window_end - window_start) / count
                timestamps = [round(window_start + slot * (i + 0.5), 3) for i in range(count)]
                for i, t in enumerate(timestamps, 1):
                    try:
                        frame = stage / f"frame-{i:02}.jpg"
                        extract(ffmpeg, video, frame, width, t, 1, remaining(timeout))
                    except subprocess.TimeoutExpired:
                        raise
                    except (OSError, subprocess.SubprocessError):
                        continue
            else:
                timestamps = [None] * count
                extract(ffmpeg, video, stage / "frame-%02d.jpg", width, start_sec, count, remaining(timeout))
            extracted: list[tuple[int, float | None, Path, tuple[int, int]]] = []
            for i, t in enumerate(timestamps, 1):
                candidate = stage / f"frame-{i:02}.jpg"
                if candidate.is_file() and (size := _jpeg_size(candidate)):
                    extracted.append((i, t, candidate, size))
            if result.duration_sec and not fast_visual:
                _avoid_blank(extracted, window_start, slot, extract, ffmpeg, video, width, timeout)
            if not extracted:
                raise UrlGuardError("upstream_error", "FFmpeg produced no readable JPEG frames.")
        texts, frame_meta = {}, {}
        if ocr:
            with measure(result, "ocr_ms"):
                selected = extracted
                if fast_visual and (samples := _pixels(ffmpeg, [f[2] for f in extracted], timeout)):
                    selected, seen = [], []
                    for frame, pixels in zip(extracted, samples):
                        if any(sum(abs(a-b) for a, b in zip(pixels, prev)) < 3 * len(pixels) for prev in seen):
                            continue
                        selected.append(frame)
                        seen.append(pixels)
                texts = read_frames(selected, result, _binary("tesseract", tesseract_path),
                                    ocr_languages, timeout, ffmpeg, ocr_region,
                                    max_workers=ocr_max_workers, debug=ocr_debug, frame_meta=frame_meta,
                                    static_preview=fast_visual and len(selected) == 1 and len(extracted) > 1)
                if fast_visual:
                    result.ocr_metrics = (result.ocr_metrics or {}) | {
                        "fast_visual_mode": True, "skipped_ocr_frames": len(extracted) - len(selected),
                    }
        if contact_sheet:
            sheet_stage = stage / "contact-sheet.jpg"
            with measure(result, "compose_ms"):
                (sheet_composer or _compose_sheet)(ffmpeg, [item[2] for item in extracted], sheet_stage, max_width, remaining(timeout))
            sheet_size = _jpeg_size(sheet_stage) if sheet_stage.is_file() else None
            if not sheet_size:
                raise UrlGuardError("upstream_error", "FFmpeg did not produce a readable contact sheet.")
            sheet_target = destination / f"{run_id}-contact-sheet.jpg"
            sheet_stage.rename(sheet_target)
            sheet_bytes = sheet_target.stat().st_size
            result.contact_sheet_path = str(sheet_target)
            for i, t, _, _ in extracted:
                meta = frame_meta.get(i, {})
                result.frames.append(KeyframeItem(index=i, ocr_text=texts.get(i), **meta, timestamp_sec=t, path=str(sheet_target),
                                                  width=sheet_size[0], height=sheet_size[1], size_bytes=sheet_bytes))
        else:
            for i, t, candidate, size in extracted:
                target = destination / f"{run_id}-{candidate.name}"
                candidate.rename(target)
                meta = frame_meta.get(i, {})
                result.frames.append(KeyframeItem(index=i, ocr_text=texts.get(i), **meta, timestamp_sec=t, path=str(target),
                                                  width=size[0], height=size[1], size_bytes=target.stat().st_size))
    if len(result.frames) < count:
        result.warnings.append(f"FFmpeg produced {len(result.frames)} of {count} requested frames.")
    result.ok, result.error, result.output_dir = True, None, str(destination)
    return result


@timed
def extract_keyframes(
    url_or_local_path: str, *, count: int = 6, max_width: int = 1024, output_dir: str | None = None,
    start_sec: float | None = None, end_sec: float | None = None, contact_sheet: bool = False,
    use_byo_cookie: bool = False, settings: Settings | None = None, http_client: httpx.Client | None = None,
    resolver: Resolver | None = None, video_downloader: VideoDownloader | None = None,
    probe_duration: DurationProber | None = None, frame_extractor: FrameExtractor | None = None,
    sheet_composer: SheetComposer | None = None, ocr: bool = False, ocr_languages: list[str] | None = None,
    ocr_region: Literal["subtitle", "full", "auto"] = "subtitle", ocr_debug: bool = False, fast_visual: bool = False,
) -> KeyframeResult:
    result = KeyframeResult(ok=False)
    try:
        if ocr_region not in ("subtitle", "full", "auto"):
            raise UrlGuardError("invalid_input", "ocr_region must be subtitle, full or auto.")
        if type(count) is not int or not 1 <= count <= 12:
            raise UrlGuardError("invalid_input", "count must be an integer from 1 to 12.")
        if type(max_width) is not int or not 128 <= max_width <= 2048:
            raise UrlGuardError("invalid_input", "max_width must be an integer from 128 to 2048.")
        start_val = _time_bound(start_sec, "start_sec")
        end_val = _time_bound(end_sec, "end_sec")
        if start_val is not None and end_val is not None and end_val <= start_val:
            raise UrlGuardError("invalid_input", "end_sec must be greater than start_sec.")
        settings = settings or Settings.from_env()
        raw = url_or_local_path.strip()
        remote = bool(URL_PATTERN.search(raw)) or _id_url(raw) != raw
        if remote:
            result.source_type = "url"
            _route(raw, result, settings, http_client, resolver, use_byo_cookie)
        else:
            result.source_type, result.platform = "local_file", "local"
            video = _local_path(url_or_local_path)
            if not video.exists():
                raise UrlGuardError("not_found", "The local video file was not found.")
            if not video.is_file():
                raise UrlGuardError("invalid_input", "The local video path must be a regular file.")

        ffmpeg = _binary("ffmpeg", settings.ffmpeg_path)
        if not ffmpeg:
            result.error = ErrorInfo(code="ffmpeg_unavailable", message="ffmpeg was not found on PATH.",
                                     hint="Install FFmpeg locally and ensure `ffmpeg` is on PATH, or set SOCIAL_READER_FFMPEG_PATH.")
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
            root = (_local_path(settings.keyframes_dir) if settings.keyframes_dir else
                    Path(tempfile.gettempdir()) / "social-reader" / "keyframes")
            destination = root / run_id
        if destination.exists() and not destination.is_dir():
            raise UrlGuardError("invalid_input", "The output directory path is already a file.")

        def frames(video: Path) -> KeyframeResult:
            return _write_frames(
                video, result, ocr=ocr, ocr_region=ocr_region, ocr_languages=ocr_languages, tesseract_path=settings.tesseract_path,
                ffmpeg=ffmpeg, ffprobe=ffprobe, count=count, max_width=max_width, destination=destination,
                run_id=run_id, timeout=max(30.0, settings.timeout_sec * 2), start_sec=start_val, end_sec=end_val,
                contact_sheet=contact_sheet, probe_duration=probe_duration, frame_extractor=frame_extractor,
                sheet_composer=sheet_composer, ocr_max_workers=settings.ocr_max_workers, ocr_debug=ocr_debug, fast_visual=fast_visual,
            )

        if not remote:
            return frames(video)

        return _remote_media(result, settings, use_byo_cookie, http_client, resolver, video_downloader,
                             "frames", frames)
    except UrlGuardError as exc:
        hint = "Use resolve_link to inspect the image URLs directly." if "image note" in exc.message else None
        result.error = ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint or hint, stage=exc.stage)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        result.error = ErrorInfo(code="upstream_error", message="Could not read the video or write its JPEG frames.")
    return result
