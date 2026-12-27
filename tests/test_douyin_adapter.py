import json

import httpx
import pytest

from social_reader.adapters.douyin import resolve_douyin
from social_reader.config import Settings

POST_ID = "123456789"
VIDEO = f"https://www.douyin.com/video/{POST_ID}"
NOTE = f"https://www.douyin.com/note/{POST_ID}"
API = Settings(douyin_api_base_url="http://127.0.0.1:8000/")
MOBILE = Settings()


def public_dns(host):
    assert host in {"v.douyin.com", "www.iesdouyin.com", "www.douyin.com"}
    return ["93.184.216.34"]


@pytest.fixture
def video_post():
    return {
        "aweme_id": POST_ID,
        "desc": "看看这个短片 #电影",
        "create_time": 1700000000,
        "author": {"nickname": "作者", "unique_id": "reader", "uid": "9", "sec_uid": "user_9"},
        "text_extra": [{"hashtag_name": "作者分享"}, {"hashtag_name": "电影"}],
        "statistics": {"digg_count": 7, "comment_count": 2, "share_count": 0, "collect_count": 4, "play_count": 42},
        "video": {
            "play_addr": {"url_list": ["https://media.example/video.mp4"]},
            "cover": {"url_list": ["https://media.example/cover.jpg"]},
            "width": 720,
            "height": 1280,
            "duration": 2500,
        },
    }


@pytest.mark.parametrize("key", [None, "aweme_detail", "raw"])
def test_v52_video_endpoint_normalizes_data(key, video_post):
    def respond(request):
        assert request.method == "GET"
        assert request.url.path == "/api/v1/douyin/video"
        assert set(request.url.params) == {"aweme_id", "include_raw", "wait"}
        assert request.url.params["aweme_id"] == POST_ID
        return httpx.Response(200, json={"success": True, "data": {key: video_post} if key else video_post})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = resolve_douyin(VIDEO, settings=API, http_client=client)
    assert result.ok and result.id == POST_ID and result.text_content == video_post["desc"]


def test_v52_pending_task_is_polled(video_post):
    paths = []

    def respond(request):
        paths.append(request.url.path)
        if request.url.path == "/api/v1/douyin/video":
            return httpx.Response(202, json={"task_id": "test_123", "state": "queued"})
        return httpx.Response(200, json={"data": {"state": "done", "data": {"raw": video_post}}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = resolve_douyin(VIDEO, settings=API, http_client=client)
    assert result.ok and result.text_content == video_post["desc"]
    assert paths == ["/api/v1/douyin/video", "/api/v1/tasks/test_123"]


def test_v52_method_not_allowed_falls_back_once(video_post):
    paths = []

    def respond(request):
        paths.append(request.url.path)
        if request.url.path == "/api/v1/douyin/video":
            return httpx.Response(405)
        assert dict(request.url.params) == {"url": VIDEO, "minimal": "false"}
        return httpx.Response(200, json={"code": 200, "data": video_post})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert resolve_douyin(VIDEO, settings=API, http_client=client).ok
    assert paths == ["/api/v1/douyin/video", "/api/hybrid/video_data"]


def test_short_link_resolves_before_using_local_api(video_post):
    requests = []

    def respond(request):
        requests.append((request.method, request.url.host, request.url.path))
        if request.url.host == "v.douyin.com":
            return httpx.Response(302, headers={"Location": f"https://www.iesdouyin.com/share/video/{POST_ID}/"})
        if request.url.host == "www.iesdouyin.com":
            return httpx.Response(200)
        if request.url.path == "/api/v1/douyin/video":
            assert request.url.params["aweme_id"] == POST_ID
            assert request.url.params["include_raw"] == "true"
            return httpx.Response(404)
        assert dict(request.url.params) == {"url": VIDEO, "minimal": "false"}
        return httpx.Response(200, json={"code": 200, "data": video_post})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = resolve_douyin(
            "2.57 打开抖音 https://v.douyin.com/abc/，看看这个短片！",
            settings=API, http_client=client, resolver=public_dns,
        )
    assert requests == [
        ("HEAD", "v.douyin.com", "/abc/"),
        ("HEAD", "www.iesdouyin.com", f"/share/video/{POST_ID}/"),
        ("GET", "127.0.0.1", "/api/v1/douyin/video"),
        ("GET", "127.0.0.1", "/api/hybrid/video_data"),
    ]
    assert result.ok
    assert result.id == POST_ID and result.canonical_url == VIDEO
    assert result.author.handle == "reader"
    assert result.author.url == "https://www.douyin.com/user/user_9"
    assert result.published_at == "2023-11-14T22:13:20+00:00"
    assert result.title == result.text_content == video_post["desc"]
    assert result.tags == ["作者分享", "电影"]
    assert result.public_metrics == {"likes": 7, "comments": 2, "shares": 0, "collects": 4, "plays": 42}
    assert result.media_urls[0].model_dump() == {
        "type": "video", "url": "https://media.example/video.mp4",
        "cover_url": "https://media.example/cover.jpg", "alt_text": None, "width": 720, "height": 1280, "duration_sec": 2.5,
    }
    assert result.auth_mode_used == "no_login"


@pytest.mark.parametrize(
    "link",
    [
        f"https://www.douyin.com/user/self?modal_id={POST_ID}",
        VIDEO,
        f"https://www.iesdouyin.com/share/video/{POST_ID}/",
    ],
)
def test_direct_url_and_modal_id_pass_only_canonical_post_to_api(link, video_post):
    def respond(request):
        if request.url.path == "/api/v1/douyin/video":
            assert request.url.params["aweme_id"] == POST_ID
            return httpx.Response(404)
        assert request.url.params["url"] == VIDEO
        return httpx.Response(200, json={"data": video_post})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = resolve_douyin(link, settings=API, http_client=client)
    assert result.ok and result.id == POST_ID


@pytest.mark.parametrize(
    "link",
    [NOTE, f"https://www.iesdouyin.com/share/note/{POST_ID}/", f"https://www.iesdouyin.com/share/slides/{POST_ID}/"],
)
def test_image_note_normalization(link):
    def respond(request):
        if request.url.path == "/api/v1/douyin/video":
            return httpx.Response(404)
        assert request.url.params["url"] == NOTE
        return httpx.Response(200, json={"data": {
            "desc": "图文笔记",
            "images": [
                {"url_list": ["https://media.example/a.jpg"], "width": 600, "height": 800},
                {"display_image": {"url_list": ["https://media.example/b.jpg"]}},
            ],
        }})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = resolve_douyin(link, settings=API, http_client=client)
    assert result.ok and result.canonical_url == NOTE
    assert [(item.type, item.url) for item in result.media_urls] == [
        ("image", "https://media.example/a.jpg"), ("image", "https://media.example/b.jpg"),
    ]
    assert result.media_urls[0].height == 800


def test_mobile_router_data_is_parsed_without_evaluating_script(video_post):
    route_data = {"loaderData": {"video_(id)/page": {"videoInfoRes": {"item_list": [video_post]}}}}
    video_post["desc"] = "JSON 里也可以有分号 ; 和右括号 }"

    def respond(request):
        assert request.url == f"https://www.iesdouyin.com/share/video/{POST_ID}/"
        assert "iPhone" in request.headers["User-Agent"]
        return httpx.Response(200, text=f"<script>window._ROUTER_DATA = {json.dumps(route_data)}; foo();</script>")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = resolve_douyin(VIDEO, settings=MOBILE, http_client=client, resolver=public_dns)
    assert result.ok and result.text_content == video_post["desc"]
    assert "mobile share page" in result.warnings[0]
    assert "DOUYIN_API_BASE_URL" in result.warnings[0]


def test_mobile_slides_link_uses_note_path():
    def respond(request):
        assert request.url.path == f"/share/note/{POST_ID}/"
        route_data = {"loaderData": {"note_(id)/page": {"videoInfoRes": {"item_list": [
            {"desc": "图文笔记", "images": [{"url_list": ["https://media.example/note.jpg"]}]},
        ]}}}}
        return httpx.Response(200, text=f"<script>window._ROUTER_DATA={json.dumps(route_data)};</script>")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = resolve_douyin(
            f"https://www.iesdouyin.com/share/slides/{POST_ID}/",
            settings=MOBILE, resolver=public_dns, http_client=client,
        )
    assert result.ok and result.canonical_url == NOTE and result.media_urls[0].type == "image"


@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (403, "登录后观看", "auth_required"),
        (200, "<script>window._ROUTER_DATA={\"loaderData\":{}}</script>", "auth_required"),
        (
            200, '<script>window._ROUTER_DATA={"loaderData":{"video_(id)/page":{"videoInfoRes":{"item_list":[]}}}};</script>',
            "auth_required",
        ),
        (200, "<html>安全验证</html>", "rate_limited"),
        (429, "Too many requests", "rate_limited"),
    ],
)
def test_mobile_login_wall_or_rate_limit_returns_hint(status, body, code):
    transport = httpx.MockTransport(lambda request: httpx.Response(status, text=body))
    with httpx.Client(transport=transport) as client:
        result = resolve_douyin(VIDEO, settings=MOBILE, http_client=client, resolver=public_dns)
    assert not result.ok and result.error.code == code
    assert result.auth_mode_used == "no_login"
    assert result.id == POST_ID and result.canonical_url == VIDEO
    assert "DOUYIN_API_BASE_URL" in result.error.hint and "Evil0ctal" in result.error.hint


def test_configured_api_does_not_follow_redirects_even_if_client_defaults_to_following():
    requests = []

    def respond(request):
        requests.append(request.url.host)
        return httpx.Response(302, headers={"Location": "http://localhost:9000/unexpected"})

    with httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True) as client:
        result = resolve_douyin(VIDEO, settings=API, http_client=client)
    assert requests == ["127.0.0.1"]
    assert not result.ok and result.error.code == "upstream_error"


def test_mobile_fetch_rejects_private_dns_before_request():
    def respond(request):
        pytest.fail("The mobile page was requested after DNS validation failed")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = resolve_douyin(VIDEO, settings=MOBILE, http_client=client, resolver=lambda host: ["127.0.0.1"])
    assert not result.ok and result.error.code == "ssrf_blocked"
    assert result.id == POST_ID
