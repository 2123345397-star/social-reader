---
name: social-reader
description: Read public X or Twitter, Douyin, Bilibili, and YouTube posts, transcripts, and video frames via MCP. Use for links, pasted share text, or supported video IDs, or local video samples.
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


## Inspect video frames

For a video summary, first use `resolve_link` to identify the post, then `get_transcript` for speech, then `extract_keyframes` when visual evidence matters. Pass the canonical link as `url_or_local_path`, or use a local video path directly. An image note already exposes its images through `resolve_link`.

Start with 4–6 frames (`count` defaults to 6). With `include_images=true`, inspect the MCP `ImageContent` blocks and use the corresponding metadata timestamps when describing visible events. When timestamps are null, describe the images in their returned order. Distinguish sampled observations from claims about the whole video. Use `include_images=false` when only output paths and metadata are needed.

For `ffmpeg_unavailable`, relay the local installation or `SOCIAL_READER_FFMPEG_PATH` hint. A missing ffprobe permits sampling without timestamps. On `auth_required`, name the appropriate `SOCIAL_READER_<PLATFORM>_COOKIES_FILE` setting and let the user configure their own local Netscape export. Configured exports are tried automatically after an access denial or rate limit. Pass `use_byo_cookie=true` when the user requests authenticated access, such as higher Bilibili resolutions. X metadata uses public FxEmbed. Its cookie slot applies to transcript and frame acquisition. Never open a desktop browser or request passwords, cookie contents, or browser profiles.
