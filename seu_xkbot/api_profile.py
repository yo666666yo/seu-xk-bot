from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

from .redaction import redact_headers, redact_url

_COOKIE_PLACEHOLDER_RE = re.compile(r"\{\{COOKIE:([^}]+)\}\}")


@dataclass
class ApiRequestTemplate:
    """A request template extracted from HAR/DevTools (sanitized).

    注意：模板中可使用占位符：
    - {{BATCH_ID}}
    - {{COURSE_KEY}}
    - {{COOKIE:CookieName}}  （运行时从当前登录态 cookies 里取值）
    """

    url: str
    method: str = "POST"
    headers: Dict[str, str] = field(default_factory=dict)
    body_type: str = "json"  # json | form | text | none
    body_template: Any = None  # dict/str/None

    def redacted_dict(self) -> dict:
        return {
            "url": redact_url(self.url),
            "method": self.method,
            "headers": redact_headers(self.headers),
            "body_type": self.body_type,
            "body_template": "<omitted>",
        }


@dataclass
class ApiProfile:
    """Holds templates and per-course mapping needed for API mode.

    不假设系统字段名，因此你需要通过抓包把 submit 请求模板填进来。
    """

    batch_id: str = ""
    submit: Optional[ApiRequestTemplate] = None

    list: Optional[ApiRequestTemplate] = None
    course_secret_map: Dict[str, str] = field(default_factory=dict)
    secret_val_placeholder: str = "{{SECRET_VAL}}"
    course_code_placeholder: str = "{{COURSE_CODE}}"
    
    # Map from course_code -> course_key (string/int)
    course_key_map: Dict[str, str] = field(default_factory=dict)

    course_key_placeholder: str = "{{COURSE_KEY}}"
    batch_id_placeholder: str = "{{BATCH_ID}}"

    def ready_for(self, course_code: str) -> bool:
        return self.submit is not None


    @staticmethod
    def load(path: str) -> "ApiProfile":
        p = Path(path)
        if not p.exists():
            return ApiProfile()

        data = json.loads(p.read_text(encoding="utf-8"))
        prof = ApiProfile()
        prof.batch_id = str(data.get("batch_id", "") or "")
        prof.course_secret_map = {str(k): str(v) for k, v in (data.get("course_secret_map") or {}).items()}
        prof.secret_val_placeholder = data.get("secret_val_placeholder", "{{SECRET_VAL}}")
        prof.course_code_placeholder = data.get("course_code_placeholder", "{{COURSE_CODE}}")

        lst = data.get("list")
        if lst:
            prof.list = ApiRequestTemplate(
                url=str(lst.get("url", "")),
                method=str(lst.get("method", "POST")).upper(),
                headers={str(k): str(v) for k, v in (lst.get("headers") or {}).items()},
                body_type=str(lst.get("body_type", "json")),
                body_template=lst.get("body_template"),
            )

        return prof

    def save(self, path: str) -> None:
        p = Path(path)
        obj = {
            "batch_id": self.batch_id,
            "course_key_map": self.course_key_map,
            "course_key_placeholder": self.course_key_placeholder,
            "batch_id_placeholder": self.batch_id_placeholder,
            "course_secret_map": self.course_secret_map,
            "submit": None,
        }
        if self.submit:
            obj["submit"] = {
                "url": self.submit.url,
                "method": self.submit.method,
                "headers": self.submit.headers,
                "body_type": self.submit.body_type,
                "body_template": self.submit.body_template,
            }
        p.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")

    def render_headers(self, course_code: str, batch_id: str, cookies: httpx.Cookies) -> dict[str, str]:
        if not self.submit:
            return {}
        rendered: dict[str, str] = {}
        for k, v in (self.submit.headers or {}).items():
            if isinstance(v, str):
                rendered[k] = self._render_string(v, course_code=course_code, batch_id=batch_id, cookies=cookies)
            else:
                rendered[k] = str(v)
        return rendered

    def render_body(self, course_code: str, batch_id: str, cookies: httpx.Cookies) -> Any:
        if not self.submit:
            return None
        body = self.submit.body_template
        if body is None:
            return None
        if isinstance(body, dict) or isinstance(body, list):
            return _deep_render(body, course_code=course_code, batch_id=batch_id, cookies=cookies, prof=self)
        if isinstance(body, str):
            return self._render_string(body, course_code=course_code, batch_id=batch_id, cookies=cookies)
        return body

    def _render_string(self, s: str, course_code: str, batch_id: str, cookies: httpx.Cookies) -> str:
        course_key = self.course_key_map.get(course_code, "")
        secret_val = self.course_secret_map.get(course_code, "")

        out = s
        out = out.replace(self.course_key_placeholder, course_key)
        out = out.replace(self.batch_id_placeholder, batch_id)
        out = out.replace(self.course_code_placeholder, course_code)
        out = out.replace(self.secret_val_placeholder, secret_val)

        def repl(m: re.Match) -> str:
            name = (m.group(1) or "").strip()
            try:
                val = cookies.get(name)
            except Exception:
                val = None
            return val if val is not None else ""

        out = _COOKIE_PLACEHOLDER_RE.sub(repl, out)
        return out

    def redacted_summary(self) -> dict:
        return {
            "batch_id": self.batch_id,
            "course_key_map": {k: "***" for k in self.course_key_map.keys()},
            "submit": self.submit.redacted_dict() if self.submit else None,
        }


def _deep_render(obj: Any, *, course_code: str, batch_id: str, cookies: httpx.Cookies, prof: ApiProfile) -> Any:
    if isinstance(obj, dict):
        return {k: _deep_render(v, course_code=course_code, batch_id=batch_id, cookies=cookies, prof=prof) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_deep_render(x, course_code=course_code, batch_id=batch_id, cookies=cookies, prof=prof) for x in obj]
    if isinstance(obj, str):
        return prof._render_string(obj, course_code=course_code, batch_id=batch_id, cookies=cookies)
    return obj
