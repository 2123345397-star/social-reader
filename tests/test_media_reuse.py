import re
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from social_reader import _media_cache as cache, audio, cli, keyframes, ocr, server, transcript
from social_reader.config import Settings
from social_reader.schemas import KeyframeResult, MediaItem, ResolveResult, TranscriptResult, TranscriptSegment

JPEG = b"\xff\xd8\xff\xc2\x00\x0b\x08\x00\x78\x00\xf0\x01\x01\x11\x00\xff\xd9"


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(cache, "_entries", {})
    monkeypatch.setattr(cache, "_root", NS(name=str(tmp_path)))


def test_cache_bounds_expiry_and_streams(tmp_path, monkeypatch):
    now = [0]
    monkeypatch.setattr(cache, "time", NS(monotonic=lambda: now[0], perf_counter=lambda: now[0]))
    calls = []
    requests = iter(range(20))

    def get(key, kind="audio", ttl=3, cookie=False):
        directory = tmp_path / str(next(requests))
        directory.mkdir()
        result = TranscriptResult(platform="x", canonical_url=f"https://x.com/secret/{key}")
        jar = tmp_path / "private"
        if cookie:
            jar.touch()
            result.auth_mode_used = "byo_cookie"

        def download():
            calls.append(kind)
            path = directory / "download"
            path.write_bytes(b"1234")
            return path

        settings = Settings(media_cache_ttl_sec=ttl, x_cookies_file=str(jar))
        assert cache.cached_media(result, settings, directory, kind, download).read_bytes() == b"1234"

    get(1)
    get(1, "frames")
    get(2, "video")
    get(2, "audio")
    get(2, "frames")
    assert calls == ["audio", "frames", "video"]
    get(2, cookie=True)
    assert len(calls) == 4
    get(3)
    assert len(cache._entries) == 4
    paths = [entry[0] for entry in cache._entries.values()]
    assert all(re.fullmatch("[a-f0-9]{64}", path.name) for path in paths)
    now[0] += 3
    get(3)
    assert all(not p.exists() for p in paths if p.name not in cache._entries)
    assert len(cache._entries) == 1 and len(calls) == 6
    get(3, ttl=0)
    assert len(calls) == 7
    monkeypatch.setattr(cache, "MEDIA_LIMIT", 5)
    get(4)
    assert len(cache._entries) == 1


def test_douyin_shared_across_three_tools(tmp_path, monkeypatch):
    calls = []
    post = ResolveResult(platform="douyin", media_urls=[
        MediaItem(type="video", url="https://example.org/clip", duration_sec=179.816, duration_source="metadata"),
    ])
    assert post.model_dump(mode="json")["media_urls"][0]["duration_source"] == "metadata"

    def fetch(post, directory, *args):
        calls.append(post)
        path = directory / "clip"
        path.write_bytes(b"original")
        return path

    monkeypatch.setattr(keyframes, "resolve_douyin", lambda *a, **kw: post)
    monkeypatch.setattr(keyframes, "download_douyin_video", fetch)
    for module in (keyframes, audio):
        monkeypatch.setattr(module, "_binary", lambda name, _: name)
    settings = Settings(keyframes_dir=str(tmp_path / "out"))
    result = transcript.get_transcript(
        "douyin:456", allow_local_asr=True, settings=settings,
        asr_transcriber=lambda *_: ([TranscriptSegment(start_sec=0, text="words")], "en"),
    )
    assert result.ok and result.metadata_duration_sec == 179.816 and "download_ms" in result.timings_ms
    opts = dict(settings=settings, probe_duration=lambda *_: 182.834)
    frames = keyframes.extract_keyframes("douyin:456", count=1, frame_extractor=lambda *a: a[2].write_bytes(JPEG),
                                         **opts)
    track = audio.extract_audio("douyin:456", analyze_sync=False, mp3_extractor=lambda *a: a[2].write_bytes(b"mp3"),
                                **opts)
    assert calls == [post]
    for item in (frames, track):
        assert item.ok and item.duration_sec == item.media_duration_sec == 182.834
        assert item.metadata_duration_sec == 179.816
        assert "179.82s" in item.warnings[-1] and "182.83s" in item.warnings[-1]
        assert "resolve_ms" in item.timings_ms
        assert "download_ms" not in item.timings_ms and "extract_ms" in item.timings_ms


@pytest.mark.parametrize("available", [True, False])
def test_ocr_before_composition(tmp_path, monkeypatch, available):
    path = tmp_path / "source"
    path.touch()
    monkeypatch.setattr(keyframes, "_binary", lambda name, _: name if available or name != "tesseract" else None)
    seen = []

    def run(args, **kw):
        assert kw["shell"] is False
        if args[1] == "--list-langs":
            return NS(stdout=b"chi_sim\neng", stderr=b"")
        assert args[4:] == ["chi_sim+eng", "--psm", "6", "-c", "tessedit_create_tsv=1"]
        assert Path(args[1]).read_bytes() == JPEG
        seen.append(args[1])
        return NS(stdout=b"Repeated title\n" if "frame-01" in args[1] else b"Repeated title!\nNew", stderr=b"", returncode=0)

    def compose(exe, paths, target, width, timeout):
        assert len(seen) == (2 if available else 0)
        target.write_bytes(JPEG)

    monkeypatch.setattr(ocr.subprocess, "run", run)
    result = keyframes.extract_keyframes(
        str(path), count=2, contact_sheet=True, ocr=True, ocr_languages=["zh-CN"], output_dir=str(tmp_path),
        frame_extractor=lambda *a: a[2].write_bytes(JPEG), probe_duration=lambda *_: 10, sheet_composer=compose,
    )
    assert result.ok and "ocr_ms" in result.timings_ms
    if available:
        assert result.ocr_text == "[00:02] Repeated title\n[00:07] New"
    else:
        assert "Tesseract" in result.warnings[-1]


def test_new_flags_and_settings(monkeypatch):
    monkeypatch.setenv("SOCIAL_READER_MEDIA_CACHE_TTL", "0")
    monkeypatch.setenv("SOCIAL_READER_TESSERACT_PATH", "ocr.exe")
    settings = Settings.from_env()
    assert settings.media_cache_ttl_sec == 0 and settings.tesseract_path == "ocr.exe"
    calls = []

    def speech(src, **kwargs):
        calls.append(kwargs)
        return TranscriptResult(platform="local")

    def frames(src, **kwargs):
        calls.append(kwargs)
        return KeyframeResult()

    monkeypatch.setattr(cli, "get_transcript", speech)
    monkeypatch.setattr(cli, "extract_keyframes", frames)
    monkeypatch.setattr(server, "read_transcript", speech)
    monkeypatch.setattr(server, "read_keyframes", frames)
    cli.main(["transcript", "clip", "--asr", "--asr-model", "tiny"])
    server.get_transcript("clip", allow_local_asr=True, asr_model="tiny")
    cli.main(["keyframes", "clip", "--ocr", "--ocr-lang", "zh"])
    server.extract_keyframes("clip", ocr=True, ocr_languages=["zh"])
    assert all(item["asr_model"] == "tiny" for item in calls[:2])
    assert all(item["ocr"] and item["ocr_languages"] == ["zh"] for item in calls[2:])
