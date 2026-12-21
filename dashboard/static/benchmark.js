(() => {
  const fixed = (number, digits = 1) => number == null ? "—" : number.toFixed(digits);
  const label = value => value?.replaceAll("_", " ") || "—";
  const yes = value => value == null ? "—" : value ? "Yes" : "No";
  const seconds = value => value == null ? "—" : fixed(value) + " s";
  function rows(id, values) {
    const fragment = document.createDocumentFragment();
    for (const row of values) {
      const tr = document.createElement("tr");
      for (const value of row) {
        const td = document.createElement("td");
        td.textContent = value;
        tr.append(td);
      }
      fragment.append(tr);
    }
    document.getElementById(id).replaceChildren(fragment);
  }
  function chart(records) {
    const canvas = document.getElementById("chart"), ratio = devicePixelRatio || 1;
    const width = canvas.clientWidth, height = canvas.clientHeight, pad = 25;
    canvas.width = width * ratio;
    canvas.height = height * ratio;
    const ctx = canvas.getContext("2d");
    ctx.scale(ratio, ratio);
    const max = Math.max(1, ...records.map(record => record.workload.achieved_requests_per_second));
    const maxLatency = Math.max(1, ...records.map(record => record.workload.p95_ms ?? 0));
    const end = Math.max(1, records.at(-1)?.ended_seconds ?? 0);
    const x = time => pad + time / end * (width - 2 * pad);
    const y = (value, limit) => height - pad - value / limit * (height - 2 * pad);
    for (const record of records.filter(record => record.fault)) {
      const start = x(record.started_seconds);
      ctx.fillStyle = "rgba(216, 89, 65, .23)";
      ctx.fillRect(start, pad, x(record.ended_seconds) - start, height - 2 * pad);
    }
    ctx.fillStyle = "#b7cbd7";
    ctx.font = "12px system-ui";
    ctx.fillText(max.toFixed(1) + " RPS", pad, 17);
    ctx.fillText(maxLatency.toFixed(1) + " ms", width - 85, 17);
    ctx.fillText("0", pad, height - 7);
    ctx.fillText(end.toFixed(0) + " s", width - 52, height - 7);
    function drawSeries(key, limit, color) {
      ctx.strokeStyle = color;
      ctx.lineWidth = 2;
      ctx.beginPath();
      let connected = false;
      for (const record of records) {
        const value = record.workload[key];
        if (value == null) {
          connected = false;
          continue;
        }
        const point = [x(record.ended_seconds), y(value, limit)];
        if (connected) ctx.lineTo(...point);
        else ctx.moveTo(...point);
        connected = true;
      }
      ctx.stroke();
    }
    drawSeries("achieved_requests_per_second", max, "#70d7d1");
    drawSeries("p95_ms", maxLatency, "#f7d16d");
  }
  async function refresh() {
    const status = document.getElementById("benchmark-status");
    try {
      const response = await fetch("/api/benchmark", {cache: "no-store"});
      if (!response.ok) throw new Error("Benchmark report is unavailable");
      const report = await response.json();
      status.textContent = report.run_id ? `Run ${report.run_id} · ${report.status}` : "Waiting for the run";
      chart(report.records);
      const capacity = report.capacity;
      document.getElementById("capacity").textContent = capacity && capacity.stages.length
        ? `Highest tested rate within budget: ${capacity.highest_qualified_target_rps ?? "none"} RPS. Budget: ${capacity.p95_budget_ms} ms p95 and ${fixed(capacity.error_ratio_budget * 100)}% errors.`
        : "";
      rows("detectors", Object.entries(report.detectors || {}).map(([name, score]) => [
        label(name), `${score.incidents_detected} / ${score.incidents_tested}`,
        `${score.healthy_windows_flagged} / ${score.healthy_windows_scored}`,
        fixed(score.false_alerts_per_hour), seconds(score.median_detection_seconds)
      ]));
      rows("recovery", (report.recovery || []).map(trial => [
        label(trial.scenario) + (trial.repetition ? " #" + trial.repetition : ""),
        seconds(trial.detection_seconds), seconds(trial.approval_wait_seconds),
        trial.restart_completed === false ? "Failed" : trial.restart_requested_at
          ? (trial.restart_seconds != null ? seconds(trial.restart_seconds) : "Requested") : "None",
        trial.control_still_failed && !trial.action_authorized ? "Fault persisted" : trial.verified ? "Recovered"
          : trial.restart_completed ? "Recovery failed" : "Unverified",
        yes(trial.records_preserved), yes(trial.interrupted_checkout_retried),
        seconds(trial.seconds_to_verified_recovery), seconds(trial.seconds_excluding_approval_wait)
      ]));
      rows("timeline", [...report.records].reverse().map(record => {
        const workload = record.workload, payment = record.services["payment-service"];
        const dependency = record.services["order-service"].dependencies?.["payment-service"];
        const alerts = Object.entries(payment.detectors || {}).filter(([, result]) => result.anomaly);
        return [
          fixed(record.ended_seconds) + " s", `${label(record.scenario)} · ${record.phase}`, label(record.fault),
          `${workload.target_requests_per_second} / ${fixed(workload.achieved_requests_per_second)}`,
          workload.p95_ms == null ? "—" : fixed(workload.p95_ms) + " ms",
          workload.error_ratio == null ? "—" : fixed(workload.error_ratio * 100) + "%",
          dependency ? `${fixed(dependency.mean_latency_seconds * 1000)} ms · ${fixed(dependency.failure_ratio * 100)}% errors` : "—",
          payment.state === "ready" ? alerts.map(([name]) => label(name)).join(", ") || "—" : label(payment.state)
        ];
      }));
    } catch {
      status.textContent = "Benchmark report is unavailable";
    } finally {
      setTimeout(refresh, 1500);
    }
  }
  refresh();
})();
