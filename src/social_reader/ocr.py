"""Optional external Tesseract OCR on staged JPEGs."""
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from functools import lru_cache

_LANGS = {"zh": "chi_sim", "zh-hant": "chi_tra", "zh-tw": "chi_tra", "en": "eng",
          "ja": "jpn", "ko": "kor", "fr": "fra", "de": "deu", "es": "spa", "ru": "rus"}


@lru_cache(maxsize=8)
def _installed(executable, mtime, tessdata):
    try:
        probe = subprocess.run([executable, "--list-langs"], shell=False, stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=5, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    output = ((probe.stdout or b"") + b"\n" + (probe.stderr or b"")).decode("utf-8", errors="replace")
    codes = {line.strip() for line in output.splitlines() if re.fullmatch(r"[\w/-]+", line.strip())}
    return codes if codes or "(0):" in output else None


def _missing(codes):
    hints = ", ".join(f"tesseract-ocr-{c.replace('_', '-')} ({c}.traineddata)" for c in codes)
    return f"Missing Tesseract language data: {', '.join(codes)}. Install {hints} or inspect the contact sheet directly."


_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")


def _lines(output):
    rows = output.splitlines()
    if not rows or not rows[0].startswith("level\tpage_num\t"):
        return [" ".join(line.split()) for line in rows if line.strip()]
    lines = {}
    for row in rows[1:]:
        fields = row.split("\t", 11)
        if len(fields) != 12 or fields[0] != "5":
            continue
        word = fields[-1].strip()
        try:
            if not 45 <= float(fields[-2]) <= 100 or not word or (len(word) == 1 and not word.isalnum()):
                continue
        except ValueError:
            continue
        key = tuple(fields[1:5])
        prev = lines.get(key, "")
        space = " " if prev and not (_CJK.match(prev[-1]) or _CJK.match(word)) else ""
        lines[key] = prev + space + word
    return list(lines.values())


def read_frames(frames, result, executable, languages, timeout, ffmpeg, region):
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

    def recognize(frame):
        if ffmpeg and region == "subtitle" and frame.stat().st_size > 100:
            crop = frame.with_suffix(".ocr.jpg")
            try:
                subprocess.run(
                    [ffmpeg, "-nostdin", "-v", "error", "-protocol_whitelist", "file", "-f", "mjpeg",
                     "-i", str(frame), "-vf", "crop=iw:round(ih*0.38/2)*2:0:round(ih*0.58/2)*2,scale='min(960,iw)':-2",
                     "-frames:v", "1", "-q:v", "3", str(crop)], shell=False, stdin=subprocess.DEVNULL,
                    capture_output=True, timeout=timeout, check=True,
                )
                if crop.is_file() and crop.stat().st_size:
                    frame = crop
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            completed = subprocess.run(
                [executable, str(frame.resolve()), "stdout", "-l", "+".join(codes), "--psm", "6", "tsv"],
                shell=False, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
            )
            err = (completed.stderr or b"").decode("utf-8", errors="replace").lower()
            if any(msg in err for msg in ("error opening data file", "failed loading language",
                                          "could not load any languages", "couldn't load any languages")):
                return None, _missing([c for c in codes if c in err] or codes)
            if not completed.returncode:
                return _lines(completed.stdout.decode("utf-8", errors="replace")), None
        except (OSError, subprocess.SubprocessError):
            pass
        return [], "OCR failed. Check Tesseract language data or read the contact sheet directly."

    texts, lines, previous = {}, [], []
    with ThreadPoolExecutor(max_workers=min(4, len(frames), os.cpu_count() or 2)) as pool:
        for (index, timestamp, _, _), (words, warning) in zip(frames, pool.map(recognize, (f[2] for f in frames))):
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
    result.ocr_text = "\n".join(lines) or None
    return texts
