"""Optional external Tesseract OCR on staged JPEGs."""
import subprocess
from difflib import SequenceMatcher

_LANGS = {"zh": "chi_sim", "zh-hant": "chi_tra", "zh-tw": "chi_tra", "en": "eng",
          "ja": "jpn", "ko": "kor", "fr": "fra", "de": "deu", "es": "spa", "ru": "rus"}


def read_frames(frames, result, executable, languages, timeout):
    if not executable:
        result.warnings.append("Install Tesseract and its language data or read the contact sheet directly.")
        return
    codes = []
    for language in languages or ["en"]:
        tag = language.lower().replace("_", "-")
        code = _LANGS.get(tag) or _LANGS.get(tag.split("-")[0])
        if code is None:
            result.warnings.append("Unsupported OCR language. Try zh, en or ja.")
            return
        codes.append(code)
        if code.startswith("chi_"):
            codes.append("eng")
    lang = "+".join(dict.fromkeys(codes))
    lines, previous = [], []
    for frame in frames:
        try:
            output = subprocess.run(
                [executable, str(frame.resolve()), "stdout", "-l", lang], shell=False,
                stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, check=True,
            ).stdout.decode("utf-8", errors="replace")
        except (OSError, subprocess.SubprocessError):
            result.warnings.append("OCR failed. Check Tesseract language data or read the contact sheet directly.")
            break
        current = []
        for line in output.splitlines():
            line = " ".join(line.split())
            if line and line not in current:
                if not any(SequenceMatcher(None, line, old).ratio() >= 0.92 for old in previous):
                    lines.append(line)
                current.append(line)
        previous = current
    result.ocr_text = "\n".join(lines) or None
