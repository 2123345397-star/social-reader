"""Bounded process-local reuse. Request directories own their links independently."""
import hashlib
import shutil
import time
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

from .url_guard import MEDIA_LIMIT

_lock = Lock()
_root: TemporaryDirectory | None = None
_entries: dict[str, tuple[Path, float, float, float | None]] = {}


def timed(func):
    @wraps(func)
    def run(*args, **kwargs):
        start = time.perf_counter()
        result = func(*args, **kwargs)
        result.timings_ms["total_ms"] = round((time.perf_counter() - start) * 1000)
        meta, actual = result.metadata_duration_sec, result.media_duration_sec
        if meta is not None and actual is not None and abs(meta - actual) >= 1:
            result.warnings.append(f"Metadata duration ({meta:.2f}s) differs from probed media duration ({actual:.2f}s).")
        return result
    return run


@contextmanager
def stage(result, name):
    start = time.perf_counter()
    try:
        yield
    finally:
        result.timings_ms[name] = result.timings_ms.get(name, 0) + round((time.perf_counter() - start) * 1000)


def _link(source: Path, target: Path):
    try:
        target.hardlink_to(source)
    except OSError:
        shutil.copyfile(source, target)


def _key(result, kind, scope):
    return hashlib.sha256(f"{result.canonical_url}\0{kind}\0{result.auth_mode_used}\0{scope}".encode()).hexdigest()


def _sweep(ttl):
    now = time.monotonic()
    for key, (path, created, lifetime, _) in list(_entries.items()):
        if now - created >= min(ttl, lifetime) or not path.is_file():
            path.unlink(missing_ok=True)
            del _entries[key]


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
        with _lock:
            _sweep(ttl)
            for candidate in (kind, "video") if kind != "video" else ("video",):
                key = _key(result, candidate, scope)
                if key in _entries:
                    path, _, _, result.metadata_duration_sec = _entries[key]
                    local = directory / key
                    _link(path, local)
                    return local
    with stage(result, "download_ms"):
        downloaded = download()
        if isinstance(downloaded, tuple):
            path, kind = downloaded
        else:
            path = downloaded
    if not path or not ttl or result.auth_mode_used != initial_auth:
        return path
    size = path.stat().st_size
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
        _entries[key] = target, time.monotonic(), ttl, result.metadata_duration_sec
    return path
