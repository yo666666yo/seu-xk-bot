from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .redaction import redact_text


class _RedactionFilter(logging.Filter):
    """Redact sensitive info from logs."""

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        try:
            msg = record.getMessage()
            msg = redact_text(msg)
            record.msg = msg
            record.args = ()
        except Exception:
            pass
        return True


def setup_logging(log_dir: str = "logs", log_level: str = "INFO") -> logging.Logger:
    """Configure console + rotating file logs with redaction."""
    logger = logging.getLogger("seu_xkbot")
    logger.setLevel(getattr(logging, log_level.upper(), logging.INFO))
    logger.propagate = False

    if logger.handlers:
        return logger

    Path(log_dir).mkdir(parents=True, exist_ok=True)

    fmt = logging.Formatter(
        fmt="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    ch = logging.StreamHandler()
    ch.setLevel(logger.level)
    ch.setFormatter(fmt)
    ch.addFilter(_RedactionFilter())
    logger.addHandler(ch)

    fh = RotatingFileHandler(
        filename=os.path.join(log_dir, "seu_xkbot.log"),
        maxBytes=2_000_000,
        backupCount=5,
        encoding="utf-8",
    )
    fh.setLevel(logger.level)
    fh.setFormatter(fmt)
    fh.addFilter(_RedactionFilter())
    logger.addHandler(fh)

    return logger
