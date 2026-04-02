from __future__ import annotations

import json
import os
import random
import signal
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from datetime import timezone, timedelta

try:
    from zoneinfo import ZoneInfo  # Python 3.9+
    SH_TZ = ZoneInfo("Asia/Shanghai")
except Exception:
    # Fallback for Python 3.8 and older (Asia/Shanghai is always UTC+8, no DST)
    SH_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")


def now_shanghai() -> datetime:
    return datetime.now(tz=SH_TZ)


def ensure_dir(path: str | Path) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p


@dataclass
class RateLimiter:
    """Global rate limiter for *attempts* (not for each sub-request)."""

    min_interval: float = 1.2
    max_interval: float = 2.0
    _last: float = 0.0

    def sleep_if_needed(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last
        target = random.uniform(self.min_interval, self.max_interval)
        if elapsed < target:
            time.sleep(target - elapsed)
        self._last = time.monotonic()


@dataclass
class ExponentialBackoff:
    base: float = 1.0
    factor: float = 2.0
    max_delay: float = 60.0
    jitter: float = 0.2
    _attempt: int = 0

    def next_delay(self) -> float:
        self._attempt += 1
        delay = min(self.base * (self.factor ** (self._attempt - 1)), self.max_delay)
        j = delay * self.jitter
        return max(0.0, random.uniform(delay - j, delay + j))

    def reset(self) -> None:
        self._attempt = 0


class StopFlag:
    """Graceful stop controller: SIGINT/SIGTERM + stop-file."""

    def __init__(self, stop_file: str = "STOP"):
        self.stop_file = Path(stop_file)
        self._stopped = False
        self._reason = ""

        def _handler(signum, frame):  # noqa: ANN001
            self._stopped = True
            self._reason = f"signal:{signum}"

        signal.signal(signal.SIGINT, _handler)
        try:
            signal.signal(signal.SIGTERM, _handler)
        except Exception:
            pass

    def check(self) -> bool:
        if self._stopped:
            return True
        if self.stop_file.exists():
            self._stopped = True
            self._reason = f"stop-file:{self.stop_file}"
            return True
        return False

    @property
    def reason(self) -> str:
        return self._reason


def safe_write_json(path: str | Path, obj) -> None:  # noqa: ANN001
    p = Path(path)
    ensure_dir(p.parent)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def chmod600(path: str | Path) -> None:
    """Best-effort set file mode 600 on POSIX."""
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass
