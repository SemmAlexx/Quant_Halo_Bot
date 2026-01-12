from __future__ import annotations

from typing import Dict


def merge_recent(summary_from_analyzer: Dict, recent_local: Dict) -> Dict:
    if summary_from_analyzer is None:
        summary_from_analyzer = {}
    if recent_local:
        summary_from_analyzer["recent"] = recent_local
    return summary_from_analyzer
