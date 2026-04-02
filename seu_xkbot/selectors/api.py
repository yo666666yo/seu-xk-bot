from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx

from ..api_profile import ApiProfile
from ..config import TARGET_COURSE_SET, BotConfig
from ..redaction import redact_headers, redact_text, redact_url
from ..utils import ensure_dir, now_shanghai, safe_write_json
from .base import CourseStatus, SelectorBase, SubmitResult


def _guess_status_from_response(obj: Any) -> CourseStatus:
    """Heuristic only; final truth must be verified via UI/API query."""
    if obj is None:
        return CourseStatus.UNKNOWN
    if isinstance(obj, dict):
        for key in ["success", "ok", "isSuccess"]:
            if key in obj and isinstance(obj[key], bool):
                return CourseStatus.SELECTED_SUCCESS if obj[key] else CourseStatus.FAILED
        for key in ["msg", "message", "error", "errMsg"]:
            if key in obj and isinstance(obj[key], str):
                m = obj[key]
                if "成功" in m:
                    return CourseStatus.SELECTED_SUCCESS
                if "满" in m:
                    return CourseStatus.FULL
                if "冲突" in m:
                    return CourseStatus.CONFLICT
                if "未开始" in m or "未开放" in m:
                    return CourseStatus.NOT_IN_WINDOW
                return CourseStatus.FAILED
    if isinstance(obj, str):
        if "成功" in obj:
            return CourseStatus.SELECTED_SUCCESS
        if "满" in obj:
            return CourseStatus.FULL
        if "冲突" in obj:
            return CourseStatus.CONFLICT
    return CourseStatus.UNKNOWN


@dataclass
class ApiSelector(SelectorBase):
    """API submit selector driven by user-captured ApiProfile (no endpoint guessing)."""

    cfg: BotConfig
    client: httpx.Client
    profile: ApiProfile
    logger: any  # logging.Logger

    def query_status(self, course_code: str) -> CourseStatus:
        return CourseStatus.UNKNOWN

    def _walk_dicts(self, obj):
        if isinstance(obj, dict):
            yield obj
            for v in obj.values():
                yield from self._walk_dicts(v)
        elif isinstance(obj, list):
            for x in obj:
                yield from self._walk_dicts(x)

    def _refresh_meta_from_list(self, course_code: str) -> None:
        if not self.profile.list:
            return

        tpl = self.profile.list
        url = tpl.url
        method = tpl.method.upper()

        headers = self.profile.render_headers(course_code=course_code, batch_id=self.cfg.batch_id, cookies=self.client.cookies)
        headers.pop("Cookie", None)
        headers.pop("cookie", None)

        body = self.profile.render_body(course_code=course_code, batch_id=self.cfg.batch_id, cookies=self.client.cookies)

        kwargs = {"headers": headers}
        if tpl.body_type == "json":
            kwargs["json"] = body
        elif tpl.body_type == "form":
            kwargs["data"] = body
        elif tpl.body_type == "text":
            kwargs["content"] = body if isinstance(body, (str, bytes)) else json.dumps(body, ensure_ascii=False)

        resp = self.client.request(method, url, **kwargs)
        ct = (resp.headers.get("content-type") or "").lower()
        data = resp.json() if "application/json" in ct else resp.text

        # 在响应里找 KCH == course_code 的记录，提取 tcList[0] 的 JXBID/secretVal
        for d in self._walk_dicts(data):
            if d.get("KCH") == course_code and isinstance(d.get("tcList"), list) and d["tcList"]:
                tc0 = d["tcList"][0]
                jxbid = tc0.get("JXBID") or tc0.get("clazzId") or tc0.get("teachingClassID")
                secret = tc0.get("secretVal")
                if jxbid:
                    self.profile.course_key_map[course_code] = str(jxbid)
                if secret:
                    self.profile.course_secret_map[course_code] = str(secret)
                return


    def submit(self, course_code: str) -> SubmitResult:
        # 自动刷新当前课程的 clazzId(JXBID) + secretVal（避免写死）
        self._refresh_meta_from_list(course_code)

        if course_code not in TARGET_COURSE_SET:
            raise ValueError(f"Refuse to submit unexpected course: {course_code}")

        if not self.profile.ready_for(course_code):
            return SubmitResult(ok=False, status=CourseStatus.FAILED, message="API profile 未就绪（缺少 submit 模板或课程 key 映射）。")

        assert self.profile.submit is not None
        tpl = self.profile.submit

        url = tpl.url
        method = tpl.method.upper()

        # Safety guard: prevent accidental drop/cancel endpoints (hard constraint).
        low_url = url.lower()
        if any(k in low_url for k in ["drop", "delete", "cancel", "remove"]) or any(k in url for k in ["退课", "退选"]):
            return SubmitResult(ok=False, status=CourseStatus.FAILED, message="安全保护：API 模板 URL 疑似退课/取消操作，已拒绝执行。")

        headers = self.profile.render_headers(course_code=course_code, batch_id=self.cfg.batch_id, cookies=self.client.cookies)
        headers.pop("Cookie", None)
        headers.pop("cookie", None)

        body = self.profile.render_body(course_code=course_code, batch_id=self.cfg.batch_id, cookies=self.client.cookies)

        ts = now_shanghai().strftime("%Y%m%d_%H%M%S")
        evidence_dir = ensure_dir(self.cfg.evidence_dir)
        evidence_path = evidence_dir / f"{ts}_api_submit_{course_code}.json"

        self.logger.info("API 提交选课：%s %s（course=%s）", method, redact_url(url), course_code)

        try:
            kwargs: dict[str, Any] = {"headers": headers}
            if tpl.body_type == "json":
                kwargs["json"] = body
            elif tpl.body_type == "form":
                kwargs["data"] = body
            elif tpl.body_type == "text":
                kwargs["content"] = body if isinstance(body, (str, bytes)) else json.dumps(body, ensure_ascii=False)

            resp = self.client.request(method, url, **kwargs)
            http_status = resp.status_code

            if http_status in {401, 403}:
                return SubmitResult(ok=False, status=CourseStatus.FAILED, http_status=http_status, message="疑似登录失效（401/403）。需要重新登录。")
            if http_status in {301, 302, 303, 307, 308}:
                loc = resp.headers.get("location", "")
                if "cas" in loc.lower() or "login" in loc.lower():
                    return SubmitResult(ok=False, status=CourseStatus.FAILED, http_status=http_status, message="疑似登录失效（重定向到登录）。需要重新登录。")
            if http_status == 429:
                return SubmitResult(ok=False, status=CourseStatus.FAILED, http_status=http_status, message="触发限流/访问过快（429）。将指数退避。")
            if 500 <= http_status < 600:
                return SubmitResult(ok=False, status=CourseStatus.FAILED, http_status=http_status, message=f"服务端错误（{http_status}），将指数退避。")

            data: Any
            content_type = (resp.headers.get("content-type") or "").lower()
            if "application/json" in content_type:
                try:
                    data = resp.json()
                except Exception:
                    data = resp.text
            else:
                data = resp.text

            safe_write_json(evidence_path, {
                "url": redact_url(url),
                "method": method,
                "request_headers": redact_headers(headers),
                "request_body_type": tpl.body_type,
                "request_body": "<omitted>",
                "http_status": http_status,
                "response_preview": redact_text(str(data))[:2000],
                "timestamp": ts,
            })

            status = _guess_status_from_response(data)
            msg = ""
            if isinstance(data, dict):
                msg = str(data.get("msg") or data.get("message") or "")
            elif isinstance(data, str):
                msg = data[:200]
            msg = redact_text(msg)

            return SubmitResult(ok=status == CourseStatus.SELECTED_SUCCESS, status=status, http_status=http_status, message=msg or "API 已提交，等待二次校验。")

        except httpx.RequestError as e:
            safe_write_json(evidence_path, {
                "url": redact_url(url),
                "method": method,
                "error": redact_text(str(e)),
                "timestamp": ts,
            })
            return SubmitResult(ok=False, status=CourseStatus.FAILED, message=f"API 网络请求异常：{e}")
        except Exception as e:
            safe_write_json(evidence_path, {
                "url": redact_url(url),
                "method": method,
                "error": redact_text(str(e)),
                "timestamp": ts,
            })
            return SubmitResult(ok=False, status=CourseStatus.FAILED, message=f"API 请求异常：{e}")
