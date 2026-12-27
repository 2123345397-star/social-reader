# social-reader

An MIT-licensed MCP server and agent skill for reading public social posts from a link or pasted share text. It returns post metadata and media URLs over stdio without starting a desktop browser.

把抖音或 X / Twitter 的链接、分享口令交给 AI 助手，即可读取公开帖文、作者与媒体链接，无需打开桌面浏览器。

| Phase | Platforms and tools |
| --- | --- |
| 1 | X/Twitter and Douyin through `resolve_link` |
| 2 (planned) | YouTube, Bilibili, and `get_transcript` |
| 3 (planned) | `extract_keyframes` and optional bring-your-own-cookie support |

## Windows startup / 启动

Install [uv](https://docs.astral.sh/uv/) and run this from the repository. uv provisions Python 3.11 or newer and installs the dependencies.

```powershell
uv run social-reader-mcp
```

This is a stdio server. The process waits for input from the MCP client.

### Antigravity and Claude Code

Add this entry to Antigravity's raw `mcp_config.json` or Claude Code's project `.mcp.json`. Replace the example path with your checkout. [Antigravity MCP configuration](https://antigravity.google/docs/mcp/?tab=ide) · [Claude Code MCP configuration](https://code.claude.com/docs/en/mcp)

```json
{
  "mcpServers": {
    "social-reader": {
      "command": "uv",
      "args": ["--directory", "D:/111daima/touxi", "run", "social-reader-mcp"]
    }
  }
}
```

### Codex

Add this to your Codex `config.toml`. [Codex MCP configuration](https://developers.openai.com/codex/mcp)

```toml
[mcp_servers.social-reader]
command = "uv"
args = ["--directory", "D:/111daima/touxi", "run", "social-reader-mcp"]
```

Install [SKILL.md](SKILL.md) as the `social-reader` skill in your client to teach it when to call the tool.

## Douyin configuration / 抖音配置

By default, the adapter reads Douyin's public mobile share page. Login walls, rate limits, and empty pages can yield a structured error. For fuller metadata, optionally copy `.env.example` to `.env` and set `DOUYIN_API_BASE_URL=http://127.0.0.1:8000` to a trusted self-hosted service. The process environment takes precedence over `.env`. `SOCIAL_READER_TIMEOUT` sets the per-request timeout in seconds and `SOCIAL_READER_MAX_REDIRECTS` sets the redirect limit.

The configured service must expose the legacy `GET /api/hybrid/video_data?url=…&minimal=false` contract from the Apache-2.0 Evil0ctal project. Stock v5.2+ uses the separate `/api/v1/douyin/video` contract. A v5.2+ deployment needs a compatibility endpoint for Phase 1. [Evil0ctal license](https://github.com/Evil0ctal/Douyin_TikTok_Download_API/blob/main/LICENSE) · [v5 REST API guide](https://github.com/Evil0ctal/Douyin_TikTok_Download_API/blob/main/documents/en/11-api.md)

## Compliance & Safety Boundary

Use this project for personal study, reading, and organizing material you are authorized to access. Respect platform rules and privacy. Bulk privacy scraping and commercial redistribution of watermark-stripped material are outside this scope. The server has zero telemetry and ships with no accounts, credentials, or cookies.

User-provided links must match the platform domain allowlist and use standard HTTP(S) ports. Public requests to share pages and short-link hops validate every DNS answer and connect to a checked public IP. Redirects are followed manually. The operator-configured Douyin API may be local, receives only a canonical Douyin post URL, and is called with redirects disabled.

The project is MIT-licensed. Its dependency lock contains no GPL or AGPL packages. The required HTTPX stack includes the MPL-2.0 CA bundle `certifi`. [certifi license](https://github.com/certifi/python-certifi/blob/master/LICENSE)

## Development

```powershell
uv sync --dev
uv run pytest -v
```

Tests use mocked upstream responses and run offline.
