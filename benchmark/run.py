"""Run and record held-out live workload scenarios on loopback services."""

import argparse
import asyncio
import hashlib
import json
import math
import shutil
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import httpx

from benchmark.detectors import DETECTORS, DetectorSet
from benchmark.local import SERVICES, LocalServices, verify_loopback
from benchmark.syscalls import read_summary
from benchmark.telemetry import scrape, window

SCENARIOS = ("healthy", "slowdown", "intermittent", "outage", "missing_telemetry")
TRAFFIC = (2, 4, 8, 8, 8, 4, 2)
FAULTS = {
    "slowdown": ("delay:0.06", "delay:0.18", "delay:0.45"),
    "intermittent": ("intermittent",) * 3,
    "outage": ("outage",) * 3,
}


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)] if ordered else None


def stamp():
    return datetime.now(timezone.utc).isoformat()


def save(path, payload):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, indent=2, allow_nan=False), encoding="utf-8")
    temporary.replace(path)


class Experiment:
    def __init__(self, lab, client, output, seconds, concurrency):
        self.lab = lab
        self.client = client
        self.output = output
        self.seconds = seconds
        self.concurrency = concurrency
        self.sequence = 0
        self.started = time.monotonic()

    async def initialize(self):
        response = await self.client.post(f"{self.lab.urls['user-service']}/users", json={
            "user_id": "benchmark-user", "name": "Benchmark User",
            "email": "benchmark@example.test",
        })
        response.raise_for_status()
        response = await self.client.post(f"{self.lab.urls['order-service']}/orders", json={
            "user_id": "benchmark-user", "order_id": "baseline-order",
            "amount": 1.0, "currency": "USD",
        })
        response.raise_for_status()
        self.baseline_order = response.json()

    async def check_records(self):
        order = await self.client.get(f"{self.lab.urls['order-service']}/orders/baseline-order")
        payment = await self.client.get(f"{self.lab.urls['payment-service']}/payments/baseline-order")
        if not order.is_success or not payment.is_success:
            return False
        replay = await self.client.post(
            f"{self.lab.urls['payment-service']}/payments",
            headers={"Idempotency-Key": "baseline-order"},
            json={"user_id": "benchmark-user", "order_id": "baseline-order",
                  "payment_id": "baseline-order", "amount": 1.0, "currency": "USD"},
        )
        return (
            order.json() == self.baseline_order
            and payment.json().get("status") == "approved"
            and replay.status_code == 201
            and replay.json() == payment.json()
        )

    async def request(self, sequence):
        started = time.monotonic()
        if sequence % 10 == 0:
            url = f"{self.lab.urls['user-service']}/users/benchmark-user"
            method, data = "GET", None
        else:
            url = f"{self.lab.urls['order-service']}/orders"
            method = "POST"
            data = {"user_id": "benchmark-user", "order_id": f"bench-{sequence}",
                    "amount": 1.0, "currency": "USD"}
        try:
            response = await self.client.request(method, url, json=data)
            status = str(response.status_code)
        except httpx.TimeoutException:
            status = "timeout"
        except httpx.RequestError:
            status = "transport_error"
        return status, round((time.monotonic() - started) * 1000, 3)

    async def workload(self, rate):
        pending = set()
        completed = []
        count = max(1, round(rate * self.seconds)) if rate else 0
        dropped = 0
        started = time.monotonic()
        for index in range(count):
            deadline = started + index / rate
            await asyncio.sleep(max(0, deadline - time.monotonic()))
            done = {task for task in pending if task.done()}
            completed.extend(task.result() for task in done)
            pending.difference_update(done)
            if len(pending) >= self.concurrency:
                dropped += 1
                continue
            self.sequence += 1
            pending.add(asyncio.create_task(self.request(self.sequence)))
        await asyncio.sleep(max(0, started + self.seconds - time.monotonic()))
        completed.extend(await asyncio.gather(*pending))
        elapsed = time.monotonic() - started
        statuses = Counter(status for status, _ in completed)
        latencies = [latency for _, latency in completed]
        successes = sum(count for status, count in statuses.items() if status.startswith("2"))
        return {
            "target_requests_per_second": rate,
            "achieved_requests_per_second": len(completed) / elapsed,
            "successful_requests_per_second": successes / elapsed,
            "elapsed_seconds": elapsed,
            "requests": len(completed),
            "successes": successes,
            "generator_dropped": dropped,
            "status_counts": dict(statuses),
            "error_ratio": (len(completed) - successes) / len(completed) if completed else None,
            "p50_ms": percentile(latencies, 0.50),
            "p95_ms": percentile(latencies, 0.95),
            "p99_ms": percentile(latencies, 0.99),
        }

    async def collect(self, rate, phase, name, index, fault=None, hidden=False, detectors=None):
        self.lab.set_fault(fault)
        started_at = stamp()
        started = time.monotonic()
        urls = dict(self.lab.urls)
        if hidden:
            urls.pop("payment-service")
        before = await scrape(self.client, urls)
        before_resources = self.lab.resources()
        workload = await self.workload(rate)
        after_resources = self.lab.resources()
        after = await scrape(self.client, urls)
        ended = time.monotonic()
        services = {
            service: window(before.get(service), after.get(service), ended - started)
            for service in self.lab.urls
        }
        for service, metrics in services.items():
            if service in before_resources and service in after_resources:
                start_cpu, _ = before_resources[service]
                finish_cpu, rss = after_resources[service]
                metrics.update(cpu_seconds=max(0, finish_cpu - start_cpu), rss_bytes=rss)
            if detectors and metrics["state"] == "ready":
                metrics["detectors"] = detectors[service].score(metrics)
        return {
            "scenario": name, "phase": phase, "repetition": index,
            "fault": fault or ("missing_telemetry" if hidden else None),
            "started_at": started_at, "ended_at": stamp(),
            "started_seconds": started - self.started, "ended_seconds": ended - self.started,
            "workload": workload, "services": services,
        }


def summarize(records):
    scores = {}
    tests = [record for record in records if record["scenario"] in SCENARIOS]
    for detector in DETECTORS:
        incidents = {}
        false_windows = 0
        healthy_windows = 0
        scoring_times = []
        for record in tests:
            metrics = record["services"]["payment-service"]
            result = metrics.get("detectors", {}).get(detector)
            if result and "scoring_microseconds" in result:
                scoring_times.append(result["scoring_microseconds"])
            if record["scenario"] == "healthy" and result:
                healthy_windows += 1
                false_windows += int(result["anomaly"])
            if record["fault"] and record["fault"] != "missing_telemetry":
                key = (record["scenario"], record["repetition"])
                incident = incidents.setdefault(key, {
                    "scenario": record["scenario"], "repetition": record["repetition"],
                    "began_seconds": record["started_seconds"], "delay_seconds": None,
                })
                if result and result["anomaly"] and incident["delay_seconds"] is None:
                    incident["delay_seconds"] = record["ended_seconds"] - incident["began_seconds"]
        scores[detector] = {
            "healthy_windows_scored": healthy_windows,
            "healthy_windows_flagged": false_windows,
            "incidents_detected": sum(incident["delay_seconds"] is not None for incident in incidents.values()),
            "incidents_tested": len(incidents),
            "scoring_p50_microseconds": percentile(scoring_times, 0.5),
            "incidents": list(incidents.values()),
        }
    return scores


def capacity_summary(records, max_p95_ms, max_error_ratio):
    stages = []
    for record in records:
        workload = record["workload"]
        target = workload["target_requests_per_second"]
        if not target:
            continue
        stage = {
            "target_requests_per_second": target,
            "qualifies": (
                workload["p95_ms"] is not None
                and workload["p95_ms"] <= max_p95_ms
                and workload["error_ratio"] <= max_error_ratio
                and workload["achieved_requests_per_second"] >= 0.95 * target
                and not workload["generator_dropped"]
            ),
        }
        stages.append(stage)
    return {
        "p95_budget_ms": max_p95_ms,
        "error_ratio_budget": max_error_ratio,
        "minimum_achieved_fraction": 0.95,
        "highest_qualified_target_rps": max(
            (stage["target_requests_per_second"] for stage in stages if stage["qualifies"]),
            default=None,
        ),
        "stages": stages,
    }


async def recovery_trial(experiment, record, report, enabled):
    name = "stuck_with_recovery" if enabled else "stuck_without_recovery"
    record(await experiment.collect(5, "healthy", name, 1))
    first = await experiment.collect(5, "incident", name, 1, "stuck")
    record(first)
    second = await experiment.collect(5, "confirm", name, 1)
    record(second)
    evidence = [entry["services"]["payment-service"] for entry in (first, second)]
    persistent = all(
        metric.get("requests", 0) >= 3 and metric["server_error_ratio"] >= 0.5
        for metric in evidence
    )
    action_requested = stamp() if persistent and enabled else None
    if action_requested:
        await experiment.lab.restart_payment()
    checks = []
    for _ in range(2):
        outcome = await experiment.collect(5, "verify", name, 1)
        record(outcome)
        checks.append(outcome)
    symptom_cleared = all(
        check["services"]["payment-service"].get("server_error_ratio") == 0
        and check["workload"]["successes"] >= 3
        and check["workload"]["error_ratio"] == 0
        for check in checks
    )
    records_preserved = await experiment.check_records() if symptom_cleared else None
    report.setdefault("recovery", []).append({
        "scenario": name, "fault_started_at": first["started_at"],
        "two_consecutive_fault_windows": persistent, "restart_requested_at": action_requested,
        "symptom_cleared": symptom_cleared, "records_preserved": records_preserved,
        "verified": symptom_cleared and records_preserved is True,
        "seconds_to_verified_recovery": (
            checks[-1]["ended_seconds"] - first["started_seconds"]
            if symptom_cleared and records_preserved else None
        ),
    })
    if not enabled:
        await experiment.lab.restart_payment()


async def run(args):
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    records = []
    report = {
        "run_id": uuid4().hex, "started_at": stamp(),
        "window_seconds": args.seconds, "training_windows": args.training_windows,
        "repetitions": args.repetitions, "records": records, "status": "running",
    }
    report_path = output / "report.json"
    save(report_path, report)

    def record(result):
        records.append(result)
        report["detectors"] = summarize(records)
        save(report_path, report)

    try:
        async with LocalServices(output, trace=args.strace, request_tracing=args.request_traces) as lab, httpx.AsyncClient(
            trust_env=False, timeout=3, limits=httpx.Limits(
                max_connections=args.concurrency + len(lab.urls),
                max_keepalive_connections=args.concurrency + len(lab.urls),
            )
        ) as client:
            experiment = Experiment(lab, client, output, args.seconds, args.concurrency)
            await experiment.initialize()
            if args.recovery:
                await recovery_trial(experiment, record, report, False)
                await recovery_trial(experiment, record, report, True)
            elif args.capacity:
                for index, rate in enumerate(args.capacity):
                    record(await experiment.collect(rate, "sustained", "capacity", index + 1))
                report["capacity"] = capacity_summary(records, args.p95_budget_ms, args.error_budget)
            else:
                for index in range(args.training_windows):
                    rate = (2, 4, 8, 4)[index % 4]
                    record(await experiment.collect(rate, "training", "baseline", 0))
                detectors = {
                    service: DetectorSet([
                        item["services"][service] for item in records
                        if item["services"][service]["state"] == "ready"
                    ])
                    for service in lab.urls
                }
                training = json.dumps(records, sort_keys=True, allow_nan=False).encode()
                report["training_data_sha256"] = hashlib.sha256(training).hexdigest()
                for repetition in range(1, args.repetitions + 1):
                    for scenario in args.scenarios:
                        for index, rate in enumerate(TRAFFIC):
                            phase = ("baseline", "ramp", "burst", "burst", "burst", "cooldown", "baseline")[index]
                            in_fault = 2 <= index <= 4
                            fault = FAULTS[scenario][index - 2] if in_fault and scenario in FAULTS else None
                            hidden = in_fault and scenario == "missing_telemetry"
                            record(await experiment.collect(
                                rate, phase, scenario, repetition, fault, hidden, detectors
                            ))
        if args.strace:
            report["system_calls"] = {}
            for service in SERVICES:
                summary = read_summary(output / f"{service}.syscalls.txt")
                completed = sum(item["workload"]["successes"] for item in records)
                if summary:
                    summary["calls_per_successful_workload_request"] = (
                        summary["total"] / completed if completed else None
                    )
                report["system_calls"][service] = summary
        report["status"] = "completed"
    except BaseException:
        report["status"] = "interrupted"
        raise
    finally:
        report["ended_at"] = stamp()
        save(report_path, report)
    print(f"Results: {report_path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New directory for this run")
    parser.add_argument("--seconds", type=float, default=5, help="Workload seconds per window")
    parser.add_argument("--scenarios", nargs="+", choices=SCENARIOS, default=SCENARIOS)
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--training-windows", type=int, default=16)
    parser.add_argument("--concurrency", type=int, default=16)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--capacity", type=int, nargs="+", metavar="RPS")
    mode.add_argument("--recovery", action="store_true", help="Compare a stuck process with and without a local restart")
    parser.add_argument("--strace", action="store_true", help="Profile one Linux capacity rate separately")
    parser.add_argument("--request-traces", action="store_true", help="Record correlated application request timings")
    parser.add_argument("--p95-budget-ms", type=float, default=200)
    parser.add_argument("--error-budget", type=float, default=0.01)
    args = parser.parse_args()
    if not (1 <= args.seconds <= 300 and 1 <= args.repetitions <= 30):
        parser.error("seconds must be 1–300 and repetitions 1–30")
    if not (8 <= args.training_windows <= 120 and 1 <= args.concurrency <= 64):
        parser.error("training-windows must be 8–120 and concurrency 1–64")
    if args.capacity and (any(not 0 <= rate <= 200 for rate in args.capacity)
                          or args.capacity != sorted(set(args.capacity))):
        parser.error("capacity requires distinct ascending rates between 0 and 200")
    if args.strace and (not sys.platform.startswith("linux") or not shutil.which("strace")
                        or len(args.capacity or []) != 1):
        parser.error("strace requires Linux, the strace executable, and exactly one capacity rate")
    if len(set(args.scenarios)) != len(args.scenarios):
        parser.error("choose each scenario at most once")
    if not (math.isfinite(args.p95_budget_ms) and args.p95_budget_ms > 0 and 0 <= args.error_budget <= 1):
        parser.error("capacity budgets require positive finite latency and an error ratio between 0 and 1")
    try:
        verify_loopback()
    except OSError as exc:
        parser.exit(1, f"The live benchmark requires local TCP connections: {exc}\n")
    # The benchmark uses sockets and synchronous process startup on Windows.
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(run(args), loop_factory=loop_factory)


if __name__ == "__main__":
    main()
