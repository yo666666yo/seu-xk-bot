from __future__ import annotations

import sys

from .config import parse_args_and_env
from .har_tools import build_api_profile_from_har, print_candidates
from .logger import setup_logging
from .runner import run_bot


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    # Simple command dispatch:
    # - default: run bot
    # - inspect-har: list requests, optionally build api_profile.json
    if argv[:1] == ["inspect-har"]:
        if len(argv) < 2:
            print("用法：python -m seu_xkbot inspect-har <path.har> [--build --submit-index N --out api_profile.json --batch-id XXX]")
            return 1

        har_path = argv[1]
        build = "--build" in argv
        submit_index = None
        out_path = "api_profile.json"
        batch_id = ""

        def _get_arg(flag: str) -> str | None:
            if flag not in argv:
                return None
            i = argv.index(flag)
            if i + 1 >= len(argv):
                return None
            return argv[i + 1]

        si = _get_arg("--submit-index")
        if si is not None:
            submit_index = int(si)
        o = _get_arg("--out")
        if o:
            out_path = o
        b = _get_arg("--batch-id")
        if b:
            batch_id = b

        logger = setup_logging(log_dir="logs", log_level="INFO")
        print_candidates(har_path, logger=logger)

        if build:
            if submit_index is None:
                logger.error("需要提供 --submit-index N 才能 build profile。")
                return 2
            out = build_api_profile_from_har(har_path, submit_index, out_path=out_path, batch_id=batch_id)
            logger.info("已生成 API profile：%s（注意：course_key_map 需要你补全）。", out)
        return 0

    # Default: run
    cfg = parse_args_and_env(argv)
    logger = setup_logging(log_dir=cfg.log_dir, log_level="INFO")
    return run_bot(cfg, logger)


if __name__ == "__main__":
    raise SystemExit(main())
