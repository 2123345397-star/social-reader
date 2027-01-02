import httpx
import pytest

from social_reader import url_guard
from social_reader.url_guard import UrlGuardError, extract_url, is_public_ip, resolve_redirects, validate_url


def public_dns(host: str) -> list[str]:
    return ["93.184.216.34"]


@pytest.mark.parametrize(
    ("share_text", "url"),
    [
        ("7.43 复制打开抖音 https://v.douyin.com/ABC/，观看视频！", "https://v.douyin.com/ABC/"),
        ("看看这条（https://x.com/a/status/1）", "https://x.com/a/status/1"),
        ('"https://x.com/a/status/1"); https://x.com/b/status/2', "https://x.com/a/status/1"),
        ("HTTP://mobile.twitter.com/i/status/1.", "HTTP://mobile.twitter.com/i/status/1"),
    ],
)
def test_extract_url(share_text, url):
    assert extract_url(share_text) == url


def test_extract_rejects_text_without_http_url():
    with pytest.raises(UrlGuardError, match="Provide") as raised:
        extract_url("请打开抖音看看 ftp://douyin.com/")
    assert raised.value.code == "invalid_input"


@pytest.mark.parametrize(
    "host",
    [
        "www.douyin.com", "iesdouyin.com", "mobile.TWITTER.com", "x.com", "api.fxtwitter.com",
        "vxtwitter.com", "fixupx.com", "t.co", "bilibili.com", "b23.tv", "youtube.com", "youtu.be",
        "instagram.com", "www.instagram.com", "instagr.am",
    ],
)
def test_allowlisted_domains(host):
    url = f"https://{host}/post"
    assert validate_url(url, resolver=public_dns) == url


def test_instagram_cdn_domains_in_media_proxy_allowlist():
    assert "cdninstagram.com" in url_guard.MEDIA_PROXY_DOMAINS
    assert "fbcdn.net" in url_guard.MEDIA_PROXY_DOMAINS


@pytest.mark.parametrize(
    ("url", "code"),
    [
        ("ftp://x.com/post", "invalid_input"),
        ("http:///post", "invalid_input"),
        ("https://x.com:99999/post", "invalid_input"),
        ("https://x.com:8443/post", "ssrf_blocked"),
        ("https://user:password@x.com/post", "ssrf_blocked"),
        ("https://[::1]/post", "ssrf_blocked"),
        ("http://127.0.0.1/post", "ssrf_blocked"),
        ("http://93.184.216.34/post", "ssrf_blocked"),
        ("https://x.com.example.org/post", "unsupported_domain"),
        ("https://notx.com/post", "unsupported_domain"),
        ("https://example.org/x.com", "unsupported_domain"),
        ("https://x.com\\@example.org/post", "invalid_input"),
    ],
)
def test_blocks_malformed_or_disallowed_urls(url, code):
    with pytest.raises(UrlGuardError) as raised:
        validate_url(url, resolver=public_dns)
    assert raised.value.code == code


@pytest.mark.parametrize(
    "ip",
    [
        "10.0.0.1", "127.0.0.1", "169.254.169.254", "100.64.0.1", "224.0.0.1",
        "240.0.0.1", "0.0.0.0", "::1", "fe80::1", "::ffff:127.0.0.1", "64:ff9b::7f00:1",
    ],
)
def test_rejects_non_public_address_in_mixed_dns_answers(ip):
    assert not is_public_ip(ip)
    with pytest.raises(UrlGuardError) as raised:
        validate_url("https://x.com/post", resolver=lambda host: [*public_dns(host), ip])
    assert raised.value.code == "ssrf_blocked"


@pytest.mark.parametrize("ip", ["93.184.216.34", "2606:4700:4700::1111", "::ffff:93.184.216.34"])
def test_allows_public_addresses(ip):
    assert is_public_ip(ip)


@pytest.mark.parametrize(
    ("target", "code"),
    [
        ("https://example.org/post", "unsupported_domain"),
        ("http://127.0.0.1/post", "ssrf_blocked"),
        ("//unsafe.x.com/post", "ssrf_blocked"),
    ],
)
def test_redirect_blocks_target_before_contact(target, code):
    requests = []

    def respond(request):
        requests.append(str(request.url))
        return httpx.Response(302, headers={"Location": target})

    def resolver(host):
        return ["::ffff:10.1.0.2"] if host == "unsafe.x.com" else public_dns(host)

    with httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True) as client:
        with pytest.raises(UrlGuardError) as raised:
            resolve_redirects("https://t.co/abc", client=client, resolver=resolver)
    assert raised.value.code == code
    assert requests == ["https://t.co/abc"]


def test_relative_redirect_limit():
    requests = []

    def respond(request):
        requests.append(request.url.path)
        return httpx.Response(302, headers={"Location": f"/{len(requests)}"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(UrlGuardError) as raised:
            resolve_redirects("https://t.co/0", max_redirects=1, client=client, resolver=public_dns)
    assert raised.value.code == "redirect_limit"
    assert requests == ["/0", "/1"]


def test_terminal_post_url_is_available_even_when_the_page_requires_login():
    def respond(request):
        if request.url.host == "t.co":
            return httpx.Response(302, headers={"Location": "https://x.com/a/status/1"})
        return httpx.Response(403)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert resolve_redirects("https://t.co/abc", client=client, resolver=public_dns) == "https://x.com/a/status/1"


@pytest.mark.parametrize("status", [405, 403, 501])
def test_head_falls_back_to_get_without_reading_the_body(status):
    requests = []

    class UnreadBody(httpx.SyncByteStream):
        def __iter__(self):
            pytest.fail("The short-link resolver consumed the response body")

        def close(self):
            requests.append("closed")

    def respond(request):
        requests.append(request.method)
        if request.method == "HEAD":
            return httpx.Response(status)
        return httpx.Response(200, stream=UnreadBody())

    url = "https://t.co/abc"
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert resolve_redirects(url, client=client, resolver=public_dns) == url
    assert requests == ["HEAD", "GET", "closed"]


@pytest.mark.parametrize("address", ["93.184.216.34", "2606:4700:4700::1111"])
def test_default_transport_pins_dns_and_keeps_http_host_and_tls_sni(monkeypatch, address):
    client_type = httpx.Client
    resolved_hosts = []

    def resolver(host):
        resolved_hosts.append(host)
        return [address]

    def respond(request):
        assert request.url.host == address
        assert request.headers["Host"] == "t.co"
        assert request.extensions["sni_hostname"] == "t.co"
        assert request.url.path == "/abc"
        return httpx.Response(200)

    def create_client(*, trust_env):
        assert not trust_env
        return client_type(transport=httpx.MockTransport(respond))

    monkeypatch.setattr(url_guard.httpx, "Client", create_client)
    url = "https://t.co/abc"
    assert resolve_redirects(url, resolver=resolver) == url
    assert resolved_hosts == ["t.co"]


def test_fake_ip_is_blocked_by_default_with_hint_and_opt_in_still_blocks_private_ips():
    with pytest.raises(UrlGuardError) as raised:
        validate_url("https://www.iesdouyin.com/share/video/123/", resolver=lambda _: ["198.18.0.98"])
    assert raised.value.code == "ssrf_blocked"
    assert "SOCIAL_READER_ALLOW_FAKE_IP=1" in raised.value.hint

    assert validate_url(
        "https://www.iesdouyin.com/share/video/123/",
        resolver=lambda _: ["198.18.0.98"],
        allow_fake_ip=True,
    ) == "https://www.iesdouyin.com/share/video/123/"

    for blocked in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "::ffff:127.0.0.1"):
        with pytest.raises(UrlGuardError) as private_err:
            validate_url(
                "https://www.iesdouyin.com/share/video/123/",
                resolver=lambda _: [blocked],
                allow_fake_ip=True,
            )
        assert private_err.value.code == "ssrf_blocked"
        assert "SOCIAL_READER_ALLOW_FAKE_IP" not in private_err.value.message


def test_cdn_https_high_port_is_only_allowed_for_media_downloads(tmp_path):
    with pytest.raises(UrlGuardError) as user_err:
        validate_url("https://www.douyin.com:20443/video/123", resolver=public_dns)
    assert user_err.value.code == "ssrf_blocked"

    seen = []

    def respond(request):
        seen.append((request.url.host, request.url.port, request.headers["Host"], request.extensions["sni_hostname"]))
        return httpx.Response(200, content=b"mp4")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        out = url_guard.guarded_public_media_download(
            "https://edge.jspcdn.cn:20443/clip.mp4",
            tmp_path / "clip.mp4",
            timeout=5,
            max_redirects=2,
            headers={"User-Agent": "test"},
            resolver=public_dns,
            client=client,
        )
    assert out.read_bytes() == b"mp4"
    assert seen == [("93.184.216.34", 20443, "edge.jspcdn.cn:20443", "edge.jspcdn.cn")]


@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError("timed out"),
        ConnectionResetError("reset by peer"),
        ConnectionAbortedError("aborted"),
        BrokenPipeError("broken pipe"),
        url_guard.ssl.SSLEOFError("unexpected eof"),
        httpx.RemoteProtocolError("peer closed connection"),
        httpx.ReadError("read failed"),
        httpx.DecodingError("bad gzip stream"),
        url_guard.http.client.IncompleteRead(b"partial", 404),
        url_guard.http.client.RemoteDisconnected("closed"),
        url_guard.json.JSONDecodeError("Unterminated string", "{", 403),
        url_guard.zlib.error("Error -5 while decompressing"),
        EOFError("truncated stream"),
    ],
)
def test_retry_transient_retries_up_to_three_attempts_and_succeeds(monkeypatch, exc):
    sleeps = []
    monkeypatch.setattr(url_guard, "sleep", sleeps.append)
    attempts = 0

    def flaky():
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise exc
        return "ok"

    assert url_guard.is_transient_error(exc) is True
    assert url_guard._is_transient(exc) is True
    assert url_guard.retry_transient(flaky) == "ok"
    assert attempts == 3
    assert sleeps == [0.4, 1.0]


def test_retry_transient_raises_after_three_attempts(monkeypatch):
    sleeps = []
    monkeypatch.setattr(url_guard, "sleep", sleeps.append)
    attempts = 0

    def always_truncated():
        nonlocal attempts
        attempts += 1
        raise url_guard.http.client.IncompleteRead(b"abc", 100)

    with pytest.raises(url_guard.http.client.IncompleteRead):
        url_guard.retry_transient(always_truncated)
    assert attempts == 3
    assert sleeps == [0.4, 1.0]


@pytest.mark.parametrize(
    "exc",
    [
        url_guard.ssl.SSLCertVerificationError(1, "certificate verify failed"),
        UrlGuardError("ssrf_blocked", "blocked"),
        httpx.HTTPStatusError("404", request=httpx.Request("GET", "https://x.com"), response=httpx.Response(404)),
        httpx.HTTPStatusError("429", request=httpx.Request("GET", "https://x.com"), response=httpx.Response(429)),
        OSError("HTTP 403 Forbidden"),
    ],
)
def test_retry_transient_never_retries_non_transient_or_client_errors(monkeypatch, exc):
    sleeps = []
    monkeypatch.setattr(url_guard, "sleep", sleeps.append)
    attempts = 0

    def failing():
        nonlocal attempts
        attempts += 1
        raise exc

    assert url_guard.is_transient_error(exc) is False
    with pytest.raises(type(exc)):
        url_guard.retry_transient(failing)
    assert attempts == 1
    assert sleeps == []


def test_guarded_public_media_download_retries_transport_error_and_short_content_length(monkeypatch, tmp_path):
    monkeypatch.setattr(url_guard, "sleep", lambda _: None)

    # Case 1: transport error on attempt 1 (verifies _is_transient NameError is fixed)
    calls = 0

    def transport_flaky(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadError("connection dropped")
        return httpx.Response(200, content=b"complete-video", headers={"Content-Length": "14"})

    with httpx.Client(transport=httpx.MockTransport(transport_flaky)) as client:
        out = url_guard.guarded_public_media_download(
            "https://video.twimg.com/clip.mp4",
            tmp_path / "ok.mp4",
            timeout=10,
            max_redirects=2,
            headers={"User-Agent": "test"},
            resolver=public_dns,
            client=client,
        )
    assert out.read_bytes() == b"complete-video"
    assert calls == 2

    # Case 2: truncated body shorter than Content-Length retries and succeeds
    calls2 = 0

    class ShortStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"part"

    def truncated_once(request):
        nonlocal calls2
        calls2 += 1
        if calls2 == 1:
            return httpx.Response(200, headers={"Content-Length": "10"}, stream=ShortStream())
        return httpx.Response(200, content=b"0123456789", headers={"Content-Length": "10"})

    with httpx.Client(transport=httpx.MockTransport(truncated_once)) as client:
        out2 = url_guard.guarded_public_media_download(
            "https://video.twimg.com/clip2.mp4",
            tmp_path / "ok2.mp4",
            timeout=10,
            max_redirects=2,
            headers={"User-Agent": "test"},
            resolver=public_dns,
            client=client,
        )
    assert out2.read_bytes() == b"0123456789"
    assert calls2 == 2

    # Case 3: persistent short Content-Length fails cleanly and removes partial file
    dest3 = tmp_path / "incomplete.mp4"
    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, headers={"Content-Length": "10"}, stream=ShortStream()))
    ) as client:
        with pytest.raises(UrlGuardError) as raised:
            url_guard.guarded_public_media_download(
                "https://video.twimg.com/clip3.mp4",
                dest3,
                timeout=10,
                max_redirects=2,
                headers={"User-Agent": "test"},
                resolver=public_dns,
                client=client,
            )
    assert raised.value.code == "upstream_error"
    assert not dest3.exists()


def test_truncated_download_with_404_byte_count_still_retries(monkeypatch, tmp_path):
    monkeypatch.setattr(url_guard, "sleep", lambda _: None)
    assert url_guard.is_transient_error(
        httpx.RemoteProtocolError("Incomplete media download: received 404 of 1000 bytes.")
    ) is True
    assert url_guard.is_transient_error(
        httpx.RemoteProtocolError("Incomplete media download: received 429 of 1000 bytes.")
    ) is True

    calls = 0

    class Short404Stream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"x" * 404

    def respond(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, headers={"Content-Length": "1000"}, stream=Short404Stream())
        return httpx.Response(200, content=b"y" * 1000, headers={"Content-Length": "1000"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        out = url_guard.guarded_public_media_download(
            "https://video.twimg.com/clip404.mp4",
            tmp_path / "ok404.mp4",
            timeout=10,
            max_redirects=2,
            headers={"User-Agent": "test"},
            resolver=public_dns,
            client=client,
        )
    assert len(out.read_bytes()) == 1000
    assert calls == 2

