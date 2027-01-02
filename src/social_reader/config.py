import math
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__

TRUTHY = {"1", "true", "yes", "on"}
CA_ENV = ("SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")

def _read_env() -> dict[str, str]:
    try:
        lines = Path(".env").read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return {}

    values = {}
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, separator, value = line.removeprefix("export ").partition("=")
        if separator:
            value = value.strip()
            if len(value) >= 2 and value[0] in "\"'" and value[0] == value[-1]:
                value = value[1:-1]
            values[name.strip()] = value
    return values


@dataclass(frozen=True)
class Settings:
    douyin_api_base_url: str | None = None
    douyin_api_token: str | None = None
    timeout_sec: float = 30.0
    total_timeout_sec: float = 90.0
    resolve_timeout_sec: float = 15.0
    subtitles_timeout_sec: float = 20.0
    keyframes_reserve_sec: float | None = None
    preview_max_height: int = 720
    max_download_mb: int = 256
    cloud_mode: bool = False
    max_redirects: int = 5
    user_agent: str = f"social-reader/{__version__}"
    asr_model: str = "tiny"
    asr_device: str = "auto"
    asr_compute_type: str = "int8"
    asr_cpu_threads: int = 0
    asr_max_concurrent: int = 1
    ocr_max_workers: int = 2

    douyin_cookies_file: str | None = None
    x_cookies_file: str | None = None
    bilibili_cookies_file: str | None = None
    youtube_cookies_file: str | None = None
    instagram_cookies_file: str | None = None
    douyin_proxy: str | None = None
    x_proxy: str | None = None
    bilibili_proxy: str | None = None
    youtube_proxy: str | None = None
    instagram_proxy: str | None = None
    ffmpeg_path: str | None = None
    ffprobe_path: str | None = None
    keyframes_dir: str | None = None
    allow_fake_ip: bool = False
    trust_env_proxy: bool = False
    use_system_certs: bool = False
    media_cache_ttl_sec: float = 300.0
    tesseract_path: str | None = None
    searxng_url: str | None = None
    search_api_key: str | None = None
    search_api_provider: str = "tavily"
    douyin_search_path: str = "/api/douyin/search"
    x_search_api_url: str | None = None

    def __post_init__(self) -> None:
        if not math.isfinite(self.media_cache_ttl_sec) or self.media_cache_ttl_sec < 0:
            object.__setattr__(self, "media_cache_ttl_sec", 0.0)
        if self.keyframes_reserve_sec is not None and (
            not math.isfinite(self.keyframes_reserve_sec) or self.keyframes_reserve_sec < 0
        ):
            object.__setattr__(self, "keyframes_reserve_sec", None)
        object.__setattr__(self, "preview_max_height", max(144, min(2160, self.preview_max_height)))
        object.__setattr__(self, "max_download_mb", max(1, min(256, self.max_download_mb)))
        if self.cloud_mode:
            object.__setattr__(self, "trust_env_proxy", True)
            object.__setattr__(self, "use_system_certs", True)
        if not math.isfinite(self.total_timeout_sec) or self.total_timeout_sec <= 0:
            object.__setattr__(self, "total_timeout_sec", 90.0)
        if not math.isfinite(self.resolve_timeout_sec) or self.resolve_timeout_sec <= 0:
            object.__setattr__(self, "resolve_timeout_sec", 15.0)
        if not math.isfinite(self.subtitles_timeout_sec) or self.subtitles_timeout_sec <= 0:
            object.__setattr__(self, "subtitles_timeout_sec", 20.0)
        object.__setattr__(self, "asr_cpu_threads", max(0, int(self.asr_cpu_threads or 0)))
        object.__setattr__(self, "asr_max_concurrent", max(1, min(8, int(self.asr_max_concurrent or 1))))
        object.__setattr__(self, "ocr_max_workers", max(1, min(6, int(self.ocr_max_workers or 2))))
        for attr, env_name in (
            ("douyin_api_base_url", "DOUYIN_API_BASE_URL"),
            ("searxng_url", "SOCIAL_READER_SEARXNG_URL"),
            ("x_search_api_url", "SOCIAL_READER_X_SEARCH_API_URL"),
        ):
            base_url = (getattr(self, attr) or "").strip().rstrip("/") or None
            if base_url:
                try:
                    parts = urlsplit(base_url)
                    if (
                        parts.scheme not in {"http", "https"}
                        or not parts.hostname
                        or parts.port == 0
                        or parts.username is not None
                        or parts.password is not None
                        or parts.query
                        or parts.fragment
                        or any(char.isspace() or ord(char) < 32 or char in "\\?#\x7f" for char in base_url)
                    ):
                        raise ValueError
                except ValueError:
                    raise ValueError(
                        f"{env_name} must be an HTTP(S) base URL without credentials, query, or fragment."
                    ) from None
            object.__setattr__(self, attr, base_url)
        for attr, env_name in (("douyin_api_token", "DOUYIN_API_TOKEN"), ("search_api_key", "SOCIAL_READER_SEARCH_API_KEY")):
            token = (getattr(self, attr) or "").strip() or None
            if token and any(ord(char) < 32 or ord(char) == 127 for char in token):
                raise ValueError(f"{env_name} must not contain control characters.")
            object.__setattr__(self, attr, token)
        search_provider = (self.search_api_provider or "tavily").strip().lower()
        if search_provider not in {"tavily", "serper", "brave", "bing"}:
            raise ValueError("SOCIAL_READER_SEARCH_API_PROVIDER must be one of tavily, serper, brave, bing.")
        object.__setattr__(self, "search_api_provider", search_provider)
        search_path = (self.douyin_search_path or "/api/douyin/search").strip()
        if not search_path.startswith("/") or any(char.isspace() or ord(char) < 32 or char in "\\?#\x7f" for char in search_path):
            raise ValueError("SOCIAL_READER_DOUYIN_SEARCH_PATH must be a valid URL path starting with '/'.")
        object.__setattr__(self, "douyin_search_path", search_path)
        for field in ("douyin_proxy", "x_proxy", "bilibili_proxy", "youtube_proxy", "instagram_proxy"):
            object.__setattr__(self, field, (getattr(self, field) or "").strip() or None)
        timeout = self.timeout_sec if math.isfinite(self.timeout_sec) else 30.0
        object.__setattr__(self, "timeout_sec", max(0.1, timeout))
        object.__setattr__(self, "max_redirects", min(10, max(1, self.max_redirects)))

    @property
    def max_download_bytes(self):
        return self.max_download_mb * 1024 * 1024

    def proxy_for(self, platform: str) -> str | None:
        if platform in {"douyin", "x", "bilibili", "youtube", "instagram"}:
            return getattr(self, f"{platform}_proxy")
        return None

    @classmethod
    def from_env(cls) -> "Settings":
        env = _read_env() | os.environ
        try:
            timeout = float(env.get("SOCIAL_READER_TIMEOUT", "30"))
        except ValueError:
            timeout = 30.0
        try:
            max_redirects = int(env.get("SOCIAL_READER_MAX_REDIRECTS", "5"))
        except ValueError:
            max_redirects = 5
        try:
            ttl = float(env.get("SOCIAL_READER_MEDIA_CACHE_TTL", "300"))
        except ValueError:
            ttl = 0.0
        try:
            total_timeout = float(env.get("SOCIAL_READER_TOTAL_TIMEOUT", "90"))
        except ValueError:
            total_timeout = 90.0
        try:
            resolve_timeout = float(env.get("SOCIAL_READER_RESOLVE_TIMEOUT", "15"))
        except ValueError:
            resolve_timeout = 15.0
        try:
            subtitles_timeout = float(env.get("SOCIAL_READER_SUBTITLES_TIMEOUT", "20"))
        except ValueError:
            subtitles_timeout = 20.0
        try:
            asr_cpu_threads = int(env.get("SOCIAL_READER_ASR_CPU_THREADS", "0"))
        except ValueError:
            asr_cpu_threads = 0
        try:
            asr_max_concurrent = int(env.get("SOCIAL_READER_ASR_MAX_CONCURRENT", "1"))
        except ValueError:
            asr_max_concurrent = 1
        try:
            ocr_max_workers = int(env.get("SOCIAL_READER_OCR_MAX_WORKERS", "2"))
        except ValueError:
            ocr_max_workers = 2
        def numeric(name, cast, default):
            try:
                return cast(env.get("SOCIAL_READER_" + name, ""))
            except ValueError:
                return default

        cert_setting = env.get("SOCIAL_READER_USE_SYSTEM_CERTS", "").strip().lower()
        return cls(
            douyin_api_base_url=env.get("DOUYIN_API_BASE_URL"),
            douyin_api_token=env.get("DOUYIN_API_TOKEN"),
            douyin_cookies_file=env.get("SOCIAL_READER_DOUYIN_COOKIES_FILE") or None,
            x_cookies_file=env.get("SOCIAL_READER_X_COOKIES_FILE") or None,
            bilibili_cookies_file=env.get("SOCIAL_READER_BILIBILI_COOKIES_FILE") or None,
            youtube_cookies_file=env.get("SOCIAL_READER_YOUTUBE_COOKIES_FILE") or None,
            instagram_cookies_file=env.get("SOCIAL_READER_INSTAGRAM_COOKIES_FILE") or None,
            douyin_proxy=env.get("SOCIAL_READER_DOUYIN_PROXY") or None,
            x_proxy=env.get("SOCIAL_READER_X_PROXY") or None,
            bilibili_proxy=env.get("SOCIAL_READER_BILIBILI_PROXY") or None,
            youtube_proxy=env.get("SOCIAL_READER_YOUTUBE_PROXY") or None,
            instagram_proxy=env.get("SOCIAL_READER_INSTAGRAM_PROXY") or None,
            media_cache_ttl_sec=ttl,
            tesseract_path=env.get("SOCIAL_READER_TESSERACT_PATH") or None,
            ffmpeg_path=env.get("SOCIAL_READER_FFMPEG_PATH") or None,
            ffprobe_path=env.get("SOCIAL_READER_FFPROBE_PATH") or None,
            keyframes_dir=env.get("SOCIAL_READER_KEYFRAMES_DIR") or None,
            allow_fake_ip=env.get("SOCIAL_READER_ALLOW_FAKE_IP", "").strip().lower() in TRUTHY,
            trust_env_proxy=env.get("SOCIAL_READER_TRUST_ENV_PROXY", "").strip().lower() in TRUTHY,
            use_system_certs=cert_setting in TRUTHY if cert_setting else any(env.get(key) for key in CA_ENV),
            keyframes_reserve_sec=numeric("KEYFRAMES_RESERVE_SEC", float, None),
            preview_max_height=numeric("PREVIEW_MAX_HEIGHT", int, 720),
            max_download_mb=numeric("MAX_DOWNLOAD_MB", int, 256),
            timeout_sec=timeout,
            total_timeout_sec=total_timeout,
            resolve_timeout_sec=resolve_timeout,
            subtitles_timeout_sec=subtitles_timeout,
            cloud_mode=env.get("SOCIAL_READER_CLOUD", "").strip().lower() in TRUTHY,
            max_redirects=max_redirects,
            asr_model=env.get("SOCIAL_READER_ASR_MODEL") or "tiny",
            asr_device=env.get("SOCIAL_READER_ASR_DEVICE") or "auto",
            asr_compute_type=env.get("SOCIAL_READER_ASR_COMPUTE_TYPE") or "int8",
            asr_cpu_threads=asr_cpu_threads,
            asr_max_concurrent=asr_max_concurrent,
            ocr_max_workers=ocr_max_workers,
            searxng_url=env.get("SOCIAL_READER_SEARXNG_URL") or None,
            search_api_key=env.get("SOCIAL_READER_SEARCH_API_KEY") or None,
            search_api_provider=env.get("SOCIAL_READER_SEARCH_API_PROVIDER") or "tavily",
            douyin_search_path=env.get("SOCIAL_READER_DOUYIN_SEARCH_PATH") or "/api/douyin/search",
            x_search_api_url=env.get("SOCIAL_READER_X_SEARCH_API_URL") or None,
        )
