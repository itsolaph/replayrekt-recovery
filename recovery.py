"""Reconcile a bounded set of public Ethereum receipts. No wallet or signing."""

import asyncio
import hashlib
import json
import re
from collections import namedtuple
from datetime import UTC, datetime

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

NODES = ("https://ethereum-rpc.publicnode.com", "https://ethereum.public.blockpi.network/v1/rpc/public")
UNIT = 10**18
DEADLINE = 14  # seconds per observation, retries included
LIMIT = 2_000_000  # bytes per response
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


class Fail(Exception):
    """An observation problem. Carries only a fixed reason code, never provider text."""

    def __init__(self, reason, retry=None, kind="unavailable", digest=None):
        super().__init__(reason)
        self.reason, self.retry, self.kind, self.digest = reason, retry, kind, digest


# kind: "unavailable" or "unsupported". digest: internal fingerprint of the validated fields behind an
# unsupported label, so the same reason over different data compares unequal. Never reported.
Gap = namedtuple("Gap", "kind reason digest", defaults=(None,))


async def rpc(client, node, method, params):
    # Public endpoints throttle bursts. Pace each provider within a batch. At most one retry.
    await asyncio.sleep(0.8)
    for attempt in range(2):
        try:
            return await request_once(client, node, method, params)
        except Fail as exc:
            if attempt or exc.retry is None:
                raise
            await asyncio.sleep(exc.retry)


def status_failure(response):
    code = response.status_code
    if code == 429:
        wait = response.headers.get("Retry-After", "3")
        short = wait.isascii() and wait.isdigit() and len(wait) <= 3 and int(wait) <= 6
        return Fail("http_429", max(2, int(wait)) if short else None)
    if 500 <= code < 600:
        return Fail("http_5xx", 0.5 if code in (502, 503, 504) else None)
    return Fail("http_4xx" if 400 <= code < 500 else "http_other")


def unique(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate key")
    return out


def no_constant(name):
    raise ValueError(name)


async def request_once(client, node, method, params):
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    try:
        async with client.stream("POST", node, json=payload, headers={"Accept-Encoding": "identity"}) as response:
            if response.status_code != 200:
                raise status_failure(response)
            # Identity only: refuse any content coding (mixed lists included) before the body is consumed.
            codings = [c.strip().lower() for v in response.headers.get_list("content-encoding") for c in v.split(",")]
            if any(c not in ("", "identity") for c in codings):
                raise Fail("invalid_response")
            raw = bytearray()
            if response.is_stream_consumed:
                # Preloaded content (e.g. a mock transport): check the length before copying.
                if len(response.content) > LIMIT:
                    raise Fail("too_large")
                raw.extend(response.content)
            else:
                async for part in response.aiter_raw(chunk_size=65536):
                    if len(raw) + len(part) > LIMIT:
                        raise Fail("too_large")
                    raw.extend(part)
    except httpx.TimeoutException:
        raise Fail("timeout", 0.5) from None
    except httpx.DecodingError:
        raise Fail("invalid_response") from None
    except (httpx.HTTPError, OSError):
        raise Fail("transport", 0.5) from None
    try:
        body = json.loads(raw, object_pairs_hook=unique, parse_constant=no_constant)
    except (ValueError, RecursionError):
        raise Fail("invalid_response") from None
    # The id must be the integer 1: bool and float spellings are rejected.
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or type(body.get("id")) is not int or body["id"] != 1:
        raise Fail("invalid_response")
    if "error" in body:
        # A JSON-RPC error object needs an integer code (bool rejected) and a string message.
        error = body["error"]
        valid = isinstance(error, dict) and type(error.get("code")) is int and isinstance(error.get("message"), str)
        raise Fail("rpc_error" if valid and "result" not in body else "invalid_response")
    if "result" not in body:
        raise Fail("invalid_response")
    if body["result"] is None:
        raise Fail("not_found")
    return body["result"]


def normalize(key, tx, rc, block):
    # Anchor both objects to the same position in the canonical block.
    if not all(isinstance(obj, dict) for obj in (tx, rc, block)):
        raise ValueError("bad object")
    if tx.get("hash") != key or rc.get("transactionHash") != key:
        raise ValueError("wrong identity")
    for k in ("blockHash", "blockNumber", "transactionIndex", "from", "to"):
        if tx[k] != rc[k]:
            raise ValueError("receipt mismatch")
    height = quantity(tx["blockNumber"])
    if not HASH.fullmatch(tx["blockHash"]) or block["hash"] != tx["blockHash"] or quantity(block["number"]) != height:
        raise ValueError("wrong block")
    index = quantity(tx["transactionIndex"])
    if not isinstance(block["transactions"], list) or index >= len(block["transactions"]) or block["transactions"][index] != key:
        raise ValueError("bad inclusion")
    # A present chain ID must be valid mainnet before any unsupported label.
    if tx.get("chainId") is not None and quantity(tx["chainId"]) != 1:
        raise ValueError("wrong identity")
    # Validate every available field before classifying an unsupported shape.
    if not ADDRESS.fullmatch(tx["from"]) or (tx["to"] is not None and not ADDRESS.fullmatch(tx["to"])):
        raise ValueError("unsupported address")
    if rc.get("status") is not None and rc["status"] not in ("0x0", "0x1"):
        raise ValueError("unsupported status")
    try:
        when = datetime.fromtimestamp(quantity(block["timestamp"]), UTC).isoformat()
    except OSError as exc:
        raise ValueError("bad timestamp") from exc
    wei = str(quantity(tx["value"]))
    # Only an absent or null chainId and status normalize to the same None marker. A missing "to" is invalid
    # (KeyError above); an explicit null "to" on both tx and receipt is contract creation.
    fields = [height, tx["blockHash"].lower(), index, when, tx["from"].lower(), tx["to"] and tx["to"].lower(), wei]
    fields += [tx.get("chainId") and quantity(tx["chainId"]), rc.get("status")]
    digest = hashlib.sha256(json.dumps(fields).encode()).hexdigest()
    for reason, missing in (
        ("missing_chain_id", tx.get("chainId") is None),
        ("contract_creation", tx["to"] is None),
        ("missing_status", rc.get("status") is None),
    ):
        if missing:
            raise Fail(reason, kind="unsupported", digest=digest)
    return dict(
        block=height,
        block_hash=tx["blockHash"],
        index=index,
        time_utc=when,
        sender=tx["from"].lower(),
        recipient=tx["to"].lower(),
        wei=wei,
        success=rc["status"] == "0x1",
    )


async def observe(client, node, key):
    """Return a normalized row or a Gap with a fixed reason code."""
    try:
        async with asyncio.timeout(DEADLINE):
            tx = await rpc(client, node, "eth_getTransactionByHash", [key])
            rc = await rpc(client, node, "eth_getTransactionReceipt", [key])
            quantity(tx["blockNumber"])
            block = await rpc(client, node, "eth_getBlockByNumber", [tx["blockNumber"], False])
            return normalize(key, tx, rc, block)
    except Fail as exc:
        return Gap(exc.kind, exc.reason, exc.digest)
    except TimeoutError:
        return Gap("unavailable", "timeout")
    except (ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError):
        return Gap("unavailable", "invalid_data")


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
        # A view is a row, a Gap, or (legacy) None. A missing key or anything else is an unknown gap.
        found = [v.get(k) if isinstance(v, dict) else None for v in views]
        obs = [o if isinstance(o, (dict, Gap)) and o else Gap("unavailable", "unknown") for o in found]
        gaps = [dict(node=n, reason=o.reason) for n, o in zip(NODES, obs, strict=True) if isinstance(o, Gap)]
        if any(isinstance(o, Gap) and o.kind == "unavailable" for o in obs):
            decision = "unavailable"
        elif obs[0] != obs[1]:
            decision = "disagreement"  # also the same unsupported reason over different validated fields
        elif gaps:
            decision = "unsupported"  # same unsupported reason and same validated fields (digest)
        else:
            decision = None
        if decision:
            unresolved = True
            row["decision"] = decision
            if gaps:
                row["details"] = gaps
            continue
        a = obs[0]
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
