import json
from io import BytesIO
from urllib.error import HTTPError

import pytest

from social_reader.adapters import x
from social_reader.adapters.x import resolve_x
from social_reader.config import Settings

SETTINGS = Settings(media_cache_ttl_sec=0)  # Each test supplies a different urllib opener.


@pytest.fixture
def tweet():
    return {
        "id": "123",
        "text": "A public post about #MCP and #开源",
        "author": {"id": "9", "name": "Social Reader", "screen_name": "reader"},
        "created_timestamp": 1700000000,
        "likes": 7,
        "retweets": 2,
        "replies": 0,
        "views": 42,
        "bookmarks": 1,
    }


@pytest.mark.parametrize("url", [
    "https://mobile.twitter.com/reader/statuses/123",
    "https://x.com/reader/status/123/photo/1",
    "https://twitter.com/reader/status/123/video/1",
])
def test_standard_tweet(tweet, url):
    def fetch(url, timeout):
        assert url == "https://api.fxtwitter.com/reader/status/123"
        assert timeout == 30.0
        return 200, {"code": 200, "tweet": tweet}

    result = resolve_x(url, settings=SETTINGS, fetch_json=fetch)
    assert result.ok
    assert result.canonical_url == "https://x.com/reader/status/123"
    assert result.id == "123"
    assert result.author.model_dump() == {
        "id": "9", "name": "Social Reader", "handle": "reader", "url": "https://x.com/reader",
    }
    assert result.published_at == "2023-11-14T22:13:20+00:00"
    assert result.tags == ["MCP", "开源"]
    assert result.public_metrics == {"likes": 7, "retweets": 2, "replies": 0, "views": 42, "bookmarks": 1}


@pytest.mark.parametrize("path", ["/i/status/123", "/i/web/status/123", "/i/web/status/123/"])
def test_handle_free_urls(path, tweet):
    def fetch(url, timeout):
        assert url == "https://api.fxtwitter.com/status/123"
        return 200, {"tweet": tweet}

    assert resolve_x(f"https://fixupx.com{path}", settings=SETTINGS, fetch_json=fetch).ok


@pytest.mark.parametrize("path", [
    "/bad%2Fhandle/status/123", "/reader/status/１２３", "/reader/status/123/extra",
    "/reader/status/123/photo/a", "/reader/status/123/video/１", "/reader/status/123/video/1/extra",
])
def test_path_injection_is_rejected(path):
    def fetch(url, timeout):
        pytest.fail("Invalid post path prompted an upstream request")

    result = resolve_x(f"https://x.com{path}", settings=SETTINGS, fetch_json=fetch)
    assert not result.ok and result.error.code == "invalid_input"


def test_photo_video_and_gif(tweet):
    photo = {"url": "https://pbs.twimg.com/photo", "width": 800, "height": 600}
    video = {
        "url": "https://video.twimg.com/post.mp4",
        "thumbnail_url": "https://pbs.twimg.com/cover",
        "width": 1280,
        "height": 720,
        "duration": 25.133,
    }
    gif = {"url": "https://video.twimg.com/gif.mp4", "type": "gif", "duration_ms": 2000}
    tweet["media"] = {"photos": [photo], "videos": [video, gif], "all": [photo, video, gif]}
    result = resolve_x(
        "https://twitter.com/reader/status/123", settings=SETTINGS,
        fetch_json=lambda url, timeout: (200, {"tweet": tweet}),
    )
    assert [item.type for item in result.media_urls] == ["image", "video", "video"]
    assert result.media_urls[0].width == 800
    assert result.media_urls[1].model_dump() == {
        "type": "video", "url": video["url"], "cover_url": video["thumbnail_url"], "alt_text": None,
        "width": 1280, "height": 720, "duration_sec": 25.133,
    }
    assert result.media_urls[2].duration_sec == 2.0


def test_article_and_quoted_post(tweet):
    tweet.pop("created_timestamp")
    tweet["created_at"] = "Tue Nov 14 22:13:20 +0000 2023"
    tweet["article"] = {
        "title": "An example article",
        "preview_text": "Article preview",
        "content": {"blocks": [{"text": "First paragraph."}, {"text": "Second paragraph."}]},
    }
    tweet["quote"] = {"text": "A quoted post.", "author": {"screen_name": "someone"}}
    result = resolve_x(
        "https://vxtwitter.com/reader/status/123", settings=SETTINGS,
        fetch_json=lambda url, timeout: (200, {"tweet": tweet}),
    )
    assert result.title == "An example article"
    assert result.published_at == "2023-11-14T22:13:20+00:00"
    assert "First paragraph.\n\nSecond paragraph." in result.text_content
    assert "Quoted post by @someone:\nA quoted post." in result.text_content


def test_thread_content_is_appended_without_repeating_root_post(tweet):
    def fetch(url, timeout):
        if url == "https://api.fxtwitter.com/2/status/123":
            return 200, {"data": {"thread": [tweet, {"id": "124", "text": "Part two"}], "replies": [
                {"id": "125", "text": "A reply.", "author": {"screen_name": "other"}},
            ]}}
        return 200, {"tweet": tweet}

    result = resolve_x("https://x.com/reader/status/123", include_thread=True, settings=SETTINGS, fetch_json=fetch)
    assert result.ok and not result.warnings
    assert result.text_content.count(tweet["text"]) == 1
    assert "Part two" in result.text_content and "@other: A reply." in result.text_content


@pytest.mark.parametrize("status", [200, 404, 503])
def test_v2_graceful_fallback(status, tweet):
    def fetch(url, timeout):
        return (status, None) if "/2/status/" in url else (200, {"tweet": tweet})

    result = resolve_x("https://x.com/reader/status/123", include_thread=True, settings=SETTINGS, fetch_json=fetch)
    assert result.ok
    assert result.text_content == tweet["text"]
    assert "v2" in result.warnings[0]


@pytest.mark.parametrize(
    ("status", "payload", "code"),
    [
        (404, None, "not_found"), (401, None, "auth_required"), (403, None, "auth_required"),
        (429, None, "rate_limited"), (503, None, "upstream_error"), (200, {"code": 404}, "not_found"),
    ],
)
def test_error_mapping(status, payload, code):
    result = resolve_x(
        "https://x.com/reader/status/123", settings=SETTINGS, fetch_json=lambda url, timeout: (status, payload)
    )
    assert not result.ok and result.error.code == code
    assert result.id == "123"


def test_network_timeout_maps_to_timeout(monkeypatch):
    monkeypatch.setattr("social_reader.url_guard.sleep", lambda _: None)

    def fetch(url, timeout):
        raise TimeoutError

    result = resolve_x("https://x.com/reader/status/123", settings=SETTINGS, fetch_json=fetch)
    assert not result.ok and result.error.code == "timeout"


def test_stdlib_request_sets_user_agent_and_disables_redirects(monkeypatch, tweet):
    class Response(BytesIO):
        status = 200

    class Opener:
        def open(self, request, timeout):
            assert timeout == SETTINGS.timeout_sec
            assert request.get_header("User-agent") == SETTINGS.user_agent
            assert request.full_url == "https://api.fxtwitter.com/reader/status/123"
            return Response(json.dumps({"tweet": tweet}).encode())

    def build_opener(proxy_handler, redirect_handler):
        assert proxy_handler.proxies == {}
        assert redirect_handler.redirect_request(None, None, 302, "", {}, "http://127.0.0.1") is None
        return Opener()

    monkeypatch.setattr(x, "build_opener", build_opener)
    assert resolve_x("https://x.com/reader/status/123", settings=SETTINGS).ok


def test_http_error_response_closes(monkeypatch):
    body = BytesIO()

    class Opener:
        def open(self, request, timeout):
            raise HTTPError(request.full_url, 429, "Rate limited", {}, body)

    monkeypatch.setattr(x, "build_opener", lambda *args: Opener())
    result = resolve_x("https://x.com/reader/status/123", settings=SETTINGS)
    assert result.error.code == "rate_limited"
    assert body.closed


def test_note_tweet_markdown_article_cover_inline_and_quote_media():
    payload = {
        "code": 200,
        "tweet": {
            "id": "555",
            "text": "Short preview...",
            "raw_text": {"text": "Full Note Tweet body that is much longer than the short preview."},
            "author": {"name": "Writer", "screen_name": "writer"},
            "media": {
                "photos": [{"url": "https://pbs.twimg.com/media/p1.jpg", "width": 800, "height": 600, "altText": "Diagram"}]
            },
            "article": {
                "title": "Deep Dive",
                "cover_media": {
                    "media_info": {"original_img_url": "https://pbs.twimg.com/media/cover.jpg", "original_img_width": 1200, "original_img_height": 630}
                },
                "media_entities": [
                    {"media_info": {"original_img_url": "https://pbs.twimg.com/media/inline.png", "original_img_width": 640, "original_img_height": 480}}
                ],
                "content": {
                    "blocks": [
                        {"type": "header-one", "text": "Intro"},
                        {"type": "unordered-list-item", "text": "Point A"},
                        {"type": "blockquote", "text": "Quote line"},
                        {"type": "code-block", "text": "print(1)"},
                    ]
                },
            },
            "quote": {
                "text": "Quoted chart",
                "author": {"screen_name": "other"},
                "media": {"photos": [{"url": "https://pbs.twimg.com/media/q1.jpg", "width": 500, "height": 500}]},
            },
        },
    }
    result = resolve_x("https://x.com/writer/status/555", settings=SETTINGS, fetch_json=lambda *_: (200, payload))
    assert result.ok and result.title == "Deep Dive"
    assert "Full Note Tweet body" in result.text_content
    assert "# Intro" in result.text_content and "- Point A" in result.text_content
    assert "> Quote line" in result.text_content and "```\nprint(1)\n```" in result.text_content
    urls = [m.url for m in result.media_urls]
    assert urls == [
        "https://pbs.twimg.com/media/p1.jpg",
        "https://pbs.twimg.com/media/cover.jpg",
        "https://pbs.twimg.com/media/inline.png",
        "https://pbs.twimg.com/media/q1.jpg",
    ]
    assert result.media_urls[0].alt_text == "Diagram"


def test_v2_thread_endpoint_and_thread_media(tweet):
    seen = []

    def fetch(url, timeout):
        seen.append(url)
        if "/2/thread/" in url:
            return 200, {
                "code": 200,
                "thread": [
                    {"id": "123", "text": "Root"},
                    {
                        "id": "124",
                        "text": "Part 2",
                        "author": {"screen_name": "reader"},
                        "media": {"photos": [{"url": "https://pbs.twimg.com/media/t2.jpg", "width": 400, "height": 300}]},
                    },
                ],
            }
        return 200, {"tweet": tweet}

    result = resolve_x("https://x.com/reader/status/123", include_thread=True, settings=SETTINGS, fetch_json=fetch)
    assert result.ok and any("/2/thread/123" in u for u in seen)
    assert "@reader: Part 2" in result.text_content
    assert any(m.url == "https://pbs.twimg.com/media/t2.jpg" for m in result.media_urls)


def test_fxembed_video_captions_fast_path():
    payload = {
        "code": 200,
        "tweet": {
            "id": "777",
            "media": {
                "videos": [{
                    "url": "https://video.twimg.com/v.mp4",
                    "captions": [{"language": "en", "format": "vtt", "auto_generated": False, "url": "https://video.twimg.com/sub.vtt"}],
                }]
            },
        },
    }
    vtt = "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nHello from X video.\n"
    res = x.fetch_x_subtitles(
        "https://x.com/i/status/777",
        settings=SETTINGS,
        fetch_json=lambda *_: (200, payload),
        resolver=lambda _: ["8.8.8.8"],
        subtitle_downloader=lambda url, timeout: vtt,
    )
    assert res is not None and res.ok and res.source == "subtitles" and res.language == "en"
    assert res.full_text == "Hello from X video."


def test_truncated_http_body_below_content_length_retries_and_succeeds(monkeypatch, tweet):
    monkeypatch.setattr("social_reader.url_guard.sleep", lambda _: None)
    full = json.dumps({"code": 200, "tweet": tweet}).encode()
    calls = 0

    class HeaderResponse(BytesIO):
        status = 200

        def __init__(self, data: bytes, headers: dict[str, str]):
            super().__init__(data)
            self.headers = headers

    class Opener:
        def open(self, request, timeout):
            nonlocal calls
            calls += 1
            assert request.get_header("Accept-encoding") == "gzip"
            if calls < 3:
                return HeaderResponse(full[:20], {"Content-Length": str(len(full))})
            return HeaderResponse(full, {"Content-Length": str(len(full))})

    monkeypatch.setattr(x, "build_opener", lambda *args: Opener())
    result = resolve_x("https://x.com/reader/status/123", settings=SETTINGS)
    assert result.ok and result.id == "123"
    assert calls == 3


def test_truncated_chunked_json_retries_and_fails_cleanly_after_three_attempts(monkeypatch, tweet):
    monkeypatch.setattr("social_reader.url_guard.sleep", lambda _: None)
    full = json.dumps({"code": 200, "tweet": tweet}).encode()
    truncated = full[:25]

    class Response(BytesIO):
        status = 200
        headers = {}

    # Succeeds on 3rd attempt
    calls = 0

    class RecoveringOpener:
        def open(self, request, timeout):
            nonlocal calls
            calls += 1
            return Response(truncated if calls < 3 else full)

    monkeypatch.setattr(x, "build_opener", lambda *args: RecoveringOpener())
    assert resolve_x("https://x.com/reader/status/123", settings=SETTINGS).ok
    assert calls == 3

    # Fails cleanly after 3 truncated attempts
    fail_calls = 0

    class AlwaysTruncatedOpener:
        def open(self, request, timeout):
            nonlocal fail_calls
            fail_calls += 1
            return Response(truncated)

    monkeypatch.setattr(x, "build_opener", lambda *args: AlwaysTruncatedOpener())
    failed = resolve_x("https://x.com/reader/status/123", settings=SETTINGS)
    assert not failed.ok and failed.error.code == "upstream_error"
    assert "truncated" in failed.error.message.lower()
    assert fail_calls == 3


def test_gzip_deflate_truncated_gzip_and_gzip_bomb(monkeypatch, tweet):
    import gzip
    import zlib

    monkeypatch.setattr("social_reader.url_guard.sleep", lambda _: None)
    raw_json = json.dumps({"code": 200, "tweet": tweet}).encode()
    gz_body = gzip.compress(raw_json)
    deflate_body = zlib.compress(raw_json)

    class HeaderResponse(BytesIO):
        status = 200

        def __init__(self, data: bytes, headers: dict[str, str]):
            super().__init__(data)
            self.headers = headers

    # Normal gzip + retry after truncated gzip
    calls = 0

    class FlakyGzipOpener:
        def open(self, request, timeout):
            nonlocal calls
            calls += 1
            data = gz_body[:-12] if calls == 1 else gz_body
            return HeaderResponse(data, {"Content-Encoding": "gzip"})

    monkeypatch.setattr(x, "build_opener", lambda *args: FlakyGzipOpener())
    res = resolve_x("https://x.com/reader/status/123", settings=SETTINGS)
    assert res.ok and calls == 2

    # Deflate
    class DeflateOpener:
        def open(self, request, timeout):
            return HeaderResponse(deflate_body, {"Content-Encoding": "deflate"})

    monkeypatch.setattr(x, "build_opener", lambda *args: DeflateOpener())
    assert resolve_x("https://x.com/reader/status/123", settings=SETTINGS).ok

    # Oversized gzip bomb (> 4 MiB decompressed) safely rejected without OOM
    bomb = gzip.compress(b"a" * (x.MAX_JSON_BYTES + 4096))
    assert len(bomb) < 64 * 1024

    class BombOpener:
        def open(self, request, timeout):
            return HeaderResponse(bomb, {"Content-Encoding": "gzip"})

    monkeypatch.setattr(x, "build_opener", lambda *args: BombOpener())
    bombed = resolve_x("https://x.com/reader/status/123", settings=SETTINGS)
    assert not bombed.ok and bombed.error.code == "upstream_error"


def test_x_article_urls_and_i_article_404_hint(tweet):
    seen = []

    def fetch_ok(url, timeout):
        seen.append(url)
        return 200, {"code": 200, "tweet": tweet}

    res = resolve_x("https://x.com/reader/article/123", settings=SETTINGS, fetch_json=fetch_ok)
    assert res.ok and res.id == "123"
    assert res.canonical_url == "https://x.com/reader/status/123"
    assert seen[-1] == "https://api.fxtwitter.com/reader/status/123"

    # /i/article/<tweet_id> succeeds when ID is a tweet_id
    res_i = resolve_x("https://x.com/i/article/123", settings=SETTINGS, fetch_json=fetch_ok)
    assert res_i.ok and res_i.canonical_url == "https://x.com/reader/status/123"
    assert seen[-1] == "https://api.fxtwitter.com/status/123"

    # /i/article/<article_id> returning 404 keeps /i/article/<id> and explains article_id vs tweet_id
    res_404 = resolve_x("https://x.com/i/article/2138580793262010368", settings=SETTINGS, fetch_json=lambda *_: (404, None))
    assert not res_404.ok and res_404.error.code == "not_found"
    assert res_404.canonical_url == "https://x.com/i/article/2138580793262010368"
    assert "article_id" in res_404.error.hint and "tweet_id" in res_404.error.hint


@pytest.mark.parametrize("path", [
    "/bad%2Fhandle/article/123",
    "/reader/article/１２３",
    "/reader/article/123/extra",
    "/reader/article/123/photo/1",
    "/i/web/article/123",
])
def test_invalid_article_paths_rejected(path):
    result = resolve_x(f"https://x.com{path}", settings=SETTINGS, fetch_json=lambda *_: pytest.fail("Should not fetch"))
    assert not result.ok and result.error.code == "invalid_input"


def test_x_article_entity_map_stub_suppression_apivideo_and_card_media_status():
    article_payload = {
        "code": 200,
        "tweet": {
            "id": "901",
            "text": "",
            "raw_text": {"text": "https://t.co/abc123XYZ"},
            "author": {"name": "Author", "screen_name": "author"},
            "card": {"name": "summary_large_image"},
            "article": {
                "title": "Code & Embeds",
                "content": {
                    "blocks": [
                        {"type": "unstyled", "text": "Intro paragraph."},
                        {"type": "atomic", "text": " ", "entityRanges": [{"key": 0, "length": 1, "offset": 0}]},
                        {"type": "atomic", "text": " ", "entityRanges": [{"key": 1, "length": 1, "offset": 0}]},
                    ],
                    "entityMap": [
                        {"key": "0", "value": {"type": "MARKDOWN", "data": {"markdown": "```python\nprint('hello')\n```"}}},
                        {"key": "1", "value": {"type": "TWEET", "data": {"tweetId": "777888999"}}},
                    ],
                },
            },
        },
    }
    res = resolve_x("https://x.com/author/article/901", settings=SETTINGS, fetch_json=lambda *_: (200, article_payload))
    assert res.ok and res.media_status == "confirmed_non_av"
    assert "https://t.co/abc123XYZ" not in res.text_content
    assert "Intro paragraph." in res.text_content
    assert "```python\nprint('hello')\n```" in res.text_content
    assert "https://x.com/i/status/777888999" in res.text_content

    # Player card on an article still stays unknown
    player_payload = json.loads(json.dumps(article_payload))
    player_payload["tweet"]["card"] = {"name": "player"}
    res_player = resolve_x("https://x.com/author/status/901", settings=SETTINGS, fetch_json=lambda *_: (200, player_payload))
    assert res_player.media_status == "unknown"

    # ApiVideo inside article.media_entities is detected as video BEFORE image url
    video_payload = json.loads(json.dumps(article_payload))
    video_payload["tweet"]["article"]["media_entities"] = [
        {
            "media_info": {
                "__typename": "ApiVideo",
                "url": "https://t.co/video_stub",
                "media_url_https": "https://pbs.twimg.com/thumb.jpg",
                "original_info": {"width": 1920, "height": 1080},
                "video_info": {
                    "duration_millis": 12500,
                    "variants": [
                        {"content_type": "application/x-mpegURL", "url": "https://video.twimg.com/a.m3u8"},
                        {"bitrate": 832000, "content_type": "video/mp4", "url": "https://video.twimg.com/low.mp4"},
                        {"bitrate": 2176000, "content_type": "video/mp4", "url": "https://video.twimg.com/high.mp4"},
                    ],
                },
            }
        }
    ]
    res_vid = resolve_x("https://x.com/author/status/901", settings=SETTINGS, fetch_json=lambda *_: (200, video_payload))
    assert res_vid.ok and res_vid.media_status == "confirmed_av"
    assert len(res_vid.media_urls) == 1
    vid = res_vid.media_urls[0]
    assert vid.type == "video" and vid.url == "https://video.twimg.com/high.mp4"
    assert vid.cover_url == "https://pbs.twimg.com/thumb.jpg"
    assert (vid.width, vid.height, vid.duration_sec) == (1920, 1080, 12.5)


def test_fetch_x_subtitles_article_no_transcript_and_incomplete_read(monkeypatch):
    import http.client

    monkeypatch.setattr("social_reader.url_guard.sleep", lambda _: None)
    article_payload = {
        "code": 200,
        "tweet": {
            "id": "902",
            "author": {"screen_name": "writer"},
            "article": {"title": "Essay", "content": {"blocks": [{"text": "Body."}]}},
        },
    }
    res = x.fetch_x_subtitles(
        "https://x.com/writer/article/902",
        settings=SETTINGS,
        fetch_json=lambda *_: (200, article_payload),
    )
    assert res is not None and not res.ok and res.error.code == "no_transcript"
    assert "X Article" in res.error.message and "resolve" in (res.error.hint or "").lower()

    # IncompleteRead does not escape uncaught from fetch_x_subtitles
    res_err = x.fetch_x_subtitles(
        "https://x.com/writer/status/902",
        settings=SETTINGS,
        fetch_json=lambda *_: (_ for _ in ()).throw(http.client.IncompleteRead(b"partial", 500)),
    )
    assert res_err is not None and not res_err.ok and res_err.error.code == "upstream_error"
    assert "truncated" in res_err.error.message.lower()

