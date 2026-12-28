import os
import socket
import ssl
from urllib.error import HTTPError, URLError
from unittest.mock import Mock

import httpx
import pytest
from requests import Request
from requests.certs import where
from yt_dlp.utils import DownloadError, ExtractorError

from social_reader import url_guard
from social_reader.adapters import bilibili, douyin, x, youtube
from social_reader.adapters._ytdlp import access_error, options
from social_reader.config import CA_ENV, Settings
from social_reader.transcript import get_transcript


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(url_guard, "sleep", lambda _: None)
    for key in os.environ.copy():
        if key.upper() in {*CA_ENV, "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                           "DOUYIN_API_BASE_URL", "DOUYIN_API_TOKEN",
                           "SOCIAL_READER_DOUYIN_PROXY", "SOCIAL_READER_X_PROXY",
                           "SOCIAL_READER_BILIBILI_PROXY", "SOCIAL_READER_YOUTUBE_PROXY",
                           "SOCIAL_READER_TRUST_ENV_PROXY", "SOCIAL_READER_USE_SYSTEM_CERTS"}:
            monkeypatch.delenv(key)


@pytest.mark.parametrize(("env", "ca", "expected"), [
    (None, False, False), (None, True, True), ("", True, True), ("0", True, False),
    ("1", False, True), ("YeS", False, True), ("OFF", True, False),
])
def test_ca_selection(monkeypatch, env, ca, expected):
    if env is not None:
        monkeypatch.setenv("SOCIAL_READER_USE_SYSTEM_CERTS", env)
    if ca:
        monkeypatch.setenv("SSL_CERT_FILE", where())
    assert Settings.from_env().use_system_certs is expected


def test_dotenv_and_process_override(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("SOCIAL_READER_TRUST_ENV_PROXY=On\nCURL_CA_BUNDLE=/certs/root.pem\n")
    assert Settings.from_env().trust_env_proxy and Settings.from_env().use_system_certs
    monkeypatch.setenv("SOCIAL_READER_TRUST_ENV_PROXY", "0")
    assert not Settings.from_env().trust_env_proxy


@pytest.mark.parametrize("enabled", [True, False])
def test_ytdlp_keeps_verification(enabled):
    opts = options(Settings(use_system_certs=enabled), "youtube")
    assert opts["nocheckcertificate"] is False
    assert opts.get("compat_opts") == ({"no-certifi"} if enabled else None)


@pytest.mark.parametrize("message", ["HTTP Error 412", "Precondition Failed", "(412)", "-352", "(352)",
                                     "风控校验失败", "v_voucher", "risk control", "status: 429"])
def test_bilibili_risk_control(message):
    error = access_error(DownloadError(message), "bilibili")
    assert error.code == "rate_limited"
    assert "cloud" in error.hint and "cookie" in error.hint


def test_yt_dlp_structured_status():
    cause = ExtractorError("download failed", cause=HTTPError("https://example.org", 412, "", {}, None))
    error = access_error(DownloadError("video av404", exc_info=(type(cause), cause, None)), "bilibili")
    assert error.code == "rate_limited"


@pytest.mark.parametrize(("reason", "code", "hint"), [
    ("[SSL: CERTIFICATE_VERIFY_FAILED] failed", "tls_error", "SOCIAL_READER_USE_SYSTEM_CERTS=1"),
    ("Temporary failure in name resolution", "dns_error", "SOCIAL_READER_TRUST_ENV_PROXY=1"),
    ("getaddrinfo failed", "dns_error", "SOCIAL_READER_TRUST_ENV_PROXY=1"),
    ("connection reset", "upstream_error", "SOCIAL_READER_TRUST_ENV_PROXY=1"),
])
def test_yt_dlp_transport_errors_with_numeric_ids(monkeypatch, reason, code, hint):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    error = access_error(ExtractorError("BV412404abcd", cause=OSError(reason)), "bilibili")
    assert error.code == code and hint in error.hint and reason in error.message


def test_bilibili_subtitle_412():
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(412))) as client:
        result = get_transcript("av123", http_client=client, resolver=lambda _: ["8.8.8.8"],
                                ytdlp_extract=lambda *_: {"subtitles": {"en": [
                                    {"ext": "json", "url": "https://cdn.hdslb.com/sub"},
                                ]}})
    assert result.error.code == "rate_limited" and "412" in result.error.message and "cloud" in result.error.hint


@pytest.mark.parametrize("payload", [{"code": -352}, {"data": {"v_voucher": "challenge"}}])
def test_bilibili_subtitle_metadata_risk_control(monkeypatch, payload):
    extractor = bilibili.BiliBiliIE()
    monkeypatch.setattr(extractor, "_download_json", Mock(return_value=payload))
    with pytest.raises(ExtractorError) as raised:
        extractor._get_subtitles("av123", 2)
    assert access_error(raised.value, "bilibili").code == "rate_limited"


@pytest.mark.parametrize("enabled", [True, False])
def test_x_proxy_and_redirect_handler(monkeypatch, enabled):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    build = Mock(side_effect=TimeoutError)
    monkeypatch.setattr(x, "build_opener", build)
    with pytest.raises(TimeoutError):
        x._fetch_json(x.API, 1, "test", trust_env_proxy=enabled)
    proxy, redirects = build.call_args.args
    assert proxy.proxies == ({"https": "http://proxy.example:8080"} if enabled else {})
    assert isinstance(redirects, x._NoRedirects)


@pytest.mark.parametrize(("cause", "code", "part"), [
    (socket.gaierror("DNS unavailable"), "dns_error", "DNS unavailable"),
    (ssl.SSLCertVerificationError("certificate invalid"), "tls_error", "certificate invalid"),
    (TimeoutError("timeout via http://user:secret@proxy:8080"), "timeout", "timeout via http://***@proxy"),
])
def test_x_transport_diagnostics(cause, code, part):
    result = x.resolve_x("https://x.com/i/status/123", fetch_json=Mock(side_effect=URLError(cause)))
    assert result.error.code == code and part in result.error.message and result.error.hint
    assert "secret" not in result.model_dump_json()


def test_x_thread_error_keeps_root():
    fetch = Mock(side_effect=[(200, {"tweet": {"text": "root"}}), *[TimeoutError()] * 6])
    result = x.resolve_x("https://x.com/i/status/123", include_thread=True, fetch_json=fetch)
    assert result.ok and result.text_content == "root" and result.warnings


@pytest.mark.parametrize("detail", ["Cookie: session=secret", "name=secret", "Authorization: Bearer secret",
                                    ".test\tTRUE\t/\tTRUE\t0\tname\tsecret", "https://example.org/?token=secret"])
def test_sanitized_diagnostic(detail):
    error = access_error(OSError("connection reset\n" + detail), "x")
    assert "secret" not in error.model_dump_json() and "\n" not in error.message


def test_benign_transport_equals_not_redacted():
    error = access_error(OSError("HTTPSConnectionPool(host='www.youtube.com', port=443): Read timed out"), "youtube")
    assert "host='www.youtube.com'" in error.message and "sensitive details omitted" not in error.message


def test_proxy_redirect_validates_every_hop(monkeypatch):
    client_type = httpx.Client
    calls = []

    def respond(request):
        calls.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://outside.example/b"})

    def make_client(*, trust_env, proxy, verify):
        assert not trust_env and proxy == "http://proxy.example:8080"
        assert verify.check_hostname and verify.verify_mode == ssl.CERT_REQUIRED
        # A caller must override the client's redirect setting on each request.
        return client_type(transport=httpx.MockTransport(respond), follow_redirects=True)

    monkeypatch.setenv("https_proxy", "http://proxy.example:8080")
    monkeypatch.setattr(httpx, "Client", make_client)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: pytest.fail("unexpected local DNS"))
    with pytest.raises(url_guard.UrlGuardError) as raised:
        url_guard.resolve_redirects("https://t.co/a", trust_env_proxy=True)
    assert raised.value.code == "unsupported_domain" and calls == ["https://t.co/a"]


@pytest.mark.parametrize("url", ["https://other.example", "https://127.0.0.1", "https://user@x.com",
                                 "https://x.com:8043", "http://[::1]/"])
def test_proxy_checks_url_first(monkeypatch, url):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example")
    monkeypatch.setattr(httpx, "Client", lambda **_: pytest.fail("unexpected HTTP client"))
    with pytest.raises(url_guard.UrlGuardError) as raised:
        url_guard.resolve_redirects(url, trust_env_proxy=True)
    assert raised.value.code in {"ssrf_blocked", "unsupported_domain"}


@pytest.mark.parametrize("proxy", ["ftp://example.org", "http://", "socks4://example.org", "https://host:bad"])
def test_invalid_proxy(monkeypatch, proxy):
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    with pytest.raises(url_guard.UrlGuardError) as raised:
        url_guard.resolve_redirects("https://x.com/a", trust_env_proxy=True)
    assert raised.value.code == "ssrf_blocked"


def test_missing_socks_transport(monkeypatch):
    monkeypatch.setenv("ALL_PROXY", "socks5h://proxy.example")
    monkeypatch.setattr(httpx, "Client", Mock(side_effect=ImportError("socksio")))
    with pytest.raises(url_guard.UrlGuardError) as raised:
        url_guard.resolve_redirects("https://t.co/a", trust_env_proxy=True)
    assert raised.value.code == "upstream_error" and "HTTP(S)" in raised.value.hint


def test_https_proxy_and_origin_use_configured_ca(monkeypatch):
    client_type = httpx.Client
    monkeypatch.setenv("HTTPS_PROXY", "https://proxy.example:8080")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", where())

    def make_client(*, trust_env, proxy, verify):
        assert not trust_env and proxy.ssl_context is verify
        assert verify.get_ca_certs() and verify.check_hostname and verify.verify_mode == ssl.CERT_REQUIRED
        return client_type(transport=httpx.MockTransport(lambda _: httpx.Response(200)))

    monkeypatch.setattr(httpx, "Client", make_client)
    url_guard.resolve_redirects("https://t.co/a", trust_env_proxy=True, use_system_certs=True)


def test_invalid_ca_bundle_fails_closed(monkeypatch):
    monkeypatch.setenv("CURL_CA_BUNDLE", "missing.pem")
    with pytest.raises(url_guard.UrlGuardError) as raised:
        url_guard.resolve_redirects("https://t.co/a", use_system_certs=True, resolver=lambda _: ["8.8.8.8"])
    assert raised.value.code == "tls_error" and "SSL_CERT_FILE" in raised.value.hint


@pytest.mark.parametrize("image", [True, False])
def test_proxied_cdn_redirect_refuses_unfamiliar_host(monkeypatch, tmp_path, image):
    client_type = httpx.Client
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example")
    dns = Mock(side_effect=AssertionError("unexpected local DNS"))

    def respond(request):
        assert request.url.host == "pbs.twimg.com" and "cookie" not in request.headers
        return httpx.Response(302, headers={"Location": "https://unlisted.example/media"})

    def make_client(*, trust_env, proxy, **kwargs):
        assert not trust_env and proxy == "http://proxy.example"
        return client_type(transport=httpx.MockTransport(respond))

    monkeypatch.setattr(httpx, "Client", make_client)
    url = "https://pbs.twimg.com/media"
    opts = dict(timeout=1, max_redirects=2, resolver=dns, trust_env_proxy=True)
    with pytest.raises(url_guard.UrlGuardError) as raised:
        if image:
            url_guard.guarded_public_image_bytes(url, user_agent="test", **opts)
        else:
            url_guard.guarded_public_media_download(url, tmp_path / "video", headers={"Cookie": "s=secret"}, **opts)
    dns.assert_not_called()
    assert raised.value.code == "unsupported_domain"


@pytest.mark.parametrize("bypass", [False, True])
def test_unproxied_host_still_pins(monkeypatch, bypass):
    client_type = httpx.Client
    if bypass:
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example")
        monkeypatch.setenv("no_proxy", ".x.com")
    dns = Mock(return_value=["8.8.8.8"])

    def respond(request):
        assert request.url.host == "8.8.8.8" and request.extensions["sni_hostname"] == "x.com"
        return httpx.Response(200)

    def make_client(*, trust_env):
        assert not trust_env
        return client_type(transport=httpx.MockTransport(respond))

    monkeypatch.setattr(httpx, "Client", make_client)
    url_guard.resolve_redirects("https://x.com/a", trust_env_proxy=True, resolver=dns)
    dns.assert_called_once_with("x.com")


@pytest.mark.parametrize("backend", ["dns", "tls", "fake"])
def test_douyin_exposes_guard_hint(monkeypatch, backend):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example")
    dns = Mock(return_value=["198.18.0.1"] if backend == "fake" else ["8.8.8.8"])
    if backend == "dns":
        dns.side_effect = socket.gaierror(-3, "Temporary failure in name resolution")
    with httpx.Client(transport=httpx.MockTransport(Mock(side_effect=ssl.SSLCertVerificationError()))) as client:
        result = douyin.resolve_douyin("https://v.douyin.com/a", settings=Settings(), http_client=client, resolver=dns)
    code, hint = {"dns": ("dns_error", "TRUST_ENV_PROXY"), "tls": ("tls_error", "USE_SYSTEM_CERTS"),
                  "fake": ("ssrf_blocked", "ALLOW_FAKE_IP")}[backend]
    assert result.error.code == code and f"SOCIAL_READER_{hint}=1" in result.error.hint


@pytest.mark.parametrize("explicit_bundle", [False, True])
def test_requests_trusts_system_roots_or_ssl_cert_file(monkeypatch, explicit_bundle):
    if explicit_bundle:
        monkeypatch.setenv("SSL_CERT_FILE", where())

    class API:
        def __init__(self, *, http_client):
            if explicit_bundle:
                assert http_client.verify == where()
            else:
                assert http_client.verify is True
                adapter = http_client.get_adapter("https://www.youtube.com")
                req = Request("GET", "https://www.youtube.com").prepare()
                _, pool = adapter.build_connection_pool_key_attributes(req, True)
                assert pool["ssl_context"].check_hostname and pool["ssl_context"].verify_mode == ssl.CERT_REQUIRED

        def list(self, _):
            return []

    monkeypatch.setattr(youtube, "YouTubeTranscriptApi", API)
    assert youtube._fetch_transcript("Ab1_CD2-ef3", ["en"], Settings(use_system_certs=True)) is None


def test_requests_respects_explicit_use_system_certs_opt_out(monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", where())

    class API:
        def __init__(self, *, http_client):
            assert http_client.verify is True

        def list(self, _):
            return []

    monkeypatch.setattr(youtube, "YouTubeTranscriptApi", API)
    assert youtube._fetch_transcript("Ab1_CD2-ef3", ["en"], Settings(use_system_certs=False)) is None


def test_bilibili_412_falls_back_to_public_view_api():
    requests = []

    def respond(request):
        requests.append((str(request.url), request.headers.get("Referer"), request.headers.get("User-Agent")))
        return httpx.Response(200, json={
            "code": 0,
            "data": {
                "bvid": "BV1xx411c7mD",
                "title": "字幕君交流场所",
                "desc": "Fallback description",
                "pubdate": 1700000000,
                "pic": "http://i0.hdslb.com/bfs/archive/cover.jpg",
                "tname": "科技",
                "owner": {"mid": 100, "name": "UP主"},
                "stat": {"view": 42, "like": 6, "reply": 1, "coin": 4, "favorite": 3, "share": 2},
            },
        })

    def fail_412(url, opts):
        assert "User-Agent" not in opts["http_headers"]
        assert opts["http_headers"]["Referer"] == "https://www.bilibili.com/"
        raise DownloadError("HTTP Error 412: Precondition Failed")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = bilibili.resolve_bilibili(
            "https://www.bilibili.com/video/BV1xx411c7mD",
            http_client=client, resolver=lambda _: ["8.8.8.8"], ytdlp_extract=fail_412,
        )
    assert result.ok and result.title == "字幕君交流场所" and result.text_content == "Fallback description"
    assert result.author.name == "UP主" and result.author.url == "https://space.bilibili.com/100"
    assert result.public_metrics == {"views": 42, "likes": 6, "comments": 1, "coins": 4, "favorites": 3, "shares": 2}
    assert result.media_urls[0].url == "https://i0.hdslb.com/bfs/archive/cover.jpg"
    assert "public view API" in result.warnings[0]
    assert requests[0][0] == "https://api.bilibili.com/x/web-interface/view?bvid=BV1xx411c7mD"
    assert requests[0][1] == "https://www.bilibili.com/" and "Mozilla/5.0" in requests[0][2]


def test_bilibili_412_fallback_failure_keeps_rate_limited_error():
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(412))) as client:
        result = bilibili.resolve_bilibili(
            "https://www.bilibili.com/video/av123",
            http_client=client, resolver=lambda _: ["8.8.8.8"],
            ytdlp_extract=lambda *_: (_ for _ in ()).throw(DownloadError("HTTP Error 412")),
        )
    assert not result.ok and result.error.code == "rate_limited" and "412" in result.error.hint


def test_douyin_api_token_is_sent_only_to_configured_api_and_validates_control_chars():
    seen = []

    def respond(request):
        seen.append((str(request.url), request.headers.get("Authorization")))
        return httpx.Response(200, json={"code": 200, "data": {"aweme_id": "123", "desc": "ok"}})

    settings = Settings(douyin_api_base_url="https://api.example", douyin_api_token="top-secret-token")
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = douyin.resolve_douyin("https://www.douyin.com/video/123", settings=settings, http_client=client)
    assert result.ok and seen[0][1] == "Bearer top-secret-token"

    with pytest.raises(ValueError, match="DOUYIN_API_TOKEN"):
        Settings(douyin_api_token="bad\ntoken")


def test_per_platform_proxies_override_without_global_trust_env(monkeypatch):
    monkeypatch.setenv("SOCIAL_READER_BILIBILI_PROXY", "http://bili-proxy.example:8080")
    monkeypatch.setenv("SOCIAL_READER_X_PROXY", "http://x-proxy.example:8080")
    monkeypatch.setenv("SOCIAL_READER_YOUTUBE_PROXY", "socks5h://yt-proxy.example:1080")
    monkeypatch.setenv("SOCIAL_READER_DOUYIN_PROXY", "http://dy-proxy.example:8080")
    settings = Settings.from_env()
    assert not settings.trust_env_proxy

    assert options(settings, "bilibili")["proxy"] == "http://bili-proxy.example:8080"
    assert options(settings, "youtube")["proxy"] == "socks5h://yt-proxy.example:1080"
    assert options(Settings(), "bilibili")["proxy"] == ""

    build = Mock(side_effect=TimeoutError)
    monkeypatch.setattr(x, "build_opener", build)
    with pytest.raises(TimeoutError):
        x._fetch_json(x.API, 1, "test", proxy_url=settings.proxy_for("x"))
    proxy_handler, _ = build.call_args.args
    assert proxy_handler.proxies == {"https": "http://x-proxy.example:8080"}

    # Invalid per-platform proxy scheme fails closed as ssrf_blocked.
    bad = Settings(bilibili_proxy="ftp://bad-proxy.example")
    res = bilibili.resolve_bilibili("https://www.bilibili.com/video/av123", settings=bad, ytdlp_extract=lambda *_: {})
    assert not res.ok and res.error.code == "ssrf_blocked"


def test_douyin_per_platform_proxy_does_not_affect_direct_operator_api(monkeypatch):
    client_type = httpx.Client
    used_proxy = []

    def make_client(*, trust_env, proxy=None, **kwargs):
        assert not trust_env
        used_proxy.append(proxy)
        return client_type(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"code": 200, "data": {"aweme_id": "123", "desc": "ok"}})))

    monkeypatch.setattr(httpx, "Client", make_client)
    settings = Settings(douyin_api_base_url="http://127.0.0.1:8000", douyin_proxy="http://dy-proxy.example:8080")
    assert douyin.resolve_douyin("https://www.douyin.com/video/123", settings=settings).ok
    assert used_proxy == [None]
