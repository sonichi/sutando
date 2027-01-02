#!/usr/bin/env python3
"""Stop hook: the turn that ends gets one of its owner's open asks (scripts/open_asks.py)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

try:
    import open_asks
    open_asks.hook()
except Exception as exc:  # noqa: BLE001 - a fault here must never hold a turn
    print(f"open-asks: not checked ({type(exc).__name__})", file=sys.stderr)
