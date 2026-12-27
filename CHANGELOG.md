# Changelog

All notable changes to `social-reader` are documented in this file.

## [0.1.0] - 2026-12-27

### Added
- **FastMCP stdio server & Agent Skill**: Packaged `social-reader-mcp` (MIT) and `SKILL.md` for Antigravity, Claude Code, and Codex with zero desktop browser launching and zero telemetry.
- **`resolve_link` across 4 platforms**:
  - X / Twitter via stdlib FxEmbed (`api.fxtwitter.com` v1 + optional v2 thread context, supporting `/photo/<n>` and `/video/<n>` links).
  - Douyin via hop-by-hop short-link resolution + self-hosted `Evil0ctal/Douyin_TikTok_Download_API` v5.2+ (`/api/v1/douyin/video` with async `202` polling and legacy `/api/hybrid/video_data` fallback) + mobile share page fallback.
  - YouTube via `yt-dlp` metadata extraction (`Unlicense`).
  - Bilibili via `b23.tv` short-link resolution and `yt-dlp` with platform `Referer`.
- **`get_transcript`**: Subtitles-first extraction (`youtube-transcript-api` fast path + `yt-dlp` fallback, guarded Bilibili caption fetching with JSON/JSON3/VTT/SRT parsing) and optional lazy-loaded local `faster-whisper` ASR with temporary audio cleanup.
- **`extract_keyframes`**: Local external `ffmpeg`/`ffprobe` extraction of 1–12 scaled JPEG keyframes from local videos or remote links, returning MCP `CallToolResult` with multimodal `ImageContent` blocks and clean metadata-only `structuredContent`.
- **Optional Tier-3 BYO Cookie slot**: Per-platform local Netscape `cookies.txt` support (`no_login` first, conditional retry on `auth_required`/`rate_limited`, or explicit `use_byo_cookie=true`), domain-scoped temporary cookie jars, and strict third-party isolation.
- **Hardening & Release**: DNS-pinned hop-by-hop SSRF protection, optional `SOCIAL_READER_ALLOW_FAKE_IP=1` for local desktop TUN/Fake-IP VPNs, silent `yt-dlp` stdio output (`noprogress` + private logger), GitHub Actions Windows/Linux CI with automated zero-GPL/AGPL license check, and `SECURITY.md`.
