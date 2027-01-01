"""پایداری 24/7: Health Check، Heartbeat، Retry، Circuit Breaker، قفل تک‌نمونه‌ای و لاگ ساختاریافته.

وابستگی خارجی ندارد و در GitHub Actions یا اجرای محلی یکسان کار می‌کند.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import signal
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

STATE_DIR = Path(os.getenv("BOT_STATE_DIR", ".state"))
RUN_ID = os.getenv("GITHUB_RUN_ID") or uuid.uuid4().hex[:12]


class AlreadyRunning(RuntimeError):
    """نمونهٔ دیگری قفل را نگه داشته است."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class StructuredLogger:
    """لاگ خط‌به‌خط JSON (قابل خواندن توسط ابزارهای پایش) با چرخش ساده."""

    def __init__(self, path: Path | None = None, max_bytes: int = 2_000_000):
        self.path = Path(path) if path else STATE_DIR / "events.jsonl"
        self.max_bytes = max_bytes
        self._lock = threading.Lock()

    def log(self, event: str, level: str = "INFO", **detail) -> dict:
        record = {
            "ts": utc_now(),
            "level": level,
            "event": event,
            "run_id": RUN_ID,
            "pid": os.getpid(),
            **detail,
        }
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists() and self.path.stat().st_size > self.max_bytes:
                backup = self.path.with_suffix(".1.jsonl")
                shutil.copyfile(self.path, backup)
                self.path.write_text("", encoding="utf-8")
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        print(
            f"[{record['ts']}] [{level}] {event} {json.dumps(detail, ensure_ascii=False, default=str)}",
            flush=True,
        )
        return record


LOGGER = StructuredLogger()


@dataclass
class HealthStatus:
    ok: bool
    checks: dict[str, bool] = field(default_factory=dict)
    ts: str = field(default_factory=utc_now)
    run_id: str = RUN_ID
    pid: int = field(default_factory=os.getpid)


def atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def health_check(
    data_dir: str | Path = ".",
    token_env: str | None = None,
    ollama_host: str | None = None,
    heartbeat_path: Path | None = None,
    ping_url: str | None = None,
    logger: StructuredLogger | None = None,
) -> HealthStatus:
    """بررسی سلامت ورودی‌ها و ثبت heartbeat اتمی."""
    import requests

    base = Path(data_dir)
    checks: dict[str, bool] = {}
    if token_env:
        checks["token"] = len(os.getenv(token_env, "").strip()) > 20
    else:
        checks["token"] = True

    if os.getenv("KNOWLEDGE_SOURCE", "drive").strip().lower() == "drive":
        document = Path(os.getenv("DRIVE_KNOWLEDGE_PATH", "knowledge/drive_knowledge.txt"))
        if not document.is_absolute():
            document = base / document
        try:
            checks["data_files"] = document.is_file() and document.stat().st_size > 0
        except OSError:
            checks["data_files"] = False
        checks["knowledge_index"] = True  # در این حالت از ایندکس قدیمی استفاده نمی‌شود.
    else:
        required = ("courses.xlsx", "professors.txt", "knowledge_base.txt", "curriculum.pdf")
        checks["data_files"] = all(
            (base / f).is_file() and (base / f).stat().st_size > 50 for f in required
        )
        idx = base / "knowledge_index.json"
        if idx.is_file():
            try:
                obj = json.loads(idx.read_text(encoding="utf-8"))
                checks["knowledge_index"] = isinstance(obj, dict) and obj.get("schema_version") == 2
            except (OSError, ValueError):
                checks["knowledge_index"] = False
        else:
            checks["knowledge_index"] = True  # اختیاری

    try:
        checks["disk_space"] = shutil.disk_usage(base).free > 100 * 1024 * 1024
    except OSError:
        checks["disk_space"] = False

    if ollama_host:
        try:
            r = requests.get(f"{ollama_host.rstrip('/')}/api/tags", timeout=3)
            checks["ollama"] = r.status_code == 200
        except requests.RequestException:
            checks["ollama"] = False  # غیربحرانی: پاسخ قطعی هنوز کار می‌کند

    status = HealthStatus(ok=all(checks.values()), checks=checks)
    hb = heartbeat_path or (STATE_DIR / "heartbeat.json")
    atomic_write_json(hb, asdict(status))

    if ping_url:
        try:
            requests.get(ping_url, timeout=5)
        except requests.RequestException:
            pass

    (logger or LOGGER).log(
        "health_check", "INFO" if status.ok else "WARNING", ok=status.ok, checks=checks
    )
    return status


def is_heartbeat_stale(
    path: Path | None = None, max_age_seconds: int = 900, now: float | None = None
) -> bool:
    target = path or (STATE_DIR / "heartbeat.json")
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        ts = datetime.fromisoformat(data["ts"])
        age = (now if now is not None else time.time()) - ts.timestamp()
        return age > max_age_seconds
    except (OSError, ValueError, KeyError, TypeError):
        return True


class InstanceLock:
    """جلوگیری از اجرای هم‌زمان دو نمونه در یک ماشین/دایرکتوری."""

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else STATE_DIR / "bot.lock"
        self._handle = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self.path.open("a+")
        try:
            if os.name == "nt":
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._handle.close()
            self._handle = None
            return False
        self._handle.seek(0)
        self._handle.truncate()
        self._handle.write(f"{os.getpid()} {RUN_ID}\n")
        self._handle.flush()
        return True

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._handle.close()
            self._handle = None

    def __enter__(self):
        if not self.acquire():
            raise AlreadyRunning(f"نمونهٔ دیگری قفل {self.path} را دارد")
        return self

    def __exit__(self, *exc):
        self.release()


def retry_with_backoff(
    fn,
    *,
    attempts: int = 4,
    base: float = 1.0,
    cap: float = 15.0,
    exceptions: tuple[type[BaseException], ...] = (Exception,),
    deadline: float | None = None,
    on_retry=None,
    logger: StructuredLogger | None = None,
):
    """Retry با backoff نمایی و jitter؛ مهلت کلی را رعایت می‌کند."""
    last: BaseException | None = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            return fn()
        except exceptions as exc:  # noqa: PERF203
            last = exc
            if attempt >= attempts:
                break
            wait = min(cap, base * (2 ** (attempt - 1))) + random.uniform(0, 0.3)  # noqa: S311
            if deadline is not None and time.time() + wait >= deadline:
                break
            (logger or LOGGER).log(
                "retry", "WARNING", attempt=attempt, wait_s=round(wait, 2), error=str(exc)[:200]
            )
            if on_retry:
                on_retry(attempt, exc)
            time.sleep(wait)
    if last is not None:
        raise last
    raise RuntimeError("retry failed without an exception")


class CircuitBreaker:
    """پس از N شکست پیاپی، مدار باز می‌شود تا سرویس را بمباران نکند."""

    def __init__(self, fail_threshold: int = 5, cooldown: float = 60.0, clock=time.monotonic):
        self.fail_threshold = fail_threshold
        self.cooldown = cooldown
        self._clock = clock
        self.failures = 0
        self.opened_at: float | None = None
        self._lock = threading.Lock()

    @property
    def is_open(self) -> bool:
        with self._lock:
            if self.opened_at is None:
                return False
            if self._clock() - self.opened_at >= self.cooldown:
                self.opened_at = None
                self.failures = 0
                return False
            return True

    def record_success(self) -> None:
        with self._lock:
            self.failures = 0
            self.opened_at = None

    def record_failure(self) -> None:
        with self._lock:
            self.failures += 1
            if self.failures >= self.fail_threshold:
                self.opened_at = self._clock()

    def call(self, fn, fallback=None):
        if self.is_open:
            return fallback() if fallback else None
        try:
            value = fn()
        except Exception:
            self.record_failure()
            return fallback() if fallback else None
        self.record_success()
        return value


def install_signal_handlers(
    stop_event: threading.Event, logger: StructuredLogger | None = None
) -> None:
    def handler(signum, _frame):
        (logger or LOGGER).log("shutdown_signal", "INFO", signal=signum)
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):  # noqa: PERF203
            pass  # خارج از thread اصلی
