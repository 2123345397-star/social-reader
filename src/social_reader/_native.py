"""Shared native I/O helpers without importing media backends."""
import os
import shutil
import sys
from contextlib import contextmanager, redirect_stdout, suppress
from pathlib import Path
from threading import RLock


_stdout_lock = RLock()


@contextmanager
def _native_stdout_to_stderr():
    # Native libraries can write straight to fd 1, bypassing Python streams.
    with _stdout_lock:
        for stream in (sys.stdout, sys.stderr):
            with suppress(AttributeError, OSError, ValueError):
                stream.flush()
        saved = None
        try:
            with suppress(AttributeError, OSError, ValueError):
                os.fstat(2)
                saved = os.dup(1)
                os.dup2(2, 1)
            with redirect_stdout(sys.stderr):
                yield
        finally:
            if saved is not None:
                try:
                    os.dup2(saved, 1)
                finally:
                    os.close(saved)


def _disable_asr_telemetry():
    for key in ("HF_HUB_DISABLE_TELEMETRY", "DO_NOT_TRACK", "ORT_DISABLE_TELEMETRY",
                "HF_HUB_DISABLE_PROGRESS_BARS"):
        os.environ.setdefault(key, "1")
    with _native_stdout_to_stderr(), suppress(Exception):
        import onnxruntime as ort

        ort.disable_telemetry_events()


def _binary(name: str, configured: str | None) -> str | None:
    if configured:
        path = Path(configured).expanduser().resolve()
        if path.is_file() and os.access(path, os.X_OK) and (os.name != "nt" or path.suffix.lower() == ".exe"):
            return str(path)
        return None
    return shutil.which(name)
