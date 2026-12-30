import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from social_reader import transcript


@pytest.fixture
def backend(tmp_path):
    # Exercise the actual CLI and worker. Only replace platform I/O and native inference.
    (tmp_path / "sitecustomize.py").write_text("""
import os, time
from pathlib import Path
from social_reader import adapters, keyframes, transcript
from social_reader.schemas import ResolveResult, KeyframeResult, KeyframeItem, TranscriptResult, ErrorInfo
adapters.resolve_link = lambda url, **kw: ResolveResult(platform=url.split(":")[0], title="kept")
keyframes.extract_keyframes = lambda *a, **kw: KeyframeResult(frames=[
    KeyframeItem(index=1, path="preview.jpg", size_bytes=1)])
transcript.fetch_bilibili_subtitles = lambda *a, **kw: TranscriptResult(
    ok=False, platform="bilibili", error=ErrorInfo(code="auth_required", message="Subtitle login required"))
def media(result, settings, cookie, client, resolver, downloader, kind, process, **kwargs):
    result.warnings.append("download started")
    if os.getenv("BLOCK") == "download":
        time.sleep(60)
    result.timings_ms["download_ms"] = 123
    return process(Path("clip"))
keyframes._remote_media = media
class PCM:
    def __len__(self): return 160000
    def min(self): return 0
    def max(self): return 1
transcript._decode_audio = lambda *a: PCM()
transcript._speech_seconds = lambda *a: 3.0
""")
    (tmp_path / "faster_whisper.py").write_text("""
import os, signal, time
from pathlib import Path
from types import SimpleNamespace as NS
os.write(1, b"native output")
class WhisperModel:
    def __init__(self, *a, **kw): pass
    def transcribe(self, *a, **kw):
        Path("pid").write_text(str(os.getpid()))
        if os.getenv("BLOCK") == "transcribe":
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            time.sleep(60)
        return [NS(start=0, end=2, text="test", avg_logprob=-.1)], NS(language="en")
""")
    (tmp_path / "clip").touch()

    def run(block, *args):
        env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(tmp_path), str(Path(transcript.__file__).parents[1])]),
                   BLOCK=block, TMPDIR=str(tmp_path), TEMP=str(tmp_path), TMP=str(tmp_path))
        proc = subprocess.run([sys.executable, "-m", "social_reader.cli", *args, "--asr", "--progress"],
                              timeout=25, capture_output=True, env=env, cwd=tmp_path)
        assert proc.returncode in (0, 1), proc.stderr
        assert len(proc.stdout.splitlines()) == 1 and b"native output" not in proc.stderr
        if block == "transcribe":
            assert b"transcribe start" in proc.stderr and b"model_load done" in proc.stderr
        return json.loads(proc.stdout)
    return run


def assert_reaped(pid):
    if os.name == "nt":
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x100000, False, pid)
        if handle:
            try:
                assert kernel.WaitForSingleObject(ctypes.c_void_p(handle), 0) == 0
            finally:
                kernel.CloseHandle(ctypes.c_void_p(handle))
        else:
            assert ctypes.get_last_error() == 87
    else:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


@pytest.mark.parametrize("source,status", [("douyin:12345", "no_public_subtitles"), ("bilibili:av123", "auth_required")])
def test_cli_reaps_blocked_worker_and_keeps_visual_budget(backend, tmp_path, source, status):
    data = backend("transcribe", "read", source, "--keyframes", "--total-timeout", "7", "--keyframes-reserve", "2")
    tr = data["transcript"]
    assert tr["error"]["code"] == "timeout" and tr["timeout_stage"] == tr["error"]["stage"] == "transcribe"
    assert data["stages"]["subtitles"] == status and data["stages"]["asr"] == "timeout"
    assert tr["timings_ms"]["download_ms"] == 123 and "download started" in tr["warnings"]
    assert {"resolve_ms", "subtitles_ms", "decode_ms", "vad_ms", "model_load_ms", "asr_queue_ms"} <= tr["timings_ms"].keys()
    assert tr["duration_sec"] == 10
    assert data["content_read"] and data["content_status"] == "visual"
    assert_reaped(int((tmp_path / "pid").read_text()))


def test_download_timeout_preserves_completed_stages(backend):
    tr = backend("download", "transcript", "douyin:12345", "--total-timeout", "1")
    assert tr["error"]["code"] == "timeout" and tr["timeout_stage"] == "download"
    assert tr["asr_status"] == "timeout" and tr["subtitle_status"] == "no_public_subtitles"
    assert "subtitles_ms" in tr["timings_ms"] and "download started" in tr["warnings"]


def test_worker_success_and_tiny_confidence(backend):
    data = backend("", "read", "douyin:12345", "--fast")
    assert data["transcript"]["full_text"] == "test"
    assert data["transcript"]["asr_metrics"]["effective_speech_coverage_method"] == "upper_bound_estimate"
    assert data["transcript_confidence"] == "high" and not data["reliable_transcript_available"]
    assert not data["quality_summary"]["accuracy_verified"] and "--asr-model base" in data["quality_summary"]["review_hint"]


def test_slot_contention_honors_deadline(tmp_path, monkeypatch):
    monkeypatch.setattr(transcript, "gettempdir", lambda: str(tmp_path))
    script = """
import sys
from social_reader import transcript
from social_reader._deadline import budget
transcript.gettempdir = lambda: sys.argv[1]
try:
    with budget(.2), transcript._asr_slot(1):
        print("acquired")
except transcript.UrlGuardError as exc:
    print(exc.code)
"""
    def attempt():
        return subprocess.check_output([sys.executable, "-c", script, str(tmp_path)], timeout=15).strip()

    with transcript._asr_slot(1):
        assert attempt() == b"timeout"
    assert attempt() == b"acquired"
    assert transcript._effective_cpu_threads(2, 8) == 2
