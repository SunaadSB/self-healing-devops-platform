(() => {
  const element = id => document.getElementById(id);
  const fault = element("demo-fault");
  const repair = element("demo-repair");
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
    injecting: ["Injecting fault", "The next measurement window will capture the fault.", "warn"],
    fault: ["Checkout failing", "Waiting for Isolation Forest and checkout metrics to agree.", "bad"],
    repair_ready: ["Repair ready", "Isolation Forest flagged Payment and checkout failures confirmed it. Authorize a restart when ready.", "bad"],
    repair_queued: ["Authorized", "A guarded Payment restart is queued.", "warn"],
    repairing: ["Restarting Payment", "Replacing the faulty Payment process.", "warn"],
    verifying: ["Verifying", "Checking checkout traffic, stored records, and retry of the interrupted order.", "warn"],
    recovered: ["Recovered", "Checkout passed verification. You can trigger another failure.", "good"],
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
    repair.disabled = busy || data.phase !== "repair_ready";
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
      fault.disabled = repair.disabled = true;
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
  repair.onclick = () => update("repair");
  update();
  setInterval(update, 1000);
})();
