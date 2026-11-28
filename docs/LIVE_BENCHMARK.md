# Live self-healing benchmark

Run commands from the repository root with Python 3.12 or later and dependencies
installed from `benchmark/requirements.txt`. The runner starts three private
loopback service processes, creates new SQLite stores for the run, and shuts
down its processes when it finishes. Each output path must be new.

```powershell
python -m pip install -r benchmark/requirements.txt
python -m benchmark.run --output runs/detectors --seconds 5 --repetitions 3
python -m benchmark.run --output runs/capacity --seconds 30 --capacity 5 15 35 70
python -m benchmark.run --output runs/recovery --seconds 3 --recovery
```

## Detection and capacity

The detector run collects healthy training windows, then sends the same
checkout traffic profile through healthy, gradual slowdown, intermittent
Payment errors, sustained Payment errors, and missing-telemetry scenarios.
Service features are computed from live Prometheus-format endpoint counters.
Isolation Forest, Local Outlier Factor, and a median/MAD baseline score each
eligible held-out window. The report includes incident-level first-alert
latency, false flags on healthy windows, telemetry status, and raw scores.
The dashboard timeline also shows how long Order waited for Payment and the
fraction of those downstream calls that failed.

Use `--request-traces` on a separate diagnostic run to write correlated
request spans to `*.spans.jsonl`. Join the three service files on
`request_id` to follow a checkout through User, Order, and Payment. The
spans contain route templates and timings, with no request payloads.

Capacity experiments report achieved and successful request rates, p50/p95/p99
latency, HTTP status counts, generator drops, and per-process CPU and memory.
A short run checks the workflow. Use repeated sustained runs to draw capacity
conclusions. The capacity report identifies the highest tested target meeting
the latency and error budget, with at least 95% of the target traffic achieved
and zero generator drops. Adjust the budget with `--p95-budget-ms` and
`--error-budget`.

## Recovery comparison

The paired local experiment puts a Payment process in a persistent error
state, measures what happens without intervention, and compares it with a
single restart requested after two windows corroborate the fault. Verification
requires two healthy workload windows, the original order and payment records,
and replay of the original payment idempotency key. This experiment restarts
only the runner-owned Payment process.

SQLite is enabled for the single-worker benchmark through
`SELF_HEALING_STORAGE_PATH`. It demonstrates persistence across a process
restart. Cluster deployment needs a shared transactional database or an
explicit single-writer persistent volume, plus rollout and recovery tests.

The legacy Kubernetes pipeline separately discards recommendations older than
three minutes and records action claims in `logs/pipeline_recovery.sqlite3`.
Its cooldown and claim history survive a CLI restart. A restart with an
unknown outcome blocks another attempt for that service. Check the rollout
and audit record before resolving that claim. Pipeline-driven recovery
requires `RECOVERY_USER_SERVICE_METRICS_URL`, `RECOVERY_ORDER_SERVICE_METRICS_URL`,
or `RECOVERY_PAYMENT_SERVICE_METRICS_URL` for the selected service. Point it at
the deployment's application `/metrics` endpoint. The pipeline checks for a
current fault and requires two healthy application windows after the rollout,
with at least five application requests in each window. Keep this mode
disabled until the target and thresholds have been validated for your
environment.

## Linux system-call profiling

With `strace` installed and process tracing permitted, collect idle, normal,
and heavy profiles in separate runs.

```bash
python -m benchmark.run --output runs/syscalls-idle --seconds 30 --capacity 0 --strace
python -m benchmark.run --output runs/syscalls-normal --seconds 30 --capacity 15 --strace
python -m benchmark.run --output runs/syscalls-heavy --seconds 30 --capacity 70 --strace
```

The raw trace summaries and structured report count Linux kernel calls per
service process, including startup and shutdown. The report normalizes counts
by successful workload requests when there are any. Use untraced runs for
latency and capacity comparisons. Unavailable trace summaries remain empty.

## Dashboard

Set the report path before starting the existing dashboard.

```powershell
$env:BENCHMARK_REPORT_PATH = (Join-Path (Get-Location) 'runs/detectors/report.json')
python -m uvicorn dashboard.dashboard_app:app --host 127.0.0.1 --port 8088
```

Visit [the benchmark dashboard](http://127.0.0.1:8088/benchmark). It refreshes as
the runner writes each completed window. Update the path to inspect a capacity
or recovery run.

## Docker

```powershell
docker build -f benchmark/Dockerfile -t self-healing-benchmark .
New-Item -ItemType Directory -Force runs
docker run --rm --mount "type=bind,source=$(Join-Path (Get-Location) 'runs'),target=/runs" self-healing-benchmark --output /runs/docker-smoke --seconds 2 --repetitions 1
```

The benchmark needs local TCP connectivity inside the container. Linux system
call profiles additionally require a container environment that permits
tracing. Use untraced Docker runs for capacity measurements.

## Kubernetes verification

The GitHub workflow creates a dedicated Kind cluster named
`self-healing-benchmark` and runs `python -m benchmark.kube_smoke` against that
context. The test requires dynamic volume provisioning and one replica per
service. It verifies that the controller replaces the Payment pod, the
application returns to its error and latency budget, preexisting order and
payment records survive, and replaying the payment key returns the saved
result. The workflow publishes the recovery audit and verification output.
