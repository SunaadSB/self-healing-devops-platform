"""Collect live window metrics from the services' Prometheus endpoints."""

import asyncio
from dataclasses import asdict, dataclass

import httpx
from prometheus_client.parser import text_string_to_metric_families


@dataclass
class Counters:
    requests: float = 0
    client_errors: float = 0
    server_errors: float = 0
    duration: float = 0
    downstream_requests: float = 0
    orders_confirmed: float = 0
    orders_failed: float = 0


def parse_metrics(text):
    counters = Counters()
    for family in text_string_to_metric_families(text):
        for sample in family.samples:
            if sample.labels.get("route") in {"/metrics", "/health/live", "/health/ready"}:
                continue
            if sample.name == "http_requests_total":
                counters.requests += sample.value
                status = sample.labels.get("status", "")
                if status.startswith("4"):
                    counters.client_errors += sample.value
                if status.startswith("5"):
                    counters.server_errors += sample.value
            if sample.name == "http_request_duration_seconds_sum":
                counters.duration += sample.value
            if sample.name == "downstream_requests_total":
                counters.downstream_requests += sample.value
            if sample.name == "order_outcomes_total":
                if sample.labels.get("outcome") == "confirmed":
                    counters.orders_confirmed += sample.value
                if sample.labels.get("outcome") == "failed":
                    counters.orders_failed += sample.value
    return counters


async def scrape(client, services):
    async def sample(name, url):
        try:
            response = await client.get(f"{url}/metrics", timeout=1)
            response.raise_for_status()
            return name, parse_metrics(response.text)
        except (httpx.HTTPError, ValueError):
            return name, None

    return dict(await asyncio.gather(*(sample(name, url) for name, url in services.items())))


def window(before, after, seconds):
    if before is None or after is None:
        return {"state": "unavailable"}
    changes = {
        name: value - getattr(before, name)
        for name, value in asdict(after).items()
    }
    if min(changes.values()) < 0:
        return {"state": "counter_reset"}
    requests = changes["requests"]
    if not requests:
        return {"state": "idle", "request_rate": 0}
    orders = changes["orders_confirmed"] + changes["orders_failed"]
    return {
        "state": "ready",
        "requests": requests,
        "request_rate": requests / seconds,
        "client_error_ratio": changes["client_errors"] / requests,
        "server_error_ratio": changes["server_errors"] / requests,
        "mean_latency_seconds": changes["duration"] / requests,
        "downstream_requests": changes["downstream_requests"],
        "order_completion_ratio": changes["orders_confirmed"] / orders if orders else None,
    }
