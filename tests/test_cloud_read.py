import json
import os
import ssl
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import httpx
import pytest
import requests
from yt_dlp.utils import DownloadError

from social_reader import _deadline, _media_cache, cli, keyframes, ocr, transcript, url_guard
from social_reader.adapters import _ytdlp, bilibili, x, youtube
from social_reader.config import Settings
from social_reader.schemas import ErrorInfo, KeyframeItem, KeyframeResult, ResolveResult, TranscriptResult

URL = "https://youtu.be/Rww7zst5XhA"


@pytest.mark.parametrize("failure", [True, False])
def test_telemetry_before_vad_and_model(monkeypatch, tmp_path, capfd, failure):
    calls = []
    keys = ["HF_HUB_DISABLE_TELEMETRY", "DO_NOT_TRACK", "ORT_DISABLE_TELEMETRY", "HF_HUB_DISABLE_PROGRESS_BARS"]
    for key in keys:
        monkeypatch.delenv(key, raising=False)

    def disable():
        assert all(os.environ.get(key) == "1" for key in keys)
        calls.append("disable")
        os.write(1, b"native diagnostic\n")
        if failure:
            raise RuntimeError("optional API")

    class Model:
        def __init__(self, *args, **kwargs):
            calls.append("load")

        def transcribe(self, *args, **kwargs):
            return [NS(start=0, text="hello")], NS(language="en")

    def detect(*args):
        calls.append("vad")
        return [{"start": 0, "end": 10000}]

    class Samples(list):
        min = max = lambda self: .1

    monkeypatch.setitem(sys.modules, "onnxruntime", NS(disable_telemetry_events=disable))
    monkeypatch.setitem(sys.modules, "faster_whisper", NS(WhisperModel=Model))
    monkeypatch.setitem(sys.modules, "faster_whisper.vad", NS(VadOptions=NS, get_speech_timestamps=detect))
    monkeypatch.setattr(transcript, "_decode_audio", lambda *_: Samples([1]))
    source = tmp_path / "speech"
    source.touch()
    transcript.clear_asr_model_cache()
    assert cli.main(["transcript", str(source), "--asr"]) == 0
    transcript.clear_asr_model_cache()
    out, err = capfd.readouterr()
    assert json.loads(out)["full_text"] == "hello" and "native diagnostic" in err
    assert calls == ["disable", "vad", "load"]


@pytest.mark.parametrize("exc", [TimeoutError(), httpx.ReadTimeout(""), requests.exceptions.Timeout(),
                                 subprocess.TimeoutExpired(["secret"], 12), DownloadError("SSL handshake timed out")])
def test_timeout_classification(exc):
    for error in (url_guard.classify_network_error(exc, label="test"), _ytdlp.access_error(exc, "youtube")):
        assert error.code == "timeout" and "--total-timeout" in error.hint


def test_deadline_caps_requests_and_retries(monkeypatch):
    now = [1.]
    monkeypatch.setattr(_deadline, "perf_counter", lambda: now[0])
    with _deadline.budget(9) as deadline:
        now[0] += 3
        opts = _ytdlp.options(Settings(), "youtube")
        assert opts["socket_timeout"] == deadline.remaining(20) == 6
        assert all(opts[k] == 1 for k in ("retries", "extractor_retries", "fragment_retries", "file_access_retries"))
        now[0] += 6
        with pytest.raises(url_guard.UrlGuardError) as exc:
            deadline.remaining(1)
        assert exc.value.code == "timeout"


def test_youtube_session_and_no_fallback_after_expiry(monkeypatch):
    now = [1.]
    monkeypatch.setattr(_deadline, "perf_counter", lambda: now[0])
    request = Mock()
    monkeypatch.setattr(youtube.Session, "request", request)

    class API:
        def __init__(self, http_client):
            self.client = http_client

        def list(self, video_id):
            self.client.get(URL)
            now[0] += 21
            return [NS(language_code="en", fetch=lambda: pytest.fail("expired track"))]

    monkeypatch.setattr(youtube, "YouTubeTranscriptApi", API)
    with _deadline.budget(21):
        result = youtube.fetch_youtube_subtitles("Rww7zst5XhA", ytdlp_extract=lambda *_: pytest.fail("expired"))
    assert request.call_args.kwargs["timeout"] == (10, 20)
    assert result.error.code == "timeout"


def test_console_stuck_transcript_keeps_resolve():
    script = """
import sys, time
from social_reader import cli
from social_reader.schemas import ResolveResult
cli.resolve_link = lambda *a, **kw: ResolveResult(platform='youtube', title='kept')
cli.get_transcript = lambda *a, **kw: time.sleep(60)
sys.argv = ['social-reader', 'read', 'example', '--keyframes', '--total-timeout', '.3', '--progress']
sys.exit(cli.main())
"""
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, timeout=12, check=True)
    data = json.loads(proc.stdout)
    assert data["resolve"]["title"] == "kept" and data["partial_success"] and not data["content_read"]
    assert data["content_status"] == "metadata_only" and len(proc.stdout.splitlines()) == 1
    for name in ("transcript", "keyframes"):
        assert data[name]["error"]["code"] == "timeout" and data[name]["error"]["stage"] == name
    assert data["timings_ms"]["total_ms"] < 2000 and b"transcript done" in proc.stderr


@pytest.mark.parametrize("exc", [TimeoutError("SSL handshake timed out"), httpx.ReadTimeout(""),
                                 httpx.RemoteProtocolError(""), ConnectionResetError()])
def test_retry_x(monkeypatch, exc):
    sleep = Mock()
    monkeypatch.setattr(url_guard, "sleep", sleep)
    fetch = Mock(side_effect=[exc, exc, (200, {"tweet": {"text": "hello"}})])
    assert x.resolve_x("https://x.com/i/status/20", fetch_json=fetch).ok
    assert fetch.call_count == 3 and [c.args[0] for c in sleep.call_args_list] == [.4, 1]


@pytest.mark.parametrize("status", [401, 403, 404, 410, 412, 429, None])
def test_no_access_retry(status):
    fetch = Mock(return_value=(status, {}))
    if not status:
        fetch.side_effect = ssl.SSLCertVerificationError("CERTIFICATE_VERIFY_FAILED")
    assert not x.resolve_x("https://x.com/i/status/20", fetch_json=fetch).ok
    assert fetch.call_count == 1


@pytest.mark.parametrize("code", [-352, -412, "voucher", "timeout"])
def test_bili_fallback_risk_and_timeout(code, monkeypatch):
    monkeypatch.setattr(url_guard, "sleep", lambda _: None)

    def respond(request):
        if code == "timeout":
            raise httpx.ConnectTimeout("")
        return httpx.Response(200, json={"code": code, "data": {"v_voucher": code == "voucher"}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = bilibili.resolve_bilibili("https://www.bilibili.com/video/av1", http_client=client,
                                           resolver=lambda _: ["8.8.8.8"],
                                           ytdlp_extract=Mock(side_effect=DownloadError("HTTP 412 unavailable")))
    assert result.error.code == ("timeout" if code == "timeout" else "rate_limited")


def test_cloud_doctor(monkeypatch, capsys):
    monkeypatch.setenv("HTTPS_PROXY", "https://user:secret@proxy.test")
    monkeypatch.setenv("SOCIAL_READER_X_COOKIES_FILE", "secret")
    monkeypatch.setenv("DOUYIN_API_TOKEN", "secret")
    monkeypatch.delenv("SOCIAL_READER_ALLOW_FAKE_IP", raising=False)
    assert cli.main(["doctor", "--cloud"]) == 0
    out, err = capsys.readouterr()
    assert "secret" not in out + err
    report = json.loads(out)
    assert set(report["asr"]) == {"numpy", "faster_whisper", "onnxruntime", "socksio"}
    assert "languages" in report["tesseract"] and "path" in report["ffprobe"]
    network = report["network"]
    assert all(network[k] for k in ("cloud_mode", "trust_env_proxy", "use_system_certs", "env_proxy_present"))
    assert not network["allow_fake_ip"]
    monkeypatch.setenv("SOCIAL_READER_CLOUD", "1")
    assert Settings.from_env().trust_env_proxy
    assert cli.main(["doctor", "--allow-fake-ip"]) == 0
    assert json.loads(capsys.readouterr().out)["network"]["allow_fake_ip"]
    for ip in ("127.0.0.1", "10.1.2.3", "100.64.0.1", "169.254.169.254"):
        assert not url_guard.is_public_ip(ip, allow_fake_ip=True)


def test_progress_lean_fallback(monkeypatch, capsys):
    monkeypatch.setattr(cli, "resolve_link", lambda *a, **kw: ResolveResult(platform="youtube"))
    monkeypatch.setattr(cli, "get_transcript", lambda *a, **kw: TranscriptResult(
        platform="youtube", ok=False, subtitle_status="no_public_subtitles",
        error=ErrorInfo(code="asr_unavailable", message="missing")))

    def frames(*args, **kwargs):
        assert kwargs["ocr"] and kwargs["settings"].cloud_mode and kwargs["settings"].timeout_sec == 50
        _deadline.downloaded(2100000)
        return KeyframeResult(contact_sheet_path="sheet", ocr_text="[00:05] hello", ocr_quality="high",
                              frames=[KeyframeItem(index=1, path="sheet", size_bytes=100, timestamp_sec=5, ocr_text="hello")])

    monkeypatch.setattr(cli, "extract_keyframes", frames)
    assert cli.main(["read", URL + "?sign=secret&auth_key=secret", "--progress", "--asr", "--timeout", "50",
                     "--cloud", "--keyframes-on-no-speech", "--ocr", "--lean"]) == 0
    out, err = capsys.readouterr()
    assert "secret" not in err and "2100000 bytes" in err and "asr_unavailable" in err
    data = json.loads(out)
    assert data["content_read"] and data["partial_success"] and data["content_status"] == "visual"
    assert data["stages"] == dict(resolve="ok", subtitles="no_public_subtitles", asr="asr_unavailable",
                                  keyframes="ok", ocr="ok")
    assert data["transcript"]["error"]["code"] == "asr_unavailable"
    assert data["keyframes"]["frames"] == [{"index": 1, "timestamp_sec": 5}]


@pytest.mark.parametrize("region", ["auto", "full", "subtitle"])
def test_ocr_noise_and_preprocessing(tmp_path, monkeypatch, region):
    frame = tmp_path / "original.jpg"
    frame.write_bytes(b"x" * 200)
    filters = []

    def run(args, **kwargs):
        if args[0] == "ffmpeg":
            filters.append(args[args.index("-vf") + 1])
            Path(args[-1]).write_bytes(b"processed")
            return
        assert kwargs["env"]["OMP_THREAD_LIMIT"] == "1"
        if args[1] == "--list-langs":
            return NS(stdout=b"eng", stderr=b"")
        if "crop" in filters[-1]:
            text = b"I a E\n4A ll\n!! 4\nAB"
        else:
            text = (
                "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
                "5\t1\t1\t1\t1\t1\t10\t10\t50\t20\t92\tAn\n"
                "5\t1\t1\t1\t1\t2\t65\t10\t90\t20\t91\tEnglish\n"
                "5\t1\t1\t1\t1\t3\t160\t10\t80\t20\t90\tphrase\n"
            ).encode()
        return NS(stdout=text, stderr=b"", returncode=0)

    monkeypatch.setattr(ocr.subprocess, "run", run)
    result = KeyframeResult()
    ocr.read_frames([(1, 0, frame, None)], result, "test-ocr", ["en"], 5, "ffmpeg", region)
    assert frame.read_bytes() == b"x" * 200
    if region == "subtitle":
        assert not result.ocr_text and result.ocr_quality == "none"
    else:
        assert "1280" in filters[-1] and "format=gray" in filters[-1]
        assert result.ocr_quality == "high" and len(filters) == (2 if region == "auto" else 1)


@pytest.mark.parametrize("platform,url", [("youtube", URL), ("bilibili", "https://www.bilibili.com/video/av2"),
                                          ("x", "https://x.com/i/status/20")])
def test_one_muxed_download(monkeypatch, tmp_path, capsys, platform, url):
    monkeypatch.setattr(_media_cache, "_entries", {})
    monkeypatch.setattr(_media_cache, "_root", NS(name=str(tmp_path)))
    monkeypatch.setattr(cli, "resolve_link", lambda *a, **kw: ResolveResult(platform=platform, canonical_url=url))
    monkeypatch.setitem(sys.modules, "faster_whisper", NS(WhisperModel=None))
    monkeypatch.setattr(transcript, "_decode_audio", lambda *_: [])
    monkeypatch.setattr(keyframes, "_binary", lambda name, _: name)
    monkeypatch.setattr(keyframes, "_duration", lambda *_: 5)
    jpeg = b"\xff\xd8\xff\xc2\x00\x0b\x08\x00\x78\x00\xf0\x01\x01\x11\x00\xff\xd9"
    monkeypatch.setattr(keyframes, "_extract", lambda *a: a[2].write_bytes(jpeg))
    calls = []

    def download(url, directory, opts, result):
        calls.append(opts["format"])
        path = directory / "media"
        path.write_bytes(b"media")
        return path, "video"

    monkeypatch.setattr(keyframes, "_download_video", download)
    assert cli.main(["read", url, "--no-subtitles", "--asr", "--keyframes-on-no-speech",
                     "--no-contact-sheet", "--count", "1", "--out", str(tmp_path)]) == 0
    data = json.loads(capsys.readouterr().out)
    assert calls == [keyframes.MUXED_FORMAT] and data["keyframes"]["ok"]
    assert data["stages"]["asr"] == "no_speech_vad"


@pytest.mark.parametrize("code", ["ssrf_blocked", "auth_required", "tls_error", "rate_limited", "not_found"])
def test_terminal_access_error_stops_compound_read(monkeypatch, capsys, code):
    monkeypatch.setattr(cli, "resolve_link", lambda *a, **kw: ResolveResult(
        ok=False, platform="youtube", error=ErrorInfo(code=code, message="blocked")))
    monkeypatch.setattr(cli, "get_transcript", lambda *a, **kw: pytest.fail("second request"))
    monkeypatch.setattr(cli, "extract_keyframes", lambda *a, **kw: pytest.fail("second request"))
    assert cli.main(["read", URL, "--keyframes"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["stages"]["resolve"] == code and data["content_status"] == "unavailable"


@pytest.mark.parametrize("video_id", ["Rww7zst5XhA", "jNQXAC9IVRw"])
def test_youtube_metadata_preserved_on_download_denial(monkeypatch, capsys, video_id):
    monkeypatch.setattr(cli, "resolve_link", lambda *a, **kw: ResolveResult(
        platform="youtube", title="Metadata", text_content="description"))
    monkeypatch.setattr(keyframes, "_binary", lambda name, _: name)
    download = Mock(side_effect=DownloadError("Video unavailable. Sign in to confirm you're not a bot."))
    monkeypatch.setattr(keyframes, "_download_video", download)
    assert cli.main(["read", f"https://youtu.be/{video_id}", "--no-transcript", "--keyframes"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert download.call_count == 1 and data["stages"]["keyframes"] == "auth_required"
    assert data["partial_success"] and not data["content_read"] and data["content_status"] == "metadata_only"


def test_probe_timeout(tmp_path, monkeypatch):
    path = tmp_path / "source"
    path.touch()
    monkeypatch.setattr(keyframes, "_binary", lambda name, _: name)
    result = keyframes.extract_keyframes(str(path), probe_duration=Mock(side_effect=subprocess.TimeoutExpired("x", 1)))
    assert result.error.code == "timeout" and result.error.stage == "probe"
    assert "probe_ms" in result.timings_ms


@pytest.mark.parametrize("mode", ["text", "image", "transcript", "mixed"])
def test_content_modes(monkeypatch, capsys, mode):
    post = ResolveResult(platform="x", text_content="real post",
                         media_status="confirmed_non_av" if mode in ("text", "image") else "confirmed_av", media_urls=[
        {"type": "image" if mode == "image" else "video", "url": URL}] if mode != "text" else [])
    monkeypatch.setattr(cli, "resolve_link", lambda *a, **kw: post)
    monkeypatch.setattr(cli, "get_transcript", lambda *a, **kw: TranscriptResult(platform="x", source="subtitles", full_text="speech"))
    monkeypatch.setattr(cli, "extract_keyframes", lambda *a, **kw: KeyframeResult(
        frames=[KeyframeItem(index=1, path="sheet", size_bytes=300)]))
    flags = ["--no-transcript"] if mode in ("text", "image") else ["--keyframes"] if mode == "mixed" else []
    assert cli.main(["read", URL, *flags]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["content_read"] and not data["partial_success"]
    assert data["content_status"] == {"image": "text"}.get(mode, mode)
    assert data["visual_content_available"] == (mode == "mixed")
    assert data["image_links_available"] == (mode == "image")


def test_unavailable_ocr_and_noise():
    result = KeyframeResult()
    ocr.read_frames([], result, None, ["zh"], 3, None, "auto")
    assert result.ocr_quality == "unavailable"
    assert ocr._lines("I a E\n4A ll\n你好\nA useful phrase\n!!12?") == ["你好", "A useful phrase"]


def test_cloud_proxy_validation_and_fake_ip(monkeypatch):
    monkeypatch.setenv("https_proxy", "ftp://proxy.example")
    monkeypatch.delenv("NO_PROXY", raising=False)
    with pytest.raises(url_guard.UrlGuardError):
        _ytdlp.options(Settings(cloud_mode=True), "youtube")
    assert not url_guard.is_public_ip("198.18.0.1", allow_fake_ip=Settings(cloud_mode=True).allow_fake_ip)
    assert url_guard.is_public_ip("198.18.0.1", allow_fake_ip=True)
    assert not url_guard._is_fake_ip("198.20.0.1")


def test_real_x_opener_backoff_and_budget(monkeypatch):
    opener = Mock()
    opener.open.side_effect = TimeoutError("SSL handshake timed out")
    monkeypatch.setattr(x, "build_opener", lambda *args: opener)
    sleep = Mock()
    monkeypatch.setattr(url_guard, "sleep", sleep)
    with _deadline.budget(.2), pytest.raises(TimeoutError):
        x._fetch_json(x.API, 30, "test")
    assert opener.open.call_count == 1 and not sleep.called
    assert 0 < opener.open.call_args.kwargs["timeout"] <= .2
    with pytest.raises(TimeoutError):
        x._fetch_json(x.API, 30, "test")
    assert opener.open.call_count == 4 and sleep.call_count == 2


def test_tsv_confidence_watermarks_and_real_phrases():
    rows = ["level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"]
    for index, (word, conf, height) in enumerate([("Noise", 59, 30), ("Logo", 97, 8), ("Go on", 88, 30),
                                                ("你好", 88, 30), ("4A ll", 88, 30)]):
        rows.append(f"5\t1\t1\t1\t{index}\t1\t1\t1\t72\t{height}\t{conf}\t{word}")
    assert ocr._lines("\n".join(rows), (1280, 720)) == ["Go on", "你好"]


def test_doctor_failed_probe(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_binary", lambda *a: sys.executable)
    monkeypatch.setattr(cli, "_installed", Mock(side_effect=subprocess.TimeoutExpired("secret", 5)))
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "secret" not in out and not json.loads(out)["tesseract"]["language_probe_ok"]


def test_timeout_with_budget_left_attempts_frames(monkeypatch, capsys):
    monkeypatch.setattr(cli, "resolve_link", lambda *a, **k: ResolveResult(platform="youtube", title="kept"))
    monkeypatch.setattr(cli, "get_transcript", Mock(side_effect=TimeoutError("Cookie: secret")))
    monkeypatch.setattr(cli, "extract_keyframes", lambda *a, **k: KeyframeResult(
        frames=[KeyframeItem(index=1, path="sheet", size_bytes=10)]))
    assert cli.main(["read", URL, "--keyframes-on-no-speech", "--progress"]) == 0
    out, err = capsys.readouterr()
    data = json.loads(out)
    assert "secret" not in out + err
    assert data["transcript"]["error"]["code"] == "timeout" and data["keyframes"]["ok"]
    assert data["content_status"] == "visual" and data["partial_success"]


@pytest.mark.parametrize("stage", ["vad", "model_load"])
def test_backend_failure_json(tmp_path, monkeypatch, capsys, stage):
    source = tmp_path / "clip"
    source.touch()

    class Samples(list):
        min = max = lambda self: .5

    transcript.clear_asr_model_cache()
    monkeypatch.setattr(transcript, "_decode_audio", lambda *_: Samples([1]))
    monkeypatch.setattr(transcript, "_speech_seconds", Mock(side_effect=RuntimeError("secret") if stage == "vad" else None,
                                                             return_value=1))
    monkeypatch.setitem(sys.modules, "faster_whisper", NS(WhisperModel=Mock(side_effect=RuntimeError("secret"))))
    assert cli.main(["transcript", str(source), "--asr", "--progress"]) == 1
    out, err = capsys.readouterr()
    assert len(out.splitlines()) == 1 and "secret" not in out + err
    assert stage in json.loads(out)["error"]["message"]


@pytest.mark.parametrize(("code", "expected_token"), [
    (-352, "code -352"),
    (-412, "code -412"),
    ("voucher", "v_voucher"),
])
def test_bilibili_preserves_raw_risk_control_codes(code, expected_token, monkeypatch):
    monkeypatch.setattr(url_guard, "sleep", lambda _: None)

    def respond(request):
        return httpx.Response(200, json={"code": 0 if code == "voucher" else code,
                                         "data": {"v_voucher": "challenge" if code == "voucher" else None}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = bilibili.resolve_bilibili(
            "https://www.bilibili.com/video/av1", http_client=client,
            resolver=lambda _: ["8.8.8.8"],
            ytdlp_extract=Mock(side_effect=DownloadError("HTTP Error 412: Precondition Failed")),
        )
    assert result.error.code == "rate_limited" and expected_token in result.error.message

    http_412 = _ytdlp.access_error(DownloadError("HTTP Error 412: Precondition Failed"), "bilibili")
    assert http_412.code == "rate_limited" and "HTTP 412" in http_412.message
    http_429 = _ytdlp.access_error(DownloadError("HTTP Error 429: Too Many Requests"), "youtube")
    assert http_429.code == "rate_limited" and "HTTP 429" in http_429.message


def test_x_display_title_fallback_and_captionless_fast_path(monkeypatch, capsys):
    payload = {
        "code": 200,
        "tweet": {
            "id": "20",
            "text": "Native X video caption line\nSecond line",
            "author": {"name": "Creator", "screen_name": "creator"},
            "media": {"videos": [{"url": URL, "duration": 30.0}]},
        },
    }
    monkeypatch.setattr(_media_cache, "_lookups", {})
    monkeypatch.setattr(x, "_fetch_json", Mock(return_value=(200, payload)))
    monkeypatch.setattr(transcript, "extract_info", lambda *a, **kw: pytest.fail("yt-dlp should not run on captionless X video"))

    assert cli.main(["read", "https://x.com/i/status/20", "--progress"]) == 0
    out, err = capsys.readouterr()
    data = json.loads(out)
    assert data["resolve"]["title"] is None
    assert data["resolve"]["display_title"] == "Native X video caption line"
    assert data["stages"]["subtitles"] == "no_public_subtitles"
    assert err.count("resolve start") == 1


def test_youtube_keyframe_failure_preserves_http_status_and_cover_hint(monkeypatch, capsys):
    monkeypatch.setattr(_media_cache, "_lookups", {})
    cover_url = "https://img.example/image"
    monkeypatch.setattr(cli, "resolve_link", lambda *a, **kw: ResolveResult(
        platform="youtube", id="Rww7zst5XhA", canonical_url="https://www.youtube.com/watch?v=Rww7zst5XhA",
        title="Demo", media_urls=[{"type": "image", "url": cover_url}],
    ))
    monkeypatch.setattr(keyframes, "_binary", lambda name, _: name)
    monkeypatch.setattr(keyframes, "_download_video", Mock(
        side_effect=DownloadError("HTTP Error 403: Forbidden (nsig signature expired)")
    ))

    assert cli.main(["read", URL, "--no-transcript", "--keyframes"]) == 0
    data = json.loads(capsys.readouterr().out)
    kf = data["keyframes"]
    assert not kf["ok"] and kf["error"]["code"] == "auth_required"
    assert "HTTP 403" in kf["error"]["message"] and "signature/token" in kf["error"]["message"]
    assert data["content_status"] == "metadata_only" and not data["visual_content_available"]
    assert cover_url in kf["error"]["hint"]
    assert any(cover_url in w for w in kf["warnings"])


def test_hanging_subtitles_hard_timeout_preserves_resolve_and_runs_keyframes(monkeypatch, capsys):
    import threading
    import time as _time

    stop = threading.Event()
    monkeypatch.setattr(cli, "resolve_link", lambda *a, **kw: ResolveResult(
        platform="youtube", id="Rww7zst5XhA", canonical_url="https://www.youtube.com/watch?v=Rww7zst5XhA", title="Kept"
    ))
    monkeypatch.setattr(transcript, "fetch_youtube_subtitles", lambda *a, **kw: stop.wait(60))
    monkeypatch.setattr(cli, "extract_keyframes", lambda *a, **kw: KeyframeResult(
        platform="youtube", frames=[KeyframeItem(index=1, path="sheet", size_bytes=100)]
    ))
    started = _time.perf_counter()
    try:
        assert cli.main(["read", URL, "--subtitles-timeout", "0.3", "--total-timeout", "10", "--keyframes"]) == 0
    finally:
        stop.set()
    elapsed = _time.perf_counter() - started
    assert elapsed < 3.0
    data = json.loads(capsys.readouterr().out)
    assert data["resolve"]["title"] == "Kept"
    assert data["transcript"]["error"]["code"] == "timeout"
    assert data["transcript"]["timeout_stage"] == "subtitles"
    assert "Subtitles stage timed out" in data["transcript"]["error"]["hint"]
    assert data["keyframes"]["ok"] and data["content_status"] == "visual"


def test_youtube_audio_prefers_original_over_dubbed_auto():
    info = {
        "title": "Shorts Demo",
        "language": "en",
        "duration": 20,
        "formats": [
            {"url": "https://media.example/video", "width": 720, "height": 1280, "vcodec": "avc1", "acodec": "none"},
            {"url": "https://media.example/ta?acont=dubbed-auto:lang=ta", "vcodec": "none", "acodec": "opus",
             "abr": 160, "language": "ta", "format_note": "Tamil (auto-dubbed)"},
            {"url": "https://media.example/en?acont=original", "vcodec": "none", "acodec": "opus",
             "abr": 128, "language": "en", "language_preference": 10, "format_note": "English (original)"},
        ],
    }
    res = _ytdlp.normalize(info, "youtube", "Ab1_CD2-ef3", "https://www.youtube.com/watch?v=Ab1_CD2-ef3")
    audio_urls = [m.url for m in res.media_urls if m.type == "audio"]
    assert audio_urls == ["https://media.example/en?acont=original"]


def test_ocr_rejects_noise_and_static_watermark(tmp_path, monkeypatch):
    frames = []
    for i in range(1, 5):
        p = tmp_path / f"f{i}.jpg"
        p.write_bytes(b"x" * 200)
        frames.append((i, float(i), p, None))

    def fake_run(args, **kwargs):
        if args[0] == "ffmpeg":
            Path(args[-1]).write_bytes(b"img")
            return NS(stdout=b"", stderr=b"", returncode=0)
        if args[1] == "--list-langs":
            return NS(stdout=b"eng", stderr=b"", returncode=0)
        tsv = (
            "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
            "5\t1\t1\t1\t1\t1\t10\t10\t50\t20\t90\t@NASA\n"
            "5\t1\t1\t1\t2\t1\t10\t40\t10\t20\t88\t|\n"
            "5\t1\t1\t1\t2\t2\t25\t40\t10\t20\t85\ta\n"
            "5\t1\t1\t1\t2\t3\t40\t40\t10\t20\t80\t/\n"
        ).encode()
        return NS(stdout=tsv, stderr=b"", returncode=0)

    monkeypatch.setattr(ocr.subprocess, "run", fake_run)
    res = KeyframeResult()
    meta = {}
    ocr.read_frames(frames, res, "test-ocr", ["en"], 5, "ffmpeg", "auto", debug=True, frame_meta=meta)
    assert res.ocr_quality in {"none", "noisy", "low"} and res.ocr_quality != "high"
    assert not res.ocr_text and res.ocr_raw_text
    assert all(m["ocr_region"] in {"subtitle", "full"} for m in meta.values())


def test_x_muxed_mp4_reused_when_vcodec_missing(monkeypatch, tmp_path, capsys):
    url = "https://x.com/i/status/20"
    monkeypatch.setattr(_media_cache, "_entries", {})
    monkeypatch.setattr(_media_cache, "_root", NS(name=str(tmp_path)))
    monkeypatch.setattr(cli, "resolve_link", lambda *a, **kw: ResolveResult(platform="x", id="20", canonical_url=url))
    monkeypatch.setitem(sys.modules, "faster_whisper", NS(WhisperModel=None))
    monkeypatch.setattr(transcript, "_decode_audio", lambda *_: [])
    monkeypatch.setattr(keyframes, "_binary", lambda name, _: name)
    monkeypatch.setattr(keyframes, "_probe_stream_kind", lambda *_: None)
    monkeypatch.setattr(keyframes, "_duration", lambda *_: 5)
    jpeg = b"\xff\xd8\xff\xc2\x00\x0b\x08\x00\x78\x00\xf0\x01\x01\x11\x00\xff\xd9"
    monkeypatch.setattr(keyframes, "_extract", lambda *a: a[2].write_bytes(jpeg))
    dl_count = [0]

    class FakeYDL:
        def __init__(self, opts):
            self.path = Path(opts["outtmpl"].replace("%(ext)s", "mp4"))

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def extract_info(self, target, download=True):
            dl_count[0] += 1
            self.path.write_bytes(b"mp4data")
            # Intentionally omit vcodec/acodec like yt-dlp on X direct MP4s.
            return {"id": "20", "duration": 5.0, "height": 360, "width": 640}

        def prepare_filename(self, info):
            return str(self.path)

    monkeypatch.setattr(keyframes, "YoutubeDL", FakeYDL)
    assert cli.main(["read", url, "--no-subtitles", "--asr", "--keyframes-on-no-speech",
                     "--no-contact-sheet", "--count", "1", "--out", str(tmp_path)]) == 0
    data = json.loads(capsys.readouterr().out)
    assert dl_count[0] == 1
    assert data["transcript"]["media_height"] == data["keyframes"]["media_height"] == 360
    assert data["transcript"]["media_cache_hit"] is False and data["transcript"]["media_stream_kind"] == "muxed"
    assert data["keyframes"]["ok"] and data["keyframes"]["media_cache_hit"] is True and data["keyframes"]["download_count"] == 0


def test_simplified_chinese_asr_prompt_metrics_and_subtitle_downgrade(monkeypatch, tmp_path):
    seen_opts = {}

    class Samples(list):
        min = max = lambda self: 0.2

    class Model:
        def __init__(self, name, device, compute_type, cpu_threads=0):
            seen_opts["cpu_threads"] = cpu_threads

        def transcribe(self, audio, language=None, vad_filter=True, condition_on_previous_text=False, initial_prompt=None):
            seen_opts["initial_prompt"] = initial_prompt
            return [NS(start=0.0, end=2.0, text="简体中文测试", avg_logprob=-0.25, no_speech_prob=0.05)], NS(language="zh")

    transcript.clear_asr_model_cache()
    monkeypatch.setitem(sys.modules, "faster_whisper", NS(WhisperModel=Model))
    monkeypatch.setitem(sys.modules, "faster_whisper.vad", NS(VadOptions=NS, get_speech_timestamps=lambda *a: [{"start": 0, "end": 16000}]))
    monkeypatch.setattr(transcript, "_decode_audio", lambda *_: Samples([1] * 32000))
    monkeypatch.setattr(transcript, "fetch_bilibili_subtitles", lambda *a, **kw: TranscriptResult(
        ok=False, platform="bilibili", id="BV1xx411c7mD",
        error=ErrorInfo(code="auth_required", message="Bilibili requires sign-in to access subtitles for this video.",
                        hint="Set SOCIAL_READER_BILIBILI_COOKIES_FILE"),
    ))
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"audio")
    res = transcript.get_transcript(
        "BV1xx411c7mD", languages=["zh-CN"], allow_local_asr=True,
        audio_downloader=lambda *a: clip,
    )
    transcript.clear_asr_model_cache()
    assert res.ok and res.source == "local_asr"
    assert seen_opts["initial_prompt"] == "以下是简体中文内容。" and seen_opts["cpu_threads"] >= 1
    assert res.asr_metrics and res.asr_metrics["quality"] == "high"
    assert any("no cookies needed" in w for w in res.warnings)
    assert not any("COOKIES_FILE" in w for w in res.warnings)


def test_display_title_strips_tco_and_skips_emoji_only_lines():
    spacex = ResolveResult(
        platform="x", id="1",
        text_content="Super Heavy has been caught by Mechazilla! https://t.co/abc",
    )
    assert spacex.title is None and spacex.display_title == "Super Heavy has been caught by Mechazilla!"

    nasa = ResolveResult(
        platform="x", id="2",
        text_content="🧹🧹🧹\n#BroomstickChallenge",
        author={"name": "NASA", "handle": "NASA"},
        published_at="2020-02-11T15:00:00+00:00",
        media_urls=[{"type": "video", "url": URL}],
    )
    assert nasa.title is None and nasa.display_title == "NASA - x video - 2020-02-11"


def test_ocr_no_fake_85_without_tsv_and_rejects_latin_gibberish(tmp_path, monkeypatch):
    assert not ocr._meaningful("eS io")
    assert not ocr._meaningful("Sic co Sao")
    assert not ocr._meaningful("4 . ms p AAA NG")
    assert ocr._meaningful("An English phrase")

    frame = tmp_path / "f1.jpg"
    frame.write_bytes(b"x" * 200)

    def fake_run(args, **kwargs):
        if args[0] == "ffmpeg":
            Path(args[-1]).write_bytes(b"img")
            return NS(stdout=b"", stderr=b"", returncode=0)
        if args[1] == "--list-langs":
            return NS(stdout=b"eng", stderr=b"", returncode=0)
        assert "-c" in args and "tessedit_create_tsv=1" in args
        return NS(stdout=b"An English phrase\n", stderr=b"read_params_file: Can't open tsv", returncode=0)

    monkeypatch.setattr(ocr.subprocess, "run", fake_run)
    res = KeyframeResult()
    meta = {}
    ocr.read_frames([(1, 1.0, frame, None)], res, "test-ocr", ["en"], 5, "ffmpeg", "full", frame_meta=meta)
    assert meta[1]["ocr_confidence"] is None and meta[1]["ocr_quality"] == "low"
    assert res.ocr_quality == "low" and any("TSV" in w for w in res.warnings)


def test_too_large_error_code_and_negative_cache(monkeypatch, tmp_path, capsys):
    url = "https://x.com/i/status/20"
    monkeypatch.setattr(_media_cache, "_lookups", {})
    monkeypatch.setattr(_media_cache, "_entries", {})
    monkeypatch.setattr(keyframes, "_binary", lambda name, _: name)
    dl_calls = [0]

    def oversized(*args, **kwargs):
        dl_calls[0] += 1
        raise DownloadError("The video exceeds the size limit.")

    monkeypatch.setattr(keyframes, "_download_video", oversized)
    monkeypatch.setattr(keyframes, "resolve_x", lambda *a, **kw: ResolveResult(ok=False, platform="x"))
    first = keyframes.extract_keyframes(url, count=1, output_dir=str(tmp_path))
    second = keyframes.extract_keyframes(url, count=1, output_dir=str(tmp_path))
    assert dl_calls[0] == 1
    assert first.error.code == "too_large"
    assert second.error.code == "too_large" and second.negative_cache_hit is True and second.media_cache_hit is False


def test_negative_cache_isolated_by_stream_kind_and_reverse(monkeypatch, tmp_path):
    url = "https://www.bilibili.com/video/BV1xx411c7mD"
    monkeypatch.setattr(_media_cache, "_lookups", {})
    monkeypatch.setattr(_media_cache, "_entries", {})
    monkeypatch.setattr(_media_cache, "_root", NS(name=str(tmp_path)))

    def fake_dl(target, directory, opts, result, factory=None):
        if opts.get("format") == keyframes.VIDEO_FORMAT:
            p = directory / "v.mp4"
            p.write_bytes(b"video")
            return p, "frames"
        raise DownloadError("The video exceeds the size limit.")

    monkeypatch.setattr(keyframes, "_download_video", fake_dl)
    a_res = TranscriptResult(ok=False, platform="bilibili", id="BV1xx411c7mD", canonical_url=url)
    a_out = keyframes._remote_media(a_res, Settings(), False, None, None, None, "audio", lambda p: a_res)
    assert not a_out.ok and a_out.error.code == "too_large"
    f_res = KeyframeResult(ok=False, platform="bilibili", id="BV1xx411c7mD", canonical_url=url)
    f_out = keyframes._remote_media(f_res, Settings(), False, None, None, None, "frames", lambda p: KeyframeResult(ok=True, platform="bilibili"))
    assert f_out.ok and f_out.negative_cache_hit is None

    monkeypatch.setattr(_media_cache, "_lookups", {})
    monkeypatch.setattr(_media_cache, "_entries", {})

    def fake_dl_rev(target, directory, opts, result, factory=None):
        if opts.get("format") == keyframes.VIDEO_FORMAT:
            raise DownloadError("The video exceeds the size limit.")
        p = directory / "a.m4a"
        p.write_bytes(b"audio")
        return p, "audio"

    monkeypatch.setattr(keyframes, "_download_video", fake_dl_rev)
    f_res2 = KeyframeResult(ok=False, platform="bilibili", id="BV1xx411c7mD", canonical_url=url)
    f_out2 = keyframes._remote_media(f_res2, Settings(), False, None, None, None, "frames", lambda p: f_res2)
    assert not f_out2.ok and f_out2.error.code == "too_large"
    a_res2 = TranscriptResult(ok=False, platform="bilibili", id="BV1xx411c7mD", canonical_url=url)
    a_out2 = keyframes._remote_media(a_res2, Settings(), False, None, None, None, "audio", lambda p: TranscriptResult(ok=True, platform="bilibili"))
    assert a_out2.ok


def test_direct_link_url_guard_too_large_negative_cache(monkeypatch):
    url = "https://www.douyin.com/video/123"
    monkeypatch.setattr(_media_cache, "_lookups", {})
    monkeypatch.setattr(_media_cache, "_entries", {})
    post = ResolveResult(platform="douyin", id="123", canonical_url=url, media_urls=[{"type": "video", "url": URL}])
    calls = [0]

    def fail_too_large(*args):
        calls[0] += 1
        raise url_guard.UrlGuardError("too_large", "The video exceeds the 256 MB download limit.")

    monkeypatch.setattr(keyframes, "resolve_douyin", lambda *a, **kw: post)
    monkeypatch.setattr(keyframes, "download_douyin_video", fail_too_large)
    r1 = keyframes._remote_media(KeyframeResult(ok=False, platform="douyin", canonical_url=url), Settings(), False, None, None, None, "frames", lambda p: p)
    r2 = keyframes._remote_media(KeyframeResult(ok=False, platform="douyin", canonical_url=url), Settings(), False, None, None, None, "frames", lambda p: p)
    assert calls[0] == 1 and r1.error.code == "too_large" and r2.error.code == "too_large" and r2.negative_cache_hit is True


def test_missing_file_with_small_filesize_not_too_large(tmp_path):
    class MissingYDL:
        def __init__(self, opts):
            self.path = tmp_path / "missing.mp4"

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def extract_info(self, url, download=True):
            return {"id": "1", "filesize": 42}

        def prepare_filename(self, info):
            return str(self.path)

    with pytest.raises(OSError, match="was not created"):
        keyframes._download_video(URL, tmp_path, {"max_filesize": url_guard.MEDIA_LIMIT}, KeyframeResult(), factory=MissingYDL)


def test_timeout_pool_queue_wait_counts_toward_budget(monkeypatch):
    import threading
    import time as _time

    sem = threading.BoundedSemaphore(1)
    monkeypatch.setattr(_deadline, "_isolated_sem", sem)
    assert sem.acquire(blocking=False)
    stop = threading.Event()

    def release_one():
        _time.sleep(0.10)
        sem.release()

    t = threading.Thread(target=release_one, daemon=True)
    t.start()
    timings = {}
    started = _time.perf_counter()
    try:
        with _deadline.budget(5.0):
            with pytest.raises(url_guard.UrlGuardError) as exc:
                _deadline.run_with_timeout(lambda: stop.wait(2.0), 0.22, "subtitles", timings=timings)
        elapsed = _time.perf_counter() - started
        assert exc.value.code == "timeout"
        assert elapsed < 0.36
        assert timings["queue_wait_ms"] >= 70 and timings["worker_run_ms"] < 200
    finally:
        stop.set()


def test_ocr_brand_words_and_asr_empty_segments_and_low_conf_read(monkeypatch, capsys):
    for good in ("iPhone", "iPhone 16", "iOS app", "eBay seller", "X AI"):
        assert ocr._meaningful(good), good
    for bad in ("eS io", "Sic co Sao", "4 . ms p AAA NG"):
        assert not ocr._meaningful(bad), bad

    monkeypatch.setattr(cli, "resolve_link", lambda *a, **kw: ResolveResult(platform="x", id="20", canonical_url="https://x.com/i/status/20"))
    monkeypatch.setattr(cli, "get_transcript", lambda *a, **kw: TranscriptResult(
        platform="x", ok=True, source="local_asr", full_text="fragment",
        asr_metrics={"model_confidence": "low", "quality": "low", "avg_logprob": -0.943},
    ))
    monkeypatch.setattr(cli, "extract_keyframes", lambda *a, **kw: KeyframeResult(
        platform="x", ok=True, frames=[KeyframeItem(index=1, path="sheet", size_bytes=100)],
    ))
    assert cli.main(["read", "https://x.com/i/status/20", "--keyframes"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["transcript_quality"] == "low"
    assert data["reliable_transcript_available"] is False
    assert data["visual_content_available"] is True
    assert data["partial_success"] is True


def test_guarded_media_download_retries_transient_500(tmp_path, monkeypatch):
    monkeypatch.setattr(url_guard, "sleep", lambda _: None)
    attempts = [0]

    def respond(request):
        attempts[0] += 1
        if attempts[0] == 1:
            return httpx.Response(500)
        return httpx.Response(200, content=b"ok-video")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        out = url_guard.guarded_public_media_download(
            URL, tmp_path / "v.mp4",
            timeout=5.0, max_redirects=2, headers={}, client=client, resolver=lambda _: ["8.8.8.8"],
        )
    assert attempts[0] == 2 and out.read_bytes() == b"ok-video"


def test_ocr_auto_scans_full_frame_for_top_title(tmp_path, monkeypatch):
    frame = tmp_path / "slide.jpg"
    frame.write_bytes(b"x" * 200)
    filters = []

    def fake_run(args, **kwargs):
        if args[0] == "ffmpeg":
            filters.append(args[args.index("-vf") + 1])
            Path(args[-1]).write_bytes(b"img")
            return NS(stdout=b"", stderr=b"", returncode=0)
        if args[1] == "--list-langs":
            return NS(stdout=b"eng", stderr=b"", returncode=0)
        if "crop" in filters[-1]:
            tsv = (
                "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
                "5\t1\t1\t1\t1\t1\t10\t10\t80\t20\t95\tSecondary\n"
                "5\t1\t1\t1\t1\t2\t95\t10\t80\t20\t96\tcaption\n"
            ).encode()
        else:
            tsv = (
                "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
                "5\t1\t1\t1\t1\t1\t10\t10\t80\t20\t97\tPRIMARY\n"
                "5\t1\t1\t1\t1\t2\t95\t10\t110\t20\t96\tEXPLANATION\n"
                "5\t1\t1\t1\t2\t1\t10\t40\t80\t20\t95\tSecondary\n"
                "5\t1\t1\t1\t2\t2\t95\t40\t80\t20\t96\tcaption\n"
            ).encode()
        return NS(stdout=tsv, stderr=b"", returncode=0)

    monkeypatch.setattr(ocr.subprocess, "run", fake_run)
    res = KeyframeResult()
    ocr.read_frames([(1, 1.0, frame, None)], res, "test-ocr", ["en"], 5, "ffmpeg", "auto")
    assert "PRIMARY EXPLANATION" in res.ocr_text
    assert "Secondary caption" in res.ocr_text
    assert res.ocr_metrics["scan_coverage"] == "full_frame"
    assert res.ocr_metrics["confidence_pass_word_ratio"] == 1.0
    assert res.ocr_metrics["accepted_word_ratio"] == 1.0


def test_ocr_word_retention_splits_conf_pass_and_accepted():
    tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t10\t10\t30\t20\t98\teS\n"
        "5\t1\t1\t1\t1\t2\t45\t10\t30\t20\t98\tio\n"
    )
    accepted, _, noise, has_tsv, total_w, conf_w, acc_w = ocr._lines_detailed(tsv)
    assert has_tsv and accepted == [] and noise == 1.0
    assert total_w == 2 and conf_w == 2 and acc_w == 0


def test_no_speech_vad_keeps_metrics_and_tiny_medium_not_reliable(monkeypatch, tmp_path, capsys):
    class Samples(list):
        min = max = lambda self: 0.2

    clip = tmp_path / "silent.mp4"
    clip.write_bytes(b"audio")
    monkeypatch.setattr(transcript, "_decode_audio", lambda *_: Samples([1] * 160000))
    monkeypatch.setattr(transcript, "_speech_seconds", lambda *_: 0.12)
    monkeypatch.setitem(sys.modules, "faster_whisper", NS(WhisperModel=None))
    res = transcript.get_transcript(str(clip), allow_local_asr=True)
    assert res.asr_status == "no_speech_vad" and res.asr_metrics is not None
    assert res.asr_metrics["speech_seconds"] == 0.12
    assert res.asr_metrics["asr_skipped_reason"] == "no_speech_vad"
    assert res.asr_metrics["model_confidence"] == "none"

    url = "https://www.bilibili.com/video/BV1xx411c7mD"
    monkeypatch.setattr(cli, "resolve_link", lambda *a, **kw: ResolveResult(platform="bilibili", id="BV1xx411c7mD", canonical_url=url))
    monkeypatch.setattr(cli, "get_transcript", lambda *a, **kw: TranscriptResult(
        platform="bilibili", ok=True, source="local_asr", full_text="CBOW text",
        asr_metrics={"model": "tiny", "model_confidence": "medium", "quality": "medium", "avg_logprob": -0.641},
    ))
    assert cli.main(["read", url, "--asr", "--fast"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] and data["content_read"]
    assert data["transcript_confidence"] == "medium"
    assert data["reliable_transcript_available"] is False
    assert data["quality_summary"]["reliable_transcript_available"] is False
    assert data["quality_summary"]["overall_quality"] == "usable_with_caveats"
    assert data["quality_summary"]["transcript_review_recommended"] is True
    assert "tiny" in data["quality_summary"]["review_hint"]


def test_ocr_mixed_scan_coverage_and_spatial_watermark_filtering(tmp_path, monkeypatch):
    frames = []
    for idx in range(1, 7):
        f = tmp_path / f"f{idx}.jpg"
        f.write_bytes(b"x" * 200)
        frames.append((idx, float(idx * 5), f, (1000, 1000)))

    call_log = []

    def fake_run(args, **kwargs):
        if args[0] == "ffmpeg":
            vf = args[args.index("-vf") + 1]
            call_log.append((Path(args[args.index("-i") + 1]).name, vf))
            Path(args[-1]).write_bytes(b"img")
            return NS(stdout=b"", stderr=b"", returncode=0)
        if args[1] == "--list-langs":
            return NS(stdout=b"chi_sim\neng", stderr=b"", returncode=0)
        src_name, last_vf = call_log[-1]
        is_full = "scale='min(1280,iw)'" in last_vf
        if src_name == "f6.jpg" and is_full:
            return NS(stdout=b"level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n", stderr=b"", returncode=0)
        tsv = (
            "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
            f"5\t1\t1\t1\t1\t1\t120\t760\t300\t40\t92\t\u5976\u86d9\u9972\u517b\u6b65\u9aa4{src_name[1]}\n"
            "5\t1\t1\t1\t1\t2\t820\t860\t140\t30\t95\t884129301\n"
        ).encode()
        return NS(stdout=tsv, stderr=b"", returncode=0)

    monkeypatch.setattr(ocr.subprocess, "run", fake_run)
    monkeypatch.setattr("social_reader.keyframes._jpeg_size", lambda *_: (1000, 1000))
    res = KeyframeResult()
    ocr.read_frames(frames, res, "test-ocr-zh-mixed", ["zh"], 5, "ffmpeg", "auto", max_workers=1, debug=True)
    assert res.ocr_metrics["processed_frames"] == 6
    assert res.ocr_metrics["scan_coverage"] == "mixed"
    assert res.ocr_metrics["attempted_full_frame_ratio"] == 1.0
    assert res.ocr_metrics["final_full_frame_ratio"] == round(5 / 6, 3)
    assert res.ocr_metrics["final_subtitle_frame_ratio"] == round(1 / 6, 3)
    assert "884129301" not in (res.ocr_text or "")
    assert "884129301" in (res.ocr_raw_text or "")


def test_subtitle_timeout_timings_preserved_and_rate_limit_skip_reason(monkeypatch, capsys):
    url = "https://www.youtube.com/watch?v=Rww7zst5XhA"
    monkeypatch.setattr(transcript, "fetch_youtube_subtitles", lambda *a, **kw: TranscriptResult(
        ok=False, platform="youtube", id="Rww7zst5XhA",
        error=ErrorInfo(code="rate_limited", message="YouTube is rate limiting requests (HTTP 429)."),
    ))
    tr = transcript.get_transcript(url, allow_local_asr=True)
    assert tr.error.code == "rate_limited"
    assert "subtitles_queue_ms" in tr.timings_ms
    assert "subtitles_worker_wait_ms" in tr.timings_ms

    monkeypatch.setattr(cli, "resolve_link", lambda *a, **kw: ResolveResult(platform="youtube", id="Rww7zst5XhA", canonical_url=url))
    monkeypatch.setattr(cli, "get_transcript", lambda *a, **kw: TranscriptResult(
        ok=False, platform="youtube", id="Rww7zst5XhA", subtitle_status="rate_limited", asr_status="skipped",
        error=ErrorInfo(code="rate_limited", message="rate limited"),
    ))
    assert cli.main(["read", url, "--asr"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["stages"]["asr"] == "skipped_due_to_rate_limit"


def test_whisper_tail_repetition_truncated_and_downgraded(monkeypatch, tmp_path):
    class Samples(list):
        min = max = lambda self: 0.2

    class RepModel:
        def __init__(self, *a, **kw):
            pass

        def transcribe(self, *a, **kw):
            text_val = "碗中放鸡 " + " ".join(["鸡"] * 31)
            return [NS(start=0.0, end=8.0, text=text_val, avg_logprob=-0.2, no_speech_prob=0.05, compression_ratio=1.8)], NS(language="zh")

    transcript.clear_asr_model_cache()
    monkeypatch.setitem(sys.modules, "faster_whisper", NS(WhisperModel=RepModel))
    monkeypatch.setitem(sys.modules, "faster_whisper.vad", NS(VadOptions=NS, get_speech_timestamps=lambda *a: [{"start": 0, "end": 16000}]))
    monkeypatch.setattr(transcript, "_decode_audio", lambda *_: Samples([1] * 32000))
    clip = tmp_path / "rep.mp4"
    clip.write_bytes(b"audio")
    res = transcript.get_transcript(str(clip), allow_local_asr=True)
    transcript.clear_asr_model_cache()
    assert res.ok and res.full_text == "碗中放鸡"
    assert res.asr_metrics["repetition_detected"] is True
    assert res.asr_metrics["model_confidence"] == "low" and res.asr_metrics["quality"] == "low"
    assert any("repetition hallucination" in w.lower() for w in res.warnings)


def test_douyin_cached_resolve_silences_progress_noise(monkeypatch, tmp_path, capsys):
    url = "https://www.douyin.com/video/123"
    monkeypatch.setattr(_media_cache, "_lookups", {})
    monkeypatch.setattr(_media_cache, "_entries", {})
    post = ResolveResult(platform="douyin", id="123", canonical_url=url, media_urls=[{"type": "video", "url": URL}])
    settings = Settings()
    _media_cache.remember_lookup("post", url, settings, "douyin", post)
    monkeypatch.setattr(keyframes, "resolve_douyin", lambda *a, **kw: post)

    def fake_dl(p, directory, *args):
        out = directory / "video"
        out.write_bytes(b"video")
        return out

    monkeypatch.setattr(keyframes, "download_douyin_video", fake_dl)
    with _deadline.budget(10.0, progress=True):
        res = keyframes._remote_media(KeyframeResult(ok=False, platform="douyin", canonical_url=url),
                                      settings, False, None, None, None, "frames", lambda p: KeyframeResult(ok=True, platform="douyin"))
    err = capsys.readouterr().err
    assert res.ok and "resolve start" not in err


@pytest.mark.parametrize("media,status", [
    (None, "confirmed_non_av"),
    ({"photos": [{"url": "https://pbs.twimg.com/i"}]}, "confirmed_non_av"),
    ({"external": {"url": "https://example.org/card"}}, "unknown"),
    ({"all": [{"type": "unknown", "url": "https://example.org/a"}]}, "unknown"),
    ({"videos": [{"url": "https://video.twimg.com/v"}]}, "confirmed_av"),
])
def test_x_media_status_controls_fallback(monkeypatch, capsys, media, status):
    tweet = {"text": "caption"}
    if media:
        tweet["media"] = media
    post = x.resolve_x("https://x.com/u/status/123", fetch_json=lambda *a: (200, {"tweet": tweet}))
    assert post.media_status == status
    monkeypatch.setattr(cli, "resolve_link", lambda *a, **kw: post)
    speech, frames = Mock(return_value=TranscriptResult(platform="x")), Mock(return_value=KeyframeResult())
    monkeypatch.setattr(cli, "get_transcript", speech)
    monkeypatch.setattr(cli, "extract_keyframes", frames)
    cli.main(["read", post.canonical_url, "--asr", "--keyframes"])
    assert speech.called == frames.called == (status != "confirmed_non_av")


@pytest.mark.parametrize("flags,height", [([], 720), (["--fast"], 480), (["--fast", "--max-height", "360"], 360)])
def test_preview_cli_overrides(monkeypatch, flags, height):
    monkeypatch.setattr(Settings, "from_env", lambda: Settings())
    monkeypatch.setattr(cli, "resolve_link", lambda *a, **kw: ResolveResult(platform="youtube"))
    frames = Mock(return_value=KeyframeResult())
    monkeypatch.setattr(cli, "extract_keyframes", frames)
    cli.main(["read", URL, "--keyframes", "--fast-visual", "--no-transcript", "--max-download-mb", "9", *flags])
    options = frames.call_args.kwargs
    assert options["fast_visual"] and options["settings"].preview_max_height == height
    assert options["settings"].max_download_bytes == 9 * 1024**2


def test_preview_environment_and_negative_cache_partition(monkeypatch):
    monkeypatch.setenv("SOCIAL_READER_PREVIEW_MAX_HEIGHT", "360")
    monkeypatch.setenv("SOCIAL_READER_MAX_DOWNLOAD_MB", "8")
    monkeypatch.setenv("SOCIAL_READER_KEYFRAMES_RESERVE_SEC", "7")
    settings = Settings.from_env()
    assert (settings.preview_max_height, settings.max_download_mb, settings.keyframes_reserve_sec) == (360, 8, 7)
    monkeypatch.setattr(_media_cache, "_lookups", {})
    monkeypatch.setattr(_media_cache, "_entries", {})
    download = Mock(side_effect=DownloadError("The video exceeds the size limit."))
    monkeypatch.setattr(keyframes, "_download_video", download)
    for config in (settings, settings, Settings(preview_max_height=360), Settings()):
        result = KeyframeResult(ok=False, platform="youtube", canonical_url=URL)
        keyframes._remote_media(result, config, False, None, None, None, "video", lambda path: result)
        assert result.error.code == "too_large"
    assert download.call_count == 3
    assert download.call_args_list[0].args[2]["format"] == "best[height<=360]/bestaudio"


def test_signed_media_kept_private(monkeypatch, capsys):
    url = "https://example.org/v.mp4?a=1&X-Amz-Signature=secret"
    post = ResolveResult(platform="x", media_urls=[dict(type="video", url=url)], warnings=[f"preview {url}"])
    monkeypatch.setattr(cli, "resolve_link", lambda *a, **kw: post)
    cli.main(["resolve", "x:123"])
    assert "secret" not in capsys.readouterr().out and post.media_urls[0].url == url


def test_metadata_only_video_adapters_confirm_media():
    from social_reader.adapters import douyin

    def metadata(*args):
        return {"title": "sample"}

    assert youtube.resolve_youtube(URL, ytdlp_extract=metadata).media_status == "confirmed_av"
    post = bilibili.resolve_bilibili("https://www.bilibili.com/video/av123", ytdlp_extract=metadata)
    assert post.media_status == "confirmed_av"
    assert douyin._normalize({}, "video", "123").media_status == "confirmed_av"
    assert douyin._normalize({}, "note", "123").media_status == "confirmed_non_av"
    assert ResolveResult(platform="x").media_status == "unknown"


@pytest.mark.parametrize("remaining_sec,expected", [(90, 65), (20, 14.4), (.3, .3)])
def test_default_visual_reserve(monkeypatch, remaining_sec, expected):
    monkeypatch.setattr(_deadline, "perf_counter", lambda: 10)
    args = NS(command="read", settings=Settings(), keyframes=False, ocr=False, keyframes_on_no_speech=True)
    with _deadline.budget(remaining_sec):
        with cli._speech_budget(args):
            assert _deadline.remaining() == pytest.approx(expected)
        assert _deadline.remaining() == pytest.approx(remaining_sec)


@pytest.mark.parametrize("status,text", [("unknown", "caption"), ("confirmed_non_av", ""), ("confirmed_av", "description")])
def test_link_or_caption_is_not_av_evidence(monkeypatch, capsys, status, text):
    post = ResolveResult(platform="x", media_status=status, text_content=text,
                         media_urls=[{"type": "image", "url": URL}])
    monkeypatch.setattr(cli, "resolve_link", lambda *a, **kw: post)
    monkeypatch.setattr(cli, "get_transcript", lambda *a, **kw: TranscriptResult(platform="x", ok=False))
    monkeypatch.setattr(cli, "extract_keyframes", lambda *a, **kw: KeyframeResult(ok=False))
    assert cli.main(["read", URL, "--keyframes"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["content_status"] == "metadata_only" and not data["content_read"]
    assert data["quality_summary"]["overall_quality"] == "metadata_only"
    assert not data["visual_content_available"] and data["image_links_available"]
    assert data["post_text_available"] == bool(text)


def test_youtube_denial_only_reused_for_identical_selected_resource(monkeypatch):
    monkeypatch.setattr(_media_cache, "_lookups", {})
    monkeypatch.setattr(_media_cache, "_entries", {})
    transfers = []
    streams = iter(["one", "one", "new"])

    def download(url, directory, opts, result):
        check = opts["match_filter"]
        check({"url": url}, incomplete=True)
        stream = next(streams)
        check({"url": f"https://example.org/video?sig={stream}", "format_id": "18"})
        transfers.append(stream)
        raise DownloadError("HTTP Error 403: Forbidden")

    monkeypatch.setattr(keyframes, "_download_video", download)
    for kind, cached in [("video", False), ("frames", True), ("frames", False)]:
        result = KeyframeResult(ok=False, platform="youtube", canonical_url=URL)
        keyframes._remote_media(result, Settings(), False, None, None, None, kind, lambda path: result)
        assert result.error.code == "auth_required" and bool(result.negative_cache_hit) == cached
        assert "sig=" not in result.model_dump_json()
    assert transfers == ["one", "new"]


@pytest.mark.parametrize("video_size,height,split", [(30, 720, True), (95, 720, False), (30, 360, False), (None, 720, False)])
def test_compare_stream_cost_without_lowering_resolution(video_size, height, split):
    formats = [
        dict(format_id="a", acodec="aac", vcodec="none", filesize=10),
        dict(format_id="v", acodec="none", vcodec="h264", filesize=video_size, height=height),
        dict(format_id="av", acodec="aac", vcodec="h264", filesize=100, height=720),
    ]
    with keyframes.YoutubeDL({"quiet": True, "format": keyframes.MUXED_FORMAT}) as ydl:
        select = keyframes._cost_selector(ydl, 720, 200, audio_cached=False)
        assert select({"formats": formats, "incomplete_formats": False})[0]["format_id"] == ("a" if split else "av")
        frames = keyframes._cost_selector(ydl, 720, 200, audio_cached=True)
        expected = "v" if video_size and height == 720 else "av"
        assert frames({"formats": formats, "incomplete_formats": False})[0]["format_id"] == expected


def test_empty_transcript_triggers_fallback_without_claiming_speech(monkeypatch, capsys):
    monkeypatch.setattr(cli, "resolve_link", lambda *a, **kw: ResolveResult(platform="x", text_content="caption"))
    monkeypatch.setattr(cli, "get_transcript", lambda *a, **kw: TranscriptResult(platform="x", full_text=" "))
    frames = Mock(return_value=KeyframeResult(frames=[KeyframeItem(index=1, path="sheet", size_bytes=123)]))
    monkeypatch.setattr(cli, "extract_keyframes", frames)
    assert cli.main(["read", URL, "--keyframes-on-no-speech"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert frames.called and data["content_status"] == "visual"
    assert data["transcript_quality"] == "none" and not data["reliable_transcript_available"]


def test_asr_defaults_and_explicit_override(monkeypatch):
    monkeypatch.delenv("SOCIAL_READER_ASR_MODEL", raising=False)
    assert Settings().asr_model == Settings.from_env().asr_model == "tiny"
    monkeypatch.setenv("SOCIAL_READER_ASR_MODEL", "base")
    assert Settings.from_env().asr_model == "base"


def test_douyin_rendition_respects_height_bytes_and_cache(monkeypatch):
    from social_reader.adapters import douyin

    settings = Settings(preview_max_height=480, max_download_mb=8)
    post = {"video": {"height": 1080, "play_addr": "https://example.org/source", "bit_rate": [
        {"play_addr": {"height": h, "data_size": mb * 1024**2, "url_list": [f"https://example.org/{h}"]}}
        for h, mb in [(720, 7), (480, 12), (360, 6), (240, 4)]
    ]}}
    result = douyin._normalize(post, "video", "1234", settings=settings)
    assert result.media_urls[0].height == 360 and result.media_urls[0].url.endswith("/360")
    monkeypatch.setattr(_media_cache, "_lookups", {})
    _media_cache.remember_lookup("post", URL, settings, "douyin", result)
    assert not _media_cache.has_cached_lookup("post", URL, Settings(), "douyin")


def test_sync_analysis_keeps_muxed_selection(monkeypatch):
    from social_reader.schemas import AudioResult

    monkeypatch.setattr(_media_cache, "_entries", {})
    monkeypatch.setattr(_media_cache, "_lookups", {})
    download = Mock(side_effect=DownloadError("unavailable"))
    monkeypatch.setattr(keyframes, "_download_video", download)
    result = AudioResult(platform="youtube", canonical_url=URL, ok=False)
    keyframes._remote_media(result, Settings(), False, None, None, None, "video", lambda p: result)
    options = download.call_args.args[2]
    assert options["format"] == keyframes.MUXED_FORMAT and "_compare_height" not in options


def test_read_x_article_with_card_succeeds_and_i_article_404_skips_ytdlp(monkeypatch, capsys):
    article_payload = {
        "code": 200,
        "tweet": {
            "id": "555",
            "text": "",
            "raw_text": {"text": "https://t.co/stublink"},
            "author": {"screen_name": "writer"},
            "card": {"name": "summary"},
            "article": {
                "title": "Long Essay",
                "content": {
                    "blocks": [
                        {"type": "unstyled", "text": "Paragraph one."},
                        {"type": "atomic", "text": " ", "entityRanges": [{"key": 0, "length": 1, "offset": 0}]},
                    ],
                    "entityMap": [
                        {"key": "0", "value": {"type": "MARKDOWN", "data": {"markdown": "```bash\necho ok\n```"}}},
                    ],
                },
            },
        },
    }
    post = x.resolve_x("https://x.com/writer/article/555", fetch_json=lambda *a: (200, article_payload))
    assert post.ok and post.media_status == "confirmed_non_av"
    monkeypatch.setattr(cli, "resolve_link", lambda *a, **kw: post)
    speech, frames = Mock(return_value=TranscriptResult(platform="x")), Mock(return_value=KeyframeResult())
    monkeypatch.setattr(cli, "get_transcript", speech)
    monkeypatch.setattr(cli, "extract_keyframes", frames)
    assert cli.main(["read", "https://x.com/writer/article/555"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["content_read"] is True and out["content_status"] == "text"
    assert not speech.called and not frames.called

    # /i/article/<article_id> 404 skips transcript and keyframes and surfaces hint
    post_404 = x.resolve_x("https://x.com/i/article/2138580793262010368", fetch_json=lambda *a: (404, None))
    monkeypatch.setattr(cli, "resolve_link", lambda *a, **kw: post_404)
    assert cli.main(["read", "https://x.com/i/article/2138580793262010368"]) != 0
    out_404 = json.loads(capsys.readouterr().out)
    assert not speech.called and not frames.called
    assert out_404["resolve"]["error"]["code"] == "not_found"
    assert "article_id" in out_404["resolve"]["error"]["hint"]


def test_keyframes_remote_media_x_article_confirmed_non_av_hides_ytdlp_error(monkeypatch):
    monkeypatch.setattr(_media_cache, "_entries", {})
    monkeypatch.setattr(_media_cache, "_lookups", {})
    monkeypatch.setattr(
        keyframes,
        "_download_video",
        Mock(side_effect=DownloadError("ERROR: Unsupported URL: https://x.com/i/article/2046967448843210752")),
    )
    article_payload = {
        "code": 200,
        "tweet": {
            "id": "2047002598415221208",
            "author": {"screen_name": "ajgodinho"},
            "article": {"title": "Article", "content": {"blocks": [{"text": "Body."}]}},
        },
    }
    res = KeyframeResult(ok=False, platform="x", canonical_url="https://x.com/ajgodinho/article/2047002598415221208")
    out = keyframes._remote_media(
        res, Settings(media_cache_ttl_sec=0), False, None, None, None, "frames", lambda p: res,
        x_fetch_json=lambda *_: (200, article_payload),
    )
    assert not out.ok and out.error.code == "not_found"
    assert "no video stream" in out.error.message.lower()
    assert "resolve_link" in (out.error.hint or "")

