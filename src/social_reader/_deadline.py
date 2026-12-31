"""One monotonic budget per invocation, including nested adapter calls."""
import sys
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from threading import BoundedSemaphore, Event, Thread
from time import perf_counter

HINT = "Increase --timeout for slow requests or --total-timeout for the entire command."
current = ContextVar("deadline", default=None)
stage_name = ContextVar("stage", default=None)
cancel_event: ContextVar[Event | None] = ContextVar("cancel_event", default=None)

_ISOLATED_MAX = 8
_isolated_sem = BoundedSemaphore(_ISOLATED_MAX)


class Deadline:
    def __init__(self, seconds, progress=False):
        self.expires_at = perf_counter() + seconds
        self.progress = progress
        self.last_bytes = self.last_update = 0

    def expired(self):
        ev = cancel_event.get()
        return bool(ev and ev.is_set()) or perf_counter() >= self.expires_at

    def remaining(self, stage_cap=float("inf")):
        from .url_guard import UrlGuardError

        ev = cancel_event.get()
        if ev and ev.is_set():
            stage = stage_name.get()
            err = timeout_error(stage)
            raise UrlGuardError(err.code, err.message, err.hint, stage=stage)
        rem = min(stage_cap, self.expires_at - perf_counter())
        if rem <= 0:
            stage = stage_name.get()
            err = timeout_error(stage)
            raise UrlGuardError(err.code, err.message, err.hint, stage=stage)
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
    parent = current.get()
    keep_progress = progress or (parent.progress if parent else False)
    token = current.set(Deadline(min(seconds, remaining()), keep_progress))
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


def run_with_timeout(func, seconds: float, stage: str, *, timings: dict[str, int] | None = None):
    """Run a potentially blocking call with a single absolute wall-clock deadline covering queue wait + execution."""
    from .url_guard import UrlGuardError

    started = perf_counter()
    cap = min(seconds, remaining())
    if cap <= 0:
        err = timeout_error(stage)
        raise UrlGuardError(err.code, err.message, err.hint, stage=stage)
    deadline_at = started + cap

    acquire_cap = max(0.0, deadline_at - perf_counter())
    if not _isolated_sem.acquire(timeout=acquire_cap):
        if timings is not None:
            timings["queue_wait_ms"] = round((perf_counter() - started) * 1000)
            timings["worker_run_ms"] = 0
        err = timeout_error(stage, has_remaining_budget=remaining() > 1.0)
        raise UrlGuardError(err.code, f"{err.message} (isolated worker pool saturated)", err.hint, stage=stage)

    acquired_at = perf_counter()
    queue_wait_ms = round((acquired_at - started) * 1000)
    if timings is not None:
        timings["queue_wait_ms"] = queue_wait_ms

    rem = deadline_at - acquired_at
    if rem <= 0:
        _isolated_sem.release()
        if timings is not None:
            timings["worker_run_ms"] = 0
        err = timeout_error(stage, has_remaining_budget=remaining() > 1.0)
        raise UrlGuardError(err.code, err.message, err.hint, stage=stage)

    future: Future = Future()
    cancelled = Event()

    def target():
        tok = cancel_event.set(cancelled)
        try:
            left = max(0.001, deadline_at - perf_counter())
            with budget(left), operation(stage, check_after=False):
                res = func()
                if not future.done():
                    future.set_result(res)
        except BaseException as exc:
            if not future.done():
                future.set_exception(exc)
        finally:
            cancel_event.reset(tok)
            _isolated_sem.release()

    ctx = copy_context()
    thread = Thread(target=ctx.run, args=(target,), daemon=True, name=f"sr-{stage}")
    worker_started = perf_counter()
    thread.start()
    try:
        wait_rem = max(0.001, deadline_at - perf_counter())
        return future.result(timeout=wait_rem)
    except FutureTimeoutError:
        cancelled.set()
        err = timeout_error(stage, has_remaining_budget=remaining() > 1.0)
        raise UrlGuardError(err.code, err.message, err.hint, stage=stage) from None
    finally:
        if timings is not None:
            timings["worker_run_ms"] = round((perf_counter() - worker_started) * 1000)


def timeout_error(stage, *, has_remaining_budget: bool | None = None):
    from .schemas import ErrorInfo

    if has_remaining_budget is None:
        parent = current.get()
        has_remaining_budget = bool(parent and (parent.expires_at - perf_counter()) > 1.0)
    if stage == "subtitles":
        follow = ("Remaining budget can still run local ASR or keyframes. "
                  if has_remaining_budget else "No total budget remained for later stages. ")
        hint = f"Subtitles stage timed out. {follow}Adjust --subtitles-timeout or --total-timeout if needed."
        return ErrorInfo(stage=stage, code="timeout", message="Subtitles lookup exceeded its stage time budget.", hint=hint)
    if stage == "resolve":
        hint = "Metadata resolve stage timed out. Adjust --resolve-timeout or --total-timeout for slow endpoints."
        return ErrorInfo(stage=stage, code="timeout", message="Metadata resolve exceeded its stage time budget.", hint=hint)
    if stage:
        follow = "Other stages may still run if total budget remains. " if has_remaining_budget else ""
        hint = f"The {stage} stage timed out. {follow}{HINT}"
        return ErrorInfo(stage=stage, code="timeout", message=f"The {stage} stage exceeded its time budget.", hint=hint)
    return ErrorInfo(stage=stage, code="timeout", message="Time budget exhausted.", hint=HINT)
