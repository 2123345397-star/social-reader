"""One-shot CLI inference. Only the private pipe carries worker events."""
import json
import os
import subprocess
import sys
from contextvars import copy_context
from pathlib import Path
from threading import Lock, Thread
from time import perf_counter

from ._deadline import budget, progress, remaining, timeout_error
from .config import Settings
from .schemas import ErrorInfo, TranscriptResult
from .url_guard import UrlGuardError


class TranscriptState:
    def __init__(self):
        self.result = None
        self.stage = "transcript"
        self.started = None
        self.lifecycle = Lock()
        self.completed = False

    def timeout(self):
        # The CLI deadline can race the worker deadline. Never return before reap.
        with self.lifecycle:
            result = self.result.model_copy(deep=True)
            result.ok = False
            result.error = timeout_error(self.stage)
            result.timeout_stage = self.stage
            if result.asr_status in {"attempted", "ok"}:
                result.asr_status = "timeout"
            if self.started is not None:
                result.timings_ms.setdefault(self.stage + "_ms", round((perf_counter() - self.started) * 1000))
            return result

    def recognize(self, audio, settings, language, simplified):
        with self.lifecycle:
            self.stage = "import"
            request = dict(audio=str(audio), language=language, simplified=simplified, seconds=remaining(),
                           settings={k: getattr(settings, k) for k in (
                               "asr_model", "asr_device", "asr_compute_type", "asr_cpu_threads",
                               "asr_max_concurrent", "ffmpeg_path", "timeout_sec", "trust_env_proxy", "use_system_certs")})
            proc = subprocess.Popen([sys.executable, "-m", "social_reader._asr_worker"],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            reader = Thread(target=copy_context().run, args=(self._receive, proc.stdout), daemon=True)
            try:
                reader.start()
                with proc.stdin:
                    proc.stdin.write(json.dumps(request).encode())
                proc.wait(timeout=remaining())
            except (subprocess.TimeoutExpired, UrlGuardError, BrokenPipeError):
                pass
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                if reader.ident is not None:
                    reader.join()
                proc.stdout.close()
        try:
            remaining()
        except UrlGuardError:
            return self.timeout()
        if proc.returncode or not self.completed:
            self.result.ok = False
            self.result.error = ErrorInfo(code="asr_unavailable", stage=self.stage, message="Local ASR worker failed.")
        return self.result

    def _receive(self, pipe):
        for line in pipe:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            result = self.result
            if "result" in event:
                out = TranscriptResult.model_validate(event["result"])
                self.completed = True
                result.timings_ms.update(out.timings_ms)
                result.warnings.extend(out.warnings)
                for key in ("ok", "source", "language", "segments", "full_text", "error", "asr_status",
                            "duration_sec", "media_duration_sec", "asr_metrics"):
                    setattr(result, key, getattr(out, key))
            else:
                self.stage = event["stage"]
                self.started = perf_counter()
                result.timings_ms.update(event["timings"])
                result.duration_sec = result.media_duration_sec = event["duration"]
                if event["done"]:
                    progress(f"{self.stage} done {result.timings_ms[self.stage + '_ms']}ms")
                else:
                    progress(f"{self.stage} start")


def main():
    with os.fdopen(os.dup(1), "w", encoding="utf-8") as pipe:
        os.dup2(2, 1)
        from ._media_cache import stage
        from .transcript import _asr_error, _disable_asr_telemetry, _recognize

        request = json.load(sys.stdin.buffer)
        settings = Settings(**request["settings"])
        result = TranscriptResult(platform="local", ok=False, asr_status="attempted")

        def report(name, done=False):
            print(json.dumps(dict(stage=name, done=done, timings=result.timings_ms,
                                  duration=result.duration_sec)), file=pipe, flush=True)

        with budget(request["seconds"]):
            try:
                with stage(result, "import_ms"):
                    _disable_asr_telemetry()
                    from faster_whisper import WhisperModel  # noqa: F401
                _recognize(Path(request["audio"]), result, settings, request["language"], None,
                           simplified_zh=request["simplified"], report=report)
            except Exception as exc:
                result.error = _asr_error(exc, result, settings)
            print(json.dumps({"result": result.model_dump(mode="json")}), file=pipe, flush=True)


if __name__ == "__main__":
    main()
