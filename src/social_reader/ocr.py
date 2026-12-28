"""Optional external Tesseract OCR on staged JPEGs."""
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from difflib import SequenceMatcher
from functools import lru_cache

from ._deadline import remaining

_LANGS = {"zh": "chi_sim", "zh-hant": "chi_tra", "zh-tw": "chi_tra", "en": "eng",
          "ja": "jpn", "ko": "kor", "fr": "fra", "de": "deu", "es": "spa", "ru": "rus"}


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


def _missing(codes):
    hints = ", ".join(f"tesseract-ocr-{c.replace('_', '-')} ({c}.traineddata)" for c in codes)
    return f"Missing Tesseract language data: {', '.join(codes)}. Install {hints} or inspect the contact sheet directly."


_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")


def _meaningful(line):
    letters = sum(c.isalpha() for c in line)
    if len(_CJK.findall(line)) >= 2:
        return True
    words = re.findall(r"[^\W\d_]+", line)
    return (letters >= 3 and letters * 2 >= len(line.replace(" ", ""))
            and (any(len(word) >= 3 for word in words) or sum(len(word) >= 2 for word in words) >= 2))


def _lines(output, size=None):
    rows = output.splitlines()
    if not rows or not rows[0].startswith("level\tpage_num\t"):
        return [" ".join(line.split()) for line in rows if _meaningful(line)]
    lines, scores = {}, {}
    for row in rows[1:]:
        fields = row.split("\t", 11)
        if len(fields) != 12 or fields[0] != "5":
            continue
        word = fields[-1].strip()
        try:
            confidence = float(fields[-2])
            if not (45 if word.isdecimal() else 55) <= confidence <= 100 or not any(c.isalnum() for c in word):
                continue
            x, y, w, h = map(int, fields[6:10])
            if size and h < size[1] * .025 and (x + w < size[0] * .2 or x > size[0] * .8) and (
                    y + h < size[1] * .15 or y > size[1] * .85):
                continue
        except ValueError:
            continue
        key = tuple(fields[1:5])
        scores.setdefault(key, []).append(confidence)
        prev = lines.get(key, "")
        space = " " if prev and not (_CJK.match(prev[-1]) or _CJK.match(word)) else ""
        lines[key] = prev + space + word
    return [line for key, line in lines.items()
            if sum(scores[key]) >= 60 * len(scores[key]) and _meaningful(line)]


def read_frames(frames, result, executable, languages, timeout, ffmpeg, region):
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

    def recognize(frame, mode):
        from .keyframes import _jpeg_size

        if ffmpeg and frame.stat().st_size > 100:
            vf = ("scale='min(1280,iw)':-2,format=gray" if mode == "full" else
                  "crop=iw:round(ih*0.38/2)*2:0:round(ih*0.58/2)*2,scale='min(960,iw)':-2")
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
            completed = subprocess.run(
                [executable, str(frame.resolve()), "stdout", "-l", "+".join(codes), "--psm", "6", "tsv"],
                shell=False, stdin=subprocess.DEVNULL, capture_output=True, timeout=remaining(timeout),
                env=dict(os.environ, OMP_THREAD_LIMIT="1"),
            )
            err = (completed.stderr or b"").decode("utf-8", errors="replace").lower()
            if any(msg in err for msg in ("error opening data file", "failed loading language",
                                          "could not load any languages", "couldn't load any languages")):
                return None, _missing([c for c in codes if c in err] or codes)
            if not completed.returncode:
                return _lines(completed.stdout.decode("utf-8", errors="replace"),
                              _jpeg_size(frame) if frame.is_file() else None), None
        except (OSError, subprocess.CalledProcessError):
            pass
        return [], "OCR failed. Check Tesseract language data or read the contact sheet directly."

    def read(frame):
        words, warning = recognize(frame, region)
        if region == "auto" and not words and not warning:
            return recognize(frame, "full")
        return words, warning

    texts, lines, previous = {}, [], []
    successful = 0
    with ThreadPoolExecutor(max_workers=min(3, len(frames), os.cpu_count() or 2)) as pool:
        jobs = [pool.submit(copy_context().run, read, frame[2]) for frame in frames]
        for (index, timestamp, _, _), job in zip(frames, jobs):
            words, warning = job.result()
            successful += not warning
            if warning and warning not in result.warnings:
                result.warnings.append(warning)
            if words is None:
                return {}
            current = list(dict.fromkeys(words))
            texts[index] = "\n".join(current) or None
            new = [line for line in current if not any(
                SequenceMatcher(None, line, old).ratio() >= 0.92 for old in previous)]
            if new:
                prefix = "" if timestamp is None else "[%02d:%02d] " % divmod(int(timestamp), 60)
                lines.append(prefix + "\n".join(new))
            previous = current
    if successful:
        readable = sum(bool(value) for value in texts.values())
        result.ocr_quality = "none" if not readable else (
            "high" if readable * 2 >= len(frames) and sum(len(v or "") for v in texts.values()) >= 6 else "low"
        )
    result.ocr_text = "\n".join(lines) or None
    return texts
