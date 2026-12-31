"""Bounded process-local reuse. Request directories own their links independently."""
import hashlib
import os
import shutil
import subprocess
import time
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from functools import wraps
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

from ._deadline import budget, current, operation, progress, timeout_error
from .config import Settings
from .schemas import ResolveResult, SearchResult
from .url_guard import MEDIA_LIMIT, UrlGuardError

_lock = Lock()
_root: TemporaryDirectory | None = None
_entries: dict[str, tuple[Path, float, float, float | None, int | None, int | None]] = {}
_lookups = {}


def _scope(settings, platform):
    env = tuple(sorted((k, v) for k, v in os.environ.items()
                       if (settings.trust_env_proxy and k.lower().endswith("_proxy"))
                       or k in {"SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"}))
    return (platform, settings.proxy_for(platform), settings.trust_env_proxy, settings.allow_fake_ip,
            settings.use_system_certs, settings.max_redirects, settings.user_agent,
            settings.douyin_api_base_url, settings.douyin_api_token, env)


def _lookup_key(kind, url, settings, platform):
    preview = (settings.preview_max_height, settings.max_download_mb) if kind == "post" and platform == "douyin" else None
    return hashlib.sha256(repr((kind, url, _scope(settings, platform), preview)).encode()).digest()


def peek_lookup(kind, url, settings, platform):
    ttl = settings.media_cache_ttl_sec
    if not ttl:
        return None
    key = _lookup_key(kind, url, settings, platform)
    with _lock:
        if key in _lookups:
            created, lifetime, value = _lookups[key]
            if time.monotonic() - created < min(ttl, lifetime):
                return deepcopy(value)
            del _lookups[key]
    return None


def has_cached_lookup(kind, url, settings, platform) -> bool:
    return peek_lookup(kind, url, settings, platform) is not None


def remember_lookup(kind, url, settings, platform, value, *, max_ttl: float | None = None):
    ttl = settings.media_cache_ttl_sec
    if not ttl or value is None:
        return
    if max_ttl is not None:
        ttl = min(ttl, max_ttl)
    key = _lookup_key(kind, url, settings, platform)
    with _lock:
        if len(_lookups) >= 64:
            del _lookups[next(iter(_lookups))]
        _lookups[key] = time.monotonic(), ttl, deepcopy(value)


def cached_lookup(kind, url, settings, platform, load, *, enabled=True):
    """Public lookups only. Never share authenticated responses or mutable results."""
    ttl = settings.media_cache_ttl_sec
    if not ttl or not enabled:
        return load()
    cached = peek_lookup(kind, url, settings, platform)
    if cached is not None:
        return cached
    value = load()
    if isinstance(value, tuple):
        if value[0] != 200 or not value[1]:
            return value
    elif not isinstance(value, str) and not value.ok:
        return value
    remember_lookup(kind, url, settings, platform, value)
    return value


def short_link(url, platform, settings, client, resolver, follow, domains=None, *, use_byo_cookie=False):
    def load():
        return follow(url, max_redirects=settings.max_redirects, timeout=settings.timeout_sec,
                      client=client, resolver=resolver, user_agent=settings.user_agent, domains=domains,
                      allow_fake_ip=settings.allow_fake_ip, trust_env_proxy=settings.trust_env_proxy,
                      use_system_certs=settings.use_system_certs, proxy_url=settings.proxy_for(platform))

    return cached_lookup("redirect", url, settings, platform, load,
                         enabled=client is None and resolver is None and not use_byo_cookie)


def timed(func):
    @wraps(func)
    def run(*args, **kwargs):
        start = time.perf_counter()
        if not current.get():
            try:
                kwargs["settings"] = kwargs.get("settings") or Settings.from_env()
            except (ValueError, OSError):
                return func(*args, **kwargs)
        scope = nullcontext() if current.get() else budget(kwargs["settings"].total_timeout_sec)
        with scope:
            result = func(*args, **kwargs)
            label = next(reversed(result.timings_ms), "resolve").removesuffix("_ms")
            if current.get().expired() and not (result.error and result.error.code == "timeout"):
                if isinstance(result, SearchResult) and result.ok and result.hits:
                    result.partial_success = True
                    result.status = "partial_success"
                else:
                    result.ok, result.error = False, timeout_error(label)
                    if isinstance(result, SearchResult):
                        result.status = "timeout"
            if result.error and result.error.code == "timeout" and not result.error.stage:
                result.error.stage = label
        result.timings_ms["total_ms"] = round((time.perf_counter() - start) * 1000)
        if isinstance(result, ResolveResult):
            result.timings_ms["resolve_ms"] = result.timings_ms["total_ms"]
            return result
        if not hasattr(result, "metadata_duration_sec"):
            return result
        meta, actual = result.metadata_duration_sec, result.media_duration_sec
        if meta is not None and actual is not None and abs(meta - actual) >= 1:
            result.warnings.append(f"Metadata duration ({meta:.2f}s) differs from probed media duration ({actual:.2f}s).")
        return result
    return run


@contextmanager
def stage(result, name, *, emit_progress: bool = True):
    start = time.perf_counter()
    label = name.removesuffix("_ms")
    if emit_progress:
        progress(f"{label} start")
    try:
        with operation(label):
            yield
    except (TimeoutError, subprocess.TimeoutExpired) as exc:
        error = timeout_error(label)
        raise UrlGuardError(error.code, error.message, error.hint, stage=label) from exc
    finally:
        elapsed = round((time.perf_counter() - start) * 1000)
        result.timings_ms[name] = result.timings_ms.get(name, 0) + elapsed
        if emit_progress:
            progress(f"{label} done {elapsed}ms")


def _link(source: Path, target: Path):
    try:
        target.hardlink_to(source)
    except OSError:
        shutil.copyfile(source, target)


def _key(result, kind, scope):
    return hashlib.sha256(f"{result.canonical_url}\0{kind}\0{result.auth_mode_used}\0{scope}".encode()).hexdigest()


def _sweep(ttl):
    now = time.monotonic()
    for key, (path, created, lifetime, *_) in list(_entries.items()):
        if now - created >= min(ttl, lifetime) or not path.is_file():
            path.unlink(missing_ok=True)
            del _entries[key]


def _stream_label(kind: str) -> str:
    return {"video": "muxed", "audio": "audio_only", "frames": "video_only"}.get(kind, "unknown")


def has_cached_media(result, settings, kind) -> bool:
    ttl = settings.media_cache_ttl_sec
    if not ttl:
        return False
    initial_auth = result.auth_mode_used
    scope = ""
    if initial_auth == "byo_cookie":
        jar = getattr(settings, f"{result.platform}_cookies_file", None)
        if not jar:
            return False
        source = Path(jar).expanduser().resolve()
        scope = f"{source}:{source.stat().st_mtime_ns}"
    full_scope = (_scope(settings, result.platform), settings.preview_max_height, settings.max_download_mb, scope)
    with _lock:
        _sweep(ttl)
        for candidate in (kind, "video") if kind != "video" else ("video",):
            if _key(result, candidate, full_scope) in _entries:
                return True
    return False


def cached_media(result, settings, directory, kind, download, *, enabled=True):
    """Never cache request options or credentials. Partition BYO media by source jar revision."""
    global _root
    ttl = settings.media_cache_ttl_sec if enabled else 0
    initial_auth = result.auth_mode_used
    scope = ""
    if ttl and initial_auth == "byo_cookie":
        jar = getattr(settings, f"{result.platform}_cookies_file", None)
        if not jar:
            ttl = 0
        else:
            source = Path(jar).expanduser().resolve()
            scope = f"{source}:{source.stat().st_mtime_ns}"
    if ttl:
        scope = (_scope(settings, result.platform), settings.preview_max_height, settings.max_download_mb, scope)
        with _lock:
            _sweep(ttl)
            for candidate in (kind, "video") if kind != "video" else ("video",):
                key = _key(result, candidate, scope)
                if key in _entries:
                    path, _, _, result.metadata_duration_sec, result.media_width, result.media_height = _entries[key]
                    local = directory / key
                    _link(path, local)
                    result.media_cache_hit = True
                    result.cache_kind = candidate
                    result.download_count = 0
                    result.downloaded_bytes = 0
                    result.media_stream_kind = _stream_label(candidate)
                    return local
    before = result.timings_ms.get("resolve_ms", 0)
    try:
        with stage(result, "download_ms"):
            downloaded = download()
    finally:
        elapsed = result.timings_ms.get("resolve_ms", 0) - before
        result.timings_ms["download_ms"] = max(0, result.timings_ms["download_ms"] - elapsed)
    if isinstance(downloaded, tuple):
        path, kind = downloaded
    else:
        path = downloaded
    if not path:
        return path
    if isinstance(path, Path) and path.is_file():
        size = path.stat().st_size
        result.media_cache_hit = False
        result.cache_kind = kind
        result.download_count = (result.download_count or 0) + 1
        result.downloaded_bytes = (result.downloaded_bytes or 0) + size
        result.media_stream_kind = _stream_label(kind)
        progress(f"download done {size} bytes")
    else:
        size = 0
    if not ttl or result.auth_mode_used != initial_auth or not isinstance(path, Path):
        return path
    if not 0 < size <= MEDIA_LIMIT:
        raise OSError("Downloaded media exceeds the cache limit.")
    with _lock:
        _sweep(ttl)
        key = _key(result, kind, scope)
        if key in _entries:
            return path
        while len(_entries) >= 4 or size + sum(entry[0].stat().st_size for entry in _entries.values()) > MEDIA_LIMIT:
            oldest = next(iter(_entries))
            _entries[oldest][0].unlink(missing_ok=True)
            del _entries[oldest]
        if _root is None:
            _root = TemporaryDirectory(prefix="social-reader-media-cache-")
        target = Path(_root.name) / key
        _link(path, target)
        _entries[key] = target, time.monotonic(), ttl, result.metadata_duration_sec, result.media_width, result.media_height
    return path
