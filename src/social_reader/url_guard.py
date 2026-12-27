import re
import socket
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager, nullcontext
from ipaddress import IPv6Address, ip_address, ip_network
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from .schemas import ErrorCode, Platform

DOMAINS: dict[Platform, tuple[str, ...]] = {
    "douyin": ("douyin.com", "iesdouyin.com"),
    "x": ("x.com", "twitter.com", "fxtwitter.com", "vxtwitter.com", "fixupx.com", "t.co"),
    "bilibili": ("bilibili.com", "b23.tv"),
    "youtube": ("youtube.com", "youtu.be"),
}
Resolver = Callable[[str], Iterable[str]]
URL_PATTERN = re.compile(r"""https?://[^\s<>"'“”‘’，。！？]+""", re.IGNORECASE)
TRAILING_PUNCTUATION = """，。！？）】》」』)]}>”’'",.;"""
HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
IPV6_TRANSITION_NETWORKS = tuple(
    ip_network(network) for network in ("64:ff9b::/96", "64:ff9b:1::/48", "2001::/32", "2002::/16")
)
FAKE_IP_NETWORK = ip_network("198.18.0.0/15")


class UrlGuardError(Exception):
    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def extract_url(url_or_text: str) -> str:
    match = URL_PATTERN.search(url_or_text)
    if match is None:
        raise UrlGuardError("invalid_input", "Provide an HTTP(S) link or share text containing one.")
    return match.group().rstrip(TRAILING_PUNCTUATION)


def matches_domain(host: str, domain: str) -> bool:
    return host == domain or host.endswith(f".{domain}")


def _is_fake_ip(ip_str: str) -> bool:
    try:
        ip = ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(ip, IPv6Address):
        if ip.scope_id or ip.ipv4_mapped is None:
            return False
        ip = ip.ipv4_mapped
    return ip in FAKE_IP_NETWORK


def is_public_ip(ip_str: str, *, allow_fake_ip: bool = False) -> bool:
    try:
        ip = ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(ip, IPv6Address):
        if ip.scope_id:
            return False
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip.is_site_local or any(ip in net for net in IPV6_TRANSITION_NETWORKS):
            return False
    if allow_fake_ip and ip in FAKE_IP_NETWORK:
        return True
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def _resolve_host(host: str) -> Iterable[str]:
    return (address[0] for *_, address in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM))


def _public_addresses(host: str, resolver: Resolver | None, *, allow_fake_ip: bool = False) -> list[str]:
    try:
        addresses = list((resolver or _resolve_host)(host))
    except OSError:
        raise UrlGuardError("upstream_error", "Could not resolve the upstream hostname.") from None
    if not addresses:
        raise UrlGuardError("upstream_error", "The upstream hostname has no addresses.")
    if not all(is_public_ip(address, allow_fake_ip=allow_fake_ip) for address in addresses):
        if not allow_fake_ip and all(is_public_ip(address, allow_fake_ip=True) for address in addresses) and any(
            _is_fake_ip(address) for address in addresses
        ):
            raise UrlGuardError(
                "ssrf_blocked",
                "The hostname resolved to 198.18.0.0/15 (local TUN/Fake-IP range). "
                "Bypass Fake-IP for supported domains or set SOCIAL_READER_ALLOW_FAKE_IP=1 on trusted local desktops.",
            )
        raise UrlGuardError("ssrf_blocked", "The hostname resolved to a non-public address.")
    return addresses


def validate_url(
    url: str, *, resolve_dns: bool = True, resolver: Resolver | None = None,
    domains: tuple[str, ...] | None = None, allow_fake_ip: bool = False,
    allow_https_cdn_ports: bool = False,
) -> str:
    if any(char.isspace() or ord(char) < 32 or char in "\\\x7f" for char in url):
        raise UrlGuardError("invalid_input", "The URL contains invalid characters.")
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").removesuffix(".")
        port = parts.port
    except ValueError:
        raise UrlGuardError("invalid_input", "The URL is malformed.") from None

    if parts.scheme not in {"http", "https"} or not host:
        raise UrlGuardError("invalid_input", "The URL must use HTTP(S) and contain a hostname.")
    if parts.username is not None or parts.password is not None:
        raise UrlGuardError("ssrf_blocked", "Credentials in URLs are blocked.")
    try:
        ip_address(host)
    except ValueError:
        pass
    else:
        raise UrlGuardError("ssrf_blocked", "Literal IP addresses are blocked.")
    if len(host) > 253 or not all(HOST_LABEL.fullmatch(label) for label in host.split(".")):
        raise UrlGuardError("invalid_input", "The URL hostname is malformed.")
    allowed_domains = domains if domains is not None else tuple(domain for group in DOMAINS.values() for domain in group)
    if not any(matches_domain(host, domain) for domain in allowed_domains):
        raise UrlGuardError("unsupported_domain", "The link host is outside the supported domains.")
    default_port = 443 if parts.scheme == "https" else 80
    allowed_port = port in (None, default_port) or (
        allow_https_cdn_ports and parts.scheme == "https" and port is not None and 1024 <= port <= 65535 and port % 1000 == 443
    )
    if not allowed_port:
        raise UrlGuardError("ssrf_blocked", "Only the standard HTTP and HTTPS ports are allowed.")
    if resolve_dns:
        _public_addresses(host, resolver, allow_fake_ip=allow_fake_ip)
    return url


@contextmanager
def guarded_stream(
    method: str,
    url: str,
    *,
    timeout: float,
    client: httpx.Client | None = None,
    resolver: Resolver | None = None,
    headers: dict[str, str] | None = None,
    domains: tuple[str, ...] | None = None,
    pin_client: bool = False,
    allow_fake_ip: bool = False,
    allow_https_cdn_ports: bool = False,
) -> Iterator[httpx.Response]:
    validate_url(url, resolve_dns=False, domains=domains, allow_https_cdn_ports=allow_https_cdn_ports)
    parts = urlsplit(url)
    host = (parts.hostname or "").removesuffix(".")
    port = parts.port
    addresses = _public_addresses(host, resolver, allow_fake_ip=allow_fake_ip)
    if client is not None and not pin_client:
        # A caller-supplied client owns its transport, including test transports.
        with client.stream(
            method, url, headers=headers, follow_redirects=False, timeout=timeout
        ) as response:
            yield response
        return

    # Connect to the checked address without a second lookup. Keep Host and TLS SNI.
    address = min(addresses, key=lambda value: ":" in value)
    pinned_url = httpx.URL(url).copy_with(host=address)
    default_port = 443 if parts.scheme == "https" else 80
    host_header = f"{host}:{port}" if port and port != default_port else host
    request_headers = {**(headers or {}), "Host": host_header}
    request = httpx.Request(method, pinned_url, headers=request_headers,
                            extensions={"sni_hostname": host, "timeout": httpx.Timeout(timeout).as_dict()})
    with (nullcontext(client) if client is not None else httpx.Client(trust_env=False)) as direct_client:
        with closing(direct_client.send(request, stream=True, auth=None, follow_redirects=False)) as response:
            yield response


def resolve_redirects(
    url: str,
    *,
    max_redirects: int = 5,
    timeout: float = 15.0,
    client: httpx.Client | None = None,
    resolver: Resolver | None = None,
    user_agent: str | None = None,
    domains: tuple[str, ...] | None = None,
    allow_fake_ip: bool = False,
) -> str:
    headers = {"User-Agent": user_agent} if user_agent else None
    for hop in range(max_redirects + 1):
        try:
            for method in ("HEAD", "GET"):
                with guarded_stream(
                    method, url, timeout=timeout, client=client, resolver=resolver, headers=headers,
                    domains=domains, allow_fake_ip=allow_fake_ip,
                ) as response:
                    status = response.status_code
                    location = response.headers.get("Location")
                if method == "GET" or status not in {405, 403, 501}:
                    break
        except httpx.HTTPError:
            raise UrlGuardError("upstream_error", "Could not resolve the short link.") from None
        if status not in REDIRECT_STATUSES:
            # A post URL can still supply an ID when its public page requires login.
            return url
        if not location:
            raise UrlGuardError("upstream_error", "A redirect response did not include a location.")
        if hop == max_redirects:
            raise UrlGuardError("redirect_limit", "The link exceeded the redirect limit.")
        try:
            url = urljoin(url, location)
        except ValueError:
            raise UrlGuardError("invalid_input", "The redirect target is malformed.") from None
    raise UrlGuardError("redirect_limit", "The link exceeded the redirect limit.")


MEDIA_LIMIT = 256 * 1024 * 1024


def guarded_public_media_download(url: str, destination: Path, *, timeout: float, max_redirects: int,
                                  headers: dict[str, str], resolver: Resolver | None = None,
                                  client: httpx.Client | None = None, allow_fake_ip: bool = False) -> Path:
    """Download a media URL supplied by the Douyin adapter, including rotating CDN hosts."""
    media_headers = {k: v for k, v in headers.items() if k.lower() in {"user-agent", "referer"}}
    try:
        for hop in range(max_redirects + 1):
            # Only the platform page is allowlisted. CDN hosts still pass all public URL and DNS checks.
            host = (urlsplit(url).hostname or "").removesuffix(".")
            with guarded_stream("GET", url, domains=(host,), timeout=timeout, resolver=resolver, client=client,
                                pin_client=True, allow_fake_ip=allow_fake_ip, allow_https_cdn_ports=True,
                                headers={**media_headers, "Accept-Encoding": "identity"}) as response:
                if response.status_code in REDIRECT_STATUSES:
                    if hop == max_redirects:
                        raise UrlGuardError("redirect_limit", "The media exceeded the redirect limit.")
                    if not (location := response.headers.get("Location")):
                        raise UrlGuardError("upstream_error", "The media redirect has no location.")
                    url = urljoin(url, location)
                    continue
                response.raise_for_status()
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise UrlGuardError("upstream_error", "The media response used an unexpected encoding.")
                if int(response.headers.get("Content-Length", 0)) > MEDIA_LIMIT:
                    raise UrlGuardError("upstream_error", "The video exceeds the 256 MB download limit.")
                with destination.open("xb") as stream:
                    for chunk in response.iter_bytes(chunk_size=64 * 1024):
                        if stream.tell() + len(chunk) > MEDIA_LIMIT:
                            raise UrlGuardError("upstream_error", "The video exceeds the 256 MB download limit.")
                        stream.write(chunk)
                return destination
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        raise UrlGuardError("upstream_error", "Could not download the resolved video.") from None


IMAGE_LIMIT = 4 * 1024 * 1024


def _image_mime(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return None


def guarded_public_image_bytes(
    url: str, *, timeout: float, max_redirects: int, user_agent: str,
    resolver: Resolver | None = None, client: httpx.Client | None = None,
    allow_fake_ip: bool = False, max_bytes: int = IMAGE_LIMIT,
) -> tuple[bytes, str]:
    """Download a public image URL supplied by an adapter with pinned DNS and no cookies."""
    headers = {"User-Agent": user_agent, "Accept": "image/*", "Accept-Encoding": "identity"}
    try:
        for hop in range(max_redirects + 1):
            host = (urlsplit(url).hostname or "").removesuffix(".")
            with guarded_stream("GET", url, domains=(host,), timeout=timeout, resolver=resolver, client=client,
                                pin_client=True, allow_fake_ip=allow_fake_ip, headers=headers) as response:
                if response.status_code in REDIRECT_STATUSES:
                    if hop == max_redirects:
                        raise UrlGuardError("redirect_limit", "The image exceeded the redirect limit.")
                    if not (location := response.headers.get("Location")):
                        raise UrlGuardError("upstream_error", "The image redirect has no location.")
                    url = urljoin(url, location)
                    continue
                response.raise_for_status()
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise UrlGuardError("upstream_error", "The image response used an unexpected encoding.")
                if int(response.headers.get("Content-Length", 0)) > max_bytes:
                    raise UrlGuardError("upstream_error", "The image exceeds the 4 MB download limit.")
                body = bytearray()
                for chunk in response.iter_bytes(chunk_size=64 * 1024):
                    if len(body) + len(chunk) > max_bytes:
                        raise UrlGuardError("upstream_error", "The image exceeds the 4 MB download limit.")
                    body.extend(chunk)
                raw = bytes(body)
                mime = _image_mime(raw)
                if not mime:
                    raise UrlGuardError("upstream_error", "The downloaded image format is unsupported.")
                return raw, mime
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        raise UrlGuardError("upstream_error", "Could not download the resolved image.") from None
