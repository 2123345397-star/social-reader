import json
import re
from collections.abc import Callable, Iterator, Sequence
from html import unescape
from time import perf_counter
from urllib.parse import urljoin

import httpx

from .._deadline import remaining
from ..config import Settings
from ..cookies import cookie_header_for
from ..schemas import ErrorInfo, Platform, TranscriptResult, TranscriptSegment
from ..url_guard import REDIRECT_STATUSES, Resolver, UrlGuardError, classify_network_error, guarded_stream, retry_transient, validate_url
from ._fields import items, number, record, text
from ._ytdlp import BILIBILI_LIMIT_HINT

DEFAULT_LANGUAGES = ("en", "zh-Hans", "zh-CN", "zh-Hant", "zh")
SUBTITLE_LIMIT = 4 * 1024 * 1024
SubtitleDownloader = Callable[[str, float], str | bytes]
FORMATS = ("json3", "json", "vtt", "srt")
TIMING = re.compile(r"(?m)^(\S+)[ \t]+-->[ \t]+(\S+)[^\n]*\n(.*?)(?=\n[ \t]*\n|\Z)", re.DOTALL)


def transcript_segments(raw: str | bytes, ext: str) -> list[TranscriptSegment]:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8-sig")
    if ext in {"json", "json3"}:
        payload = record(json.loads(raw.lstrip("\ufeff")))
        if "body" in payload:
            cues = ((row.get("from"), row.get("to"), row.get("content"))
                    for item in items(payload["body"]) if (row := record(item)))
        else:
            cues = (_json3_cue(record(event)) for event in items(payload.get("events")))
    else:
        cues = ((_cue_time(start), _cue_time(end), caption)
                for start, end, caption in TIMING.findall(raw.replace("\r\n", "\n").replace("\r", "\n")))
    segments = []
    for start, end, caption in cues:
        start = number(start)
        end = number(end)
        cleaned = text(unescape(re.sub(r"<[^>]*>", "", caption))) if isinstance(caption, str) else None
        if start is not None and cleaned and (end is None or end >= start):
            segments.append(TranscriptSegment(start_sec=start, end_sec=end, text=cleaned))
    return segments


def _cue_time(value: str) -> float | None:
    if not re.fullmatch(r"(?:[0-9]{2,}:)?[0-5][0-9]:[0-5][0-9][.,][0-9]{3}", value):
        return None
    seconds = 0.0
    for part in value.replace(",", ".").split(":"):
        seconds = seconds * 60 + float(part)
    return seconds


def _json3_cue(event: dict) -> tuple[float | None, float | None, str]:
    caption = "".join(value for segment in items(event.get("segs")) if isinstance(
        value := record(segment).get("utf8"), str,
    ))
    start = number(event.get("tStartMs"))
    duration = number(event.get("dDurationMs"))
    return (
        start / 1000 if start is not None else None,
        (start + duration) / 1000 if start is not None and duration is not None else None,
        caption,
    )


def _download(
    url: str, settings: Settings, domains: tuple[str, ...], headers: dict[str, str],
    client: httpx.Client | None, resolver: Resolver | None, cookie_platform: Platform | None,
    proxy_url: str | None = None,
) -> bytes:
    for _ in range(settings.max_redirects + 1):
        hop_headers = {**headers, "Accept-Encoding": "identity"}
        if cookie_platform and (header := cookie_header_for(url, cookie_platform, settings)):
            hop_headers["Cookie"] = header
        with guarded_stream(
            "GET", url, timeout=remaining(settings.timeout_sec), domains=domains, client=client, resolver=resolver,
            headers=hop_headers, allow_fake_ip=settings.allow_fake_ip,
            trust_env_proxy=settings.trust_env_proxy, use_system_certs=settings.use_system_certs,
            proxy_url=proxy_url,
        ) as response:
            location = response.headers.get("Location")
            if response.status_code in REDIRECT_STATUSES and location:
                url = urljoin(url, location)
                continue
            response.raise_for_status()
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise ValueError("The subtitle response used an unexpected content encoding.")
            body = bytearray()
            for chunk in response.iter_bytes(chunk_size=64 * 1024):
                remaining()
                if len(body) + len(chunk) > SUBTITLE_LIMIT:
                    raise ValueError("The subtitle exceeded 4 MB.")
                body.extend(chunk)
            return bytes(body)
    raise UrlGuardError("redirect_limit", "The subtitle exceeded the redirect limit.")


def _tracks(info: dict, languages: Sequence[str]) -> Iterator[tuple[str, dict]]:
    groups = [record(info.get("subtitles")), record(info.get("automatic_captions"))]
    for key in dict.fromkeys([*(lang.casefold() for lang in languages), None]):
        for group in groups:
            for language, tracks in group.items():
                if isinstance(language, str) and (key is None or language.casefold() == key):
                    for ext in FORMATS:
                        for track in items(tracks):
                            if record(track).get("ext") == ext:
                                yield language, track


def fill_transcript(
    result: TranscriptResult, language: str | None, segments: list[TranscriptSegment],
    *, local: bool = False,
) -> TranscriptResult:
    result.ok = True
    result.error = None
    result.source = "local_asr" if local else "subtitles"
    result.language = language
    result.segments = segments
    result.full_text = " ".join(" ".join(segment.text.split()) for segment in segments)
    return result


def read_tracks(
    result: TranscriptResult, info: dict, languages: Sequence[str], *, settings: Settings,
    domains: tuple[str, ...], headers: dict[str, str], client: httpx.Client | None = None,
    resolver: Resolver | None = None, downloader: SubtitleDownloader | None = None, use_cookie: bool = False,
) -> TranscriptResult:
    result.metadata_duration_sec = number(info.get("duration"))
    error = ErrorInfo(code="no_transcript", message="No usable public subtitles were found.")
    seen = set()
    dl_started = perf_counter()
    try:
        for language, track in _tracks(info, languages):
            if id(track) in seen:
                continue
            seen.add(id(track))
            try:
                remaining()
                raw = track.get("data")
                if not isinstance(raw, (str, bytes)):
                    url = text(track.get("url"))
                    if not url:
                        continue
                    if downloader is None:
                        raw = retry_transient(lambda: _download(
                            url, settings, domains, headers, client, resolver, result.platform if use_cookie else None,
                            proxy_url=settings.proxy_for(result.platform)))
                    else:
                        validate_url(url, domains=domains, resolver=resolver, allow_fake_ip=settings.allow_fake_ip)
                        raw = downloader(url, remaining(settings.timeout_sec))
                if len(raw if isinstance(raw, bytes) else raw.encode()) > SUBTITLE_LIMIT:
                    raise ValueError("The subtitle exceeded 4 MB.")
                if segments := transcript_segments(raw, track["ext"]):
                    return fill_transcript(result, language, segments)
            except UrlGuardError as exc:
                error = ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint, stage=exc.stage)
                if exc.code in {"timeout", "ssrf_blocked"}:
                    break
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if status in {401, 403, 412, 429}:
                    limited = status in {412, 429}
                    error = ErrorInfo(code="rate_limited" if limited else "auth_required",
                                      message=f"The platform denied the subtitle request (HTTP {status}).",
                                      hint=BILIBILI_LIMIT_HINT if limited and result.platform == "bilibili" else None)
                else:
                    error = ErrorInfo(code="upstream_error", message=f"The subtitle request returned HTTP {status}.")
            except (httpx.HTTPError, OSError) as exc:
                error = classify_network_error(exc, label="subtitle", trust_env_proxy=settings.trust_env_proxy,
                                               use_system_certs=settings.use_system_certs)
            except ValueError:
                result.warnings.append(f"Could not read the {language} subtitle track.")
        result.ok = False
        result.error = error
        return result
    finally:
        result.timings_ms["subtitle_download_ms"] = round((perf_counter() - dl_started) * 1000)
