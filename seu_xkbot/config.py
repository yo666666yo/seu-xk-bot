from __future__ import annotations

import argparse
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import List, Optional

from dotenv import load_dotenv

from .utils import now_shanghai

# Hard constraint: only these courses are allowed to be *submitted*.
TARGET_COURSES_PRIORITY: list[str] = ["B09T1041", "B71G1080"]
TARGET_COURSE_SET: set[str] = set(TARGET_COURSES_PRIORITY)


@dataclass
class BotConfig:
    # Credentials
    seu_id: str
    seu_password: str

    # Platform
    base_url: str = "https://newxk.urp.seu.edu.cn"
    batch_id: str = ""

    # Runtime window (Asia/Shanghai)
    end_time: datetime = field(default_factory=lambda: now_shanghai() + timedelta(hours=72))

    # Rate limiting
    min_interval_sec: float = 1.2
    max_interval_sec: float = 2.0

    # Backoff
    backoff_base_sec: float = 1.0
    backoff_factor: float = 2.0
    backoff_max_sec: float = 60.0
    backoff_jitter: float = 0.2

    # Browser
    headless: bool = False
    slow_mo_ms: int = 0
    browser_timeout_ms: int = 30_000

    # Files
    log_dir: str = "logs"
    evidence_dir: str = "evidence"
    report_dir: str = "reports"
    stop_file: str = "STOP"
    api_profile_path: str = "api_profile.json"

    # Behaviour
    mode: str = "auto"  # auto | api | browser
    reload_every_n_loops: int = 20  # browser page reload frequency to refresh data

    @property
    def grab_url(self) -> str:
        # token should not be hard-coded; we only use batchId here.
        return f"{self.base_url}/xsxk/elective/grablessons?batchId={self.batch_id}"

    @property
    def target_courses(self) -> list[str]:
        return list(TARGET_COURSES_PRIORITY)


def _bool_env(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "y", "on"}


def parse_args_and_env(argv: Optional[List[str]] = None) -> BotConfig:
    """Load .env + env vars + CLI args into BotConfig."""
    load_dotenv(override=False)

    p = argparse.ArgumentParser(prog="seu_xkbot", add_help=True)
    p.add_argument("--batch-id", dest="batch_id", default=os.getenv("BATCH_ID", ""), help="选课批次 batchId（必填）")
    p.add_argument("--end-hours", dest="end_hours", type=float, default=float(os.getenv("END_HOURS", "72")), help="运行时长（小时），默认 72")
    p.add_argument("--mode", choices=["auto", "api", "browser"], default=os.getenv("MODE", "auto"), help="运行模式")
    p.add_argument("--min-interval", type=float, default=float(os.getenv("MIN_INTERVAL", "1.2")), help="每次尝试最小间隔（秒）")
    p.add_argument("--max-interval", type=float, default=float(os.getenv("MAX_INTERVAL", "2.0")), help="每次尝试最大间隔（秒）")
    p.add_argument("--headless", action="store_true", default=_bool_env("HEADLESS", False), help="是否无头浏览器（有验证码时不建议）")
    p.add_argument("--slow-mo", type=int, default=int(os.getenv("SLOW_MO_MS", "0")), help="Playwright slow_mo（毫秒）")
    p.add_argument("--stop-file", default=os.getenv("STOP_FILE", "STOP"), help="创建该文件即可停止脚本")
    p.add_argument("--api-profile", default=os.getenv("API_PROFILE", "api_profile.json"), help="API profile JSON 文件路径")
    p.add_argument("--reload-every", type=int, default=int(os.getenv("RELOAD_EVERY", "20")), help="每 N 次循环 reload 页面刷新数据")
    args = p.parse_args(argv)

    seu_id = os.getenv("SEU_ID", "").strip()
    seu_password = os.getenv("SEU_PASSWORD", "").strip()

    # Per requirement: credentials must not be hardcoded. If missing, allow interactive input.
    if not seu_id:
        seu_id = input("SEU_ID 未设置，请输入学号/工号：").strip()
    if not seu_password:
        import getpass
        seu_password = getpass.getpass("SEU_PASSWORD 未设置，请输入密码（不会回显）：").strip()

    end_time = now_shanghai() + timedelta(hours=args.end_hours)

    cfg = BotConfig(
        seu_id=seu_id,
        seu_password=seu_password,
        batch_id=args.batch_id,
        end_time=end_time,
        min_interval_sec=args.min_interval,
        max_interval_sec=args.max_interval,
        headless=args.headless,
        slow_mo_ms=args.slow_mo,
        stop_file=args.stop_file,
        api_profile_path=args.api_profile,
        mode=args.mode,
        reload_every_n_loops=args.reload_every,
    )

    if not cfg.batch_id:
        raise SystemExit("错误：batchId 不能为空。请在 .env 设置 BATCH_ID 或使用 --batch-id 传入。")

    # Safety: enforce sane limits
    if cfg.min_interval_sec < 0.5:
        raise SystemExit("错误：min interval 过低（<0.5s）。为合规限速，请设置 >= 0.5 秒。")
    if cfg.max_interval_sec < cfg.min_interval_sec:
        raise SystemExit("错误：max interval 必须 >= min interval。")

    return cfg
