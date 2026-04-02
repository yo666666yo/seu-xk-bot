from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from .api_profile import ApiProfile, ApiRequestTemplate
from .redaction import redact_url


def _safe_get(d: dict, path: list[str], default=None):  # noqa: ANN001
    cur = d
    for k in path:
        if not isinstance(cur, dict) or k not in cur:
            return default
        cur = cur[k]
    return cur


def load_har(path: str) -> dict:
    p = Path(path)
    return json.loads(p.read_text(encoding="utf-8"))


def list_har_requests(har_path: str, domain_keyword: str = "newxk.urp.seu.edu.cn") -> list[dict]:
    """Return entries that match the domain (do NOT print sensitive content)."""
    har = load_har(har_path)
    entries = _safe_get(har, ["log", "entries"], default=[])
    out = []
    for i, e in enumerate(entries):
        req = e.get("request") or {}
        url = req.get("url") or ""
        if domain_keyword not in url:
            continue
        out.append({"index": i, "entry": e})
    return out


def print_candidates(har_path: str, logger=None) -> None:  # noqa: ANN001
    """List candidate requests in HAR without leaking cookies/tokens/PII.

    仅打印：index / method / url(脱敏) / status / mime / 是否有 body。
    如果你需要看响应字段，请在浏览器 DevTools 里看（更安全）。
    """
    items = list_har_requests(har_path)
    if logger:
        logger.info("HAR 中属于 newxk 域名的请求条目数：%s", len(items))
    for item in items:
        i = item["index"]
        e = item["entry"]
        req = e.get("request") or {}
        resp = e.get("response") or {}

        method = req.get("method")
        url = redact_url(req.get("url") or "")
        status = resp.get("status")
        mime = _safe_get(req, ["postData", "mimeType"], default="") or ""
        has_body = bool(_safe_get(req, ["postData", "text"], default=""))

        line = f"[{i}] {method} {url} | status={status} | mime={mime} | body={'Y' if has_body else 'N'}"
        if logger:
            logger.info(line)
        else:
            print(line)


def build_api_profile_from_har(
    har_path: str,
    submit_index: int,
    out_path: str = "api_profile.json",
    batch_id: str = "",
) -> str:
    """Extract a submit request template from HAR (sanitized).

    注意：
    - HAR 文件包含 cookie/token 等敏感信息，请不要上传/分享。
    - 本函数会写出一个“请求模板”，但不会自动推断字段含义；
      你需要根据 DevTools 的 Headers/Payload/Response 自己把：
        1) body_template 里“课程 id/教学班 id”等字段替换为 {{COURSE_KEY}}
        2) course_key_map 补全（两门课各自的 key）
        3) 如需动态 CSRF/XSRF header，可用 {{COOKIE:CookieName}} 占位符
    """
    har = load_har(har_path)
    entries = _safe_get(har, ["log", "entries"], default=[])
    if submit_index < 0 or submit_index >= len(entries):
        raise ValueError("submit_index out of range")

    e = entries[submit_index]
    req = e.get("request") or {}

    url = req.get("url") or ""
    method = (req.get("method") or "POST").upper()
    headers_list = req.get("headers") or []
    headers: dict[str, str] = {h.get("name", ""): h.get("value", "") for h in headers_list if h.get("name")}

    # Drop sensitive headers; cookies will come from Playwright->httpx.
    for k in list(headers.keys()):
        if k.lower() in {"cookie", "authorization", "proxy-authorization"}:
            headers.pop(k, None)

    post = req.get("postData") or {}
    mime = (post.get("mimeType") or "").lower()
    raw_text = post.get("text")

    body_type = "none"
    body_template: Any = None
    if raw_text:
        if "application/json" in mime:
            body_type = "json"
            try:
                body_template = json.loads(raw_text)
            except Exception:
                body_type = "text"
                body_template = raw_text
        elif "application/x-www-form-urlencoded" in mime:
            body_type = "form"
            body_template = {k: v for k, v in parse_qsl(raw_text, keep_blank_values=True)}
        else:
            body_type = "text"
            body_template = raw_text

    profile = ApiProfile(batch_id=batch_id or "")
    profile.submit = ApiRequestTemplate(
        url=url,
        method=method,
        headers=headers,
        body_type=body_type,
        body_template=body_template,
    )

    profile.course_key_map = {}

    Path(out_path).write_text(json.dumps({
        "batch_id": profile.batch_id,
        "course_key_map": profile.course_key_map,
        "course_key_placeholder": profile.course_key_placeholder,
        "batch_id_placeholder": profile.batch_id_placeholder,
        "submit": {
            "url": profile.submit.url,
            "method": profile.submit.method,
            "headers": profile.submit.headers,
            "body_type": profile.submit.body_type,
            "body_template": profile.submit.body_template,
        } if profile.submit else None,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    return out_path
