import json
import shutil
import subprocess
import sys
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace as NS

import pytest
from yt_dlp.utils import DownloadError, ExtractorError

from social_reader import _media_cache as cache, adapters, cli, keyframes, ocr, transcript
from social_reader.adapters import bilibili, douyin, x
from social_reader.config import Settings
from social_reader.schemas import KeyframeResult, ResolveResult, TranscriptResult


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(cache, "_lookups", {})
    monkeypatch.setattr(cache, "_entries", {})
    monkeypatch.setattr(cache, "_root", NS(name=str(tmp_path)))
    ocr._installed.cache_clear()
    yield
    ocr._installed.cache_clear()


def test_cli_native_stdout():
    script = r"""
import os, sys
from types import SimpleNamespace
from social_reader import cli
def noisy(*args, **kwargs):
    os.write(1, b"failed to create VFS socket: Operation not permitted\n")
    print("python warning")
    return SimpleNamespace(platform="x", ok=True, model_dump=lambda **kw: {"ok":True})
cli.resolve_link = noisy
sys.exit(cli.main(["resolve", "example"]))
"""
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, check=True)
    assert json.loads(proc.stdout) == {"ok": True}
    assert b"failed to create VFS socket" in proc.stderr and b"python warning" in proc.stderr


def test_native_asr_import_and_lazy_segments(tmp_path, capfd, monkeypatch):
    import os

    class Model:
        def __init__(self, *args, **kwargs):
            os.write(1, b"load\n")

        def transcribe(self, *args, **kwargs):
            def items():
                os.write(1, b"iterate\n")
                yield NS(start=0, text="word")
            return items(), NS(language="en")

    def load(name):
        os.write(1, b"native import\n")
        return Model

    path = tmp_path / "clip"
    path.touch()
    class Backend:
        __getattr__ = staticmethod(load)

    monkeypatch.setitem(sys.modules, "faster_whisper", Backend())
    monkeypatch.setattr(transcript, "_decode_audio", lambda *_: None)
    transcript.clear_asr_model_cache()
    result = transcript.get_transcript(str(path), allow_local_asr=True)
    transcript.clear_asr_model_cache()
    out, err = capfd.readouterr()
    assert result.ok and "import_ms" in result.timings_ms
    assert not out and all(msg in err for msg in ("native import", "load", "iterate"))


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_missing_language_pack(tmp_path, monkeypatch, stream):
    calls = []

    def run(args, **kwargs):
        assert args == ["tesseract", "--list-langs"] and not kwargs["shell"]
        calls.append(args)
        probe = NS(stderr=b"", stdout=b"")
        setattr(probe, stream, b'List of available languages in "C:/dir" (1):\r\neng\r\n')
        return probe

    monkeypatch.setattr(ocr.subprocess, "run", run)
    for _ in range(2):
        result = KeyframeResult()
        ocr.read_frames([(1, 0, tmp_path, None)], result, "tesseract", ["zh"], 10, None, "full")
        assert result.ocr_text is None and "chi_sim.traineddata" in result.warnings[0]
        assert result.ocr_quality == "unavailable"
    assert len(calls) == 1


def test_ocr_exit_zero_missing_data(tmp_path, monkeypatch):
    def run(args, **kwargs):
        if args[1] == "--list-langs":
            raise OSError
        return NS(returncode=0, stdout=b"garbage", stderr=b"Failed loading language 'chi_sim'")

    monkeypatch.setattr(ocr.subprocess, "run", run)
    result = KeyframeResult()
    assert not ocr.read_frames([(1, 0, tmp_path, None)], result, "tesseract", ["zh"], 10, None, "full")
    assert "chi_sim" in result.warnings[0] and not result.ocr_text


def test_parallel_tsv_order(tmp_path, monkeypatch):
    gate = Barrier(2, timeout=5)
    monkeypatch.setattr(ocr.os, "cpu_count", lambda: 2)

    def run(args, **kwargs):
        if args[1] == "--list-langs":
            return NS(stdout=b"chi_sim\neng", stderr=b"")
        gate.wait()
        header = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        tokens = [(1, 80, "你"), (1, 80, "好"), (1, 99, "!"), (1, 10, "junk"),
                  (2, 88, "Slide"), (2, 45, Path(args[1]).stem)]
        data = "".join(f"5\t1\t1\t1\t{n}\t1\t0\t0\t1\t1\t{conf}\t{word}\n" for n, conf, word in tokens)
        return NS(stdout=(header + data).encode(), stderr=b"", returncode=0)

    monkeypatch.setattr(ocr.subprocess, "run", run)
    result = KeyframeResult()
    frames = [(i, 60 * i, tmp_path / f"{i}.jpg", None) for i in (1, 2)]
    texts = ocr.read_frames(frames, result, "tesseract", ["zh"], 10, None, "full")
    assert texts == {1: "你好\nSlide 1", 2: "你好\nSlide 2"}
    assert result.ocr_text == "[01:00] 你好\nSlide 1\n[02:00] Slide 2"


@pytest.mark.parametrize("detail", [b"matches no streams", b"NO AUDIO", b"does not contain any stream"])
def test_missing_track(tmp_path, monkeypatch, detail):
    def fail(*args):
        raise subprocess.CalledProcessError(1, "ffmpeg", stderr=detail)

    monkeypatch.setattr(keyframes, "_binary", lambda *_: "ffmpeg")
    monkeypatch.setattr(keyframes, "_run", fail)
    monkeypatch.setitem(sys.modules, "faster_whisper", NS(WhisperModel=None))
    path = tmp_path / "clip.mp4"
    path.touch()
    result = transcript.get_transcript(str(path), allow_local_asr=True)
    assert result.asr_status == "no_audio_track"
    assert not result.ok and result.error.code == "no_transcript" and "no audio track" in result.error.message


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="requires FFmpeg")
@pytest.mark.parametrize("color", ["white", "black", None])
def test_video_only_and_transition(tmp_path, monkeypatch, color):
    video = tmp_path / "demo.mp4"
    filters = ["-vf", f"drawbox=c={color}:t=fill:enable='between(t,1.7,2.3)'"] if color else []
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=4:size=320x240:rate=10",
                    *filters, "-an", "-c:v", "mpeg4", "-pix_fmt", "yuv420p", str(video)], check=True)
    speech = transcript.get_transcript(str(video), allow_local_asr=True)
    assert not speech.ok and speech.error.code == "no_transcript"
    calls, crops = [], []
    extract, run = keyframes._extract, subprocess.run

    def sample(*args):
        calls.append(args[4])
        extract(*args)

    def capture(args, **kwargs):
        if args[0] != "fake-ocr":
            return run(args, **kwargs)
        if args[1] == "--list-langs":
            return NS(stdout=b"eng", stderr=b"")
        crops.append(keyframes._jpeg_size(Path(args[1])))
        return NS(stdout=b"caption", stderr=b"", returncode=0)

    binary = keyframes._binary
    monkeypatch.setattr(keyframes, "_binary", lambda name, path: "fake-ocr" if name == "tesseract" else binary(name, path))
    monkeypatch.setattr(ocr.subprocess, "run", capture)
    result = keyframes.extract_keyframes(str(video), count=1, frame_extractor=sample, ocr=True, output_dir=str(tmp_path))
    assert result.ok and crops == [(320, 92)]
    frame = result.frames[0]
    assert frame.height == 240 and frame.ocr_text == "caption" and frame.size_bytes > 2048
    if color:
        assert abs(frame.timestamp_sec - 2) > .3 and frame.timestamp_sec in calls
    else:
        assert calls == [2]


@pytest.mark.parametrize("aid,bv", [(170001, "BV17x411w7KC"), (80433022, "BV1GJ411x7h7"),
                                   (2, "BV1xx411c7mD"), (1, "BV1xx411c7mQ")])
def test_bv(aid, bv):
    assert bilibili.av_to_bv(aid) == bv


@pytest.mark.parametrize("error", [KeyError("bvid"), ExtractorError("missing bvid"), DownloadError("bvid")])
def test_bv_retry(error):
    url = "https://www.bilibili.com/video/av2?p=3"
    calls = []

    def fetch(target, *args):
        calls.append(target)
        if "av2" in target:
            raise error
        return {"title": "ok"}

    assert bilibili.resolve_bilibili(url, ytdlp_extract=fetch).ok
    assert bilibili.fetch_bilibili_subtitles(url, ytdlp_extract=fetch).error.code == "no_transcript"
    result = KeyframeResult(platform="bilibili", canonical_url=url)
    assert keyframes._remote_media(result, Settings(), False, None, None, fetch, "frames", lambda _: result).ok
    assert calls == [url, url.replace("av2", "BV1xx411c7mD")] * 3


def test_bv_retry_exhausted():
    calls = []

    def unavailable(url, opts):
        calls.append(url)
        raise KeyError("bvid")

    result = bilibili.resolve_bilibili("https://www.bilibili.com/video/av1", ytdlp_extract=unavailable)
    assert not result.ok and result.error.code == "upstream_error" and len(calls) == 2


def test_redirect_scope_ttl_and_bypass(monkeypatch):
    calls = []
    now = [0]
    monkeypatch.setattr(cache, "time", NS(monotonic=lambda: now[0]))

    def follow(url, **kwargs):
        calls.append(url)
        return "https://x.com/i/status/123"

    monkeypatch.setattr(adapters, "resolve_redirects", follow)

    def resolve(settings=Settings(), **kwargs):
        return adapters.routed_url("https://t.co/example", settings=settings, **kwargs)

    assert resolve() == resolve() and len(calls) == 1
    now[0] = 301
    resolve()
    resolve(Settings(allow_fake_ip=True))
    resolve(Settings(use_system_certs=True))
    resolve(Settings(trust_env_proxy=True))
    resolve(Settings(x_proxy="http://localhost:8888"))
    for _ in range(2):
        resolve(resolver=object())
        resolve(http_client=object())
        resolve(use_byo_cookie=True)
        resolve(Settings(media_cache_ttl_sec=0))
    assert len(calls) == 14
    for i in range(70):
        adapters.routed_url(f"https://t.co/test{i}", settings=Settings())
    assert len(cache._lookups) == 64


def test_x_post_reused_for_subtitles(monkeypatch):
    calls = []

    def fetch(*args, **kwargs):
        calls.append(args)
        return 200, {"tweet": {"id": "123", "text": "hello"}}

    monkeypatch.setattr(x, "_fetch_json", fetch)
    url = "https://x.com/i/status/123"
    assert adapters.resolve_link(url).ok
    x.fetch_x_subtitles(url)
    assert len(calls) == 1
    x.fetch_x_subtitles(url, resolver=object())
    assert len(calls) == 2


def test_read_douyin_once(tmp_path, monkeypatch, capsys):
    calls = []
    jpeg = b"\xff\xd8\xff\xc2\x00\x0b\x08\x00\x78\x00\xf0\x01\x01\x11\x00\xff\xd9"
    url = "https://www.douyin.com/video/123"

    def follow(*args, **kwargs):
        calls.append("redirect")
        return url

    def post(*args):
        calls.append("post")
        return 200, {"aweme_id": "123", "video": {"play_addr": "https://example.org/v.mp4"}}

    def download(post, directory, *args):
        calls.append("download")
        path = directory / "video"
        path.write_bytes(b"video")
        return path

    def run(args, **kwargs):
        return NS(stdout=b"eng" if args[1] == "--list-langs" else b"caption", stderr=b"", returncode=0)

    settings = Settings(douyin_api_base_url="https://api.example.org")
    monkeypatch.setattr(Settings, "from_env", lambda: settings)
    monkeypatch.setattr(douyin, "resolve_redirects", follow)
    monkeypatch.setattr(transcript, "resolve_redirects", follow)
    monkeypatch.setattr(douyin, "_api_post", post)
    monkeypatch.setattr(keyframes, "download_douyin_video", download)
    monkeypatch.setitem(sys.modules, "faster_whisper", NS(WhisperModel=None))
    monkeypatch.setattr(transcript, "_decode_audio", lambda *_: [])
    monkeypatch.setattr(keyframes, "_binary", lambda name, _: name)
    monkeypatch.setattr(keyframes, "_duration", lambda *_: 10)
    monkeypatch.setattr(keyframes, "_extract", lambda *args: args[2].write_bytes(jpeg))
    monkeypatch.setattr(keyframes, "_compose_sheet", lambda *args: args[2].write_bytes(jpeg))
    monkeypatch.setattr(ocr.subprocess, "run", run)
    short = "https://v.douyin.com/abc/"
    assert cli.main(["read", short, "--asr", "--keyframes-on-no-speech", "--ocr", "--out", str(tmp_path)]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] and data["resolve"]["canonical_url"] == url
    assert data["transcript"]["error"]["code"] == "no_transcript"
    assert {"import_ms", "resolve_ms", "vad_ms"} <= data["transcript"]["timings_ms"].keys()
    assert data["keyframes"]["contact_sheet_path"] and "resolve_ms" in data["keyframes"]["timings_ms"]
    assert data["keyframes"]["frames"][0]["ocr_text"] == "caption"
    assert transcript.get_transcript(short).canonical_url == url
    assert calls == ["redirect", "post", "download"]


def test_read_skip_and_failure(monkeypatch, capsys):
    monkeypatch.setattr(cli, "resolve_link", lambda *a, **kw: ResolveResult(ok=False, platform="unknown"))
    assert cli.main(["read", "invalid", "--no-transcript", "--keyframes-on-no-speech"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["transcript"] is data["keyframes"] is None
    monkeypatch.setattr(cli, "get_transcript", lambda *a, **kw: TranscriptResult(platform="x", full_text="speech", source="subtitles"))
    assert cli.main(["read", "invalid", "--keyframes-on-no-speech"]) == 0
    assert json.loads(capsys.readouterr().out)["keyframes"] is None


@pytest.mark.parametrize("region", ["full", "subtitle"])
def test_ocr_full_or_failed_crop(tmp_path, monkeypatch, region):
    frame = tmp_path / "original.jpg"
    frame.write_bytes(b"fixture" * 100)
    calls = []

    def run(args, **kwargs):
        if args[1] == "--list-langs":
            return NS(stdout=b"eng", stderr=b"")
        if args[0] == "ffmpeg":
            calls.append("crop")
            raise subprocess.CalledProcessError(1, args)
        assert Path(args[1]) == frame
        return NS(returncode=0, stdout=b"slide", stderr=b"")

    monkeypatch.setattr(ocr.subprocess, "run", run)
    result = KeyframeResult()
    ocr.read_frames([(1, None, frame, None)], result, "tesseract", ["en"], 10, "ffmpeg", region)
    assert result.ocr_text == "slide"
    assert calls == ["crop"]


def test_b23_shared_redirect(monkeypatch):
    calls = []

    def follow(url, **kwargs):
        calls.append(url)
        return "https://www.bilibili.com/video/av2?p=3"

    monkeypatch.setattr(bilibili, "resolve_redirects", follow)
    short = "https://b23.tv/sample"
    assert bilibili.resolve_bilibili(short, ytdlp_extract=lambda *_: {"title": "ok"}).ok
    result = transcript.get_transcript(short, prefer_subtitles=False)
    assert result.canonical_url.endswith("av2?p=3") and calls == [short]


@pytest.mark.parametrize("video_id", ["av1", "BV1xx411c7mQ"])
def test_av1_missing_preserves_page_and_never_uses_av2(video_id):
    import httpx

    calls = []

    def extract(url, opts):
        calls.append(url)
        if "/av1?" in url:
            raise KeyError("bvid")
        raise DownloadError("HTTP Error 412: video unavailable")

    def respond(request):
        assert request.url.params.get("aid") == "1" or request.url.params.get("bvid") == "BV1xx411c7mQ"
        return httpx.Response(200, json={"code": -404})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = bilibili.resolve_bilibili(f"https://www.bilibili.com/video/{video_id}?p=3",
                                           ytdlp_extract=extract, http_client=client, resolver=lambda _: ["8.8.8.8"])
    assert calls[-1].endswith("/BV1xx411c7mQ?p=3") and all("BV1xx411c7mD" not in c for c in calls)
    assert result.error.code == "not_found" and result.id == video_id


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="requires FFmpeg")
@pytest.mark.parametrize("duplicate", [False, True])
def test_watermarked_transition_or_duplicate(tmp_path, duplicate):
    video = tmp_path / "test.mp4"
    if duplicate:
        vf = "trim=start=3.3,setpts=PTS-STARTPTS,tpad=start_mode=clone:start_duration=3.3,hflip=enable='gte(t,3.3)'"
    else:
        vf = ("drawbox=c=0xf6f6f6:t=fill:enable='between(t,1.7,2.3)',"
              "drawbox=x=4:y=4:w=60:h=24:c=0xc0c0c0:t=2,noise=alls=14:allf=t")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=duration=4:size=320x240:rate=10",
                    "-vf", vf, "-c:v", "mpeg4", "-q:v", "1", str(video)], check=True, timeout=30)
    if not duplicate:
        original = tmp_path / "before.jpg"
        keyframes._extract("ffmpeg", video, original, 320, 2, 1, 10)
        assert original.stat().st_size > 320 * 240 * .015
        pixels, = keyframes._pixels("ffmpeg", [original], 10)
        assert sum(pixels) / len(pixels) >= 235 and not keyframes._quality(pixels, None)[0]
    result = keyframes.extract_keyframes(str(video), count=2 if duplicate else 1, output_dir=str(tmp_path))
    assert result.ok and "probe_ms" in result.timings_ms
    timestamps = [item.timestamp_sec for item in result.frames]
    if duplicate:
        assert timestamps[0] == 1 and 3.3 <= timestamps[1] < 4
    else:
        assert abs(timestamps[0] - 2) > .3
    pixels = keyframes._pixels("ffmpeg", [Path(frame.path) for frame in result.frames], 10)
    assert keyframes._quality(pixels[-1], pixels[0] if duplicate else None)[0]
