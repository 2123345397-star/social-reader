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
    ],
)
def test_allowlisted_domains(host):
    url = f"https://{host}/post"
    assert validate_url(url, resolver=public_dns) == url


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
    assert "SOCIAL_READER_ALLOW_FAKE_IP=1" in raised.value.message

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
