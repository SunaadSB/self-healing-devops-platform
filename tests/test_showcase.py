from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from benchmark.demo import Demo
from benchmark.detectors import RECOVERY_DETECTOR, payment_recovery_blocker
from benchmark.run import save
from benchmark.telemetry import histogram_p95
from dashboard import dashboard_app


def test_showcase_benchmark_is_embedded_below_the_controls(monkeypatch):
    monkeypatch.setattr(dashboard_app.app.state, "demo", object(), raising=False)
    client = TestClient(dashboard_app.app)
    page = client.get("/")
    assert page.status_code == 200
    assert page.text.index('id="demo-controls"') < page.text.index('id="benchmark-timeline"')
    assert page.text.count('id="benchmark-timeline"') == 1
    assert '<script src="/static/benchmark.js" defer>' in page.text
    assert 'href="/benchmark"' not in page.text
    response = client.get("/benchmark", follow_redirects=False)
    assert response.headers["location"] == "/#benchmark-timeline"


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
