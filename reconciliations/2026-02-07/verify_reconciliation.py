#!/usr/bin/env python3
"""Deterministically verify the 2026-02-07 Arbitrum reconciliation.

Local checks validate the committed artifact inventory and recompute funding and
conversion summaries in integer base units. Chain checks are pinned to the committed
block and recompute the five payout buckets from TicketBroker logs and recorded native
transaction hashes. The JSON output intentionally omits run times, moving chain-tip
values, RPC URLs, and transport error text.

Exit codes: 0=passed, 1=accounting mismatch, 2=data unavailable, 3=both, 4=internal error.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation, getcontext
from pathlib import Path
from typing import Any, Mapping, Sequence

getcontext().prec = 100

RECONCILIATION_ID = "2026-02-07"
EXPECTED_HEADLINE_WEI = 7_121_233_416_509_247_549
EXPECTED_MANIFEST_SHA256 = "fe673a66181dca79f21a8c2e39c1e868f412dc1effbe98dbd83ca1b31264d3e4"
PAYOUT_BUCKETS = (
    "phase1+2_ticket_eth",
    "manual_ticket_eth",
    "dec31_ticket_eth",
    "jan22_ticket_eth",
    "phase3_transfer_eth",
)
EXPECTED_MANIFEST_FILES = {
    "computed_totals.json",
    "inputs/legacy_2025-11-05/eth_payouts_0x04e334ff13c71488094e24f4fab53a8fafe2f9bb.csv",
    "inputs/legacy_2025-11-05/lpt_conversion_transactions.json",
    "inputs/legacy_2025-11-05/phase3_treasury_disbursements.json",
    "inputs/legacy_2025-11-05/safe_wallet_eth_transfers.csv",
    "inputs/legacy_2025-11-05/safe_wallet_lpt_transfers.csv",
    "inputs/legacy_2025-11-05/testing_wallet_returns.csv",
    "inputs/phase3_direct_eth_transfers_txhashes.csv",
    "inputs/reconciliation_sources.json",
    "legacy_funding_and_conversions_summary.json",
    "legacy_funding_flows.csv",
    "lpt_conversions_onchain.csv",
    "onchain_snapshot.json",
    "usdc_verification_summary.json",
    "verification_summary.json",
}

EXIT_OK = 0
EXIT_ACCOUNTING_MISMATCH = 1
EXIT_DATA_UNAVAILABLE = 2
EXIT_BOTH = 3
EXIT_INTERNAL_ERROR = 4

ADDRESS_RE = re.compile(r"0x[0-9a-f]{40}\Z")
HASH_RE = re.compile(r"0x[0-9a-f]{64}\Z")
_MISSING = object()


class DuplicateJsonKey(ValueError):
    pass


class DataUnavailable(RuntimeError):
    def __init__(self, code: str, subject: str) -> None:
        super().__init__(code)
        self.code = code
        self.subject = subject


class RpcMethodError(RuntimeError):
    def __init__(self, method: str, message: str) -> None:
        super().__init__(method)
        self.method = method
        self.message = message


class Findings:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def add(
        self,
        category: str,
        check: str,
        code: str,
        subject: str,
        *,
        expected: Any = _MISSING,
        actual: Any = _MISSING,
    ) -> None:
        item = {"category": category, "check": check, "code": code, "subject": subject}
        if expected is not _MISSING:
            item["expected"] = expected
        if actual is not _MISSING:
            item["actual"] = actual
        self.items.append(item)

    def mismatch(
        self,
        check: str,
        code: str,
        subject: str,
        *,
        expected: Any = _MISSING,
        actual: Any = _MISSING,
    ) -> None:
        self.add(
            "accounting_mismatch",
            check,
            code,
            subject,
            expected=expected,
            actual=actual,
        )

    def unavailable(self, error: DataUnavailable) -> None:
        self.add("data_unavailable", "chain_evidence", error.code, error.subject)

    def has(self, category: str, check: str | None = None) -> bool:
        return any(
            item["category"] == category and (check is None or item["check"] == check)
            for item in self.items
        )

    def count(self, category: str) -> int:
        return sum(item["category"] == category for item in self.items)

    def sorted(self) -> list[dict[str, Any]]:
        return sorted(
            self.items,
            key=lambda item: (
                item["category"],
                item["check"],
                item["code"],
                item["subject"],
                json.dumps(item.get("expected"), sort_keys=True),
                json.dumps(item.get("actual"), sort_keys=True),
            ),
        )


def _object_no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateJsonKey(key)
        result[key] = value
    return result


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_object_no_duplicates)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _parse_raw_int(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("boolean integer")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and re.fullmatch(r"0|[1-9][0-9]*", value):
        parsed = int(value)
    else:
        raise ValueError("invalid integer")
    if parsed < 0:
        raise ValueError("negative integer")
    return parsed


def _parse_units(value: Any, decimals: int) -> int:
    if not isinstance(value, str):
        raise ValueError("decimal must be a string")
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("invalid decimal") from exc
    if not number.is_finite() or number < 0:
        raise ValueError("invalid decimal")
    scaled = number * (Decimal(10) ** decimals)
    if scaled != scaled.to_integral_value():
        raise ValueError("fraction exceeds asset precision")
    return int(scaled)


def _format_units(value: int, decimals: int, *, fixed: bool = False) -> str:
    whole, fraction = divmod(value, 10**decimals)
    if decimals == 0:
        return str(whole)
    text = f"{fraction:0{decimals}d}"
    if not fixed:
        text = text.rstrip("0")
        if not text:
            return str(whole)
    return f"{whole}.{text}"


def _expect(
    findings: Findings,
    check: str,
    subject: str,
    expected: Any,
    actual: Any,
    code: str = "value_mismatch",
) -> bool:
    if expected == actual:
        return True
    findings.mismatch(check, code, subject, expected=expected, actual=actual)
    return False


def _parse_failure(findings: Findings, subject: str, error: Exception) -> None:
    findings.mismatch(
        "artifact_accounting",
        "artifact_parse_error",
        subject,
        actual=type(error).__name__,
    )


def _valid_address(value: Any) -> bool:
    return isinstance(value, str) and ADDRESS_RE.fullmatch(value) is not None


def _valid_hash(value: Any) -> bool:
    return isinstance(value, str) and HASH_RE.fullmatch(value) is not None


def _hex_quantity(value: Any, subject: str) -> int:
    if not isinstance(value, str) or re.fullmatch(r"0x(?:0|[1-9a-fA-F][0-9a-fA-F]*)", value) is None:
        raise DataUnavailable("malformed_rpc_response", subject)
    return int(value, 16)


def _hex_data(value: Any, subject: str) -> int:
    if not isinstance(value, str) or re.fullmatch(r"0x[0-9a-fA-F]+", value) is None:
        raise DataUnavailable("malformed_rpc_response", subject)
    return int(value, 16)


def _verify_manifest(base: Path, findings: Findings) -> None:
    path = base / "reconciliation_manifest.json"
    if not path.is_file():
        findings.mismatch("input_integrity", "manifest_missing", path.name)
        return
    _expect(
        findings,
        "input_integrity",
        "reconciliation_manifest.json:sha256",
        EXPECTED_MANIFEST_SHA256,
        _sha256(path),
        "manifest_sha256_mismatch",
    )
    try:
        manifest = _load_json(path)
        if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
            raise ValueError("invalid manifest")
        _expect(findings, "input_integrity", "manifest:schema_version", 1, manifest.get("schema_version"))
        _expect(findings, "input_integrity", "manifest:reconciliation", RECONCILIATION_ID, manifest.get("reconciliation"))
        _expect(
            findings,
            "input_integrity",
            "manifest:headline_total_wei",
            str(EXPECTED_HEADLINE_WEI),
            str(_parse_raw_int(manifest.get("headline_total_wei"))),
        )
        files = manifest["files"]
        names = set(files)
        for name in sorted(EXPECTED_MANIFEST_FILES - names):
            findings.mismatch("input_integrity", "manifest_entry_missing", name)
        for name in sorted(names - EXPECTED_MANIFEST_FILES):
            findings.mismatch("input_integrity", "manifest_entry_unexpected", name)
        for name in sorted(names & EXPECTED_MANIFEST_FILES):
            expected = files[name]
            artifact = base / name
            if not isinstance(expected, str) or re.fullmatch(r"[0-9a-f]{64}", expected) is None:
                findings.mismatch("input_integrity", "invalid_manifest_sha256", name, actual=expected)
            elif not artifact.is_file():
                findings.mismatch("input_integrity", "committed_artifact_missing", name)
            else:
                _expect(
                    findings,
                    "input_integrity",
                    name,
                    expected,
                    _sha256(artifact),
                    "committed_artifact_sha256_mismatch",
                )
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        _parse_failure(findings, "reconciliation_manifest.json", exc)


def _verify_totals(base: Path, findings: Findings) -> tuple[dict[str, Any], dict[str, int]]:
    data = _load_json(base / "computed_totals.json")
    if not isinstance(data, dict):
        raise ValueError("totals root")
    required = set(PAYOUT_BUCKETS) | {"total_eth"}
    for key in sorted(required - set(data)):
        findings.mismatch("artifact_accounting", "total_field_missing", f"computed_totals.json:{key}")
    for key in sorted(set(data) - required):
        findings.mismatch("artifact_accounting", "total_field_unexpected", f"computed_totals.json:{key}")
    values = {key: _parse_units(data[key], 18) for key in (*PAYOUT_BUCKETS, "total_eth")}
    bucket_sum = sum(values[key] for key in PAYOUT_BUCKETS)
    _expect(
        findings,
        "artifact_accounting",
        "computed_totals.json:total_eth",
        str(bucket_sum),
        str(values["total_eth"]),
        "bucket_sum_mismatch",
    )
    _expect(
        findings,
        "artifact_accounting",
        "computed_totals.json:headline_total_wei",
        str(EXPECTED_HEADLINE_WEI),
        str(values["total_eth"]),
        "headline_total_mismatch",
    )
    public = {
        "buckets": {
            key: {
                "amount_eth": _format_units(values[key], 18, fixed=True),
                "amount_wei": str(values[key]),
            }
            for key in PAYOUT_BUCKETS
        },
        "total_eth": _format_units(values["total_eth"], 18, fixed=True),
        "total_wei": str(values["total_eth"]),
    }
    return public, values


FUNDING_KIND_TO_TOTAL = {
    "testing_wallet_return": ("ETH", "eth_testing_wallet_returns"),
    "safe_exec_eth_transfer": ("ETH", "eth_safe_exec_transfers"),
    "safe_lpt_transfer": ("LPT", "lpt_safe_transfers"),
    "treasury_eth_disbursement": ("ETH", "eth_treasury_disbursements"),
}


def _verify_funding(base: Path, summary: Mapping[str, Any], findings: Findings) -> dict[str, Any]:
    path = base / "legacy_funding_flows.csv"
    totals = {key: 0 for _asset, key in FUNDING_KIND_TO_TOTAL.values()}
    seen: set[tuple[str, str]] = set()
    count = 0
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        required = {"chain", "kind", "tx_hash", "asset", "amount_raw", "decimals", "amount", "status"}
        if not required.issubset(reader.fieldnames or []):
            raise ValueError("funding headers")
        for line, row in enumerate(reader, start=2):
            subject = f"legacy_funding_flows.csv:{line}"
            kind = row["kind"]
            if kind not in FUNDING_KIND_TO_TOTAL:
                raise ValueError("funding kind")
            asset, total_key = FUNDING_KIND_TO_TOTAL[kind]
            raw = _parse_raw_int(row["amount_raw"])
            decimals = _parse_raw_int(row["decimals"])
            if not _valid_hash(row["tx_hash"]):
                raise ValueError("funding tx hash")
            identity = (kind, row["tx_hash"])
            if identity in seen:
                findings.mismatch("artifact_accounting", "duplicate_record", subject)
            seen.add(identity)
            _expect(findings, "artifact_accounting", f"{subject}:chain", "arbitrum-one", row["chain"])
            _expect(findings, "artifact_accounting", f"{subject}:asset", asset, row["asset"])
            _expect(findings, "artifact_accounting", f"{subject}:decimals", 18, decimals)
            _expect(
                findings,
                "artifact_accounting",
                f"{subject}:amount_raw",
                str(raw),
                str(_parse_units(row["amount"], decimals)),
                "raw_decimal_mismatch",
            )
            _expect(findings, "artifact_accounting", f"{subject}:status", "success", row["status"])
            totals[total_key] += raw
            count += 1
    section = summary["funding_flows"]
    _expect(
        findings,
        "artifact_accounting",
        "legacy_summary:funding_flows:row_count",
        count,
        section.get("row_count"),
        "summary_row_count_mismatch",
    )
    for key, raw in totals.items():
        _expect(
            findings,
            "artifact_accounting",
            f"legacy_summary:funding_flows:{key}",
            str(raw),
            str(_parse_units(section.get(key), 18)),
            "summary_total_mismatch",
        )
    return {"row_count": count, **{key: _format_units(raw, 18) for key, raw in totals.items()}}


CONVERSION_FIELDS = {
    "lpt_out": (18, "lpt_out_total"),
    "usdc_in": (6, "usdc_in_total"),
    "weth_gross_in": (18, "weth_gross_in_total"),
    "weth_burn": (18, "weth_burn_total"),
    "weth_other_out": (18, "weth_other_out_total"),
}


def _verify_conversions(base: Path, summary: Mapping[str, Any], findings: Findings) -> dict[str, Any]:
    totals = {key: 0 for key in CONVERSION_FIELDS}
    seen: set[str] = set()
    count = 0
    with (base / "lpt_conversions_onchain.csv").open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        required = {"tx_hash", "conversion_type", "status", *CONVERSION_FIELDS}
        if not required.issubset(reader.fieldnames or []):
            raise ValueError("conversion headers")
        for line, row in enumerate(reader, start=2):
            subject = f"lpt_conversions_onchain.csv:{line}"
            tx_hash = row["tx_hash"]
            if not _valid_hash(tx_hash):
                raise ValueError("conversion tx hash")
            if tx_hash in seen:
                findings.mismatch("artifact_accounting", "duplicate_record", subject)
            seen.add(tx_hash)
            values = {key: _parse_units(row[key], decimals) for key, (decimals, _total) in CONVERSION_FIELDS.items()}
            for key, raw in values.items():
                totals[key] += raw
            _expect(
                findings,
                "artifact_accounting",
                f"{subject}:weth_flow",
                str(values["weth_gross_in"]),
                str(values["weth_burn"] + values["weth_other_out"]),
                "weth_flow_does_not_balance",
            )
            conversion_type = row["conversion_type"]
            if conversion_type == "LPT_to_ETH_like":
                _expect(findings, "artifact_accounting", f"{subject}:usdc_in", 0, values["usdc_in"], "conversion_type_mismatch")
            elif conversion_type == "LPT_to_USDC":
                if values["usdc_in"] <= 0 or values["weth_burn"] != 0:
                    findings.mismatch("artifact_accounting", "conversion_type_mismatch", subject)
            else:
                findings.mismatch("artifact_accounting", "conversion_type_mismatch", subject, actual=conversion_type)
            _expect(findings, "artifact_accounting", f"{subject}:status", "success", row["status"])
            count += 1
    section = summary["lpt_conversions"]
    _expect(
        findings,
        "artifact_accounting",
        "legacy_summary:lpt_conversions:row_count",
        count,
        section.get("row_count"),
        "summary_row_count_mismatch",
    )
    public: dict[str, Any] = {"row_count": count}
    for field, (decimals, total_name) in CONVERSION_FIELDS.items():
        _expect(
            findings,
            "artifact_accounting",
            f"legacy_summary:lpt_conversions:{total_name}",
            str(totals[field]),
            str(_parse_units(section.get(total_name), decimals)),
            "summary_total_mismatch",
        )
        public[total_name] = _format_units(totals[field], decimals)
    return public


def _verify_snapshot(base: Path, findings: Findings) -> dict[str, Any]:
    data = _load_json(base / "onchain_snapshot.json")
    if not isinstance(data, dict):
        raise ValueError("snapshot root")
    chain_id = _parse_raw_int(data.get("chain_id"))
    block_number = _parse_raw_int(data.get("block_number"))
    block_hash = data.get("block_hash")
    if not _valid_hash(block_hash):
        raise ValueError("snapshot hash")
    timestamp = data.get("block_timestamp_utc")
    if not isinstance(timestamp, str):
        raise ValueError("snapshot timestamp")
    datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ")
    _expect(findings, "snapshot", "snapshot:chain", "arbitrum-one", data.get("chain"))
    _expect(findings, "snapshot", "snapshot:timestamp", data.get("as_of_utc"), timestamp, "snapshot_timestamp_mismatch")
    eth = data.get("wallet_balances_eth")
    wei = data.get("wallet_balances_wei")
    if not isinstance(eth, dict) or not isinstance(wei, dict):
        raise ValueError("snapshot balances")
    _expect(findings, "snapshot", "snapshot:wallet_keys", sorted(eth), sorted(wei), "balance_key_mismatch")
    balances = {}
    for address in sorted(set(eth) & set(wei)):
        if not _valid_address(address):
            raise ValueError("snapshot address")
        raw = _parse_raw_int(wei[address])
        _expect(
            findings,
            "snapshot",
            f"snapshot:wallet:{address}",
            str(raw),
            str(_parse_units(eth[address], 18)),
            "raw_decimal_mismatch",
        )
        balances[address] = {
            "amount_eth": _format_units(raw, 18, fixed=True),
            "amount_wei": str(raw),
        }
    return {
        "as_of_utc": timestamp,
        "block_hash": block_hash,
        "block_number": block_number,
        "chain": data.get("chain"),
        "chain_id": chain_id,
        "wallet_balances": balances,
    }


def _verify_sources(base: Path, snapshot: Mapping[str, Any], findings: Findings) -> dict[str, Any]:
    data = _load_json(base / "inputs/reconciliation_sources.json")
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError("sources root")
    chain_id = _parse_raw_int(data.get("chain_id"))
    _expect(findings, "artifact_accounting", "sources:chain", "arbitrum-one", data.get("chain"))
    _expect(findings, "artifact_accounting", "sources:chain_id", snapshot["chain_id"], chain_id)
    contracts = data.get("contracts")
    event = data.get("ticketbroker_event")
    if not isinstance(contracts, dict) or not _valid_address(contracts.get("ticketbroker")):
        raise ValueError("ticketbroker contract")
    if not isinstance(event, dict) or not _valid_hash(event.get("topic0")):
        raise ValueError("ticketbroker topic")
    raw_buckets = data.get("payout_buckets")
    if not isinstance(raw_buckets, list):
        raise ValueError("payout buckets")
    buckets: dict[str, dict[str, Any]] = {}
    for raw in raw_buckets:
        if not isinstance(raw, dict):
            raise ValueError("payout bucket")
        name = raw.get("name")
        source = raw.get("source")
        sender = raw.get("sender")
        if name not in PAYOUT_BUCKETS or name in buckets:
            raise ValueError("payout bucket name")
        if source not in {"ticketbroker_logs", "ticketbroker_receipts", "native_transactions"}:
            raise ValueError("payout source")
        if not _valid_address(sender):
            raise ValueError("payout sender")
        bucket = {
            "name": name,
            "source": source,
            "sender": sender,
            "expected_record_count": _parse_raw_int(raw.get("expected_record_count")),
        }
        if source == "ticketbroker_logs":
            bucket["from_block"] = _parse_raw_int(raw.get("from_block"))
        elif source == "ticketbroker_receipts":
            txs = raw.get("transactions")
            if not isinstance(txs, list) or not txs or any(not _valid_hash(tx) for tx in txs):
                raise ValueError("ticket transactions")
            bucket["transactions"] = txs
        else:
            txs = []
            with (base / "inputs/phase3_direct_eth_transfers_txhashes.csv").open(encoding="utf-8", newline="") as handle:
                reader = csv.DictReader(handle)
                if reader.fieldnames != ["tx_hash"]:
                    raise ValueError("native tx headers")
                txs = [row["tx_hash"] for row in reader]
            if any(not _valid_hash(tx) for tx in txs):
                raise ValueError("native tx hash")
            if len(set(txs)) != len(txs):
                findings.mismatch("artifact_accounting", "duplicate_transaction", "phase3 transaction list")
            _expect(
                findings,
                "artifact_accounting",
                f"sources:{name}:record_count",
                bucket["expected_record_count"],
                len(txs),
                "record_count_mismatch",
            )
            bucket["transactions"] = txs
        buckets[name] = bucket
    if set(buckets) != set(PAYOUT_BUCKETS):
        raise ValueError("missing payout bucket")
    return {
        "chain_id": chain_id,
        "ticketbroker": contracts["ticketbroker"],
        "topic0": event["topic0"],
        "buckets": buckets,
    }


class RpcClient:
    def __init__(self, url: str, *, timeout: float = 30.0, retries: int = 3) -> None:
        self.url = url
        self.timeout = timeout
        self.retries = max(1, retries)

    def _post(self, payload: Any, subject: str) -> Any:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        for attempt in range(self.retries):
            request = urllib.request.Request(
                self.url,
                data=encoded,
                headers={"content-type": "application/json", "user-agent": "embody-audit-verifier/1"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    return json.loads(response.read())
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
                if attempt + 1 < self.retries:
                    time.sleep(min(2**attempt, 4))
        raise DataUnavailable("rpc_transport_unavailable", subject)

    def call(self, method: str, params: Sequence[Any]) -> Any:
        response = self._post({"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)}, method)
        if not isinstance(response, dict) or "result" not in response and "error" not in response:
            raise DataUnavailable("malformed_rpc_response", method)
        if "error" in response:
            error = response["error"]
            message = str(error.get("message", "")) if isinstance(error, dict) else ""
            raise RpcMethodError(method, message)
        return response["result"]

    def batch(self, calls: Sequence[tuple[str, Sequence[Any], str]]) -> list[Any]:
        payload = [
            {"jsonrpc": "2.0", "id": index, "method": method, "params": list(params)}
            for index, (method, params, _subject) in enumerate(calls, start=1)
        ]
        response = self._post(payload, "rpc_batch")
        if not isinstance(response, list):
            raise DataUnavailable("malformed_rpc_response", "rpc_batch")
        by_id = {item.get("id"): item for item in response if isinstance(item, dict)}
        results = []
        for index, (_method, _params, subject) in enumerate(calls, start=1):
            item = by_id.get(index)
            if not isinstance(item, dict):
                raise DataUnavailable("rpc_batch_item_missing", subject)
            if "error" in item:
                raise DataUnavailable("rpc_method_unavailable", subject)
            if "result" not in item:
                raise DataUnavailable("malformed_rpc_response", subject)
            results.append(item["result"])
        return results


def _rpc(client: RpcClient, method: str, params: Sequence[Any], subject: str) -> Any:
    try:
        return client.call(method, params)
    except RpcMethodError as exc:
        raise DataUnavailable("rpc_method_unavailable", subject) from exc


def _topic_address(address: str) -> str:
    return "0x" + ("0" * 24) + address[2:]


def _topic_to_address(topic: Any, subject: str) -> str:
    if not isinstance(topic, str) or re.fullmatch(r"0x[0-9a-fA-F]{64}", topic) is None:
        raise DataUnavailable("malformed_rpc_response", subject)
    return "0x" + topic[-40:].lower()


def _receipt_ok(receipt: Mapping[str, Any], subject: str) -> bool:
    return _hex_quantity(receipt.get("status"), f"{subject}:status") == 1


def _ticket_events(receipt: Mapping[str, Any], ticketbroker: str, topic0: str, subject: str) -> list[tuple[str, int]]:
    logs = receipt.get("logs")
    if not isinstance(logs, list):
        raise DataUnavailable("malformed_rpc_response", f"{subject}:logs")
    events = []
    for index, log in enumerate(logs):
        if not isinstance(log, dict):
            raise DataUnavailable("malformed_rpc_response", f"{subject}:log:{index}")
        topics = log.get("topics")
        if str(log.get("address", "")).lower() != ticketbroker:
            continue
        if not isinstance(topics, list) or not topics or str(topics[0]).lower() != topic0:
            continue
        if len(topics) < 3:
            raise DataUnavailable("malformed_rpc_response", f"{subject}:log:{index}:topics")
        events.append(
            (
                _topic_to_address(topics[1], f"{subject}:log:{index}:sender"),
                _hex_data(log.get("data"), f"{subject}:log:{index}:data"),
            )
        )
    return events


def _fetch_transactions(
    client: RpcClient, hashes: Sequence[str]
) -> tuple[dict[str, Mapping[str, Any]], dict[str, Mapping[str, Any]]]:
    transactions: dict[str, Mapping[str, Any]] = {}
    receipts: dict[str, Mapping[str, Any]] = {}
    for start in range(0, len(hashes), 75):
        chunk = hashes[start : start + 75]
        calls = []
        for tx_hash in chunk:
            calls.extend(
                [
                    ("eth_getTransactionByHash", [tx_hash], f"transaction:{tx_hash}"),
                    ("eth_getTransactionReceipt", [tx_hash], f"receipt:{tx_hash}"),
                ]
            )
        results = client.batch(calls)
        for index, tx_hash in enumerate(chunk):
            tx, receipt = results[index * 2 : index * 2 + 2]
            if tx is None:
                raise DataUnavailable("transaction_unavailable", tx_hash)
            if receipt is None:
                raise DataUnavailable("receipt_unavailable", tx_hash)
            if not isinstance(tx, dict) or not isinstance(receipt, dict):
                raise DataUnavailable("malformed_rpc_response", tx_hash)
            transactions[tx_hash], receipts[tx_hash] = tx, receipt
    return transactions, receipts


def _validate_transaction(
    tx_hash: str,
    tx: Mapping[str, Any],
    receipt: Mapping[str, Any],
    snapshot_block: int,
    findings: Findings,
) -> None:
    check = "chain_evidence"
    _expect(findings, check, f"transaction:{tx_hash}:hash", tx_hash, str(tx.get("hash", "")).lower(), "chain_value_mismatch")
    _expect(
        findings,
        check,
        f"receipt:{tx_hash}:hash",
        tx_hash,
        str(receipt.get("transactionHash", "")).lower(),
        "chain_value_mismatch",
    )
    tx_block = _hex_quantity(tx.get("blockNumber"), f"transaction:{tx_hash}:blockNumber")
    receipt_block = _hex_quantity(receipt.get("blockNumber"), f"receipt:{tx_hash}:blockNumber")
    _expect(findings, check, f"transaction:{tx_hash}:receipt_block", tx_block, receipt_block, "chain_value_mismatch")
    if tx_block > snapshot_block:
        findings.mismatch(
            check,
            "transaction_after_snapshot",
            f"transaction:{tx_hash}",
            expected=f"<= {snapshot_block}",
            actual=tx_block,
        )
    _expect(findings, check, f"receipt:{tx_hash}:status", True, _receipt_ok(receipt, f"receipt:{tx_hash}"), "chain_value_mismatch")


def _fetch_ticket_logs(
    client: RpcClient,
    bucket: Mapping[str, Any],
    ticketbroker: str,
    topic0: str,
    snapshot_block: int,
    chunk_size: int,
) -> list[Mapping[str, Any]]:
    current = bucket["from_block"]
    chunk_size = max(1, chunk_size)
    output = []
    while current <= snapshot_block:
        high = min(current + chunk_size - 1, snapshot_block)
        params = [
            {
                "address": ticketbroker,
                "fromBlock": hex(current),
                "toBlock": hex(high),
                "topics": [topic0, _topic_address(bucket["sender"])],
            }
        ]
        try:
            result = client.call("eth_getLogs", params)
        except RpcMethodError as exc:
            markers = ("limit", "range", "response size", "more than", "too large", "query returned")
            if any(marker in exc.message.lower() for marker in markers) and chunk_size > 10_000:
                chunk_size = max(10_000, chunk_size // 2)
                continue
            raise DataUnavailable("rpc_method_unavailable", "ticketbroker_logs") from exc
        if not isinstance(result, list) or any(not isinstance(log, dict) for log in result):
            raise DataUnavailable("malformed_rpc_response", "ticketbroker_logs")
        output.extend(result)
        current = high + 1
    return output


def _verify_chain(
    client: RpcClient,
    snapshot: Mapping[str, Any],
    sources: Mapping[str, Any],
    expected: Mapping[str, int],
    findings: Findings,
    log_chunk_size: int,
) -> dict[str, Any]:
    chain_id = _hex_quantity(_rpc(client, "eth_chainId", [], "chain_id"), "chain_id")
    if not _expect(findings, "chain_evidence", "chain_id", snapshot["chain_id"], chain_id, "chain_id_mismatch"):
        return {}
    block_number = snapshot["block_number"]
    block = _rpc(client, "eth_getBlockByNumber", [hex(block_number), False], f"block:{block_number}")
    if not isinstance(block, dict):
        raise DataUnavailable("snapshot_block_unavailable", str(block_number))
    actual_block = _hex_quantity(block.get("number"), "snapshot_block:number")
    actual_hash = str(block.get("hash", "")).lower()
    actual_timestamp = datetime.fromtimestamp(
        _hex_quantity(block.get("timestamp"), "snapshot_block:timestamp"), tz=UTC
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    _expect(findings, "chain_evidence", "snapshot_block:number", block_number, actual_block, "snapshot_block_mismatch")
    _expect(findings, "chain_evidence", "snapshot_block:hash", snapshot["block_hash"], actual_hash, "snapshot_block_mismatch")
    _expect(findings, "chain_evidence", "snapshot_block:timestamp", snapshot["as_of_utc"], actual_timestamp, "snapshot_block_mismatch")

    hashes = []
    for name in PAYOUT_BUCKETS:
        bucket = sources["buckets"][name]
        hashes.extend(bucket.get("transactions", []))
    hashes = list(dict.fromkeys(hashes))
    transactions, receipts = _fetch_transactions(client, hashes)
    buckets: dict[str, dict[str, Any]] = {}

    for name in PAYOUT_BUCKETS:
        bucket = sources["buckets"][name]
        total = 0
        records = 0
        tx_count = 0
        if bucket["source"] == "ticketbroker_logs":
            logs = _fetch_ticket_logs(
                client, bucket, sources["ticketbroker"], sources["topic0"], block_number, log_chunk_size
            )
            sortable = []
            for index, log in enumerate(logs):
                tx_hash = str(log.get("transactionHash", "")).lower()
                if not _valid_hash(tx_hash):
                    raise DataUnavailable("malformed_rpc_response", f"ticket_log:{index}:hash")
                sortable.append(
                    (
                        _hex_quantity(log.get("blockNumber"), f"ticket_log:{index}:block"),
                        tx_hash,
                        _hex_quantity(log.get("logIndex"), f"ticket_log:{index}:index"),
                        log,
                    )
                )
            seen = set()
            txs = set()
            for event_block, tx_hash, log_index, log in sorted(sortable, key=lambda item: item[:3]):
                identity = (tx_hash, log_index)
                if identity in seen:
                    findings.mismatch("chain_evidence", "duplicate_chain_record", f"ticket_log:{tx_hash}:{log_index}")
                    continue
                seen.add(identity)
                txs.add(tx_hash)
                topics = log.get("topics")
                if (
                    str(log.get("address", "")).lower() != sources["ticketbroker"]
                    or not isinstance(topics, list)
                    or not topics
                    or str(topics[0]).lower() != sources["topic0"]
                ):
                    findings.mismatch("chain_evidence", "chain_value_mismatch", f"ticket_log:{tx_hash}:{log_index}")
                    continue
                sender = _topic_to_address(topics[1], f"ticket_log:{tx_hash}:{log_index}:sender")
                if sender != bucket["sender"] or bool(log.get("removed", False)) or event_block > block_number:
                    findings.mismatch("chain_evidence", "chain_value_mismatch", f"ticket_log:{tx_hash}:{log_index}:metadata")
                    continue
                total += _hex_data(log.get("data"), f"ticket_log:{tx_hash}:{log_index}:data")
                records += 1
            tx_count = len(txs)
        elif bucket["source"] == "ticketbroker_receipts":
            tx_count = len(bucket["transactions"])
            for tx_hash in bucket["transactions"]:
                tx, receipt = transactions[tx_hash], receipts[tx_hash]
                _validate_transaction(tx_hash, tx, receipt, block_number, findings)
                for sender, amount in _ticket_events(
                    receipt, sources["ticketbroker"], sources["topic0"], f"receipt:{tx_hash}"
                ):
                    if sender != bucket["sender"]:
                        findings.mismatch(
                            "chain_evidence",
                            "chain_value_mismatch",
                            f"receipt:{tx_hash}:ticket_sender",
                            expected=bucket["sender"],
                            actual=sender,
                        )
                        continue
                    total += amount
                    records += 1
        else:
            tx_count = len(bucket["transactions"])
            for tx_hash in bucket["transactions"]:
                tx, receipt = transactions[tx_hash], receipts[tx_hash]
                _validate_transaction(tx_hash, tx, receipt, block_number, findings)
                _expect(
                    findings,
                    "chain_evidence",
                    f"transaction:{tx_hash}:from",
                    bucket["sender"],
                    str(tx.get("from", "")).lower(),
                    "chain_value_mismatch",
                )
                if not _valid_address(str(tx.get("to", "")).lower()):
                    findings.mismatch("chain_evidence", "chain_value_mismatch", f"transaction:{tx_hash}:to")
                total += _hex_quantity(tx.get("value"), f"transaction:{tx_hash}:value")
                records += 1
        _expect(
            findings,
            "chain_evidence",
            f"payout_bucket:{name}:record_count",
            bucket["expected_record_count"],
            records,
            "record_count_mismatch",
        )
        _expect(
            findings,
            "chain_evidence",
            f"payout_bucket:{name}:amount_wei",
            str(expected[name]),
            str(total),
            "bucket_total_mismatch",
        )
        buckets[name] = {
            "amount_eth": _format_units(total, 18, fixed=True),
            "amount_wei": str(total),
            "record_count": records,
            "transaction_count": tx_count,
        }
    headline = sum(int(buckets[name]["amount_wei"]) for name in PAYOUT_BUCKETS)
    _expect(
        findings,
        "chain_evidence",
        "payout_headline:total_wei",
        str(expected["total_eth"]),
        str(headline),
        "headline_total_mismatch",
    )
    _expect(
        findings,
        "chain_evidence",
        "payout_headline:required_total_wei",
        str(EXPECTED_HEADLINE_WEI),
        str(headline),
        "headline_total_mismatch",
    )
    return {
        "payouts": {
            "buckets": buckets,
            "total_eth": _format_units(headline, 18, fixed=True),
            "total_wei": str(headline),
        },
        "snapshot_block": {
            "hash": actual_hash,
            "number": actual_block,
            "timestamp_utc": actual_timestamp,
        },
    }


def _status(findings: Findings, local_only: bool) -> tuple[str, int]:
    if findings.has("verifier_error"):
        return "verifier_error", EXIT_INTERNAL_ERROR
    mismatch = findings.has("accounting_mismatch")
    unavailable = findings.has("data_unavailable")
    if mismatch and unavailable:
        return "accounting_mismatch_and_data_unavailable", EXIT_BOTH
    if mismatch:
        return "accounting_mismatch", EXIT_ACCOUNTING_MISMATCH
    if unavailable:
        return "data_unavailable", EXIT_DATA_UNAVAILABLE
    return ("local_checks_passed" if local_only else "verified"), EXIT_OK


def run_verification(
    base_dir: Path,
    *,
    client: RpcClient | None,
    local_only: bool = False,
    log_chunk_size: int = 10_000_000,
) -> tuple[dict[str, Any], int]:
    findings = Findings()
    recomputed = {
        "chain_evidence": None,
        "committed_payout_arithmetic": None,
        "funding_flows": None,
        "lpt_conversions": None,
        "snapshot": None,
    }
    checks = {
        "artifact_accounting": "not_run",
        "chain_evidence": "not_run",
        "input_integrity": "not_run",
        "snapshot": "not_run",
    }
    expected = snapshot = sources = None
    try:
        _verify_manifest(base_dir, findings)
        try:
            recomputed["committed_payout_arithmetic"], expected = _verify_totals(base_dir, findings)
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            _parse_failure(findings, "computed_totals.json", exc)
        try:
            summary = _load_json(base_dir / "legacy_funding_and_conversions_summary.json")
            if not isinstance(summary, dict):
                raise ValueError("legacy summary root")
            recomputed["funding_flows"] = _verify_funding(base_dir, summary, findings)
            recomputed["lpt_conversions"] = _verify_conversions(base_dir, summary, findings)
        except (OSError, ValueError, TypeError, KeyError, csv.Error, json.JSONDecodeError) as exc:
            _parse_failure(findings, "legacy funding/conversion artifacts", exc)
        try:
            snapshot = _verify_snapshot(base_dir, findings)
            recomputed["snapshot"] = snapshot
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            _parse_failure(findings, "onchain_snapshot.json", exc)
        if snapshot is not None:
            try:
                sources = _verify_sources(base_dir, snapshot, findings)
            except (OSError, ValueError, TypeError, KeyError, csv.Error, json.JSONDecodeError) as exc:
                _parse_failure(findings, "inputs/reconciliation_sources.json", exc)

        checks["input_integrity"] = "failed" if findings.has("accounting_mismatch", "input_integrity") else "passed"
        checks["artifact_accounting"] = "failed" if findings.has("accounting_mismatch", "artifact_accounting") else "passed"
        checks["snapshot"] = "failed" if snapshot is None or findings.has("accounting_mismatch", "snapshot") else "passed"
        local_mismatch = any(
            item["category"] == "accounting_mismatch" and item["check"] != "chain_evidence"
            for item in findings.items
        )
        if local_only:
            checks["chain_evidence"] = "not_requested"
        elif local_mismatch or expected is None or snapshot is None or sources is None:
            checks["chain_evidence"] = "not_run_due_to_artifact_mismatch"
        elif client is None:
            error = DataUnavailable("rpc_client_unavailable", "chain_evidence")
            findings.unavailable(error)
            checks["chain_evidence"] = "unavailable"
        else:
            try:
                recomputed["chain_evidence"] = _verify_chain(
                    client, snapshot, sources, expected, findings, log_chunk_size
                )
                checks["chain_evidence"] = (
                    "failed" if findings.has("accounting_mismatch", "chain_evidence") else "passed"
                )
            except DataUnavailable as exc:
                findings.unavailable(exc)
                checks["chain_evidence"] = "unavailable"
    except Exception as exc:  # noqa: BLE001 - guarantee a JSON report
        findings.add("verifier_error", "verifier", "internal_error", type(exc).__name__)

    status, exit_code = _status(findings, local_only)
    report = {
        "checks": checks,
        "exit_code": exit_code,
        "findings": findings.sorted(),
        "recomputed": recomputed,
        "reconciliation": RECONCILIATION_ID,
        "schema_version": 1,
        "status": status,
        "summary": {
            "accounting_mismatch_count": findings.count("accounting_mismatch"),
            "data_unavailable_count": findings.count("data_unavailable"),
            "verifier_error_count": findings.count("verifier_error"),
        },
    }
    return report, exit_code


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--rpc-url",
        default=os.environ.get("ARBITRUM_RPC_URL", "https://arb1.arbitrum.io/rpc"),
        help="Arbitrum JSON-RPC URL (or set ARBITRUM_RPC_URL)",
    )
    parser.add_argument("--rpc-timeout", type=float, default=30.0)
    parser.add_argument("--rpc-retries", type=int, default=3)
    parser.add_argument("--log-chunk-size", type=int, default=10_000_000)
    parser.add_argument(
        "--local-only",
        action="store_true",
        help="check artifacts without claiming chain evidence was rerun",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="findings path; '-' suppresses the file (JSON is always printed)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    base = Path(__file__).resolve().parent
    client = None if args.local_only else RpcClient(
        args.rpc_url, timeout=args.rpc_timeout, retries=args.rpc_retries
    )
    report, exit_code = run_verification(
        base,
        client=client,
        local_only=args.local_only,
        log_chunk_size=max(1, args.log_chunk_size),
    )
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output is None:
        _write(base / "verification_findings.recomputed.json", text)
    elif args.output != "-":
        _write(Path(args.output), text)
    sys.stdout.write(text)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
