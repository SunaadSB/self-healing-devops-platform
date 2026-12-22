"""Compare detector predictions on the same live service windows."""

from time import perf_counter_ns

FEATURES = ("server_error_ratio", "mean_latency_seconds")
DETECTORS = ("isolation_forest", "local_outlier_factor", "median_mad")
RECOVERY_DETECTOR = "isolation_forest_recovery"


def payment_recovery_blocker(payment, order, prediction):
    """Explain the first unmet requirement for a Payment restart."""
    dependency = order.get("dependencies", {}).get("payment-service", {})
    if payment["state"] != "ready" or order["state"] != "ready":
        return "fresh Payment and Order telemetry is required"
    if payment["requests"] < 3 or dependency.get("calls", 0) < 3:
        return "too few checkout requests to confirm a failure"
    if payment["server_error_ratio"] < 0.5 or dependency["failure_ratio"] < 0.5:
        return "Payment errors and failed checkout calls did not both reach 50%"
    if not prediction or not prediction["anomaly"]:
        return "Isolation Forest did not flag Payment"
    return None


def payment_recovery_signal(payment, order, prediction):
    return payment_recovery_blocker(payment, order, prediction) is None


def features(sample):
    return [sample[feature] for feature in FEATURES]


def recovery_severity(error_ratio, latency_seconds):
    """Project either reliability or latency degradation onto the upper tail."""
    return max(error_ratio / 0.05, latency_seconds / 0.20)


class DetectorSet:
    def __init__(self, samples):
        import numpy as np
        from sklearn.ensemble import IsolationForest
        from sklearn.neighbors import LocalOutlierFactor
        from sklearn.pipeline import make_pipeline
        from sklearn.preprocessing import RobustScaler

        baseline = np.array([features(sample) for sample in samples])
        if len(baseline) < 5:
            raise ValueError("Each service needs at least five non-idle training windows")
        self.median = np.median(baseline, axis=0)
        mad = np.median(np.abs(baseline - self.median), axis=0)
        # Small floors avoid alerts caused by timer noise or a zero-error baseline.
        self.scale = np.maximum(1.4826 * mad, [0.005, 0.005])
        self.models = {
            "isolation_forest": IsolationForest(contamination=0.05, random_state=42),
            "local_outlier_factor": make_pipeline(
                RobustScaler(),
                LocalOutlierFactor(n_neighbors=min(len(baseline) - 1, 20), novelty=True),
            ),
        }
        for model in self.models.values():
            model.fit(baseline)
        recovery_baseline = np.array([
            [recovery_severity(error_ratio, latency)] for error_ratio, latency in baseline
        ])
        self.recovery_model = IsolationForest(random_state=42)
        self.recovery_model.fit(recovery_baseline)
        self.recovery_upper_tail = float(np.quantile(recovery_baseline, 0.95))
        healthy_max = float(recovery_baseline.max())
        # A tree's score stops changing beyond its outermost split. Use the fitted
        # score at the high healthy edge, and disregard the lower tail.
        self.recovery_score_threshold = -float(self.recovery_model.score_samples(
            [[healthy_max]]
        )[0])

    def score(self, sample):
        import numpy as np

        values = np.array(features(sample))
        observations = {}
        for name, model in self.models.items():
            started = perf_counter_ns()
            score = -float(model.decision_function(values.reshape(1, -1))[0])
            observations[name] = {
                "score": score, "anomaly": score > 0,
                "scoring_microseconds": (perf_counter_ns() - started) / 1_000,
            }
        started = perf_counter_ns()
        score = float(np.max((values - self.median) / self.scale)) - 5
        observations["median_mad"] = {
            "score": score, "anomaly": score > 0,
            "scoring_microseconds": (perf_counter_ns() - started) / 1_000,
        }
        started = perf_counter_ns()
        severity = float(recovery_severity(*values))
        score = -float(self.recovery_model.score_samples([[severity]])[0])
        observations[RECOVERY_DETECTOR] = {
            "score": score,
            "threshold": self.recovery_score_threshold,
            "anomaly": severity > self.recovery_upper_tail and score >= self.recovery_score_threshold,
            "scoring_microseconds": (perf_counter_ns() - started) / 1_000,
        }
        return observations
