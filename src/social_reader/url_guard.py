import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import zlib
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager, nullcontext
from ipaddress import IPv6Address, ip_address, ip_network
from pathlib import Path
from time import sleep
from urllib.parse import urljoin, urlsplit
from urllib.request import getproxies_environment, proxy_bypass_environment

import httpx

from ._deadline import HINT, downloaded, remaining, stage_name
from .schemas import ErrorCode, ErrorInfo, Platform

DOMAINS: dict[Platform, tuple[str, ...]] = {
    "douyin": ("douyin.com", "iesdouyin.com"),
    "x": ("x.com", "twitter.com", "fxtwitter.com", "vxtwitter.com", "fixupx.com", "t.co"),
    "bilibili": ("bilibili.com", "b23.tv"),
    "youtube": ("youtube.com", "youtu.be"),
    "instagram": ("instagram.com", "instagr.am"),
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
    def __init__(self, code: ErrorCode, message: str, hint: str | None = None, *, stage=None) -> None:
        self.stage = stage or stage_name.get()
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint


def exception_chain(exc: BaseException) -> Iterator[BaseException]:
    pending = [exc]
    seen = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        info = getattr(current, "exc_info", None)
        for child in (current.__context__, current.__cause__, getattr(current, "reason", None),
                      getattr(current, "cause", None), info[1] if isinstance(info, tuple) and len(info) > 1 else None):
            if isinstance(child, BaseException):
                pending.append(child)


def _safe_reason(exc: BaseException) -> str:
    reason = str(exc) or type(exc).__name__
    reason = re.sub(r"(://)[^/\s?#]*@", r"\1***@", reason)
    reason = re.sub(r"(https?://[^\s?#]+)[?#]\S*", r"\1", reason, flags=re.I)
    # Headers, name/value pairs and Netscape rows can contain arbitrary credentials.
    safe_check = re.sub(r"\b(?:host|port|errno|code|status|timeout)=", "", reason, flags=re.I)
    if re.search(r"cookie|authorization|bearer |header value|=|\t|\\t", safe_check, re.I):
        return type(exc).__name__ + " (sensitive details omitted)"
    return " ".join(reason.split())[:180]


TLS_REASON = re.compile(r"certificate_verify_failed|self[- ]signed certificate|unable to get local issuer certificate|"
                        r"ssl: |tlsv1|handshake failure|TLS CA certificate bundle", re.I)
DNS_REASON = re.compile(r"temporary failure in name resolution|name or service not known|getaddrinfo failed|"
                        r"nodename nor servname|errno (?:-3|-2|11001)\b", re.I)


def is_timeout(causes):
    from requests.exceptions import Timeout as RequestsTimeout

    return any(isinstance(e, (TimeoutError, httpx.TimeoutException, RequestsTimeout, subprocess.TimeoutExpired))
               or re.search(r"\b(?:timed? out|timeout|readtimeout|connecttimeout)\b", str(e), re.I)
               for e in causes) and not any(isinstance(e, ssl.SSLCertVerificationError)
                                            or "certificate_verify_failed" in str(e).lower() for e in causes)


TRANSIENT_ERRORS = (
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
    ssl.SSLEOFError,
    httpx.RemoteProtocolError,
    httpx.ReadError,
    httpx.DecodingError,
    http.client.IncompleteRead,
    http.client.RemoteDisconnected,
    json.JSONDecodeError,
    zlib.error,
    EOFError,
)
RETRY_EXCEPTIONS = (
    OSError,
    httpx.HTTPError,
    http.client.HTTPException,
    json.JSONDecodeError,
    zlib.error,
    EOFError,
)
NON_RETRYABLE_STATUS_CODES = {401, 403, 404, 410, 412, 429}
NON_RETRYABLE_STATUS_RE = re.compile(r"\b(?:401|403|404|410|412|429)\b")
BODY_PARSE_ERRORS = (
    json.JSONDecodeError,
    http.client.IncompleteRead,
    zlib.error,
    EOFError,
    httpx.RemoteProtocolError,
)


def is_transient_error(exc_or_causes: BaseException | Iterable[BaseException]) -> bool:
    causes = list(exception_chain(exc_or_causes)) if isinstance(exc_or_causes, BaseException) else list(exc_or_causes)
    for err in causes:
        if isinstance(err, (ssl.SSLCertVerificationError, UrlGuardError)):
            return False
        if getattr(err, "code", None) in NON_RETRYABLE_STATUS_CODES:
            return False
        if isinstance(err, httpx.HTTPStatusError) and err.response is not None and (
            err.response.status_code in NON_RETRYABLE_STATUS_CODES
        ):
            return False
        message = str(err)
        if "certificate_verify_failed" in message.lower():
            return False
        if not isinstance(err, BODY_PARSE_ERRORS) and NON_RETRYABLE_STATUS_RE.search(message):
            return False
    return is_timeout(causes) or any(isinstance(err, TRANSIENT_ERRORS) for err in causes)


_is_transient = is_transient_error


def retry_transient(request):
    for delay in (0.4, 1.0, None):
        remaining()
        try:
            return request()
        except RETRY_EXCEPTIONS as exc:
            causes = list(exception_chain(exc))
            if delay is None or not is_transient_error(causes):
                raise
            if remaining() <= delay:
                raise
            sleep(delay)


def classify_network_error(exc: BaseException, *, label: str, trust_env_proxy: bool = False,
                           use_system_certs: bool = False) -> ErrorInfo:
    causes = list(exception_chain(exc))
    if is_timeout(causes):
        reason = "subprocess deadline" if isinstance(causes[-1], subprocess.TimeoutExpired) else _safe_reason(causes[-1])
        return ErrorInfo(code="timeout", stage=stage_name.get(), hint=HINT,
                         message=f"{label} timed out: {reason}")
    hint = ""
    if not trust_env_proxy and getproxies_environment().keys() & {"http", "https", "all"}:
        hint = " If this network requires its trusted egress proxy, set SOCIAL_READER_TRUST_ENV_PROXY=1."
    for cause in reversed(causes):
        if isinstance(cause, ssl.SSLError) or TLS_REASON.search(str(cause)):
            action = "Check the trusted CA bundle" if use_system_certs else "Enable the trusted system CA store"
            return ErrorInfo(code="tls_error", message=f"TLS verification failed for {label}: {_safe_reason(cause)}",
                             hint=f"{action} with SOCIAL_READER_USE_SYSTEM_CERTS=1 or SSL_CERT_FILE. "
                                  f"TLS verification remains enabled.{hint}")
    for cause in reversed(causes):
        if isinstance(cause, socket.gaierror) or DNS_REASON.search(str(cause)):
            return ErrorInfo(code="dns_error", message=f"DNS resolution failed for {label}: {_safe_reason(cause)}",
                             hint=f"Check the DNS resolver for this network.{hint}")
    return ErrorInfo(code="upstream_error", message=f"{label} request failed: {_safe_reason(causes[-1])}",
                     hint=f"Check connectivity to the upstream service.{hint}")


def system_ssl_context() -> ssl.SSLContext:
    try:
        context = ssl.create_default_context()
        bundle = os.getenv("SSL_CERT_FILE") or os.getenv("REQUESTS_CA_BUNDLE") or os.getenv("CURL_CA_BUNDLE")
        if bundle:
            if Path(bundle).is_dir():
                context.load_verify_locations(capath=bundle)
            else:
                context.load_verify_locations(cafile=bundle)
        return context
    except (OSError, ValueError):
        raise UrlGuardError("tls_error", "Could not load the configured CA certificates.",
                            "Check SSL_CERT_FILE and the CA store selected by SOCIAL_READER_USE_SYSTEM_CERTS=1. "
                            "TLS verification remains enabled.") from None


def validate_proxy_url(proxy: str, schemes: tuple[str, ...]) -> str:
    try:
        parsed = urlsplit(proxy)
        if (parsed.scheme not in schemes or not parsed.hostname or parsed.port == 0
                or any(char.isspace() or ord(char) < 32 or char in "\\\x7f" for char in proxy)):
            raise ValueError
        httpx.URL(proxy)
    except (ValueError, httpx.InvalidURL):
        raise UrlGuardError("ssrf_blocked", "Configured proxy URL is invalid or uses an unsupported scheme.") from None
    return proxy


def environment_proxy(url: str, schemes: tuple[str, ...]) -> str | None:
    parts = urlsplit(url)
    proxies = getproxies_environment()
    proxy = proxies.get(parts.scheme) or proxies.get("all")
    if not proxy or proxy_bypass_environment(parts.netloc, proxies):
        return None
    return validate_proxy_url(proxy, schemes)


def resolve_proxy(
    url: str,
    schemes: tuple[str, ...],
    *,
    proxy_url: str | None = None,
    trust_env_proxy: bool = False,
) -> str | None:
    if proxy_url:
        return validate_proxy_url(proxy_url, schemes)
    if trust_env_proxy:
        return environment_proxy(url, schemes)
    return None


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


def _public_addresses(host: str, resolver: Resolver | None, *, allow_fake_ip: bool = False,
                      trust_env_proxy: bool = False) -> list[str]:
    try:
        addresses = list((resolver or _resolve_host)(host))
    except OSError as exc:
        err = classify_network_error(exc if isinstance(exc, TimeoutError) else socket.gaierror(str(exc)), label=host, trust_env_proxy=trust_env_proxy)
        raise UrlGuardError(err.code, err.message, err.hint) from None
    if not addresses:
        raise UrlGuardError("dns_error", "The upstream hostname has no addresses.", "Check the DNS resolver.")
    if not all(is_public_ip(address, allow_fake_ip=allow_fake_ip) for address in addresses):
        if not allow_fake_ip and all(is_public_ip(address, allow_fake_ip=True) for address in addresses) and any(
            _is_fake_ip(address) for address in addresses
        ):
            raise UrlGuardError(
                "ssrf_blocked",
                "The hostname resolved to the Fake-IP range (198.18.0.0/15).",
                "Set SOCIAL_READER_ALLOW_FAKE_IP=1 when running behind a trusted Fake-IP TUN or cloud transparent "
                "proxy (198.18.0.0/15); loopback, RFC 1918 private, CGNAT, and cloud metadata (169.254.169.254) "
                "remain blocked.",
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
    proxy_domains: tuple[str, ...] | None = None,
    pin_client: bool = False,
    allow_fake_ip: bool = False,
    allow_https_cdn_ports: bool = False,
    trust_env_proxy: bool = False,
    use_system_certs: bool = False,
    proxy_url: str | None = None,
    content: bytes | None = None,
) -> Iterator[httpx.Response]:
    timeout = remaining(timeout)
    validate_url(url, resolve_dns=False, domains=domains, allow_https_cdn_ports=allow_https_cdn_ports)
    parts = urlsplit(url)
    host = (parts.hostname or "").removesuffix(".")
    port = parts.port
    if (proxy_url or trust_env_proxy) and client is None:
        proxy = resolve_proxy(url, ("http", "https", "socks5", "socks5h"),
                              proxy_url=proxy_url, trust_env_proxy=trust_env_proxy)
        if proxy:
            if proxy_domains and not any(matches_domain(host, domain) for domain in proxy_domains):
                raise UrlGuardError("unsupported_domain", "This media host is outside the proxy CDN allowlist.",
                                    "Use a network with direct DNS pinning to read this rotating CDN host.")
            verify = system_ssl_context() if use_system_certs else httpx.create_ssl_context(trust_env=False)
            try:
                # Select the validated proxy explicitly and disable trust_env so .netrc is not read.
                transport_proxy = httpx.Proxy(proxy, ssl_context=verify) if urlsplit(proxy).scheme == "https" else proxy
                proxied = httpx.Client(trust_env=False, proxy=transport_proxy, verify=verify)
            except ImportError:
                raise UrlGuardError("upstream_error", "SOCKS proxy transport is unavailable.",
                                    "Configure an HTTP(S) egress proxy or provide SOCKS support in the environment.") from None
            with proxied, proxied.stream(method, url, headers=headers, content=content, auth=None, follow_redirects=False,
                                         timeout=timeout) as response:
                yield response
            return
    addresses = _public_addresses(host, resolver, allow_fake_ip=allow_fake_ip, trust_env_proxy=trust_env_proxy)
    if client is not None and not pin_client:
        # A caller-supplied client owns its transport, including test transports.
        with client.stream(
            method, url, headers=headers, content=content, follow_redirects=False, timeout=timeout
        ) as response:
            yield response
        return

    # Connect to the checked address without a second lookup. Keep Host and TLS SNI.
    address = min(addresses, key=lambda value: ":" in value)
    pinned_url = httpx.URL(url).copy_with(host=address)
    default_port = 443 if parts.scheme == "https" else 80
    host_header = f"{host}:{port}" if port and port != default_port else host
    request_headers = {**(headers or {}), "Host": host_header}
    request = httpx.Request(method, pinned_url, headers=request_headers, content=content,
                            extensions={"sni_hostname": host, "timeout": httpx.Timeout(timeout).as_dict()})
    tls_options = {"verify": system_ssl_context()} if client is None and use_system_certs else {}
    with (nullcontext(client) if client is not None else httpx.Client(trust_env=False, **tls_options)) as direct_client:
        with closing(direct_client.send(request, stream=True, auth=None, follow_redirects=False)) as response:
            yield response


def resolve_redirects(
    url: str,
    *,
    max_redirects: int = 5,
    timeout: float = 30.0,
    client: httpx.Client | None = None,
    resolver: Resolver | None = None,
    user_agent: str | None = None,
    domains: tuple[str, ...] | None = None,
    allow_fake_ip: bool = False,
    trust_env_proxy: bool = False,
    use_system_certs: bool = False,
    proxy_url: str | None = None,
) -> str:
    headers = {"User-Agent": user_agent} if user_agent else None

    def request():
        with guarded_stream(
            method, url, timeout=timeout, client=client, resolver=resolver, headers=headers,
            domains=domains, allow_fake_ip=allow_fake_ip,
            trust_env_proxy=trust_env_proxy, use_system_certs=use_system_certs, proxy_url=proxy_url,
        ) as response:
            return response.status_code, response.headers.get("Location")

    for hop in range(max_redirects + 1):
        try:
            for method in ("HEAD", "GET"):
                status, location = retry_transient(request)
                if method == "GET" or status not in {405, 403, 501}:
                    break
        except (httpx.HTTPError, OSError) as exc:
            err = classify_network_error(exc, label="short link", trust_env_proxy=trust_env_proxy,
                                         use_system_certs=use_system_certs)
            raise UrlGuardError(err.code, err.message, err.hint) from None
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

# Direct media requests can pin rotating hosts. Remote DNS requires an independent hostname allowlist.
MEDIA_PROXY_DOMAINS = (
    *(domain for group in DOMAINS.values() for domain in group),
    "twimg.com", "douyinvod.com", "douyinpic.com", "douyincdn.com", "byteimg.com", "pstatp.com",
    "jspcdn.cn", "zjcdn.com", "snssdk.com", "amemv.com",
    "bilivideo.com", "bilivideo.cn", "hdslb.com", "googlevideo.com", "ytimg.com",
    "cdninstagram.com", "fbcdn.net",
)


def guarded_public_media_download(url: str, destination: Path, *, timeout: float, max_redirects: int,
                                  headers: dict[str, str], resolver: Resolver | None = None,
                                  client: httpx.Client | None = None, allow_fake_ip: bool = False,
                                  trust_env_proxy: bool = False, use_system_certs: bool = False,
                                  proxy_url: str | None = None, max_download_bytes: int = MEDIA_LIMIT) -> Path:
    """Download a media URL supplied by the Douyin/X adapter, including rotating CDN hosts."""
    limit = min(MEDIA_LIMIT, max_download_bytes)
    media_headers = {k: v for k, v in headers.items() if k.lower() in {"user-agent", "referer"}}
    max_attempts = 3 if client is None else 2
    for attempt in range(max_attempts):
        cur_url = url
        try:
            for hop in range(max_redirects + 1):
                # Only the platform page is allowlisted. CDN hosts still pass all public URL and DNS checks.
                host = (urlsplit(cur_url).hostname or "").removesuffix(".")
                with guarded_stream("GET", cur_url, domains=(host,), timeout=timeout, resolver=resolver, client=client,
                                    pin_client=True, allow_fake_ip=allow_fake_ip, allow_https_cdn_ports=True,
                                    trust_env_proxy=trust_env_proxy, proxy_domains=MEDIA_PROXY_DOMAINS,
                                    use_system_certs=use_system_certs, proxy_url=proxy_url,
                                    headers={**media_headers, "Accept-Encoding": "identity"}) as response:
                    if response.status_code in REDIRECT_STATUSES:
                        if hop == max_redirects:
                            raise UrlGuardError("redirect_limit", "The media exceeded the redirect limit.")
                        if not (location := response.headers.get("Location")):
                            raise UrlGuardError("upstream_error", "The media redirect has no location.")
                        cur_url = urljoin(cur_url, location)
                        continue
                    if response.status_code in {500, 502, 503, 504} and attempt < max_attempts - 1:
                        delay = (0.4, 1.0)[min(attempt, 1)]
                        if remaining(timeout) > delay + 0.5:
                            sleep(delay)
                            break
                    response.raise_for_status()
                    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                        raise UrlGuardError("upstream_error", "The media response used an unexpected encoding.")
                    expected_length = int(response.headers.get("Content-Length", 0))
                    if expected_length > limit:
                        raise UrlGuardError("too_large", "The video exceeds the configured download limit.",
                                            "Try a lower-resolution stream or a shorter video.")
                    if destination.exists():
                        destination.unlink(missing_ok=True)
                    written = 0
                    with destination.open("xb") as stream:
                        for chunk in response.iter_bytes(chunk_size=64 * 1024):
                            if stream.tell() + len(chunk) > limit:
                                raise UrlGuardError("too_large", "The video exceeds the configured download limit.",
                                                    "Try a lower-resolution stream or a shorter video.")
                            stream.write(chunk)
                            written = stream.tell()
                            downloaded(written)
                    if expected_length > 0 and written < expected_length:
                        raise httpx.RemoteProtocolError(
                            f"Incomplete media download: received {written} of {expected_length} bytes."
                        )
                    return destination
        except UrlGuardError:
            destination.unlink(missing_ok=True)
            raise
        except (httpx.HTTPError, OSError) as exc:
            destination.unlink(missing_ok=True)
            if attempt < max_attempts - 1 and is_transient_error(exc):
                delay = (0.4, 1.0)[min(attempt, 1)]
                if remaining(timeout) > delay + 0.5:
                    sleep(delay)
                    continue
            err = classify_network_error(exc, label="video download", trust_env_proxy=trust_env_proxy,
                                         use_system_certs=use_system_certs)
            raise UrlGuardError(err.code, err.message, err.hint) from None
        except (httpx.InvalidURL, ValueError):
            destination.unlink(missing_ok=True)
            raise UrlGuardError("upstream_error", "Could not download the resolved video.") from None
    raise UrlGuardError("upstream_error", "Could not download the resolved video.")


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
    trust_env_proxy: bool = False, use_system_certs: bool = False,
    proxy_url: str | None = None,
) -> tuple[bytes, str]:
    """Download a public image URL supplied by an adapter with pinned DNS and no cookies."""
    headers = {"User-Agent": user_agent, "Accept": "image/*", "Accept-Encoding": "identity"}
    try:
        for hop in range(max_redirects + 1):
            host = (urlsplit(url).hostname or "").removesuffix(".")
            with guarded_stream("GET", url, domains=(host,), timeout=timeout, resolver=resolver, client=client,
                                pin_client=True, allow_fake_ip=allow_fake_ip, headers=headers,
                                trust_env_proxy=trust_env_proxy, proxy_domains=MEDIA_PROXY_DOMAINS,
                                use_system_certs=use_system_certs, proxy_url=proxy_url) as response:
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
    except (httpx.HTTPError, OSError) as exc:
        err = classify_network_error(exc, label="image download", trust_env_proxy=trust_env_proxy,
                                     use_system_certs=use_system_certs)
        raise UrlGuardError(err.code, err.message, err.hint) from None
    except (httpx.InvalidURL, ValueError):
        raise UrlGuardError("upstream_error", "Could not download the resolved image.") from None
