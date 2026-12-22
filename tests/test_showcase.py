import socket
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from benchmark.demo import Demo
from benchmark.demo import main as launch_demo
from benchmark.detectors import RECOVERY_DETECTOR, payment_recovery_blocker
from benchmark.incidents import explain_recovery, read_incident_log
from benchmark.run import save
from benchmark.telemetry import histogram_p95
from dashboard import dashboard_app
from recovery.recovery_controller import write_audit


def test_launcher_explains_occupied_port(monkeypatch, capsys):
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        port = occupied.getsockname()[1]
        monkeypatch.setattr("sys.argv", ["benchmark.demo", "--port", str(port)])
        with pytest.raises(SystemExit) as exit_info:
            launch_demo()
    assert exit_info.value.code == 1
    message = capsys.readouterr().err
    assert f"Cannot start the demo on port {port}" in message
    assert "--port 0" in message


def test_showcase_benchmark_is_embedded_below_the_controls(monkeypatch):
    monkeypatch.setattr(dashboard_app.app.state, "demo", object(), raising=False)
    client = TestClient(dashboard_app.app)
    page = client.get("/")
    assert page.status_code == 200
    assert page.text.index('id="demo-controls"') < page.text.index('id="benchmark-timeline"')
    assert page.text.index('id="demo-incidents"') < page.text.index('id="benchmark-timeline"')
    assert 'id="controller-audit-details"' in page.text
    assert page.text.count('id="benchmark-timeline"') == 1
    assert '<script src="/static/benchmark.js" defer>' in page.text
    assert 'href="/benchmark"' not in page.text
    response = client.get("/benchmark", follow_redirects=False)
    assert response.headers["location"] == "/#benchmark-timeline"


def test_latest_monitoring_cycle_and_failed_restart_are_reported_separately(tmp_path, monkeypatch):
    demo = Demo(tmp_path)
    demo.phase = "healthy"
    demo.last_verified = {"verified": False, "outcome_reason": "Persistent simulated outage"}
    demo.attempts.append(demo.last_verified)
    monkeypatch.setattr(dashboard_app.app.state, "demo", demo, raising=False)
    entry = {"phase": "manual_reset", "ended_at": demo.started,
             "services": {"payment-service": {"state": "ready"}}}
    demo.publish(entry)
    pipeline = dashboard_app.pipeline_payload()
    assert pipeline["latest"]["status"] == "success"
    assert all(stage["stage"] != "Verify recovery" for stage in pipeline["latest"]["stages"])
    assert pipeline["latest_recovery_attempt"] == {"status": "failed", "reason": "Persistent simulated outage"}
    entry["services"]["payment-service"]["state"] = "unavailable"
    demo.publish(entry)
    assert demo.history[0]["status"] == "degraded"


def test_live_showcase_requires_corroborated_windows_before_authorizing(tmp_path):
    demo = Demo(tmp_path)
    demo.phase = "healthy"
    assert demo.queue("fault")["phase"] == "injecting"
    demo.phase = "fault"
    demo.fault_started = 0
    demo.alert_at = None
    payment = {
        "state": "ready", "requests": 5, "server_error_ratio": 1,
        "detectors": {RECOVERY_DETECTOR: {"anomaly": True}, "median_mad": {"anomaly": False}},
    }
    dependency = {"calls": 5, "failure_ratio": 1}
    observation = {"services": {"payment-service": payment, "order-service": {
        "state": "ready", "dependencies": {"payment-service": dependency},
    }}}
    demo.observe(observation)
    demo.observe(observation)
    with pytest.raises(HTTPException, match="Wait for the current demo step"):
        demo.queue("repair")
    dependency["failure_ratio"] = 0
    demo.observe(observation)
    assert demo.confirmations == 0
    dependency["failure_ratio"] = 1
    for _ in range(3):
        demo.observe(observation)
    assert demo.queue("repair")["phase"] == "repair_queued"
    with pytest.raises(HTTPException, match="Wait for the current demo step"):
        demo.queue("repair")


def test_histogram_p95_uses_only_current_window_observations():
    infinity = float("inf")
    assert histogram_p95(
        {0.1: 90, 0.2: 100, infinity: 100},
        {0.1: 108, 0.2: 120, infinity: 120},
    ) == pytest.approx(0.15)
    assert histogram_p95({infinity: 5}, {infinity: 5}) is None


def test_missing_metrics_and_successful_checkout_block_restart():
    order = {"state": "ready", "dependencies": {"payment-service": {"calls": 12, "failure_ratio": 0}}}
    assert "fresh" in payment_recovery_blocker({"state": "unavailable"}, order, None)
    payment = {"state": "ready", "requests": 12, "server_error_ratio": 0}
    assert "50%" in payment_recovery_blocker(payment, order, {"anomaly": True})


def test_failed_repair_cannot_be_retried_without_clearing_fault(tmp_path):
    demo = Demo(tmp_path)
    demo.phase = "healthy"
    assert demo.queue("persistent")["persistent_fault"] is True
    demo.phase = "repair_failed"
    with pytest.raises(HTTPException, match="Wait for the current demo step"):
        demo.queue("repair")
    assert demo.queue("clear")["phase"] == "clearing_fault"


def test_recovery_reason_distinguishes_persistent_outage_from_unavailable_checks():
    persistent = explain_recovery({
        "scenario": "persistent_outage", "process_replaced": True,
        "fault_marker_preserved": True, "checkout_error_ratios": [0.87, 0.93],
    })
    assert "remained active" in persistent and "87%, 93%" in persistent
    assert "fresh Payment telemetry" in explain_recovery({
        "process_replaced": True, "checkout_error_ratios": [0, None],
    })
    assert "Payment restart" in explain_recovery({"error": "process did not become ready"})


def test_incident_log_groups_actions_and_preserves_failed_outcome_after_manual_clear(tmp_path):
    earlier = tmp_path / "showcase-20261221"
    current = tmp_path / "showcase-20261222"
    write_audit(earlier / "audit.jsonl", {
        "attempt_id": "old", "mode": "execute", "status": "verification_failed",
        "timestamp": "2026-12-21T10:00:00+00:00",
        "verification": {"scenario": "persistent_outage", "process_replaced": True, "fault_marker_preserved": True},
    })
    events = [
        ("Fault injected", {"fault_reason": "Persistent demo outage", "status": "open"}),
        ("Restart completed", {}),
        ("Recovery failed", {"status": "verification_failed", "outcome_reason": "Outage remained active"}),
        ("Checkout verified after manual clear", {"status": "manually_cleared"}),
    ]
    for event, fields in events:
        write_audit(current / "audit.jsonl", {
            "incident_id": "new", "mode": "observe", "event": event,
            "timestamp": "2026-12-22T10:00:00+00:00", **fields,
        })
    latest, previous = read_incident_log(current)
    assert latest["status"] == "manually_cleared"
    assert latest["outcome_reason"] == "Outage remained active"
    assert [e["event"] for e in latest["events"]] == [e[0] for e in events]
    assert previous["status"] == "verification_failed"
    assert "remained active" in previous["outcome_reason"]


def test_report_survives_a_temporary_reader_lock(tmp_path, monkeypatch):
    original = Path.replace
    attempts = 0

    def replace_once_locked(source, destination):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PermissionError("report is open")
        return original(source, destination)

    monkeypatch.setattr(Path, "replace", replace_once_locked)
    path = tmp_path / "report.json"
    save(path, {"status": "recovered"})
    assert attempts == 2
    assert '"recovered"' in path.read_text()
