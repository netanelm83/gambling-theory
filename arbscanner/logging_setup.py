"""Structured logging: one line per event, ``key=value`` fields, UTC timestamps."""

from __future__ import annotations

import logging
import sys
import time

_STD = set(logging.LogRecord("", 0, "", 0, "", None, None).__dict__) | {"message", "asctime", "taskName"}


class KeyValueFormatter(logging.Formatter):
    converter = time.gmtime

    def format(self, record: logging.LogRecord) -> str:
        ts = self.formatTime(record, "%Y-%m-%dT%H:%M:%SZ")
        extras = {k: v for k, v in record.__dict__.items() if k not in _STD and not k.startswith("_")}
        fields = " ".join(f"{k}={_fmt(v)}" for k, v in extras.items())
        line = f"{ts} {record.levelname:<7} {record.name} | {record.getMessage()}"
        if fields:
            line += f" | {fields}"
        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)
        return line


def _fmt(v: object) -> str:
    s = str(v)
    return f'"{s}"' if " " in s else s


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(KeyValueFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    logging.getLogger("httpx").setLevel(logging.WARNING)
