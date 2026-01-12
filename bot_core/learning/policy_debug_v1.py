from __future__ import annotations


def bump_reason(counter: dict, reason: str):
    key = reason.split("|")[0].strip() if reason else "UNKNOWN"
    counter[key] = counter.get(key, 0) + 1
    return counter
