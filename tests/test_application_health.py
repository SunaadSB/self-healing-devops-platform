import io
import json
from types import SimpleNamespace

from recovery.application_health import ApplicationHealth
from recovery.recovery_controller import recover


def test_checks_application_error_rate_from_a_fresh_window():
    before = b"http_requests_total{route=\"/orders\",status=\"201\"} 100\n"
    after = before + b"http_requests_total{route=\"/orders\",status=\"503\"} 10\n"
    responses = iter([before, after])
    health = ApplicationHealth("http://service.test/metrics")
    result = health.sample(fetch=lambda *args, **kwargs: io.BytesIO(next(responses)), wait=lambda _: None)
    assert result["state"] == "degraded"
    assert result["window"]["server_error_ratio"] == 1


def test_healthy_application_prevents_restart(tmp_path):
    def unexpected(*args, **kwargs):
        raise AssertionError("A healthy service must not be restarted")

    record = recover(
        "payment-service", True, True, tmp_path / "audit.jsonl",
        runner=unexpected, application_health=SimpleNamespace(sample=lambda: {"state": "healthy"}),
    )
    assert record["status"] == "rejected"
    assert record["reason"] == "current_application_fault_not_confirmed"


def test_ready_replicas_do_not_hide_degraded_application(tmp_path):
    def runner(command, **kwargs):
        deployment = {
            "metadata": {"generation": 2},
            "spec": {"replicas": 1},
            "status": {"observedGeneration": 2, "updatedReplicas": 1,
                       "readyReplicas": 1, "availableReplicas": 1},
        }
        return SimpleNamespace(returncode=0, stdout=json.dumps(deployment), stderr="")

    states = iter(["degraded", "healthy", "degraded"])
    record = recover(
        "payment-service", True, True, tmp_path / "audit.jsonl", runner=runner,
        application_health=SimpleNamespace(sample=lambda: {"state": next(states)}),
    )
    assert record["status"] == "verification_failed"
    assert record["reason"] == "application_health_not_verified"
