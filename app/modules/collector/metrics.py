"""History metrics. Pure functions, so they're trivially testable."""
from typing import Any, Dict, List


def compute_metrics(snapshots: List[Dict[str, Any]], min_observations: int) -> Dict[str, Any]:
    """`snapshots` sorted by observed_at ascending (already limited to the window).

    frequency = number of collection observations in the window (NOT search count).
    growth_pct = change between first and last traffic bucket seen in the window; only reported with enough
    observations. Traffic values are bucketed lower bounds, so growth is coarse and stepwise.
    """
    pts = [s["approx_traffic"] for s in snapshots if s.get("approx_traffic") is not None]
    out = {"frequency": len(snapshots), "growth_pct": None, "growth_status": "insufficient_data",
           "observations_with_traffic": len(pts)}
    if not pts:
        out["growth_status"] = "no_traffic_data"
    elif len(pts) >= min_observations and pts[0] > 0:
        out["growth_pct"] = round((pts[-1] - pts[0]) / pts[0] * 100, 1)
        out["growth_status"] = "ok"
    return out
