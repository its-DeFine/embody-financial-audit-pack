#!/usr/bin/env python3
"""Compatibility entry point for the deterministic reconciliation verifier.

Historically this command only recomputed payout totals against the moving chain tip.
It now delegates to ``verify_reconciliation.py``, which pins reads to the committed
2026-02-07 block and emits categorized, machine-readable findings.
"""

from verify_reconciliation import main


if __name__ == "__main__":
    raise SystemExit(main())
