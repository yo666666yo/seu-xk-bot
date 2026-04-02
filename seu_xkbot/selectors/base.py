from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional


class CourseStatus(str, Enum):
    UNKNOWN = "unknown"
    NOT_FOUND = "not_found"
    ALREADY_SELECTED = "already_selected"
    SELECTED_SUCCESS = "selected_success"
    FULL = "full"
    CONFLICT = "conflict"
    NOT_IN_WINDOW = "not_in_window"
    BLOCKED = "blocked"
    FAILED = "failed"


@dataclass
class SubmitResult:
    ok: bool
    status: CourseStatus = CourseStatus.UNKNOWN
    message: str = ""
    http_status: Optional[int] = None
    raw: object = None  # response json/text (sanitized before logging)


class SelectorBase:
    def query_status(self, course_code: str) -> CourseStatus:
        """Query current status for a course (best-effort)."""
        raise NotImplementedError

    def submit(self, course_code: str) -> SubmitResult:
        """Attempt to select a course (MUST only target allowed courses)."""
        raise NotImplementedError

    def verify_selected(self, course_code: str) -> bool:
        """Second check: verify the course is truly selected."""
        raise NotImplementedError
