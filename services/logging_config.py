import json
import logging
import os
from datetime import datetime, timezone


SENSITIVE_KEYS = {
    "password",
    "token",
    "csrf_token",
    "secret",
    "secret_key",
    "api_key",
    "authorization",
}


class StructuredJsonFormatter(logging.Formatter):
    """Emit structured JSON logs while redacting sensitive fields."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        extra_data = getattr(record, "extra_data", None)
        if isinstance(extra_data, dict):
            sanitized = {}
            for k, v in extra_data.items():
                if any(s in k.lower() for s in SENSITIVE_KEYS):
                    sanitized[k] = "[REDACTED]"
                else:
                    sanitized[k] = v
            payload["context"] = sanitized

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, default=str)


def configure_logging(app):
    """Attach structured logging handler to the Flask app."""
    level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)

    handler = logging.StreamHandler()
    handler.setLevel(level)
    handler.setFormatter(StructuredJsonFormatter())

    app.logger.handlers.clear()
    app.logger.addHandler(handler)
    app.logger.setLevel(level)
    app.logger.propagate = False
