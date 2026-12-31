"""Optional external Tesseract OCR on staged JPEGs."""
import os
import re
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from difflib import SequenceMatcher
from functools import lru_cache
from threading import BoundedSemaphore, Lock

from ._deadline import remaining

_LANGS = {"zh": "chi_sim", "zh-hant": "chi_tra", "zh-tw": "chi_tra", "en": "eng",
          "ja": "jpn", "ko": "kor", "fr": "fra", "de": "deu", "es": "spa", "ru": "rus"}
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_VOWEL = re.compile(r"[aeiouy]", re.I)
_HANDLE_OR_TAG = re.compile(r"^[@#][\w.-]{2,30}$")
_CORNER_WATERMARK_RE = re.compile(
    r"^(?:[@#][\w.-]{1,30}|(?:抖音号?|tiktok|小红书|bilibili|b站)[:：]?\S*|[0-9]{5,18}|id[:：]?\w+)$",
    re.I,
)
_TINY_WEIRD_CASE = re.compile(r"^[a-z][A-Z]$")
_ocr_sem_lock = Lock()
_ocr_sem_limit = 2
_ocr_sem = BoundedSemaphore(_ocr_sem_limit)


def _acquire_ocr_slot(limit: int):
    global _ocr_sem, _ocr_sem_limit
    limit = max(1, min(6, limit))
    with _ocr_sem_lock:
        if limit != _ocr_sem_limit:
            _ocr_sem = BoundedSemaphore(limit)
            _ocr_sem_limit = limit
        sem = _ocr_sem
    return sem


@lru_cache(maxsize=8)
def _installed(executable, mtime, tessdata):
    try:
        probe = subprocess.run([executable, "--list-langs"], shell=False, stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=remaining(5), env=dict(os.environ, OMP_THREAD_LIMIT="1"), check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    output = ((probe.stdout or b"") + b"\n" + (probe.stderr or b"")).decode("utf-8", errors="replace")
    codes = {line.strip() for line in output.splitlines() if re.fullmatch(r"[\w/-]+", line.strip())}
    return codes if codes or "(0):" in output else None


@lru_cache(maxsize=8)
def _tsv_capable(executable, mtime, tessdata) -> bool:
    try:
        probe = subprocess.run([executable, "--print-parameters"], shell=False, stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=remaining(5), env=dict(os.environ, OMP_THREAD_LIMIT="1"), check=True)
    except (OSError, subprocess.CalledProcessError):
        return False
    output = ((probe.stdout or b"") + b"\n" + (probe.stderr or b"")).decode("utf-8", errors="replace")
    return "tessedit_create_tsv" in output


def _missing(codes):
    hints = ", ".join(f"tesseract-ocr-{c.replace('_', '-')} ({c}.traineddata)" for c in codes)
    return f"Missing Tesseract language data: {', '.join(codes)}. Install {hints} or inspect the contact sheet directly."


def _meaningful(line: str) -> bool:
    stripped = " ".join(line.split())
    if not stripped:
        return False
    compact = stripped.replace(" ", "")
    cjk_count = len(_CJK.findall(stripped))
    non_alnum = sum(not (c.isalnum() or _CJK.match(c)) for c in compact)
    if len(compact) > 0 and non_alnum / len(compact) > 0.40:
        return False
    if cjk_count >= 2:
        return cjk_count * 2 >= len(compact) or sum(c.isalpha() for c in compact) * 2 >= len(compact)
    tokens = stripped.split()
    alpha_words = re.findall(r"[A-Za-z]+", stripped)
    letters = sum(c.isalpha() for c in stripped)
    if letters < 3 or letters * 2 < len(compact):
        return False
    # Allow concise uppercase acronyms/brands like "X AI" or "NASA TV".
    if len(tokens) == 2 and all(w.isupper() for w in alpha_words) and len(alpha_words) == 2 and letters >= 3:
        return True
    single_tokens = sum(1 for t in tokens if len(re.sub(r"[^\w]", "", t)) <= 1)
    if len(tokens) >= 2 and single_tokens / len(tokens) > 0.5:
        return False
    # Reject 2-letter mixed-case noise shards like "eS io", while preserving brands like iPhone, iOS, eBay.
    if any(_TINY_WEIRD_CASE.fullmatch(t) for t in tokens):
        return False
    mixed_tokens = [t for t in tokens if any(c.isdigit() for c in t) and any(c.isalpha() for c in t) and len(t) <= 3]
    if mixed_tokens and len(mixed_tokens) >= len(alpha_words):
        return False
    if len(tokens) >= 3:
        short_or_punct = sum(1 for t in tokens if len(re.sub(r"[^A-Za-z]", "", t)) <= 2)
        if short_or_punct / len(tokens) >= 0.5 and not any(len(w) >= 5 for w in alpha_words):
            return False
        if len(alpha_words) >= 3 and sum(len(w) for w in alpha_words) / len(alpha_words) <= 3.0 and not any(len(w) >= 4 for w in alpha_words):
            return False
    words = re.findall(r"[^\W\d_]+", stripped)
    coherent = [w for w in words if len(w) >= 3 and (_VOWEL.search(w) or (w.isupper() and len(w) <= 6))]
    short_ok = [w for w in words if len(w) == 2 and _VOWEL.search(w)]
    return bool(coherent) or len(short_ok) >= 2


def _lines_detailed(output: str, size=None) -> tuple[list[tuple[str, float | None]], list[str], float, bool, int, int, int]:
    rows = output.splitlines()
    if not rows or not rows[0].startswith("level\tpage_num\t"):
        raw = [" ".join(line.split()) for line in rows if line.strip()]
        # Never fabricate synthetic confidence (e.g. 85.0) when Tesseract did not return TSV.
        accepted = [(line, None) for line in raw if _meaningful(line)]
        noise = 0.0 if not raw else (len(raw) - len(accepted)) / len(raw)
        return accepted, raw, noise, False, 0, 0, 0
    lines: dict[tuple[str, ...], str] = {}
    scores: dict[tuple[str, ...], list[float]] = {}
    raw_lines: dict[tuple[str, ...], str] = {}
    total_words = 0
    conf_pass_words = 0
    for row in rows[1:]:
        fields = row.split("\t", 11)
        if len(fields) != 12 or fields[0] != "5":
            continue
        word = fields[-1].strip()
        if not word:
            continue
        total_words += 1
        key = tuple(fields[1:5])
        raw_prev = raw_lines.get(key, "")
        raw_lines[key] = (raw_prev + " " + word).strip() if raw_prev else word
        try:
            confidence = float(fields[-2])
            if not (45 if word.isdecimal() else 55) <= confidence <= 100 or not any(c.isalnum() for c in word):
                continue
            x, y, w, h = map(int, fields[6:10])
            if size:
                in_corner = (x + w < size[0] * .22 or x > size[0] * .75) and (
                    y + h < size[1] * .15 or y > size[1] * .80
                )
                in_bottom_right_id = x > size[0] * .70 and y > size[1] * .78
                if in_corner and h < size[1] * .025:
                    continue
                if (in_corner or in_bottom_right_id) and _CORNER_WATERMARK_RE.fullmatch(word):
                    continue
        except ValueError:
            continue
        conf_pass_words += 1
        scores.setdefault(key, []).append(confidence)
        prev = lines.get(key, "")
        space = " " if prev and not (_CJK.match(prev[-1]) or _CJK.match(word)) else ""
        lines[key] = prev + space + word
    accepted: list[tuple[str, float | None]] = []
    accepted_words = 0
    for key, line in lines.items():
        avg_conf = sum(scores[key]) / len(scores[key])
        if avg_conf >= 60.0 and _meaningful(line):
            accepted.append((line, avg_conf))
            accepted_words += len(scores[key])
    raw_list = list(raw_lines.values())
    noise = 0.0 if not raw_list else max(0.0, (len(raw_list) - len(accepted)) / len(raw_list))
    return accepted, raw_list, noise, True, total_words, conf_pass_words, accepted_words


def _lines(output, size=None):
    return [line for line, _ in _lines_detailed(output, size)[0]]


def _is_static_watermark(line: str) -> bool:
    stripped = line.strip()
    if len(stripped) > 24:
        return False
    if _HANDLE_OR_TAG.fullmatch(stripped):
        return True
    tokens = stripped.split()
    return len(tokens) == 1 and (
        any(ch in stripped for ch in "@#_/:|") or (stripped.isupper() and 2 <= len(stripped) <= 12)
    )


def read_frames(frames, result, executable, languages, timeout, ffmpeg, region, *,
                max_workers: int = 2, debug: bool = False, frame_meta: dict | None = None, static_preview: bool = False):
    result.ocr_quality = "unavailable"
    if not executable:
        result.warnings.append("Install Tesseract and its language data or read the contact sheet directly.")
        return {}
    codes = []
    for language in languages or ["en"]:
        tag = language.lower().replace("_", "-")
        code = language if language in _LANGS.values() else _LANGS.get(tag) or _LANGS.get(tag.split("-")[0])
        if code is None:
            result.warnings.append("Unsupported OCR language. Try zh, en or ja.")
            return {}
        codes.append(code)
        if code.startswith("chi_"):
            codes.append("eng")
    codes = list(dict.fromkeys(codes))
    try:
        mtime = os.stat(executable).st_mtime_ns
    except OSError:
        mtime = None
    installed = _installed(executable, mtime, os.getenv("TESSDATA_PREFIX"))
    if installed is not None and (missing := [code for code in codes if code not in installed]):
        result.warnings.append(_missing(missing))
        return {}

    sem = _acquire_ocr_slot(max_workers)

    def recognize(frame, mode, psm="6"):
        from .keyframes import _jpeg_size

        if ffmpeg and frame.stat().st_size > 100:
            if mode == "full":
                vf = "scale='min(1280,iw)':-2,format=gray"
            elif mode == "subtitle_narrow":
                vf = "crop=iw:round(ih*0.24/2)*2:0:round(ih*0.72/2)*2,scale='min(960,iw)':-2"
            else:
                vf = "crop=iw:round(ih*0.38/2)*2:0:round(ih*0.58/2)*2,scale='min(960,iw)':-2"
            crop = frame.with_suffix(".ocr.jpg")
            try:
                subprocess.run(
                    [ffmpeg, "-nostdin", "-v", "error", "-protocol_whitelist", "file", "-f", "mjpeg",
                     "-i", str(frame), "-vf", vf, "-y",
                     "-frames:v", "1", "-q:v", "3", str(crop)], shell=False, stdin=subprocess.DEVNULL,
                    capture_output=True, timeout=remaining(timeout), check=True,
                )
                if crop.is_file() and crop.stat().st_size:
                    frame = crop
            except (OSError, subprocess.CalledProcessError):
                pass
        try:
            with sem:
                completed = subprocess.run(
                    [executable, str(frame.resolve()), "stdout", "-l", "+".join(codes),
                     "--psm", psm, "-c", "tessedit_create_tsv=1"],
                    shell=False, stdin=subprocess.DEVNULL, capture_output=True, timeout=remaining(timeout),
                    env=dict(os.environ, OMP_THREAD_LIMIT="1"),
                )
            err = (completed.stderr or b"").decode("utf-8", errors="replace").lower()
            if any(msg in err for msg in ("error opening data file", "failed loading language",
                                          "could not load any languages", "couldn't load any languages")):
                return None, [], 0.0, False, 0, 0, 0, mode, _missing([c for c in codes if c in err] or codes)
            if not completed.returncode:
                accepted, raw, noise, has_tsv, tot_w, conf_w, acc_w = _lines_detailed(
                    completed.stdout.decode("utf-8", errors="replace"),
                    _jpeg_size(frame) if frame.is_file() else None,
                )
                warn = None
                if not has_tsv and (accepted or "read_params_file" in err or "can't open tsv" in err):
                    warn = "Tesseract did not emit TSV confidence data; OCR confidence is unavailable."
                return accepted, raw, noise, has_tsv, tot_w, conf_w, acc_w, mode, warn
        except (OSError, subprocess.CalledProcessError):
            pass
        return [], [], 0.0, False, 0, 0, 0, mode, "OCR failed. Check Tesseract language data or read the contact sheet directly."

    def read(frame):
        first = recognize(frame, "subtitle" if region == "auto" else region, "6")
        if static_preview and not first[0]:
            return (*first, region == "full")
        if region != "auto" or first[0] is None or (first[8] and "TSV" not in first[8]):
            return (*first, region == "full")
        # In auto mode, always scan full frame (PSM 6) so upper-half titles are never missed when bottom captions exist.
        full = recognize(frame, "full", "6")
        if full[0] is None:
            return (*full, True)
        if full[0]:
            if not first[0]:
                return (*full, True)
            # Merge any subtitle-only lines missing from full frame, keeping full-frame order (top titles first).
            merged = list(full[0])
            for line, conf in first[0]:
                if not any(SequenceMatcher(None, line, existing).ratio() >= 0.86 for existing, _ in merged):
                    merged.append((line, conf))
            return (merged, full[1] or first[1], full[2], full[3] or first[3],
                    full[4], full[5], full[6], "full", full[8] or first[8], True)
        if first[0]:
            return (*first, True)
        narrow = recognize(frame, "subtitle_narrow", "7")
        if narrow[0]:
            return (*narrow, True)
        sparse = recognize(frame, "full", "11")
        return (*(sparse if sparse[0] else full), True)

    per_frame = []
    successful = 0
    total_tsv_words = 0
    conf_pass_tsv_words = 0
    accepted_tsv_words = 0
    used_modes: set[str] = set()
    attempted_full_count = 0
    final_full_count = 0
    final_sub_count = 0
    workers = max(1, min(max_workers, len(frames) or 1, os.cpu_count() or 2))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = [pool.submit(copy_context().run, read, frame[2]) for frame in frames]
        for (index, timestamp, _, _), job in zip(frames, jobs):
            accepted, raw, noise, has_tsv, tot_w, conf_w, acc_w, used_mode, warning, attempted_full = job.result()
            successful += (warning is None or "TSV" in warning)
            total_tsv_words += tot_w
            conf_pass_tsv_words += conf_w
            accepted_tsv_words += acc_w
            used_modes.add(used_mode)
            if attempted_full:
                attempted_full_count += 1
            if used_mode == "full":
                final_full_count += 1
            elif used_mode in {"subtitle", "subtitle_narrow"}:
                final_sub_count += 1
            if warning and warning not in result.warnings:
                result.warnings.append(warning)
            if accepted is None:
                return {}
            per_frame.append((index, timestamp, accepted, raw, noise, has_tsv, used_mode))

    # Cross-frame static watermark / handle filtering (when >= 3 frames).
    watermarks: set[str] = set()
    if len(per_frame) >= 3:
        counts = Counter(
            line for _, _, accepted, _, _, _, _ in per_frame
            for line in dict.fromkeys(text for text, _ in accepted)
        )
        threshold = max(3, int(len(per_frame) * 0.6))
        watermarks = {line for line, cnt in counts.items() if cnt >= threshold and _is_static_watermark(line)}

    texts, lines, raw_all, previous = {}, [], [], []
    all_confs: list[float] = []
    noisy_frames = 0
    high_frames = 0
    total_noise = 0.0
    for index, timestamp, accepted, raw, noise, has_tsv, used_mode in per_frame:
        if debug and raw:
            prefix = "" if timestamp is None else "[%02d:%02d] " % divmod(int(timestamp), 60)
            raw_all.append(prefix + " | ".join(raw))
        filtered = [(t, c) for t, c in accepted if t not in watermarks]
        deduped_lines: list[str] = []
        deduped_confs: list[float] = []
        seen_line = set()
        for t, c in filtered:
            if t not in seen_line:
                seen_line.add(t)
                deduped_lines.append(t)
                if c is not None:
                    deduped_confs.append(c)
        avg_conf = round(sum(deduped_confs) / len(deduped_confs), 1) if deduped_confs else None
        if deduped_confs:
            all_confs.extend(deduped_confs)
        total_noise += noise
        has_raw_noise = bool(raw) and not deduped_lines
        if has_raw_noise or (deduped_lines and avg_conf is not None and avg_conf < 65.0):
            noisy_frames += 1
        frame_chars = sum(len(t) for t in deduped_lines)
        if not deduped_lines:
            f_quality = "noisy" if has_raw_noise else "none"
        elif avg_conf is None:
            f_quality = "low"
        elif avg_conf >= 75.0 and frame_chars >= 4 and noise < 0.5:
            f_quality = "high"
            high_frames += 1
        elif avg_conf >= 65.0 and frame_chars >= 3:
            f_quality = "medium"
        else:
            f_quality = "low"
        if frame_meta is not None:
            frame_meta[index] = {
                "ocr_confidence": avg_conf,
                "ocr_quality": f_quality,
                "ocr_region": used_mode,
            }
        texts[index] = "\n".join(deduped_lines) or None
        new = [
            line for line in deduped_lines
            if not any(
                SequenceMatcher(None, line, old).ratio() >= 0.86
                or (len(line) >= 4 and line in old)
                for old in previous
            )
        ]
        if new:
            prefix = "" if timestamp is None else "[%02d:%02d] " % divmod(int(timestamp), 60)
            lines.append(prefix + "\n".join(new))
        previous = deduped_lines

    if debug and raw_all:
        result.ocr_raw_text = "\n".join(raw_all)
    if successful:
        n_frames = len(frames) or 1
        readable = sum(bool(value) for value in texts.values())
        total_chars = sum(len(v or "") for v in texts.values())
        overall_conf = sum(all_confs) / len(all_confs) if all_confs else None
        mean_noise = total_noise / len(per_frame) if per_frame else 0.0
        readable_ratio = round(readable / n_frames, 3)
        high_ratio = round(high_frames / n_frames, 3)
        conf_pass_ratio = round(conf_pass_tsv_words / total_tsv_words, 3) if total_tsv_words > 0 else None
        accepted_ratio = round(accepted_tsv_words / total_tsv_words, 3) if total_tsv_words > 0 else None
        scan_coverage = (
            "full_frame" if used_modes == {"full"} else
            "subtitle_only" if used_modes <= {"subtitle", "subtitle_narrow"} else
            "mixed"
        )
        result.ocr_metrics = {
            "processed_frames": n_frames,
            "readable_frame_ratio": readable_ratio,
            "high_quality_frame_ratio": high_ratio,
            "confidence_pass_word_ratio": conf_pass_ratio,
            "accepted_word_ratio": accepted_ratio,
            "retained_word_ratio": accepted_ratio,
            "scan_coverage": scan_coverage,
            "attempted_full_frame_ratio": round(attempted_full_count / n_frames, 3),
            "final_full_frame_ratio": round(final_full_count / n_frames, 3),
            "final_subtitle_frame_ratio": round(final_sub_count / n_frames, 3),
            "avg_confidence": round(overall_conf, 1) if overall_conf is not None else None,
        }
        retention_ok = accepted_ratio is None or accepted_ratio >= 0.45
        if not readable:
            result.ocr_quality = "none"
        elif overall_conf is None:
            result.ocr_quality = "low"
        elif (readable_ratio >= 0.5 and high_ratio >= 0.5 and total_chars >= 6
              and overall_conf >= 75.0 and mean_noise < 0.5 and retention_ok):
            result.ocr_quality = "high"
        elif overall_conf >= 68.0 and total_chars >= 4 and mean_noise < 0.65:
            result.ocr_quality = "medium"
        elif noisy_frames * 2 >= len(frames):
            result.ocr_quality = "noisy"
        else:
            result.ocr_quality = "low"
        if result.ocr_quality in {"noisy", "low"} or (not readable and noisy_frames):
            result.warnings.append(
                f"OCR quality is {result.ocr_quality}; inspect the contact sheet directly instead of relying solely on OCR text."
            )
    result.ocr_text = "\n".join(lines) or None
    return texts
