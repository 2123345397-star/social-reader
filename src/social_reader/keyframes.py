import math
import os
import shutil
import struct
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import httpx
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError, ExtractorError

from .adapters import detect_platform, routed_url
from .adapters._ytdlp import access_error, options
from .adapters.douyin import download_douyin_video, resolve_douyin
from .config import Settings
from .cookies import with_cookie_access
from .schemas import ErrorInfo, KeyframeItem, KeyframeResult
from .transcript import _id_url, _target
from .url_guard import MEDIA_LIMIT, URL_PATTERN, Resolver, UrlGuardError

VideoDownloader = Callable[[str, Path, dict], Path]
DurationProber = Callable[[str, Path, float], float | None]
FrameExtractor = Callable[[str, Path, Path, int, float | None, int, float], None]
VIDEO_FORMAT = "bestvideo[height<=720][ext=mp4]/best[height<=720][ext=mp4]/bestvideo[height<=720]/best[height<=720]/best"
# Decode self-contained video containers only. Playlist/concat demuxers can open additional inputs.
INPUT_OPTIONS = ["-protocol_whitelist", "file", "-format_whitelist",
                 "mov,matroska,webm,avi,mpeg,mpegts,flv,ogg,asf,h264,hevc,m4v,mjpeg"]


def _download_video(url: str, directory: Path, opts: dict) -> Path:
    def check_size(progress: dict) -> None:
        if (progress.get("downloaded_bytes") or 0) > MEDIA_LIMIT:
            raise DownloadError("The video exceeds the size limit.")

    with YoutubeDL(opts | {"progress_hooks": [check_size], "outtmpl": str(directory / "video.%(ext)s")}) as ydl:
        info = ydl.extract_info(url, download=True)
        if info:
            path = Path(ydl.prepare_filename(info))
            if path.resolve().parent == directory.resolve() and path.is_file() and 0 < path.stat().st_size <= MEDIA_LIMIT:
                return path
    raise OSError("No video within the size limit was downloaded.")


def _binary(name: str, configured: str | None) -> str | None:
    if configured:
        path = Path(configured).expanduser().resolve()
        if path.is_file() and os.access(path, os.X_OK) and (os.name != "nt" or path.suffix.lower() == ".exe"):
            return str(path)
        return None
    return shutil.which(name)


def _run(args: list[str], timeout: float, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, shell=False, stdin=subprocess.DEVNULL, capture_output=True,
                          timeout=timeout, cwd=cwd, check=True)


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
    scale = f"scale='min({width},iw)':-2"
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


def _local_path(raw: str) -> Path:
    if not raw.strip() or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise UrlGuardError("invalid_input", "Provide a local path without control characters.")
    if raw.replace("\\", "/").startswith("//"):
        raise UrlGuardError("invalid_input", "Provide a path on the local filesystem.")
    return Path(raw).expanduser().resolve()


def _write_frames(video: Path, result: KeyframeResult, *, ffmpeg: str, ffprobe: str | None, count: int,
                  max_width: int, destination: Path, run_id: str, timeout: float,
                  probe_duration: DurationProber | None, frame_extractor: FrameExtractor | None) -> KeyframeResult:
    if ffprobe:
        try:
            duration = (probe_duration or _duration)(ffprobe, video, timeout)
            if duration and math.isfinite(duration) and duration > 0:
                result.duration_sec = duration
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    if result.duration_sec is None:
        result.warnings.append("FFprobe could not provide a duration. Frames were sampled without timestamps.")
    destination.mkdir(parents=True, exist_ok=True)
    extract = frame_extractor or _extract
    # Stage each run separately so concurrent calls and existing JPEGs cannot interfere.
    with tempfile.TemporaryDirectory(dir=destination) as stage:
        stage = Path(stage)
        if result.duration_sec:
            timestamps = [round(result.duration_sec * (i + 0.5) / count, 3) for i in range(count)]
            for i, t in enumerate(timestamps, 1):
                try:
                    extract(ffmpeg, video, stage / f"frame-{i:02}.jpg", max_width, t, 1, timeout)
                except (OSError, subprocess.SubprocessError):
                    continue
        else:
            timestamps = [None] * count
            extract(ffmpeg, video, stage / "frame-%02d.jpg", max_width, None, count, timeout)
        for i, t in enumerate(timestamps, 1):
            candidate = stage / f"frame-{i:02}.jpg"
            if candidate.is_file() and (size := _jpeg_size(candidate)):
                target = destination / f"{run_id}-{candidate.name}"
                candidate.rename(target)
                result.frames.append(KeyframeItem(index=i, timestamp_sec=t, path=str(target),
                                                  width=size[0], height=size[1], size_bytes=target.stat().st_size))
    if not result.frames:
        raise UrlGuardError("upstream_error", "FFmpeg produced no readable JPEG frames.")
    if len(result.frames) < count:
        result.warnings.append(f"FFmpeg produced {len(result.frames)} of {count} requested frames.")
    result.ok, result.error, result.output_dir = True, None, str(destination)
    return result


def extract_keyframes(
    url_or_local_path: str, *, count: int = 6, max_width: int = 1024, output_dir: str | None = None,
    use_byo_cookie: bool = False, settings: Settings | None = None, http_client: httpx.Client | None = None,
    resolver: Resolver | None = None, video_downloader: VideoDownloader | None = None,
    probe_duration: DurationProber | None = None, frame_extractor: FrameExtractor | None = None,
) -> KeyframeResult:
    result = KeyframeResult(ok=False)
    try:
        if type(count) is not int or not 1 <= count <= 12:
            raise UrlGuardError("invalid_input", "count must be an integer from 1 to 12.")
        if type(max_width) is not int or not 128 <= max_width <= 2048:
            raise UrlGuardError("invalid_input", "max_width must be an integer from 128 to 2048.")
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
            return _write_frames(video, result, ffmpeg=ffmpeg, ffprobe=ffprobe, count=count, max_width=max_width,
                                 destination=destination, run_id=run_id, timeout=max(30.0, settings.timeout_sec * 2),
                                 probe_duration=probe_duration, frame_extractor=frame_extractor)

        if not remote:
            return frames(video)

        with tempfile.TemporaryDirectory(prefix="social-reader-video-") as directory:
            tmp = Path(directory)
            if platform == "douyin":
                post = resolve_douyin(result.canonical_url, settings=settings, http_client=http_client,
                                      resolver=resolver, use_byo_cookie=use_byo_cookie)
                result.auth_mode_used = post.auth_mode_used
                result.warnings.extend(post.warnings)
                if not post.ok:
                    result.error = post.error
                    return result
                return frames(download_douyin_video(post, tmp, settings, http_client, resolver))

            def download(cookie: Path | None) -> KeyframeResult:
                opts = options(settings, platform, cookie) | {
                    "format": VIDEO_FORMAT, "skip_download": False, "max_filesize": MEDIA_LIMIT, "fixup": "never",
                }
                try:
                    attempt_dir = tmp / ("authenticated" if cookie else "public")
                    attempt_dir.mkdir()
                    video = (video_downloader or _download_video)(result.canonical_url, attempt_dir, opts)
                except (DownloadError, ExtractorError, OSError, ValueError) as exc:
                    result.error = access_error(exc, platform)
                    return result
                return frames(video)

            return with_cookie_access(platform, settings, use_byo_cookie, result, download)
    except UrlGuardError as exc:
        hint = "Use resolve_link to inspect the image URLs directly." if "image note" in exc.message else None
        result.error = ErrorInfo(code=exc.code, message=exc.message, hint=hint)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        result.error = ErrorInfo(code="upstream_error", message="Could not read the video or write its JPEG frames.")
    return result
