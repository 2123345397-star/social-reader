import gzip
import json

import httpx
import pytest

from social_reader import cli, url_guard
from social_reader.adapters.douyin import download_douyin_video, resolve_douyin
from social_reader.config import Settings
from social_reader.schemas import ResolveResult
from social_reader.url_guard import UrlGuardError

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


def _router_html(route_data: dict) -> str:
    return f"<script>window._ROUTER_DATA = {json.dumps(route_data, ensure_ascii=False)};</script>"


def test_mobile_truncated_router_data_retries_and_succeeds(monkeypatch):
    monkeypatch.setattr(url_guard, "sleep", lambda _: None)
    attempts = 0
    full_html = _router_html({
        "loaderData": {
            "note_(id)/page": {
                "videoInfoRes": {
                    "item_list": [{"aweme_id": POST_ID, "aweme_type": 2, "desc": "重试后完整读取的长图文内容"}]
                }
            }
        }
    })

    def respond(request):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(200, text=full_html[: len(full_html) // 2])
        return httpx.Response(200, text=full_html)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = resolve_douyin(NOTE, settings=MOBILE, http_client=client, resolver=public_dns)
    assert attempts == 3
    assert result.ok and result.text_content == "重试后完整读取的长图文内容"
    assert result.media_status == "confirmed_non_av"


def test_mobile_truncated_router_data_exhausted_returns_upstream_error_not_auth_required(monkeypatch):
    monkeypatch.setattr(url_guard, "sleep", lambda _: None)
    attempts = 0

    def respond(request):
        nonlocal attempts
        attempts += 1
        return httpx.Response(200, text='<script>window._ROUTER_DATA = {"loaderData": {"note_(id)/page": {"videoInfoRes": ')

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = resolve_douyin(NOTE, settings=MOBILE, http_client=client, resolver=public_dns)
    assert attempts == 3
    assert not result.ok
    assert result.error.code == "upstream_error"


def test_mobile_truncated_content_length_retries_and_exhausts(monkeypatch):
    monkeypatch.setattr(url_guard, "sleep", lambda _: None)
    full_html = _router_html({
        "loaderData": {
            "note_(id)/page": {"videoInfoRes": {"item_list": [{"aweme_id": POST_ID, "aweme_type": 2, "desc": "完整页面"}]}}
        }
    })
    full_bytes = full_html.encode("utf-8")

    class ShortStream(httpx.SyncByteStream):
        def __init__(self, chunk: bytes):
            self._chunk = chunk

        def __iter__(self):
            yield self._chunk

    attempts = 0

    def respond_recover(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                200,
                headers={"Content-Length": str(len(full_bytes) + 500), "Content-Type": "text/html; charset=utf-8"},
                stream=ShortStream(full_bytes[:40]),
            )
        return httpx.Response(
            200,
            headers={"Content-Length": str(len(full_bytes)), "Content-Type": "text/html; charset=utf-8"},
            content=full_bytes,
        )

    with httpx.Client(transport=httpx.MockTransport(respond_recover)) as client:
        result = resolve_douyin(NOTE, settings=MOBILE, http_client=client, resolver=public_dns)
    assert attempts == 2
    assert result.ok and result.text_content == "完整页面"

    exhausted_attempts = 0

    def respond_always_short(request):
        nonlocal exhausted_attempts
        exhausted_attempts += 1
        return httpx.Response(
            200,
            headers={"Content-Length": "4096", "Content-Encoding": "identity"},
            stream=ShortStream(b"<html>short"),
        )

    with httpx.Client(transport=httpx.MockTransport(respond_always_short)) as client:
        failed = resolve_douyin(NOTE, settings=MOBILE, http_client=client, resolver=public_dns)
    assert exhausted_attempts == 3
    assert not failed.ok and failed.error.code == "upstream_error"


def test_mobile_truncated_gzip_retries_and_succeeds(monkeypatch):
    monkeypatch.setattr(url_guard, "sleep", lambda _: None)
    full_html = _router_html({
        "loaderData": {
            "note_(id)/page": {
                "videoInfoRes": {"item_list": [{"aweme_id": POST_ID, "aweme_type": 2, "desc": "gzip 恢复成功"}]}
            }
        }
    })
    compressed = gzip.compress(full_html.encode("utf-8"))
    attempts = 0

    def respond(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                200,
                headers={"Content-Encoding": "gzip", "Content-Type": "text/html; charset=utf-8"},
                content=compressed[: len(compressed) // 2],
            )
        return httpx.Response(
            200,
            headers={"Content-Encoding": "gzip", "Content-Type": "text/html; charset=utf-8"},
            content=compressed,
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = resolve_douyin(NOTE, settings=MOBILE, http_client=client, resolver=public_dns)
    assert attempts == 2
    assert result.ok and result.text_content == "gzip 恢复成功"


def test_api_post_retries_truncated_json(monkeypatch, video_post):
    monkeypatch.setattr(url_guard, "sleep", lambda _: None)
    attempts = 0

    def respond(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(200, text='{"success": true, "data": {"desc": "trunc')
        return httpx.Response(200, json={"success": True, "data": video_post})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = resolve_douyin(VIDEO, settings=API, http_client=client)
    assert attempts == 2
    assert result.ok and result.text_content == video_post["desc"]


def test_long_form_essay_with_and_without_text_extra_title_avoids_bloat(monkeypatch, capsys):
    body_chunk = "这是一段用于测试抖音长图文完整读取与标题归一化的正文段落。" * 120
    essay_with_title = "莫言曾为我的文章停留。" + body_chunk
    assert len(essay_with_title) > 3000

    post_with_span = {
        "aweme_id": POST_ID,
        "aweme_type": 2,
        "desc": essay_with_title,
        "text_extra": [
            {"start": 0, "end": 10, "type": 7},
            {"start": 10, "end": 11, "type": 8},
            {"start": -1, "end": 5, "type": 7},
        ],
        "images": [{"url_list": ["https://media.example/p1.jpg"]}],
    }
    html_with_span = _router_html({"loaderData": {"note_(id)/page": {"videoInfoRes": {"item_list": [post_with_span]}}}})
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=html_with_span))) as client:
        res = resolve_douyin(NOTE, settings=MOBILE, http_client=client, resolver=public_dns)
    assert res.ok
    assert res.media_status == "confirmed_non_av"
    assert res.title == "莫言曾为我的文章停留"
    assert res.display_title == "莫言曾为我的文章停留"
    assert res.display_title_source == "title"
    assert res.text_content == essay_with_title

    post_no_span = {
        "aweme_id": POST_ID,
        "aweme_type": 2,
        "desc": body_chunk,
        "text_extra": [{"start": 0, "end": 999999, "type": 7}],
        "images": [{"url_list": ["https://media.example/p1.jpg"]}],
    }
    html_no_span = _router_html({"loaderData": {"note_(id)/page": {"videoInfoRes": {"item_list": [post_no_span]}}}})
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=html_no_span))) as client:
        res_plain = resolve_douyin(NOTE, settings=MOBILE, http_client=client, resolver=public_dns)
    assert res_plain.ok
    assert res_plain.media_status == "confirmed_non_av"
    assert res_plain.title is None
    assert res_plain.display_title is not None and len(res_plain.display_title) <= 120
    assert res_plain.display_title_source == "text_content"
    assert res_plain.text_content == body_chunk

    monkeypatch.setattr(cli, "resolve_link", lambda *a, **kw: res_plain)
    assert cli.main(["read", NOTE]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["content_read"] is True
    assert payload["content_status"] == "text"
    assert payload["resolve"]["title"] is None
    assert len(payload["resolve"]["display_title"]) <= 120
    assert len(payload["resolve"]["text_content"]) == len(body_chunk)


@pytest.mark.parametrize(
    "link",
    [
        f"https://www.douyin.com/article/{POST_ID}",
        f"https://www.douyin.com/gallery/{POST_ID}/",
        f"https://www.iesdouyin.com/share/article/{POST_ID}/",
        f"https://www.iesdouyin.com/share/gallery/{POST_ID}/",
        f"https://www.douyin.com/user/self/article?modal_id={POST_ID}",
        f"https://www.douyin.com/gallery?modal_id={POST_ID}",
    ],
)
def test_article_and_gallery_urls_map_to_note_share_page(link):
    route_data = {
        "loaderData": {
            "article_(id)/page": {
                "articleInfoRes": {
                    "aweme_detail": {
                        "aweme_id": POST_ID,
                        "item_title": "深度长文标题",
                        "desc": "引言摘要",
                        "article_info": {
                            "title": "备用文章标题",
                            "article_content": "这是 article_info 中的长文主体内容。",
                        },
                        "images": [
                            {"watermark_free_download_url_list": ["https://media.example/clean.jpg"]},
                            {"download_url_list": {"url_list": ["https://media.example/dl.jpg"]}},
                        ],
                    }
                }
            }
        }
    }

    def respond(request):
        assert request.url.path == f"/share/note/{POST_ID}/"
        return httpx.Response(200, text=_router_html(route_data))

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = resolve_douyin(link, settings=MOBILE, http_client=client, resolver=public_dns)
    assert result.ok
    assert result.canonical_url == NOTE
    assert result.media_status == "confirmed_non_av"
    assert result.title == "深度长文标题"
    assert result.text_content == "引言摘要\n\n这是 article_info 中的长文主体内容。"
    assert [m.url for m in result.media_urls] == [
        "https://media.example/clean.jpg",
        "https://media.example/dl.jpg",
    ]


def test_seo_ocr_content_and_image_infos_fallback():
    route_data = {
        "loaderData": {
            "note_(id)/page": {
                "noteInfoRes": {
                    "item_list": [
                        {
                            "aweme_id": POST_ID,
                            "aweme_type": 68,
                            "desc": "",
                            "seo_info": {"ocr_content": "图片里的 OCR 文字内容"},
                            "image_infos": [
                                {"label_large": {"url_list": ["https://media.example/info1.jpg"]}, "width": 1080, "height": 1440}
                            ],
                        }
                    ]
                }
            }
        }
    }
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=_router_html(route_data)))) as client:
        result = resolve_douyin(NOTE, settings=MOBILE, http_client=client, resolver=public_dns)
    assert result.ok
    assert result.text_content == "图片里的 OCR 文字内容"
    assert result.media_status == "confirmed_non_av"
    assert [(m.type, m.url, m.width, m.height) for m in result.media_urls] == [
        ("image", "https://media.example/info1.jpg", 1080, 1440)
    ]


def test_mobile_filter_list_not_exist_returns_not_found():
    route_data = {
        "loaderData": {
            "video_(id)/page": {
                "videoInfoRes": {
                    "item_list": [],
                    "filter_list": [{"aweme_id": POST_ID, "filter_reason": "SYSTEM_ITEM_NOT_EXIST"}],
                }
            }
        }
    }
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=_router_html(route_data)))) as client:
        result = resolve_douyin(VIDEO, settings=MOBILE, http_client=client, resolver=public_dns)
    assert not result.ok
    assert result.error.code == "not_found"


def test_note_url_pointing_to_real_video_promotes_to_confirmed_av(video_post):
    video_post["aweme_type"] = 4
    route_data = {"loaderData": {"note_(id)/page": {"videoInfoRes": {"item_list": [video_post]}}}}
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=_router_html(route_data)))) as client:
        result = resolve_douyin(NOTE, settings=MOBILE, http_client=client, resolver=public_dns)
    assert result.ok
    assert result.canonical_url == VIDEO
    assert result.media_status == "confirmed_av"
    assert len(result.media_urls) == 1 and result.media_urls[0].type == "video"


@pytest.mark.parametrize("aweme_type", [2, 150, None])
def test_text_note_with_mp3_bgm_placeholder_is_confirmed_non_av(aweme_type):
    post = {
        "aweme_id": POST_ID,
        "desc": "这是一条没有配图的纯文字随笔",
        "video": {
            "play_addr": {
                "uri": "https://lf9-music-east.douyinstatic.com/obj/ies-music-hj/bgm.mp3",
                "url_list": ["https://lf9-music-east.douyinstatic.com/obj/ies-music-hj/bgm.mp3"],
            },
            "width": 0,
            "height": 0,
            "duration": 0,
        },
    }
    if aweme_type is not None:
        post["aweme_type"] = aweme_type
    route_data = {"loaderData": {"video_(id)/page": {"videoInfoRes": {"item_list": [post]}}}}
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=_router_html(route_data)))) as client:
        result = resolve_douyin(VIDEO, settings=MOBILE, http_client=client, resolver=public_dns)
    assert result.ok
    assert result.canonical_url == NOTE
    assert result.media_status == "confirmed_non_av"
    assert result.media_urls == []


def test_download_douyin_video_rejects_pure_text_and_image_notes(tmp_path):
    text_note = ResolveResult(
        platform="douyin",
        id=POST_ID,
        canonical_url=NOTE,
        text_content="纯文字笔记",
        media_urls=[],
        media_status="confirmed_non_av",
    )
    with pytest.raises(UrlGuardError) as exc_info:
        download_douyin_video(text_note, tmp_path, MOBILE, None, None)
    assert exc_info.value.code == "invalid_input"
    assert "text/image note" in exc_info.value.message


def test_mobile_truncated_gzip_exhausted_returns_upstream_error(monkeypatch):
    monkeypatch.setattr(url_guard, "sleep", lambda _: None)
    compressed = gzip.compress(b"<script>window._ROUTER_DATA={}</script>" * 20)
    attempts = 0

    def respond(request):
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            200,
            headers={"Content-Encoding": "gzip"},
            content=compressed[: len(compressed) // 2],
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = resolve_douyin(NOTE, settings=MOBILE, http_client=client, resolver=public_dns)
    assert attempts == 3
    assert not result.ok and result.error.code == "upstream_error"


def test_mobile_filter_list_private_stays_auth_required_and_article_body_dedups():
    private_data = {
        "loaderData": {
            "video_(id)/page": {
                "videoInfoRes": {
                    "item_list": [],
                    "filter_list": [{"aweme_id": POST_ID, "filter_reason": "STATUS_SELF_SEE"}],
                }
            }
        }
    }
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=_router_html(private_data)))) as client:
        private_res = resolve_douyin(VIDEO, settings=MOBILE, http_client=client, resolver=public_dns)
    assert not private_res.ok and private_res.error.code == "auth_required"

    dedup_data = {
        "loaderData": {
            "article_(id)/page": {
                "aweme_detail": {
                    "aweme_id": POST_ID,
                    "caption": "正文已经包含完整摘要",
                    "article_info": {
                        "title": "文章标题",
                        "abstract": "完整摘要",
                    },
                }
            }
        }
    }
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=_router_html(dedup_data)))) as client:
        dedup_res = resolve_douyin(NOTE, settings=MOBILE, http_client=client, resolver=public_dns)
    assert dedup_res.ok
    assert dedup_res.title == "文章标题"
    assert dedup_res.text_content == "正文已经包含完整摘要"
    assert dedup_res.media_status == "confirmed_non_av"


