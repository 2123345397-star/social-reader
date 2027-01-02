import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from youtube_transcript_api import FetchedTranscript, FetchedTranscriptSnippet

from social_reader import transcript
from social_reader.config import Settings

YOUTUBE_ID = "Ab1_CD2-ef3"
BILIBILI_ID = "BV1xx411c7mD"
SETTINGS = Settings(asr_model="test-model", asr_device="cpu", asr_compute_type="float32", timeout_sec=3)


def unexpected(*args, **kwargs):
    pytest.fail("This path should not perform a backend request")


def test_subtitles_win_before_any_local_audio_request():
    def fetch(video_id, languages):
        assert video_id == YOUTUBE_ID and languages == ["fr", "en"]
        return FetchedTranscript([FetchedTranscriptSnippet("Text", 0, 1)], video_id, "French", "fr", False)

    result = transcript.get_transcript(
        f"Watch https://youtu.be/{YOUTUBE_ID} today.", settings=SETTINGS,
        languages=["fr", "en"], allow_local_asr=True, transcript_fetcher=fetch,
        audio_downloader=unexpected, asr_transcriber=unexpected,
    )
    assert result.ok and result.source == "subtitles" and result.language == "fr"
    assert result.full_text == "Text" and result.canonical_url.endswith(f"?v={YOUTUBE_ID}")


@pytest.mark.parametrize(("value", "expected", "video_id", "canonical"), [
    (BILIBILI_ID, "bilibili", BILIBILI_ID, f"https://www.bilibili.com/video/{BILIBILI_ID}"),
    ("av123", "bilibili", "av123", "https://www.bilibili.com/video/av123"),
    (f"bilibili:{BILIBILI_ID}", "bilibili", BILIBILI_ID, f"https://www.bilibili.com/video/{BILIBILI_ID}"),
    (f"youtube:{YOUTUBE_ID}", "youtube", YOUTUBE_ID, f"https://www.youtube.com/watch?v={YOUTUBE_ID}"),
    (f"yt:{YOUTUBE_ID}", "youtube", YOUTUBE_ID, f"https://www.youtube.com/watch?v={YOUTUBE_ID}"),
    ("douyin:123", "douyin", "123", "https://www.douyin.com/video/123"),
    ("x:123", "x", "123", "https://x.com/i/status/123"),
])
def test_unambiguous_ids_resolve_without_subtitle_lookup_when_disabled(value, expected, video_id, canonical):
    result = transcript.get_transcript(
        value, settings=SETTINGS, prefer_subtitles=False, transcript_fetcher=unexpected, ytdlp_extract=unexpected,
    )
    assert not result.ok and result.error.code == "no_transcript"
    assert "allow_local_asr=True" in result.error.hint and result.source == "none"
    assert (result.platform, result.id, result.canonical_url) == (expected, video_id, canonical)


@pytest.mark.parametrize("value", ["123456", YOUTUBE_ID, "yt:short", "x:123/photo/1", "bilibili:BVabc"])
def test_ambiguous_or_invalid_ids(value):
    result = transcript.get_transcript(value, settings=SETTINGS, transcript_fetcher=unexpected, ytdlp_extract=unexpected)
    assert not result.ok and result.error.code == "invalid_input"


def test_missing_subtitles_return_clear_no_transcript_error():
    result = transcript.get_transcript(
        BILIBILI_ID, settings=SETTINGS, ytdlp_extract=lambda *_: {},
        audio_downloader=unexpected, asr_transcriber=unexpected,
    )
    assert not result.ok and result.platform == "bilibili"
    assert result.error.code == "no_transcript" and result.segments == []


def test_x_reads_an_available_inline_subtitle():
    def extract(url, options):
        assert url == "https://x.com/example/status/123"
        return {"subtitles": {"en": [{"ext": "vtt", "data": "WEBVTT\n\n00:01.000 --> 00:02.000\nCaption"}]}}

    result = transcript.get_transcript(
        "https://twitter.com/example/status/123/video/1", settings=SETTINGS, ytdlp_extract=extract,
    )
    assert result.ok and result.full_text == "Caption" and result.platform == "x"


def test_douyin_reports_subtitle_availability():
    result = transcript.get_transcript("douyin:123", settings=SETTINGS, ytdlp_extract=unexpected)
    assert not result.ok and result.error.code == "no_transcript"
    assert "Douyin" in result.warnings[0]


def test_missing_faster_whisper_is_reported_before_download(monkeypatch):
    monkeypatch.setitem(sys.modules, "faster_whisper", None)
    monkeypatch.delenv("HF_HUB_DISABLE_TELEMETRY", raising=False)
    result = transcript.get_transcript(
        f"yt:{YOUTUBE_ID}", settings=SETTINGS, prefer_subtitles=False,
        allow_local_asr=True, audio_downloader=unexpected,
    )
    assert not result.ok and result.error.code == "asr_unavailable"
    assert "faster-whisper" in result.error.hint


@pytest.mark.parametrize("fails", [False, True])
def test_local_asr_with_injected_hooks_cleans_up_audio(fails):
    written = []

    def download(url, directory, options):
        assert url == f"https://www.bilibili.com/video/{BILIBILI_ID}?p=2"
        assert options["http_headers"]["Referer"] == "https://www.bilibili.com/"
        assert options["socket_timeout"] == 3 and options["noplaylist"]
        audio = directory / "audio.webm"
        audio.write_bytes(b"test audio")
        written.append(audio)
        return audio

    def transcribe(audio, settings):
        assert audio == written[0] and audio.read_bytes() == b"test audio"
        assert settings is SETTINGS

        def segments():
            assert audio.exists()
            if fails:
                raise RuntimeError("model failed")
            yield transcript.TranscriptSegment(start_sec=0, end_sec=2.3, text=" First sentence. ")
            yield transcript.TranscriptSegment(start_sec=2.3, end_sec=3, text="Second sentence.")

        return segments(), "en"

    result = transcript.get_transcript(
        f"https://www.bilibili.com/video/{BILIBILI_ID}?p=2", settings=SETTINGS, ytdlp_extract=lambda *_: {},
        allow_local_asr=True, audio_downloader=download, asr_transcriber=transcribe,
    )
    assert not written[0].exists() and not written[0].parent.exists()
    if fails:
        assert not result.ok and result.error.code == "upstream_error"
    else:
        assert result.ok and result.source == "local_asr" and result.language == "en"
        assert result.full_text == "First sentence. Second sentence." and len(result.segments) == 2


def test_default_audio_downloader_and_whisper_wiring_use_no_browser_cookies(monkeypatch):
    class FakeYDL:
        def __init__(self, options):
            assert options["format"] == "bestaudio" and options["skip_download"] is False
            assert options["noplaylist"] and "cookiesfrombrowser" not in options
            self.audio = Path(options["outtmpl"].replace("%(ext)s", "webm"))

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def extract_info(self, url, *, download):
            assert url == f"https://www.youtube.com/watch?v={YOUTUBE_ID}" and download
            self.audio.write_bytes(b"audio")
            return {"id": YOUTUBE_ID}

        def prepare_filename(self, info):
            return str(self.audio)

    class FakeWhisperModel:
        def __init__(self, model, *, device, compute_type):
            assert (model, device, compute_type) == ("test-model", "cpu", "float32")

        def transcribe(self, audio):
            assert Path(audio).is_file()
            return iter([SimpleNamespace(start=0, end=1, text="Recognized")]), SimpleNamespace(language="en")

    monkeypatch.setattr(transcript, "YoutubeDL", FakeYDL)
    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=FakeWhisperModel))
    monkeypatch.delenv("HF_HUB_DISABLE_TELEMETRY", raising=False)
    result = transcript.get_transcript(
        f"yt:{YOUTUBE_ID}", settings=SETTINGS, prefer_subtitles=False, allow_local_asr=True,
    )
    assert result.ok and result.full_text == "Recognized"


def test_douyin_no_login_asr_uses_resolve_and_direct_download():
    import json
    import httpx

    seen = []

    def respond(request):
        seen.append(request.headers["Host"])
        if request.headers["Host"] == "www.iesdouyin.com":
            post = {"aweme_id": "123", "video": {"play_addr": {"url_list": ["https://video.cdn.example/clip.mp4"]}}}
            data = {"loaderData": {"video_main": {"videoInfoRes": {"item_list": [post]}}}}
            return httpx.Response(200, text="window._ROUTER_DATA=" + json.dumps(data))
        return httpx.Response(200, content=b"mp4bytes")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = transcript.get_transcript(
            "douyin:123",
            settings=SETTINGS,
            allow_local_asr=True,
            http_client=client,
            resolver=lambda _: ["8.8.8.8"],
            asr_transcriber=lambda audio, _: (
                [transcript.TranscriptSegment(start_sec=0.0, end_sec=1.5, text="Douyin speech")],
                "zh",
            ),
        )
    assert result.ok and result.source == "local_asr" and result.auth_mode_used == "no_login"
    assert result.full_text == "Douyin speech"
    assert seen == ["www.iesdouyin.com", "video.cdn.example"]


def test_x_transcript_tries_fxembed_captions_before_ytdlp():
    payload = {
        "code": 200,
        "tweet": {
            "id": "888",
            "media": {
                "videos": [{
                    "url": "https://video.twimg.com/v.mp4",
                    "captions": [{"language": "en", "format": "vtt", "url": "https://video.twimg.com/c.vtt"}],
                }]
            },
        },
    }
    res = transcript.get_transcript(
        "x:888",
        settings=SETTINGS,
        x_fetch_json=lambda *_: (200, payload),
        ytdlp_extract=lambda *_: pytest.fail("yt-dlp should not run when FxEmbed captions succeed"),
        resolver=lambda _: ["8.8.8.8"],
        subtitle_downloader=lambda *_: "WEBVTT\n\n00:00:00.500 --> 00:00:02.000\nDirect X caption.\n",
    )
    assert res.ok and res.source == "subtitles" and res.full_text == "Direct X caption."


def test_x_article_transcript_skips_ytdlp_and_preserves_article_hint():
    payload = {
        "code": 200,
        "tweet": {
            "id": "903",
            "author": {"screen_name": "writer"},
            "article": {"title": "Essay", "content": {"blocks": [{"text": "Full article text."}]}},
        },
    }
    res = transcript.get_transcript(
        "https://x.com/writer/article/903",
        settings=SETTINGS,
        x_fetch_json=lambda *_: (200, payload),
        ytdlp_extract=unexpected,
    )
    assert not res.ok and res.error.code == "no_transcript"
    assert "X Article" in res.error.message
    assert "resolve" in (res.error.hint or "").lower()


def test_x_i_article_404_transcript_returns_not_found_without_ytdlp():
    res = transcript.get_transcript(
        "https://x.com/i/article/2138580793262010368",
        settings=SETTINGS,
        x_fetch_json=lambda *_: (404, None),
        ytdlp_extract=unexpected,
    )
    assert not res.ok and res.error.code == "not_found"
    assert res.canonical_url == "https://x.com/i/article/2138580793262010368"
    assert "article_id" in (res.error.hint or "") and "tweet_id" in (res.error.hint or "")


def test_ytdlp_unsupported_url_on_x_article_maps_to_no_transcript():
    from yt_dlp.utils import DownloadError

    def boom(url, opts):
        raise DownloadError("ERROR: Unsupported URL: https://x.com/i/article/2046967448843210752")

    res = transcript.get_transcript(
        "https://x.com/writer/status/2047002598415221208",
        settings=SETTINGS,
        ytdlp_extract=boom,
    )
    assert not res.ok and res.error.code == "no_transcript"
    assert "X Article" in res.error.message
    assert "resolve_link" in (res.error.hint or "")


def test_douyin_note_transcript_includes_note_hint():
    res = transcript.get_transcript(
        "https://www.douyin.com/note/7715989746723608165",
        settings=SETTINGS,
        ytdlp_extract=unexpected,
    )
    assert not res.ok and res.error.code == "no_transcript"
    assert "/note/" in (res.error.hint or "") and "read" in (res.error.hint or "")

