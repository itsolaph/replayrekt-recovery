"""Reconcile a bounded set of public Ethereum receipts. No wallet or signing."""

import asyncio
import hashlib
import json
import re
from datetime import UTC, datetime

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

NODES = ("https://ethereum-rpc.publicnode.com", "https://ethereum.public.blockpi.network/v1/rpc/public")
UNIT = 10**18
HASH = re.compile(r"0x[0-9a-fA-F]{64}")
ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
MONEY = re.compile(r"(0|[1-9][0-9]{0,59})(?:\.([0-9]{1,18}))?")
SCOPE = (
    "Gross top-level ETH sent between the specified addresses in the supplied transactions only. "
    "Not a net balance, attribution of intent, proof of restitution or complete incident total."
)
server = FastMCP("ReplayRekt Recovery", log_level="WARNING")


def amount(text: str) -> int:
    match = MONEY.fullmatch(text)
    if not match:
        raise ValueError("Use a decimal ETH string with up to 18 fractional digits.")
    return int(match[1]) * UNIT + int((match[2] or "").ljust(18, "0"))


def eth(wei: int) -> str:
    whole, part = divmod(abs(wei), UNIT)
    return ("-" if wei < 0 else "") + f"{whole}.{part:018d}".rstrip("0").rstrip(".")


def quantity(text):
    if not isinstance(text, str) or not re.fullmatch(r"0x(?:0|[1-9a-fA-F][0-9a-fA-F]{0,63})", text):
        raise ValueError("invalid hex quantity")
    return int(text, 16)


async def rpc(client, node, method, params):
    # Public endpoints throttle bursts. Pace each provider within a batch.
    await asyncio.sleep(0.8)
    for attempt in range(2):
        try:
            return await request_once(client, node, method, params)
        except httpx.HTTPStatusError as exc:
            if attempt or exc.response.status_code not in (429, 502, 503, 504):
                raise
            if exc.response.status_code == 429:
                delay = exc.response.headers.get("Retry-After", "3")
                if not delay.isdigit() or int(delay) > 6:
                    raise
                await asyncio.sleep(max(2, int(delay)))
        except httpx.TransportError:
            if attempt:
                raise
        await asyncio.sleep(0.5)


async def request_once(client, node, method, params):
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    async with client.stream("POST", node, json=payload) as response:
        response.raise_for_status()
        raw = bytearray()
        async for part in response.aiter_bytes(chunk_size=65536):
            raw.extend(part)
            if len(raw) > 2_000_000:
                raise ValueError("response exceeds limit")
    body = json.loads(raw)
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or body.get("id") != 1 or "error" in body or body.get("result") is None:
        raise ValueError("missing RPC result")
    return body["result"]


def normalize(key, tx, rc, block):
    # Anchor both objects to the same position in the canonical block.
    if not all(isinstance(obj, dict) for obj in (tx, rc, block)):
        raise ValueError("bad object")
    if tx["hash"] != key or rc["transactionHash"] != key or quantity(tx["chainId"]) != 1:
        raise ValueError("wrong identity")
    for k in ("blockHash", "blockNumber", "transactionIndex", "from", "to"):
        if tx[k] != rc[k]:
            raise ValueError("receipt mismatch")
    if not ADDRESS.fullmatch(tx["from"]) or not ADDRESS.fullmatch(tx["to"]):
        raise ValueError("unsupported address")
    height = quantity(tx["blockNumber"])
    if not HASH.fullmatch(tx["blockHash"]) or block["hash"] != tx["blockHash"] or quantity(block["number"]) != height:
        raise ValueError("wrong block")
    index = quantity(tx["transactionIndex"])
    if not isinstance(block["transactions"], list) or index >= len(block["transactions"]) or block["transactions"][index] != key:
        raise ValueError("bad inclusion")
    if rc["status"] not in ("0x0", "0x1"):
        raise ValueError("unsupported status")
    when = datetime.fromtimestamp(quantity(block["timestamp"]), UTC).isoformat()
    return dict(
        block=height,
        block_hash=tx["blockHash"],
        index=index,
        time_utc=when,
        sender=tx["from"].lower(),
        recipient=tx["to"].lower(),
        wei=str(quantity(tx["value"])),
        success=rc["status"] == "0x1",
    )


async def observe(client, node, key):
    try:
        async with asyncio.timeout(14):
            tx = await rpc(client, node, "eth_getTransactionByHash", [key])
            rc = await rpc(client, node, "eth_getTransactionReceipt", [key])
            quantity(tx["blockNumber"])
            block = await rpc(client, node, "eth_getBlockByNumber", [tx["blockNumber"], False])
            return normalize(key, tx, rc, block)
    except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError, IndexError, OverflowError, OSError, RecursionError):
        return None


async def collect(keys):
    async with httpx.AsyncClient(timeout=7, trust_env=False, follow_redirects=False) as client:

        async def batch(node):
            return {k: await observe(client, node, k) for k in keys}

        return await asyncio.gather(*(batch(node) for node in NODES))


def reconcile(keys, recipient, sender, claim, views):
    rows = []
    seen = set()
    total = 0
    unresolved = False
    for k in keys:
        row = {"hash": k, "source": "https://etherscan.io/tx/" + k}
        rows.append(row)
        if k in seen:
            row["decision"] = "duplicate"
            continue
        seen.add(k)
        a, b = views[0][k], views[1][k]
        if not a or not b or a != b:
            unresolved = True
            row["decision"] = "unavailable" if not a or not b else "disagreement"
            continue
        row.update(a)
        if not a["success"]:
            reason = "reverted"
        elif a["recipient"] != recipient:
            reason = "different_recipient"
        elif a["sender"] != sender:
            reason = "different_sender"
        elif not int(a["wei"]):
            reason = "no_eth"
        else:
            reason = "counted"
            total += int(a["wei"])
        row["decision"] = reason
    report = dict(
        network="Ethereum mainnet",
        scope=SCOPE,
        recipient=recipient,
        sender=sender,
        nodes=list(NODES),
        claim_eth=eth(claim),
        confirmed_subtotal_eth=eth(total),
        delta_eth=None if unresolved else eth(total - claim),
        verdict="incomplete" if unresolved else ("match" if total == claim else "mismatch"),
        rows=rows,
    )
    canonical = json.dumps(report, sort_keys=True, separators=(",", ":")).encode()
    report["sha256"] = hashlib.sha256(canonical).hexdigest()
    return report


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
async def check_recovery(hashes: list[str], recipient: str, sender: str, claim_eth: str) -> dict[str, object]:
    """Check a gross ETH return claim against 1–3 supplied Ethereum hashes and exact sender/recipient.

    Never treat incomplete as a negative or an incident total.
    Sends only public hashes and block numbers to two fixed RPCs.
    """
    if not 1 <= len(hashes) <= 3 or not all(HASH.fullmatch(k) for k in hashes):
        raise ValueError("Expected 1–3 Ethereum transaction hashes.")
    if not all(ADDRESS.fullmatch(x) and int(x, 16) != 0 for x in (sender, recipient)) or sender.lower() == recipient.lower():
        raise ValueError("Expected distinct nonzero Ethereum addresses.")
    claim = amount(claim_eth)
    if not claim:
        raise ValueError("Expected a positive claim.")
    keys = [key.lower() for key in hashes]
    views = await collect(list(dict.fromkeys(keys)))
    return reconcile(keys, recipient.lower(), sender.lower(), claim, views)


if __name__ == "__main__":
    server.run(transport="stdio")
