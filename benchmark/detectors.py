"""Compare detector predictions on the same live service windows."""

from time import perf_counter_ns

FEATURES = ("server_error_ratio", "mean_latency_seconds")
DETECTORS = ("isolation_forest", "local_outlier_factor", "median_mad")
RECOVERY_DETECTOR = "median_mad"


def payment_recovery_signal(payment, order, prediction):
    """Require a detector alert corroborated by failing Payment calls from Order."""
    dependency = order.get("dependencies", {}).get("payment-service", {})
    return (
        payment["state"] == order["state"] == "ready"
        and payment["requests"] >= 3
        and dependency.get("calls", 0) >= 3
        and bool(prediction and prediction["anomaly"])
        and payment["server_error_ratio"] >= 0.5
        and dependency["failure_ratio"] >= 0.5
    )


def features(sample):
    return [sample[feature] for feature in FEATURES]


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
        return observations
