import httpx
import pytest
from youtube_transcript_api import FetchedTranscript, FetchedTranscriptSnippet, IpBlocked
from yt_dlp.utils import DownloadError

from social_reader.adapters import youtube
from social_reader.config import Settings

ID = "Ab1_CD2-ef3"
CANONICAL = f"https://www.youtube.com/watch?v={ID}"


@pytest.mark.parametrize("url", [
    f"https://youtube.com/watch?v={ID}&t=123",
    CANONICAL,
    f"https://m.youtube.com/watch?v={ID}",
    f"https://music.youtube.com/watch?v={ID}",
    f"https://youtu.be/{ID}?si=test",
    f"https://www.youtube.com/shorts/{ID}",
    f"https://www.youtube.com/live/{ID}",
    f"https://www.youtube.com/embed/{ID}/",
])
def test_video_url_forms(url):
    assert youtube.youtube_video_id(url) == ID


@pytest.mark.parametrize("url", [
    "https://youtube.com/watch?v=short",
    f"https://youtu.be/{ID}/extra",
    f"https://www.youtube.com/watch?v={ID}&v=other",
    f"https://youtube.com/shorts/{ID}!x",
    f"https://youtube.com.evil.example/watch?v={ID}",
])
def test_invalid_video_urls_are_rejected_before_extraction(url):
    result = youtube.resolve_youtube(url, ytdlp_extract=lambda *_: pytest.fail("invalid URL reached extractor"))
    assert not result.ok and result.error.code in {"invalid_input", "unsupported_domain"}


@pytest.mark.parametrize("date_field", [{"timestamp": 1700000000}, {"upload_date": "20231114"}])
def test_resolve_metadata(date_field):
    def extract(url, options):
        assert url == CANONICAL
        assert options["skip_download"] and options["quiet"] and options["no_warnings"] and options["noplaylist"]
        assert options["socket_timeout"] == 7
        assert options["nocheckcertificate"] is False
        assert "cookiesfrombrowser" not in options
        return {
            "title": "Sample", "description": "A description", "channel": "A channel", "uploader_id": "@sample",
            "channel_id": "UCtest", "channel_url": "https://youtube.com/@sample", "tags": ["news"],
            "view_count": 12, "like_count": 3, "comment_count": 0, "duration": 5,
            "formats": [
                {"url": "https://media.example/video", "width": 1280, "height": 720},
                {"url": "https://media.example/audio", "vcodec": "none"},
            ],
            "thumbnails": [{"url": "https://img.example/image", "width": 400, "height": 300}],
            **date_field,
        }

    result = youtube.resolve_youtube(f"https://youtu.be/{ID}", settings=Settings(timeout_sec=7), ytdlp_extract=extract)
    assert result.ok and result.id == ID and result.canonical_url == CANONICAL
    assert result.published_at == ("2023-11-14T22:13:20+00:00" if "timestamp" in date_field else "2023-11-14T00:00:00+00:00")
    assert result.title == "Sample" and result.text_content == "A description" and result.tags == ["news"]
    assert result.author.model_dump() == {
        "name": "A channel", "handle": "@sample", "id": "UCtest", "url": "https://youtube.com/@sample",
    }
    assert result.public_metrics == {"views": 12, "likes": 3, "comments": 0}
    assert [(item.type, item.height, item.duration_sec) for item in result.media_urls] == [
        ("video", 720, 5), ("audio", None, 5), ("image", 300, None),
    ]
    assert result.auth_mode_used == "no_login"


def test_resolve_compacts_many_formats_and_thumbnails():
    def extract(*_):
        return {
            "title": "Many formats", "duration": 180,
            "formats": [
                {"url": "https://media.example/sb.mhtml", "ext": "mhtml", "vcodec": "none", "acodec": "none"},
                *[{"url": f"https://media.example/v{h}", "width": h * 16 // 9, "height": h} for h in (360, 720, 1080)],
                *[{"url": f"https://media.example/a{b}", "vcodec": "none", "abr": b} for b in (64, 128, 160)],
            ],
            "thumbnails": [{"url": f"https://img.example/t{w}", "width": w, "height": w * 9 // 16} for w in (160, 320, 1280)],
        }

    result = youtube.resolve_youtube(CANONICAL, ytdlp_extract=extract)
    assert result.ok
    assert [(m.type, m.url, m.height) for m in result.media_urls] == [
        ("video", "https://media.example/v1080", 1080),
        ("audio", "https://media.example/a160", None),
        ("image", "https://img.example/t1280", 720),
    ]


@pytest.mark.parametrize(("message", "code"), [
    ("Video unavailable. This video has been removed.", "not_found"),
    ("Sign in to confirm you’re not a bot.", "auth_required"),
    ("HTTP Error 429: Too Many Requests", "rate_limited"),
    ("connection reset", "upstream_error"),
])
def test_extract_error_mapping(message, code):
    def extract(*_):
        raise DownloadError(message)

    result = youtube.resolve_youtube(CANONICAL, ytdlp_extract=extract)
    assert not result.ok and result.error.code == code and result.canonical_url == CANONICAL
    if code == "auth_required":
        assert "datacenter" in result.error.hint


@pytest.mark.parametrize(("languages", "selected"), [(["ja"], "ja"), (["de"], "fr")])
def test_fast_path_lists_tracks_and_uses_any_available_language(monkeypatch, languages, selected):
    class Track:
        def __init__(self, language):
            self.language_code = language

        def fetch(self):
            return FetchedTranscript([FetchedTranscriptSnippet("A caption", 1.0, 2.0)], ID, "Test", self.language_code, False)

    class API:
        def __init__(self, *, http_client):
            assert http_client is not None

        def list(self, video_id):
            assert video_id == ID
            return [Track("fr"), Track("ja")]

    monkeypatch.setattr(youtube, "YouTubeTranscriptApi", API)
    result = youtube.fetch_youtube_subtitles(
        ID, languages=languages, ytdlp_extract=lambda *_: pytest.fail("fast path should win"),
    )
    assert result.ok and result.source == "subtitles" and result.language == selected
    assert result.full_text == "A caption"
    assert result.segments[0].model_dump() == {"start_sec": 1, "end_sec": 3, "text": "A caption"}


def test_blocked_fast_path_falls_back_to_ytdlp_and_keeps_warning():
    def blocked(video_id, languages):
        assert languages == ["ja"]
        raise IpBlocked(video_id)

    def extract(url, options):
        assert url == CANONICAL and options["writesubtitles"] and options["writeautomaticsub"]
        return {"automatic_captions": {"ja": [
            {"ext": "json3", "url": "https://www.youtube.com/api/timedtext?test=1"},
        ]}}

    def respond(request):
        assert request.url.path == "/api/timedtext"
        return httpx.Response(200, json={"events": [
            {"tStartMs": 250, "dDurationMs": 1750, "segs": [{"utf8": "Caption"}, {"utf8": " text."}]},
            {"tStartMs": 2000, "segs": [{"utf8": "\n"}]},
        ]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = youtube.fetch_youtube_subtitles(
            ID, languages=["ja"], transcript_fetcher=blocked, ytdlp_extract=extract,
            http_client=client, resolver=lambda _: ["93.184.216.34"],
        )
    assert result.ok and result.language == "ja" and result.full_text == "Caption text."
    assert [(segment.start_sec, segment.end_sec) for segment in result.segments] == [(0.25, 2)]
    assert "datacenter IPs" in result.warnings[0] and "Residential" in result.warnings[0]
