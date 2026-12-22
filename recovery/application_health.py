"""Measure fresh application traffic around a restart."""

from dataclasses import dataclass
from time import monotonic, sleep
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

from benchmark.telemetry import parse_metrics, window


@dataclass(frozen=True)
class ApplicationHealth:
    metrics_url: str
    max_error_ratio: float = 0.05
    max_mean_latency: float = 0.5
    min_requests: int = 5
    interval: float = 5

    def __post_init__(self):
        url = urlsplit(self.metrics_url)
        if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password:
            raise ValueError("Application telemetry must use an HTTP(S) URL without credentials")

    def sample(self, fetch=urlopen, wait=sleep):
        def snapshot():
            with fetch(self.metrics_url, timeout=3) as response:
                return parse_metrics(response.read().decode("utf-8"))

        try:
            before = snapshot()
            started = monotonic()
            wait(self.interval)
            result = window(before, snapshot(), max(0.001, monotonic() - started))
        except (OSError, URLError, ValueError):
            return {"state": "unavailable"}
        if result["state"] != "ready" or result["requests"] < self.min_requests:
            return {"state": "insufficient_traffic", "window": result}
        impaired = (
            result["server_error_ratio"] > self.max_error_ratio
            or result["mean_latency_seconds"] > self.max_mean_latency
        )
        return {"state": "degraded" if impaired else "healthy", "window": result}
