import json

import httpx
import pytest

from social_reader.adapters import bilibili
from social_reader.config import Settings

ID = "BV1xx411c7mD"
VIDEO = f"https://www.bilibili.com/video/{ID}"
SHORT = "https://b23.tv/short"
CDN = "https://s1.hdslb.com/captions.json"


def public_dns(_):
    return ["93.184.216.34"]


@pytest.mark.parametrize(("url", "expected"), [
    (f"https://m.bilibili.com/video/{ID}?p=02&share=1", f"{VIDEO}?p=2"),
    (f"https://bilibili.com/video/{ID}?p=1", VIDEO),
    ("https://www.bilibili.com/video/av123", "https://www.bilibili.com/video/av123"),
])
def test_id_page_and_normalization(url, expected):
    def extract(url, options):
        assert url == expected and options["noplaylist"] and options["skip_download"]
        assert options["http_headers"] == {"Referer": "https://www.bilibili.com/", "User-Agent": "test-reader"}
        assert "cookiesfrombrowser" not in options
        return {
            "title": "Sample", "uploader": "Reader", "uploader_id": "100", "upload_date": "20220102",
            "description": "Description", "tags": ["news"], "view_count": 42, "coin_count": 4,
            "favorite_count": 0, "share_count": 2, "like_count": 6, "comment_count": 1,
            "url": "https://media.bilivideo.com/test", "height": 480, "thumbnail": "https://i.hdslb.com/test",
        }

    result = bilibili.resolve_bilibili(url, settings=Settings(user_agent="test-reader"), ytdlp_extract=extract)
    assert result.ok and result.id == expected.split("/")[-1].split("?")[0]
    assert result.canonical_url == expected and result.author.id == "100"
    assert result.published_at == "2022-01-02T00:00:00+00:00"
    assert result.text_content == "Description" and result.tags == ["news"] and result.title == "Sample"
    assert result.public_metrics == {"views": 42, "coins": 4, "favorites": 0, "shares": 2, "likes": 6, "comments": 1}
    assert [(item.type, item.height) for item in result.media_urls] == [("video", 480), ("image", None)]
    assert result.auth_mode_used == "no_login" and "480p" in result.warnings[0]


@pytest.mark.parametrize("suffix", ["BVtest", "AV123", f"{ID}/extra", f"{ID}?p=-2", f"{ID}?p=2&p=1"])
def test_invalid_video_id_or_page(suffix):
    result = bilibili.resolve_bilibili(
        f"https://www.bilibili.com/video/{suffix}", ytdlp_extract=lambda *_: pytest.fail("invalid input reached extraction"),
    )
    assert result.error.code == "invalid_input"


def test_short_link_resolves_each_hop_before_extraction():
    requests = []

    def respond(request):
        requests.append((request.method, str(request.url)))
        if request.url.host == "b23.tv":
            return httpx.Response(302, headers={"Location": f"{VIDEO}?p=2"})
        return httpx.Response(200)

    def extract(url, options):
        assert url == f"{VIDEO}?p=2"
        return {"title": "Part two", "url": "https://v.bilivideo.cn/video", "height": 720}

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = bilibili.resolve_bilibili(SHORT, http_client=client, resolver=public_dns, ytdlp_extract=extract)
    assert result.ok and result.title == "Part two" and not result.warnings
    assert requests == [("HEAD", SHORT), ("HEAD", f"{VIDEO}?p=2")]


@pytest.mark.parametrize(("target", "private_host", "code"), [
    (VIDEO, "www.bilibili.com", "ssrf_blocked"),
    ("http://127.0.0.1/test", None, "ssrf_blocked"),
    ("https://x.com/test/status/123", None, "unsupported_domain"),
])
def test_short_link_refuses_disallowed_redirect_before_request(target, private_host, code):
    def respond(request):
        assert str(request.url) == SHORT
        return httpx.Response(302, headers={"Location": target})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = bilibili.resolve_bilibili(
            SHORT, http_client=client, ytdlp_extract=lambda *_: pytest.fail("invalid hop reached extraction"),
            resolver=lambda host: ["127.0.0.1"] if host == private_host else public_dns(host),
        )
    assert not result.ok and result.error.code == code


@pytest.mark.parametrize(("ext", "body"), [
    ("json", json.dumps({"body": [{"from": 1, "to": 2.5, "content": "A &amp; B"}]})),
    ("json3", json.dumps({"events": [{"tStartMs": 1000, "dDurationMs": 1500, "segs": [{"utf8": "A &amp; B"}]}]})),
    ("vtt", "WEBVTT\n\n00:01.000 --> 00:02.500 align:start\n<c>A &amp; B</c>\n"),
    ("srt", "1\r\n00:00:01,000 --> 00:00:02,500\r\nA &amp; B\r\n"),
])
def test_caption_formats_and_cdn_referer(ext, body):
    def extract(url, options):
        assert options["http_headers"]["Referer"] == "https://www.bilibili.com/"
        return {"subtitles": {"en": [{"ext": ext, "url": CDN}]}}

    def respond(request):
        assert str(request.url) == CDN
        assert request.headers["Referer"] == "https://www.bilibili.com/"
        return httpx.Response(200, content=body)

    with httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True) as client:
        result = bilibili.fetch_bilibili_subtitles(
            ID, http_client=client, resolver=public_dns, ytdlp_extract=extract,
        )
    assert result.ok and result.canonical_url == VIDEO and result.language == "en"
    assert result.full_text == "A & B"
    assert result.segments[0].model_dump() == {"start_sec": 1, "end_sec": 2.5, "text": "A & B"}


@pytest.mark.parametrize(("track_url", "addresses", "code"), [
    ("https://hdslb.com.evil.example/sub", ["93.184.216.34"], "unsupported_domain"),
    (CDN, ["93.184.216.34", "192.168.1.2"], "ssrf_blocked"),
])
def test_caption_url_guard_runs_before_custom_downloader(track_url, addresses, code):
    result = bilibili.fetch_bilibili_subtitles(
        VIDEO, resolver=lambda _: addresses, subtitle_downloader=lambda *_: pytest.fail("unsafe caption was fetched"),
        ytdlp_extract=lambda *_: {"automatic_captions": {"zh": [{"ext": "json", "url": track_url}]}},
    )
    assert not result.ok and result.error.code == code


def test_caption_redirect_cannot_leave_allowlist():
    def respond(request):
        assert str(request.url) == CDN
        return httpx.Response(302, headers={"Location": "http://127.0.0.1/sub"})

    with httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True) as client:
        result = bilibili.fetch_bilibili_subtitles(
            VIDEO, http_client=client, resolver=public_dns,
            ytdlp_extract=lambda *_: {"subtitles": {"en": [{"ext": "json", "url": CDN}]}},
        )
    assert not result.ok and result.error.code == "ssrf_blocked"


def test_caption_response_is_capped_at_four_megabytes():
    class Stream(httpx.SyncByteStream):
        def __iter__(self):
            chunk = b" " * (64 * 1024)
            for _ in range(65):
                yield chunk

    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=Stream()))) as client:
        result = bilibili.fetch_bilibili_subtitles(
            VIDEO, http_client=client, resolver=public_dns,
            ytdlp_extract=lambda *_: {"subtitles": {"en": [{"ext": "json", "url": CDN}]}},
        )
    assert not result.ok and result.error.code == "no_transcript" and result.warnings


def test_bilibili_extractor_returns_track_urls_without_downloading_the_bodies(monkeypatch):
    def download(url, video_id, **kwargs):
        assert url == "https://api.bilibili.com/x/player/wbi/v2"
        assert video_id == ID and kwargs["query"] == {"bvid": ID, "cid": 2}
        return {"data": {"subtitle": {"subtitles": [{"lan": "en", "subtitle_url": "//s1.hdslb.com/captions.json"}]}}}

    extractor = bilibili.BiliBiliIE()
    monkeypatch.setattr(extractor, "_download_json", download)
    assert extractor._get_subtitles(ID, 2) == {"en": [{"ext": "json", "url": CDN}]}


def test_subtitle_extraction_keeps_ytdlp_from_following_recursive_results(monkeypatch):
    def extract(ydl, url, *, download, ie_key, process):
        assert url == VIDEO and download is False and process is False
        assert isinstance(ydl.get_info_extractor(ie_key), bilibili.BiliBiliIE)
        return {"_type": "url", "url": "https://www.bilibili.com/bangumi/play/ep1"}

    monkeypatch.setattr(bilibili.YoutubeDL, "extract_info", extract)
    result = bilibili.fetch_bilibili_subtitles(VIDEO)
    assert not result.ok and result.error.code == "no_transcript"


def test_ytdlp_options_suppress_stdio_output_and_subtitle_login_error_is_clear():
    from social_reader.adapters._ytdlp import PRIVATE_LOGGER, access_error, options
    from social_reader.config import Settings

    opts = options(Settings(), "bilibili")
    assert opts["noprogress"] is True and opts["logger"] is PRIVATE_LOGGER
    err = access_error(Exception("Bilibili requires login for these subtitles."), "bilibili")
    assert err.code == "auth_required" and "subtitles" in err.message
