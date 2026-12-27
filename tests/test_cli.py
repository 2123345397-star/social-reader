import json

from social_reader import cli
from social_reader.schemas import ErrorInfo, KeyframeItem, KeyframeResult, ResolveResult, TranscriptResult


def test_cli_resolve_outputs_json_and_exit_code(monkeypatch, capsys):
    def fake_resolve(url_or_text, *, include_thread, use_byo_cookie):
        assert url_or_text == "https://x.com/jack/status/20"
        assert include_thread is True and use_byo_cookie is False
        return ResolveResult(platform="x", id="20", text_content="hello")

    monkeypatch.setattr(cli, "resolve_link", fake_resolve)
    code = cli.main(["resolve", "https://x.com/jack/status/20", "--thread"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["text_content"] == "hello"


def test_cli_transcript_flags_and_failure_exit_code(monkeypatch, capsys):
    def fake_transcript(url_or_id, *, prefer_subtitles, languages, allow_local_asr, use_byo_cookie):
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
    def fake_keyframes(src, *, count, max_width, start_sec, end_sec, contact_sheet, output_dir, use_byo_cookie):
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
