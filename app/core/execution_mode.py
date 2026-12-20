"""Execution safeguards shared by broker selection and the order transport."""

import os
from pathlib import Path


def shadow_state_dir() -> Path:
    default = Path(__file__).resolve().parents[2] / "logs" / "shadow_state"
    return Path(os.getenv("SHADOW_STATE_DIR") or default)


def process_trade_mode() -> str:
    return (os.getenv("TRADE_MODE") or "PAPER").strip().upper()


def mixed_shadow(mode: str | None) -> bool:
    """A virtual subscription in a LIVE process can only reduce verified holdings."""
    return mode == "SHADOW" and process_trade_mode() == "LIVE"


def shadow_mode_conflict(runner_mode: str) -> bool:
    """A SHADOW deployment may only start virtual SHADOW account runners."""
    return process_trade_mode() == "SHADOW" and runner_mode.strip().upper() != "SHADOW"


def guard_broker_write(origin_mode: str | None = None) -> None:
    """Check even direct order calls that bypass the Hub, including protective exits."""
    if process_trade_mode() == "SHADOW" or (origin_mode or "").strip().upper() == "SHADOW":
        raise RuntimeError("SHADOW forbids real broker order operations")
