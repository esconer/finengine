"""
Logging configuration for Daisy Risk Engine
"""

import logging
import re
import sys
import threading
from typing import Any, Optional

from app.config import settings

_LOGGER_LOCK = threading.Lock()
_HANDLER_TAG = "_daisy_console_handler"
_FILTER_TAG = "_daisy_secret_filter"

_SECRET_KV_RE = re.compile(
    r"(?i)(\b(?:access[_-]?token|api[_-]?key|apikey|auth[_-]?token|bearer[_-]?token|client[_-]?secret|password)\s*[=:]\s*)([^\s&'\",;]+)"
)
_BEARER_RE = re.compile(r"(?i)(\bBearer\s+)([^\s'\",;]+)")


def redact_secrets(value: Any) -> str:
    """Mask access tokens, API keys, and bearer credentials in log strings."""
    text = str(value) if value is not None else ""
    if not text:
        return text
    text = _SECRET_KV_RE.sub(r"\1<REDACTED>", text)
    text = _BEARER_RE.sub(r"\1<REDACTED>", text)
    return text


class SecretRedactingFilter(logging.Filter):
    """Logging filter that redacts tokens and API keys from messages and args."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(
                redact_secrets(arg) if isinstance(arg, (str, BaseException)) else arg
                for arg in record.args
            )
        elif isinstance(record.args, dict):
            record.args = {
                k: (redact_secrets(v) if isinstance(v, (str, BaseException)) else v)
                for k, v in record.args.items()
            }
        return True


def setup_logger(name: str, level: Optional[str] = None) -> logging.Logger:
    """
    Setup logger with proper formatting

    Args:
        name: Logger name
        level: Log level (DEBUG, INFO, WARNING, ERROR, CRITICAL);
               defaults to settings.log_level (LOG_LEVEL env / .env)

    Returns:
        Configured logger instance
    """
    # Explicit parameter wins; otherwise the configured LOG_LEVEL (audit B17).
    log_level = (level or settings.log_level or "INFO").upper()
    try:
        numeric_level = getattr(logging, log_level)
        if not isinstance(numeric_level, int):
            raise AttributeError(log_level)
    except AttributeError:
        # typo'd LOG_LEVEL must not crash logger setup (falls back to INFO)
        numeric_level = logging.INFO

    with _LOGGER_LOCK:
        logger = logging.getLogger(name)
        logger.setLevel(numeric_level)

        if not any(getattr(f, _FILTER_TAG, False) for f in logger.filters):
            secret_filter = SecretRedactingFilter()
            setattr(secret_filter, _FILTER_TAG, True)
            logger.addFilter(secret_filter)

        # Update existing managed handler level instead of duplicating or leaving it stale
        for existing in logger.handlers:
            if getattr(existing, _HANDLER_TAG, False):
                existing.setLevel(numeric_level)
                return logger

        handler = logging.StreamHandler(sys.stdout)
        handler.setLevel(numeric_level)
        setattr(handler, _HANDLER_TAG, True)

        formatter = logging.Formatter(
            "%(asctime)s - %(name)s - %(levelname)s - %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        handler.setFormatter(formatter)
        logger.addHandler(handler)

    return logger