"""Redact private authentication without removing ordinary pagination cursors."""

import copy
import json
import logging
import re
import sys

FIELDS = {"authorization", "apikey", "accesstoken", "refreshtoken", "clientsecret", "password"}


class Redactor:
    def __init__(self, key: str):
        self.key = key

    def text(self, value: str) -> str:
        if self.key:
            value = value.replace(self.key, "[REDACTED]")
        value = re.sub(r"lin_api_[A-Za-z0-9]+", "[REDACTED]", value)
        return re.sub(
            r"""(?i)(["']?(?:authorization|api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|password)["']?\s*[:=]\s*)(["'])(.*?)\2""",
            lambda match: match[1] + match[2] + "[REDACTED]" + match[2],
            value,
        )

    def data(self, value):
        if isinstance(value, dict):
            return {
                self.text(str(key)): "[REDACTED]"
                if re.sub(r"[_-]", "", str(key)).lower() in FIELDS
                else self.data(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [self.data(item) for item in value]
        if isinstance(value, str):
            return self.text(value)
        return value

    def encode(self, value) -> bytes:
        return json.dumps(self.data(value), ensure_ascii=False, separators=(",", ":")).encode()


def configure_logging(redactor: Redactor):
    class SafeFormatter(logging.Formatter):
        def format(self, record):
            record = copy.copy(record)
            record.msg = redactor.text(record.getMessage())
            record.args = ()
            return redactor.text(super().format(record))

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(SafeFormatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logging.getLogger().handlers[:] = [handler]
    logging.getLogger().setLevel(logging.INFO)
    for name in ("httpx", "httpcore", "mcp", "uvicorn"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
        logger.setLevel(logging.WARNING)
