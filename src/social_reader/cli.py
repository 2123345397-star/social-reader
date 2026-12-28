import argparse
import json
import sys
from collections.abc import Sequence
from time import perf_counter

from . import __version__
from .adapters import resolve_link
from .audio import extract_audio
from .keyframes import extract_keyframes
from .schemas import ReadResult
from .transcript import _native_stdout_to_stderr, get_transcript


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="social-reader",
        description="Read public X/Twitter, Douyin, Bilibili, and YouTube posts, transcripts, and keyframes as JSON.",
    )
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_resolve = sub.add_parser("resolve", help="Read post metadata, long text, metrics, and media URLs.")
    p_resolve.add_argument("url_or_text", help="Post URL or pasted share text.")
    p_resolve.add_argument("--thread", action="store_true", help="Include X thread/reply context when available.")
    p_resolve.add_argument("--byo-cookie", action="store_true", help="Request direct local BYO cookie access.")

    p_transcript = sub.add_parser("transcript", help="Read timed speech captions or run optional local ASR.")
    p_transcript.add_argument("url_or_id", help="Video URL, share text, Bilibili BV/av ID, or prefixed ID (e.g. yt:<id>).")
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
    _speech_options(read)
    _frame_options(read, sheet=True)
    return parser


def _speech_options(p_transcript):
    p_transcript.add_argument("--lang", action="append", dest="languages", help="Preferred language code (repeatable).")
    p_transcript.add_argument("--no-subtitles", action="store_true", help="Skip subtitle lookup and go straight to local ASR.")
    p_transcript.add_argument("--asr", action="store_true", help="Allow optional local faster-whisper ASR fallback.")
    p_transcript.add_argument("--asr-model", help="Whisper model name or org/repo, e.g. tiny or base.")
    p_transcript.add_argument("--segments", action="store_true", help="Include raw per-cue timestamp segments (omitted by default to save tokens).")


def _frame_options(p_frames, sheet=False):
    p_frames.add_argument("--count", type=int, default=6, help="Number of frames to sample (1-12, default 6).")
    p_frames.add_argument("--max-width", type=int, default=1024, help="Maximum frame/sheet width in px (128-2048).")
    p_frames.add_argument("--start", type=float, default=None, help="Optional window start in seconds.")
    p_frames.add_argument("--end", type=float, default=None, help="Optional window end in seconds.")
    p_frames.add_argument("--contact-sheet", action=argparse.BooleanOptionalAction, default=sheet, help="Tile sampled frames into a single JPEG grid.")
    p_frames.add_argument("--ocr", action="store_true", help="Read on-screen text using Tesseract.")
    p_frames.add_argument("--ocr-lang", action="append", help="OCR language, e.g. zh or en (repeatable).")
    p_frames.add_argument("--ocr-region", choices=("subtitle", "full"), default="subtitle")
    p_frames.add_argument("--out", default=None, help="Optional output directory for generated JPEGs.")


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except (OSError, ValueError):
            pass

    args = _build_parser().parse_args(argv)
    with _native_stdout_to_stderr():
        result = _execute(args)
    print(json.dumps(result.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":")))
    return 0 if result.ok else 1


def _execute(args):
    if args.command in ("resolve", "read"):
        started = perf_counter()
        post = resolve_link(args.url_or_text, include_thread=args.thread, use_byo_cookie=args.byo_cookie)
        if args.command == "resolve":
            return post
        source = post.canonical_url if post.ok and post.canonical_url else args.url_or_text
        speech = None if args.no_transcript else _speech(args, source)
        frames = None
        if args.keyframes or (args.keyframes_on_no_speech and speech is not None and not speech.ok):
            frames = _frames(args, source)
        return ReadResult(ok=any(item.ok for item in (post, speech, frames) if item is not None),
                          resolve=post, transcript=speech, keyframes=frames,
                          timings_ms={"total_ms": round((perf_counter() - started) * 1000)})
    if args.command == "transcript":
        return _speech(args, args.url_or_id)
    if args.command == "keyframes":
        return _frames(args, args.url_or_local_path)
    return extract_audio(
        args.url_or_local_path,
        start_sec=args.start,
        end_sec=args.end,
        analyze_sync=not args.no_sync,
        include_events=args.events,
        output_dir=args.out,
        use_byo_cookie=args.byo_cookie,
    )


def _speech(args, source):
    result = get_transcript(
        source,
        prefer_subtitles=not args.no_subtitles,
        languages=args.languages,
        allow_local_asr=args.asr,
        **({"asr_model": args.asr_model} if args.asr_model is not None else {}),
        use_byo_cookie=args.byo_cookie,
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
        max_width=args.max_width,
        start_sec=args.start,
        end_sec=args.end,
        contact_sheet=args.contact_sheet,
        **({"ocr": True, "ocr_languages": args.ocr_lang, "ocr_region": args.ocr_region} if args.ocr else {}),
        output_dir=args.out,
        use_byo_cookie=args.byo_cookie,
    )


if __name__ == "__main__":
    raise SystemExit(main())
