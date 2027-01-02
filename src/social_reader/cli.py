import argparse
import json
import math
import os
import subprocess
import sys
from collections.abc import Sequence
from concurrent.futures import Future, wait
from contextlib import nullcontext
from contextvars import copy_context
from dataclasses import replace
from importlib import import_module
from threading import Thread
from time import perf_counter

from . import __version__
from ._commands import extract_audio, extract_keyframes, get_transcript, resolve_link, search_social
from ._deadline import budget, operation, progress, remaining, run_with_timeout, timeout_error
from ._native import _binary, _disable_asr_telemetry, _native_stdout_to_stderr
from .config import CA_ENV, Settings


def _installed(*args):
    from .ocr import _installed

    return _installed(*args)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="social-reader",
        description="Read public X/Twitter, Douyin, Bilibili, YouTube, and Instagram posts, transcripts, and keyframes as JSON.",
    )
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_resolve = sub.add_parser("resolve", help="Read post metadata, long text, metrics, and media URLs.")
    p_resolve.add_argument("url_or_text", help="Post URL or pasted share text.")
    p_resolve.add_argument("--thread", action="store_true", help="Include X thread/reply context when available.")
    p_resolve.add_argument("--byo-cookie", action="store_true", help="Request direct local BYO cookie access.")

    p_transcript = sub.add_parser("transcript", help="Read timed speech captions or run optional local ASR.")
    p_transcript.add_argument("url_or_id", help="Video URL, share text, Bilibili BV/av ID, or prefixed ID (e.g. yt:<id>, ig:<shortcode>).")
    _speech_options(p_transcript)
    p_transcript.add_argument("--byo-cookie", action="store_true", help="Request direct local BYO cookie access.")

    p_frames = sub.add_parser("keyframes", help="Sample JPEG keyframes or a token-saving contact sheet via local FFmpeg.")
    p_frames.add_argument("url_or_local_path", help="Video URL, share text, supported ID, or local video path.")
    _frame_options(p_frames)
    p_frames.add_argument("--byo-cookie", action="store_true", help="Request direct local BYO cookie access.")

    p_audio = sub.add_parser("audio", help="Extract compressed MP3 audio and analyze BPM, beats, and A/V scene-cut sync.")
    p_audio.add_argument("url_or_local_path", help="Video/audio URL, share text, supported ID, or local file path.")
    p_audio.add_argument("--start", type=float, default=None, help="Optional clip start in seconds.")
    p_audio.add_argument("--end", type=float, default=None, help="Optional clip end in seconds.")
    p_audio.add_argument("--no-sync", action="store_true", help="Skip beat/scene-cut A/V sync analysis (audio only).")
    p_audio.add_argument("--events", action="store_true", help="Include raw beat and scene-cut timestamp arrays (summary only by default).")
    p_audio.add_argument("--out", default=None, help="Optional output directory for the extracted MP3.")
    p_audio.add_argument("--byo-cookie", action="store_true", help="Request direct local BYO cookie access.")

    read = sub.add_parser("read", help="Resolve and read in one process. Exit 0 if any stage succeeds.")
    read.add_argument("url_or_text")
    read.add_argument("--thread", action="store_true")
    read.add_argument("--byo-cookie", action="store_true")
    read.add_argument("--no-transcript", action="store_true")
    read.add_argument("--keyframes", action="store_true")
    read.add_argument("--keyframes-on-no-speech", action="store_true", help="Sample if transcription fails.")
    read.add_argument("--keyframes-reserve", type=_seconds, help="Reserve seconds for visual fallback.")
    _speech_options(read)
    _frame_options(read, sheet=True)
    p_search = sub.add_parser("search", help="Search public Douyin, X, YouTube, or Instagram posts via login-free discovery.")
    p_search.add_argument("platform", choices=("douyin", "x", "youtube", "instagram"), help="Target platform: douyin, x, youtube, or instagram.")
    p_search.add_argument("query", help="Search keywords or @handle.")
    p_search.add_argument("--limit", type=int, default=10, help="Maximum number of hits (1-25, default 10).")
    p_search.add_argument("--resolve", action="store_true", help="Resolve each hit's metadata via social-reader adapters.")
    p_search.add_argument("--provider", choices=("auto", "youtube", "searxng", "bing", "ddg", "api", "sidecar"), default="auto", help="Search provider (default auto).")
    p_search.add_argument("--expand-sug", action="store_true", help="Enable lightweight unauthenticated Douyin suggest query expansion.")
    p_search.add_argument("--video-only", action="store_true", help="Filter/prioritize video hits (alias for --media-type video).")
    p_search.add_argument("--media-type", choices=("any", "video", "image", "text"), default="any", help="Filter search hits by media type (default any).")

    doctor = sub.add_parser("doctor", help="Check local tools and sanitized cloud settings.")
    doctor.add_argument("--test-search", action="store_true", help="Probe YouTube, Bing, DDG and configured search providers.")
    for command in (p_resolve, p_transcript, p_frames, p_audio, read, p_search, doctor):
        command.add_argument("--cloud", action="store_true", help="Trust environment proxies and system CAs.")
        command.add_argument("--allow-fake-ip", action="store_true", help="Trust Fake-IP DNS in 198.18.0.0/15.")
        if command != doctor:
            command.add_argument("--timeout", type=_seconds, help="Request timeout in seconds (default 30).")
            command.add_argument("--total-timeout", type=_seconds, help="Total seconds for all stages (default 90).")
            command.add_argument("--resolve-timeout", type=_seconds, help="Metadata resolve stage cap in seconds (default 15).")
            command.add_argument("--subtitles-timeout", type=_seconds, help="Subtitles lookup/download stage cap in seconds (default 20).")
            command.add_argument("--progress", action="store_true", help="Report stage timings to stderr.")
    for command in (p_transcript, p_frames, p_audio, read):
        command.add_argument("--max-height", type=int, help="Preview download height (144-2160).")
        command.add_argument("--max-download-mb", type=int, help="Media download limit in MiB (1-256).")
    for command in (p_resolve, p_frames, read, p_search):
        command.add_argument("--lean", action="store_true", help="Omit nulls and redundant sheet metadata.")
    return parser


def _seconds(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("Expected a positive finite number of seconds.")
    return seconds


def _speech_options(p_transcript):
    p_transcript.add_argument("--lang", action="append", dest="languages", help="Preferred language code (repeatable).")
    p_transcript.add_argument("--no-subtitles", action="store_true", help="Skip subtitle lookup and go straight to local ASR.")
    p_transcript.add_argument("--asr", action="store_true", help="Allow optional local faster-whisper ASR fallback.")
    p_transcript.add_argument("--asr-model", help="Whisper model name or org/repo, e.g. tiny or base.")
    p_transcript.add_argument("--fast", action="store_true", help="Prefer the fast ASR tier (tiny model) unless --asr-model is set; combine with --no-subtitles to skip slow public subtitle checks.")
    p_transcript.add_argument("--segments", action="store_true", help="Include raw per-cue timestamp segments (omitted by default to save tokens).")


def _frame_options(p_frames, sheet=False):
    p_frames.add_argument("--fast-visual", action="store_true", help="Sample fewer short-clip frames and skip duplicate OCR.")
    p_frames.add_argument("--count", type=int, default=6, help="Number of frames to sample (1-12, default 6).")
    p_frames.add_argument("--max-width", type=int, default=1024, help="Maximum frame/sheet width in px (128-2048).")
    p_frames.add_argument("--start", type=float, default=None, help="Optional window start in seconds.")
    p_frames.add_argument("--end", type=float, default=None, help="Optional window end in seconds.")
    p_frames.add_argument("--contact-sheet", action=argparse.BooleanOptionalAction, default=sheet, help="Tile sampled frames into a single JPEG grid.")
    p_frames.add_argument("--ocr", action="store_true", help="Read on-screen text using Tesseract.")
    p_frames.add_argument("--ocr-lang", action="append", help="OCR language, e.g. zh or en (repeatable).")
    p_frames.add_argument("--ocr-region", choices=("subtitle", "full", "auto"), default="subtitle")
    p_frames.add_argument("--ocr-debug", action="store_true", help="Include unfiltered raw OCR lines in ocr_raw_text.")
    p_frames.add_argument("--out", default=None, help="Optional output directory for generated JPEGs.")


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except (OSError, ValueError):
            pass

    args = _build_parser().parse_args(argv)
    args.console = argv is None
    try:
        settings = Settings.from_env()
        overrides = {key: value for key, value in {
            "timeout_sec": getattr(args, "timeout", None), "total_timeout_sec": getattr(args, "total_timeout", None),
            "resolve_timeout_sec": getattr(args, "resolve_timeout", None),
            "subtitles_timeout_sec": getattr(args, "subtitles_timeout", None),
            "keyframes_reserve_sec": getattr(args, "keyframes_reserve", None),
            "preview_max_height": getattr(args, "max_height", None),
            "max_download_mb": getattr(args, "max_download_mb", None),
            "cloud_mode": args.cloud, "allow_fake_ip": args.allow_fake_ip,
        }.items() if value is not None and value is not False}
        if args.command == "read" and args.fast and args.max_height is None:
            overrides["preview_max_height"] = min(480, settings.preview_max_height)
        settings = replace(settings, **overrides)
        args.settings = settings
        if args.command == "doctor":
            with _native_stdout_to_stderr():
                payload = _doctor(settings, args.test_search)
        else:
            from .schemas import output_payload

            with budget(settings.total_timeout_sec, args.progress), _native_stdout_to_stderr():
                result = _execute(args)
            payload = output_payload(result, getattr(args, "lean", False))
    except (OSError, ValueError):
        payload = {"ok": False, "error": {"code": "invalid_input", "message": "Check social-reader settings."}}
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), flush=True)
    return 0 if payload["ok"] else 1


def _probe_search(name, settings):
    from .search.providers import (
        search_api,
        search_bing_public,
        search_ddg_html,
        search_searxng,
        search_sidecar,
        search_youtube_public,
    )
    from .search import normalize_hit
    from .url_guard import UrlGuardError

    def probe():
        if name.startswith("sidecar:"):
            return search_sidecar(name.split(":")[1], "test", 1, settings)
        if name == "youtube":
            return search_youtube_public("test", 1, settings)
        provider = {"ddg": search_ddg_html, "bing": search_bing_public, "searxng": search_searxng}.get(name, search_api)
        return provider("site:x.com test", 1, settings)

    started = perf_counter()
    code = None
    try:
        hits = run_with_timeout(probe, min(5, settings.timeout_sec), "search")
    except UrlGuardError as exc:
        code = exc.code
    except Exception:
        code = "upstream_error"
    platform = "douyin" if name == "sidecar:douyin" else ("youtube" if name == "youtube" else "x")
    return dict(platform=platform, normalized_hits=None if code else sum(
                    normalize_hit(hit, platform) is not None for hit in hits),
                configured=True, tested=True, ok=code is None, latency_ms=round((perf_counter() - started) * 1000),
                error_code=code, hint="Check provider access, credentials and connectivity." if code else None)


def _doctor(settings, test_search=False):
    from urllib.request import getproxies_environment

    from .ocr import _tsv_capable
    from .search.pipeline import _provider_chain as _search_provider_chain, get_search_provider_statuses

    tools = {}
    for name in ("ffmpeg", "ffprobe", "tesseract"):
        path = _binary(name, getattr(settings, name + "_path"))
        tools[name] = {"available": bool(path), "path": path}
    tess = tools["tesseract"]
    path = tess["path"]
    try:
        mtime = os.stat(path).st_mtime_ns if path else None
        langs = _installed(path, mtime, os.getenv("TESSDATA_PREFIX")) if path else None
        tsv_ok = _tsv_capable(path, mtime, os.getenv("TESSDATA_PREFIX")) if path else False
    except (OSError, subprocess.TimeoutExpired):
        langs = None
        tsv_ok = False
    tess["languages"] = sorted(langs or [])
    tess["language_probe_ok"] = langs is not None
    tess["tsv_supported"] = tsv_ok
    _disable_asr_telemetry()
    packages = {}
    for name in ("faster_whisper", "numpy", "onnxruntime", "socksio"):
        try:
            import_module(name)
            packages[name] = True
        except Exception:
            packages[name] = False
    network = {name: getattr(settings, name) for name in
               ("cloud_mode", "trust_env_proxy", "use_system_certs", "allow_fake_ip")}
    network["env_proxy_present"] = bool(getproxies_environment().keys() & {"http", "https", "all"})
    network["custom_ca_env_present"] = any(os.getenv(k) for k in CA_ENV)
    last_search = get_search_provider_statuses()
    configured_search = []
    if settings.douyin_api_base_url:
        configured_search.append("sidecar:douyin")
    if settings.x_search_api_url:
        configured_search.append("sidecar:x")
    if settings.searxng_url:
        configured_search.append("searxng")
    if settings.search_api_key:
        configured_search.append(f"api:{settings.search_api_provider}")
    search_info = {
        "configured_providers": configured_search,
        "last_status_scope": "current_process",
        "provider_order": {
            "douyin": _search_provider_chain("auto", "douyin", settings),
            "x": _search_provider_chain("auto", "x", settings),
            "youtube": _search_provider_chain("auto", "youtube", settings),
            "instagram": _search_provider_chain("auto", "instagram", settings),
        },
        "providers": {
            "youtube": {"configured": True, "public_native": True, "last_status": last_search.get("youtube")},
            "sidecar": {
                "configured": bool(settings.douyin_api_base_url or settings.x_search_api_url),
                "douyin_configured": bool(settings.douyin_api_base_url),
                "x_configured": bool(settings.x_search_api_url),
                "last_status": last_search.get("sidecar"),
            },
            "searxng": {
                "configured": bool(settings.searxng_url),
                "last_status": last_search.get("searxng"),
            },
            "api": {
                "configured": bool(settings.search_api_key),
                "provider": settings.search_api_provider if settings.search_api_key else None,
                "last_status": last_search.get("api"),
            },
            "bing": {"configured": True, "public_fallback": True, "last_status": last_search.get("bing")},
            "ddg": {"configured": True, "public_fallback": True, "last_status": last_search.get("ddg")},
        },
        "douyin_sug_note": (
            "Unauthenticated Douyin --expand-sug often returns empty suggestions from cloud IPs; main search continues normally."
        ),
        "recommendation": (
            None if configured_search else
            "Only public bing/ddg fallbacks (plus native YouTube search) are active (DDG is often challenged in cloud VMs). "
            "Configure SOCIAL_READER_SEARXNG_URL or SOCIAL_READER_SEARCH_API_KEY for reliable cloud search."
        ),
    }
    if test_search:
        search_info["probes"] = {
            name: _probe_search(name, settings) for name in [*configured_search, "youtube", "bing", "ddg"]
        }
    return dict(ok=True, version=__version__, python=sys.version.split()[0], **tools, asr=packages, network=network, search=search_info)


def _speech_budget(args):
    if args.command != "read" or not (args.keyframes or args.ocr or args.keyframes_on_no_speech):
        return nullcontext()
    rem = remaining()
    reserve = args.settings.keyframes_reserve_sec
    if reserve is None:
        reserve = min(25, rem * .28) if rem > 10 else 0
    return budget(rem - min(reserve, rem * .8)) if reserve else nullcontext()


def _call(args, name, func, timings, *, context=None):
    from .schemas import AudioResult, ErrorInfo, KeyframeResult, ResolveResult, SearchResult, TranscriptResult
    from .url_guard import UrlGuardError, classify_network_error

    started = perf_counter()
    progress(f"{name} start")

    state = None
    if args.console and name == "transcript":
        from ._asr_worker import TranscriptState

        state = args.transcript_state = TranscriptState()

    try:
        with operation(name, check_after=False), (_speech_budget(args) if name == "transcript" else nullcontext()):
            if args.console:
                # A one-shot CLI can abandon blocked DNS, but must reap ASR first.
                future = Future()

                def run():
                    try:
                        future.set_result(func())
                    except BaseException as exc:
                        future.set_exception(exc)

                Thread(target=copy_context().run, args=(run,), daemon=True).start()
                # Timed waits can wake slightly early on Windows.
                while not future.done():
                    wait([future], timeout=remaining())
                result = future.result()
            else:
                result = func()
            if result.ok:
                remaining()
    except Exception as exc:
        if isinstance(exc, UrlGuardError):
            error = ErrorInfo(code=exc.code, message=exc.message, hint=exc.hint, stage=exc.stage or name)
        elif isinstance(exc, TimeoutError):
            error = timeout_error(name)
        else:
            error = classify_network_error(exc, label=name)
            if error.code == "upstream_error":
                error = ErrorInfo(stage=name, code="upstream_error", message=f"Could not complete {name} ({type(exc).__name__}).")
            elif not error.stage:
                error.stage = name
        if state and state.result is not None and error.code == "timeout":
            result = state.timeout()
        elif name == "search":
            result = SearchResult(
                ok=False,
                platform=getattr(args, "platform", "douyin"),
                query=getattr(args, "query", ""),
                error=error,
            )
        else:
            model = {"resolve": ResolveResult, "transcript": TranscriptResult,
                     "keyframes": KeyframeResult, "audio": AudioResult}[name]
            if context is not None:
                ctx_fields = {
                    "platform": getattr(context, "platform", "unknown") or "unknown",
                    "id": getattr(context, "id", None),
                    "canonical_url": getattr(context, "canonical_url", None),
                }
            else:
                ctx_fields = {"platform": "unknown"}
            result = model(ok=False, error=error, **ctx_fields)
    elapsed = round((perf_counter() - started) * 1000)
    timings[name + "_ms"] = elapsed
    code = "ok"
    if not result.ok:
        code = result.error.code if result.error else "failed"
        if code == "timeout":
            if name == "transcript" and result.asr_status == "attempted":
                result.asr_status = "timeout"
                if result.error.stage in (None, "transcript"):
                    result.error.stage = state.stage if state else "asr"
            result.error.stage = result.error.stage or name
            if hasattr(result, "timeout_stage"):
                result.timeout_stage = result.error.stage
            result.timings_ms.setdefault("total_ms", elapsed)
    progress(f"{name} done {elapsed}ms {code}")
    return result


def _execute(args):
    started = perf_counter()
    timings = {}
    if args.command in ("resolve", "read"):
        def run_resolve():
            with budget(args.settings.resolve_timeout_sec):
                return resolve_link(
                    args.url_or_text, include_thread=args.thread, use_byo_cookie=args.byo_cookie, settings=args.settings,
                )
        post = _call(args, "resolve", run_resolve, timings)
        if args.command == "resolve":
            return post
        if post.ok and post.platform == "youtube" and post.canonical_url:
            cover = next((m.url for m in post.media_urls if m.type == "image"), None) or next(
                (m.cover_url for m in post.media_urls if m.cover_url), None
            )
            if cover:
                from ._media_cache import remember_lookup

                remember_lookup("cover", post.canonical_url, args.settings, "youtube", cover)
        source = post.canonical_url if post.ok and post.canonical_url else args.url_or_text
        blocked = post.error and post.error.code in {"ssrf_blocked", "tls_error", "auth_required", "rate_limited", "not_found"}
        non_av = post.ok and post.media_status == "confirmed_non_av"
        speech = None
        if not (args.no_transcript or blocked or non_av):
            speech = _call(args, "transcript", lambda: _speech(args, source), timings, context=post if post.ok else None)
        frames = None
        no_speech = speech is not None and not (speech.ok and speech.full_text.strip())
        want_keyframes = args.keyframes or args.ocr or (args.keyframes_on_no_speech and no_speech)
        if not blocked and not non_av and want_keyframes:
            frames = _call(args, "keyframes", lambda: _frames(args, source), timings, context=post if post.ok else None)
        timings.setdefault("transcript_ms", 0)
        timings.setdefault("keyframes_ms", 0)
        timings["total_ms"] = round((perf_counter() - started) * 1000)
        return _read_result(args, post, speech, frames, timings)
    if args.command == "search":
        return _call(args, "search", lambda: _search(args), timings)
    source = args.url_or_id if args.command == "transcript" else args.url_or_local_path
    func = {"transcript": _speech, "keyframes": _frames, "audio": _audio}[args.command]
    return _call(args, args.command, lambda: func(args, source), timings)


def _read_result(args, post, speech, frames, timings):
    from .schemas import ReadResult

    def status(item):
        if item is None:
            return "skipped"
        return "ok" if item.ok else item.error.code if item.error else "failed"

    items = [item for item in (post, speech, frames) if item is not None]
    ok = any(item.ok for item in items)
    transcript = bool(speech and speech.ok and speech.full_text.strip())
    visual = bool(frames and frames.ok and (
        any(f.size_bytes > 0 for f in frames.frames) or (frames.ocr_text or "").strip()
    ))
    text = bool(post.ok and post.text_content.strip())
    image_links = bool(post.ok and any(m.type == "image" and m.url for m in post.media_urls))
    # Captions and thumbnails alone cannot establish the contents of a possible video.
    text_post = text and post.media_status == "confirmed_non_av"
    content = transcript or visual or text_post
    kind = ("mixed" if transcript and visual else "transcript" if transcript else
            "visual" if visual else "text" if text_post else "metadata_only" if post.ok else "unavailable")
    stages = dict(resolve=status(post), subtitles="skipped", asr="skipped", keyframes=status(frames), ocr="skipped")
    if speech:
        if not args.no_subtitles:
            stages["subtitles"] = speech.subtitle_status
            if speech.source == "subtitles":
                stages["subtitles"] = "ok"
            elif speech.subtitle_status == "skipped" and not args.asr:
                stages["subtitles"] = "no_public_subtitles" if status(speech) == "no_transcript" else status(speech)
        if speech.asr_status != "skipped":
            stages["asr"] = status(speech) if speech.asr_status == "attempted" else speech.asr_status
        elif speech.source == "local_asr" or status(speech) == "asr_unavailable":
            stages["asr"] = status(speech)
        elif status(speech) == "timeout" and speech.subtitle_status == "skipped":
            stages["asr" if args.no_subtitles and args.asr else "subtitles"] = "timeout"
        elif args.asr and speech.asr_status == "skipped" and speech.subtitle_status == "rate_limited":
            stages["asr"] = "skipped_due_to_rate_limit"
    if frames and args.ocr:
        stages["ocr"] = "ok" if frames.ocr_text else frames.ocr_quality or "skipped"
        if frames.error and frames.error.stage == "ocr":
            stages["ocr"] = frames.error.code
    if speech is None:
        tr_quality = None
    elif transcript:
        tr_quality = "high" if speech.source == "subtitles" else ((speech.asr_metrics or {}).get("model_confidence") or "medium")
    elif speech.ok or (speech.error and speech.error.code == "no_transcript"):
        tr_quality = "none"
    else:
        tr_quality = "unavailable"
    tr_model = (speech.asr_metrics or {}).get("model") if speech and speech.asr_metrics else None
    is_tiny = bool(speech and speech.ok and speech.source == "local_asr" and tr_model == "tiny")
    reliable_tr = bool(
        transcript and (
            speech.source == "subtitles"
            or (tr_quality in {"high", "medium"} and not is_tiny)
        )
    )
    low_conf_asr = bool(transcript and speech.source == "local_asr" and tr_quality == "low")
    tr_review_recommended = bool(transcript and not reliable_tr)
    if not ok:
        overall_quality = "unavailable"
    elif reliable_tr or (visual and frames.ocr_quality == "high"):
        overall_quality = "reliable"
    elif tr_review_recommended or visual or text_post:
        overall_quality = "low" if low_conf_asr and not visual else "usable_with_caveats"
    elif post.ok:
        overall_quality = "metadata_only"
    else:
        overall_quality = "unavailable"
    quality_summary = {
        "overall_quality": overall_quality,
        "accuracy_verified": False,
        "ocr_status": stages["ocr"],
        "ocr_quality": frames.ocr_quality if frames else None,
        "transcript_status": (
            stages["asr"] if args.asr and stages["asr"] != "skipped" else stages["subtitles"]
        ) if speech else "skipped",
        "transcript_confidence": tr_quality,
        "reliable_transcript_available": reliable_tr,
        "transcript_review_recommended": tr_review_recommended,
        "visual_content_available": visual,
    }
    if tr_review_recommended:
        quality_summary["review_hint"] = (
            "Cross-check tiny or uncertain ASR against titles, captions and frames. "
            "For precise wording, retry with --asr-model base or small."
        )
    if transcript and speech.source == "local_asr":
        quality_summary["transcript_accuracy_note"] = (
            "ASR confidence does not verify facts or terminology."
        )
    return ReadResult(ok=ok, resolve=post, transcript=speech, keyframes=frames, content_read=content,
                      partial_success=ok and (any(not item.ok for item in items) or stages["ocr"] == "unavailable" or low_conf_asr),
                      post_text_available=text, image_links_available=image_links,
                      content_status=kind, transcript_quality=tr_quality, transcript_confidence=tr_quality,
                      reliable_transcript_available=reliable_tr, visual_content_available=visual,
                      quality_summary=quality_summary, stages=stages, timings_ms=timings)


def _audio(args, source):
    return extract_audio(
        source,
        start_sec=args.start,
        end_sec=args.end,
        analyze_sync=not args.no_sync,
        include_events=args.events,
        output_dir=args.out,
        use_byo_cookie=args.byo_cookie, settings=args.settings,
    )


def _speech(args, source):
    chosen_model = args.asr_model if args.asr_model is not None else ("tiny" if getattr(args, "fast", False) else None)
    result = get_transcript(
        source,
        prefer_subtitles=not args.no_subtitles,
        languages=args.languages,
        allow_local_asr=args.asr,
        **({"_state": args.transcript_state} if args.console else {}),
        **({"prefer_muxed": True} if args.command == "read" and args.asr and
           (args.keyframes or args.ocr or args.keyframes_on_no_speech) else {}),
        **({"asr_model": chosen_model} if chosen_model is not None else {}),
        use_byo_cookie=args.byo_cookie, settings=args.settings,
    )
    if result.ok and not args.segments and result.segments:
        dropped = len(result.segments)
        result.segments = []
        result.warnings.append(
            f"Omitted {dropped} per-cue segments to save tokens; pass --segments for timestamps."
        )
    return result


def _frames(args, source):
    return extract_keyframes(
        source,
        count=args.count,
        **({"fast_visual": True} if args.fast_visual else {}),
        max_width=args.max_width,
        start_sec=args.start,
        end_sec=args.end,
        contact_sheet=args.contact_sheet,
        **({"ocr": True, "ocr_languages": args.ocr_lang, "ocr_region": args.ocr_region,
            **({"ocr_debug": True} if getattr(args, "ocr_debug", False) else {})} if args.ocr else {}),
        output_dir=args.out,
        use_byo_cookie=args.byo_cookie, settings=args.settings,
    )


def _search(args):
    media_type = "video" if getattr(args, "video_only", False) else getattr(args, "media_type", "any")
    return search_social(
        args.platform,
        args.query,
        limit=args.limit,
        resolve=args.resolve,
        provider=args.provider,
        expand_sug=args.expand_sug,
        **({"media_type": media_type} if media_type != "any" else {}),
        settings=args.settings,
    )


if __name__ == "__main__":
    raise SystemExit(main())
