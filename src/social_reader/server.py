from typing import Any

from mcp.server.fastmcp import FastMCP

from .adapters import resolve_link as read_link

mcp = FastMCP("social-reader")


@mcp.tool()
def resolve_link(url_or_text: str, include_thread: bool = False) -> dict[str, Any]:
    """Read a public X/Twitter or Douyin post from a URL or pasted share text.

    Set include_thread for optional X thread/reply context. Returns normalized
    post metadata, media URLs, and a structured error when access is unavailable.
    """
    return read_link(url_or_text, include_thread=include_thread).model_dump(mode="json")


def main() -> None:
    mcp.run(transport="stdio")
