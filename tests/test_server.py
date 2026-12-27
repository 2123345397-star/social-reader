import asyncio
import base64
import json
import os
from shutil import which

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult, ImageContent, TextContent
from mcp.shared.memory import create_connected_server_and_client_session

from social_reader import adapters, server
from social_reader.config import Settings
from social_reader.schemas import KeyframeItem, KeyframeResult, ResolveResult, TranscriptResult
from social_reader.server import mcp, resolve_link
from social_reader.url_guard import UrlGuardError

SCHEMA_KEYS = {
    "ok", "platform", "id", "canonical_url", "title", "author", "published_at", "text_content",
    "tags", "public_metrics", "media_urls", "auth_mode_used", "warnings", "error",
}


def test_tool_invocation_and_registration(monkeypatch):
    def mock_x(url, *, include_thread, settings, use_byo_cookie):
        assert not use_byo_cookie
        assert url == "https://x.com/a/status/123"
        assert include_thread is True
        return ResolveResult(platform="x", id="123", canonical_url=url, text_content="A post")

    monkeypatch.setattr(adapters, "resolve_x", mock_x)

    def mock_transcript(url_or_id, *, prefer_subtitles, languages, allow_local_asr, use_byo_cookie):
        assert not use_byo_cookie
        assert (url_or_id, prefer_subtitles, languages, allow_local_asr) == ("yt:Ab1_CD2-ef3", True, ["en"], False)
        return TranscriptResult(platform="youtube", id="Ab1_CD2-ef3", source="subtitles", full_text="A caption")

    monkeypatch.setattr(server, "read_transcript", mock_transcript)

    async def run_session():
        async with create_connected_server_and_client_session(mcp) as client:
            tools = await client.list_tools()
            assert {tool.name for tool in tools.tools} == {"resolve_link", "get_transcript", "extract_keyframes"}
            response = await client.call_tool(
                "resolve_link", {"url_or_text": "Read https://x.com/a/status/123.", "include_thread": True}
            )
            assert not response.isError
            result = response.structuredContent
            assert set(result) == SCHEMA_KEYS
            assert result["ok"] is True and result["text_content"] == "A post"
            assert result["error"] is None
            response = await client.call_tool("get_transcript", {"url_or_id": "yt:Ab1_CD2-ef3", "languages": ["en"]})
            assert not response.isError
            assert response.structuredContent["full_text"] == "A caption"

    asyncio.run(run_session())


def test_stdio_tool_registration(tmp_path):
    command = which("uv")
    assert command

    async def run_session():
        params = StdioServerParameters(command=command, args=["run", "--no-sync", "social-reader-mcp"],
                                       env={"UV_CACHE_DIR": str(tmp_path / "uv-cache")})
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                assert {tool.name for tool in (await client.list_tools()).tools} == {"resolve_link", "get_transcript", "extract_keyframes"}
                response = await client.call_tool("get_transcript", {"url_or_id": "12345"})
                assert not response.isError
                assert response.structuredContent["error"]["code"] == "invalid_input"

    asyncio.run(run_session())


@pytest.mark.parametrize(
    ("link", "platform"),
    [
        ("https://www.bilibili.com/video/BV1xx411c7mD", "bilibili"),
        ("https://b23.tv/abc", "bilibili"),
        ("https://www.youtube.com/watch?v=Ab1_CD2-ef3", "youtube"),
        ("https://youtu.be/Ab1_CD2-ef3", "youtube"),
        ("https://www.douyin.com/video/123", "douyin"),
        ("https://x.com/i/status/123", "x"),
    ],
)
def test_platform_routes_return_schema_offline(link, platform, monkeypatch):
    def mock_adapter(url, **options):
        assert url == link
        return ResolveResult(platform=platform, canonical_url=url)

    monkeypatch.setattr(adapters, f"resolve_{platform}", mock_adapter)
    reply = resolve_link(link)
    assert isinstance(reply, CallToolResult)
    result = reply.structuredContent
    assert set(result) == SCHEMA_KEYS
    assert result["ok"] and result["platform"] == platform
    assert result["canonical_url"] == link and result["error"] is None


def test_t_co_dispatch_uses_final_platform(monkeypatch):
    def redirect(url, **options):
        assert url == "https://t.co/abc"
        assert options["max_redirects"] == 2
        return "https://youtu.be/def"

    monkeypatch.setattr(adapters, "resolve_redirects", redirect)
    result = adapters.resolve_link("https://t.co/abc", settings=Settings(max_redirects=2))
    assert result.platform == "youtube" and result.error.code == "invalid_input"


def test_t_co_guard_error_is_structured(monkeypatch):
    def redirect(url, **options):
        raise UrlGuardError("unsupported_domain", "The link host is outside the supported domains.")

    monkeypatch.setattr(adapters, "resolve_redirects", redirect)
    result = adapters.resolve_link("https://t.co/abc", settings=Settings())
    assert not result.ok and result.platform == "unknown"
    assert result.error.code == "unsupported_domain"


def test_env_defaults_and_process_precedence(monkeypatch):
    monkeypatch.setenv("SOCIAL_READER_TIMEOUT", "-1")
    monkeypatch.delenv("DOUYIN_API_BASE_URL", raising=False)
    monkeypatch.delenv("SOCIAL_READER_MAX_REDIRECTS", raising=False)
    monkeypatch.setenv("SOCIAL_READER_ASR_MODEL", "medium")
    monkeypatch.delenv("SOCIAL_READER_ASR_DEVICE", raising=False)
    monkeypatch.delenv("SOCIAL_READER_ASR_COMPUTE_TYPE", raising=False)

    def read_env_file(path, *, encoding):
        assert path.name == ".env"
        assert encoding == "utf-8-sig"
        return (
            '# local options\nDOUYIN_API_BASE_URL="http://127.0.0.1:8000/"\n'
            "SOCIAL_READER_TIMEOUT=30\nSOCIAL_READER_MAX_REDIRECTS=99\n"
            "SOCIAL_READER_ASR_MODEL=small\nSOCIAL_READER_ASR_DEVICE=cpu\n"
        )

    monkeypatch.setattr("social_reader.config.Path.read_text", read_env_file)
    settings = Settings.from_env()
    assert settings.douyin_api_base_url == "http://127.0.0.1:8000"
    assert 0 < settings.timeout_sec < 1 and settings.max_redirects == 10
    assert os.environ["SOCIAL_READER_TIMEOUT"] == "-1"
    assert (settings.asr_model, settings.asr_device, settings.asr_compute_type) == ("medium", "cpu", "int8")


@pytest.mark.parametrize("base_url", ["file:///etc", "https://", "https://u:p@example.com", "http://localhost?x=y"])
def test_invalid_douyin_api_configuration_is_rejected(base_url):
    with pytest.raises(ValueError, match="DOUYIN_API_BASE_URL"):
        Settings(douyin_api_base_url=base_url)


@pytest.mark.parametrize("include_images", [True, False])
def test_keyframe_multimodal_result(tmp_path, monkeypatch, include_images):
    path = tmp_path / "frame.jpg"
    path.write_bytes(b"jpeg sample")
    item = KeyframeItem(index=1, path=str(path), width=64, height=32, size_bytes=11)
    result = KeyframeResult(platform="local", source_type="local_file", frames=[item])
    monkeypatch.setattr(server, "read_keyframes", lambda *args, **kwargs: result)
    reply = asyncio.run(mcp.call_tool("extract_keyframes", {"url_or_local_path": str(path),
                                                           "include_images": include_images}))
    assert isinstance(reply, CallToolResult)
    assert isinstance(reply.content[0], TextContent)
    assert json.loads(reply.content[0].text) == reply.structuredContent == result.model_dump(mode="json")
    assert len(reply.content) == (2 if include_images else 1)
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    assert encoded not in json.dumps(reply.structuredContent)
    if include_images:
        assert isinstance(reply.content[1], ImageContent)
        assert reply.content[1].mimeType == "image/jpeg" and reply.content[1].data == encoded


def test_resolve_link_embeds_post_images_when_requested(monkeypatch):
    from social_reader.schemas import MediaItem

    jpeg = b"\xff\xd8\xff\xe0test-jpeg"
    result = ResolveResult(
        platform="x", id="123", canonical_url="https://x.com/a/status/123", text_content="Chart post",
        media_urls=[MediaItem(type="image", url="https://pbs.twimg.com/media/1.jpg", alt_text="Chart")],
    )
    monkeypatch.setattr(server, "read_link", lambda *args, **kwargs: result)
    monkeypatch.setattr(server, "guarded_public_image_bytes", lambda url, **kwargs: (jpeg, "image/jpeg"))

    reply = asyncio.run(mcp.call_tool("resolve_link", {"url_or_text": "https://x.com/a/status/123", "include_images": True}))
    assert isinstance(reply, CallToolResult)
    assert len(reply.content) == 2
    assert isinstance(reply.content[1], ImageContent) and reply.content[1].mimeType == "image/jpeg"
    encoded = base64.b64encode(jpeg).decode("ascii")
    assert reply.content[1].data == encoded and encoded not in json.dumps(reply.structuredContent)


def test_extract_keyframes_contact_sheet_embeds_single_image(tmp_path, monkeypatch):
    sheet = tmp_path / "sheet.jpg"
    sheet.write_bytes(b"\xff\xd8\xffsheet")
    items = [
        KeyframeItem(index=i, timestamp_sec=float(i), path=str(sheet), width=640, height=360, size_bytes=8)
        for i in range(1, 5)
    ]
    result = KeyframeResult(
        platform="local", source_type="local_file", contact_sheet_path=str(sheet), frames=items,
    )
    monkeypatch.setattr(server, "read_keyframes", lambda *args, **kwargs: result)
    reply = asyncio.run(mcp.call_tool("extract_keyframes", {
        "url_or_local_path": "demo.mp4", "contact_sheet": True, "include_images": True,
    }))
    assert isinstance(reply, CallToolResult)
    assert len(reply.content) == 2
    assert isinstance(reply.content[1], ImageContent)
    assert reply.structuredContent["contact_sheet_path"] == str(sheet)
    assert len(reply.structuredContent["frames"]) == 4
