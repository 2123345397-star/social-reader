import array
import math
import shutil
import subprocess
from pathlib import Path

import pytest
from yt_dlp.utils import DownloadError

from social_reader import audio
from social_reader.config import Settings
from social_reader.schemas import MediaItem, ResolveResult


def _pulse_pcm(duration_sec: float = 4.0, bpm: float = 120.0, sample_rate: int = 8000) -> bytes:
    total = int(duration_sec * sample_rate)
    samples = array.array("h", [0] * total)
    beat_interval = 60.0 / bpm
    t = 0.5
    while t < duration_sec - 0.1:
        start = int(t * sample_rate)
        length = int(0.06 * sample_rate)
        for j in range(length):
            if start + j < total:
                env = math.exp(-j / (0.02 * sample_rate))
                val = int(26000 * env * math.sin(2.0 * math.pi * 440.0 * j / sample_rate))
                samples[start + j] = max(-32767, min(32767, val))
        t += beat_interval
    return samples.tobytes()


def test_analyze_pcm_estimates_bpm_and_av_sync():
    pcm = _pulse_pcm(duration_sec=4.0, bpm=120.0)
    analysis = audio.analyze_pcm(pcm, sample_rate=8000, scene_cuts=[1.02, 2.0, 3.05])
    assert analysis.estimated_bpm is not None
    assert 115.0 <= analysis.estimated_bpm <= 125.0
    assert analysis.beat_count == len(analysis.beat_timestamps_sec) >= 5
    assert analysis.scene_cut_count == 3
    assert analysis.scene_cut_timestamps_sec == [1.02, 2.0, 3.05]
    assert analysis.av_sync_ratio == 1.0
    assert all(ev.on_beat for ev in analysis.av_sync_events)
    assert analysis.rms_db is not None and analysis.peak_db is not None
    assert analysis.pacing_summary and "120 BPM" in analysis.pacing_summary

    compact = audio.analyze_pcm(pcm, sample_rate=8000, scene_cuts=[1.02, 2.0, 3.05], include_events=False)
    assert compact.beat_count == analysis.beat_count and compact.scene_cut_count == 3
    assert compact.av_sync_ratio == 1.0 and compact.estimated_bpm == analysis.estimated_bpm
    assert compact.beat_timestamps_sec == [] and compact.scene_cut_timestamps_sec == [] and compact.av_sync_events == []


def test_analyze_pcm_handles_silence_and_empty_input():
    silent = b"\x00\x00" * 8000
    analysis = audio.analyze_pcm(silent, sample_rate=8000)
    assert analysis.estimated_bpm is None
    assert analysis.beat_timestamps_sec == []
    assert analysis.silent_ratio == 1.0
    assert analysis.pacing_summary == "mostly silent audio"

    empty = audio.analyze_pcm(b"", sample_rate=8000, scene_cuts=[1.5])
    assert empty.scene_cut_timestamps_sec == [1.5]
    assert empty.estimated_bpm is None


def test_extract_audio_validates_inputs_and_missing_ffmpeg(tmp_path, monkeypatch):
    bad = audio.extract_audio(str(tmp_path / "x.mp4"), start_sec=5.0, end_sec=3.0)
    assert not bad.ok and bad.error.code == "invalid_input"

    missing = audio.extract_audio(str(tmp_path / "nope.mp4"))
    assert not missing.ok and missing.error.code == "not_found"

    sample = tmp_path / "sample.mp4"
    sample.write_bytes(b"mp4")
    monkeypatch.setattr(audio, "_binary", lambda name, configured: None)
    no_ff = audio.extract_audio(str(sample))
    assert not no_ff.ok and no_ff.error.code == "ffmpeg_unavailable"

    blocked = audio.extract_audio("https://example.com/clip.mp4")
    assert not blocked.ok and blocked.error.code == "unsupported_domain"


def test_extract_audio_local_mocked_pipeline_and_no_sync(tmp_path, monkeypatch):
    sample = tmp_path / "clip.mp4"
    sample.write_bytes(b"fake-media")
    out_dir = tmp_path / "out"
    monkeypatch.setattr(audio, "_binary", lambda name, configured: f"/usr/bin/{name}")

    def fake_mp3(ffmpeg, source, output, start_sec, duration_sec, timeout):
        assert source == sample
        assert start_sec == 1.0 and duration_sec == 3.0
        output.write_bytes(b"ID3fake-mp3-bytes")

    pcm = _pulse_pcm(duration_sec=3.0, bpm=120.0)
    result = audio.extract_audio(
        str(sample),
        start_sec=1.0,
        end_sec=4.0,
        analyze_sync=True,
        output_dir=str(out_dir),
        probe_duration=lambda *args: 10.0,
        mp3_extractor=fake_mp3,
        pcm_decoder=lambda *args: pcm,
        scene_detector=lambda *args: [2.0, 3.0],
    )
    assert result.ok and result.platform == "local" and result.source_type == "local_file"
    assert result.duration_sec == 10.0
    assert result.audio_path and Path(result.audio_path).is_file()
    assert result.size_bytes == len(b"ID3fake-mp3-bytes")
    assert result.analysis is not None and result.analysis.av_sync_ratio == 1.0
    assert result.analysis.beat_count >= 4 and result.analysis.scene_cut_count == 2
    assert result.analysis.beat_timestamps_sec == [] and result.analysis.av_sync_events == []

    # analyze_sync=False skips beat/scene analysis
    no_sync = audio.extract_audio(
        str(sample),
        analyze_sync=False,
        output_dir=str(out_dir),
        probe_duration=lambda *args: 10.0,
        mp3_extractor=lambda _f, _s, out, *_rest: out.write_bytes(b"ID3mp3"),
    )
    assert no_sync.ok and no_sync.analysis is None


def test_extract_audio_remote_byo_cookie_retry_and_cleanup(tmp_path, monkeypatch):
    cookie_file = tmp_path / "bili.txt"
    cookie_file.write_text("# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\tsecret\n", encoding="utf-8")
    monkeypatch.setattr(audio, "_binary", lambda name, configured: f"/usr/bin/{name}")
    seen_cookies: list[str | None] = []
    temp_download_paths: list[Path] = []

    def fake_download(url, target_dir, opts):
        seen_cookies.append(opts.get("cookiefile"))
        if not opts.get("cookiefile"):
            raise DownloadError("HTTP Error 401: login required")
        dl = target_dir / "video.mp4"
        dl.write_bytes(b"video")
        temp_download_paths.append(dl)
        return dl

    settings = Settings(bilibili_cookies_file=str(cookie_file), keyframes_dir=str(tmp_path / "out"))
    result = audio.extract_audio(
        "https://www.bilibili.com/video/BV1xx411c7mD",
        analyze_sync=False,
        settings=settings,
        media_downloader=fake_download,
        probe_duration=lambda *args: 12.0,
        mp3_extractor=lambda _f, _s, out, *_rest: out.write_bytes(b"ID3bili"),
    )
    assert result.ok and result.auth_mode_used == "byo_cookie"
    assert len(seen_cookies) == 2 and seen_cookies[0] is None and seen_cookies[1] is not None
    assert temp_download_paths and not temp_download_paths[0].exists()


def test_extract_audio_douyin_image_note_returns_hint(tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "_binary", lambda name, configured: f"/usr/bin/{name}")
    monkeypatch.setattr(
        audio,
        "resolve_douyin",
        lambda url, **kwargs: ResolveResult(
            platform="douyin",
            id="123",
            canonical_url=url,
            media_urls=[MediaItem(type="image", url="https://p3.douyinpic.com/a.jpg")],
        ),
    )
    result = audio.extract_audio("https://www.douyin.com/video/123", output_dir=str(tmp_path / "out"))
    assert not result.ok and result.error.code == "invalid_input"
    assert result.error.hint and "resolve_link" in result.error.hint


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_extract_audio_real_ffmpeg_integration(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg
    video = tmp_path / "beat_cuts.mp4"
    # 4s video with sharp color scene cuts at 1.0s, 2.0s, 3.0s and 120 BPM clicks at 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5s
    cmd = [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=0x111111:s=160x120:r=25:d=1",
        "-f", "lavfi", "-i", "color=c=0xeeeeee:s=160x120:r=25:d=1",
        "-f", "lavfi", "-i", "color=c=0x0044ff:s=160x120:r=25:d=1",
        "-f", "lavfi", "-i", "color=c=0xffdd00:s=160x120:r=25:d=1",
        "-f", "lavfi", "-i", "aevalsrc='if(lt(mod(t,0.5),0.05),0.85*sin(2*PI*660*t),0)':s=22050:d=4",
        "-filter_complex", "[0:v][1:v][2:v][3:v]concat=n=4:v=1:a=0[v]",
        "-map", "[v]", "-map", "4:a",
        "-c:v", "mpeg4", "-c:a", "aac", "-shortest", "-y", str(video),
    ]
    subprocess.run(cmd, check=True, capture_output=True)

    result = audio.extract_audio(str(video), analyze_sync=True, include_events=True, output_dir=str(tmp_path / "out"))
    assert result.ok, result.error
    assert result.audio_path and Path(result.audio_path).is_file()
    assert result.size_bytes and result.size_bytes > 500
    assert result.analysis is not None
    assert result.analysis.estimated_bpm is not None
    assert 115.0 <= result.analysis.estimated_bpm <= 125.0
    assert result.analysis.scene_cut_count >= 2 and len(result.analysis.scene_cut_timestamps_sec) >= 2
    assert result.analysis.av_sync_ratio is not None and result.analysis.av_sync_ratio >= 0.5
