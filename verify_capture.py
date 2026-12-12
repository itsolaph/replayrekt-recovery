"""Offline consistency check of the saved ReplayRekt Recovery evidence.

Standard library only, no network. Run: python verify_capture.py [DIRECTORY]

What a pass means: the saved files are internally consistent and match
case.json. The sha256 values are plain unkeyed digests, so anybody who edits a
report can recompute them. This script therefore recomputes the result from
per-row evidence instead of trusting stored totals. It does NOT authenticate
the capture: it cannot prove that the RPC providers, the server or the agent
really produced these bytes, nor that the chain data itself is right.
"""

import hashlib
import json
import re
import sys
from pathlib import Path

UNIT = 10**18
HASH = re.compile(r"0x[0-9a-f]{64}")
ADDRESS = re.compile(r"0x[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
WEI = re.compile(r"0|[1-9][0-9]{0,77}")
AMOUNT = re.compile(r"(0|[1-9][0-9]{0,59})(?:\.([0-9]{1,18}))?")
TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00")

# Canonical test-case amounts: case.json carries the first, the agent call overrides it.
CASE_CLAIM = "51000"
OVERRIDE_CLAIM = "102012"
REPORTS = (("recovery-51000.json", CASE_CLAIM), ("recovery-102012.json", OVERRIDE_CLAIM))
TRACE_IDENTITY = {"host": "Claude Code", "model": "claude-sonnet-5-5", "tool": "mcp__replayrekt__check_recovery"}

NETWORK = "Ethereum mainnet"
SCOPE = (
    "Gross top-level ETH sent between the specified addresses in the supplied transactions only. "
    "Not a net balance, attribution of intent, proof of restitution or complete incident total."
)
NODES = ["https://ethereum-rpc.publicnode.com", "https://ethereum.public.blockpi.network/v1/rpc/public"]
REPORT_KEYS = {
    "network",
    "scope",
    "recipient",
    "sender",
    "nodes",
    "claim_eth",
    "confirmed_subtotal_eth",
    "delta_eth",
    "verdict",
    "rows",
    "sha256",
}
FULL_ROW_KEYS = {"hash", "source", "block", "block_hash", "index", "time_utc", "sender", "recipient", "wei", "success", "decision"}
DUPLICATE_ROW_KEYS = {"hash", "source", "decision"}
TRACE_KEYS = {"host", "model", "tool", "arguments", "response"}
TRACE_OPTIONAL = {"editorial_answer"}  # free text written by the model, never verified
CASE_KEYS = {"recipient", "sender", "claim_eth", "hashes"}


class VerificationError(Exception):
    """The evidence is inconsistent. The message names the first failed check."""


def require(condition, message):
    if not condition:
        raise VerificationError(message)


def _no_duplicates(pairs):
    keys = [key for key, _ in pairs]
    require(len(keys) == len(set(keys)), "duplicate JSON key")
    return dict(pairs)


def _no_constant(name):
    raise VerificationError(f"non-standard JSON constant {name}")


def load(path):
    try:
        text = Path(path).read_text(encoding="utf-8")
        return json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_no_constant)
    except (OSError, ValueError) as exc:
        raise VerificationError(f"cannot read {Path(path).name}: {exc}") from exc


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def checksum(report):
    return hashlib.sha256(canonical({k: v for k, v in report.items() if k != "sha256"})).hexdigest()


def parse_amount(text):
    """Strict decimal ETH string to integer wei."""
    require(isinstance(text, str), "amount is not a string")
    match = AMOUNT.fullmatch(text)
    require(match is not None, f"invalid ETH amount {text!r}")
    return int(match[1]) * UNIT + int((match[2] or "").ljust(18, "0"))


def format_eth(wei):
    whole, part = divmod(abs(wei), UNIT)
    return ("-" if wei < 0 else "") + f"{whole}.{part:018d}".rstrip("0").rstrip(".")


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def check_case(case):
    require(isinstance(case, dict) and set(case) == CASE_KEYS, "case.json keys differ")
    require(case["claim_eth"] == CASE_CLAIM, "case.json claim is not the canonical amount")
    require(isinstance(case["hashes"], list) and len(case["hashes"]) == 3, "case.json needs three hashes")
    for key in ("recipient", "sender"):
        require(isinstance(case[key], str) and ADDRESS.fullmatch(case[key]), f"case.json {key} is not a lowercase address")
    require(case["recipient"] != case["sender"], "case.json sender equals recipient")
    require(all(isinstance(h, str) and HASH.fullmatch(h) for h in case["hashes"]), "case.json hash is malformed")
    require(case["hashes"][0] == case["hashes"][1] != case["hashes"][2], "case.json must keep the duplicate citation in place")


def expected_decision(row, case):
    if not row["success"]:
        return "reverted"
    if row["recipient"] != case["recipient"]:
        return "different_recipient"
    if row["sender"] != case["sender"]:
        return "different_sender"
    if int(row["wei"]) == 0:
        return "no_eth"
    return "counted"


def check_row(row, position, case, seen):
    where = f"row {position + 1}"
    require(isinstance(row, dict), f"{where} is not an object")
    key = case["hashes"][position]
    require(row.get("hash") == key, f"{where} hash differs from the cited order")
    require(row.get("source") == "https://etherscan.io/tx/" + key, f"{where} source link is wrong")
    if key in seen:
        require(set(row) == DUPLICATE_ROW_KEYS, f"{where} duplicate has unexpected fields")
        require(row["decision"] == "duplicate", f"{where} repeat of a hash must be 'duplicate'")
        return 0
    seen.add(key)
    require(set(row) == FULL_ROW_KEYS, f"{where} fields are missing or unexpected (incomplete evidence?)")
    require(is_int(row["block"]) and row["block"] > 0, f"{where} block is invalid")
    require(is_int(row["index"]) and row["index"] >= 0, f"{where} transaction index is invalid")
    require(isinstance(row["block_hash"], str) and HASH.fullmatch(row["block_hash"]), f"{where} block hash is invalid")
    require(isinstance(row["time_utc"], str) and TIME.fullmatch(row["time_utc"]), f"{where} time is invalid")
    for field in ("sender", "recipient"):
        require(isinstance(row[field], str) and ADDRESS.fullmatch(row[field]), f"{where} {field} is invalid")
    require(isinstance(row["wei"], str) and WEI.fullmatch(row["wei"]), f"{where} wei is not a canonical integer string")
    require(isinstance(row["success"], bool), f"{where} success is not a boolean")
    require(row["decision"] == expected_decision(row, case), f"{where} decision {row['decision']!r} contradicts its evidence")
    if row["decision"] == "counted":
        require(row["success"] and int(row["wei"]) > 0, f"{where} counted a failed or zero-value transfer")
        return int(row["wei"])
    return 0


def check_report(report, case, claim_text):
    """Recompute a report from its rows and compare every stored figure."""
    require(isinstance(report, dict) and set(report) == REPORT_KEYS, "report keys differ")
    require(isinstance(report["sha256"], str) and DIGEST.fullmatch(report["sha256"]), "checksum is malformed")
    require(report["sha256"] == checksum(report), "checksum does not match report content")
    require(report["network"] == NETWORK, "network differs")
    require(report["scope"] == SCOPE, "scope statement differs")
    require(report["nodes"] == NODES, "node list differs")
    require(report["recipient"] == case["recipient"] and report["sender"] == case["sender"], "address pair differs from case.json")
    require(report["claim_eth"] == claim_text, f"claim is not the canonical {claim_text}")
    rows = report["rows"]
    require(isinstance(rows, list) and len(rows) == len(case["hashes"]), "row count differs from the cited hashes")
    seen = set()
    subtotal = sum(check_row(row, i, case, seen) for i, row in enumerate(rows))
    delta = subtotal - parse_amount(claim_text)
    require(report["confirmed_subtotal_eth"] == format_eth(subtotal), "included subtotal differs from per-row evidence")
    require(report["delta_eth"] == format_eth(delta), "signed delta differs from subtotal minus claim")
    verdict = "match" if delta == 0 else "mismatch"
    require(report["verdict"] == verdict, f"verdict {report['verdict']!r} should be {verdict!r}")
    return subtotal, delta


def check_trace(trace, case, report):
    require(isinstance(trace, dict), "trace is not an object")
    require(TRACE_KEYS <= set(trace) <= TRACE_KEYS | TRACE_OPTIONAL, "trace keys differ")
    for field, value in TRACE_IDENTITY.items():
        require(trace[field] == value, f"trace {field} differs")
    expected_args = dict(case, claim_eth=OVERRIDE_CLAIM)
    require(canonical(trace["arguments"]) == canonical(expected_args), "trace arguments differ from case.json with the overridden amount")
    require(isinstance(trace["response"], dict), "trace response is not an object")
    require(trace["response"].get("sha256") == checksum(trace["response"]), "trace response checksum does not match its content")
    require(canonical(trace["response"]) == canonical(report), "trace response differs from the mismatch report")


COUNTED_WEI = 51000 * UNIT
DIFFERENT_SENDER_WEI = 12 * UNIT
EXPECTED_DECISIONS = ["counted", "duplicate", "different_sender"]
EXPECTED_VERDICTS = {CASE_CLAIM: "match", OVERRIDE_CLAIM: "mismatch"}
SHARED_FIELDS = ("network", "scope", "recipient", "sender", "nodes", "rows")


def check_canonical(report, claim_text):
    """Pin the fixed example independently of every stored total."""
    rows = report["rows"]
    require([r["decision"] for r in rows] == EXPECTED_DECISIONS, "decisions differ from the canonical example")
    require(int(rows[0]["wei"]) == COUNTED_WEI and rows[0]["success"] is True, "counted row is not exactly 51000 ETH and successful")
    require(
        int(rows[2]["wei"]) == DIFFERENT_SENDER_WEI and rows[2]["success"] is True,
        "different_sender row is not exactly 12 ETH and successful",
    )
    delta = COUNTED_WEI - parse_amount(claim_text)
    require(report["verdict"] == ("match" if delta == 0 else "mismatch"), "verdict contradicts the canonical figures")
    require(report["verdict"] == EXPECTED_VERDICTS[claim_text], "verdict differs from the canonical example")


def verify(directory):
    """Return (case, {claim: (subtotal_wei, delta_wei, report)}) or raise VerificationError."""
    root = Path(directory)
    case = load(root / "case.json")
    check_case(case)
    results = {}
    for name, claim_text in REPORTS:
        report = load(root / "evidence" / name)
        subtotal, delta = check_report(report, case, claim_text)
        check_canonical(report, claim_text)
        results[claim_text] = (subtotal, delta, report)
    first, second = results[CASE_CLAIM][2], results[OVERRIDE_CLAIM][2]
    for field in SHARED_FIELDS:
        require(first[field] == second[field], f"reports disagree on {field}")
    check_trace(load(root / "evidence" / "agent-trace.json"), case, results[OVERRIDE_CLAIM][2])
    return case, results


def summarize(results):
    lines = ["OK: saved evidence is internally consistent (consistency check, not authentication)"]
    lines.append("trace: " + " / ".join(TRACE_IDENTITY.values()) + f", arguments = case.json with claim {OVERRIDE_CLAIM}")
    for claim_text, (subtotal, delta, report) in results.items():
        lines.append(
            f"claim {claim_text} ETH: included {format_eth(subtotal)} ETH, delta {format_eth(delta)} ETH, "
            f"{report['verdict']}, sha256 {report['sha256'][:12]}"
        )
    for row in results[OVERRIDE_CLAIM][2]["rows"]:
        lines.append(f"  {row['decision']:<16} {row['hash'][:6]}…{row['hash'][-4:]} {row['source']}")
    lines.append("not checked: chain data itself, provider identity, who produced the files, editorial_answer text")
    return "\n".join(lines)


def main(argv):
    directory = argv[1] if len(argv) > 1 else Path(__file__).resolve().parent
    try:
        _, results = verify(directory)
        print(summarize(results))
    except VerificationError as exc:
        print(f"REJECTED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
