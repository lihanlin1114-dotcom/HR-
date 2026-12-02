from __future__ import annotations

import json
import hashlib
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .security import redact


class ClosingRotatingFileHandler(RotatingFileHandler):
    """Write one record at a time without retaining a Windows file lock."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            super().emit(record)
        finally:
            if self.stream is not None:
                self.stream.close()
                self.stream = None


class RedactingJsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "time": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "message": redact(record.getMessage()),
        }
        for key in (
            "batch_id",
            "candidate_id",
            "job_name",
            "stage",
            "error_code",
            "request_id",
            "model",
            "status",
            "duration_ms",
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "cache_hit",
        ):
            value = getattr(record, key, None)
            if value is not None and value != "":
                payload[key] = redact(value)
        if record.exc_info:
            payload["exception"] = redact(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(project_root: Path) -> logging.Logger:
    resolved_root = str(project_root.resolve())
    suffix = hashlib.sha256(resolved_root.encode("utf-8")).hexdigest()[:12]
    logger = logging.getLogger(f"hr_v2.{suffix}")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    log_dir = project_root / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = ClosingRotatingFileHandler(
        log_dir / "hr_v2.jsonl",
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
        delay=True,
    )
    handler.setFormatter(RedactingJsonFormatter())
    logger.addHandler(handler)
    logger.propagate = False
    return logger
