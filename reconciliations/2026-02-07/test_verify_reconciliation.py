#!/usr/bin/env python3
"""Offline regression tests for the dated reconciliation verifier."""

from __future__ import annotations

import csv
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Sequence

PACKET_DIR = Path(__file__).resolve().parent
if str(PACKET_DIR) not in sys.path:
    sys.path.insert(0, str(PACKET_DIR))

import verify_reconciliation as verifier  # noqa: E402


class UnavailableRpc:
    def call(self, method: str, params: Sequence[Any]) -> Any:
        del params
        raise verifier.DataUnavailable("rpc_transport_unavailable", method)


class WrongChainRpc:
    def call(self, method: str, params: Sequence[Any]) -> Any:
        del params
        if method == "eth_chainId":
            return "0x1"
        raise AssertionError(f"unexpected RPC call: {method}")


class ReconciliationVerifierTests(unittest.TestCase):
    def run_local(self, base_dir: Path) -> tuple[dict[str, Any], int]:
        return verifier.run_verification(base_dir, client=None, local_only=True)

    def copy_packet(self) -> tuple[tempfile.TemporaryDirectory[str], Path]:
        temporary = tempfile.TemporaryDirectory()
        destination = Path(temporary.name) / "2026-02-07"
        shutil.copytree(
            PACKET_DIR,
            destination,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.recomputed.json"),
        )
        return temporary, destination

    def test_exact_wei_conversion_preserves_headline(self) -> None:
        value = "7.121233416509247549"
        self.assertEqual(verifier._parse_units(value, 18), 7_121_233_416_509_247_549)
        self.assertEqual(
            verifier._format_units(7_121_233_416_509_247_549, 18, fixed=True),
            value,
        )
        with self.assertRaises(ValueError):
            verifier._parse_units("0.0000000000000000001", 18)

    def test_clean_local_report_is_byte_deterministic(self) -> None:
        first, first_exit = self.run_local(PACKET_DIR)
        second, second_exit = self.run_local(PACKET_DIR)
        self.assertEqual(first_exit, verifier.EXIT_OK)
        self.assertEqual(second_exit, verifier.EXIT_OK)
        self.assertEqual(first["status"], "local_checks_passed")
        self.assertEqual(first["findings"], [])
        self.assertEqual(
            first["recomputed"]["committed_payout_arithmetic"]["total_eth"],
            "7.121233416509247549",
        )
        self.assertEqual(
            json.dumps(first, sort_keys=True, separators=(",", ":")),
            json.dumps(second, sort_keys=True, separators=(",", ":")),
        )

    def test_changed_committed_total_is_an_accounting_mismatch(self) -> None:
        temporary, packet = self.copy_packet()
        self.addCleanup(temporary.cleanup)
        path = packet / "computed_totals.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["total_eth"] = "7.121233416509247548"
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

        report, exit_code = self.run_local(packet)
        self.assertEqual(exit_code, verifier.EXIT_ACCOUNTING_MISMATCH)
        self.assertEqual(report["status"], "accounting_mismatch")
        codes = {finding["code"] for finding in report["findings"]}
        self.assertIn("committed_artifact_sha256_mismatch", codes)
        self.assertIn("headline_total_mismatch", codes)

    def test_changed_conversion_row_is_an_accounting_mismatch(self) -> None:
        temporary, packet = self.copy_packet()
        self.addCleanup(temporary.cleanup)
        path = packet / "lpt_conversions_onchain.csv"
        with path.open(encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
            fieldnames = list(rows[0])
        rows[0]["weth_burn"] = "0.812415379468323990"
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

        report, exit_code = self.run_local(packet)
        self.assertEqual(exit_code, verifier.EXIT_ACCOUNTING_MISMATCH)
        codes = {finding["code"] for finding in report["findings"]}
        self.assertIn("committed_artifact_sha256_mismatch", codes)
        self.assertIn("weth_flow_does_not_balance", codes)
        self.assertIn("summary_total_mismatch", codes)

    def test_changed_snapshot_decimal_is_an_accounting_mismatch(self) -> None:
        temporary, packet = self.copy_packet()
        self.addCleanup(temporary.cleanup)
        path = packet / "onchain_snapshot.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        address = "0x04e334ff13c71488094e24f4fab53a8fafe2f9bb"
        data["wallet_balances_eth"][address] = "1.425869553552092144"
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

        report, exit_code = self.run_local(packet)
        self.assertEqual(exit_code, verifier.EXIT_ACCOUNTING_MISMATCH)
        codes = {finding["code"] for finding in report["findings"]}
        self.assertIn("committed_artifact_sha256_mismatch", codes)
        self.assertIn("raw_decimal_mismatch", codes)

    def test_rpc_failure_has_unavailable_data_exit(self) -> None:
        report, exit_code = verifier.run_verification(
            PACKET_DIR,
            client=UnavailableRpc(),  # type: ignore[arg-type]
            local_only=False,
        )
        self.assertEqual(exit_code, verifier.EXIT_DATA_UNAVAILABLE)
        self.assertEqual(report["status"], "data_unavailable")
        self.assertEqual(report["findings"][0]["category"], "data_unavailable")
        self.assertEqual(report["findings"][0]["code"], "rpc_transport_unavailable")

    def test_wrong_chain_is_an_accounting_mismatch_not_unavailable_data(self) -> None:
        report, exit_code = verifier.run_verification(
            PACKET_DIR,
            client=WrongChainRpc(),  # type: ignore[arg-type]
            local_only=False,
        )
        self.assertEqual(exit_code, verifier.EXIT_ACCOUNTING_MISMATCH)
        self.assertEqual(report["status"], "accounting_mismatch")
        self.assertEqual(report["findings"][0]["category"], "accounting_mismatch")
        self.assertEqual(report["findings"][0]["code"], "chain_id_mismatch")


if __name__ == "__main__":
    unittest.main()
