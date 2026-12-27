import argparse
import json
import sys
from collections.abc import Sequence

from . import __version__
from .adapters import resolve_link
from .keyframes import extract_keyframes
from .transcript import get_transcript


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
    p_transcript.add_argument("--lang", action="append", dest="languages", help="Preferred language code (repeatable).")
    p_transcript.add_argument("--no-subtitles", action="store_true", help="Skip subtitle lookup and go straight to local ASR.")
    p_transcript.add_argument("--asr", action="store_true", help="Allow optional local faster-whisper ASR fallback.")
    p_transcript.add_argument("--byo-cookie", action="store_true", help="Request direct local BYO cookie access.")

    p_frames = sub.add_parser("keyframes", help="Sample JPEG keyframes or a token-saving contact sheet via local FFmpeg.")
    p_frames.add_argument("url_or_local_path", help="Video URL, share text, supported ID, or local video path.")
    p_frames.add_argument("--count", type=int, default=6, help="Number of frames to sample (1-12, default 6).")
    p_frames.add_argument("--max-width", type=int, default=1024, help="Maximum frame/sheet width in px (128-2048).")
    p_frames.add_argument("--start", type=float, default=None, help="Optional window start in seconds.")
    p_frames.add_argument("--end", type=float, default=None, help="Optional window end in seconds.")
    p_frames.add_argument("--contact-sheet", action="store_true", help="Tile sampled frames into a single JPEG grid.")
    p_frames.add_argument("--out", default=None, help="Optional output directory for generated JPEGs.")
    p_frames.add_argument("--byo-cookie", action="store_true", help="Request direct local BYO cookie access.")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except (OSError, ValueError):
            pass

    args = _build_parser().parse_args(argv)
    if args.command == "resolve":
        result = resolve_link(args.url_or_text, include_thread=args.thread, use_byo_cookie=args.byo_cookie)
    elif args.command == "transcript":
        result = get_transcript(
            args.url_or_id,
            prefer_subtitles=not args.no_subtitles,
            languages=args.languages,
            allow_local_asr=args.asr,
            use_byo_cookie=args.byo_cookie,
        )
    else:
        result = extract_keyframes(
            args.url_or_local_path,
            count=args.count,
            max_width=args.max_width,
            start_sec=args.start,
            end_sec=args.end,
            contact_sheet=args.contact_sheet,
            output_dir=args.out,
            use_byo_cookie=args.byo_cookie,
        )

    print(json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2))
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
