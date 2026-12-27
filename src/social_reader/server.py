import base64
import json
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, ImageContent, TextContent
from pydantic import SkipValidation

from .adapters import resolve_link as read_link
from .keyframes import extract_keyframes as read_keyframes
from .transcript import get_transcript as read_transcript

mcp = FastMCP("social-reader")


@mcp.tool()
def resolve_link(url_or_text: str, include_thread: bool = False, use_byo_cookie: bool = False) -> dict[str, Any]:
    """Read a public X/Twitter, Douyin, YouTube, or Bilibili post from a link or share text.

    Set include_thread for optional X thread/reply context. Returns normalized
    post metadata, media URLs, and a structured error when access is unavailable.
    """
    return read_link(url_or_text, include_thread=include_thread, use_byo_cookie=use_byo_cookie).model_dump(mode="json")


@mcp.tool()
def get_transcript(
    url_or_id: str,
    prefer_subtitles: bool = True,
    languages: list[str] | None = None,
    allow_local_asr: bool = False,
    use_byo_cookie: bool = False,
) -> dict[str, Any]:
    """Read timed captions for a video link, share text, or platform-prefixed ID.

    Pass language codes in preference order. Enable allow_local_asr to transcribe
    audio locally when subtitles are unavailable and an ASR backend is installed.
    """
    return read_transcript(
        url_or_id, prefer_subtitles=prefer_subtitles, languages=languages, allow_local_asr=allow_local_asr,
        use_byo_cookie=use_byo_cookie,
    ).model_dump(mode="json")


@mcp.tool()
def extract_keyframes(
    url_or_local_path: str, count: SkipValidation[int] = 6, max_width: SkipValidation[int] = 1024,
    output_dir: str | None = None, include_images: bool = True, use_byo_cookie: bool = False,
) -> CallToolResult:
    """Sample 1–12 JPEG frames from a social video or local file. Disable include_images for metadata only."""
    result = read_keyframes(url_or_local_path, count=count, max_width=max_width, output_dir=output_dir,
                            use_byo_cookie=use_byo_cookie)
    images = []
    if result.ok and include_images:
        try:
            images = [ImageContent(type="image", mimeType="image/jpeg",
                                   data=base64.b64encode(Path(frame.path).read_bytes()).decode("ascii"))
                      for frame in result.frames]
        except OSError:
            result.warnings.append("The generated images could not be read for embedding.")
    payload = result.model_dump(mode="json")
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False)), *images],
                          structuredContent=payload)


def main() -> None:
    mcp.run(transport="stdio")
