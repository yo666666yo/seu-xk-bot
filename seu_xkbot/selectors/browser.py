from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Optional

from playwright.sync_api import Locator, Page

from ..config import TARGET_COURSE_SET, BotConfig
from ..redaction import redact_text, redact_url
from ..utils import ensure_dir, now_shanghai, safe_write_json
from .base import CourseStatus, SelectorBase, SubmitResult


_BTN_RE = re.compile(r"(抢课|选课)")
_CONFIRM_RE = re.compile(r"(确定|确认|提交)")


def _infer_status_from_text(text: str) -> CourseStatus:
    t = text or ""
    if any(k in t for k in ["已选", "已选择", "已报名", "已确认"]):
        return CourseStatus.ALREADY_SELECTED
    if any(k in t for k in ["满", "已满", "无余量", "无名额"]):
        return CourseStatus.FULL
    if "冲突" in t:
        return CourseStatus.CONFLICT
    if any(k in t for k in ["未开始", "未开放", "不在选课", "结束", "已结束", "不在窗口"]):
        return CourseStatus.NOT_IN_WINDOW
    if any(k in t for k in ["禁选", "不可选", "不可操作", "不可报名"]):
        return CourseStatus.BLOCKED
    return CourseStatus.UNKNOWN


@dataclass
class BrowserSelector(SelectorBase):
    """Pure browser automation selector (no API assumptions)."""

    cfg: BotConfig
    page: Page
    logger: any  # logging.Logger
    grab_url_cache: Optional[str] = None

    def _is_grab_page(self, url: str) -> bool:
        return "/xsxk/elective/grablessons" in (url or "").lower()

    def _remember_grab_url(self) -> Optional[str]:
        if self._is_grab_page(self.page.url):
            self.grab_url_cache = self.page.url
        return self.grab_url_cache

    def goto_grab_page(self) -> None:
        if self._is_grab_page(self.page.url):
            self._remember_grab_url()
            return

        if self.grab_url_cache:
            self.logger.info("Opening course page: %s", redact_url(self.grab_url_cache))
            try:
                self.page.goto(self.grab_url_cache, wait_until="domcontentloaded")
            except Exception:
                return
            self._remember_grab_url()
            return

        self.logger.warning("Course page not detected. Open the tokenized grablessons URL in the browser.")
        input(">>> After it loads, press Enter to continue...")
        self._remember_grab_url()

    def _try_filter_search(self, course_code: str) -> None:
        """Best-effort: use any visible search input to filter courses."""
        candidates = [
            'input[placeholder*="课程"]',
            'input[placeholder*="课号"]',
            'input[placeholder*="课程号"]',
            'input[placeholder*="编号"]',
            'input[type="search"]',
        ]
        for sel in candidates:
            try:
                loc = self.page.locator(sel).first
                if loc.count() == 0:
                    continue
                loc.scroll_into_view_if_needed()
                loc.fill(course_code)
                try:
                    loc.press("Enter")
                except Exception:
                    pass
                time.sleep(0.2)
                return
            except Exception:
                continue

    def _click_pager(self, direction: str) -> bool:
        if direction == "next":
            selectors = [
                ".el-pagination .btn-next:not(.is-disabled)",
                ".el-pagination .btn-next:not([disabled])",
                ".ant-pagination-next:not(.ant-pagination-disabled) a",
                ".ant-pagination-next:not(.ant-pagination-disabled) button",
            ]
        else:
            selectors = [
                ".el-pagination .btn-prev:not(.is-disabled)",
                ".el-pagination .btn-prev:not([disabled])",
                ".ant-pagination-prev:not(.ant-pagination-disabled) a",
                ".ant-pagination-prev:not(.ant-pagination-disabled) button",
            ]

        for sel in selectors:
            try:
                loc = self.page.locator(sel).first
                if loc.count() == 0:
                    continue
                try:
                    if not loc.is_enabled():
                        continue
                except Exception:
                    pass
                loc.scroll_into_view_if_needed()
                loc.click()
                return True
            except Exception:
                continue
        return False

    def _paginate_for_course(self, course_code: str, max_pages: int = 8) -> bool:
        self.logger.info("Course not found on current page; trying pagination.")
        for _ in range(max_pages):
            if self.page.locator(f"text={course_code}").count() > 0:
                return True
            if not self._click_pager("next"):
                break
            time.sleep(0.4)
            self._try_filter_search(course_code)

        for _ in range(max_pages):
            if self.page.locator(f"text={course_code}").count() > 0:
                return True
            if not self._click_pager("prev"):
                break
            time.sleep(0.4)
            self._try_filter_search(course_code)

        return self.page.locator(f"text={course_code}").count() > 0

    def _locate_row_on_current_page(self, course_code: str, timeout_ms: int) -> Optional[Locator]:
        code_loc = self.page.locator(f"text={course_code}").first
        try:
            code_loc.wait_for(timeout=timeout_ms)
        except Exception:
            return None

        row = code_loc.locator("xpath=ancestor::tr[1]")
        if row.count() > 0:
            return row

        row = code_loc.locator('xpath=ancestor::*[@role="row"][1]')
        if row.count() > 0:
            return row

        container = code_loc.locator("xpath=ancestor::div[1]")
        if container.count() > 0:
            return container

        return code_loc

    def _locate_row(self, course_code: str, timeout_ms: int = 8_000) -> Optional[Locator]:
        self.goto_grab_page()
        self._try_filter_search(course_code)

        row = self._locate_row_on_current_page(course_code, timeout_ms)
        if row is not None:
            return row

        if self._paginate_for_course(course_code):
            return self._locate_row_on_current_page(course_code, timeout_ms=3_000)

        return None

    def query_status(self, course_code: str) -> CourseStatus:
        if course_code not in TARGET_COURSE_SET:
            raise ValueError(f"Refuse to query unexpected course: {course_code}")

        row = self._locate_row(course_code)
        if row is None:
            return CourseStatus.NOT_FOUND
        try:
            text = row.inner_text(timeout=3_000)
        except Exception:
            try:
                text = " ".join(row.all_inner_texts())
            except Exception:
                text = ""
        text = redact_text(text)
        return _infer_status_from_text(text)

    def submit(self, course_code: str) -> SubmitResult:
        if course_code not in TARGET_COURSE_SET:
            raise ValueError(f"Refuse to submit unexpected course: {course_code}")

        row = self._locate_row(course_code)
        if row is None:
            return SubmitResult(ok=False, status=CourseStatus.NOT_FOUND, message="课程未找到（可能需要调整筛选/分页）。")

        try:
            row_text = row.inner_text(timeout=2_000)
        except Exception:
            row_text = ""
        if _infer_status_from_text(row_text) == CourseStatus.ALREADY_SELECTED:
            return SubmitResult(ok=True, status=CourseStatus.ALREADY_SELECTED, message="页面显示已选。")

        captured = []

        def _on_response(resp):  # noqa: ANN001
            try:
                if "newxk.urp.seu.edu.cn" in resp.url and resp.request.method == "POST":
                    captured.append(resp)
            except Exception:
                pass

        try:
            self.page.on("response", _on_response)
        except Exception:
            captured = []

        try:
            btn = row.get_by_role("button", name=_BTN_RE).first
            if btn.count() == 0:
                btn = row.locator("text=抢课").first
                if btn.count() == 0:
                    btn = row.locator("text=选课").first
            if btn.count() == 0:
                return SubmitResult(ok=False, status=CourseStatus.FAILED, message="未找到“选课/抢课”按钮（可能页面结构有变化）。")
            btn.scroll_into_view_if_needed()
            btn.click()
        except Exception as e:
            return SubmitResult(ok=False, status=CourseStatus.FAILED, message=f"未能点击选课按钮：{e}")

        try:
            dialog = self.page.get_by_role("dialog").first
            if dialog.count() > 0:
                cbtn = dialog.get_by_role("button", name=_CONFIRM_RE).first
                if cbtn.count() > 0:
                    cbtn.click()
        except Exception:
            pass

        time.sleep(1.0)

        try:
            self.page.off("response", _on_response)
        except Exception:
            pass

        msg = ""
        try:
            toast = self.page.locator(".el-message, .ant-message, [role='alert'], .toast, .message").first
            if toast.count() > 0:
                msg = toast.inner_text(timeout=1_500).strip()
        except Exception:
            msg = ""

        status = _infer_status_from_text(msg) if msg else CourseStatus.UNKNOWN
        ok = status in {CourseStatus.ALREADY_SELECTED, CourseStatus.SELECTED_SUCCESS}

        try:
            ts = now_shanghai().strftime("%Y%m%d_%H%M%S")
            out_dir = ensure_dir(self.cfg.evidence_dir)
            ev_path = out_dir / f"{ts}_browser_submit_{course_code}.json"

            last = captured[-1] if captured else None
            preview = ""
            last_url = ""
            last_status = None
            if last is not None:
                last_url = last.url
                last_status = last.status
                try:
                    ct = (last.headers.get("content-type") or "").lower()
                    if "application/json" in ct:
                        preview = redact_text(str(last.json()))[:2000]
                    else:
                        preview = redact_text(last.text())[:2000]
                except Exception:
                    preview = ""

            safe_write_json(ev_path, {
                "course_code": course_code,
                "timestamp": ts,
                "toast_message": redact_text(msg),
                "captured_last_post": {
                    "url": redact_url(last_url),
                    "status": last_status,
                    "response_preview": preview,
                } if last is not None else None,
            })
        except Exception:
            pass

        return SubmitResult(ok=ok, status=status, message=redact_text(msg) if msg else "已提交（浏览器模式），等待二次校验。")

    def verify_selected(self, course_code: str) -> bool:
        if course_code not in TARGET_COURSE_SET:
            raise ValueError(f"Refuse to verify unexpected course: {course_code}")

        self.goto_grab_page()

        for label in ["已选课程", "已选", "课表", "我的课表", "选课结果", "选课记录"]:
            try:
                loc = self.page.get_by_text(label, exact=False).first
                if loc.count() == 0:
                    continue
                loc.scroll_into_view_if_needed()
                loc.click()
                time.sleep(0.6)
                if self.page.locator(f"text={course_code}").count() > 0:
                    return True
            except Exception:
                continue

        try:
            self.goto_grab_page()
            row = self._locate_row(course_code, timeout_ms=5_000)
            if row is None:
                return False
            text = row.inner_text(timeout=3_000)
            return _infer_status_from_text(text) == CourseStatus.ALREADY_SELECTED
        except Exception:
            return False

    def save_screenshot(self, name: str) -> str:
        ts = now_shanghai().strftime("%Y%m%d_%H%M%S")
        out_dir = ensure_dir(self.cfg.evidence_dir)
        path = out_dir / f"{ts}_{name}.png"
        try:
            self.page.screenshot(path=str(path), full_page=True)
        except Exception:
            return ""
        return str(path)
