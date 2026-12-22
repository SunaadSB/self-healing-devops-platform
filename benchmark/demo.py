"""Run the dashboard against an isolated, interactive checkout lab."""

import argparse
import asyncio
import csv
import json
import os
import socket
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

from benchmark.detectors import RECOVERY_DETECTOR, payment_recovery_blocker
from benchmark.incidents import FAULT_REASONS, explain_recovery, read_incident_log
from benchmark.local import LocalServices
from benchmark.run import Experiment, replace_report, save, stamp, summarize, train_detectors
from recovery.decision_engine import generate_recommendations
from recovery.recovery_controller import write_audit
from recovery.recovery_metrics import calculate_recovery_metrics

router = APIRouter(prefix="/api/demo")
CONTROL_WINDOWS = {"spike": (20, False, "healthy"), "telemetry": (5, True, "missing_telemetry")}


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
        self.control = None
        self.controls = []
        self.milestones = []
        self.persistent_fault = False
        self.incident_id = None

    def status(self):
        current = self.windows[-1] if self.windows else None
        return {
            "phase": self.phase, "windows": len(self.windows), "error": self.error,
            "confirmations": self.confirmations, "last_window": current,
            "verification": self.last_verified,
            "control": self.control,
            "milestones": self.milestones,
            "persistent_fault": self.persistent_fault,
            "recommendations": self.recommendations[-3:],
        }

    def queue(self, action):
        if action in {"fault", "persistent"} and self.phase in {"healthy", "recovered"}:
            self.phase = "injecting"
            self.persistent_fault = action == "persistent"
            self.incident_id = uuid4().hex
            self.last_verified = None
            self.control = None
            self.milestones = []
        elif action in CONTROL_WINDOWS and self.phase in {"healthy", "recovered"}:
            self.control = {"scenario": action, "status": "sampling"}
            self.phase = "control_queued"
        elif action == "repair" and self.phase == "repair_ready":
            self.approved_at = time.monotonic()
            self.mark("Restart approved", self.approved_at, "The operator authorized one Payment restart.")
            self.phase = "repair_queued"
        elif action == "clear" and self.phase == "repair_failed":
            self.phase = "clearing_fault"
        else:
            raise HTTPException(409, "Wait for the current demo step to finish.")
        return self.status()

    def mark(self, event, moment, detail=None, **fields):
        self.milestones.append({"event": event, "elapsed_seconds": moment - self.fault_started})
        self.log_incident(event, detail, **fields)

    def log_incident(self, event, detail, **fields):
        write_audit(self.directory / "audit.jsonl", {
            "incident_id": self.incident_id, "mode": "observe", "service": "payment-service",
            "namespace": "local-demo", "timestamp": stamp(), "event": event, "detail": detail,
            **fields,
        })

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
        training = entry["phase"] == "training"
        incomplete = any(sample["state"] in {"unavailable", "counter_reset"} for sample in entry["services"].values())
        collection_status = "degraded" if incomplete else "success"
        stages = [
            {"stage": "Collect live metrics", "status": collection_status},
            {"stage": "Score trained detectors", "status": "running" if training else collection_status},
            {"stage": "Generate advisory", "status": "success"},
        ]
        latest = {
            "run_id": self.run_id, "status": "running" if training else collection_status,
            "mode": "local demonstration", "started_at": self.started,
            "completed_at": entry["ended_at"], "stages": stages,
        }
        self.history.appendleft(latest)
        save(self.directory / "report.json", self.report())

    def report(self):
        windows = list(self.windows)
        return {
            "run_id": self.run_id, "status": self.phase, "records": windows,
            "detectors": summarize(windows), "recovery": self.attempts, "controls": self.controls,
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
                        self.marker = "outage" if self.persistent_fault else f"stuck:{self.instance}"
                        self.fault_started = time.monotonic()
                        self.fault_started_at = stamp()
                        self.alert_at = None
                        lab.set_fault(self.marker)
                        scenario = "persistent_outage" if self.persistent_fault else "stuck_with_recovery"
                        reason = FAULT_REASONS[scenario]
                        self.mark("Fault injected", self.fault_started, reason, fault_reason=reason, status="open")
                        self.phase = "fault"
                        self.interrupted_order = {
                            "user_id": "benchmark-user", "order_id": "demo-" + uuid4().hex,
                            "amount": 1, "currency": "USD",
                        }
                        self.checkout_url = lab.urls["order-service"] + "/orders"
                        failed = await client.post(self.checkout_url, json=self.interrupted_order)
                        self.interrupted_status = failed.status_code
                        self.log_incident("Checkout probe", f"The checkout request returned HTTP {self.interrupted_status}.")
                    if self.phase == "repair_queued":
                        await self.repair(experiment, detectors)
                        continue
                    if self.phase == "control_queued":
                        await self.run_control(experiment, detectors)
                        continue
                    if self.phase == "clearing_fault":
                        await self.clear_fault(experiment, detectors)
                        continue
                    phase = self.phase
                    active_fault = phase in {"fault", "repair_ready", "repair_failed"}
                    scenario = "outage" if active_fault else "healthy"
                    entry = await experiment.collect(5, phase, scenario, len(self.attempts) + 1,
                        fault=self.marker if active_fault else None,
                        detectors=detectors, preserve_fault=True)
                    if self.phase in {"fault", "repair_ready", "repair_queued"}:
                        self.observe(entry)
                    self.record(entry)
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            self.phase = "failed"
            self.history.appendleft({
                "run_id": self.run_id, "status": "failed", "mode": "local demonstration",
                "started_at": self.started, "completed_at": stamp(), "error": self.error,
                "stages": [{"stage": "Monitoring loop", "status": "failed"}],
            })
            if self.incident_id is not None:
                with suppress(OSError):
                    self.log_incident("Demo interrupted", self.error, status="interrupted", outcome_reason=self.error)
            save(self.directory / "report.json", self.report())

    def observe(self, entry):
        payment = entry["services"]["payment-service"]
        order = entry["services"]["order-service"]
        prediction = payment.get("detectors", {}).get(RECOVERY_DETECTOR)
        blocker = payment_recovery_blocker(payment, order, prediction)
        corroborated = blocker is None
        if prediction and prediction["anomaly"] and self.alert_at is None:
            now = time.monotonic()
            self.alert_at = now - self.fault_started
            self.mark("Isolation Forest alert", now, "The detector flagged the Payment telemetry window.")
        self.confirmations = min(3, self.confirmations + 1) if corroborated else 0
        if self.confirmations == 3 and self.phase == "fault":
            self.ready_at = time.monotonic()
            self.mark("Repair ready", self.ready_at, "Three consecutive windows confirmed Payment and checkout failures.")
            self.phase = "repair_ready"
        elif not corroborated and self.phase in {"repair_ready", "repair_queued"}:
            self.log_incident("Restart held", f"The recovery policy withdrew clearance because {blocker}.")
            self.phase = "fault"

    async def run_control(self, experiment, detectors):
        self.phase = "control_running"
        action = self.control["scenario"]
        rate, hidden, scenario = CONTROL_WINDOWS[action]
        entry = await experiment.collect(rate, action, scenario, len(self.attempts) + 1,
            hidden=hidden, detectors=detectors, preserve_fault=True)
        payment = entry["services"]["payment-service"]
        prediction = payment.get("detectors", {}).get(RECOVERY_DETECTOR)
        blocker = payment_recovery_blocker(payment, entry["services"]["order-service"], prediction)
        self.control = {
            "scenario": action, "status": "held", "restart_attempted": False,
            "alert": prediction["anomaly"] if prediction else None,
            "reason": blocker or "one observation is insufficient to authorize a repair",
            "checkout_error_ratio": entry["workload"]["error_ratio"],
        }
        self.controls.append(self.control)
        self.phase = "recovered" if self.last_verified and self.last_verified["verified"] else "healthy"
        self.record(entry)

    async def clear_fault(self, experiment, detectors):
        experiment.lab.set_fault(None)
        self.log_incident("Simulated fault cleared", "The operator removed the fault marker. No additional restart was requested.")
        entry = await experiment.collect(5, "manual_reset", "live_checkout", len(self.attempts),
            detectors=detectors, preserve_fault=True)
        if entry["workload"]["error_ratio"] == 0 and entry["workload"]["successes"] >= 3:
            self.phase = "healthy"
            self.error = None
            self.log_incident("Checkout verified after manual clear", "The next checkout window completed with 0% errors.",
                status="manually_cleared")
        else:
            self.phase = "repair_failed"
            self.error = "The demo fault was cleared, but checkout is still failing."
            self.log_incident("Manual clear did not restore checkout", self.error, status="verification_failed")
        self.record(entry)

    async def repair(self, experiment, detectors):
        self.phase = "repairing"
        lab = experiment.lab
        started = stamp()
        audit = {
            "attempt_id": uuid4().hex, "timestamp": started, "started_at": started,
            "incident_id": self.incident_id,
            "service": "payment-service", "namespace": "local-demo", "mode": "execute",
            "action": "restart_demo_process", "status": "in_progress",
        }
        path = self.directory / "audit.jsonl"
        write_audit(path, audit)
        result = {
            "scenario": "persistent_outage" if self.persistent_fault else "stuck_with_recovery",
            "repetition": len(self.attempts) + 1,
            "detector": RECOVERY_DETECTOR, "fault_started_at": self.fault_started_at,
            "detection_seconds": self.alert_at, "restart_requested_at": started,
            "approval_wait_seconds": self.approved_at - self.ready_at,
            "restart_attempted": True, "restart_completed": False, "fault_checkout_status": self.interrupted_status,
            "verified": False,
        }
        try:
            restart_started = time.monotonic()
            self.mark("Restart started", restart_started, "Stopping the original demo Payment process and starting its replacement.")
            await lab.restart_payment()
            restart_finished = time.monotonic()
            result.update(restart_completed=True, restart_seconds=restart_finished - restart_started)
            result["process_replaced"] = lab.payment_instance() != self.instance
            result["fault_marker_preserved"] = lab.fault_path.read_text(encoding="ascii") == self.marker
            self.mark("Restart completed", restart_finished,
                "A replacement Payment process was confirmed." if result["process_replaced"]
                else "The replacement Payment process could not be confirmed.")
            self.phase = "verifying"
            checks = []
            for _ in range(2):
                entry = await experiment.collect(5, "verifying", "live_checkout", 1,
                    fault=self.marker if self.persistent_fault else None, detectors=detectors, preserve_fault=True)
                self.record(entry)
                checks.append(entry)
            cleared = all(
                entry["workload"]["successes"] >= 3 and entry["workload"]["error_ratio"] == 0
                and entry["services"]["payment-service"].get("server_error_ratio") == 0
                for entry in checks
            )
            result["checkout_error_ratios"] = [entry["workload"]["error_ratio"] for entry in checks]
            preserved = await experiment.check_records() if cleared else None
            retry = None
            if cleared and self.interrupted_status == 503:
                retry = (await experiment.client.post(self.checkout_url, json=self.interrupted_order)).status_code == 201
            result.update(symptom_cleared=cleared, records_preserved=preserved, interrupted_checkout_retried=retry)
            result["verified"] = all((cleared, preserved, retry, result["process_replaced"], result["fault_marker_preserved"]))
            result["verification_seconds"] = time.monotonic() - restart_finished
        except (OSError, RuntimeError, httpx.HTTPError) as exc:
            result["error"] = str(exc)
        completed = time.monotonic()
        reason = explain_recovery(result)
        outcome = "recovered" if result["verified"] else "verification_failed"
        result["outcome_reason"] = reason
        self.mark("Checkout verified" if result["verified"] else "Recovery failed", completed,
            reason if result["verified"] else reason + " No second restart was scheduled.",
            status=outcome, outcome_reason=reason)
        if result["verified"]:
            result["seconds_to_verified_recovery"] = completed - self.fault_started
            result["seconds_excluding_approval_wait"] = (
                result["seconds_to_verified_recovery"] - result["approval_wait_seconds"]
            )
        result["milestones"] = list(self.milestones)
        self.phase = "recovered" if result["verified"] else "repair_failed"
        self.error = None if result["verified"] else reason + " No second restart was scheduled."
        self.last_verified = result
        self.attempts.append(result)
        write_audit(path, {
            **audit, "timestamp": stamp(), "status": outcome, "reason": reason,
            "verification": result,
        })
        save(self.directory / "report.json", self.report())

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


@router.get("/incidents")
def incidents(request: Request):
    return read_incident_log(request.app.state.demo.directory)


@router.post("/{action}")
async def action(request: Request, action: str):
    expected = f"{request.url.scheme}://{request.url.netloc}"
    if request.headers.get("origin") != expected:
        raise HTTPException(403, "Open the loopback dashboard to operate the demo.")
    if action not in {"fault", "persistent", "repair", "clear", *CONTROL_WINDOWS}:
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
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535.")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        if sys.platform == "win32":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            listener.bind(("127.0.0.1", args.port))
        except OSError as exc:
            parser.exit(1, f"Cannot start the demo on port {args.port}: {exc.strerror}\n"
                        f"If the demo is already running, open http://127.0.0.1:{args.port}/. "
                        "For a separate run, use --port 0 to select a free port automatically.\n")
        serve_demo(listener, args.no_browser)


def serve_demo(listener, no_browser):
    port = listener.getsockname()[1]
    root = Path(__file__).resolve().parents[1]
    directory = root / "runs" / ("showcase-" + datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid4().hex[:6])
    directory.mkdir(parents=True)
    os.environ.setdefault("LOKY_MAX_CPU_COUNT", "2")
    app = create_app(directory)
    url = f"http://127.0.0.1:{port}/"
    print(f"Dashboard: {url}\nDemo evidence: {directory}", flush=True)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port))

    async def serve():
        task = asyncio.create_task(server.serve(sockets=[listener]))
        while not server.started and not task.done():
            await asyncio.sleep(0.1)
        if server.started and not no_browser:
            await asyncio.to_thread(webbrowser.open, url)
        await task

    loop = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(serve(), loop_factory=loop)


if __name__ == "__main__":
    main()
