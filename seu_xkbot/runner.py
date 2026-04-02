from __future__ import annotations

import httpx
import time

from .api_profile import ApiProfile
from .auth import PlaywrightSession
from .config import BotConfig, TARGET_COURSES_PRIORITY
from .redaction import redact_url
from .report import CourseRunStats, RunReport
from .utils import ExponentialBackoff, RateLimiter, StopFlag, now_shanghai
from .selectors.api import ApiSelector
from .selectors.browser import BrowserSelector


def _new_httpx_client(session: PlaywrightSession) -> httpx.Client:
    cookies = session.get_httpx_cookies()
    return httpx.Client(
        cookies=cookies,
        timeout=httpx.Timeout(20.0, connect=10.0),
        follow_redirects=False,
    )


def run_bot(cfg: BotConfig, logger) -> int:  # noqa: ANN001
    session = PlaywrightSession(cfg=cfg, logger=logger)
    page = session.start()

    browser = BrowserSelector(cfg=cfg, page=page, logger=logger)

    profile = ApiProfile.load(cfg.api_profile_path)
    client = _new_httpx_client(session)
    api = ApiSelector(cfg=cfg, client=client, profile=profile, logger=logger)

    logger.info("目标课程（仅允许提交这些）：%s", ", ".join(TARGET_COURSES_PRIORITY))
    logger.info("运行截止时间（Asia/Shanghai）：%s", cfg.end_time.isoformat())
    logger.info("运行模式：%s（auto=profile 就绪则 API，否则浏览器）", cfg.mode)

    if cfg.mode in {"api", "auto"} and profile.submit:
        logger.info("已加载 API profile（submit 模板存在）。注意：不会在日志中输出 token/cookie。")
    else:
        logger.info("未加载/未配置 API profile，将使用浏览器模式。")

    stop = StopFlag(cfg.stop_file)
    rate = RateLimiter(cfg.min_interval_sec, cfg.max_interval_sec)
    backoff = ExponentialBackoff(cfg.backoff_base_sec, cfg.backoff_factor, cfg.backoff_max_sec, cfg.backoff_jitter)

    report = RunReport(mode=cfg.mode, batch_id=cfg.batch_id)
    for c in TARGET_COURSES_PRIORITY:
        report.courses[c] = CourseRunStats(course_code=c)

    loop_n = 0
    stop_reason = ""
    try:
        while True:
            if stop.check():
                stop_reason = stop.reason or "stopped"
                break
            if now_shanghai() >= cfg.end_time:
                stop_reason = "deadline_reached"
                break
            
            def _need_manual_login_page() -> bool:
                try:
                    if page.locator('input[type="password"]').count() > 0:
                        return True
                except Exception:
                    pass
                u = (page.url or "").lower()
                return ("cas" in u) or ("sso" in u) or ("/xsxk/auth/" in u) or ("/login" in u)

            if _need_manual_login_page():
                logger.warning("检测到需要手动登录/验证（URL：%s）", redact_url(page.url))
                logger.warning("请在浏览器中完成验证码/2FA/登录，完成后回车继续。")
                input()
                page.wait_for_timeout(800)
                continue


            loop_n += 1

            if cfg.reload_every_n_loops > 0 and loop_n % cfg.reload_every_n_loops == 0:
                # Reload current page to refresh data; avoid touching auth flow pages.
                if not _need_manual_login_page():
                    try:
                        logger.info("Periodic page reload: %s", redact_url(page.url))
                        page.reload(wait_until="domcontentloaded")
                    except Exception as e:
                        logger.warning("Reload failed (ignored): %s", e)
                else:
                    page.wait_for_timeout(1200)


            for course_code in TARGET_COURSES_PRIORITY:
                stats = report.courses[course_code]
                if stats.success:
                    continue

                if stop.check():
                    stop_reason = stop.reason or "stopped"
                    break
                if now_shanghai() >= cfg.end_time:
                    stop_reason = "deadline_reached"
                    break

                if "newxk.urp.seu.edu.cn" not in page.url:
                    logger.warning("检测到不在选课域名（URL=%s），尝试重新登录。", redact_url(page.url))
                    session.ensure_logged_in()
                    api.client.cookies = session.get_httpx_cookies()

                if browser.verify_selected(course_code):
                    stats.mark_success()
                    browser.save_screenshot(f"verify_success_{course_code}")
                    logger.info("二次校验：课程 %s 已在已选列表/课表中。", course_code)
                    if all(s.success for s in report.courses.values()):
                        stop_reason = "all_courses_selected"
                        break
                    continue

                q_status = browser.query_status(course_code)
                stats.last_status = q_status.value
                logger.info("课程 %s 当前状态（页面推断）：%s", course_code, q_status.value)

                if cfg.mode == "api":
                    use_api = True
                elif cfg.mode == "browser":
                    use_api = False
                else:
                    use_api = profile.ready_for(course_code)

                if use_api and not profile.ready_for(course_code):
                    logger.warning("API mode 需要课程 key 映射，但 course=%s 未就绪；改用浏览器模式。", course_code)
                    use_api = False

                selector = api if use_api else browser

                stats.attempts += 1
                logger.info("尝试 #%s：提交选课 course=%s （mode=%s）", stats.attempts, course_code, "api" if use_api else "browser")
                res = selector.submit(course_code)
                stats.last_status = res.status.value
                if not res.ok:
                    stats.last_error = res.message

                browser.save_screenshot(f"after_submit_{course_code}")

                if (res.http_status in {401, 403} or "登录失效" in (res.message or "") or "重定向到登录" in (res.message or "")):
                    logger.warning("疑似登录失效，进入重新登录流程。")
                    backoff.reset()
                    session.ensure_logged_in()
                    api.client.cookies = session.get_httpx_cookies()
                    rate.sleep_if_needed()
                    continue

                if res.http_status in {429} or (res.http_status is not None and 500 <= res.http_status < 600) or "429" in (res.message or ""):
                    delay = backoff.next_delay()
                    logger.warning("触发退避：%s（等待 %.1fs 后继续）。", res.message, delay)
                    time.sleep(delay)
                else:
                    backoff.reset()

                if browser.verify_selected(course_code):
                    stats.mark_success()
                    browser.save_screenshot(f"success_{course_code}")
                    logger.info("课程 %s 选课成功（二次校验通过）。", course_code)
                    if all(s.success for s in report.courses.values()):
                        stop_reason = "all_courses_selected"
                        break
                else:
                    logger.info("课程 %s 暂未选上（或校验未通过）：%s", course_code, res.message or res.status.value)

                rate.sleep_if_needed()

            if stop_reason:
                break

    finally:
        if not stop_reason:
            stop_reason = "finished"

        report.end(stop_reason)
        report_path = report.save(cfg.report_dir)

        logger.info("=" * 60)
        logger.info("运行结束：%s", stop_reason)
        for c in TARGET_COURSES_PRIORITY:
            s = report.courses[c]
            logger.info(
                "课程 %s | success=%s | attempts=%s | last_status=%s | success_time=%s | last_error=%s",
                c, s.success, s.attempts, s.last_status, s.success_time, s.last_error
            )
        logger.info("报告已保存：%s", report_path)
        logger.info("可通过创建停止文件 %s 来提前停止脚本。", cfg.stop_file)
        logger.info("=" * 60)

        try:
            client.close()
        except Exception:
            pass
        try:
            session.close()
        except Exception:
            pass

    return 0 if all(s.success for s in report.courses.values()) else 2
