from typing import Any

from mcp.server.fastmcp import FastMCP

from .adapters import resolve_link as read_link
from .transcript import get_transcript as read_transcript

mcp = FastMCP("social-reader")


@mcp.tool()
def resolve_link(url_or_text: str, include_thread: bool = False) -> dict[str, Any]:
    """Read a public X/Twitter, Douyin, YouTube, or Bilibili post from a link or share text.

    Set include_thread for optional X thread/reply context. Returns normalized
    post metadata, media URLs, and a structured error when access is unavailable.
    """
    return read_link(url_or_text, include_thread=include_thread).model_dump(mode="json")


@mcp.tool()
def get_transcript(
    url_or_id: str,
    prefer_subtitles: bool = True,
    languages: list[str] | None = None,
    allow_local_asr: bool = False,
) -> dict[str, Any]:
    """Read timed captions for a video link, share text, or platform-prefixed ID.

    Pass language codes in preference order. Enable allow_local_asr to transcribe
    audio locally when subtitles are unavailable and an ASR backend is installed.
    """
    return read_transcript(
        url_or_id, prefer_subtitles=prefer_subtitles, languages=languages, allow_local_asr=allow_local_asr,
    ).model_dump(mode="json")


def main() -> None:
    mcp.run(transport="stdio")
