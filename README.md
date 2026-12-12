# ReplayRekt / Recovery

Agent description: [AGENT.md](AGENT.md). Saved agent trace: [evidence/agent-trace.json](evidence/agent-trace.json).
Check the saved evidence offline with `python3 verify_capture.py`.

Two news stories link the same payment. A separate payment goes to the same treasury but comes from somebody else. What can an agent actually count?

`check_recovery` is a read-only MCP tool for an incident desk. Give it one sender, one recipient, a claimed amount of ETH and up to three cited transaction hashes. It returns an inclusion decision for every citation, an exact subtotal and a signed difference (subtotal minus claim). A missing or conflicting observation means **incomplete**, never an inferred zero or a verdict based on one source.

## Run the case

From this directory, with [uv](https://docs.astral.sh/uv/) and internet access:

```sh
uv sync --frozen
uv run --frozen demo.py
uv run --frozen demo.py 102012
uv run --frozen python -m unittest -v test_recovery
```

The client starts a fresh server over stdio, discovers the tool and calls it with `case.json`. No API key, paid service, signing key, browser or model is required. Exit codes: 0 match, 1 mismatch, 2 incomplete, 3 MCP failure. Only the demo client uses the bundled case. For any compatible agent, launch `uv run --frozen recovery.py` from this directory as its stdio server. Pass the object shape in `case.json` as tool arguments. Treat the amount as a decimal string, never a float.

### Why these three citations?

1. [Silicon Republic](https://www.siliconrepublic.com/enterprise/euler-finance-hacker-returns-stolen-funds) links the [March 25 payment](https://etherscan.io/tx/0xb0308ee113c541e7c6f4623e833417524d68fd6267d23f43d9041f583c14343f) of 51,000 ETH to the Euler deployer.
2. [Unchained](https://unchainedcrypto.com/euler-hacker-returns-51000-eth-to-protocol/) links the same transaction. Counting another 51,000 ETH would count the same payment twice.
3. [The March 16 payment](https://etherscan.io/tx/0xbb450229bf8eaf62d41e62b8d4e6495f1d952a10da0ef72bf048c376c56719e1) moved 12 ETH to that recipient from a **different sender**. It falls outside this particular claim.

The second demo invocation changes only the claim to the deliberately naive citation sum. It is a counterexample, not a figure asserted by either publisher. Inspect `rows` rather than asking a model to infer why the figures differ.

## Evidence boundary

The server sends each distinct public hash and its block number to PublicNode and BlockPI. It checks the transaction, receipt, block hash and transaction position at the reported height. Both providers must agree on the normalized record. It counts successful, nonzero top-level native ETH value for the exact pair, once per hash. Arithmetic uses integer wei. `sha256` covers the report without the digest field (Python JSON, sorted keys, compact separators); it supports reproducibility, not authentication.

The two gateways could share upstream infrastructure. This is cross-checking, not a cryptographic inclusion proof or a finality check. Use historical settled transactions. No token transfers, internal calls, gas, net balances, legal ownership or intent are inferred. Missing chain IDs and unsupported receipts are incomplete. An incomplete subtotal is partial evidence only. Public RPCs can time out or rate-limit; retry later. The tool does not sign, simulate, broadcast or execute transaction data.

This directory is a standalone toolkit. It uses the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) (MIT), [HTTPX](https://github.com/encode/httpx) (BSD-3-Clause) and public Ethereum chain facts. No third-party incident code, models or published article text are bundled.
