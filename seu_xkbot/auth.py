from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import httpx
from playwright.sync_api import Browser, BrowserContext, Page, Playwright, sync_playwright

from .config import BotConfig
from .redaction import mask_user_id, redact_url
from .utils import chmod600, ensure_dir

def _find_system_chrome_windows() -> Optional[str]:
    # 允许手动指定（最稳）
    envp = os.environ.get("PW_CHROME_PATH") or os.environ.get("CHROME_PATH")
    if envp and os.path.exists(envp):
        return envp

    # 常见 Chrome/Edge 路径
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Google\Chrome\Application\chrome.exe"),
        # Edge（没有 Chrome 时可用）
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Microsoft\Edge\Application\msedge.exe"),
    ]
    for p in candidates:
        if p and os.path.exists(p):
            return p
    return None

def _is_auth_flow_url(url: str) -> bool:
    u = (url or "").lower()
    return (
        "/xsxk/auth/" in u
        or "/xsxk/login" in u
        or ("login" in u and "xsxk" in u)
        or "cas" in u
        or "sso" in u
    )


def _is_grab_page(url: str) -> bool:
    return "/xsxk/elective/grablessons" in (url or "").lower()


def _need_manual_login(page: Page) -> bool:
    """用页面结构判断是否需要登录，比用 URL 更可靠。"""
    try:
        if page.locator('input[type="password"]').count() > 0:
            return True
    except Exception:
        pass

    # 仅把明显的 SSO/CAS/login URL 当成“可能在登录流程中”
    return _is_auth_flow_url(page.url)


def _is_newxk_domain(url: str) -> bool:
    return "newxk.urp.seu.edu.cn" in (url or "")


def _find_chrome_executable_windows() -> Optional[str]:
    """Best-effort locate Chrome on Windows."""
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(os.path.join(local, r"Google\Chrome\Application\chrome.exe"))

    for p in candidates:
        if os.path.exists(p):
            return p
    return None


@dataclass
class PlaywrightSession:
    """A Playwright browser session that supports manual captcha/2FA completion.

    说明：
    - 只负责“半自动”登录：脚本可填写账号密码，但验证码/滑块/2FA 必须你手动完成。
    - 登录成功后可提取 cookies，用于后续 httpx API 调用。
    - 兼容模式：优先使用本机 Chrome + 持久化 profile（更像真实浏览器，减少兼容问题）。
    """

    cfg: BotConfig
    logger: any  # logging.Logger
    playwright: Optional[Playwright] = None
    browser: Optional[Browser] = None
    context: Optional[BrowserContext] = None
    page: Optional[Page] = None

    def start(self) -> Page:
        self.playwright = sync_playwright().start()

        # ✅ 持久化 profile 目录（包含登录态 cookie/localStorage）
        user_data_dir = Path(getattr(self.cfg, "pw_user_data_dir", str(Path.cwd() / ".pw-profile"))).resolve()
        ensure_dir(user_data_dir)

        launch_args = [
            "--no-sandbox",
        ]

        self.logger.info("启动浏览器会话（优先使用本机 Chrome/Edge，profile=%s）。", user_data_dir)

        # ✅ 用“持久化上下文”启动：这一步会替代 browser + new_context
        # 优先 channel="chrome"（如果你的 Playwright 版本支持）
        try:
            self.context = self.playwright.chromium.launch_persistent_context(
                user_data_dir=str(user_data_dir),
                headless=self.cfg.headless,
                slow_mo=self.cfg.slow_mo_ms,
                channel="chrome",              # ⭐关键：用本机 Chrome
                args=launch_args,
                viewport=None,
            )
            self.browser = None  # persistent_context 自己管理浏览器进程
        except TypeError:
            # 老版本 Playwright 不支持 channel，用 executable_path 指定
            chrome_exe = _find_system_chrome_windows()
            if not chrome_exe:
                raise RuntimeError(
                    "未找到本机 Chrome/Edge。请先安装 Chrome，或设置环境变量 PW_CHROME_PATH 指向 chrome.exe/msedge.exe"
                )
            self.context = self.playwright.chromium.launch_persistent_context(
                user_data_dir=str(user_data_dir),
                headless=self.cfg.headless,
                slow_mo=self.cfg.slow_mo_ms,
                executable_path=chrome_exe,     # ⭐关键：指定本机浏览器
                args=launch_args,
                viewport=None,
            )
            self.browser = None
        except Exception as e:
            raise RuntimeError(f"启动本机 Chrome 失败：{e}")

        assert self.context is not None
        self._setup_routes(self.context)

        self.page = self.context.new_page()
        self.page.set_default_timeout(self.cfg.browser_timeout_ms)

        # ✅ 这里不要搞自动刷新，直接进入“手动登录等待”
        self.ensure_logged_in()

        # ✅ 登录后保存一次（敏感，别外传；配合 .gitignore）
        try:
            self.export_storage_state(getattr(self.cfg, "pw_storage_state", "storage_state.json"))
        except Exception:
            pass

        return self.page


    def _fallback_chromium(self, args: list[str]) -> None:
        """Fallback: launch bundled Chromium (non-persistent)."""
        assert self.playwright is not None
        self.browser = self.playwright.chromium.launch(
            headless=self.cfg.headless,
            slow_mo=self.cfg.slow_mo_ms,
            args=args,
        )
        self.context = self.browser.new_context()

    def _setup_routes(self, context: BrowserContext) -> None:
        """Block heavy resources + third-party to reduce load and risk."""

        def route_handler(route, request):  # noqa: ANN001
            try:
                url = request.url
                rtype = request.resource_type

                # Block heavy resources to reduce load.
                # BUT: allow captcha/login related images to avoid breaking manual verification.
                # ✅ 登录/选课页面可能依赖图片/字体（尤其验证码），不要拦 image/font
                if rtype in {"media"}:
                    return route.abort()

                # Block common analytics domains (best-effort)
                if any(d in url for d in ["google-analytics", "cnzz", "baidu.com/hm", "doubleclick"]):
                    return route.abort()

                return route.continue_()
            except Exception as exc:
                if exc.__class__.__name__ == "TargetClosedError":
                    return
                raise

        context.route("**/*", route_handler)

    def ensure_logged_in(self) -> None:
        """
        进入选课入口并确保登录态就绪。

        合规点：
        - 不绕过验证码/2FA
        - 若停留在登录页，就暂停等待你手动输入完成
        """
        assert self.page is not None
        page = self.page

        if _is_grab_page(self._safe_page_url(page)) and (not _is_auth_flow_url(self._safe_page_url(page))):
            self.logger.info("Refreshing current page: %s", redact_url(page.url))
            try:
                page.reload(wait_until="domcontentloaded")
            except Exception:
                pass
        else:
            page = self._wait_for_grab_or_auth(page)

        if _need_manual_login(page):
            self.logger.info("检测到需要登录/认证（URL：%s），进入半自动登录流程。", redact_url(page.url))
            self._login_flow(page)

        # 只要仍需要登录，就循环等待你手动完成（不再靠 URL）
        while _need_manual_login(page):
            self.logger.warning("请在浏览器里手动完成验证码/2FA/登录，完成后回终端按回车继续。")
            input(">>> 完成后按回车继续...")
            try:
                page.wait_for_timeout(800)
            except Exception:
                page = self._wait_for_grab_or_auth(page)

        if not _is_grab_page(self._safe_page_url(page)):
            self.logger.warning(
                "Not on grablessons page yet. Open the tokenized grablessons URL in the browser, then press Enter."
            )
            page = self._wait_for_grab_or_auth(page)

        self.logger.info("登录态就绪（URL：%s）。", redact_url(page.url))

    def _safe_page_url(self, page: Page) -> str:
        try:
            return page.url or ""
        except Exception:
            return ""

    def _select_active_page(self, page: Page) -> Page:
        pages = []
        if self.context:
            try:
                pages = [p for p in self.context.pages if not p.is_closed()]
            except Exception:
                pages = []

        for p in pages:
            url = self._safe_page_url(p)
            if _is_grab_page(url) or _is_auth_flow_url(url):
                self.page = p
                return p

        for p in pages:
            url = self._safe_page_url(p)
            if _is_newxk_domain(url):
                self.page = p
                return p

        if pages:
            if page is not None:
                try:
                    if not page.is_closed():
                        return page
                except Exception:
                    pass
            self.page = pages[-1]
            return pages[-1]

        if page is not None:
            try:
                if not page.is_closed():
                    return page
            except Exception:
                pass

        if not self.context:
            return page

        try:
            new_page = self.context.new_page()
            new_page.set_default_timeout(self.cfg.browser_timeout_ms)
            self.page = new_page
            return new_page
        except Exception:
            return page

    def _wait_for_grab_or_auth(self, page: Page) -> Page:
        while True:
            page = self._select_active_page(page)
            url = self._safe_page_url(page)
            if _is_grab_page(url) or _is_auth_flow_url(url) or _is_newxk_domain(url):
                return page
            self.logger.warning(
                "Open the tokenized grablessons page in the browser, then press Enter to continue."
            )
            input(">>> After it loads, press Enter to continue...")
            try:
                page.wait_for_timeout(500)
            except Exception as exc:
                if exc.__class__.__name__ != "TargetClosedError":
                    raise
                page = self._select_active_page(page)


    def _login_flow(self, page: Page) -> None:
        """Fill username/password then let user finish captcha/2FA manually."""
        uid_masked = mask_user_id(self.cfg.seu_id)
        self.logger.info("尝试填写账号信息（学号已脱敏：%s）。", uid_masked)

        # 兼容更多常见字段名（newxk 自己的登录页 / CAS 登录页）
        user_loc = page.locator(
            'input[name="username"], input#username, input[name="user"], input[name="loginName"], '
            'input[name="userId"], input#userId, input[type="text"]'
        ).first
        pass_loc = page.locator(
            'input[name="password"], input#password, input[name="pwd"], input#pwd, input[type="password"]'
        ).first

        try:
            user_loc.wait_for(timeout=10_000)
            if self.cfg.seu_id:
                user_loc.fill(self.cfg.seu_id)
        except Exception:
            self.logger.warning("未能自动定位用户名输入框；请你在浏览器中手动输入。")

        try:
            pass_loc.wait_for(timeout=10_000)
            if self.cfg.seu_password:
                pass_loc.fill(self.cfg.seu_password)
        except Exception:
            self.logger.warning("未能自动定位密码输入框；请你在浏览器中手动输入。")

        # 不保证能自动点登录（有验证码时点了也可能失败），尽量不干预
        try:
            btn = page.locator(
                'button[type="submit"], input[type="submit"], button:has-text("登录"), button:has-text("登 录")'
            ).first
            if btn.count() > 0:
                btn.click()
        except Exception:
            pass

    def _manual_continue(self, page: Page) -> None:
        """
        Let user solve captcha/2FA then continue.

        设计：
        - 如果仍在登录页，脚本会停住等待你手动操作（不会自动刷新）
        - 你按回车后，脚本会等待一小段时间看是否已跳转成功
        """
        # 如果已经不是登录页且在 newxk 域名，直接返回
        if _is_newxk_domain(page.url) and (not _is_auth_flow_url(page.url)):
            return

        while True:
            self.logger.warning(
                "如有验证码/滑块/短信验证等，请在打开的浏览器中**手动完成**。完成后回到终端按回车继续。"
            )
            input(">>> 完成验证并确认已登录后，按回车继续...")

            # 等待最多 30 秒观察是否跳转离开登录页
            for _ in range(60):
                if _is_newxk_domain(page.url) and (not _is_auth_flow_url(page.url)):
                    return
                time.sleep(0.5)

            # 仍未离开登录页，继续下一轮等待
            self.logger.warning("看起来仍未完成登录（当前 URL：%s）。请继续在浏览器内完成验证/提交。", redact_url(page.url))

    def export_storage_state(self, path: str = "storage_state.json") -> None:
        """Save cookies + localStorage (sensitive)."""
        assert self.context is not None
        p = Path(path)
        ensure_dir(p.parent)
        self.context.storage_state(path=str(p))
        chmod600(p)
        self.logger.info("已保存 storage_state 到 %s（包含 cookies/token，请妥善保管，不要上传/分享）。", p)

    def get_httpx_cookies(self) -> httpx.Cookies:
        """Extract cookies from browser context into an httpx cookie jar."""
        assert self.context is not None
        jar = httpx.Cookies()
        for c in self.context.cookies():
            try:
                jar.set(
                    name=c.get("name", ""),
                    value=c.get("value", ""),
                    domain=c.get("domain"),
                    path=c.get("path") or "/",
                )
            except Exception:
                continue
        return jar

    def close(self) -> None:
        try:
            if self.context:
                self.context.close()
        except Exception:
            pass
        try:
            if self.browser:
                self.browser.close()
        except Exception:
            pass
        try:
            if self.playwright:
                self.playwright.stop()
        except Exception:
            pass
