import json

from social_reader import cli
from social_reader.schemas import (
    AudioAnalysis,
    AudioResult,
    ErrorInfo,
    KeyframeItem,
    KeyframeResult,
    ResolveResult,
    TranscriptResult,
    TranscriptSegment,
)


def test_cli_resolve_outputs_json_and_exit_code(monkeypatch, capsys):
    def fake_resolve(url_or_text, *, include_thread, use_byo_cookie, settings):
        assert url_or_text == "https://x.com/jack/status/20"
        assert include_thread is True and use_byo_cookie is False
        return ResolveResult(platform="x", id="20", text_content="hello")

    monkeypatch.setattr(cli, "resolve_link", fake_resolve)
    code = cli.main(["resolve", "https://x.com/jack/status/20", "--thread"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["text_content"] == "hello"


def test_cli_transcript_flags_and_failure_exit_code(monkeypatch, capsys):
    def fake_transcript(url_or_id, *, prefer_subtitles, languages, allow_local_asr, use_byo_cookie, settings):
        assert url_or_id == "yt:jNQXAC9IVRw"
        assert prefer_subtitles is False and languages == ["en", "zh"]
        assert allow_local_asr is True and use_byo_cookie is True
        return TranscriptResult(
            ok=False, platform="youtube", id="jNQXAC9IVRw",
            error=ErrorInfo(code="asr_unavailable", message="missing"),
        )

    monkeypatch.setattr(cli, "get_transcript", fake_transcript)
    code = cli.main(["transcript", "yt:jNQXAC9IVRw", "--no-subtitles", "--lang", "en", "--lang", "zh", "--asr", "--byo-cookie"])
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False and payload["error"]["code"] == "asr_unavailable"


def test_cli_keyframes_contact_sheet_and_window(monkeypatch, capsys):
    def fake_keyframes(src, *, count, max_width, start_sec, end_sec, contact_sheet, output_dir, use_byo_cookie, settings):
        assert src == "demo.mp4" and count == 4 and max_width == 640
        assert start_sec == 10.0 and end_sec == 30.0 and contact_sheet is True
        assert output_dir == "out" and use_byo_cookie is False
        return KeyframeResult(
            platform="local", source_type="local_file", contact_sheet_path="out/sheet.jpg",
            frames=[KeyframeItem(index=1, timestamp_sec=12.5, path="out/sheet.jpg", width=640, height=360, size_bytes=123)],
        )

    monkeypatch.setattr(cli, "extract_keyframes", fake_keyframes)
    code = cli.main(["keyframes", "demo.mp4", "--count", "4", "--max-width", "640", "--start", "10", "--end", "30", "--contact-sheet", "--out", "out"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["contact_sheet_path"] == "out/sheet.jpg"


def test_cli_audio_flags(monkeypatch, capsys):
    def fake_audio(src, *, start_sec, end_sec, analyze_sync, include_events, output_dir, use_byo_cookie, settings):
        assert src == "demo.mp4" and start_sec == 2.0 and end_sec == 12.0
        assert analyze_sync is False and include_events is True and output_dir == "out" and use_byo_cookie is True
        return AudioResult(
            platform="local",
            source_type="local_file",
            audio_path="out/track.mp3",
            size_bytes=42,
            analysis=AudioAnalysis(estimated_bpm=124.0),
        )

    monkeypatch.setattr(cli, "extract_audio", fake_audio)
    code = cli.main(["audio", "demo.mp4", "--start", "2", "--end", "12", "--no-sync", "--events", "--out", "out", "--byo-cookie"])
    assert code == 0
    raw = capsys.readouterr().out
    assert "\n" not in raw.strip()
    payload = json.loads(raw)
    assert payload["ok"] is True and payload["audio_path"] == "out/track.mp3"


def test_cli_transcript_segments_omitted_by_default(monkeypatch, capsys):
    def fake_transcript(*args, **kwargs):
        return TranscriptResult(
            platform="youtube",
            id="jNQXAC9IVRw",
            source="subtitles",
            full_text="hi there",
            segments=[TranscriptSegment(start_sec=0.0, end_sec=1.0, text="hi there")],
        )

    monkeypatch.setattr(cli, "get_transcript", fake_transcript)
    assert cli.main(["transcript", "yt:jNQXAC9IVRw"]) == 0
    compact = json.loads(capsys.readouterr().out)
    assert compact["segments"] == [] and compact["full_text"] == "hi there"

    assert cli.main(["transcript", "yt:jNQXAC9IVRw", "--segments"]) == 0
    full = json.loads(capsys.readouterr().out)
    assert len(full["segments"]) == 1


def test_lightweight_startup():
    import subprocess
    import sys

    # Check import boundaries in clean interpreters, independent of CI speed.
    script = """
import sys
from social_reader import cli
try:
    cli.main(sys.argv[1:])
except SystemExit as exc:
    assert exc.code == 0
assert not {"yt_dlp", "youtube_transcript_api", "social_reader.audio", "social_reader.ocr",
            "social_reader.transcript", "social_reader.keyframes", "mcp"} & sys.modules.keys()
if sys.argv[1] == "--version":
    assert "pydantic" not in sys.modules and "httpx" not in sys.modules
"""
    for args in (["--version"], ["read", "--help"], ["search", "--help"], ["resolve", "https://example.com/unsupported"]):
        subprocess.run([sys.executable, "-c", script, *args], check=True, timeout=20)


def test_cli_search_youtube_and_instagram(monkeypatch, capsys):
    from social_reader.schemas import SearchHit, SearchResult

    seen: list[tuple[str, str, str]] = []

    def fake_search(platform, query, **kwargs):
        seen.append((platform, query, kwargs["provider"]))
        return SearchResult(
            platform=platform,
            query=query,
            provider_used="youtube" if platform == "youtube" else "bing",
            hits=[
                SearchHit(
                    url="https://www.youtube.com/watch?v=dQw4w9WgXcQ" if platform == "youtube" else "https://www.instagram.com/reel/CmXl7Usr6ww/",
                    canonical_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ" if platform == "youtube" else "https://www.instagram.com/reel/CmXl7Usr6ww/",
                    video_id="dQw4w9WgXcQ" if platform == "youtube" else "CmXl7Usr6ww",
                    channel="DemoChannel" if platform == "youtube" else None,
                    duration_text="03:33" if platform == "youtube" else None,
                    source="youtube" if platform == "youtube" else "bing",
                )
            ],
        )

    monkeypatch.setattr(cli, "search_social", fake_search)
    assert cli.main(["search", "youtube", "demo", "--provider", "youtube", "--lean"]) == 0
    yt_out = json.loads(capsys.readouterr().out)
    assert yt_out["ok"] is True and yt_out["platform"] == "youtube"
    assert yt_out["hits"][0]["channel"] == "DemoChannel" and yt_out["hits"][0]["duration_text"] == "03:33"

    assert cli.main(["search", "instagram", "coffee", "--media-type", "video"]) == 0
    ig_out = json.loads(capsys.readouterr().out)
    assert ig_out["ok"] is True and ig_out["platform"] == "instagram" and ig_out["hits"][0]["video_id"] == "CmXl7Usr6ww"
    assert seen == [("youtube", "demo", "youtube"), ("instagram", "coffee", "auto")]

