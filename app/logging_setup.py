"""Logging with secret redaction.

Every log record passes through RedactSecrets, which replaces the values of
our secrets (and any password inside a postgres URL) with "[REDACTED]".
This is a safety net: the code also avoids logging secrets in the first place.
"""

import logging
import re

from app.config import settings

_URL_PASSWORD = re.compile(r"(postgres(?:ql)?://[^:/@\s]+:)([^@\s]+)(@)")


class RedactSecrets(logging.Filter):
    def __init__(self):
        super().__init__()
        self.secrets = [value for value in (settings.gemini_api_key, settings.session_secret,
                                            settings.database_url) if value and len(value) >= 8]

    def redact(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, "[REDACTED]")
        return _URL_PASSWORD.sub(r"\1[REDACTED]\3", text)

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        record.msg = self.redact(message)
        record.args = None
        return True


def setup_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(RedactSecrets())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.INFO)
    # httpx logs full request URLs at INFO; Gemini URLs must never reach logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
