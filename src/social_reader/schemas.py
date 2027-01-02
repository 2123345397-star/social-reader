import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

_URL_RE = re.compile(r"https?://\S+", re.I)
_TAG_OR_MENTION_RE = re.compile(r"^(?:[@#][\w.-]+|\s)+$")
_WORD_OR_CJK_RE = re.compile(r"[A-Za-z0-9\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")

Platform = Literal["douyin", "x", "bilibili", "youtube", "instagram", "unknown"]
KeyframePlatform = Platform | Literal["local"]
SearchPlatform = Literal["douyin", "x", "youtube", "instagram"]
SearchProvider = Literal["auto", "youtube", "searxng", "api", "bing", "ddg", "sidecar"]
SearchMediaType = Literal["any", "video", "image", "text"]
SearchStatus = Literal["ok", "partial_success", "no_results", "no_upstream_coverage", "provider_blocked", "invalid_input", "timeout"]
ErrorCode = Literal[
    "invalid_input",
    "unsupported_domain",
    "ssrf_blocked",
    "redirect_limit",
    "not_found",
    "auth_required",
    "rate_limited",
    "upstream_error",
    "dns_error",
    "tls_error",
    "timeout",
    "not_implemented_phase",
    "no_transcript",
    "asr_unavailable",
    "ffmpeg_unavailable",
    "too_large",
]


class _Model(BaseModel):
    # Most CLI calls instantiate only one family of results.
    model_config = ConfigDict(defer_build=True)


class Author(_Model):
    name: str | None = None
    handle: str | None = None
    id: str | None = None
    url: str | None = None


class MediaItem(_Model):
    type: Literal["video", "image", "audio", "unknown"]
    url: str
    cover_url: str | None = None
    alt_text: str | None = None
    width: int | None = None
    height: int | None = None
    duration_sec: float | None = None
    duration_source: Literal["metadata", "media_probe"] | None = None

    def model_dump(self, **kwargs):
        # Preserve the standalone Python mapping used by existing adapter clients.
        # JSON serialization and nested ResolveResult dumps include provenance.
        if not kwargs:
            kwargs["exclude"] = {"duration_source"}
        return super().model_dump(**kwargs)


class ErrorInfo(_Model):
    stage: str | None = None
    code: ErrorCode
    message: str
    hint: str | None = None


class ResolveResult(_Model):
    timings_ms: dict[str, int] = Field(default_factory=dict)
    ok: bool = True
    platform: Platform
    id: str | None = None
    canonical_url: str | None = None
    title: str | None = None
    display_title: str | None = None
    display_title_source: Literal["title", "text_content", "placeholder"] | None = None
    media_status: Literal["confirmed_av", "confirmed_non_av", "unknown"] = "unknown"
    author: Author | None = None
    published_at: str | None = None
    text_content: str = ""
    tags: list[str] = Field(default_factory=list)
    public_metrics: dict[str, int] = Field(default_factory=dict)
    media_urls: list[MediaItem] = Field(default_factory=list)
    auth_mode_used: Literal["no_login", "byo_cookie"] = "no_login"
    warnings: list[str] = Field(default_factory=list)
    error: ErrorInfo | None = None

    @model_validator(mode="after")
    def _fill_display_title(self) -> "ResolveResult":
        if self.media_status == "unknown" and any(m.type in {"video", "audio"} for m in self.media_urls):
            self.media_status = "confirmed_av"
        if self.display_title is None:
            if self.title:
                self.display_title = self.title
                self.display_title_source = "title"
            else:
                candidate = self._derive_display_title()
                if candidate:
                    self.display_title = candidate
        return self

    def _derive_display_title(self) -> str | None:
        for raw_line in self.text_content.splitlines():
            cleaned = _URL_RE.sub("", raw_line).strip()
            cleaned = re.sub(r"\s+", " ", cleaned).strip(" -|:;,.·•")
            if not cleaned or _TAG_OR_MENTION_RE.fullmatch(cleaned):
                continue
            if not _WORD_OR_CJK_RE.search(cleaned):
                continue
            self.display_title_source = "text_content"
            return cleaned if len(cleaned) <= 120 else cleaned[:117].rstrip() + "..."
        if self.ok and (self.author or self.media_urls or self.published_at):
            who = (self.author.name or (f"@{self.author.handle}" if self.author.handle else None)) if self.author else None
            kind = ("video" if any(m.type == "video" for m in self.media_urls) else
                    "image" if any(m.type == "image" for m in self.media_urls) else "post")
            date = self.published_at[:10] if self.published_at and len(self.published_at) >= 10 else None
            parts = [p for p in (who, f"{self.platform} {kind}", date) if p]
            if parts:
                self.display_title_source = "placeholder"
                return " - ".join(parts)
        return None


class TranscriptSegment(_Model):
    start_sec: float
    end_sec: float | None = None
    text: str


class MediaResult(_Model):
    duration_sec: float | None = None
    metadata_duration_sec: float | None = None
    media_duration_sec: float | None = None
    media_cache_hit: bool | None = None
    negative_cache_hit: bool | None = None
    cache_kind: str | None = None
    download_count: int | None = None
    downloaded_bytes: int | None = None
    media_width: int | None = None
    media_height: int | None = None
    media_stream_kind: Literal["muxed", "audio_only", "video_only", "unknown"] | None = None
    timeout_stage: str | None = None
    timings_ms: dict[str, int] = Field(default_factory=dict)


class TranscriptResult(MediaResult):
    subtitle_status: str = "skipped"
    asr_status: str = "skipped"
    ok: bool = True
    platform: KeyframePlatform
    id: str | None = None
    canonical_url: str | None = None
    source: Literal["subtitles", "local_asr", "none"] = "none"
    language: str | None = None
    full_text: str = ""
    segments: list[TranscriptSegment] = Field(default_factory=list)
    asr_metrics: dict[str, Any] | None = None
    auth_mode_used: Literal["no_login", "byo_cookie"] = "no_login"
    warnings: list[str] = Field(default_factory=list)
    error: ErrorInfo | None = None


class KeyframeItem(_Model):
    ocr_text: str | None = None
    ocr_confidence: float | None = None
    ocr_quality: Literal["high", "medium", "low", "noisy", "none"] | None = None
    ocr_region: str | None = None
    index: int = Field(ge=1)
    timestamp_sec: float | None = None
    path: str
    mime_type: Literal["image/jpeg"] = "image/jpeg"
    width: int | None = None
    height: int | None = None
    size_bytes: int


class KeyframeResult(MediaResult):
    ocr_quality: Literal["high", "medium", "low", "noisy", "none", "unavailable"] | None = None
    ocr_metrics: dict[str, Any] | None = None
    ocr_raw_text: str | None = None
    ok: bool = True
    platform: KeyframePlatform = "unknown"
    id: str | None = None
    canonical_url: str | None = None
    source_type: Literal["url", "local_file", "unknown"] = "unknown"
    ocr_text: str | None = None
    output_dir: str | None = None
    contact_sheet_path: str | None = None
    frames: list[KeyframeItem] = Field(default_factory=list)
    auth_mode_used: Literal["no_login", "byo_cookie"] = "no_login"
    warnings: list[str] = Field(default_factory=list)
    error: ErrorInfo | None = None


class SyncEvent(_Model):
    cut_sec: float
    nearest_beat_sec: float | None = None
    offset_sec: float | None = None
    on_beat: bool = False


class AudioAnalysis(_Model):
    estimated_bpm: float | None = None
    rms_db: float | None = None
    peak_db: float | None = None
    silent_ratio: float | None = None
    beat_count: int = 0
    scene_cut_count: int = 0
    beat_timestamps_sec: list[float] = Field(default_factory=list)
    scene_cut_timestamps_sec: list[float] = Field(default_factory=list)
    av_sync_events: list[SyncEvent] = Field(default_factory=list)
    av_sync_ratio: float | None = None
    pacing_summary: str | None = None


class AudioResult(MediaResult):
    ok: bool = True
    platform: KeyframePlatform = "unknown"
    id: str | None = None
    canonical_url: str | None = None
    source_type: Literal["url", "local_file", "unknown"] = "unknown"
    audio_path: str | None = None
    mime_type: Literal["audio/mpeg"] = "audio/mpeg"
    size_bytes: int | None = None
    analysis: AudioAnalysis | None = None
    auth_mode_used: Literal["no_login", "byo_cookie"] = "no_login"
    warnings: list[str] = Field(default_factory=list)
    error: ErrorInfo | None = None


class ReadResult(_Model):
    content_read: bool = False
    partial_success: bool = False
    post_text_available: bool = False
    image_links_available: bool = False
    content_status: Literal["text", "transcript", "visual", "mixed", "metadata_only", "unavailable"] = "unavailable"
    transcript_quality: Literal["high", "medium", "low", "none", "unavailable"] | None = None
    transcript_confidence: Literal["high", "medium", "low", "none", "unavailable"] | None = None
    reliable_transcript_available: bool = False
    visual_content_available: bool = False
    quality_summary: dict[str, Any] | None = None
    stages: dict[str, str] = Field(default_factory=dict)
    ok: bool
    resolve: ResolveResult
    transcript: TranscriptResult | None
    keyframes: KeyframeResult | None
    timings_ms: dict[str, int]


class ProviderAttempt(_Model):
    provider: str
    queries_run: int = 0
    queries_succeeded: int = 0
    resolved_hits: int = 0
    verified_hits: int = 0
    resolve_errors: dict[str, int] = Field(default_factory=dict)
    duration_ms: int = 0
    ok: bool = True
    error_code: ErrorCode | None = None
    error_message: str | None = None
    raw_hits: int = 0
    normalized_hits: int = 0
    filtered_invalid_url: int = 0
    filtered_wrong_platform: int = 0
    filtered_unsupported_path: int = 0
    filtered_duplicate: int = 0
    filtered_irrelevant: int = 0
    filtered_media_type: int = 0
    accepted_hits: int = 0


class SearchHit(_Model):
    url: str
    canonical_url: str
    video_id: str | None = None
    title: str | None = None
    snippet: str | None = None
    channel: str | None = None
    duration_text: str | None = None
    view_count_text: str | None = None
    published_text: str | None = None
    source: str
    applied_query: str | None = None
    relevance: Literal["high", "medium", "low", "unverified"] = "unverified"
    pre_resolve_relevance: Literal["high", "medium", "low", "unverified"] | None = None
    post_resolve_relevance: Literal["high", "medium", "low", "unverified"] | None = None
    relevance_reason: str | None = None
    media_type: Literal["video", "image", "text", "unverified"] = "unverified"
    media_verified: bool = False
    resolve_status: Literal["skipped", "ok", "failed", "timeout"] = "skipped"
    resolve_error_code: ErrorCode | None = None
    resolve_error_message: str | None = None
    resolved: ResolveResult | None = None


class SearchResult(_Model):
    ok: bool = True
    status: SearchStatus = "ok"
    partial_success: bool = False
    platform: SearchPlatform
    query: str
    original_query: str | None = None
    applied_queries: list[str] = Field(default_factory=list)
    media_type_filter: SearchMediaType = "any"
    provider_used: str | None = None
    providers_used: list[str] = Field(default_factory=list)
    discovery_provider: str | None = None
    provider_attempts: list[ProviderAttempt] = Field(default_factory=list)
    expanded_queries: list[str] = Field(default_factory=list)
    hits: list[SearchHit] = Field(default_factory=list)
    resolve_summary: dict[str, int] | None = None
    timings_ms: dict[str, int] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    error: ErrorInfo | None = None


_SIGNED_URL = re.compile(
    r"https?://[^\s?#]+[?#](?=[^\s]*\b(?:sig(?:nature)?|lsig|sign|token|access_token|auth_key|"
    r"api[_-]?key|x-amz-signature|x-goog-signature|wssecret|wstime|deadline|expires?)=)\S+", re.I,
)


def _redact_signed_urls(value):
    # Keep original URLs available for guarded downloads, never serialize credentials.
    if isinstance(value, str) and "://" in value:
        return _SIGNED_URL.sub("[signed URL omitted]", value)
    if isinstance(value, dict):
        return {k: _redact_signed_urls(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_signed_urls(v) for v in value]
    return value


def output_payload(result, lean=False):
    payload = result.model_dump(mode="json", exclude_none=lean)
    if lean:
        frames = payload.get("keyframes", payload)
        if frames.get("contact_sheet_path"):
            for frame in frames.get("frames", []):
                for key in ("path", "width", "height", "size_bytes", "mime_type"):
                    frame.pop(key, None)
                if frames.get("ocr_text"):
                    frame.pop("ocr_text", None)
    return _redact_signed_urls(payload)
