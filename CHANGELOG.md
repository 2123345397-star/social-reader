# Changelog

All notable changes to `social-reader` are documented in this file.

## [0.3.6] - 2027-01-01

### Fixed
- **X long-form (Article) reading**: shared streaming HTTP layer with completeness checks (Content-Length/gzip) and retries (3 attempts) so truncated FxEmbed JSON / `IncompleteRead` no longer fails resolve/read; `/<handle>/article/<id>` is parsed natively (entityMap markdown/tweets/video), `/i/article/<id>` returns a clear `not_found` hint, and yt-dlp `Unsupported URL` is mapped to a meaningful status.
- **Douyin long-form**: truncation retries, title dedup, `article_info`/`seo_info`, `/article/` and `/gallery/` aliases, note/video cross-kind classification; `download_douyin_video` rejects notes.
- **Search recall**: Bing is now tried before DuckDuckGo in `auto`, DDG has a 60s cooldown after rate limiting, Bing News RSS for X with `/news/apiclick` unwrapping, and relevance filtering checks title + snippet + URL. Redirects are limited to same-domain public Bing/YouTube (https downgrade blocked; none for credentialed providers).

### Added
- **YouTube search** (`search youtube`, `--provider youtube`, MCP `search_social_links`) via Innertube with `ytInitialData` fallback.
- **Instagram adapter** (`resolve` / `read` / `search` diagnostics) with embed/public-page parsing, explicit unsupported/auth reasons, and optional BYO cookies/proxy (`SOCIAL_READER_INSTAGRAM_COOKIES_FILE`, `SOCIAL_READER_INSTAGRAM_PROXY`).

## [0.3.5] - 2026-12-30

### Fixed
- **P0: Eliminate `SIGABRT` (exit 134) after ASR timeout + cross-process concurrency guard + visual budget reserve (`_asr_worker.py`, `transcript.py`, `cli.py`, `config.py`)**: Isolated CLI native faster-whisper/ONNX execution into a terminable child worker process (with `find_spec` pre-check in parent, private JSON stage events, and `terminate -> kill -> wait` reaping under a lifecycle lock before exit); replaced the process-local ASR semaphore with cross-process OS file-lock slots (`fcntl.flock` / `msvcrt.locking`); reserved visual budget (`--keyframes-reserve` / `SOCIAL_READER_KEYFRAMES_RESERVE_SEC`, default `min(25s, 28%)` when `>10s` remains) in `read` so ASR overruns cannot starve keyframes/OCR.
- **P1: Preserve completed stage diagnostics & timings on timeout (`_asr_worker.py`, `transcript.py`, `cli.py`, `schemas.py`)**: Retained `subtitle_status` (`no_public_subtitles`, `auth_required`, etc.), set `asr_status="timeout"` and active `timeout_stage`/`error.stage`, and preserved completed `download_ms`/`decode_ms`/`vad_ms`/`model_load_ms` and warnings across timeouts.
- **P1: Explicit `display_title_source` & empty-body verified-media search retention (`schemas.py`, `search/pipeline.py`)**: Added `ResolveResult.display_title_source` (`title` / `text_content` / `placeholder`) and separated primary body/tag evidence from author-only metadata so generic placeholders and unrelated author names no longer discard verified video hits when falling back to capped index clues, while contradictory real bodies are still rejected.
- **P1: Explicit `ResolveResult.media_status` (`schemas.py`, `adapters/x.py`, `adapters/douyin.py`, `adapters/bilibili.py`, `adapters/_ytdlp.py`, `cli.py`)**: Distinguished `confirmed_av`, `confirmed_non_av`, and `unknown` so `read` skips X subtitles/ASR/keyframes only on confirmed non-AV posts and keeps fallback paths open when media status is unknown.
- **P1: True interval intersection for `effective_speech_coverage_ratio` (`transcript.py`)**: Merged and intersected VAD speech intervals with deduplicated ASR segment intervals, reporting `speech_overlap_seconds`, `vad_speech_overlap_ratio`, and `effective_speech_coverage_method` (`interval_intersection` vs `upper_bound_estimate`).
- **P1: Upstream search index coverage diagnostic & opt-in `doctor --test-search` (`schemas.py`, `search/pipeline.py`, `cli.py`)**: Added `no_upstream_coverage` status when all succeeding providers return only off-platform links (`normalized_hits == 0` with `filtered_wrong_platform > 0`), added bounded simplified `site:` fallback queries, and added offline-by-default `doctor --test-search` SSRF/TLS-guarded connectivity probes for configured providers.
- **P2: ASR confidence vs reliability, configurable preview caps, opt-in `--fast-visual`, MCP 2.x compatibility & signed-URL output redaction (`cli.py`, `config.py`, `keyframes.py`, `ocr.py`, `server.py`, `schemas.py`)**:
  - Kept `reliable_transcript_available=False` and `accuracy_verified=False` for `tiny` local ASR regardless of `avg_logprob`.
  - Added `--max-height` / `SOCIAL_READER_PREVIEW_MAX_HEIGHT` (default `720`, `read --fast` defaults to `480`) and `--max-download-mb` / `SOCIAL_READER_MAX_DOWNLOAD_MB` (capped at `256` MiB), plus opt-in `--fast-visual` short-clip frame reduction and static duplicate OCR skipping.
  - Made `server.py` and `tests/test_server.py` compatible with both MCP 1.x (`structuredContent`/`mimeType`) and MCP 2.x (`structured_content`/`mime_type`), and redacted signed query URLs in serialized CLI/MCP payloads.

## [0.3.4] - 2026-12-28

### Fixed
- **P0: Separate `verified_hits` from `unverified_fallback_hits` (`search/pipeline.py`)**: Unverified or failed candidates (e.g. `auth_required` from DDG) no longer consume verified video quota or block fallback to subsequent providers (e.g. Bing) that return stream-verified videos; unverified candidates only backfill when verified hits are exhausted.
- **P1: Primary-evidence post-resolve relevance & provenance (`search/pipeline.py`, `schemas.py`)**: Post-resolve relevance now evaluates verified resolved metadata (`title`, `text_content`, `author`, `tags`) as primary evidence without letting stale search snippets mask irrelevant posts, recording both `pre_resolve_relevance` and `post_resolve_relevance`.
- **P1: Accurate `provider_used` / `providers_used` / `discovery_provider` (`search/pipeline.py`, `schemas.py`)**: Derived `provider_used` and `providers_used` from the final returned hits instead of locking to the first provider whose candidates were later filtered out, while preserving `discovery_provider`.
- **P1: Separated `search_ms` vs `resolve_hits_ms` timings & per-query deadline checks (`search/pipeline.py`)**: Stopped double-counting metadata resolve time inside `search_ms`; added per-query `remaining()` checks so budget exhaustion stops launching extra queries and preserves already-discovered candidates as `skipped`/`timeout` instead of dropping them.
- **P1: Stage-aware ASR/download error messages & CLI error context (`transcript.py`, `cli.py`)**: Stopped `_asr_error` from mislabeling `download` stage failures as Hugging Face model download errors; preserved known `platform`/`id`/`canonical_url` and sanitized stage/exception type in `cli._call` fallback errors.
- **P2: Short-circuit X non-AV posts, `limit_returned`, and VAD-bounded speech coverage (`cli.py`, `search/pipeline.py`, `transcript.py`)**: Skipped `transcript` and `keyframes` on resolved X posts with no video/audio streams; added `resolve_summary.limit_returned`; added `asr_metrics.effective_speech_coverage_ratio`.

## [0.3.3] - 2026-12-28

### Fixed
- **P0: Concurrent `--resolve` preserves hits completed before deadline (`search/pipeline.py`)**: Replaced submission-order `future.result(timeout=rem)` waiting with `concurrent.futures.wait(..., timeout=rem)` so a slow first candidate never clobbers faster completed hits before the deadline; only truly pending futures are marked `timeout` and cancelled.
- **P0: `--video-only` / `--media-type` over-collection & batched backfill (`search/pipeline.py`)**: Treated `limit` as the final returned count rather than pre-resolve truncation; over-collects candidates (`candidate_cap`) and resolves in bounded batches, backfilling past text-only or irrelevant hits (and across fallback providers when needed) within budget.
- **P1: Weak genre tokens, exact `@handle` matching, anchored `--expand-sug`, and post-resolve relevance re-evaluation (`search/pipeline.py`)**:
  - Separated generic genre words (`video`, `视频`, `教程`, etc.) from core entity tokens so matching only a genre word yields `low` (`weak_genre_token_only`).
  - Replaced substring `@handle` matching with exact URL author path and standalone mention boundaries so `@NASA` never matches `@NASAFake`.
  - Constrained `_select_expansions` strictly to suggestions anchored to original query core entities so unrelated `sug` terms are never executed.
  - Re-evaluated relevance after `--resolve` using verified `title`, `text_content`, `author`, and `tags`, dropping unrelated hits and backfilling.
- **P1: Bing RSS redirect unwrapping & `read --ocr` auto-keyframes (`search/providers.py`, `cli.py`)**: Decoded `bing.com/ck/a` (`u=a1...` base64url) and `/alink/` redirect URLs before normalization; auto-enabled keyframes (and `prefer_muxed=True` with `--asr`) when `read` is invoked with `--ocr` without `--keyframes`.
- **P2: Granular normalization diagnostics, `doctor --cloud` notes, Douyin outro cap & ASR accuracy note (`schemas.py`, `search/pipeline.py`, `cli.py`, `keyframes.py`)**:
  - Added `filtered_invalid_url`, `filtered_wrong_platform`, `filtered_unsupported_path`, and `filtered_duplicate` counters to `ProviderAttempt` with clear zero-normalized and high-irrelevant warnings.
  - Added `last_status_scope: "current_process"` and `douyin_sug_note` in `social-reader doctor`, and `transcript_accuracy_note` in `ReadResult.quality_summary` for local ASR.
  - Capped Douyin keyframe/OCR sampling windows to `metadata_duration_sec` when `playwm` appends an outro watermark tail (`> 1s` longer than metadata duration).

## [0.3.2] - 2026-12-28

### Fixed
- **Search outcome status & `provider_attempts` (`search/pipeline.py`, `schemas.py`)**: Stopped masking clean zero-result fallback searches with an earlier provider's `rate_limited` error; added `SearchResult.status` (`ok` / `partial_success` / `no_results` / `provider_blocked` / `timeout` / `invalid_input`), `partial_success`, and per-provider `provider_attempts` counts (`queries_run`, `duration_ms`, `raw_hits`, `normalized_hits`, `filtered_irrelevant`, `filtered_media_type`, `accepted_hits`).
- **Unified relevance scoring across all search providers (`search/pipeline.py`)**: Replaced Bing-only relevance checks with unified `_assess_relevance` across DDG, Bing, SearXNG, Search API, and sidecar (matching `@handle`, exact query, CJK entities/bigrams, Latin words, and expanded queries), preventing irrelevant DDG hits from blocking Bing fallback.
- **Query expansion on zero base hits (`search/pipeline.py`)**: Removed the `prov_added > 0` gate so `--expand-sug` runs up to 2 high-relevance expanded queries even when the original query returns 0 hits, recording `original_query`, `applied_queries`, and per-hit `applied_query`.
- **Decoupled `--resolve` enrichment, per-hit error reporting & cooperative cancellation (`search/pipeline.py`, `_media_cache.py`)**: Replaced `ThreadPoolExecutor` with bounded daemon threads + `cancel_event` so CLI exit never hangs on slow resolves; stopped `@timed` from clobbering already-discovered search hits when `--resolve` times out; added per-hit `resolve_status` (`ok`/`failed`/`timeout`/`skipped`), sanitized `resolve_error_code`/`resolve_error_message`, and accurate `resolve_summary` counts.
- **OCR `scan_coverage`, spatial watermark filtering & ASR `quality_summary` (`ocr.py`, `cli.py`)**: Fixed `scan_coverage` so mixed full-frame + subtitle frames accurately report `"mixed"` alongside `attempted_full_frame_ratio` / `final_full_frame_ratio` / `final_subtitle_frame_ratio`; filtered corner/bottom-right Douyin digit IDs spatially before line joining (preserving raw lines in `--ocr-debug`) and tightened adjacent similar-line merging; added `overall_quality`, `transcript_review_recommended`, and `review_hint` in `ReadResult.quality_summary`.

### Added
- **Video-focused search filtering (`--video-only` / `--media-type` / MCP `media_type`)**: Classifies `SearchHit.media_type` (`video`/`image`/`text`/`unverified`) and `media_verified`, filters known non-video URLs (`/note/`, `/photo/`), and prioritizes stream-verified video hits when `--resolve` is enabled.
- **Search provider diagnostics in `social-reader doctor` (`cli.py`)**: Reports configured compliant search providers (SearXNG / Search API / Sidecar), active fallback order, and sanitized last-attempt status without leaking credentials.

## [0.3.1] - 2026-12-28

### Fixed
- **Bing RSS relevance filtering (`search/pipeline.py`)**: Added lightweight query-token matching (handles, Latin words, CJK >=2-char fragments) on Bing RSS hits (`title + snippet + canonical_url`) to filter irrelevant cloud-IP drift results (e.g. unrelated tweets) and emit explicit `low_relevance` warnings.
- **Empty `--expand-sug` warning (`search/providers.py`)**: Emitted a clear warning when Douyin suggest returns HTTP 200 with an empty suggestion list instead of silently returning `expanded_queries: []`.
- **Search security & resilience audit (`url_guard.py`, `search/providers.py`, `search/pipeline.py`)**:
  - Routed POST Search APIs (Tavily / Serper) through `guarded_stream(..., content=...)` for DNS pinning, `--cloud` proxy/system CA support, and bounded streaming.
  - Hardened JSON parsing across all search providers (`_parse_json_object`), rejected `<!DOCTYPE`/`<!ENTITY` in Bing RSS XML, and sanitized sidecar handle/field types and soft-fail warning strings.
  - Fixed fallback chain stopping prematurely when a provider returned only out-of-domain URLs (0 normalized hits), caught `TimeoutError` inside the search loop to preserve partial hits, and switched `--resolve` `ThreadPoolExecutor` cleanup to `shutdown(wait=False, cancel_futures=True)` so timeouts never hang on exit.

## [0.3.0] - 2026-12-28

### Added
- **3-layer login-free search for Douyin & X (`search/`, `cli.py`, `server.py`, `schemas.py`, `config.py`)**:
  - Added CLI subcommand `social-reader search <douyin|x> "<query>"` (`--limit`, `--resolve`, `--provider auto|searxng|ddg|bing|api|sidecar`, `--expand-sug`, `--lean`, `--total-timeout`, `--cloud`, `--allow-fake-ip`, `--progress`) and 5th MCP tool `search_social_links`.
  - **Layer 1 (Default discovery)**: Supports self-hosted SearXNG (`SOCIAL_READER_SEARXNG_URL`), Search API (`SOCIAL_READER_SEARCH_API_KEY` + `SOCIAL_READER_SEARCH_API_PROVIDER=tavily|serper|brave|bing`), and zero-key DuckDuckGo HTML / Bing public RSS fallback, with strict domain allowlist filtering, canonical URL normalization, deduplication, `@handle` support on X, and bounded 3-worker `--resolve` respecting `_deadline.py` budgets.
  - **Layer 2 (Explicit opt-in sidecar)**: Supports `DOUYIN_API_BASE_URL` + `SOCIAL_READER_DOUYIN_SEARCH_PATH` (`/api/douyin/search`) and `SOCIAL_READER_X_SEARCH_API_URL`, strictly checked via `url_guard.py`, with automatic warning and fallback to Layer 1 on 403/412/timeout.
  - **Layer 3 (Lightweight query expansion)**: `--expand-sug` calls the unauthenticated Douyin suggest endpoint with a 3s cap and soft-fails to `warnings` without blocking main search.
- **Offline test coverage (`tests/test_search.py`, `tests/test_server.py`)**: Added full offline MockTransport tests for all providers, SSRF blocking, Douyin/X normalization & dedup, sidecar fallback, `--expand-sug` soft-fail, bounded `--resolve` partial timeout, CLI, and 5-tool MCP registration.

## [0.2.11] - 2026-12-28

### Fixed
- **Whisper tail repetition hallucination truncation & confidence downgrade (`transcript.py`)**: Added consecutive single-character and short n-gram (1–4 chars / 1–3 words, `>= 6` repeats) detection in `_segments()` to truncate hallucinated repetition tails while preserving earlier valid speech, mark `asr_metrics.repetition_detected = True`, downgrade `model_confidence`/`quality` to `low`, and emit a clear warning.
- **Silence cached Douyin `resolve` progress noise (`keyframes.py`)**: Checked `has_cached_lookup("post", url, settings, "douyin")` before `resolve_douyin` inside `_remote_media` so warm cache hits no longer emit redundant `resolve start`/`resolve done 0ms` lines during `download`.

## [0.2.10] - 2026-12-28

### Fixed
- **OCR `auto` mode top-title coverage (`ocr.py`)**: Always scan the full frame in `auto` mode (merging any subtitle-only lines missing from full frame) so upper-half titles are never dropped when bottom captions exist, and expose `ocr_metrics.scan_coverage` (`full_frame` / `subtitle_only` / `mixed`).
- **Accurate OCR word-retention ratios (`ocr.py`)**: Split `retained_word_ratio` into `confidence_pass_word_ratio` (words passing confidence/size thresholds) and `accepted_word_ratio` (words inside lines accepted by `_meaningful()`), preventing rejected high-confidence gibberish like `eS io` from reporting 100% retention.
- **Conservative `reliable_transcript_available` for `tiny` ASR (`cli.py`, `schemas.py`)**: Added `transcript_confidence` alongside `transcript_quality`, and prevented `tiny` model `medium` confidence from setting `reliable_transcript_available=True` (without failing `ok` / `content_read`).
- **Preserve VAD diagnostics on `no_speech_vad` (`transcript.py`)**: Populated `asr_metrics` (`audio_duration_sec`, `speech_seconds`, `speech_ratio`, `asr_skipped_reason="no_speech_vad"`) before returning early when speech is under 0.5s.
- **Preserve subtitle timeout queue/wait timings (`transcript.py`)**: Passed a dedicated dict to `run_with_timeout` and merged `subtitles_queue_ms` and `subtitles_worker_wait_ms` into the returned `target.timings_ms` so platform replacements no longer discard them.

### Added
- **Separated `quality_summary` & rate-limit ASR skip reason (`cli.py`, `schemas.py`)**: Added `ReadResult.quality_summary` separating execution status (`ocr_status`) from quality (`ocr_quality`), and marked `stages.asr="skipped_due_to_rate_limit"` when subtitles hit `rate_limited` with `--asr` enabled.

## [0.2.9] - 2026-12-28

### Fixed
- **Per-stream negative caching & dedicated `negative_cache_hit` (`keyframes.py`, `_media_cache.py`, `schemas.py`)**: Removed the global `too_large` cache key so an oversized audio stream never blocks video frames (and vice versa). Negative cache keys now strictly bind `(url, kind, format, size_limit)`, positive media cache is always checked first, and negative hits report `negative_cache_hit=True` (`media_cache_hit=False`) instead of conflating with reused media.
- **Unified `UrlGuardError` negative-cache boundary for Douyin/X direct links (`keyframes.py`)**: Caught `UrlGuardError` inside `_remote_media` so deterministic direct-link failures like `too_large` are cached per stream kind while transient network errors are never cached.
- **No false `too_large` when file is missing (`keyframes.py`)**: Removed the fallback that classified any missing output file under `max_filesize` as `too_large` (e.g. `filesize=42` with missing file); `too_large` now triggers only on verified size or explicit limit exceedance, returning `upstream_error` otherwise.
- **Absolute deadline across timeout pool queue + execution (`_deadline.py`, `transcript.py`)**: Tracked a single absolute `deadline_at` across semaphore acquisition and `future.result`, preventing queue wait from extending stage timeouts, and recorded `queue_wait_ms` and `worker_run_ms`.
- **OCR brand-token preservation, coverage/retention metrics & multi-PSM fallback (`ocr.py`, `schemas.py`)**: Fixed `_meaningful()` rejecting valid mixed-case/brand terms (`iPhone`, `iPhone 16`, `iOS app`, `eBay seller`, `X AI`); added `ocr_metrics` (`readable_frame_ratio`, `high_quality_frame_ratio`, `retained_word_ratio`, `avg_confidence`) so overall `high` requires frame coverage, high-frame share, and word retention; added narrow subtitle band (`--psm 7`) and sparse full-frame (`--psm 11`) candidates in `auto` mode.
- **ASR empty-segment rating & low-confidence `ReadResult` distinction (`transcript.py`, `cli.py`, `schemas.py`)**: Fixed empty `segments` / `avg_logprob=None` defaulting to `high` (now `none` / `low`); added VAD `speech_seconds`, `speech_ratio`, and `segment_coverage_ratio` to `asr_metrics`; added `transcript_quality`, `reliable_transcript_available`, and `visual_content_available` to `ReadResult` and marked low-confidence ASR as `partial_success=True`.

### Added
- **Cold-start ASR download progress note & `--fast` help (`transcript.py`, `cli.py`)**: Emitted approximate model download size in `--progress` on cold `model_load` (e.g. `base ~142 MB`), and documented pairing `--fast` with `--no-subtitles`.

## [0.2.8] - 2026-12-28

### Fixed
- **OCR real TSV output & zero synthetic `85.0` confidence (`ocr.py`, `cli.py`)**: Replaced Tesseract's `configs/tsv` dependency (`tsv` arg) with explicit `-c tessedit_create_tsv=1`, validated TSV headers and `stderr`, deleted the fallback that fabricated `85.0` confidence on plain-text output (returning `ocr_confidence=None` and capping quality at `low` when TSV is absent), added random short-Latin / mixed-case / symbol-shard penalties to reject gibberish like `eS io` / `Sic co Sao` / `4 . ms p AAA NG`, and added `tesseract.tsv_supported` to `social-reader doctor`.
- **`too_large` error code, bounded negative caching & X lower-bitrate MP4 fallback (`schemas.py`, `url_guard.py`, `adapters/_ytdlp.py`, `keyframes.py`, `_media_cache.py`, `adapters/x.py`)**: Added `ErrorCode="too_large"` for videos exceeding the 256 MB cap (instead of `upstream_error` / "Check connectivity"), cached `too_large` and per-stream-kind YouTube access denials (`HTTP 403`/`429`) for up to 60s within a process to avoid wasted duplicate downloads (without blocking distinct video/audio streams), and preserved lower-bitrate X MP4 variants as automatic fallbacks when a 4K variant hits `too_large`.
- **Bounded isolated timeout concurrency & cooperative cancel signal (`_deadline.py`)**: Added a bounded worker semaphore (`max 8`) and `cancel_event` `ContextVar` to `run_with_timeout` so long-running MCP servers cannot accumulate unbounded hung threads and cooperative loops abort immediately on timeout.
- **Douyin / CDN HTTP 5xx download retry (`url_guard.py`)**: Added up to 2 budget-bounded backoff retries on transient HTTP `500`/`502`/`503`/`504` responses during guarded public media downloads.

### Changed
- **ASR confidence semantics (`transcript.py`)**: Added `model_confidence`, `confidence_note` (clarifying `avg_logprob` reflects internal model confidence rather than transcription accuracy), and `model_hint` when using `tiny` to recommend `base`/`small` for domain terminology.

## [0.2.7] - 2026-12-28

### Fixed
- **True per-stage timeouts & hard-bounded blocking subtitle cancellation (`_deadline.py`, `adapters/youtube.py`, `adapters/_subtitles.py`, `transcript.py`, `cli.py`, `config.py`)**: Added configurable stage budgets (`--resolve-timeout` default `15s`, `--subtitles-timeout` default `20s`) and a daemon-thread hard-timeout runner (`run_with_timeout`) covering the entire public subtitle flow (`youtube-transcript-api` + `yt-dlp` fallback + download), preventing a hung YouTube subtitle lookup from exhausting the 90s total budget and starving `keyframes`/ASR. Added `subtitle_lookup_ms`, `subtitle_fallback_ms`, `subtitle_download_ms`, `timeout_stage`, and stage-specific timeout hints.
- **YouTube original audio track selection (`adapters/_ytdlp.py`)**: Ranked audio streams to exclude `dubbed-auto` / auto-dubbed tracks first, prefer `original` / `language_preference > 0` and original video language match, and use bitrate only as tie-breaker.
- **Reliable OCR quality scoring & static watermark filtering (`ocr.py`, `keyframes.py`, `schemas.py`, `cli.py`)**: Added confidence thresholds (`>= 75` for `high`), symbol/single-character noise filtering, cross-frame static `@handle`/watermark deduplication, `medium`/`noisy` quality tiers, per-frame `ocr_confidence`/`ocr_quality`/`ocr_region`, optional `--ocr-debug` (`ocr_raw_text`), and a bounded global OCR worker semaphore (`SOCIAL_READER_OCR_MAX_WORKERS`).
- **Fix X duplicate video downloads & add media cache diagnostics (`keyframes.py`, `_media_cache.py`, `schemas.py`)**: Stopped misclassifying muxed MP4s with missing `yt-dlp` `vcodec`/`acodec` metadata as `audio`, added `ffprobe` stream-type verification (`muxed` / `audio_only` / `video_only`), surfaced `media_cache_hit`, `cache_kind`, `download_count`, `downloaded_bytes`, and `media_stream_kind`, and emitted final download byte counts in `--progress`.
- **Cleaner `display_title` & ASR-success subtitle downgrade (`schemas.py`, `transcript.py`)**: Stripped trailing `t.co`/URLs and skipped emoji-only/hashtag-only lines when deriving `display_title` (falling back to `Author - platform kind - date`), and replaced cookie-prompting subtitle warnings with a clear local-ASR-succeeded note when ASR succeeds after subtitle `auth_required`.

### Added
- **Concurrent ASR CPU/worker controls, `--fast` tier, RTF telemetry & Simplified Chinese prompt (`transcript.py`, `config.py`, `cli.py`, `schemas.py`)**: Auto-detected cgroup/host CPU limits for `WhisperModel(cpu_threads=...)` (`SOCIAL_READER_ASR_CPU_THREADS`), bounded concurrent CPU ASR runs via semaphore (`SOCIAL_READER_ASR_MAX_CONCURRENT`), added `--fast` (`tiny` tier), populated `asr_metrics` (`model_cache_hit`, `cpu_threads`, `queue_wait_ms`, `rtf`, `avg_logprob`, `quality`) with low-confidence hints, and passed `initial_prompt="以下是简体中文内容。"` when Simplified Chinese (`zh`/`zh-cn`/`zh-hans`) is requested.
- **Dual MCP 1.x + 2.x CI matrix (`.github/workflows/ci.yml`, `tests/test_server.py`)**: Added a dedicated `test-mcp-v2` CI job verifying all 4 MCP tools end-to-end on `mcp>=2,<3` alongside the locked `mcp 1.x` suite.

## [0.2.6] - 2026-12-28

### Fixed
- **Preserve raw upstream error & risk-control codes (`adapters/_ytdlp.py`, `adapters/bilibili.py`)**: Exposed the matched HTTP status or Bilibili business code (`HTTP 412`, `code -412`, `code -352`, `v_voucher`, `HTTP 429`) in `rate_limited` messages instead of collapsing them into a generic rate-limit string, making datacenter IP risk-control distinguishable from real throttling.
- **Deduplicate `--progress` resolve logs & skip redundant X subtitle fallback (`_media_cache.py`, `adapters/x.py`, `transcript.py`, `keyframes.py`)**: Silenced `resolve start`/`done 0ms` progress noise for canonical URLs and warm lookup-cache hits, and returned `no_transcript` immediately when FxEmbed already resolved a public X video with no captions (avoiding a ~3s unauthenticated `yt-dlp` roundtrip).
- **YouTube keyframe failure diagnostics & cover fallback (`adapters/_ytdlp.py`, `adapters/youtube.py`, `keyframes.py`, `cli.py`)**: Preserved specific download HTTP status codes (`HTTP 401`/`403`/`429`) and signature/token-expiry vs bot-check details in `ErrorInfo.message`, and surfaced the available resolved cover thumbnail (or `hqdefault.jpg` fallback) in `warnings` and `error.hint` when keyframe download fails.

### Added
- **`ResolveResult.display_title` fallback (`schemas.py`)**: Populated `display_title` automatically from `title` or the first non-empty line of `text_content` (truncated to 120 chars) so native X video/text posts with `title: null` always expose a clean display title for downstream callers.
- **`mcp>=1.2.0,<3` compatibility & no-`python3-venv` install docs (`pyproject.toml`, `server.py`, `docs/cloud-agents.md`, `README.md`)**: Added dual support for `mcp` 1.x (`FastMCP`) and `mcp` 2.x (`MCPServer`), relaxed `mcp` dependency to `<3` to avoid conflicts with preinstalled `mcp 2.4.0`, and documented isolated user-space installation on minimal VMs lacking `python3-venv`.

## [0.2.5] - 2026-12-28

### Fixed
- **Disable ONNX Runtime & ASR telemetry before VAD/Whisper init (`transcript.py`)**: Set `HF_HUB_DISABLE_TELEMETRY=1`, `DO_NOT_TRACK=1`, `ORT_DISABLE_TELEMETRY=1`, and `HF_HUB_DISABLE_PROGRESS_BARS=1`, and invoked `onnxruntime.disable_telemetry_events()` inside the OS fd-1 stdout guard before Silero VAD or Whisper initialization, preventing non-essential Microsoft telemetry from tripping cloud security checks.
- **Global shared deadlines, per-stage timeouts & bounded transient retries (`_deadline.py`, `url_guard.py`, `adapters/youtube.py`, `adapters/x.py`, `adapters/_ytdlp.py`)**: Added `ErrorCode="timeout"` with `ErrorInfo.stage`, raised default per-request timeout from `15s` to `30s` with a `90s` shared total budget (`--timeout` / `--total-timeout`), capped `yt-dlp` internal retries to `1`, bounded YouTube fast-path/fallback captions with `(connect, read)` timeouts, and added up to 2 backoff retries (`0.4s` / `1.0s`) for transient X SSL handshake/connection timeouts (never retrying auth/404/412/429/TLS verification errors).
- **Accurate Bilibili risk-control & YouTube access-restriction classification (`adapters/bilibili.py`, `adapters/_ytdlp.py`, `cli.py`)**: Prioritized HTTP `412` / `-352` / `v_voucher` as `rate_limited` (distinguishing explicit API `-404` / `404` for `not_found`), halted redundant downstream calls on terminal resolve denials while preserving resolved metadata, and verified distinct `av1` (`BV1xx411c7mQ`) vs `av2` (`BV1xx411c7mD`) mappings with `?p=` retention.
- **Pixel-level blank/transition & duplicate frame avoidance (`keyframes.py`)**: Replaced the JPEG byte-size-only check with a single batched `64×36` grayscale FFmpeg analysis scoring luminance, standard deviation, edge density, and adjacent-frame difference, reliably catching watermarked near-white transition frames and frozen duplicates within bounded retries.
- **OCR CPU control & background noise filtering (`ocr.py`, `schemas.py`)**: Set `OMP_THREAD_LIMIT=1` per Tesseract subprocess (max 3 workers), capped `full` OCR input to 1280px grayscale, added `auto` OCR region mode, filtered low-confidence/corner-watermark/background gibberish, and added `ocr_quality` (`high` / `low` / `none` / `unavailable`).

### Added
- **Cloud one-shot mode, explicit Fake-IP, `doctor` command & optional `[asr]` extra (`cli.py`, `config.py`, `pyproject.toml`)**: Added `--cloud` (auto-trusts configured env proxies + system CAs while keeping TLS verification enabled and Fake-IP strictly opt-in via `--allow-fake-ip`), `social-reader doctor` sanitized JSON environment diagnostics, `[project.optional-dependencies] asr` (`faster-whisper>=1.1,<2`, `numpy>=1.26`; default install remains zero GPL/AGPL), and graceful `asr_unavailable` degradation to keyframes/OCR in `read`.
- **Rich `ReadResult` content status, `--progress` stderr logging & `--lean` output (`schemas.py`, `cli.py`, `server.py`)**: Added `content_read`, `partial_success`, `content_status` (`transcript` / `visual` / `mixed` / `metadata_only` / `unavailable`), and per-stage `stages` statuses; added `--progress` sanitized stage/byte progress on `stderr` with full timing accounting (`resolve_ms`, `probe_ms`, `import_ms`, etc.); added `--lean` / `lean=True` omitting null fields and duplicate contact-sheet metadata; preferred muxed `<=720p` streams in compound `read` to minimize duplicate downloads.

## [0.2.4] - 2026-12-27

### Fixed
- **Protect `stdout` JSON & MCP stdio from native C/C++ output (`cli.py`, `transcript.py`)**: Redirected both Python `sys.stdout` and OS file descriptor `1` to `stderr` under a reentrant lock during CLI execution and all native `faster-whisper`/`ctranslate2` calls, preventing UCX or native library messages from corrupting `json.loads()` or MCP JSON-RPC.
- **Detect missing Tesseract language packs before OCR (`ocr.py`)**: Cached `tesseract --list-langs` probes (reading both `stdout` and `stderr`) and checked per-frame `stderr` even on exit code `0`, emitting explicit missing-pack warnings instead of silently falling back to English on Chinese frames.
- **Classify video-only files as `no_transcript` (`transcript.py`)**: Detected FFmpeg missing-audio-stream errors on `-map 0:a:0` and returned `no_transcript` with a visual/OCR hint instead of `upstream_error`.
- **Bilibili `av<id>` fallback to `BV` (`adapters/bilibili.py`, `keyframes.py`)**: Implemented offline deterministic `av_to_bv` conversion and automatic retry on `yt-dlp` `KeyError('bvid')` (preserving `?p=` page numbers) across `resolve`, subtitles, and media downloads.

### Added
- **Faster, timestamped OCR & blank-frame avoidance (`ocr.py`, `keyframes.py`, `schemas.py`)**: Added `--ocr-region subtitle|full` (default `subtitle` band crop), Tesseract TSV confidence filtering (`45–100`) with CJK-aware line reconstruction, parallel frame OCR, per-frame `KeyframeItem.ocr_text` + timestamped deduplicated `ocr_text`, and bounded blank/white/black transition frame resampling.
- **Short-link/lookup cache & stage timings (`_media_cache.py`, `transcript.py`, `adapters/`)**: Added `resolve_ms` and `import_ms` timings and a 64-entry TTL-bounded public redirect/post lookup cache (partitioned by proxy/CA/Fake-IP scope and bypassed for authenticated or injected calls).
- **Single-process compound CLI `social-reader read` (`cli.py`, `schemas.py`)**: Runs `resolve`, `transcript` (optional `--asr`), and `keyframes` (`--keyframes` or `--keyframes-on-no-speech`, `--contact-sheet`, `--ocr`) in one process so CLI-first cloud agents share the downloaded media and redirect caches without re-downloading.

## [0.2.3] - 2026-12-27

### Added
- **Pre-Whisper silence + Silero VAD gate & anti-hallucination filtering (`transcript.py`)**: Decodes 16 kHz mono PCM once via external FFmpeg + NumPy (bypassing PyAV `av 19.1.0` incompatibilities) and runs silence + bundled Silero VAD (`< 0.5s` speech) **before** loading or downloading `WhisperModel`, returning `no_transcript` with a visual/OCR hint instead of hallucinated text on non-speech videos. Enables `vad_filter=True`, `condition_on_previous_text=False`, and segment hallucination filters when speech is present.
- **Language forwarding, persistent model LRU & `--asr-model` override**: Normalizes and forwards the primary `--lang` / `languages` tag (e.g. `zh-CN` -> `zh`) to local ASR, caches up to 2 `WhisperModel` instances per process, adds validated `--asr-model` / `asr_model` overrides (`tiny`, `base`, `small`, etc.), supports local file paths in `get_transcript`, and classifies `socksio`, PyAV, DNS, TLS, Hugging Face, and inference failures into structured `ErrorInfo`.
- **Bounded process-local media reuse (`_media_cache.py`) & audio-only ASR streams**: Reuses downloaded media within a process across `transcript`, `keyframes`, and `audio` (default `SOCIAL_READER_MEDIA_CACHE_TTL=300`, 4 files / 256 MiB cap, hashed filenames, auth/cookie-revision isolated), and updates `yt-dlp` ASR downloads to `bestaudio[filesize<=256M]/bestaudio/best[height<=720]/best`.
- **Optional zero-GPL on-screen OCR (`ocr.py`)**: Added `--ocr` / `ocr=True` and `--ocr-lang` / `ocr_languages` on `extract_keyframes` using optional external Apache-2.0 Tesseract on native pre-tiled frames with adjacent-line deduplication and non-fatal warnings when unavailable.
- **Stage timings & duration provenance**: Added compact `timings_ms`, `metadata_duration_sec`, `media_duration_sec`, and `MediaItem.duration_source="metadata"` with automatic warnings when metadata and probed media durations differ by ≥1s.
- **SOCKS proxy support**: Added `socksio>=1,<2` (MIT) so `httpx` and Hugging Face model downloads work over `socks5://` / `socks5h://` proxies while keeping zero GPL/AGPL dependencies.

### Fixed
- **Contact-sheet width budget (`keyframes.py`)**: Subtracted `tile` margin and padding before computing even `tile_w`, ensuring `--max-width 1024` produces `<= 1024px` (exact `1024px` instead of `1036px`).
- **Token-saving `resolve_link` media compaction (`_ytdlp.py`) & leaner `SKILL.md`**: Compacted YouTube/Bilibili `media_urls` from dozens of raw formats/thumbnails down to at most 1 best video + 1 best audio + 1 best cover image (~95%+ smaller JSON) and trimmed `SKILL.md` for lower cloud-agent prompt overhead.

## [0.2.2] - 2026-12-27

### Fixed
- **Contact-sheet composition with odd tile widths (`keyframes.py`)**: Rounded `tile_w` down to an even pixel width (`tile_w -= tile_w % 2`) and added `force_divisible_by=2` to the FFmpeg `scale` filter in `_compose_sheet`, fixing FFmpeg 9.1 `pad` failures (`Padded dimensions cannot be smaller than input dimensions`) when using the default `count=6, max_width=1024` (`cols=3`, `tile_w=341`) or other odd-tile combinations. Added unit and real-FFmpeg regression tests.

### Added
- **Homepage demo showcase**: Embedded `assets/demo.gif` in `README.md` highlighting all 4 platforms (Douyin, X/Twitter, Bilibili, YouTube), speech transcripts, token-saving contact sheets, and audio A/V sync.

## [0.2.1] - 2026-12-27

### Added
- **Explicit trusted proxy & per-platform proxy support**: Added `SOCIAL_READER_TRUST_ENV_PROXY=1` (global opt-in) and per-platform `SOCIAL_READER_DOUYIN_PROXY`, `SOCIAL_READER_X_PROXY`, `SOCIAL_READER_BILIBILI_PROXY`, `SOCIAL_READER_YOUTUBE_PROXY` across all four HTTP stacks (`httpx`, `urllib`, `yt-dlp`, `requests`). Strict URL allowlists, literal-IP/credential rejection, hop-by-hop redirect validation, known media CDN allowlisting (`MEDIA_PROXY_DOMAINS`), and `.netrc`-disabled verified TLS stay enforced.
- **Verified system / custom root CA support**: Added `SOCIAL_READER_USE_SYSTEM_CERTS` (auto-enabled when `SSL_CERT_FILE`, `SSL_CERT_DIR`, `REQUESTS_CA_BUNDLE`, or `CURL_CA_BUNDLE` is set; explicit `0` disables auto-selection), enabling `yt-dlp` `compat_opts={"no-certifi"}`, system/bundle SSL contexts in `httpx`/`requests`/`urllib`, while strictly keeping TLS certificate and hostname verification enabled.
- **Actionable DNS & TLS error codes**: Extended `ErrorCode` with `dns_error` and `tls_error`, propagated `UrlGuardError.hint` across all adapters and tools, and surfaced sanitized diagnostic reasons (with credential/cookie redaction) instead of swallowing transport exceptions into generic `upstream_error`.
- **Bilibili 412 public view API fallback**: Removed the non-browser `User-Agent: social-reader/...` override on Bilibili `yt-dlp` requests and added a guarded fallback to `api.bilibili.com/x/web-interface/view` when `yt-dlp` hits HTTP 412 / rate-limiting (returning metadata & cover with a clear warning).
- **Optional `DOUYIN_API_TOKEN` Bearer auth**: Sends `Authorization: Bearer <token>` exclusively to the operator-configured `DOUYIN_API_BASE_URL` (never to Douyin share pages or media CDNs), plus realistic mobile headers on the share page.
- **Ephemeral cloud VM setup docs**: Updated `README.md`, `docs/cloud-agents.md`, `SECURITY.md`, `SKILL.md`, and `.env.example` with `uvx` zero-install usage, idempotent startup bootstrap, persistent volume `UV_TOOL_DIR`/`UV_TOOL_BIN_DIR`, accurate Fake-IP guidance, and honest cloud datacenter notes for Douyin and Bilibili.

### Fixed
- **Bilibili risk-control error classification**: Mapped HTTP `412`, `Precondition Failed`, `-352` / `(352)`, `风控`, `v_voucher`, and subtitle HTTP `412` to `rate_limited` with cloud/egress hints, using structured status inspection and bounded patterns so numeric video IDs no longer misclassify TLS/DNS errors.
- **X FxEmbed error propagation**: Stopped swallowing `OSError`/`ValueError` in `adapters/x.py` into `(0, {})`, surfacing `dns_error`, `tls_error`, and sanitized `upstream_error` with proxy/CA hints while preserving graceful v2 thread fallback.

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
