import asyncio
import os

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from social_reader import adapters
from social_reader.config import Settings
from social_reader.schemas import ResolveResult
from social_reader.server import mcp, resolve_link
from social_reader.url_guard import UrlGuardError

SCHEMA_KEYS = {
    "ok", "platform", "id", "canonical_url", "title", "author", "published_at", "text_content",
    "tags", "public_metrics", "media_urls", "auth_mode_used", "warnings", "error",
}


def test_tool_invocation_and_registration(monkeypatch):
    def mock_x(url, *, include_thread, settings):
        assert url == "https://x.com/a/status/123"
        assert include_thread is True
        return ResolveResult(platform="x", id="123", canonical_url=url, text_content="A post")

    monkeypatch.setattr(adapters, "resolve_x", mock_x)

    async def run_session():
        async with create_connected_server_and_client_session(mcp) as client:
            tools = await client.list_tools()
            assert [tool.name for tool in tools.tools] == ["resolve_link"]
            response = await client.call_tool(
                "resolve_link", {"url_or_text": "Read https://x.com/a/status/123.", "include_thread": True}
            )
            assert not response.isError
            result = response.structuredContent
            assert set(result) == SCHEMA_KEYS
            assert result["ok"] is True and result["text_content"] == "A post"
            assert result["error"] is None

    asyncio.run(run_session())


@pytest.mark.parametrize(
    ("link", "platform"),
    [
        ("https://www.bilibili.com/video/BVtest", "bilibili"),
        ("https://b23.tv/abc", "bilibili"),
        ("https://www.youtube.com/watch?v=abc", "youtube"),
        ("https://youtu.be/xyz", "youtube"),
    ],
)
def test_unimplemented_platforms_return_schema_offline(link, platform):
    result = resolve_link(link)
    assert set(result) == SCHEMA_KEYS
    assert not result["ok"] and result["platform"] == platform
    assert result["canonical_url"] == link and result["error"]["code"] == "not_implemented_phase"


def test_t_co_dispatch_uses_final_platform(monkeypatch):
    def redirect(url, **options):
        assert url == "https://t.co/abc"
        assert options["max_redirects"] == 2
        return "https://youtu.be/def"

    monkeypatch.setattr(adapters, "resolve_redirects", redirect)
    result = adapters.resolve_link("https://t.co/abc", settings=Settings(max_redirects=2))
    assert result.platform == "youtube" and result.error.code == "not_implemented_phase"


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

    def read_env_file(path, *, encoding):
        assert path.name == ".env"
        assert encoding == "utf-8-sig"
        return (
            '# local options\nDOUYIN_API_BASE_URL="http://127.0.0.1:8000/"\n'
            "SOCIAL_READER_TIMEOUT=30\nSOCIAL_READER_MAX_REDIRECTS=99\n"
        )

    monkeypatch.setattr("social_reader.config.Path.read_text", read_env_file)
    settings = Settings.from_env()
    assert settings.douyin_api_base_url == "http://127.0.0.1:8000"
    assert 0 < settings.timeout_sec < 1 and settings.max_redirects == 10
    assert os.environ["SOCIAL_READER_TIMEOUT"] == "-1"


@pytest.mark.parametrize("base_url", ["file:///etc", "https://", "https://u:p@example.com", "http://localhost?x=y"])
def test_invalid_douyin_api_configuration_is_rejected(base_url):
    with pytest.raises(ValueError, match="DOUYIN_API_BASE_URL"):
        Settings(douyin_api_base_url=base_url)
