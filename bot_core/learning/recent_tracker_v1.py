from __future__ import annotations

from typing import Dict


def update_recent(summary: Dict, reason: str) -> Dict:
    """
    Maintain recent streaks in summary["recent"].
    - sl_streak: consecutive SL count
    """
    if summary is None:
        summary = {}

    recent = summary.get("recent") or {}
    sl_streak = int(recent.get("sl_streak", 0) or 0)

    if reason == "SL":
        sl_streak += 1
    else:
        sl_streak = 0

    recent["sl_streak"] = sl_streak
    summary["recent"] = recent
    return summary
