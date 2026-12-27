import json
from io import BytesIO
from urllib.error import HTTPError

import pytest

from social_reader.adapters import x
from social_reader.adapters.x import resolve_x
from social_reader.config import Settings

SETTINGS = Settings()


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
        assert timeout == 15.0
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
        "type": "video", "url": video["url"], "cover_url": video["thumbnail_url"],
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


def test_network_error_maps_to_upstream_error():
    def fetch(url, timeout):
        raise TimeoutError

    result = resolve_x("https://x.com/reader/status/123", settings=SETTINGS, fetch_json=fetch)
    assert not result.ok and result.error.code == "upstream_error"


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
