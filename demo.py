"""Run the actual MCP server as a subprocess and save the report on stdout."""

import asyncio
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from recovery import ADDRESS, HASH, NODES, Gap, amount, reconcile

ROOT = Path(__file__).parent
CODES = {"match": 0, "mismatch": 1, "incomplete": 2}
# Server budget: 3 hashes x 14 s per observation = 42 s nominal. The client waits 55 s.
CLIENT_TIMEOUT = 55
RESOLVED = ("counted", "reverted", "different_recipient", "different_sender", "no_eth")
UNRESOLVED = ("unavailable", "unsupported", "disagreement")
UNSUPPORTED = ("contract_creation", "missing_chain_id", "missing_status")
REASONS = UNSUPPORTED + (
    "http_429", "http_5xx", "http_4xx", "http_other", "timeout", "transport", "not_found",
    "invalid_response", "rpc_error", "too_large", "invalid_data", "unknown",
)  # fmt: skip
UINT256 = 2**256 - 1
FIELDS = {"block", "block_hash", "index", "time_utc", "sender", "recipient", "wei", "success"}
# Stand-in provider rows for unresolved decisions. Their fields never reach a report.
FILLER = dict(block=0, block_hash="0x" + "0" * 64, index=0, time_utc="", sender="", recipient="", wei="0", success=True)


def observed(row):
    """Return the provider fields of a resolved row after strict type checks."""
    got = {k: v for k, v in row.items() if k not in ("hash", "source", "decision")}
    if set(got) != FIELDS or type(got["success"]) is not bool:
        raise ValueError("bad row")
    if not all(type(got[k]) is int and 0 <= got[k] <= UINT256 for k in ("block", "index")):
        raise ValueError("bad position")
    if not all(isinstance(got[k], str) for k in FIELDS - {"block", "index", "success"}):
        raise ValueError("bad text")
    if not HASH.fullmatch(got["block_hash"]) or not re.fullmatch(r"0|[1-9][0-9]{0,77}", got["wei"]) or int(got["wei"]) > UINT256:
        raise ValueError("bad value")
    if not all(ADDRESS.fullmatch(got[k]) and got[k] == got[k].lower() for k in ("sender", "recipient")):
        raise ValueError("bad address")
    if datetime.fromisoformat(got["time_utc"]).utcoffset() != timedelta(0):
        raise ValueError("bad time")
    return got


def gaps(row):
    """Map each provider named in a row's details to the Gap it reports."""
    items = row.get("details", [])
    if not isinstance(items, list):
        raise ValueError("bad details")
    for item in items:
        if not isinstance(item, dict) or set(item) != {"node", "reason"} or item["node"] not in NODES or item["reason"] not in REASONS:
            raise ValueError("bad detail")
    return {d["node"]: Gap("unsupported" if d["reason"] in UNSUPPORTED else "unavailable", d["reason"]) for d in items}


def valid(case, report):
    """Rebuild the report from the case inputs and its own observed fields. Any inconsistency changes the result."""
    try:
        hashes, recipient, sender = case["hashes"], case["recipient"], case["sender"]
        if not isinstance(hashes, list) or not 1 <= len(hashes) <= 3 or not all(isinstance(k, str) and HASH.fullmatch(k) for k in hashes):
            return False
        addresses = (sender, recipient)
        if not all(isinstance(x, str) and ADDRESS.fullmatch(x) and int(x, 16) for x in addresses) or sender.lower() == recipient.lower():
            return False
        claim = amount(case["claim_eth"])
        rows = report["rows"]
        if not claim or not isinstance(rows, list) or len(rows) != len(hashes) or not all(isinstance(x, dict) for x in rows):
            return False
        keys = [k.lower() for k in hashes]
        views = ({}, {})
        for key, row in zip(keys, rows, strict=True):
            if key in views[0]:
                continue  # reconcile itself marks repeats as duplicates
            decision = row.get("decision")
            if decision in RESOLVED:
                views[0][key] = views[1][key] = observed(row)
            elif decision in UNRESOLVED:
                found = gaps(row)
                # Per-provider stand-in digests let a disagreement carry the same unsupported reason twice
                # (same reason, different validated fields). Nothing here reaches the report.
                for i, node in enumerate(NODES):
                    stand_in = str(i) if decision == "disagreement" else None
                    gap = found.get(node)
                    views[i][key] = gap._replace(digest=stand_in) if gap else FILLER | dict(wei=stand_in or "0")
            else:
                return False
        return reconcile(keys, recipient.lower(), sender.lower(), claim, list(views)) == report
    except (TypeError, KeyError, ValueError, AttributeError):
        return False


async def run(case):
    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "recovery.py")])
    async with stdio_client(params) as streams, ClientSession(*streams, read_timeout_seconds=timedelta(seconds=CLIENT_TIMEOUT)) as client:
        await client.initialize()
        tools = await client.list_tools()
        if [t.name for t in tools.tools] != ["check_recovery"]:
            raise RuntimeError("Unexpected tool inventory")
        result = await client.call_tool("check_recovery", case)
        if result.isError or not result.structuredContent:
            raise RuntimeError("MCP request rejected. Check inputs against case.json.")
        return result.structuredContent


def main(argv):
    """Exit codes: 0 match, 1 mismatch, 2 incomplete, 3 no usable report."""
    try:
        case = json.loads((ROOT / "case.json").read_text())
        if not isinstance(case, dict):
            raise ValueError("case must be an object")
        if len(argv) > 1:
            case["claim_eth"] = argv[1]
        report = asyncio.run(run(case))
        if not isinstance(report, dict) or not valid(case, report):
            raise ValueError("report does not match the case")
    except (ExceptionGroup, RuntimeError, OSError, TimeoutError, ValueError):
        report = None
    verdict = report.get("verdict") if isinstance(report, dict) else None
    code = CODES.get(verdict) if isinstance(verdict, str) else None
    if code is None:
        print("No verdict: check the MCP connection and case inputs.", file=sys.stderr)
        return 3
    print(json.dumps(report, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
