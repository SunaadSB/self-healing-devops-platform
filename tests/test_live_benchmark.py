import json

import pytest

from benchmark.detectors import DETECTORS, RECOVERY_DETECTOR, DetectorSet, payment_recovery_signal
from benchmark.run import capacity_summary, summarize
from benchmark.syscalls import read_summary
from benchmark.telemetry import Counters, parse_metrics, window
from services.storage import SQLiteRecords


@pytest.mark.parametrize(("payment_state", "alert", "checkout_failures", "expected"), [
    ("ready", True, 1, True),
    ("ready", False, 1, False),
    ("ready", True, 0, False),
    ("unavailable", True, 1, False),
])
def test_recovery_requires_fresh_alert_and_checkout_failures(payment_state, alert, checkout_failures, expected):
    payment = {"state": payment_state, "requests": 5, "server_error_ratio": 1}
    order = {"state": "ready", "dependencies": {"payment-service": {
        "calls": 5, "failure_ratio": checkout_failures,
    }}}
    assert payment_recovery_signal(payment, order, {"anomaly": alert}) is expected


def test_metrics_exclude_scrapes_and_measure_error_classes():
    sample = parse_metrics("""
# TYPE http_requests_total counter
http_requests_total{route="/payments",status="201"} 10
http_requests_total{route="/payments",status="503"} 2
http_requests_total{route="/payments",status="400"} 3
http_requests_total{route="/metrics",status="200"} 100
# TYPE http_request_duration_seconds histogram
http_request_duration_seconds_sum{route="/payments"} 3
http_request_duration_seconds_sum{route="/health/ready"} 20
# TYPE downstream_requests_total counter
downstream_requests_total{dependency="payment-service",outcome="success"} 4
downstream_requests_total{dependency="payment-service",outcome="timeout"} 1
# TYPE downstream_request_duration_seconds histogram
downstream_request_duration_seconds_sum{dependency="payment-service"} 2
""")
    values = window(Counters(), sample, 5)
    assert values["request_rate"] == 3
    assert values["client_error_ratio"] == 3 / 15
    assert values["server_error_ratio"] == 2 / 15
    assert values["mean_latency_seconds"] == 3 / 15
    assert values["dependencies"]["payment-service"] == {
        "calls": 5, "failure_ratio": 0.2, "mean_latency_seconds": 0.4,
    }
    assert window(sample, Counters(), 5)["state"] == "counter_reset"
    assert window(sample, None, 5)["state"] == "unavailable"
    assert window(sample, sample, 5)["state"] == "idle"


def test_scores_three_detectors_without_refitting(monkeypatch):
    monkeypatch.setenv("LOKY_MAX_CPU_COUNT", "1")
    baseline = [
        {"server_error_ratio": 0, "mean_latency_seconds": latency / 1000}
        for latency in range(3, 11)
    ]
    detectors = DetectorSet(baseline)
    fault = {"server_error_ratio": 0.4, "mean_latency_seconds": 0.8}
    result = detectors.score(fault)
    assert set(result) == {*DETECTORS, RECOVERY_DETECTOR}
    second = detectors.score(fault)
    assert {name: item["score"] for name, item in result.items()} == {
        name: item["score"] for name, item in second.items()
    }
    assert result["median_mad"]["anomaly"]


def test_recovery_isolation_forest_flags_fast_errors_from_a_zero_error_baseline(monkeypatch):
    monkeypatch.setenv("LOKY_MAX_CPU_COUNT", "1")
    baseline = [
        {"server_error_ratio": 0, "mean_latency_seconds": latency / 1000}
        for latency in range(20, 28)
    ]
    detectors = DetectorSet(baseline)
    healthy = detectors.score(baseline[len(baseline) // 2])[RECOVERY_DETECTOR]
    assert healthy["anomaly"] is False
    fast_error = {"server_error_ratio": 1, "mean_latency_seconds": 0.003}
    alert = detectors.score(fast_error)[RECOVERY_DETECTOR]
    assert alert["anomaly"] is True
    assert json.loads(json.dumps(alert)) == alert


def test_scorecard_reports_first_alert_per_incident():
    def record(scenario, fault, time, flagged):
        return {
            "scenario": scenario, "fault": fault, "repetition": 1,
            "started_seconds": time, "ended_seconds": time + 1,
            "services": {"payment-service": {
                "detectors": {name: {"anomaly": flagged} for name in (*DETECTORS, RECOVERY_DETECTOR)},
            }},
        }

    stats = summarize([
        record("healthy", None, 0, True),
        record("slowdown", "delay:0.06", 5, False),
        record("slowdown", "delay:0.18", 6, True),
        record("slowdown", "delay:0.45", 7, True),
        record("outage", "outage", 10, False),
        record("missing_telemetry", "missing_telemetry", 15, False),
    ])
    for result in stats.values():
        assert result["healthy_windows_flagged"] == 1
        assert result["incidents_tested"] == 2
        assert result["incidents_detected"] == 1
        assert result["incidents"][0]["delay_seconds"] == 2
        assert result["incident_recall"] == 0.5
        assert result["median_detection_seconds"] == 2
        assert result["healthy_alert_episodes"] == 1
        assert result["false_alerts_per_hour"] == 3600


def test_storage_preserves_completed_records_across_reopen(tmp_path):
    path = tmp_path / "orders.sqlite3"
    first = SQLiteRecords(path, ephemeral_processing=True)
    first["pending"] = {"status": "processing"}
    first["complete"] = {"status": "confirmed", "payment_id": "payment-1"}
    current = SQLiteRecords(path, ephemeral_processing=True)
    assert current.get("pending") is None
    assert current["complete"] == first["complete"]
    assert current.pop("complete")["payment_id"] == "payment-1"
    assert not SQLiteRecords(path)


def test_system_calls_summary_preserves_counts(tmp_path):
    path = tmp_path / "trace.txt"
    path.write_text(
        "50.00 0.100 2 35 1 poll\n50.00 0.100 4 25 read\n"
        "100.00 0.200 3 60 1 total\n", encoding="utf-8",
    )
    report = read_summary(path)
    assert report["total"] == 60
    assert report["by_syscall"][0] == {"name": "poll", "calls": 35}


def test_capacity_rejects_generator_drops_and_slow_windows():
    good = {"p95_ms": 100, "error_ratio": 0, "achieved_requests_per_second": 98, "generator_dropped": 0}
    workloads = [
        {**good, "target_requests_per_second": 50},
        {**good, "target_requests_per_second": 70, "generator_dropped": 1},
        {**good, "target_requests_per_second": 100, "p95_ms": 250},
    ]
    result = capacity_summary([{"workload": value} for value in workloads], 200, 0.01)
    assert result["highest_qualified_target_rps"] == 50
