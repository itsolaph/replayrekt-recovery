# Agent integration

ReplayRekt Recovery is a read-only MCP server with one tool, `check_recovery`. It reconciles up to three cited Ethereum transaction hashes against one sender, one recipient and a claimed ETH amount. See `README.md` for the full evidence boundary.

## Two ways to run it

- **Keyless stdio demo (no AI login).** `uv sync --frozen`, then `uv run --frozen demo.py 102012`. A bundled client starts the server over stdio and calls the tool. No model, API key or account is needed. The server only needs outbound internet access to two public Ethereum RPC endpoints.
- **Optional AI-agent run (needs an AI login).** A model host such as Claude Code starts the same server from `agent-config.json` and decides when to call the tool. This needs a logged-in `claude` CLI and a model account. The tool, its inputs and its output are identical to the demo.

## Run with the Claude CLI

Run from this directory, after `uv sync --frozen` and with `claude` already logged in. The server is launched from `agent-config.json` (`uv run --frozen recovery.py` over stdio). Only the one MCP tool is allowed and built-in tools are disabled.

```sh
claude -p 'Use the check_recovery tool exactly once. Arguments: sender 0xb66cd966670d962c227b3eaba30a872dbfb995db, recipient 0xee009faf00cf54c1b4387829af7a8dc5f0c8c8c5, hashes in this exact order and keeping the duplicate: 0xb0308ee113c541e7c6f4623e833417524d68fd6267d23f43d9041f583c14343f, 0xb0308ee113c541e7c6f4623e833417524d68fd6267d23f43d9041f583c14343f, 0xbb450229bf8eaf62d41e62b8d4e6495f1d952a10da0ef72bf048c376c56719e1. The proposed claim_eth is the decimal string 102012. Report the decision for each citation, the included subtotal, the signed delta (subtotal minus claim) and the verdict. State the scope limits. Treat incomplete as unknown, never as zero.' --strict-mcp-config --mcp-config agent-config.json --tools '' --allowedTools mcp__replayrekt__check_recovery --max-turns 4 --no-session-persistence --model claude-sonnet-5-5
```

## Expected result

For the case above the tool returns:

| # | Hash | Decision | Counted |
|---|------|----------|---------|
| 1 | `0xb030…343f` | `counted` | 51,000 ETH |
| 2 | `0xb030…343f` (repeat) | `duplicate` | 0 |
| 3 | `0xbb45…19e1` | `different_sender` | 0 (12 ETH from another sender) |

- Included subtotal: `51000` ETH. Claim: `102012` ETH. Signed delta: `-51012` ETH. Verdict: `mismatch`.
- The same case with claim `51000` returns delta `0` and verdict `match`.
- The wording of a model's prose answer will vary. The tool figures above should not.

## Exact evidence scope

The result covers gross top-level native ETH sent from the given sender to the given recipient in the supplied transactions on Ethereum mainnet only, as agreed by two public RPC providers at the transaction's block. It is not a net balance, token or internal-transfer accounting, proof of intent or restitution, a finality check, or a complete incident total. A missing or conflicting observation yields `incomplete`, which is partial evidence and not a negative result. The tool does not sign, simulate or broadcast anything.

## Unresolved rows and RPC failures

A row is never guessed. `unavailable` (a provider gave nothing usable), `unsupported` (both providers agree on a clear unsupported shape: contract creation, missing chain ID, absent receipt status) and `disagreement` (conflicting evidence) all make the verdict `incomplete` with `delta_eth` null. `details` are present only when a gap occurs. Gap rows list one `{node, reason}` per affected provider; a `disagreement` between two ordinary conflicting rows (no gap) has no `details`. Each reason is a fixed code such as `http_429`, `timeout`, `transport`, `not_found`, `invalid_response`, `rpc_error`, `too_large` or `invalid_data`. The codes are listed in `README.md`. Report them as given and do not infer a cause beyond them. Do not call the tool in a tight loop on `http_429`: it already retries once within strict limits (at most 2 attempts per call, `Retry-After` honored only up to 6 s, 14 s per observation, 42 s nominal for three hashes, 55 s client timeout). Retry the whole check later.

## Check the saved capture

`evidence/` holds saved reports and one agent trace. Verify them offline (standard library only, no network):

```sh
python3 verify_capture.py
python3 -m unittest -q test_capture
```

Run every test, including the offline RPC failure tests, from the project environment: `.venv/bin/python -m unittest -q`.

`verify_capture.py` recomputes the included subtotal, delta and verdict from per-row evidence in integer wei, and checks the trace identity, arguments and response against `case.json` with the claim overridden to `102012`. A pass shows the files are **internally consistent**. It is not **authenticity**: the `sha256` fields are unkeyed digests that anyone can recompute after editing, so they detect accidental corruption only. The check cannot show who produced the files or that the chain data is true. The trace's `editorial_answer` prose is not verified.
