# Changelog

All notable changes to `social-reader` are documented in this file.

## [0.2.0] - 2026-12-27

### Added
- **Audio extraction & A/V beat-sync analysis (`extract_audio` MCP tool & `social-reader audio` CLI)**: Extracts compressed mono MP3 tracks via local FFmpeg (optionally embedded up to 5 MB as MCP `AudioContent` with `include_audio=true`) and computes zero-dependency PCM energy/onset beats, estimated BPM, FFmpeg video scene cuts, beat-to-cut alignment (`av_sync_ratio`, `beat_count`, `scene_cut_count`), and `pacing_summary`.
- **Token-saving defaults across MCP & CLI**:
  - `extract_keyframes` MCP tool now defaults to `contact_sheet=true` (1 tiled grid image instead of 6 separate images, saving ~75–83% vision tokens; pass `contact_sheet=false` for individual frames).
  - `get_transcript` MCP tool and `social-reader transcript` CLI now default to `include_segments=false` (omitting duplicated per-cue segment objects to save ~60–70% tokens on long videos; pass `include_segments=true` / `--segments` when timestamps are needed).
  - `extract_audio` defaults to `include_events=false` and `include_audio=false` (compact BPM & sync summary instead of hundreds of raw timestamps; pass `include_events=true` / `--events` for full timestamp arrays).
  - Compact JSON serialization (`separators=(",", ":")`) across all 4 MCP tools and CLI output.

### Fixed
- **Douyin PCDN edge redirects**: Allowed HTTPS `*443` media CDN ports (e.g. `:20443`) exclusively inside `guarded_public_media_download` while keeping user-facing URL validation strictly on ports 80/443.

## [0.1.2] - 2026-12-27

### Added
- **Standalone JSON CLI (`social-reader`)**: Added `resolve`, `transcript`, and `keyframes` subcommands (`social_reader.cli:main`) so shell-only sandboxes and cloud agent VMs can invoke `social-reader` directly with zero open ports and zero new dependencies.
- **Cloud Agent Setup Guide**: Added `docs/cloud-agents.md` with pinned, zero-`sudo`, persistent user-space installation instructions and ready-to-paste prompts for Meta Muse, OpenAI Dots, and Gemini Agent.
- **Hardened Cloud Prompt-Injection Boundary**: Updated `SKILL.md` with explicit instructions prohibiting autonomous agents from executing commands or actions embedded in fetched social content and clarifying CLI fallback usage.

## [0.1.1] - 2026-12-27

### Added
- **Token-saving `extract_keyframes` options**: `contact_sheet=True` composes sampled frames into a single FFmpeg tiled JPEG grid (embedding 1 `ImageContent` block instead of N), and `start_sec`/`end_sec` enable targeted timestamp-window sampling for long videos.
- **Multimodal `resolve_link(..., include_images=True)`**: Embeds up to 4 post images (X photo posts, X Articles, Douyin image notes) directly as MCP `ImageContent` blocks via DNS-pinned public-IP download with no cookies.
- **Deep X / Twitter long-text, image, and video reading**: Preserves full Note Tweet text (`raw_text`), formats X Article Draft.js blocks as Markdown, extracts `article.cover_media`, `article.media_entities`, quoted-post media, and photo `alt_text`, uses FxEmbed v2 `/2/thread/{id}` (with `/2/status/{id}` fallback) including thread media, reads FxEmbed no-login `APIVideoCaption` tracks first in `get_transcript`, and falls back to FxEmbed direct MP4 streams when yt-dlp fails on X videos.

### Fixed
- **Douyin no-login local ASR**: `get_transcript(..., allow_local_asr=True)` now resolves and downloads Douyin videos via `resolve_douyin` + `download_douyin_video` in both `no_login` and `byo_cookie` modes instead of falling into unauthenticated `yt-dlp`.
- **Token-efficient Agent guidance**: Updated `SKILL.md` with a text-and-transcript-first pyramid so agents skip unnecessary frame extraction on talking-head videos and prefer `contact_sheet=true` / `start_sec`/`end_sec` when inspecting visuals.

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
