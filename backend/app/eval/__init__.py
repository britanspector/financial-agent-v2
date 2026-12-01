"""CNT+RED evaluation engine for Financial Agent V2."""

from app.eval.judge import apply_funnel, evaluate_case
from app.eval.metrics import compute_cohen_kappa, compute_metrics

__all__ = ["apply_funnel", "compute_cohen_kappa", "compute_metrics", "evaluate_case", "run_evaluation"]


def __getattr__(name: str):
    if name == "run_evaluation":
        from app.eval.runner import run_evaluation

        return run_evaluation
    raise AttributeError(name)
