# social-reader

An MIT-licensed MCP server and agent skill for reading public posts and video transcripts from a link or pasted share text. It runs over stdio without starting a desktop browser.

支持抖音、X / Twitter、YouTube 和哔哩哔哩公开链接。

| Tool | What it reads |
| --- | --- |
| `resolve_link` | Public metadata, metrics, and media URLs for X/Twitter, Douyin, YouTube, and Bilibili |
| `get_transcript` | Timed subtitles when available, with optional local speech recognition |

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

Install [SKILL.md](SKILL.md) as the `social-reader` skill in your client to teach it when to call the tools.

## Transcripts

Pass a video URL, pasted share text, a Bilibili `BV…` or `av…` ID, or a prefixed ID such as `yt:Ab1_CD2-ef3`. Use `languages` to order subtitle language preferences. The result includes the selected language, full text, and start and end times for each segment when available.

YouTube first uses `youtube-transcript-api` and falls back to yt-dlp subtitle metadata. YouTube often blocks datacenter IPs. A residential connection may work more reliably. Bilibili uses a platform Referer for requests and may limit public playback to about 480p. X subtitles depend on the media tracks exposed upstream. Douyin subtitle tracks are currently unavailable through the adapter.

Set `allow_local_asr=true` to use an installed faster-whisper backend when subtitles are unavailable. Set `prefer_subtitles=false` to start with local ASR. The server downloads an available audio-only stream into a temporary directory and removes it after transcription. `SOCIAL_READER_ASR_MODEL`, `SOCIAL_READER_ASR_DEVICE`, and `SOCIAL_READER_ASR_COMPUTE_TYPE` default to `small`, `auto`, and `int8`. The base install returns `asr_unavailable` if the backend is missing. This project omits a packaged ASR extra because standard PyAV wheels used by faster-whisper contain GPL-enabled FFmpeg. [PyAV wheel build options](https://github.com/PyAV-Org/PyAV/blob/v19.1.0/scripts/build-deps)

## Douyin configuration / 抖音配置

By default, the adapter reads Douyin's public mobile share page. Login walls, rate limits, and empty pages can yield a structured error. For fuller metadata, optionally copy `.env.example` to `.env` and set `DOUYIN_API_BASE_URL=http://127.0.0.1:8000` to a trusted self-hosted service. The process environment takes precedence over `.env`. `SOCIAL_READER_TIMEOUT` sets the per-request timeout in seconds and `SOCIAL_READER_MAX_REDIRECTS` sets the redirect limit.

The adapter first calls `GET /api/v1/douyin/video` with the post ID on Evil0ctal v5.2+. If the route returns HTTP 404 or 405, the adapter retries once with `GET /api/hybrid/video_data?url=…&minimal=false`. Enable public access to the post-detail endpoint on the trusted instance. [v5.2 REST API guide](https://github.com/Evil0ctal/Douyin_TikTok_Download_API/blob/v5.2.0/documents/en/11-api.md)

## Compliance & Safety Boundary

Use this project for personal study, reading, and organizing material you are authorized to access. Respect platform rules and privacy. Bulk privacy scraping and commercial redistribution of watermark-stripped material are outside this scope. The server has zero telemetry and ships with no accounts, credentials, or cookies.

User-provided links must match the platform domain allowlist and use standard HTTP(S) ports. Public requests to share pages, short-link hops, and Bilibili subtitle URLs validate every DNS answer and connect to a checked public IP. Bilibili subtitle responses are limited to 4 MB. The operator-configured Douyin API may be local and receives a numeric post ID or canonical Douyin post URL with redirects disabled.

The project is MIT-licensed. Its dependency lock contains no GPL or AGPL packages. The required HTTPX stack includes the MPL-2.0 CA bundle `certifi`. [certifi license](https://github.com/certifi/python-certifi/blob/master/LICENSE)

## Development

```powershell
uv sync --dev
uv run pytest -v
```

Tests use mocked upstream responses and run offline.
