# ReplayRekt / Recovery

Agent description: [AGENT.md](AGENT.md). Saved agent trace: [evidence/agent-trace.json](evidence/agent-trace.json).
Check the saved evidence offline with `python3 verify_capture.py` (standard library only).

Two news stories link the same payment. A separate payment goes to the same treasury but comes from somebody else. What can an agent actually count?

`check_recovery` is a read-only MCP tool for an incident desk. Give it one sender, one recipient, a claimed amount of ETH and up to three cited transaction hashes. It returns an inclusion decision for every citation, an exact subtotal and a signed difference (subtotal minus claim). A missing or conflicting observation means **incomplete**, never an inferred zero or a verdict based on one source.

## Run the case

From this directory, with [uv](https://docs.astral.sh/uv/) and internet access:

```sh
uv sync --frozen
uv run --frozen demo.py
uv run --frozen demo.py 102012
```

Run every test (all offline, no network: they use both saved real reports and synthetic fixtures) and the lint checks with the project environment's Python 3:

```sh
.venv/bin/python -m unittest -q
.venv/bin/python verify_capture.py
.venv/bin/ruff check *.py && .venv/bin/ruff format --check *.py
```

`uv run --frozen python -m unittest -q` does the same. Without a virtual environment, `python3 verify_capture.py` still works because it needs only the standard library. The unit tests need the locked dependencies. The RPC failure tests use `httpx.MockTransport` and refuse socket connections; the socket guard applies to those failure tests only.

The client starts a fresh server over stdio, discovers the tool and calls it with `case.json`. No API key, paid service, signing key, browser or model is required. Exit codes: 0 match, 1 mismatch, 2 incomplete, 3 MCP failure or unusable report. Invalid input such as `demo.py abc` is rejected by the server before any chain call and exits 3. The client also rejects a zero sender or recipient address and any report whose `wei`, `block` or `index` exceeds 2^256 − 1, even if its digest was recomputed. Only the demo client uses the bundled case. For any compatible agent, launch `uv run --frozen recovery.py` from this directory as its stdio server. Pass the object shape in `case.json` as tool arguments. Treat the amount as a decimal string, never a float.

### Why these three citations?

1. [Silicon Republic](https://www.siliconrepublic.com/enterprise/euler-finance-hacker-returns-stolen-funds) links the [March 25 payment](https://etherscan.io/tx/0xb0308ee113c541e7c6f4623e833417524d68fd6267d23f43d9041f583c14343f) of 51,000 ETH to the Euler deployer.
2. [Unchained](https://unchainedcrypto.com/euler-hacker-returns-51000-eth-to-protocol/) links the same transaction. Counting another 51,000 ETH would count the same payment twice.
3. [The March 16 payment](https://etherscan.io/tx/0xbb450229bf8eaf62d41e62b8d4e6495f1d952a10da0ef72bf048c376c56719e1) moved 12 ETH to that recipient from a **different sender**. It falls outside this particular claim.

The second demo invocation changes only the claim to the deliberately naive citation sum. It is a counterexample, not a figure asserted by either publisher. Inspect `rows` rather than asking a model to infer why the figures differ.

## Evidence boundary

The server sends each distinct public hash and its block number to PublicNode and BlockPI. It checks the transaction, receipt, block hash and transaction position at the reported height. Both providers must agree on the normalized record. It counts successful, nonzero top-level native ETH value for the exact pair, once per hash. Arithmetic uses integer wei. `sha256` covers the report without the digest field (Python JSON, sorted keys, compact separators); it supports reproducibility, not authentication.

The two gateways could share upstream infrastructure. This is cross-checking, not a cryptographic inclusion proof or a finality check. Use historical settled transactions. No token transfers, internal calls, gas, net balances, legal ownership or intent are inferred. An incomplete subtotal is partial evidence only. The tool does not sign, simulate, broadcast or execute transaction data.

## When public RPCs fail

Both providers get the same three read-only methods per distinct hash: `eth_getTransactionByHash`, `eth_getTransactionReceipt`, `eth_getBlockByNumber`. Checks are strict and fail closed: any row that is not resolved leaves the verdict `incomplete` and `delta_eth` null. No verdict beyond that is ever assigned.

Row decisions besides the counted/excluded ones:

| Decision | Meaning |
|----------|---------|
| `unavailable` | At least one provider gave no usable observation. |
| `unsupported` | **Both** providers returned the same clear unsupported reason (below) for the same validated fields, after the transaction identity, receipt link and block inclusion were verified. |
| `disagreement` | Conflicting evidence: rows differ, or one provider has a row and the other an unsupported reason, or the unsupported reasons differ, or both give the same unsupported reason but their validated fields (block, block hash, position, time, sender, recipient, value, chain ID, status) differ. |

For an unsupported reason the server keeps an internal SHA-256 digest of the validated, normalized fields (only an absent or null `chainId` and `status` count as the same missing marker; a missing `to` is invalid, while an explicit null `to` on both transaction and receipt is contract creation) and compares the two providers' digests. The digest is never in the report. A `disagreement` whose `details` list the same unsupported reason for both nodes therefore means the providers described different transaction data; it is still `incomplete`.

Every `unavailable`, `unsupported` and gap-based `disagreement` row carries `details`: a list with one `{"node": <URL from nodes>, "reason": <code>}` entry per affected node. Reason codes are a fixed set. Raw errors, messages, headers and response content are never copied into the report.

| Reason | Cause |
|--------|-------|
| `http_429` | Rate limited, or `Retry-After` was not a whole number of at most 6 seconds. |
| `http_5xx`, `http_4xx`, `http_other` | Any other non-200 HTTP status. |
| `timeout` | A request timed out (7 s is the httpx per-operation timeout) or the 14 s observation budget ran out. |
| `transport` | Connection or protocol failure. |
| `not_found` | The result was `null` (unknown or unmined transaction, receipt or block). |
| `invalid_response` | Body is not strict JSON-RPC 2.0 with integer id `1`: bad JSON, duplicate keys, `NaN`, wrong id (bool, float, text), absent result, or both error and result. Also any `Content-Encoding` other than `identity` (mixed lists included), refused before the body is read. |
| `rpc_error` | The provider returned a JSON-RPC `error` object. |
| `too_large` | The response body exceeded 2,000,000 bytes (checked before each chunk is buffered). |
| `invalid_data` | Well-formed JSON whose content failed identity, receipt, block or format checks. |
| `contract_creation` | Unsupported: transaction and receipt both have a null `to`. |
| `missing_chain_id` | Unsupported: `chainId` is absent or null. Legacy pre-EIP-155 transfers carry no chain ID, so even a genuine mainnet payment of that kind is never counted. |
| `missing_status` | Unsupported: the receipt `status` is absent or null. Any other invalid status is `invalid_data`. |
| `unknown` | Only when a caller of `reconcile` supplies no reason. |

Encoding: requests send `Accept-Encoding: identity` and only identity responses are accepted. Compressed bodies are never decoded or read.

Retry limits: each RPC call is paced by 0.8 s and tried at most twice. The single retry applies only to a timeout or transport error (after 0.5 s), HTTP 502/503/504 (after 0.5 s) and HTTP 429 with a `Retry-After` of 0 to 6 whole seconds (waits that value, at least 2 s; 3 s when the header is absent). A longer, non-numeric or oversized `Retry-After` is not honored and the row is `unavailable`. Each provider observation (three calls, retries included) is capped at 14 s. Providers run in parallel and each handles up to three distinct hashes in turn, so the nominal worst case is 3 × 14 = 42 s. The demo client waits 55 s. Public RPCs do throttle: retry the whole check later rather than treating a gap as a negative.

This directory is a standalone toolkit. It uses the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) (MIT), [HTTPX](https://github.com/encode/httpx) (BSD-3-Clause) and public Ethereum chain facts. No third-party incident code, models or published article text are bundled.
