"""Verify a real rollout and preserved order/payment records in a dedicated Kind cluster."""

import io
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, sleep

from benchmark.detectors import RECOVERY_DETECTOR, DetectorSet, payment_recovery_signal
from benchmark.local import SERVICES
from benchmark.telemetry import parse_metrics, window
from recovery.application_health import ApplicationHealth
from recovery.recovery_controller import NAMESPACE, recover

CONTEXT = "kind-self-healing-benchmark"
IMAGE = "self-healing-benchmark:ci"

HTTP_SCRIPT = """
import json, sys, time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
url, method, payload = sys.argv[1:]
data = payload.encode() if payload else None
headers = {'Content-Type': 'application/json'} if data else {}
if '/payments' in url and data:
    headers['Idempotency-Key'] = json.loads(payload)['payment_id']
for attempt in range(20):
    try:
        response = urlopen(Request(url, data=data, method=method, headers=headers), timeout=4)
        break
    except HTTPError as error:
        response = error
        break
    except URLError as error:
        if not isinstance(error.reason, ConnectionRefusedError) or attempt == 19:
            raise
        time.sleep(0.25)
with response:
    print(json.dumps({'status': response.code, 'body': response.read().decode()}))
"""

LOAD_SCRIPT = """
import json, time
from urllib.error import URLError
from urllib.request import Request, urlopen
from uuid import uuid4
for _ in range(600):
    order = {'order_id': uuid4().hex, 'user_id': 'bench', 'amount': 1, 'currency': 'USD'}
    request = Request('http://order-service:8000/orders', data=json.dumps(order).encode(),
                      headers={'Content-Type': 'application/json'})
    try:
        with urlopen(request, timeout=4):
            pass
    except (URLError, TimeoutError):
        pass
    time.sleep(0.12)
"""


def cluster(*args, stdin=None):
    return subprocess.check_output(
        ["kubectl", "--context", CONTEXT, "-n", NAMESPACE, *args],
        input=stdin, text=True, encoding="utf-8", timeout=150,
    )


def controller_runner(command, **kwargs):
    return subprocess.run([command[0], "--context", CONTEXT, *command[1:]], **kwargs)


def service_resources(service):
    claim = service + "-data"
    labels = {"app": service}
    env = {
        "PYTHONPATH": "/app",
        "SELF_HEALING_DIRECT_HTTP": "1",
        "SELF_HEALING_STORAGE_PATH": "/state/records.sqlite3",
        "USER_SERVICE_URL": "http://user-service:8000",
        "PAYMENT_SERVICE_URL": "http://payment-service:8000",
    }
    if service == "payment-service":
        env["SELF_HEALING_BENCHMARK_FAULT_FILE"] = "/state/fault"
    container = {
        "name": service, "image": IMAGE, "imagePullPolicy": "Never",
        "command": ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"],
        "workingDir": "/app/services/" + service,
        "env": [{"name": name, "value": value} for name, value in env.items()],
        "ports": [{"containerPort": 8000}],
        "readinessProbe": {"httpGet": {"path": "/health/ready", "port": 8000}, "periodSeconds": 2},
        "volumeMounts": [{"name": "state", "mountPath": "/state"}],
        "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
    }
    return [
        {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": {"name": claim},
         "spec": {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "128Mi"}}}},
        {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": service},
         "spec": {
             "replicas": 1, "strategy": {"type": "Recreate"}, "selector": {"matchLabels": labels},
             "template": {"metadata": {"labels": labels}, "spec": {
                 "securityContext": {"runAsNonRoot": True, "runAsUser": 10001, "fsGroup": 10001},
                 "containers": [container],
                 "volumes": [{"name": "state", "persistentVolumeClaim": {"claimName": claim}}],
             }},
         }},
        {"apiVersion": "v1", "kind": "Service", "metadata": {"name": service},
         "spec": {"selector": labels, "ports": [{"port": 8000}]}},
    ]


def call(service, path, method="GET", payload=None):
    raw = cluster("exec", "deployment/order-service", "--", "python", "-c", HTTP_SCRIPT,
                  f"http://{service}:8000{path}", method, json.dumps(payload) if payload else "")
    response = json.loads(raw)
    return response["status"], response["body"]


def application_sample():
    health = ApplicationHealth("http://payment-service:8000/metrics", interval=3)

    def fetch(url, timeout):
        try:
            status, body = call("payment-service", "/metrics")
        except (subprocess.SubprocessError, ValueError) as exc:
            raise OSError("Could not sample application metrics in the test cluster") from exc
        if status != 200:
            raise OSError(f"Application metrics returned {status}")
        return io.BytesIO(body.encode())

    return health.sample(fetch=fetch)


def checkout_windows():
    services = ("payment-service", "order-service")

    def snapshots():
        result = {}
        for service in services:
            status, body = call(service, "/metrics")
            result[service] = parse_metrics(body) if status == 200 else None
        return result

    before = snapshots()
    started = monotonic()
    sleep(2)
    after = snapshots()
    elapsed = monotonic() - started
    return [window(before[service], after[service], elapsed) for service in services]


def main(output):
    output.parent.mkdir(parents=True, exist_ok=True)
    cluster("create", "namespace", NAMESPACE)
    items = [item for service in SERVICES for item in service_resources(service)]
    cluster("apply", "-f", "-", stdin=json.dumps({"apiVersion": "v1", "kind": "List", "items": items}))
    for service in SERVICES:
        cluster("rollout", "status", f"deployment/{service}", "--timeout=120s")
    assert call("user-service", "/users", "POST", {
        "user_id": "bench", "name": "Benchmark User", "email": "benchmark@example.test",
    })[0] == 201
    order = {"order_id": "preserved", "user_id": "bench", "amount": 1, "currency": "USD"}
    assert call("order-service", "/orders", "POST", order)[0] == 201
    before_order = call("order-service", "/orders/preserved")
    before_payment = call("payment-service", "/payments/preserved")
    pod = cluster("get", "pods", "-l", "app=payment-service", "-o", "jsonpath={.items[0].metadata.uid}").strip()
    cluster("run", "benchmark-load", "--image=" + IMAGE, "--image-pull-policy=Never",
            "--restart=Never", "--command", "--", "python", "-c", LOAD_SCRIPT)
    cluster("wait", "--for=condition=Ready", "pod/benchmark-load", "--timeout=90s")
    training = []
    for _ in range(8):
        payment, _ = checkout_windows()
        if payment["state"] == "ready" and payment["server_error_ratio"] == 0:
            training.append(payment)
    detector = DetectorSet(training)
    marker = cluster(
        "exec", "deployment/payment-service", "--", "python", "-c",
        "from pathlib import Path; marker = 'stuck:' + Path('/state/fault.instance').read_text(); "
        "Path('/state/fault').write_text(marker); print(marker)",
    ).strip()
    interrupted = {**order, "order_id": "interrupted-checkout"}
    assert call("order-service", "/orders", "POST", interrupted)[0] == 503
    observations = []
    for _ in range(2):
        payment, order_metrics = checkout_windows()
        prediction = detector.score(payment)[RECOVERY_DETECTOR] if payment["state"] == "ready" else None
        observations.append({
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "prediction": prediction, "payment": payment, "order": order_metrics,
            "qualifies": payment_recovery_signal(payment, order_metrics, prediction),
        })
    decision = all(item["qualifies"] for item in observations)
    result = {"status": "skipped", "reason": "detector_and_checkout_failure_not_corroborated"}

    class ClusterApplicationHealth:
        def sample(self):
            return application_sample()

    if decision:
        result = recover(
            "payment-service", execute=True, authorized=True, audit_path=output.with_suffix(".jsonl"),
            runner=controller_runner, application_health=ClusterApplicationHealth(),
        )
    after = cluster("get", "pods", "-l", "app=payment-service", "-o", "jsonpath={.items[0].metadata.uid}").strip()
    persisted_marker = cluster("exec", "deployment/payment-service", "--", "python", "-c",
                               "from pathlib import Path; print(Path('/state/fault').read_text())").strip()
    order_preserved = call("order-service", "/orders/preserved") == before_order
    payment_preserved = call("payment-service", "/payments/preserved") == before_payment
    replay = call("payment-service", "/payments", "POST", {**order, "payment_id": "preserved"})
    replayed = replay[0] == 201 and json.loads(replay[1]) == json.loads(before_payment[1])
    evidence = {
        "detector": RECOVERY_DETECTOR, "observations": observations, "restart_requested": decision,
        "controller": result, "pod_replaced": bool(pod and after and pod != after),
        "fault_marker_preserved": bool(marker) and persisted_marker == marker,
        "interrupted_checkout_retried": call("order-service", "/orders", "POST", interrupted)[0] == 201,
        "order_preserved": order_preserved, "payment_preserved": payment_preserved,
        "idempotency_replayed": replayed,
    }
    output.write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(json.dumps(evidence, indent=2))
    assert result["status"] == "recovered" and all(
        evidence[key] for key in ("restart_requested", "pod_replaced", "fault_marker_preserved",
                                  "interrupted_checkout_retried", "order_preserved",
                                  "payment_preserved", "idempotency_replayed")
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
