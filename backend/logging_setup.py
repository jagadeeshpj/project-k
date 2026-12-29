"""Central rotating file logging for NEXUS PRO."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_FILENAME = "nexus.log"
MAX_BYTES = 10 * 1024 * 1024
BACKUP_COUNT = 7
TARGET_LOGGERS = ("nexus", "backend", "uvicorn", "uvicorn.error")
_HANDLER_TAG = "_nexus_rotating_file"
_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def configure_logging(log_dir: Path | str = "data/app-logs") -> Path:
    """Attach an idempotent UTF-8 RotatingFileHandler (nexus.log) to core loggers.

    Explicitly targets `nexus`, `backend`, `uvicorn`, and `uvicorn.error` because
    uvicorn sets `propagate=False` on its loggers. Intentionally skips `uvicorn.access`
    because HTTP access timing is already recorded in `perf-YYYYMMDD.jsonl`.
    """
    target_dir = Path(log_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    log_path = (target_dir / LOG_FILENAME).resolve()

    shared_handler: RotatingFileHandler | None = None
    for logger_name in TARGET_LOGGERS:
        for existing in logging.getLogger(logger_name).handlers:
            if (
                getattr(existing, _HANDLER_TAG, False)
                and isinstance(existing, RotatingFileHandler)
                and Path(existing.baseFilename).resolve() == log_path
            ):
                shared_handler = existing
                break
        if shared_handler is not None:
            break

    if shared_handler is None:
        shared_handler = RotatingFileHandler(
            log_path,
            maxBytes=MAX_BYTES,
            backupCount=BACKUP_COUNT,
            encoding="utf-8",
        )
        shared_handler.setLevel(logging.INFO)
        shared_handler.setFormatter(logging.Formatter(_FORMAT))
        setattr(shared_handler, _HANDLER_TAG, True)

    stale_handlers: list[RotatingFileHandler] = []
    for logger_name in TARGET_LOGGERS:
        logger = logging.getLogger(logger_name)
        if logger.level == logging.NOTSET or logger.level > logging.INFO:
            logger.setLevel(logging.INFO)
        for existing in list(logger.handlers):
            if getattr(existing, _HANDLER_TAG, False) and existing is not shared_handler:
                logger.removeHandler(existing)
                if isinstance(existing, RotatingFileHandler) and existing not in stale_handlers:
                    stale_handlers.append(existing)
        if shared_handler not in logger.handlers:
            logger.addHandler(shared_handler)

    # Prevent duplicate lines in nexus.log when uvicorn.error has not yet set propagate=False
    # (otherwise records hit both uvicorn.error and parent uvicorn).
    logging.getLogger("uvicorn.error").propagate = False

    for old in stale_handlers:
        old.close()

    return log_path
