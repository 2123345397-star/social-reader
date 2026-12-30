import os
import shutil
import socket
import ssl
import subprocess
import sys
from types import SimpleNamespace as NS

import httpx
import pytest

from social_reader import transcript as tr
from social_reader.config import Settings
from social_reader.url_guard import MEDIA_LIMIT


@pytest.fixture
def local(tmp_path, monkeypatch):
    path = tmp_path / "speech.wav"
    path.touch()
    tr.clear_asr_model_cache()
    monkeypatch.setitem(sys.modules, "faster_whisper", NS(WhisperModel=lambda *_a, **_k: pytest.fail("loaded")))
    yield str(path)
    tr.clear_asr_model_cache()


class Samples:
    def __init__(self, peak):
        self.peak = peak

    def __len__(self):
        return 16000

    def max(self):
        return self.peak

    def min(self):
        return -self.peak


@pytest.mark.parametrize("peak,end", [(0, None), (0.1, 0), (0.1, 7999)])
def test_gate_before_model(local, monkeypatch, peak, end):
    def detect(samples, options):
        assert end is not None and options.speech_pad_ms == 0
        return [{"start": 0, "end": end}] if end else []

    monkeypatch.setitem(sys.modules, "faster_whisper.vad", NS(VadOptions=NS, get_speech_timestamps=detect))
    monkeypatch.setattr(tr, "_decode_audio", lambda *_: Samples(peak))
    result = tr.get_transcript(local, allow_local_asr=True)
    assert not result.ok and result.error.code == "no_transcript"
    assert "contact_sheet" in result.error.hint and result.media_duration_sec == 1
    assert set(result.timings_ms) == {"total_ms", "import_ms", "decode_ms", "vad_ms"}
    assert os.environ["HF_HUB_DISABLE_TELEMETRY"] == "1"


BAD = [NS(start=0, text="Repeat", compression_ratio=2.5),
       NS(start=0, text="Noise", no_speech_prob=.85, avg_logprob=-1), NS(start=0, text="  ")]


def test_speech_reuses_pcm_and_two_models(local, monkeypatch):
    pcm, loads, calls = Samples(.2), [], []
    monkeypatch.setattr(tr, "_decode_audio", lambda *_: pcm)
    monkeypatch.setattr(tr, "_speech_seconds", lambda samples: .5 if samples is pcm else 0)

    class Model:
        def __init__(self, name, **kwargs):
            loads.append(name)

        def transcribe(self, audio, **kwargs):
            assert audio is pcm
            calls.append(kwargs)
            return iter([*BAD, tr.TranscriptSegment(start_sec=0, text=" Good ")]), NS(language="zh")

    monkeypatch.setattr(sys.modules["faster_whisper"], "WhisperModel", Model)
    for name in ["tiny", "tiny", "base", "org/model", "tiny"]:
        result = tr.get_transcript(local, allow_local_asr=True, languages=["zh-Hant"], asr_model=name)
        assert result.ok and result.full_text == "Good"
        assert {"model_load_ms", "transcribe_ms"} <= result.timings_ms.keys()
    assert loads == ["tiny", "base", "org/model", "tiny"]
    assert calls == [dict(language="zh", vad_filter=True, condition_on_previous_text=False)] * 5


def test_path_fallback_filters_all(local, monkeypatch):
    def recognize(path, **kwargs):
        assert path == local and kwargs["language"] is None and kwargs["vad_filter"]
        return BAD, NS(language="en", duration=42)

    monkeypatch.setattr(sys.modules["faster_whisper"], "WhisperModel", lambda *a, **kw: NS(transcribe=recognize))
    result = tr.get_transcript(local, allow_local_asr=True, settings=Settings(ffmpeg_path=local + ".missing"))
    assert not result.ok and result.error.code == "no_transcript" and result.media_duration_sec == 42


@pytest.mark.parametrize("tag,code", [("zh-CN", "zh"), ("zh-Hans", "zh"), ("zh-TW", "zh"),
                                      ("en-US", "en"), ("ja-JP", "ja"), ("", None)])
def test_custom_language(local, tag, code):
    def recognize(path, settings, language):
        assert language == code and settings.asr_model == "distil-small.en"
        return [tr.TranscriptSegment(start_sec=0, text="hello")], language

    assert tr.get_transcript(local, languages=[tag], allow_local_asr=True, asr_model="distil-small.en",
                             asr_transcriber=recognize).ok


@pytest.mark.parametrize("name", ["../tmp", "org/repo/x", "name\n", "x y", "/tmp", "x\\y", "..", ""])
def test_invalid_model(local, name):
    assert tr.get_transcript(local, allow_local_asr=True, asr_model=name).error.code == "invalid_input"


@pytest.mark.parametrize("exc,code,hint", [
    (ImportError("socksio"), "asr_unavailable", "socksio"),
    (AttributeError("module 'av' failed"), "asr_unavailable", "av<17"),
    (socket.gaierror("bad DNS"), "dns_error", "DNS"),
    (ssl.SSLError("bad CA"), "tls_error", "CA"),
    (httpx.ConnectError("bad proxy"), "upstream_error", "connectivity"),
    (RuntimeError("Cookie: secret"), "upstream_error", "device"),
])
def test_model_failure(local, monkeypatch, exc, code, hint):
    def load(*args, **kwargs):
        raise exc

    monkeypatch.setattr(sys.modules["faster_whisper"], "WhisperModel", load)
    monkeypatch.setattr(tr, "_decode_audio", lambda *_: None)
    result = tr.get_transcript(local, allow_local_asr=True)
    assert result.error.code == code and hint in result.error.hint
    assert "secret" not in result.model_dump_json()


@pytest.mark.parametrize("mb,height", [(256, 720), (8, 360)])
def test_audio_selector_and_proxy(monkeypatch, tmp_path, mb, height):
    for scheme in ("socks5", "socks5h"):
        with httpx.Client(proxy=f"{scheme}://localhost:9000"):
            pass

    def download(url, directory, opts, result, factory):
        assert opts["format"] == f"bestaudio[filesize<={mb}M]/bestaudio/best[height<={height}]/best"
        assert opts["max_filesize"] == mb * 1024**2
        with factory({"quiet": True}) as ydl:
            assert callable(ydl.build_format_selector(opts["format"]))

    monkeypatch.setattr("social_reader.keyframes._download_video", download)
    tr._download_audio("url", tmp_path, {"max_filesize": mb * 1024**2}, None, max_height=height)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires FFmpeg")
def test_real_ffmpeg_pcm(local, monkeypatch):
    import array

    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                    "-t", "1", local], check=True)

    def frombuffer(data, dtype):
        assert dtype == "<f4"
        values = array.array("f", data)
        assert len(values) == 16000 and not any(values)
        return Samples(0)

    monkeypatch.setitem(sys.modules, "numpy", NS(frombuffer=frombuffer))
    result = tr.get_transcript(local, allow_local_asr=True)
    assert result.error.code == "no_transcript" and result.media_duration_sec == 1


def test_ytdlp_duration_on_vad_exit(local, monkeypatch):
    from pathlib import Path

    class Download:
        build_format_selector = tr.YoutubeDL.build_format_selector

        def __init__(self, opts):
            assert opts["max_filesize"] == MEDIA_LIMIT and opts["nocheckcertificate"] is False
            self.path = Path(opts["outtmpl"].replace("%(ext)s", "webm"))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download):
            self.path.write_bytes(b"audio")
            return {"duration": 2.0, "vcodec": "none"}

        def prepare_filename(self, info):
            return self.path

    monkeypatch.setattr(tr, "YoutubeDL", Download)
    monkeypatch.setattr(tr, "_decode_audio", lambda *_: Samples(0))
    result = tr.get_transcript("yt:Ab1_CD2-ef3", prefer_subtitles=False, allow_local_asr=True,
                               settings=Settings(media_cache_ttl_sec=0))
    assert result.error.code == "no_transcript" and result.metadata_duration_sec == 2.0
    assert result.duration_sec == result.media_duration_sec == 1.0
    assert "2.00s" in result.warnings[-1] and "1.00s" in result.warnings[-1]


def test_decoder_traceback_identifies_pyav(local):
    def decode_audio(*args):
        raise TypeError("unexpected argument with secret")

    result = tr.get_transcript(local, allow_local_asr=True, asr_transcriber=decode_audio)
    assert result.error.code == "asr_unavailable" and "av==16.0.1" in result.error.hint
    assert "secret" not in result.model_dump_json()


@pytest.mark.parametrize("spans,seconds", [([(7, 10)], 0), ([(0, 2), (0, 2), (1, 3)], 3), ([(2, 6)], 1)])
def test_exact_vad_overlap(local, monkeypatch, spans, seconds):
    class TenSeconds(Samples):
        def __len__(self):
            return 160000

    chunks = [{"start": 16000, "end": 48000}, {"start": 0, "end": 32000}]
    monkeypatch.setitem(sys.modules, "faster_whisper.vad", NS(VadOptions=NS, get_speech_timestamps=lambda *a: chunks))
    monkeypatch.setattr(tr, "_decode_audio", lambda *a: TenSeconds(.2))
    segments = [NS(start=a, end=b, text="hello") for a, b in spans]
    model = NS(transcribe=lambda *a, **kw: (segments, NS(language="en")))
    monkeypatch.setattr(sys.modules["faster_whisper"], "WhisperModel", lambda *a, **kw: model)
    metrics = tr.get_transcript(local, allow_local_asr=True).asr_metrics
    assert metrics["effective_speech_coverage_method"] == "interval_intersection"
    assert metrics["speech_seconds"] == 3 and metrics["speech_overlap_seconds"] == seconds
    assert metrics["effective_speech_coverage_ratio"] == seconds / 10
    assert metrics["vad_speech_overlap_ratio"] == round(seconds / 3, 3)
