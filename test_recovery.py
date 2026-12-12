"""Offline unit tests. Synthetic rows here never feed the live demo."""

import asyncio
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import recovery as r

CASE = json.loads(Path(__file__).with_name("case.json").read_text())
H, _, J = CASE["hashes"]
S, D = CASE["sender"], CASE["recipient"]
TX = dict(hash=H, chainId="0x1", blockNumber="0x5", blockHash="0x" + "9" * 64, transactionIndex="0x0", to=D, value="0x1", **{"from": S})
RC = dict(TX, transactionHash=H, status="0x1")
BLOCK = dict(number="0x5", hash=TX["blockHash"], transactions=[H], timestamp="0x2")
ROW = r.normalize(H, TX, RC, BLOCK)


class Recovery(unittest.TestCase):
    def test_exact(self):
        for n in (1, 10**18 - 1, 51000 * 10**18 + 1, 2**256 - 1):
            self.assertEqual(r.amount(r.eth(n)), n)
        self.assertEqual(r.eth(-1), "-0.000000000000000001")

    def test_bad_request_never_leaves(self):
        with patch.object(r, "collect") as rpc:
            for opts in [
                dict(hashes=[]),
                dict(hashes=[H] * 4),
                dict(hashes=["bad"]),
                dict(sender=D),
                dict(recipient="0x" + "0" * 40),
                dict(claim_eth="1e7"),
                dict(claim_eth="0"),
                dict(claim_eth="-1"),
                dict(claim_eth="0.1234567890123456789"),
            ]:
                with self.subTest(opts=opts), self.assertRaises(ValueError):
                    asyncio.run(r.check_recovery(**(CASE | opts)))
            rpc.assert_not_called()

    def test_unrelated_receipts_are_rejected(self):
        for tx, rc, b in [
            (TX | dict(chainId="0x2"), RC, BLOCK),
            (TX, RC | dict(transactionHash=J), BLOCK),
            (TX, RC | dict(status="0x2"), BLOCK),
            (TX, RC | dict(to=S), BLOCK),
            (TX, RC, BLOCK | dict(transactions=[J])),
            (TX, RC, BLOCK | dict(hash=J)),
            (TX | dict(value="-1"), RC, BLOCK),
        ]:
            with self.assertRaises(ValueError):
                r.normalize(H, tx, rc, b)

    def test_deduplicate_before_lookup(self):
        alt = "0x" + H[2:].upper()
        with patch.object(r, "collect", return_value=[{H: ROW}] * 2) as rpc:
            out = asyncio.run(r.check_recovery([H, alt], D, S, r.eth(1)))
            rpc.assert_awaited_once_with([H])
            self.assertEqual(out["verdict"], "match")
            self.assertEqual(out["rows"][1]["decision"], "duplicate")

    def test_partial_never_matches(self):
        for obs in (None, ROW | dict(wei="2")):
            out = r.reconcile([H, J], D, S, 1, [{H: ROW, J: ROW}, {H: ROW, J: obs}])
            self.assertEqual(out["verdict"], "incomplete")
            self.assertIsNone(out["delta_eth"])
            self.assertEqual(out["confirmed_subtotal_eth"], r.eth(1))

    def test_exclusions(self):
        for change, reason in [
            (dict(sender=D), "different_sender"),
            (dict(recipient=S), "different_recipient"),
            (dict(success=False), "reverted"),
            (dict(wei="0"), "no_eth"),
        ]:
            out = r.reconcile([H], D, S, 1, [{H: ROW | change}] * 2)
            self.assertEqual(out["rows"][0]["decision"], reason)
            self.assertEqual(out["verdict"], "mismatch")
            self.assertEqual(out["delta_eth"], r.eth(-1))


if __name__ == "__main__":
    unittest.main()
