"""Explain demo recovery outcomes and read incident history from the audit."""

import json

FAULT_REASONS = {
    "persistent_outage": "The simulated Payment outage applies to both the original and replacement processes.",
    "stuck_with_recovery": "The simulated Payment fault was tied to the original process.",
}


def explain_recovery(result):
    if result.get("verified"):
        return "Checkout recovered, existing records were verified, and the interrupted order succeeded on retry."
    if result.get("error"):
        stage = "Post-restart verification" if result.get("restart_completed") else "Payment restart"
        return f"{stage} could not complete: {result['error']}"
    if not result.get("process_replaced"):
        return "The recovery checks could not confirm that Payment was replaced."
    if not result.get("symptom_cleared"):
        rates = ", ".join(f"{rate:.0%}" for rate in result.get("checkout_error_ratios", []) if rate is not None)
        evidence = f" Checkout error rates after restart: {rates}." if rates else ""
        if result.get("scenario") == "persistent_outage" and result.get("fault_marker_preserved"):
            return "The simulated Payment outage remained active after the process was replaced." + evidence
        if any(rate is not None and rate > 0 for rate in result.get("checkout_error_ratios", [])):
            return "Checkout continued to fail after Payment was replaced." + evidence
        return "There were not two healthy checkout windows with enough traffic and fresh Payment telemetry." + evidence
    if not result.get("records_preserved"):
        return "Checkout resumed, but the original records or payment idempotency check could not be verified."
    if not result.get("interrupted_checkout_retried"):
        return "Checkout resumed, but the interrupted order did not succeed when retried."
    return "The fault marker changed during recovery, so the checks could not establish what restored checkout."


def read_incident_log(directory, limit=15):
    """Group current and recent demo audit entries by incident ID."""
    current = directory / "audit.jsonl"
    previous = sorted(directory.parent.glob("showcase-*/audit.jsonl"), reverse=True)
    incidents = {}
    for path in [p for p in previous if p != current][:10][::-1] + [current]:
        try:
            with path.open(encoding="utf-8") as stream:
                for line in stream:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    key = event.get("incident_id") or event.get("attempt_id")
                    if not key:
                        continue
                    if event.get("incident_id") and event.get("mode") != "observe":
                        continue
                    incident = incidents.setdefault(key, {
                        "id": key, "run": path.parent.name, "started_at": event.get("timestamp"),
                        "fault_reason": None, "outcome_reason": None, "status": "open", "events": [],
                    })
                    if event.get("incident_id"):
                        incident["events"].append({name: event.get(name) for name in ("timestamp", "event", "detail")})
                        for field in ("fault_reason", "outcome_reason", "status"):
                            if event.get(field) is not None:
                                incident[field] = event[field]
                    elif event.get("mode") == "execute":
                        verification = event.get("verification")
                        if event.get("status") == "in_progress":
                            incident["events"].append({
                                "timestamp": event.get("timestamp"), "event": "Payment restart started",
                                "detail": "The operator authorized a restart of the demo Payment process.",
                            })
                        elif isinstance(verification, dict):
                            reason = explain_recovery(verification)
                            incident.update(
                                fault_reason=FAULT_REASONS.get(verification.get("scenario")),
                                outcome_reason=reason, status=event.get("status"),
                            )
                            incident["events"].append({
                                "timestamp": event.get("timestamp"),
                                "event": "Recovery verified" if verification.get("verified") else "Recovery failed",
                                "detail": ("Payment process was replaced. " if verification.get("process_replaced") else "") + reason,
                            })
        except OSError:
            continue
    return sorted(incidents.values(), key=lambda item: item["started_at"] or "", reverse=True)[:limit]
