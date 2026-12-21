(() => {
  const element = id => document.getElementById(id);
  const fault = element("demo-fault");
  const repair = element("demo-repair");
  const spike = element("demo-spike");
  const telemetry = element("demo-telemetry");
  const persistent = element("demo-persistent");
  const clear = element("demo-clear");
  const message = element("demo-message");
  let observed = "";
  let busy = false;
  let updating = false;

  element("pipeline-safety").textContent =
    "This session uses disposable local services. The advisory pipeline cannot restart a cluster.";

  const phases = {
    starting: ["Starting", "Starting the User, Order, and Payment services.", "warn"],
    training: ["Learning baseline", "Collecting healthy checkout traffic and training the detectors.", "warn"],
    healthy: ["Healthy", "Checkout is processing requests. Trigger Payment failure when you are ready.", "good"],
    control_queued: ["Check queued", "Waiting for the next workload window.", "warn"],
    control_running: ["Checking policy", "Collecting evidence for the selected scenario.", "warn"],
    injecting: ["Injecting fault", "The next measurement window will capture the fault.", "warn"],
    fault: ["Checkout failing", "Waiting for Isolation Forest and checkout metrics to agree.", "bad"],
    repair_ready: ["Repair ready", "Isolation Forest flagged Payment and checkout failures confirmed it. Authorize a restart when ready.", "bad"],
    repair_queued: ["Authorized", "A guarded Payment restart is queued.", "warn"],
    repairing: ["Restarting Payment", "Replacing the faulty Payment process.", "warn"],
    verifying: ["Verifying", "Checking checkout traffic, stored records, and retry of the interrupted order.", "warn"],
    recovered: ["Recovered", "Checkout passed verification. You can trigger another failure.", "good"],
    repair_failed: ["Recovery failed", "Checkout is still failing after the attempted repair.", "bad"],
    clearing_fault: ["Clearing demo fault", "Checking checkout after you removed the simulated fault.", "warn"],
    failed: ["Failed", "The demo could not finish the requested step.", "bad"]
  };
  const detector = score => score ? (score.anomaly ? "Alert" : "Normal") : "Waiting";

  function render(data) {
    const [label, description, style] = phases[data.phase] || phases.failed;
    element("demo-phase").textContent = label;
    element("demo-phase").className = "pill " + style;
    const verified = data.verification;
    message.textContent = data.error || (data.phase === "recovered" && verified?.verified
      ? "Checkout verified " + verified.seconds_to_verified_recovery.toFixed(1) +
        " seconds after fault injection. Existing records survived and the interrupted order retried successfully."
      : description);
    fault.disabled = busy || !["healthy", "recovered"].includes(data.phase);
    spike.disabled = telemetry.disabled = fault.disabled;
    persistent.disabled = fault.disabled;
    repair.disabled = busy || data.phase !== "repair_ready";
    clear.hidden = data.phase !== "repair_failed" && data.phase !== "clearing_fault";
    clear.disabled = busy || data.phase !== "repair_failed";
    const control = data.control;
    const policy = element("demo-policy");
    policy.hidden = control?.status !== "held";
    if (!policy.hidden) {
      const scenario = control.scenario === "spike" ? "Traffic spike" : "Missing Payment telemetry";
      const alert = control.alert == null ? "Detector unavailable" : control.alert ? "Isolation Forest alert" : "No Isolation Forest alert";
      policy.textContent = scenario + " · " + alert + " · No restart. " + control.reason + ".";
    }
    const milestones = data.milestones || [];
    element("demo-timings").hidden = !milestones.length;
    element("demo-milestones").replaceChildren(...milestones.map(item => {
      const li = document.createElement("li");
      li.textContent = item.event + " +" + item.elapsed_seconds.toFixed(1) + " s";
      return li;
    }));
    const seconds = n => n == null ? "—" : n.toFixed(1) + " s";
    element("demo-duration").textContent = verified
      ? "Detection " + seconds(verified.detection_seconds) + " · Approval wait " + seconds(verified.approval_wait_seconds)
        + " · Restart " + seconds(verified.restart_seconds) + " · Verification " + seconds(verified.verification_seconds)
        + (verified.verified ? " · Recovery excluding approval wait " + seconds(verified.seconds_excluding_approval_wait) : "")
        + (verified.restart_completed && !verified.verified ? " · Restart completed, recovery failed" : "")
      : "";
    const entry = data.last_window;
    const scores = entry?.services?.["payment-service"]?.detectors || {};
    const rate = entry?.workload?.error_ratio;
    element("demo-errors").textContent = rate == null ? "Waiting" : Math.round(rate * 100) + "%";
    element("demo-baseline").textContent = detector(scores.median_mad);
    element("demo-forest").textContent = detector(scores.isolation_forest_recovery);
    element("demo-lof").textContent = detector(scores.local_outlier_factor);
    const mark = data.phase + "/" + (entry?.ended_at || "");
    if (mark !== observed) {
      observed = mark;
      refreshAll();
    }
  }

  async function update(action) {
    if (action && busy || !action && (updating || busy)) return;
    if (action) {
      busy = true;
      fault.disabled = repair.disabled = spike.disabled = telemetry.disabled = persistent.disabled = clear.disabled = true;
    }
    updating = true;
    try {
      const response = await fetch("/api/demo" + (action ? "/" + action : ""), {
        method: action ? "POST" : "GET", cache: "no-store"
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || "The demo endpoint is unavailable.");
      busy = false;
      render(data);
    } catch (error) {
      message.textContent = error.message;
    } finally {
      updating = busy = false;
    }
  }
  fault.onclick = () => update("fault");
  spike.onclick = () => update("spike");
  telemetry.onclick = () => update("telemetry");
  persistent.onclick = () => update("persistent");
  clear.onclick = () => update("clear");
  repair.onclick = () => update("repair");
  update();
  setInterval(update, 1000);
})();
