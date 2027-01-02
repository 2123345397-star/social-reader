import asyncio
import base64
import json
import os
import sys
from shutil import which

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import AudioContent, CallToolResult, ImageContent, TextContent
try:
    from mcp.shared.memory import create_connected_server_and_client_session
except ImportError:
    create_connected_server_and_client_session = None

from social_reader import adapters, server
from social_reader.config import Settings
from social_reader.schemas import (
    AudioAnalysis,
    AudioResult,
    KeyframeItem,
    KeyframeResult,
    ResolveResult,
    SearchHit,
    SearchResult,
    TranscriptResult,
    TranscriptSegment,
)
from social_reader.server import mcp, resolve_link
from social_reader.url_guard import UrlGuardError

SCHEMA_KEYS = {
    "ok", "platform", "id", "canonical_url", "title", "display_title", "display_title_source", "media_status", "author", "published_at", "text_content",
    "tags", "public_metrics", "timings_ms", "media_urls", "auth_mode_used", "warnings", "error",
}


def _structured(result):
    return getattr(result, "structuredContent", None) or getattr(result, "structured_content", None)


def _mime(block):
    return getattr(block, "mime_type", None) or getattr(block, "mimeType", None)


def _is_error(result) -> bool:
    return bool(getattr(result, "isError", getattr(result, "is_error", False)))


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

    def mock_search(platform, query, *, limit, resolve, provider, expand_sug):
        assert (platform, query, limit, resolve, provider, expand_sug) == ("x", "openai", 5, False, "auto", False)
        return SearchResult(
            platform="x", query="openai", provider_used="ddg",
            hits=[SearchHit(url="https://x.com/i/status/20", canonical_url="https://x.com/i/status/20", video_id="20", source="ddg")],
        )

    monkeypatch.setattr(server, "run_search", mock_search)

    async def run_session():
        if create_connected_server_and_client_session is not None:
            async with create_connected_server_and_client_session(mcp) as client:
                tools = await client.list_tools()
                assert {tool.name for tool in tools.tools} == {
                    "resolve_link", "get_transcript", "extract_keyframes", "extract_audio", "search_social_links",
                }
                response = await client.call_tool(
                    "resolve_link", {"url_or_text": "Read https://x.com/a/status/123.", "include_thread": True}
                )
                assert not _is_error(response)
                result = _structured(response)
                assert set(result) == SCHEMA_KEYS
                assert result["ok"] is True and result["text_content"] == "A post"
                assert result["error"] is None
                response = await client.call_tool("get_transcript", {"url_or_id": "yt:Ab1_CD2-ef3", "languages": ["en"]})
                assert not _is_error(response)
                assert _structured(response)["full_text"] == "A caption"
                sr = await client.call_tool("search_social_links", {"platform": "x", "query": "openai", "limit": 5})
                assert not _is_error(sr)
                assert _structured(sr)["hits"][0]["video_id"] == "20"
        else:
            tools = await mcp.list_tools()
            assert {tool.name for tool in tools} == {
                "resolve_link", "get_transcript", "extract_keyframes", "extract_audio", "search_social_links",
            }
            reply = server.resolve_link("Read https://x.com/a/status/123.", include_thread=True)
            result = _structured(reply)
            assert set(result) == SCHEMA_KEYS and result["ok"] is True and result["text_content"] == "A post"
            tr = server.get_transcript("yt:Ab1_CD2-ef3", languages=["en"])
            assert _structured(tr)["full_text"] == "A caption"
            sr = server.search_social_links("x", "openai", limit=5)
            assert _structured(sr)["hits"][0]["video_id"] == "20"

    asyncio.run(run_session())


def test_stdio_tool_registration(tmp_path):
    if os.getenv("SOCIAL_READER_TEST_MCP_V2") == "1":
        params = StdioServerParameters(command=sys.executable, args=["-c", "from social_reader.server import main; main()"])
    else:
        command = which("uv")
        assert command
        params = StdioServerParameters(command=command, args=["run", "--no-sync", "social-reader-mcp"],
                                       env={"UV_CACHE_DIR": str(tmp_path / "uv-cache")})

    async def run_session():
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                assert {tool.name for tool in (await client.list_tools()).tools} == {
                    "resolve_link", "get_transcript", "extract_keyframes", "extract_audio", "search_social_links",
                }
                lean = await client.call_tool("resolve_link", {"url_or_text": "invalid", "lean": True})
                lean_data = _structured(lean)
                assert "author" not in lean_data and lean_data["error"]["code"] == "invalid_input"
                response = await client.call_tool("get_transcript", {"url_or_id": "12345"})
                assert not _is_error(response)
                assert _structured(response)["error"]["code"] == "invalid_input"
                kf = await client.call_tool("extract_keyframes", {"url_or_local_path": ""})
                assert not _is_error(kf) and _structured(kf)["error"]["code"] == "invalid_input"
                au = await client.call_tool("extract_audio", {"url_or_local_path": ""})
                assert not _is_error(au) and _structured(au)["error"]["code"] == "invalid_input"
                sr = await client.call_tool("search_social_links", {"platform": "douyin", "query": "   "})
                assert not _is_error(sr) and _structured(sr)["error"]["code"] == "invalid_input"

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
    result = _structured(reply)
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
    assert json.loads(reply.content[0].text) == _structured(reply) == result.model_dump(mode="json")
    assert len(reply.content) == (2 if include_images else 1)
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    assert encoded not in json.dumps(_structured(reply))
    if include_images:
        assert isinstance(reply.content[1], ImageContent)
        assert _mime(reply.content[1]) == "image/jpeg" and reply.content[1].data == encoded


def test_resolve_link_embeds_post_images_when_requested(monkeypatch):
    from social_reader.schemas import MediaItem

    jpeg = b"\xff\xd8\xff\xe0test-jpeg"
    result = ResolveResult(
        platform="x", id="123", canonical_url="https://x.com/a/status/123", text_content="Chart post", media_status="confirmed_non_av",
        media_urls=[MediaItem(type="image", url="https://pbs.twimg.com/media/1.jpg", alt_text="Chart")],
    )
    monkeypatch.setattr(server, "read_link", lambda *args, **kwargs: result)
    monkeypatch.setattr(server, "guarded_public_image_bytes", lambda url, **kwargs: (jpeg, "image/jpeg"))

    reply = asyncio.run(mcp.call_tool("resolve_link", {"url_or_text": "https://x.com/a/status/123", "include_images": True}))
    assert isinstance(reply, CallToolResult)
    assert len(reply.content) == 2
    assert isinstance(reply.content[1], ImageContent) and _mime(reply.content[1]) == "image/jpeg"
    encoded = base64.b64encode(jpeg).decode("ascii")
    assert _structured(reply)["visual_content_available"] and _structured(reply)["embedded_image_count"] == 1
    assert reply.content[1].data == encoded and encoded not in json.dumps(_structured(reply))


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
    assert _structured(reply)["contact_sheet_path"] == str(sheet)
    assert len(_structured(reply)["frames"]) == 4


@pytest.mark.parametrize("include_audio", [True, False])
def test_extract_audio_multimodal_result(tmp_path, monkeypatch, include_audio):
    mp3 = tmp_path / "track.mp3"
    mp3.write_bytes(b"ID3audio-sample")
    result = AudioResult(
        platform="local",
        source_type="local_file",
        duration_sec=4.0,
        audio_path=str(mp3),
        size_bytes=mp3.stat().st_size,
        analysis=AudioAnalysis(estimated_bpm=120.0, av_sync_ratio=1.0),
    )
    monkeypatch.setattr(server, "read_audio", lambda *args, **kwargs: result)
    reply = asyncio.run(
        mcp.call_tool("extract_audio", {"url_or_local_path": "clip.mp4", "include_audio": include_audio})
    )
    assert isinstance(reply, CallToolResult)
    assert json.loads(reply.content[0].text) == _structured(reply) == result.model_dump(mode="json")
    encoded = base64.b64encode(mp3.read_bytes()).decode("ascii")
    assert encoded not in json.dumps(_structured(reply))
    assert len(reply.content) == (2 if include_audio else 1)
    if include_audio:
        assert isinstance(reply.content[1], AudioContent)
        assert _mime(reply.content[1]) == "audio/mpeg" and reply.content[1].data == encoded


def test_mcp_token_saving_defaults(tmp_path, monkeypatch):
    # 1. get_transcript omits per-cue segments by default and returns compact JSON
    monkeypatch.setattr(
        server,
        "read_transcript",
        lambda *args, **kwargs: TranscriptResult(
            platform="youtube",
            id="Ab1_CD2-ef3",
            source="subtitles",
            full_text="hello world",
            segments=[TranscriptSegment(start_sec=0.0, end_sec=1.5, text="hello world")],
        ),
    )
    compact = asyncio.run(mcp.call_tool("get_transcript", {"url_or_id": "yt:Ab1_CD2-ef3"}))
    assert _structured(compact)["full_text"] == "hello world"
    assert _structured(compact)["segments"] == []
    assert any("include_segments=true" in w for w in _structured(compact)["warnings"])
    assert "\n" not in compact.content[0].text and '": ' not in compact.content[0].text

    verbose = asyncio.run(mcp.call_tool("get_transcript", {"url_or_id": "yt:Ab1_CD2-ef3", "include_segments": True}))
    assert len(_structured(verbose)["segments"]) == 1

    # 2. extract_keyframes defaults contact_sheet=True
    seen_kf = {}

    def fake_kf(*args, **kwargs):
        seen_kf.update(kwargs)
        return KeyframeResult(platform="local", source_type="local_file")

    monkeypatch.setattr(server, "read_keyframes", fake_kf)
    asyncio.run(mcp.call_tool("extract_keyframes", {"url_or_local_path": "clip.mp4", "include_images": False}))
    assert seen_kf["contact_sheet"] is True

    # 3. extract_audio defaults include_events=False and include_audio=False
    seen_audio = {}

    def fake_audio(*args, **kwargs):
        seen_audio.update(kwargs)
        return AudioResult(platform="local", source_type="local_file")

    monkeypatch.setattr(server, "read_audio", fake_audio)
    asyncio.run(mcp.call_tool("extract_audio", {"url_or_local_path": "clip.mp4"}))
    assert seen_audio["include_events"] is False


def test_mcp_search_youtube_and_instagram(monkeypatch):
    seen: list[tuple[str, str, str]] = []

    def fake_search(platform, query, *, limit, resolve, provider, expand_sug):
        seen.append((platform, query, provider))
        return SearchResult(
            platform=platform,
            query=query,
            provider_used="youtube" if platform == "youtube" else "bing",
            hits=[
                SearchHit(
                    url="https://www.youtube.com/watch?v=dQw4w9WgXcQ" if platform == "youtube" else "https://www.instagram.com/p/DLpwscZRshj/",
                    canonical_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ" if platform == "youtube" else "https://www.instagram.com/p/DLpwscZRshj/",
                    video_id="dQw4w9WgXcQ" if platform == "youtube" else "DLpwscZRshj",
                    channel="TechTV" if platform == "youtube" else None,
                    duration_text="10:00" if platform == "youtube" else None,
                    view_count_text="500K views" if platform == "youtube" else None,
                    published_text="1 day ago" if platform == "youtube" else None,
                    source="youtube" if platform == "youtube" else "bing",
                )
            ],
        )

    monkeypatch.setattr(server, "run_search", fake_search)
    yt = asyncio.run(mcp.call_tool("search_social_links", {"platform": "youtube", "query": "ai", "provider": "youtube"}))
    yt_data = _structured(yt)
    assert yt_data["ok"] is True and yt_data["platform"] == "youtube"
    assert yt_data["hits"][0]["channel"] == "TechTV"
    assert yt_data["hits"][0]["duration_text"] == "10:00"
    assert yt_data["hits"][0]["view_count_text"] == "500K views"
    assert yt_data["hits"][0]["published_text"] == "1 day ago"

    ig = asyncio.run(mcp.call_tool("search_social_links", {"platform": "instagram", "query": "coffee"}))
    ig_data = _structured(ig)
    assert ig_data["ok"] is True and ig_data["platform"] == "instagram" and ig_data["hits"][0]["video_id"] == "DLpwscZRshj"
    assert seen == [("youtube", "ai", "youtube"), ("instagram", "coffee", "auto")]

