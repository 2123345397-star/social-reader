import shutil
import struct
import subprocess
from pathlib import Path

import httpx
import pytest
from yt_dlp.utils import DownloadError

from social_reader import keyframes, url_guard
from social_reader.config import Settings
from social_reader.keyframes import extract_keyframes
from social_reader.schemas import MediaItem, ResolveResult
from social_reader.url_guard import UrlGuardError, guarded_public_media_download

VIDEO_ID = "yt:Ab1_CD2-ef3"
JPEG = b"\xff\xd8\xff\xe0\x00\x04ab\xff\xc2\x00\x0b\x08" + struct.pack(">HH", 120, 240) + b"\x01\x01\x11\x00\xff\xd9"


def unexpected(*_):
    pytest.fail("The video downloader should not be called")


@pytest.mark.parametrize(("key", "value"), [("count", 0), ("count", 13), ("count", True),
                                            ("max_width", 127), ("max_width", 2049), ("max_width", False)])
def test_limits(key, value):
    result = extract_keyframes(VIDEO_ID, **{key: value}, video_downloader=unexpected)
    assert not result.ok and result.error.code == "invalid_input"


@pytest.mark.parametrize(("input_value", "code"), [("missing.mp4", "not_found"), ("", "invalid_input"),
                                                  ("\x00.mp4", "invalid_input"), ("dir\n", "invalid_input"),
                                                  ("http://127.0.0.1/a", "ssrf_blocked")])
def test_invalid_source(input_value, code):
    result = extract_keyframes(input_value, settings=Settings(), video_downloader=unexpected)
    assert not result.ok and result.error.code == code


def test_directory_and_missing_binary(tmp_path):
    assert extract_keyframes(str(tmp_path)).error.code == "invalid_input"
    result = extract_keyframes(VIDEO_ID, settings=Settings(ffmpeg_path=str(tmp_path / "missing.exe")),
                               video_downloader=unexpected)
    assert not result.ok and result.source_type == "url" and result.error.code == "ffmpeg_unavailable"


@pytest.fixture
def installed_binaries(monkeypatch):
    monkeypatch.setattr(keyframes, "_binary", lambda name, configured: name)


def test_douyin_note(installed_binaries, monkeypatch):
    post = ResolveResult(platform="douyin", media_urls=[MediaItem(type="image", url="https://example.org/image")])
    monkeypatch.setattr(keyframes, "resolve_douyin", lambda *args, **kwargs: post)
    result = extract_keyframes("douyin:123", settings=Settings(), video_downloader=unexpected)
    assert not result.ok and result.platform == "douyin" and result.error.code == "invalid_input"
    assert "image note" in result.error.message and "resolve_link" in result.error.hint


def test_remote_cookie_retry_sampling_and_cleanup(tmp_path, installed_binaries):
    cookie = tmp_path / "sample.cookies"
    cookie.write_text("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tsid\ttest-secret\n")
    settings = Settings(youtube_cookies_file=str(cookie), keyframes_dir=str(tmp_path / "runs"))
    calls, downloads, seeks = [], [], []

    def download(url, tmp, opts):
        calls.append("cookiefile" in opts)
        assert url == "https://www.youtube.com/watch?v=Ab1_CD2-ef3"
        assert opts["noplaylist"] and opts["cachedir"] is False and opts["max_filesize"] == 256 * 1024**2
        if not calls[-1]:
            raise DownloadError("sign in")
        path = tmp / "movie"
        path.write_bytes(b"video")
        downloads.append(path)
        return path

    def extract(executable, source, target, width, t, count, timeout):
        assert source == downloads[0] and source.exists() and width == 240 and count == 1
        seeks.append(t)
        target.write_bytes(JPEG)

    result = extract_keyframes(VIDEO_ID, settings=settings, count=3, max_width=240, video_downloader=download,
                               probe_duration=lambda *_: 12, frame_extractor=extract)
    assert result.ok and result.auth_mode_used == "byo_cookie" and calls == [False, True]
    assert seeks == [f.timestamp_sec for f in result.frames] == [2, 6, 10]
    assert Path(result.output_dir).parent == tmp_path / "runs"
    assert [(f.index, f.width, f.height, f.size_bytes) for f in result.frames] == [
        (i, 240, 120, len(JPEG)) for i in (1, 2, 3)]
    assert all(Path(f.path).is_absolute() and Path(f.path).is_file() for f in result.frames)
    assert not downloads[0].parent.exists() and "test-secret" not in result.model_dump_json()


def test_missing_probe_uses_single_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(keyframes, "_binary", lambda name, configured: "ffmpeg" if name == "ffmpeg" else None)
    path = tmp_path / "source"
    path.write_bytes(b"video")

    def extract(exe, source, pattern, width, timestamp, count, timeout):
        assert timestamp is None and count == 2
        (pattern.parent / (pattern.name % 1)).write_bytes(JPEG)

    result = extract_keyframes(str(path), settings=Settings(), count=2, output_dir=str(tmp_path),
                               probe_duration=unexpected, frame_extractor=extract)
    assert result.ok and len(result.frames) == 1 and result.frames[0].timestamp_sec is None
    assert result.duration_sec is None and result.warnings and path.read_bytes() == b"video"


@pytest.mark.parametrize(("location", "code"), [
    ("https://other.example/stream", "ssrf_blocked"), ("https://203.0.113.1/x", "ssrf_blocked"),
    ("http://user@cdn.example/x", "ssrf_blocked"), ("https://cdn.example:1234/x", "ssrf_blocked"),
    ("file:///tmp/file", "invalid_input"),
])
def test_resolved_media_redirect_guard(tmp_path, location, code):
    requests = []

    def respond(request):
        assert request.url.host == "8.8.8.8"
        requests.append(request.headers["Host"])
        return httpx.Response(302, headers={"Location": location})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client, pytest.raises(UrlGuardError) as error:
        guarded_public_media_download("https://video.douyinvod.com/file", tmp_path / "video", timeout=1,
                                      max_redirects=2, headers={}, client=client,
                                      resolver=lambda host: ["10.0.0.1" if host == "other.example" else "8.8.8.8"])
    assert error.value.code == code and requests == ["video.douyinvod.com"]


@pytest.mark.parametrize("over_limit", [False, True])
def test_media_download_cap(tmp_path, monkeypatch, over_limit):
    monkeypatch.setattr(url_guard, "MEDIA_LIMIT", 4)

    def respond(request):
        assert "Cookie" not in request.headers
        assert request.url.host == "8.8.8.8"
        assert request.headers["Host"] == request.extensions["sni_hostname"]
        if request.headers["Host"] == "first.example":
            return httpx.Response(302, headers={"Location": "https://cdn.example/file"})
        return httpx.Response(200, stream=httpx.ByteStream(b"12345" if over_limit else b"1234"))

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        options = dict(timeout=1, max_redirects=1, headers={"Cookie": "must-not-forward"}, resolver=lambda _: ["8.8.8.8"], client=client)
        target = tmp_path / "video"
        if over_limit:
            with pytest.raises(UrlGuardError, match="download limit"):
                guarded_public_media_download("https://first.example/v", target, **options)
        else:
            assert guarded_public_media_download("https://first.example/v", target, **options).read_bytes() == b"1234"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="Requires a local FFmpeg installation")
def test_real_local_ffmpeg(tmp_path):
    source = tmp_path / "synthetic video.mp4"
    subprocess.run([shutil.which("ffmpeg"), "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc=duration=2:size=320x240:rate=10", "-c:v", "mpeg4", "-pix_fmt", "yuv420p",
                    str(source)], stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=30, shell=False)
    out = tmp_path / "frames"
    result = extract_keyframes(str(source), count=4, max_width=240, output_dir=str(out), settings=Settings())
    assert result.ok, result
    assert result.source_type == "local_file" and result.platform == "local" and len(result.frames) == 4
    assert [f.timestamp_sec for f in result.frames] == [0.25, 0.75, 1.25, 1.75]
    assert source.is_file() and len(list(out.iterdir())) == 4
    for frame in result.frames:
        assert Path(frame.path).is_file() and Path(frame.path).parent == out
        assert 0 < frame.width <= 240 and frame.height > 0 and frame.size_bytes > 0

    sequential = extract_keyframes(str(source), count=4, output_dir=str(out),
                                   settings=Settings(ffprobe_path=str(tmp_path / "missing")))
    assert sequential.ok and len(sequential.frames) == 4 and sequential.duration_sec is None
    assert all(f.timestamp_sec is None for f in sequential.frames)
    assert len(list(out.iterdir())) == 8

    sheet_dir = tmp_path / "sheet"
    sheet = extract_keyframes(
        str(source), count=4, max_width=480, start_sec=0.4, end_sec=1.6, contact_sheet=True,
        output_dir=str(sheet_dir), settings=Settings(),
    )
    assert sheet.ok and sheet.contact_sheet_path and Path(sheet.contact_sheet_path).is_file()
    assert sheet.frames[0].width <= 480
    assert [f.timestamp_sec for f in sheet.frames] == [0.55, 0.85, 1.15, 1.45]
    assert len(list(sheet_dir.iterdir())) == 1

    # Regression: default count=6 & max_width=1024 yields cols=3 (1024 // 3 = 341, odd);
    # pad on yuvj420p requires even tile_w/tile_h.
    default_sheet_dir = tmp_path / "sheet_default"
    default_sheet = extract_keyframes(
        str(source), count=6, max_width=1024, contact_sheet=True,
        output_dir=str(default_sheet_dir), settings=Settings(),
    )
    assert default_sheet.ok, default_sheet
    assert default_sheet.contact_sheet_path and Path(default_sheet.contact_sheet_path).is_file()
    assert len(default_sheet.frames) == 6 and len(list(default_sheet_dir.iterdir())) == 1
    assert default_sheet.frames[0].width <= 1024
    narrow = extract_keyframes(str(source), count=12, max_width=128, contact_sheet=True,
                               output_dir=str(tmp_path / "narrow"), settings=Settings())
    assert narrow.ok and narrow.frames[0].width == 124
    assert default_sheet.frames[0].width % 2 == 0 and default_sheet.frames[0].height % 2 == 0


def test_compose_sheet_uses_even_tile_dimensions(tmp_path, monkeypatch):
    frames = []
    for i in range(1, 7):
        frame = tmp_path / f"frame-{i:02d}.jpg"
        frame.write_bytes(JPEG)
        frames.append(frame)

    captured = []

    def fake_run(args, timeout, cwd=None):
        captured.append(args)

    monkeypatch.setattr(keyframes, "_run", fake_run)
    keyframes._compose_sheet("ffmpeg", frames, tmp_path / "sheet.jpg", 1024, 30.0)
    vf = captured[0][captured[0].index("-vf") + 1]
    assert "scale=336:168:force_original_aspect_ratio=decrease:force_divisible_by=2," in vf
    assert "pad=336:168:(ow-iw)/2:(oh-ih)/2:black," in vf


def test_time_window_validation_and_contact_sheet_offline(tmp_path, installed_binaries):
    source = tmp_path / "local.mp4"
    source.write_bytes(b"video")

    assert extract_keyframes(str(source), start_sec=-1).error.code == "invalid_input"
    assert extract_keyframes(str(source), start_sec=5, end_sec=5).error.code == "invalid_input"
    assert extract_keyframes(str(source), start_sec=True).error.code == "invalid_input"
    assert extract_keyframes(
        str(source), start_sec=10, probe_duration=lambda *_: 5.0, frame_extractor=lambda *_: None,
    ).error.code == "invalid_input"

    seen_times = []

    def fake_extract(exe, video, target, width, t, count, timeout):
        seen_times.append(t)
        target.write_bytes(JPEG)

    def fake_sheet(exe, frames, target, max_width, timeout):
        assert len(frames) == 4
        target.write_bytes(JPEG)

    out = tmp_path / "out_sheet"
    res = extract_keyframes(
        str(source), count=4, start_sec=10, end_sec=20, contact_sheet=True, output_dir=str(out),
        probe_duration=lambda *_: 60.0, frame_extractor=fake_extract, sheet_composer=fake_sheet,
    )
    assert res.ok and seen_times == [11.25, 13.75, 16.25, 18.75]
    assert res.contact_sheet_path and Path(res.contact_sheet_path).is_file()
    assert len(list(out.iterdir())) == 1 and all(f.path == res.contact_sheet_path for f in res.frames)


def test_douyin_video_is_pinned_and_cleaned_up(tmp_path, installed_binaries):
    from json import dumps

    config = Settings(douyin_cookies_file=str(tmp_path / "douyin.cookies"))
    Path(config.douyin_cookies_file).write_text(
        "# Netscape HTTP Cookie File\n.iesdouyin.com\tTRUE\t/\tTRUE\t0\tsid\tlocal-token\n"
    )
    seen, downloaded = [], []

    def respond(request):
        seen.append((request.headers["Host"], request.headers.get("Cookie")))
        if request.headers["Host"] == "www.iesdouyin.com":
            post = {"aweme_id": "123", "video": {"play_addr": {"url_list": ["https://video.cdn.example/1"]}}}
            data = {"loaderData": {"video_main": {"videoInfoRes": {"item_list": [post]}}}}
            return httpx.Response(200, text="window._ROUTER_DATA=" + dumps(data))
        assert request.url.host == "8.8.8.8"
        return httpx.Response(200, content=b"video")

    def extract(exe, video, target, width, t, count, timeout):
        assert video.read_bytes() == b"video"
        downloaded.append(video)
        target.write_bytes(JPEG)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = extract_keyframes("douyin:123", count=1, settings=config, http_client=client,
                                   use_byo_cookie=True, resolver=lambda _: ["8.8.8.8"], output_dir=str(tmp_path),
                                   probe_duration=lambda *_: 2, frame_extractor=extract)
    assert result.ok and result.auth_mode_used == "byo_cookie" and len(result.frames) == 1
    assert seen == [("www.iesdouyin.com", "sid=local-token"), ("video.cdn.example", None)]
    assert not downloaded[0].parent.exists()


@pytest.mark.parametrize("duration,count", [(3, 2), (6.9, 3), (15, 6)])
def test_static_fast_visual_ocr_and_download_limits(tmp_path, installed_binaries, monkeypatch, duration, count):
    from social_reader import ocr

    def download(url, tmp, opts):
        assert opts["max_filesize"] == 1024**2 and "height<=360" in opts["format"]
        path = tmp / "video"
        path.touch()
        return path

    calls = []
    def tesseract(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(ocr, "_installed", lambda *a: {"eng"})
    monkeypatch.setattr(ocr.subprocess, "run", tesseract)
    monkeypatch.setattr(keyframes, "_pixels", lambda exe, paths, timeout: [bytes([100+i%2])*32 for i in range(len(paths))])
    settings = Settings(max_download_mb=0, preview_max_height=360)
    result = extract_keyframes(VIDEO_ID, settings=settings, fast_visual=True, ocr=True, ocr_region="auto",
                               output_dir=str(tmp_path), video_downloader=download, probe_duration=lambda *a: duration,
                               frame_extractor=lambda exe, src, path, *a: path.write_bytes(JPEG))
    assert result.ok and len(result.frames) == count and len(calls) == 1
    assert result.ocr_metrics["fast_visual_mode"] and result.ocr_metrics["skipped_ocr_frames"] == count - 1
    assert Settings(max_download_mb=999).max_download_bytes == url_guard.MEDIA_LIMIT


def test_direct_download_configured_limit(tmp_path):
    def respond(request):
        return httpx.Response(200, stream=httpx.ByteStream(b"12345"))
    with httpx.Client(transport=httpx.MockTransport(respond)) as client, pytest.raises(UrlGuardError) as error:
        guarded_public_media_download("https://cdn.example/movie", tmp_path / "video", timeout=1, max_redirects=1,
                                      headers={}, client=client, resolver=lambda host: ["8.8.8.8"], max_download_bytes=4)
    assert error.value.code == "too_large" and not (tmp_path / "video").exists()
