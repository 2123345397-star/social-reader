import json
from pathlib import Path

import httpx
import pytest
from yt_dlp.utils import DownloadError

from social_reader.adapters.bilibili import fetch_bilibili_subtitles, resolve_bilibili
from social_reader.adapters.douyin import resolve_douyin
from social_reader.adapters.x import resolve_x
from social_reader.adapters.youtube import resolve_youtube
from social_reader.config import Settings
from social_reader.cookies import CookieConfigError, cookie_file_for, cookie_header_for
from social_reader.schemas import TranscriptSegment
from social_reader.transcript import get_transcript

YOUTUBE = "https://youtu.be/Ab1_CD2-ef3"
BILI = "https://www.bilibili.com/video/av123"
HEADER = "# Netscape HTTP Cookie File\n"
NAME, SECRET = "private_name", "private_value_1234"


def row(domain, *, path="/", secure="TRUE", expires="0", name=NAME, value=SECRET):
    subdomains = "TRUE" if domain.startswith(".") else "FALSE"
    return "\t".join([domain, subdomains, path, secure, expires, name, value]) + "\n"


@pytest.fixture
def cookie_file(tmp_path):
    path = tmp_path / "example.cookies"
    path.write_text(HEADER + row(".youtube.com") + row(".bilibili.com") + row(".iesdouyin.com")
                    + row(".x.com") + row(".fxtwitter.com")
                    + row(".instagram.com") + row(".instagr.am") + row(".cdninstagram.com"), encoding="utf-8")
    return path


def test_netscape_domain_secure_path_and_expiration(cookie_file):
    cookie_file.write_text(HEADER + "#HttpOnly_" + row(".youtube.com", path="/watch")
                           + row("www.youtube.com", name="plain", secure="FALSE")
                           + row(".youtube.com", expires="123", name="expired")
                           + row(".com", name="overscoped"), encoding="utf-8")
    config = Settings(youtube_cookies_file=str(cookie_file))
    assert cookie_header_for("https://www.youtube.com/watch/a", "youtube", config) == f"{NAME}={SECRET}; plain={SECRET}"
    assert cookie_header_for("https://m.youtube.com/watch", "youtube", config) == f"{NAME}={SECRET}"
    assert cookie_header_for("http://m.youtube.com/watch", "youtube", config) is None
    assert cookie_header_for("https://m.youtube.com/watching", "youtube", config) is None
    assert cookie_header_for("https://www.youtube.com.evil.example/watch", "youtube", config) is None


@pytest.mark.parametrize(("platform", "url"), [
    ("youtube", BILI), ("bilibili", YOUTUBE), ("x", "https://api.fxtwitter.com/status/1"),
    ("douyin", "https://operator.example/api/v1/douyin/video"),
    ("instagram", "https://instagr.am/p/ABC12345/"),
    ("instagram", "https://scontent.cdninstagram.com/v/t51.2885-15/photo.jpg"),
    ("instagram", "https://scontent-nrt1-1.xx.fbcdn.net/v/video.mp4"),
    ("instagram", "https://www.instagram.com.evil.example/p/ABC12345/"),
])
def test_cross_platform_and_third_party_domains(cookie_file, platform, url):
    config = Settings(**{f"{platform}_cookies_file": str(cookie_file)})
    assert cookie_header_for(url, platform, config) is None


def test_instagram_cookie_sent_only_to_instagram_com(cookie_file):
    config = Settings(instagram_cookies_file=str(cookie_file))
    assert cookie_header_for("https://www.instagram.com/api/v1/media/123/info/", "instagram", config) == f"{NAME}={SECRET}"
    assert cookie_header_for("https://instagram.com/p/ABC12345/", "instagram", config) == f"{NAME}={SECRET}"
    assert cookie_header_for("https://instagr.am/p/ABC12345/", "instagram", config) is None
    assert cookie_header_for("https://scontent.cdninstagram.com/media.jpg", "instagram", config) is None


@pytest.mark.parametrize("kind", ["missing", "directory", "oversize", "malformed"])
def test_reject_and_redact(tmp_path, kind):
    path = tmp_path / SECRET
    if kind == "directory":
        path.mkdir()
    elif kind == "oversize":
        path.write_bytes(b"x" * (2 * 1024 * 1024 + 1))
    elif kind == "malformed":
        path.write_text(HEADER + NAME + "\t" + SECRET, encoding="utf-8")
    config = Settings(youtube_cookies_file=str(path))
    with pytest.raises(CookieConfigError) as caught:
        cookie_header_for(YOUTUBE, "youtube", config)
    assert SECRET not in str(caught.value) and NAME not in str(caught.value)
    result = resolve_youtube(YOUTUBE, settings=config, use_byo_cookie=True,
                             ytdlp_extract=lambda *_: pytest.fail("unexpected yt-dlp request"))
    assert not result.ok and result.error.code == "auth_required"
    assert SECRET not in result.model_dump_json() and NAME not in result.model_dump_json()


@pytest.mark.parametrize(("explicit", "blocked", "expected"), [
    (False, None, [False]), (False, "403", [False, True]), (False, "429", [False, True]),
    (True, None, [True]),
])
def test_resolve_cookie_modes(cookie_file, explicit, blocked, expected):
    calls, scratch = [], []
    original = cookie_file.read_bytes()
    config = Settings(youtube_cookies_file=str(cookie_file))

    def extract(url, opts):
        calls.append("cookiefile" in opts)
        if opts.get("cookiefile"):
            path = Path(opts["cookiefile"])
            scratch.append(path)
            assert row(".youtube.com") in path.read_text()
            assert "bilibili" not in path.read_text() and "fxtwitter" not in path.read_text()
            path.write_text(HEADER)
        elif blocked:
            raise DownloadError(f"{blocked} {NAME}={SECRET}")
        return {"title": "Accessible"}

    result = resolve_youtube(YOUTUBE, settings=config, use_byo_cookie=explicit, ytdlp_extract=extract)
    assert result.ok and calls == expected
    assert result.auth_mode_used == ("byo_cookie" if expected[-1] else "no_login")
    assert cookie_file.read_bytes() == original and all(not path.exists() for path in scratch)
    assert SECRET not in result.model_dump_json() and NAME not in result.model_dump_json()


def test_no_config_and_high_resolution(cookie_file):
    assert cookie_file_for("youtube", Settings()) is None
    result = resolve_youtube(YOUTUBE, settings=Settings(), use_byo_cookie=True,
                             ytdlp_extract=lambda *_: pytest.fail("unexpected request"))
    assert result.error.code == "auth_required" and "SOCIAL_READER_YOUTUBE_COOKIES_FILE" in result.error.hint
    result = resolve_bilibili(BILI, settings=Settings(bilibili_cookies_file=str(cookie_file)), use_byo_cookie=True,
                              ytdlp_extract=lambda *_: {"url": "https://example.org/video", "height": 1080})
    assert result.ok and result.auth_mode_used == "byo_cookie" and not result.warnings


def test_x_metadata_does_not_read_or_send_cookie(cookie_file):
    config = Settings(x_cookies_file=str(cookie_file))
    result = resolve_x("https://x.com/i/status/123", settings=config, use_byo_cookie=True,
                       fetch_json=lambda *_: pytest.fail("unexpected FxEmbed request"))
    assert not result.ok and result.canonical_url == "https://x.com/i/status/123"
    assert "FxEmbed" in result.error.message and "extract_keyframes" in result.error.message


def test_douyin_retries_only_on_official_page(cookie_file):
    calls = []
    config = Settings(douyin_cookies_file=str(cookie_file), douyin_api_base_url="https://operator.example")

    def respond(request):
        calls.append((request.url.host, request.headers.get("Cookie")))
        if request.url.host == "operator.example":
            return httpx.Response(403)
        data = {"loaderData": {"video_page": {"videoInfoRes": {"item_list": [{"aweme_id": "123", "desc": "ok"}]}}}}
        return httpx.Response(200, text="window._ROUTER_DATA=" + json.dumps(data))

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = resolve_douyin("https://www.douyin.com/video/123", settings=config, http_client=client,
                                resolver=lambda _: ["8.8.8.8"])
    assert result.ok and result.auth_mode_used == "byo_cookie"
    assert calls == [("operator.example", None), ("www.iesdouyin.com", f"{NAME}={SECRET}")]
    assert SECRET not in result.model_dump_json() and NAME not in result.model_dump_json()


def test_subtitle_denial_retries_and_drops_cookie_on_cdn_redirect(cookie_file):
    seen = []

    def respond(request):
        seen.append((request.url.host, request.headers.get("Cookie")))
        if request.url.host == "www.bilibili.com":
            if not request.headers.get("Cookie"):
                return httpx.Response(403)
            return httpx.Response(302, headers={"Location": "https://cdn.hdslb.com/sub"})
        return httpx.Response(200, json={"body": [{"from": 0, "to": 1, "content": "Caption"}]})

    tracks = {"subtitles": {"en": [{"ext": "json", "url": "https://www.bilibili.com/sub"}]}}
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = fetch_bilibili_subtitles("av123", settings=Settings(bilibili_cookies_file=str(cookie_file)),
                                          ytdlp_extract=lambda *_: tracks, http_client=client,
                                          resolver=lambda _: ["8.8.8.8"])
    assert result.ok and result.full_text == "Caption" and result.auth_mode_used == "byo_cookie"
    assert seen == [("www.bilibili.com", None), ("www.bilibili.com", f"{NAME}={SECRET}"), ("cdn.hdslb.com", None)]


def test_x_transcript_uses_filtered_jar_and_redacts_backend_errors(cookie_file):
    calls = []

    def extract(url, opts):
        calls.append("cookiefile" in opts)
        if path := opts.get("cookiefile"):
            assert ".x.com" in Path(path).read_text() and ".fxtwitter.com" not in Path(path).read_text()
        raise DownloadError(f"403 {NAME}={SECRET}")

    result = get_transcript("x:123", settings=Settings(x_cookies_file=str(cookie_file)), ytdlp_extract=extract)
    assert not result.ok and result.error.code == "auth_required" and result.auth_mode_used == "byo_cookie"
    assert calls == [False, True]
    assert NAME not in result.model_dump_json() and SECRET not in result.model_dump_json()


def test_audio_only_authentication_retries_and_removes_download(cookie_file):
    calls, paths = [], []

    def download(url, tmp, opts):
        calls.append("cookiefile" in opts)
        if not calls[-1]:
            raise DownloadError("429")
        audio = tmp / "audio"
        audio.write_bytes(b"sample")
        paths.append(audio)
        return audio

    result = get_transcript("x:123", settings=Settings(x_cookies_file=str(cookie_file)), prefer_subtitles=False,
                            allow_local_asr=True, audio_downloader=download,
                            asr_transcriber=lambda *_: ([TranscriptSegment(start_sec=0, text="Sample")], "en"))
    assert result.ok and result.auth_mode_used == "byo_cookie" and result.full_text == "Sample"
    assert calls == [False, True] and not paths[0].parent.exists()
