import base64
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

try:
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:
    from mcp.server.fastmcp import FastMCP
from mcp.types import AudioContent, CallToolResult, ImageContent, TextContent
from pydantic import SkipValidation

from ._commands import (
    extract_audio as read_audio,
    extract_keyframes as read_keyframes,
    get_transcript as read_transcript,
    resolve_link as read_link,
    search_social as run_search,
)
from .config import Settings
from .schemas import output_payload
from .url_guard import UrlGuardError, guarded_public_image_bytes

mcp = FastMCP("social-reader")
MAX_EMBEDDED_POST_IMAGES = 4
_STRUCTURED = "structured_content" if "structured_content" in CallToolResult.model_fields else "structuredContent"
_MIME = "mime_type" if "mime_type" in ImageContent.model_fields else "mimeType"


def _tool_result(payload: dict[str, Any], media: Sequence[ImageContent | AudioContent] = ()) -> CallToolResult:
    compact_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return CallToolResult(
        content=[TextContent(type="text", text=compact_json), *media],
        **{_STRUCTURED: payload},
    )


def _load_post_images(
    image_urls: list[str], settings: Settings, platform: str = "unknown",
) -> tuple[list[ImageContent], list[str]]:
    images: list[ImageContent] = []
    warnings: list[str] = []
    for url in image_urls[:MAX_EMBEDDED_POST_IMAGES]:
        try:
            raw, mime = guarded_public_image_bytes(
                url,
                timeout=settings.timeout_sec,
                max_redirects=settings.max_redirects,
                user_agent=settings.user_agent,
                allow_fake_ip=settings.allow_fake_ip,
                trust_env_proxy=settings.trust_env_proxy, use_system_certs=settings.use_system_certs,
                proxy_url=settings.proxy_for(platform),
            )
            images.append(ImageContent(type="image", **{_MIME: mime}, data=base64.b64encode(raw).decode("ascii")))
        except UrlGuardError as exc:
            warnings.append(" ".join(filter(None, [f"Skipped embedding post image: {exc.message}", exc.hint])))
    if len(image_urls) > MAX_EMBEDDED_POST_IMAGES:
        warnings.append(f"Embedded the first {MAX_EMBEDDED_POST_IMAGES} of {len(image_urls)} post images.")
    return images, warnings


@mcp.tool()
def resolve_link(
    url_or_text: str,
    include_thread: bool = False,
    include_images: bool = False,
    lean: bool = False,
    use_byo_cookie: bool = False,
) -> CallToolResult:
    """Read a public X/Twitter, Douyin, YouTube, Bilibili, or Instagram post from a link or share text.

    Set include_thread for optional X thread/reply context. Set include_images=True
    to embed up to 4 post images (e.g. X photo posts, X Articles, Douyin image notes,
    or Instagram posts) directly as multimodal MCP ImageContent blocks.
    """
    result = read_link(url_or_text, include_thread=include_thread, use_byo_cookie=use_byo_cookie)
    images: list[ImageContent] = []
    if result.ok and include_images:
        image_urls = [item.url for item in result.media_urls if item.type == "image"]
        if image_urls:
            images, extra_warnings = _load_post_images(image_urls, Settings.from_env(), result.platform)
            result.warnings.extend(extra_warnings)
    payload = output_payload(result, lean)
    if include_images:
        payload["embedded_image_count"] = len(images)
        payload["visual_content_available"] = bool(images) and result.media_status == "confirmed_non_av"
    return _tool_result(payload, images)


@mcp.tool()
def get_transcript(
    url_or_id: str,
    prefer_subtitles: bool = True,
    languages: list[str] | None = None,
    allow_local_asr: bool = False,
    include_segments: bool = False,
    use_byo_cookie: bool = False,
    asr_model: str | None = None,
) -> CallToolResult:
    """Read timed speech captions for a video link, share text, or platform-prefixed ID.

    Local files require allow_local_asr. Choose asr_model=tiny or base for fast CPU inference.
    Pass language codes in preference order. Subtitles/captions are tried first;
    enable allow_local_asr to transcribe audio locally when captions are unavailable.
    By default, per-cue segments are omitted to save tokens (full_text is always returned);
    set include_segments=True when you need per-cue timestamps (e.g. for keyframe windows).
    """
    result = read_transcript(
        url_or_id,
        prefer_subtitles=prefer_subtitles,
        languages=languages,
        allow_local_asr=allow_local_asr,
        **({"asr_model": asr_model} if asr_model is not None else {}),
        use_byo_cookie=use_byo_cookie,
    )
    if result.ok and not include_segments and result.segments:
        dropped = len(result.segments)
        result.segments = []
        result.warnings.append(
            f"Omitted {dropped} per-cue segments to save tokens; pass include_segments=true for timestamps."
        )
    return _tool_result(output_payload(result))


@mcp.tool()
def extract_keyframes(
    url_or_local_path: str,
    count: SkipValidation[int] = 6,
    max_width: SkipValidation[int] = 1024,
    start_sec: float | None = None,
    end_sec: float | None = None,
    contact_sheet: bool = True,
    output_dir: str | None = None,
    include_images: bool = True,
    use_byo_cookie: bool = False,
    ocr: bool = False,
    ocr_languages: list[str] | None = None,
    ocr_region: Literal["subtitle", "full", "auto"] = "subtitle",
    lean: bool = False,
) -> CallToolResult:
    """Sample 1–12 JPEG frames from a social video or local file.

    Enable ocr for burned-in text using local Tesseract (ocr_languages e.g. zh, en). Use ocr_region="full" for slides.
    Defaults to contact_sheet=True (tiling all sampled frames into 1 single JPEG grid)
    to save vision tokens. Set contact_sheet=False for individual full-width frames,
    start_sec/end_sec to target a specific segment of a long video, or
    include_images=False for metadata only.
    """
    result = read_keyframes(
        url_or_local_path,
        count=count,
        max_width=max_width,
        start_sec=start_sec,
        end_sec=end_sec,
        contact_sheet=contact_sheet,
        **({"ocr": True, "ocr_languages": ocr_languages, "ocr_region": ocr_region} if ocr else {}),
        output_dir=output_dir,
        use_byo_cookie=use_byo_cookie,
    )
    images: list[ImageContent] = []
    if result.ok and include_images:
        try:
            paths = [Path(result.contact_sheet_path)] if result.contact_sheet_path else [Path(frame.path) for frame in result.frames]
            images = [
                ImageContent(type="image", **{_MIME: "image/jpeg"}, data=base64.b64encode(path.read_bytes()).decode("ascii"))
                for path in paths
            ]
        except OSError:
            result.warnings.append("The generated images could not be read for embedding.")
    return _tool_result(output_payload(result, lean), images)


@mcp.tool()
def extract_audio(
    url_or_local_path: str,
    start_sec: float | None = None,
    end_sec: float | None = None,
    analyze_sync: bool = True,
    include_events: bool = False,
    include_audio: bool = False,
    output_dir: str | None = None,
    use_byo_cookie: bool = False,
) -> CallToolResult:
    """Extract a compressed MP3 audio track and analyze BPM, beats, and video scene-cut A/V sync.

    Defaults to concise summary metrics (estimated_bpm, beat_count, scene_cut_count,
    av_sync_ratio, pacing_summary) to save tokens. Set include_events=True for raw
    beat/scene-cut timestamp arrays, or include_audio=True to embed the MP3 (up to 5 MB)
    as MCP AudioContent for native audio models.
    """
    from .audio import MAX_AUDIO_EMBED_BYTES

    result = read_audio(
        url_or_local_path,
        start_sec=start_sec,
        end_sec=end_sec,
        analyze_sync=analyze_sync,
        include_events=include_events,
        output_dir=output_dir,
        use_byo_cookie=use_byo_cookie,
    )
    blocks: list[AudioContent] = []
    if result.ok and include_audio and result.audio_path:
        path = Path(result.audio_path)
        try:
            raw = path.read_bytes()
            if len(raw) <= MAX_AUDIO_EMBED_BYTES:
                blocks.append(AudioContent(type="audio", **{_MIME: "audio/mpeg"}, data=base64.b64encode(raw).decode("ascii")))
            else:
                result.warnings.append(
                    f"Audio exceeds the {MAX_AUDIO_EMBED_BYTES // (1024 * 1024)} MB MCP embed limit; read audio_path directly."
                )
        except OSError:
            result.warnings.append("The extracted audio file could not be read for embedding.")
    return _tool_result(output_payload(result), blocks)


@mcp.tool()
def search_social_links(
    platform: Literal["douyin", "x", "youtube", "instagram"],
    query: str,
    limit: SkipValidation[int] = 10,
    resolve: bool = False,
    provider: Literal["auto", "youtube", "searxng", "bing", "ddg", "api", "sidecar"] = "auto",
    expand_sug: bool = False,
    media_type: Literal["any", "video", "image", "text"] = "any",
    lean: bool = False,
) -> CallToolResult:
    """Search public Douyin, X/Twitter, YouTube, or Instagram links without login.

    Discovers public post/video links via native YouTube search, public search engines
    (SearXNG, Search API, Bing News/Web RSS, or DuckDuckGo HTML), or an explicit opt-in
    sidecar, normalizes and deduplicates URLs, and optionally resolves each hit's metadata
    when resolve=True. Set media_type="video" to prioritize/filter verified video links, and
    expand_sug=True for lightweight Douyin query expansion.
    """
    result = run_search(
        platform,
        query,
        limit=limit,
        resolve=resolve,
        provider=provider,
        expand_sug=expand_sug,
        **({"media_type": media_type} if media_type != "any" else {}),
    )
    return _tool_result(output_payload(result, lean))


def main() -> None:
    mcp.run(transport="stdio")
