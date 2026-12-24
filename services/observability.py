from collections import defaultdict
from datetime import datetime, timezone
import json
import threading
import urllib.error
import urllib.request


class MetricsCollector:
    """Thread-safe in-process operational metrics collector (zero PII/financial logging)."""

    def __init__(self):
        self._lock = threading.Lock()
        self.started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.total_requests = 0
        self.error_5xx_count = 0
        self.status_counts = defaultdict(int)
        self.latency_ms_sum = 0.0
        self.max_latency_ms = 0.0

    def record(self, status_code: int, duration_ms: float):
        with self._lock:
            self.total_requests += 1
            self.status_counts[str(status_code)] += 1
            self.latency_ms_sum += max(0.0, float(duration_ms))
            if duration_ms > self.max_latency_ms:
                self.max_latency_ms = float(duration_ms)
            if status_code >= 500:
                self.error_5xx_count += 1

    def snapshot(self) -> dict:
        with self._lock:
            avg_ms = (
                round(self.latency_ms_sum / self.total_requests, 2)
                if self.total_requests > 0
                else 0.0
            )
            return {
                "started_at": self.started_at,
                "total_requests": self.total_requests,
                "error_5xx_count": self.error_5xx_count,
                "avg_latency_ms": avg_ms,
                "max_latency_ms": round(self.max_latency_ms, 2),
                "status_counts": dict(self.status_counts),
            }


def report_error_event(app, event_name: str, status_code: int, path: str, exc: Exception | None = None):
    """Emit structured redacted error alert and optionally POST webhook when configured."""
    payload = {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "environment": app.config.get("ENV_NAME", "development"),
        "event": event_name,
        "status_code": status_code,
        "path": path,
        "error_type": type(exc).__name__ if exc else None,
    }
    app.logger.error("Operational error event", extra={"extra_data": payload})

    webhook_url = (app.config.get("ERROR_MONITOR_WEBHOOK_URL") or "").strip()
    if not webhook_url:
        return False

    try:
        req = urllib.request.Request(
            webhook_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3):
            return True
    except (urllib.error.URLError, TimeoutError, ValueError):
        return False
