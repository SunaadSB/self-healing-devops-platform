"""Run the dashboard against an isolated, interactive checkout lab."""

import argparse
import asyncio
import csv
import json
import os
import sys
import time
import webbrowser
from collections import deque
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import httpx
import uvicorn
from fastapi import APIRouter, HTTPException, Request
from starlette.middleware.trustedhost import TrustedHostMiddleware

from benchmark.detectors import RECOVERY_DETECTOR, payment_recovery_signal
from benchmark.local import LocalServices
from benchmark.run import Experiment, replace_report, save, stamp, summarize, train_detectors
from recovery.decision_engine import generate_recommendations
from recovery.recovery_controller import write_audit
from recovery.recovery_metrics import calculate_recovery_metrics

router = APIRouter(prefix="/api/demo")


class Demo:
    def __init__(self, directory):
        self.directory = directory
        self.run_id = uuid4().hex
        self.started = stamp()
        self.phase = "starting"
        self.windows = deque(maxlen=240)
        self.rows = deque(maxlen=720)
        self.attempts = []
        self.history = deque(maxlen=20)
        self.recommendations = []
        self.urls = {}
        self.confirmations = 0
        self.error = None
        self.fault_started = None
        self.last_verified = None

    def status(self):
        current = self.windows[-1] if self.windows else None
        return {
            "phase": self.phase, "windows": len(self.windows), "error": self.error,
            "confirmations": self.confirmations, "last_window": current,
            "verification": self.last_verified,
            "recommendations": self.recommendations[-3:],
        }

    def queue(self, action):
        if action == "fault" and self.phase in {"healthy", "recovered"}:
            self.phase = "injecting"
            self.last_verified = None
        elif action == "repair" and self.phase == "repair_ready":
            self.phase = "repair_queued"
        else:
            raise HTTPException(409, "Wait for the current demo step to finish.")
        return self.status()

    def record(self, entry):
        self.windows.append(entry)
        for service, metrics in entry["services"].items():
            prediction = metrics.get("detectors", {}).get(RECOVERY_DETECTOR, {})
            self.rows.append({
                "timestamp": entry["ended_at"], "service": service,
                "is_anomaly": bool(prediction.get("anomaly")),
                "anomaly_score": prediction.get("score"),
                "request_rate": metrics.get("request_rate"),
                "error_ratio": metrics.get("server_error_ratio"),
                "p95_latency_seconds": metrics.get("p95_latency_seconds"),
            })
        anomalies = self.directory / "anomalies.csv"
        temporary = anomalies.with_suffix(".tmp")
        with temporary.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=self.rows[0].keys())
            writer.writeheader()
            writer.writerows(self.rows)
        replace_report(temporary, anomalies)
        _, self.recommendations, _ = generate_recommendations(anomalies, self.directory / "recommendations.csv")
        self.publish(entry)

    def publish(self, entry):
        stages = [
            {"stage": "Collect live metrics", "status": "success"},
            {"stage": "Score trained detectors", "status": "success" if entry["phase"] != "training" else "running"},
            {"stage": "Generate advisory", "status": "success"},
        ]
        if self.last_verified:
            stages.append({"stage": "Verify recovery", "status": "success" if self.last_verified["verified"] else "failed"})
        latest = {
            "run_id": self.run_id, "status": "failed" if self.phase == "failed" else stages[-1]["status"],
            "mode": "local demonstration", "started_at": self.started,
            "completed_at": entry["ended_at"], "stages": stages,
        }
        self.history.appendleft(latest)
        save(self.directory / "report.json", self.report())

    def report(self):
        windows = list(self.windows)
        return {
            "run_id": self.run_id, "status": self.phase, "records": windows,
            "detectors": summarize(windows), "recovery": self.attempts,
        }

    async def run(self):
        try:
            async with LocalServices(self.directory, request_tracing=True) as lab, httpx.AsyncClient(
                trust_env=False, timeout=3,
            ) as client:
                self.urls = lab.urls
                experiment = Experiment(lab, client, self.directory, seconds=3, concurrency=12)
                await experiment.initialize()
                self.phase = "training"
                detectors, _ = await train_detectors(experiment, self.record, 8)
                self.phase = "healthy"
                while self.phase != "failed":
                    if self.phase == "injecting":
                        self.confirmations = 0
                        self.instance = lab.payment_instance()
                        self.marker = f"stuck:{self.instance}"
                        self.fault_started = time.monotonic()
                        self.fault_started_at = stamp()
                        self.alert_at = None
                        lab.set_fault(self.marker)
                        self.phase = "fault"
                        self.interrupted_order = {
                            "user_id": "benchmark-user", "order_id": "demo-" + uuid4().hex,
                            "amount": 1, "currency": "USD",
                        }
                        self.checkout_url = lab.urls["order-service"] + "/orders"
                        failed = await client.post(self.checkout_url, json=self.interrupted_order)
                        self.interrupted_status = failed.status_code
                    if self.phase == "repair_queued":
                        await self.repair(experiment, detectors)
                        continue
                    phase = self.phase
                    scenario = "outage" if phase in {"fault", "repair_ready"} else "healthy"
                    entry = await experiment.collect(5, phase, scenario, len(self.attempts) + 1,
                        fault=self.marker if phase in {"fault", "repair_ready"} else None,
                        detectors=detectors, preserve_fault=True)
                    if self.phase in {"fault", "repair_ready", "repair_queued"}:
                        self.observe(entry)
                    self.record(entry)
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            self.phase = "failed"
            save(self.directory / "report.json", self.report())

    def observe(self, entry):
        payment = entry["services"]["payment-service"]
        order = entry["services"]["order-service"]
        prediction = payment.get("detectors", {}).get(RECOVERY_DETECTOR)
        corroborated = payment_recovery_signal(payment, order, prediction)
        if prediction and prediction["anomaly"] and self.alert_at is None:
            self.alert_at = time.monotonic() - self.fault_started
        self.confirmations = min(3, self.confirmations + 1) if corroborated else 0
        if self.confirmations == 3 and self.phase == "fault":
            self.phase = "repair_ready"
        elif not corroborated and self.phase in {"repair_ready", "repair_queued"}:
            self.phase = "fault"

    async def repair(self, experiment, detectors):
        self.phase = "repairing"
        lab = experiment.lab
        started = stamp()
        audit = {
            "attempt_id": uuid4().hex, "timestamp": started, "started_at": started,
            "service": "payment-service", "namespace": "local-demo", "mode": "execute",
            "action": "restart_demo_process", "status": "in_progress",
        }
        path = self.directory / "audit.jsonl"
        write_audit(path, audit)
        result = {
            "scenario": "stuck_with_recovery", "repetition": len(self.attempts) + 1,
            "detector": RECOVERY_DETECTOR, "fault_started_at": self.fault_started_at,
            "detection_seconds": self.alert_at, "restart_requested_at": started,
            "restart_attempted": True, "fault_checkout_status": self.interrupted_status,
            "verified": False,
        }
        try:
            restart_started = time.monotonic()
            await lab.restart_payment()
            result.update(restart_seconds=time.monotonic() - restart_started,
                process_replaced=lab.payment_instance() != self.instance,
                fault_marker_preserved=lab.fault_path.read_text(encoding="ascii") == self.marker)
            self.phase = "verifying"
            checks = []
            for _ in range(2):
                entry = await experiment.collect(5, "verifying", "live_checkout", 1,
                    detectors=detectors, preserve_fault=True)
                self.record(entry)
                checks.append(entry)
            cleared = all(
                entry["workload"]["successes"] >= 3 and entry["workload"]["error_ratio"] == 0
                and entry["services"]["payment-service"].get("server_error_ratio") == 0
                for entry in checks
            )
            preserved = cleared and await experiment.check_records()
            retry = cleared and self.interrupted_status == 503 and (
                await experiment.client.post(self.checkout_url, json=self.interrupted_order)
            ).status_code == 201
            result.update(symptom_cleared=cleared, records_preserved=preserved, interrupted_checkout_retried=retry)
            result["verified"] = all((cleared, preserved, retry, result["process_replaced"], result["fault_marker_preserved"]))
        except (OSError, RuntimeError, httpx.HTTPError) as exc:
            result["error"] = str(exc)
        if result["verified"]:
            result["seconds_to_verified_recovery"] = time.monotonic() - self.fault_started
        self.phase = "recovered" if result["verified"] else "failed"
        self.error = None if result["verified"] else result.get("error", "Recovery checks did not pass.")
        self.last_verified = result
        self.attempts.append(result)
        write_audit(path, {
            **audit, "timestamp": stamp(), "status": "recovered" if result["verified"] else "verification_failed",
            "reason": "checkout_and_records_verified" if result["verified"] else self.error,
            "verification": result,
        })
        self.publish(self.windows[-1])

    def metric_history(self, service, minutes):
        series = {name: {"ok": True, "points": [], "available": False}
                  for name in ("request_rate", "error_rate", "p95_latency")}
        cutoff = time.time() - minutes * 60
        for window in list(self.windows):
            timestamp = datetime.fromisoformat(window["ended_at"]).timestamp()
            if timestamp < cutoff:
                continue
            if service == "all":
                sample = window["workload"]
                values = (sample["achieved_requests_per_second"], sample["error_ratio"],
                          sample["p95_ms"] / 1000 if sample["p95_ms"] is not None else None)
            else:
                sample = window["services"][service]
                values = (sample.get("request_rate"), sample.get("server_error_ratio"), sample.get("p95_latency_seconds"))
            for (key, data), value in zip(series.items(), values):
                if value is not None:
                    data["points"].append({"time": timestamp, "value": value * 100 if key == "error_rate" else value})
                    data["available"] = True
        return {"ok": True, "service": service, "source": "direct live scrapes", "series": series}

    def overview(self):
        latest = self.windows[-1] if self.windows else None
        services = []
        targets = []
        for name, url in self.urls.items():
            metrics = latest["services"][name] if latest else {}
            available = metrics.get("state") in {"ready", "idle", "counter_reset"}
            degraded = available and metrics.get("server_error_ratio", 0) >= 0.5
            services.append({"name": name, "base_url": url,
                "status": "degraded" if degraded else "healthy" if available else "unknown",
                "checks": {"checkout telemetry": {"ok": available and not degraded,
                    "status": "Request errors" if degraded else metrics.get("state", "waiting")}}})
            targets.append({"job": name, "health": "up" if available else "unknown", "scrape_url": url + "/metrics"})
        return {
            "generated_at": stamp(), "services": services, "prometheus": {
                "ok": bool(latest), "url": "Direct scrapes of service Prometheus endpoints",
                "targets": targets, "error": None,
            },
            "recommendations": self.recommendations[-12:],
            "recovery": calculate_recovery_metrics(self.directory / "audit.jsonl"),
        }


@router.get("")
async def status(request: Request):
    return request.app.state.demo.status()


@router.post("/{action}")
async def action(request: Request, action: str):
    expected = f"{request.url.scheme}://{request.url.netloc}"
    if request.headers.get("origin") != expected:
        raise HTTPException(403, "Open the loopback dashboard to operate the demo.")
    if action not in {"fault", "repair"}:
        raise HTTPException(404)
    return request.app.state.demo.queue(action)


def create_app(directory):
    from dashboard import dashboard_app as dashboard

    dashboard.AUDIT_PATH = directory / "audit.jsonl"
    dashboard.ANOMALY_REPORT_PATH = directory / "anomalies.csv"
    dashboard.RECOMMENDATIONS_PATH = directory / "recommendations.csv"
    app = dashboard.app
    app.state.demo = Demo(directory)
    app.include_router(router)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @asynccontextmanager
    async def lifespan(_app):
        task = asyncio.create_task(app.state.demo.run())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app.router.lifespan_context = lifespan
    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8088)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    directory = root / "runs" / ("showcase-" + datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid4().hex[:6])
    directory.mkdir(parents=True)
    os.environ.setdefault("LOKY_MAX_CPU_COUNT", "2")
    app = create_app(directory)
    url = f"http://127.0.0.1:{args.port}/"
    print(f"Dashboard: {url}\nDemo evidence: {directory}", flush=True)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=args.port))

    async def serve():
        task = asyncio.create_task(server.serve())
        while not server.started and not task.done():
            await asyncio.sleep(0.1)
        if server.started and not args.no_browser:
            await asyncio.to_thread(webbrowser.open, url)
        await task

    loop = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(serve(), loop_factory=loop)


if __name__ == "__main__":
    main()
