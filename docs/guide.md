# Social Reader guide

[English home](../README.md) · [简体中文](../README.zh-CN.md) · [Cloud agents](cloud-agents.md) · [Security](../SECURITY.md)

The home page installs [v0.3.5](https://github.com/2123345397-star/social-reader/releases/tag/v0.3.5). This guide covers the current checkout. To try unreleased changes, run `uv sync --frozen` in the repository and prefix each command below with `uv run --frozen`.

## Read the result

Use `resolve` for the post itself. Use `read` when the question depends on what a video says or shows. Replace `URL` with a supported link or quoted share text.

```sh
social-reader resolve "URL" --lean
social-reader read "URL" --keyframes-on-no-speech --lean
social-reader read "URL" --keyframes --start 12 --end 25 --count 4
```

`read` tries to resolve the post, fetches captions and optionally runs local recognition or samples frames. It reuses suitable downloads within that process. `--start` and `--end` limit frame sampling, not the transcript. Use `--no-transcript` to skip speech and `--no-contact-sheet` for separate images.

**On main**, `ok` and exit code 0 mean at least one stage succeeded. Inspect `partial_success`, `stages` and `error.stage` for missing pieces. A video can have a readable description and still have no accessible footage or transcript.

| `content_status` | Evidence available |
| --- | --- |
| `text` | Body text on a confirmed non-audio/video post |
| `transcript` | Nonempty speech transcript |
| `visual` | Sampled frames or text extracted from them |
| `mixed` | Both a transcript and visual evidence |
| `metadata_only` | The post resolved, but evidence of its main content is missing |
| `unavailable` | Neither the post nor usable content was available |

For example, a photo post with only body text and image links can produce these fields on main.

```json
{
  "ok": true,
  "post_text_available": true,
  "image_links_available": true,
  "visual_content_available": false,
  "content_read": true,
  "content_status": "text"
}
```

In v0.3.5 a photo URL alone can trigger a visual status. For photos use MCP `resolve_link(include_images=true)` and check the actual image blocks, up to four. A video thumbnail cannot establish what happens in the video. Confidence scores do not establish factual accuracy. Check names and technical terms against the source.

## Platforms

| Source | Best starting point | Limits |
| --- | --- | --- |
| X / Twitter | FxEmbed for public posts, long articles, photos and quotes. Add `--thread` for context. | FxEmbed availability varies. Public captions may be missing. Video acquisition can use yt-dlp. |
| Douyin | Paste the full share text or a video URL. Public share pages can also carry photo notes. | Cloud IPs often encounter challenges. See [optional API](#optional-douyin-api). Speech may need local ASR. |
| Bilibili | Use the full URL or a `b23.tv` link. There is a public view fallback for metadata. | HTTP 412, restricted resolutions and login-only captions are possible. |
| YouTube | Watch, Shorts, live and `youtu.be` links. The transcript API runs before yt-dlp. | Caption access and media downloads can fail independently. |

Only access material you have permission to read. If a platform requires login, rate-limits requests or presents a challenge, report the restriction. Don't infer speech from a title or description.

## Media tools

| Task | CLI | MCP |
| --- | --- | --- |
| Get cue times | `transcript "URL" --segments` | `get_transcript(include_segments=true)` |
| Sample one section | `keyframes "URL" --start 10 --end 20 --contact-sheet` | `extract_keyframes(start_sec=10, end_sec=20)` |
| Read on-screen text | `keyframes clip.mp4 --ocr --ocr-lang zh` | `extract_keyframes(ocr=true, ocr_languages=["zh"])` |
| Inspect cuts and beats | `audio clip.mp4 --events` | `extract_audio(include_events=true)` |

Install `ffmpeg` and `ffprobe` on `PATH` for media extraction, or set `SOCIAL_READER_FFMPEG_PATH` and `SOCIAL_READER_FFPROBE_PATH`. Neither binary is included. The CLI reports paths in JSON. MCP defaults to a tiled JPEG for frames and an audio summary without raw beat events. Use `include_audio=true` to request an audio block. Set `SOCIAL_READER_KEYFRAMES_DIR` to choose an output root.

### Speech and screen text

Public subtitles come first. To add local speech recognition (ASR) in a checkout, run `uv sync --frozen --extra asr`, then use the same environment for the CLI or MCP.

```sh
uv run --frozen --extra asr social-reader transcript clip.mp4 --asr --lang zh-CN
uv run --frozen --extra asr social-reader read "URL" --asr --keyframes-on-no-speech --ocr --ocr-lang zh
```

- `--asr` corresponds to `allow_local_asr=true`. Start with `tiny`. Try `--asr-model base` or `small` if the precise wording matters. Omit `--lang` for automatic detection. MCP can retain two models.
- With FFmpeg and NumPy, silence and voice activity checks can run before Whisper loads. Missing audio, silence and failed recognition have separate statuses. On PyAV incompatibility with faster-whisper 1.2.1, try `av<17` in an isolated ASR environment. The optional dependency may bundle GPL-enabled FFmpeg. See [licensing](../SECURITY.md).
- OCR requires Tesseract and language data (`chi_sim` and `eng` for Chinese). Set `SOCIAL_READER_TESSERACT_PATH` if needed. The default crop targets subtitles. Use `--ocr-region full` for slides or `auto` to retry empty crops. Check `ocr_quality` against the frames.

### Time and download budgets

```sh
social-reader read "URL" --asr --fast --keyframes --fast-visual --ocr --max-download-mb 64 --progress --lean
```

Fast preview requests up to 480p instead of the usual 720p. `--fast-visual` may reduce short clips to two or three frames and skip similar OCR frames. For small print or short-lived changes, omit both fast flags and set `--max-height` and `--count` (1–12) explicitly.

| Setting | Behavior |
| --- | --- |
| `--timeout` / `--total-timeout` | Request / whole-command budgets, initially 30 / 90 seconds. Raise the total for first-time model downloads. |
| `--progress` / `--lean` | Timing and byte counts go to stderr. Compact JSON stays on stdout. Inspect `timings_ms` to locate slow stages. |
| `--keyframes-reserve` | With over 10 seconds left, visual requests reserve 28% of remaining time up to 25 seconds by default. Overrides are capped at 80% of remaining time. |
| `SOCIAL_READER_MEDIA_CACHE_TTL` | Default 300 seconds within a process, up to four files and 256 MiB total. Set to 0 to disable reuse. Separate CLI runs have separate caches. |
| `SOCIAL_READER_MAX_DOWNLOAD_MB` / `SOCIAL_READER_PREVIEW_MAX_HEIGHT` | Preview size and resolution limits. The download ceiling is 256 MiB. |
| `SOCIAL_READER_ASR_MAX_CONCURRENT` / `SOCIAL_READER_ASR_CPU_THREADS` | CLI local ASR uses a worker process. Default one concurrent model slot per shared temporary directory. |

See [environment settings](../.env.example) for timeouts, network trust and device selection. Export values to the running process. Keep signed URLs and credentials private.

## Search

```sh
social-reader search x "alpine sunrise" --limit 3 --resolve --total-timeout 30
social-reader search douyin "日出" --video-only --resolve --limit 5
```

MCP accepts `search_social_links(platform="douyin", query="日出", media_type="video", resolve=true)`. Results depend on public indexes. `no_upstream_coverage` means the responding indexes found no usable target links. A known URL may still work directly.

On main, `social-reader doctor --test-search` sends a small test query to DuckDuckGo, Bing and configured providers. It may consume quota. Plain `doctor` stays offline. Compare `search.probes` with the real query's `provider_attempts`, especially successful queries, platform links, resolution errors and verified hits.

Optional sources include a public HTTPS SearXNG endpoint with JSON enabled (`SOCIAL_READER_SEARXNG_URL`), an authorized API (`SOCIAL_READER_SEARCH_API_PROVIDER` and `SOCIAL_READER_SEARCH_API_KEY`) or a trusted sidecar (`DOUYIN_API_BASE_URL` or `SOCIAL_READER_X_SEARCH_API_URL`). API providers include Tavily, Serper, Brave and Bing. Only enable a source if it improves relevant coverage.

## Optional Douyin API

For a trusted [Douyin API](https://github.com/Evil0ctal/Douyin_TikTok_Download_API) deployment, set `DOUYIN_API_BASE_URL` and optionally `DOUYIN_API_TOKEN`. The adapter sends the bearer token only to that base. It tries `/api/v1/douyin/video` with 202 polling and falls back to `/api/hybrid/video_data` on 404/405.

## Local cookies

Public access comes first. For authorized local use only, opt in with `--byo-cookie` or `use_byo_cookie=true`. Store Netscape cookie files outside the checkout (max 2 MiB). The reader filters active first-party entries into a temporary jar and leaves the source untouched. Never send personal cookies to cloud agents.

| Variable | Scope |
| --- | --- |
| `SOCIAL_READER_YOUTUBE_COOKIES_FILE` | YouTube metadata, subtitles and media |
| `SOCIAL_READER_BILIBILI_COOKIES_FILE` | Bilibili metadata, captions and higher resolutions |
| `SOCIAL_READER_X_COOKIES_FILE` | yt-dlp transcript and video access, never FxEmbed |
| `SOCIAL_READER_DOUYIN_COOKIES_FILE` | Official mobile share page only, never the API or media CDNs |

## Development

```sh
uv sync --dev --frozen
uv run --frozen pytest -q
```

For a stdio client pointed at a checkout, use `uv --directory /absolute/path/to/social-reader run --frozen social-reader-mcp`. The [product page](https://2123345397-star.github.io/social-reader/) is static HTML, CSS and JavaScript. It makes no requests to social platforms. To update the site, edit `docs/index.html` and `docs/site/` on `main`, then publish those two paths alongside `.nojekyll` at the root of the `gh-pages` branch.
