import pytest
from fastapi import HTTPException

from benchmark.demo import Demo
from benchmark.telemetry import histogram_p95


def test_live_showcase_requires_corroborated_windows_before_authorizing(tmp_path):
    demo = Demo(tmp_path)
    demo.phase = "healthy"
    assert demo.queue("fault")["phase"] == "injecting"
    demo.phase = "fault"
    demo.fault_started = 0
    demo.alert_at = None
    payment = {
        "state": "ready", "requests": 5, "server_error_ratio": 1,
        "detectors": {"median_mad": {"anomaly": True}},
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
