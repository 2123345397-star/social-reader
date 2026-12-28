"""One monotonic budget per invocation, including nested adapter calls."""
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter

from .schemas import ErrorInfo

HINT = "Increase --timeout for slow requests or --total-timeout for the entire command."
current = ContextVar("deadline", default=None)
stage_name = ContextVar("stage", default=None)


class Deadline:
    def __init__(self, seconds, progress=False):
        self.expires_at = perf_counter() + seconds
        self.progress = progress
        self.last_bytes = self.last_update = 0

    def expired(self):
        return perf_counter() >= self.expires_at

    def remaining(self, stage_cap=float("inf")):
        from .url_guard import UrlGuardError

        rem = min(stage_cap, self.expires_at - perf_counter())
        if rem <= 0:
            raise UrlGuardError("timeout", "Time budget exhausted.", HINT, stage=stage_name.get())
        return rem


def remaining(cap=float("inf")):
    deadline = current.get()
    return deadline.remaining(cap) if deadline else cap


def progress(message):
    if (deadline := current.get()) and deadline.progress:
        print(message, file=sys.stderr, flush=True)


def downloaded(size):
    remaining()
    deadline = current.get()
    now = perf_counter()
    if deadline and (size - deadline.last_bytes >= 1048576 or now - deadline.last_update >= 1):
        progress(f"download {size} bytes")
        deadline.last_bytes, deadline.last_update = size, now


@contextmanager
def budget(seconds, progress=False):
    token = current.set(Deadline(min(seconds, remaining()), progress))
    try:
        yield current.get()
    finally:
        current.reset(token)


@contextmanager
def operation(name, *, check_after=True):
    token = stage_name.set(name)
    try:
        remaining()
        yield
        if check_after:
            remaining()
    finally:
        stage_name.reset(token)


def timeout_error(stage):
    return ErrorInfo(stage=stage, code="timeout", message="Time budget exhausted.", hint=HINT)
