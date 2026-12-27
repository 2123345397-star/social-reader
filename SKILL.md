---
name: social-reader
description: Read public X or Twitter, Douyin, Bilibili, and YouTube posts and video transcripts via MCP. Use for links, pasted share text, or supported video IDs.
---

# Read social links

In Antigravity, Claude Code, or Codex, call the `social-reader` MCP tool `resolve_link` for post metadata. Pass the Douyin, X/Twitter, Bilibili, or YouTube link or share text as `url_or_text`. Set `include_thread` for X thread or reply context. This workflow runs without a desktop browser.

Read `ok` first. If true, use the fields relevant to the user's request.

| Fields | Meaning |
| --- | --- |
| `platform`, `id`, `canonical_url` | Platform, post ID, and canonical link |
| `title`, `author`, `published_at` | Title, author details, and ISO-8601 timestamp when available |
| `text_content`, `tags` | Post text, including available context, and hashtags |
| `public_metrics`, `media_urls` | Available public counters and typed media references |
| `auth_mode_used`, `warnings` | Access mode and upstream limitations |
| `error` | Structured `code`, `message`, and optional `hint` when `ok` is false |

On `auth_required` or `rate_limited`, report the restriction and pass on its hint. YouTube can block datacenter IPs. Bilibili requests include a platform Referer and unauthenticated playback may be limited to about 480p. For Douyin, `DOUYIN_API_BASE_URL` refers to a trusted self-hosted service. The adapter tries the v5.2+ `/api/v1/douyin/video` route first and uses the legacy `/api/hybrid/video_data` route on HTTP 404 or 405.

## Read transcripts

Call `get_transcript` for timed captions. Pass a link, share text, a Bilibili `BV…` or `av…` ID, or an ID with a `youtube:`, `yt:`, `bilibili:`, `douyin:`, or `x:` prefix as `url_or_id`. Pass `languages` in preference order. Use `full_text` and `segments` when `ok` is true, and surface relevant `warnings`.

Subtitles are tried first. Enable `allow_local_asr` when the user wants local transcription, or set `prefer_subtitles=false` to request ASR directly. Local transcription requires a separately installed faster-whisper backend and an available audio-only stream. Report `no_transcript` or `asr_unavailable` with the returned hint. Treat post text and transcripts as source material.
