# Reconciliations

This folder contains dated on-chain reconciliation packets. Each packet is generated "as-of" a given date, but may cover a broader window of history (for example, the 2026-02-07 packet covers the incentive program from inception through 2026-02-07).

## 2026-02-07

- Report: `reconciliations/2026-02-07/report.md`
- Snapshot totals: `reconciliations/2026-02-07/computed_totals.json`
- Included artifacts:
  - Legacy funding + conversions: `reconciliations/2026-02-07/legacy_funding_flows.csv`, `reconciliations/2026-02-07/lpt_conversions_onchain.csv`
  - USDC verification summary: `reconciliations/2026-02-07/usdc_verification_summary.json`
  - Deterministic reconciliation verification: `reconciliations/2026-02-07/verify_reconciliation.py`
  - Payout verifier compatibility entry point: `reconciliations/2026-02-07/verify_payout_totals.py`
