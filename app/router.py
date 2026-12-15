"""Weighted canary routing across model versions.

The pick is a stable hash of the request id, so a retried request lands
on the same version it started on, while traffic overall splits by the
configured weights.
"""
from __future__ import annotations

import hashlib


def pick_version(request_id: str, weights: dict[str, int]) -> str:
    if not weights:
        raise ValueError("weights must not be empty")
    total = sum(weights.values())
    if total <= 0:
        raise ValueError("weights must sum to a positive number")
    bucket = int(hashlib.sha256(request_id.encode()).hexdigest(), 16) % total
    cumulative = 0
    for version in sorted(weights):  # sorted: deterministic regardless of dict order
        cumulative += weights[version]
        if bucket < cumulative:
            return version
    return sorted(weights)[-1]  # unreachable; keeps type checkers honest
