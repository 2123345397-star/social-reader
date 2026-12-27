import math
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__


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
    timeout_sec: float = 15.0
    max_redirects: int = 5
    user_agent: str = f"social-reader/{__version__}"
    asr_model: str = "small"
    asr_device: str = "auto"
    asr_compute_type: str = "int8"

    douyin_cookies_file: str | None = None
    x_cookies_file: str | None = None
    bilibili_cookies_file: str | None = None
    youtube_cookies_file: str | None = None
    ffmpeg_path: str | None = None
    ffprobe_path: str | None = None
    keyframes_dir: str | None = None
    allow_fake_ip: bool = False

    def __post_init__(self) -> None:
        base_url = (self.douyin_api_base_url or "").strip().rstrip("/") or None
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
                    "DOUYIN_API_BASE_URL must be an HTTP(S) base URL without credentials, query, or fragment."
                ) from None
        object.__setattr__(self, "douyin_api_base_url", base_url)
        timeout = self.timeout_sec if math.isfinite(self.timeout_sec) else 15.0
        object.__setattr__(self, "timeout_sec", max(0.1, timeout))
        object.__setattr__(self, "max_redirects", min(10, max(1, self.max_redirects)))

    @classmethod
    def from_env(cls) -> "Settings":
        env = _read_env() | os.environ
        try:
            timeout = float(env.get("SOCIAL_READER_TIMEOUT", "15"))
        except ValueError:
            timeout = 15.0
        try:
            max_redirects = int(env.get("SOCIAL_READER_MAX_REDIRECTS", "5"))
        except ValueError:
            max_redirects = 5
        return cls(
            douyin_api_base_url=env.get("DOUYIN_API_BASE_URL"),
            douyin_cookies_file=env.get("SOCIAL_READER_DOUYIN_COOKIES_FILE") or None,
            x_cookies_file=env.get("SOCIAL_READER_X_COOKIES_FILE") or None,
            bilibili_cookies_file=env.get("SOCIAL_READER_BILIBILI_COOKIES_FILE") or None,
            youtube_cookies_file=env.get("SOCIAL_READER_YOUTUBE_COOKIES_FILE") or None,
            ffmpeg_path=env.get("SOCIAL_READER_FFMPEG_PATH") or None,
            ffprobe_path=env.get("SOCIAL_READER_FFPROBE_PATH") or None,
            keyframes_dir=env.get("SOCIAL_READER_KEYFRAMES_DIR") or None,
            allow_fake_ip=(env.get("SOCIAL_READER_ALLOW_FAKE_IP") or "").strip().lower() in {"1", "true", "yes", "on"},
            timeout_sec=timeout,
            max_redirects=max_redirects,
            asr_model=env.get("SOCIAL_READER_ASR_MODEL") or "small",
            asr_device=env.get("SOCIAL_READER_ASR_DEVICE") or "auto",
            asr_compute_type=env.get("SOCIAL_READER_ASR_COMPUTE_TYPE") or "int8",
        )
