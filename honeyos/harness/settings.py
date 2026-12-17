"""Default configuration for the harness layer.

Everything is off by default: the ordinary chat route never touches this
package, and no work session starts unless an entry point explicitly enables
it.  Budget caps are per lane and deliberately conservative; they are not a
new pricing model, only a ceiling that keeps an unattended run bounded.
"""

from __future__ import annotations

import os
from typing import Mapping

from honeyos.harness.accounting import BudgetCaps
from honeyos.harness.contracts import Lane
from honeyos.harness.store import default_harness_home

_TRUE = {"1", "true", "yes", "on"}


def _flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in _TRUE


def harness_enabled() -> bool:
    """Master switch for work sessions (ordinary chat is unaffected)."""

    return _flag("HONEYOS_HARNESS_ENABLED", False)


def dsh_enabled() -> bool:
    """Explicit opt-in for the upstream DeepSeek Harness adapter."""

    return _flag("HONEYOS_HARNESS_DSH", False)


def harness_base():
    override = os.environ.get("HONEYOS_HARNESS_HOME", "").strip()
    if override:
        from pathlib import Path

        return Path(override)
    return default_harness_home()


def lane_caps(env: Mapping[str, str] | None = None) -> dict[Lane, BudgetCaps]:
    """Per-lane ceilings.  The Honey lane cannot reach the user's ceiling."""

    source = os.environ if env is None else env

    def read(name: str, default: int) -> int:
        raw = str(source.get(name, "")).strip()
        if not raw:
            return default
        try:
            return max(0, int(raw))
        except ValueError:
            return default

    return {
        Lane.USER: BudgetCaps(
            max_requests=read("HONEYOS_HARNESS_USER_REQUESTS", 200),
            max_tokens=read("HONEYOS_HARNESS_USER_TOKENS", 1_000_000),
        ),
        Lane.HONEY: BudgetCaps(
            max_requests=read("HONEYOS_HARNESS_HONEY_REQUESTS", 40),
            max_tokens=read("HONEYOS_HARNESS_HONEY_TOKENS", 120_000),
        ),
        Lane.SHARED: BudgetCaps(
            max_requests=read("HONEYOS_HARNESS_SHARED_REQUESTS", 40),
            max_tokens=read("HONEYOS_HARNESS_SHARED_TOKENS", 120_000),
        ),
    }


__all__ = ["dsh_enabled", "harness_base", "harness_enabled", "lane_caps"]
