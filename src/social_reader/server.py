import base64
import json
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, ImageContent, TextContent
from pydantic import SkipValidation

from .adapters import resolve_link as read_link
from .config import Settings
from .keyframes import extract_keyframes as read_keyframes
from .transcript import get_transcript as read_transcript
from .url_guard import UrlGuardError, guarded_public_image_bytes

mcp = FastMCP("social-reader")
MAX_EMBEDDED_POST_IMAGES = 4


def _load_post_images(image_urls: list[str], settings: Settings) -> tuple[list[ImageContent], list[str]]:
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
            )
            images.append(ImageContent(type="image", mimeType=mime, data=base64.b64encode(raw).decode("ascii")))
        except UrlGuardError as exc:
            warnings.append(f"Skipped embedding post image: {exc.message}")
    if len(image_urls) > MAX_EMBEDDED_POST_IMAGES:
        warnings.append(f"Embedded the first {MAX_EMBEDDED_POST_IMAGES} of {len(image_urls)} post images.")
    return images, warnings


@mcp.tool()
def resolve_link(
    url_or_text: str,
    include_thread: bool = False,
    include_images: bool = False,
    use_byo_cookie: bool = False,
) -> CallToolResult:
    """Read a public X/Twitter, Douyin, YouTube, or Bilibili post from a link or share text.

    Set include_thread for optional X thread/reply context. Set include_images=True
    to embed up to 4 post images (e.g. X photo posts, X Articles, or Douyin image notes)
    directly as multimodal MCP ImageContent blocks.
    """
    result = read_link(url_or_text, include_thread=include_thread, use_byo_cookie=use_byo_cookie)
    images: list[ImageContent] = []
    if result.ok and include_images:
        image_urls = [item.url for item in result.media_urls if item.type == "image"]
        if image_urls:
            images, extra_warnings = _load_post_images(image_urls, Settings.from_env())
            result.warnings.extend(extra_warnings)
    payload = result.model_dump(mode="json")
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False)), *images],
        structuredContent=payload,
    )


@mcp.tool()
def get_transcript(
    url_or_id: str,
    prefer_subtitles: bool = True,
    languages: list[str] | None = None,
    allow_local_asr: bool = False,
    use_byo_cookie: bool = False,
) -> dict[str, Any]:
    """Read timed speech captions for a video link, share text, or platform-prefixed ID.

    Pass language codes in preference order. Subtitles/captions are tried first;
    enable allow_local_asr to transcribe audio locally when captions are unavailable.
    """
    return read_transcript(
        url_or_id, prefer_subtitles=prefer_subtitles, languages=languages, allow_local_asr=allow_local_asr,
        use_byo_cookie=use_byo_cookie,
    ).model_dump(mode="json")


@mcp.tool()
def extract_keyframes(
    url_or_local_path: str,
    count: SkipValidation[int] = 6,
    max_width: SkipValidation[int] = 1024,
    start_sec: float | None = None,
    end_sec: float | None = None,
    contact_sheet: bool = False,
    output_dir: str | None = None,
    include_images: bool = True,
    use_byo_cookie: bool = False,
) -> CallToolResult:
    """Sample 1–12 JPEG frames from a social video or local file.

    Use start_sec/end_sec to target a specific segment of a long video. Set
    contact_sheet=True to tile all sampled frames into a single grid image to
    save vision tokens. Disable include_images for metadata only.
    """
    result = read_keyframes(
        url_or_local_path,
        count=count,
        max_width=max_width,
        start_sec=start_sec,
        end_sec=end_sec,
        contact_sheet=contact_sheet,
        output_dir=output_dir,
        use_byo_cookie=use_byo_cookie,
    )
    images = []
    if result.ok and include_images:
        try:
            paths = [Path(result.contact_sheet_path)] if result.contact_sheet_path else [Path(frame.path) for frame in result.frames]
            images = [
                ImageContent(type="image", mimeType="image/jpeg", data=base64.b64encode(path.read_bytes()).decode("ascii"))
                for path in paths
            ]
        except OSError:
            result.warnings.append("The generated images could not be read for embedding.")
    payload = result.model_dump(mode="json")
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False)), *images],
        structuredContent=payload,
    )


def main() -> None:
    mcp.run(transport="stdio")
