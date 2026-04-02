from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Dict, Optional

from .utils import now_shanghai, safe_write_json, ensure_dir


@dataclass
class CourseRunStats:
    course_code: str
    attempts: int = 0
    success: bool = False
    success_time: Optional[str] = None
    last_status: str = "unknown"
    last_error: str = ""

    def mark_success(self) -> None:
        self.success = True
        self.success_time = now_shanghai().isoformat()
        self.last_status = "success"
        self.last_error = ""


@dataclass
class RunReport:
    started_at: str = field(default_factory=lambda: now_shanghai().isoformat())
    ended_at: Optional[str] = None
    stop_reason: str = ""
    mode: str = ""
    batch_id: str = ""
    courses: Dict[str, CourseRunStats] = field(default_factory=dict)

    def end(self, stop_reason: str) -> None:
        self.ended_at = now_shanghai().isoformat()
        self.stop_reason = stop_reason

    def to_dict(self) -> dict:
        return {
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "stop_reason": self.stop_reason,
            "mode": self.mode,
            "batch_id": self.batch_id,
            "courses": {k: asdict(v) for k, v in self.courses.items()},
        }

    def save(self, report_dir: str) -> str:
        ensure_dir(report_dir)
        ts = now_shanghai().strftime("%Y%m%d_%H%M%S")
        path = f"{report_dir}/report_{ts}.json"
        safe_write_json(path, self.to_dict())
        return path
