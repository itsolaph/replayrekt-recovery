"""Offline tests for public-RPC failure handling. Every response is synthetic (httpx.MockTransport).

No test opens a socket or sleeps for real. Marker text planted in provider output must never reach a report.
"""

import asyncio
import contextlib
import io
import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import demo
import httpx

import recovery as r

CASE = json.loads(Path(__file__).with_name("case.json").read_text())
H, _, J = CASE["hashes"]
S, D = CASE["sender"], CASE["recipient"]
A, B = r.NODES
HOST_A, HOST_B = (httpx.URL(n).host for n in r.NODES)
MARK = "UNTRUSTED-MARKER"
REAL_SLEEP = asyncio.sleep
REASONS = {
    "http_429", "http_5xx", "http_4xx", "http_other", "timeout", "transport", "not_found", "invalid_response",
    "rpc_error", "too_large", "invalid_data", "unknown", "contract_creation", "missing_chain_id", "missing_status",
}  # fmt: skip

TX = dict(hash=H, chainId="0x1", blockNumber="0x5", blockHash="0x" + "9" * 64, transactionIndex="0x0", to=D, value="0x1", **{"from": S})
RC = dict(TX, transactionHash=H, status="0x1")
BLOCK = dict(number="0x5", hash=TX["blockHash"], transactions=[H], timestamp="0x2")
ROW = r.normalize(H, TX, RC, BLOCK)
METHODS = {"eth_getTransactionByHash": TX, "eth_getTransactionReceipt": RC, "eth_getBlockByNumber": BLOCK}


FULL_H = ROW | dict(wei=str(r.amount(CASE["claim_eth"]) - r.UNIT))
FULL_J = ROW | dict(wei=str(r.UNIT), index=1)


def full(b=FULL_J, a=None, claim=CASE["claim_eth"], recipient=D, sender=S, views=None):
    """A complete report for the bundled case. b is provider B's view of J; provider A sees a, else the same row."""
    a = a or (b if isinstance(b, dict) else FULL_J)
    views = views or [{H: FULL_H, J: a}, {H: FULL_H, J: b}]
    return r.reconcile(CASE["hashes"], recipient, sender, r.amount(claim), views)


def redigest(report):
    """Re-sign a tampered report so only the semantic checks can reject it."""
    body = {k: v for k, v in report.items() if k != "sha256"}
    return body | dict(sha256=r.hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest())


def ok(result):
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})


def good(host, method, n):
    return ok(METHODS[method])


def serving(tx=TX, rc=RC, block=BLOCK):
    results = {"eth_getTransactionByHash": tx, "eth_getTransactionReceipt": rc, "eth_getBlockByNumber": block}
    return lambda host, method, n: ok(results[method])


def raw(content, **kwargs):
    return lambda host, method, n: httpx.Response(200, content=content, **kwargs)


def envelope(**fields):
    return json.dumps(dict({"jsonrpc": "2.0", "id": 1, "result": "0x1"}, **fields)).encode()


class Net:
    """Offline transport. script(host, method, n) returns a response or raises; n counts earlier calls of that pair."""

    def __init__(self, script):
        self.script, self.calls = script, []

    def __call__(self, request):
        method = json.loads(request.content)["method"]
        key = (request.url.host, method)
        n = self.calls.count(key)
        self.calls.append(key)
        return self.script(*key, n)


class Base(unittest.TestCase):
    def setUp(self):
        self.sleeps = []

        async def sleep(seconds):
            self.sleeps.append(seconds)

        for patcher in (patch.object(r.asyncio, "sleep", sleep), patch("socket.socket.connect", side_effect=AssertionError("network"))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def observe(self, script, node=A):
        net = Net(script)

        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(net)) as client:
                return await r.observe(client, node, H)

        return asyncio.run(go()), net

    def check(self, script, claim="1"):
        net, real = Net(script), httpx.AsyncClient
        with patch.object(r.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(net), **kw)):
            return asyncio.run(r.check_recovery([H], D, S, claim)), net

    def assertSanitized(self, report):
        self.assertNotIn(MARK, json.dumps(report))
        for row in report["rows"]:
            for detail in row.get("details", []):
                self.assertEqual(set(detail), {"node", "reason"})
                self.assertIn(detail["node"], r.NODES)
                self.assertIn(detail["reason"], REASONS)


class Retries(Base):
    def test_success_uses_three_fixed_read_only_methods(self):
        row, net = self.observe(good)
        self.assertEqual(row, ROW)
        self.assertEqual([m for _, m in net.calls], list(METHODS))
        self.assertEqual(self.sleeps, [0.8] * 3)

    def test_retry_after_within_limit_retries_once(self):
        for header, wait in [("2", 2), ("1", 2), ("6", 6), (None, 3)]:
            self.sleeps.clear()

            def script(host, method, n, header=header):
                if method == "eth_getTransactionByHash" and n == 0:
                    return httpx.Response(429, headers={"Retry-After": header} if header else {})
                return good(host, method, n)

            with self.subTest(header=header):
                row, net = self.observe(script)
                self.assertEqual(row, ROW)
                self.assertEqual(self.sleeps, [0.8, wait, 0.8, 0.8])
                self.assertEqual(len(net.calls), 4)

    def test_long_or_odd_retry_after_is_not_waited_for(self):
        for header in ("7", "60", "3600", "abc", "-1", "1.5", "", "0x2", "9" * 5000, "Wed, 21 Oct 2026 07:28:00 GMT"):
            self.sleeps.clear()
            with self.subTest(header=header[:12]):
                gap, net = self.observe(lambda h, m, n, v=header: httpx.Response(429, headers={"Retry-After": v}))
                self.assertEqual(gap, r.Gap("unavailable", "http_429"))
                self.assertEqual(len(net.calls), 1)
                self.assertEqual(self.sleeps, [0.8])

    def test_persistent_429_stops_after_one_retry(self):
        gap, net = self.observe(lambda h, m, n: httpx.Response(429))
        self.assertEqual(gap, r.Gap("unavailable", "http_429"))
        self.assertEqual(len(net.calls), 2)
        self.assertEqual(self.sleeps, [0.8, 3])

    def test_status_codes(self):
        for code, reason, calls in [
            (500, "http_5xx", 1),
            (502, "http_5xx", 2),
            (503, "http_5xx", 2),
            (504, "http_5xx", 2),
            (403, "http_4xx", 1),
            (404, "http_4xx", 1),
            (204, "http_other", 1),
            (302, "http_other", 1),
        ]:
            with self.subTest(code=code):
                gap, net = self.observe(lambda h, m, n, c=code: httpx.Response(c, content=MARK.encode(), headers={"Location": MARK}))
                self.assertEqual(gap, r.Gap("unavailable", reason))
                self.assertEqual(len(net.calls), calls)

    def test_transient_errors_recover_after_one_retry(self):
        for error in (httpx.ReadTimeout(MARK), httpx.ConnectError(MARK)):

            def script(host, method, n, error=error):
                if method == "eth_getTransactionReceipt" and n == 0:
                    raise error
                return good(host, method, n)

            self.sleeps.clear()
            with self.subTest(error=type(error).__name__):
                row, _ = self.observe(script)
                self.assertEqual(row, ROW)
                self.assertEqual(self.sleeps, [0.8, 0.8, 0.5, 0.8])

        row, _ = self.observe(lambda h, m, n: httpx.Response(503) if n == 0 and m == "eth_getBlockByNumber" else good(h, m, n))
        self.assertEqual(row, ROW)

    def test_timeout_and_transport_reasons(self):
        for error, reason in [
            (httpx.ReadTimeout(MARK), "timeout"),
            (httpx.ConnectTimeout(MARK), "timeout"),
            (httpx.ConnectError(MARK), "transport"),
            (httpx.RemoteProtocolError(MARK), "transport"),
            (OSError(MARK), "transport"),
        ]:
            with self.subTest(error=type(error).__name__):
                self.sleeps.clear()

                def script(host, method, n, error=error):
                    raise error

                gap, net = self.observe(script)
                self.assertEqual(gap, r.Gap("unavailable", reason))
                self.assertEqual(len(net.calls), 2)
                self.assertEqual(self.sleeps, [0.8, 0.5])

    def test_overall_deadline_covers_retries(self):
        async def stall(request):
            await REAL_SLEEP(5)

        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(stall)) as client:
                return await r.observe(client, A, H)

        with patch.object(r, "DEADLINE", 0.05):
            self.assertEqual(asyncio.run(go()), r.Gap("unavailable", "timeout"))
        self.assertEqual(r.DEADLINE, 14)


class Strictness(Base):
    def test_malformed_rpc_json(self):
        bodies = {
            "not json": b"not json " + MARK.encode(),
            "empty": b"",
            "array": b"[]",
            "string": b'"x"',
            "bad utf8": b"\xff\xfe\xfa",
            "nan": b'{"jsonrpc":"2.0","id":1,"result":NaN}',
            "duplicate key": b'{"jsonrpc":"2.0","id":1,"id":1,"result":"0x1"}',
            "deep nesting": b"[" * 200_000,
            "wrong version": envelope(jsonrpc="1.0"),
            "no version": envelope(jsonrpc=None),
            "id 2": envelope(id=2),
            "id text": envelope(id="1"),
            "id bool": envelope(id=True),
            "id float": b'{"jsonrpc":"2.0","id":1.0,"result":"0x1"}',
            "id null": envelope(id=None),
            "id missing": b'{"jsonrpc":"2.0","result":"0x1"}',
            "result absent": b'{"jsonrpc":"2.0","id":1}',
            "error and result": envelope(error={"code": -1, "message": MARK}),
        }
        for name, body in bodies.items():
            with self.subTest(name):
                gap, net = self.observe(raw(body))
                self.assertEqual(gap, r.Gap("unavailable", "invalid_response"))
                self.assertEqual(len(net.calls), 1)
        gap, _ = self.observe(raw(b"garbage", headers={"Content-Encoding": "gzip"}))
        self.assertEqual(gap, r.Gap("unavailable", "invalid_response"))

    def test_explicit_error_and_null_result(self):
        error = json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32005, "message": MARK, "data": MARK}}).encode()
        self.assertEqual(self.observe(raw(error))[0], r.Gap("unavailable", "rpc_error"))
        null = b'{"jsonrpc":"2.0","id":1,"result":null}'
        self.assertEqual(self.observe(raw(null))[0], r.Gap("unavailable", "not_found"))
        for method in METHODS:
            with self.subTest(method):

                def script(host, called, n, method=method):
                    return ok(None) if called == method else good(host, called, n)

                self.assertEqual(self.observe(script)[0], r.Gap("unavailable", "not_found"))

    def test_malformed_error_object_is_invalid_response(self):
        errors = {
            "string": MARK,
            "null": None,
            "list": [],
            "empty": {},
            "code text": {"code": "-32005", "message": MARK},
            "code bool": {"code": True, "message": MARK},
            "code float": {"code": -32005.0, "message": MARK},
            "code null": {"code": None, "message": MARK},
            "no code": {"message": MARK},
            "no message": {"code": -32005},
            "message number": {"code": -32005, "message": 5},
            "message null": {"code": -32005, "message": None},
        }
        for name, error in errors.items():
            with self.subTest(name):
                body = json.dumps({"jsonrpc": "2.0", "id": 1, "error": error}).encode()
                gap, net = self.observe(raw(body))
                self.assertEqual(gap, r.Gap("unavailable", "invalid_response"))
                self.assertEqual(len(net.calls), 1)
                self.assertNotIn(MARK, repr(gap))
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": 0, "message": ""}}).encode()
        self.assertEqual(self.observe(raw(body))[0], r.Gap("unavailable", "rpc_error"))

    def test_two_megabyte_cap(self):
        base = envelope(result="0x1")
        at_limit = base + b" " * (r.LIMIT - len(base))
        self.assertEqual(len(at_limit), 2_000_000)
        gap, _ = self.observe(raw(at_limit))
        self.assertEqual(gap, r.Gap("unavailable", "invalid_data"))  # parses, then fails as data
        gap, net = self.observe(raw(at_limit + b" "))
        self.assertEqual(gap, r.Gap("unavailable", "too_large"))
        self.assertEqual(len(net.calls), 1)

    def test_bad_data_is_unavailable_and_never_echoed(self):
        other = "0x" + "7" * 64
        cases = {
            "tx hash": dict(tx=TX | dict(hash=other)),
            "receipt hash": dict(rc=RC | dict(transactionHash=other)),
            "other chain": dict(tx=TX | dict(chainId="0x2")),
            "bad chain id": dict(tx=TX | dict(chainId=MARK)),
            "bad status": dict(rc=RC | dict(status="0x2")),
            "bad value": dict(tx=TX | dict(value=MARK)),
            "bad sender": dict(tx=TX | dict(**{"from": MARK}), rc=RC | dict(**{"from": MARK})),
            "receipt mismatch": dict(rc=RC | dict(blockNumber="0x6")),
            "wrong block": dict(block=BLOCK | dict(hash=other)),
            "not included": dict(block=BLOCK | dict(transactions=[other])),
            "tx not object": dict(tx=MARK),
            "pending": dict(tx=TX | dict(blockNumber=None), rc=RC | dict(blockNumber=None)),
            "missing field": dict(tx={k: v for k, v in TX.items() if k != "value"}),
        }
        for name, parts in cases.items():
            with self.subTest(name):
                gap, net = self.observe(serving(**parts))
                self.assertEqual(gap, r.Gap("unavailable", "invalid_data"))
                self.assertNotIn(MARK, repr(gap))


class Unsupported(Base):
    def test_clear_unsupported_shapes(self):
        no_chain = {k: v for k, v in TX.items() if k != "chainId"}
        no_status = {k: v for k, v in RC.items() if k != "status"}
        cases = [
            ("missing chainId", dict(tx=no_chain, rc=RC), "missing_chain_id"),
            ("null chainId", dict(tx=TX | dict(chainId=None), rc=RC), "missing_chain_id"),
            ("contract creation", dict(tx=TX | dict(to=None), rc=RC | dict(to=None)), "contract_creation"),
            ("absent status", dict(rc=no_status), "missing_status"),
        ]
        digests = {}
        for name, parts, reason in cases:
            with self.subTest(name):
                gap = self.observe(serving(**parts))[0]
                self.assertEqual((gap.kind, gap.reason), ("unsupported", reason))
                self.assertRegex(gap.digest, r"\A[0-9a-f]{64}\Z")
                self.assertEqual(gap, r.Gap("unsupported", reason, gap.digest))
                digests[name] = gap.digest
        # Absent and null chainId normalize to the same marker; other shapes differ.
        self.assertEqual(digests["missing chainId"], digests["null chainId"])
        self.assertEqual(len(set(digests.values())), 3)

    def test_identity_is_validated_before_unsupported(self):
        other = "0x" + "7" * 64
        no_chain = {k: v for k, v in TX.items() if k != "chainId"}
        no_status = {k: v for k, v in RC.items() if k != "status"}
        cases = {
            "other tx, no chainId": dict(tx=no_chain | dict(hash=other)),
            "other receipt, no status": dict(rc=no_status | dict(transactionHash=other)),
            "creation, receipt has a recipient": dict(tx=TX | dict(to=None)),
            "creation, wrong block": dict(tx=TX | dict(to=None), rc=RC | dict(to=None), block=BLOCK | dict(hash=other)),
            "creation, not included": dict(tx=TX | dict(to=None), rc=RC | dict(to=None), block=BLOCK | dict(transactions=[other])),
            "no chainId, wrong block": dict(tx=no_chain, block=BLOCK | dict(number="0x9")),
            "no status, receipt mismatch": dict(rc=no_status | dict(blockHash="0x" + "8" * 64)),
        }
        for name, parts in cases.items():
            with self.subTest(name):
                self.assertEqual(self.observe(serving(**parts))[0], r.Gap("unavailable", "invalid_data"))

    def test_wrong_chain_is_not_unsupported(self):
        self.assertEqual(self.observe(serving(tx=TX | dict(chainId="0x2")))[0].kind, "unavailable")


class Reconcile(Base):
    def run_views(self, one, two):
        return r.reconcile([H], D, S, 1, [{H: one}, {H: two}])

    def test_matrix(self):
        gone = r.Gap("unavailable", "timeout")
        busy = r.Gap("unavailable", "http_429")
        creation = r.Gap("unsupported", "contract_creation")
        status = r.Gap("unsupported", "missing_status")

        def d(*pairs):
            return [dict(node=node, reason=reason) for node, reason in pairs]

        cases = [
            ("row+unavailable", ROW, busy, "unavailable", d((B, "http_429"))),
            ("unavailable+row", gone, ROW, "unavailable", d((A, "timeout"))),
            ("both unavailable", gone, busy, "unavailable", d((A, "timeout"), (B, "http_429"))),
            ("unavailable+unsupported", gone, creation, "unavailable", d((A, "timeout"), (B, "contract_creation"))),
            ("both unsupported", creation, creation, "unsupported", d((A, "contract_creation"), (B, "contract_creation"))),
            ("unsupported reasons differ", creation, status, "disagreement", d((A, "contract_creation"), (B, "missing_status"))),
            ("row+unsupported", ROW, creation, "disagreement", d((B, "contract_creation"))),
            ("rows differ", ROW, ROW | dict(wei="2"), "disagreement", None),
        ]
        for name, one, two, decision, details in cases:
            with self.subTest(name):
                report = self.run_views(one, two)
                row = report["rows"][0]
                self.assertEqual(row["decision"], decision)
                self.assertEqual(row.get("details"), details)
                self.assertEqual((report["verdict"], report["delta_eth"], report["confirmed_subtotal_eth"]), ("incomplete", None, "0"))
                self.assertSanitized(report)

    def test_saved_reports_reproduce_with_identical_digests(self):
        for name in ("recovery-51000.json", "recovery-102012.json"):
            saved = json.loads(Path(__file__).with_name("evidence").joinpath(name).read_text())
            rows = {
                x["hash"]: {k: v for k, v in x.items() if k not in ("hash", "source", "decision")}
                for x in saved["rows"]
                if x["decision"] != "duplicate"
            }
            claim = r.amount(saved["claim_eth"])
            with self.subTest(name):
                self.assertEqual(r.reconcile(CASE["hashes"], D, S, claim, [rows, rows]), saved)

    def test_unresolved_row_does_not_hide_other_rows(self):
        report = r.reconcile([H, J], D, S, 5, [{H: ROW, J: ROW}, {H: ROW, J: r.Gap("unsupported", "missing_status")}])
        self.assertEqual([x["decision"] for x in report["rows"]], ["counted", "disagreement"])
        self.assertEqual((report["verdict"], report["delta_eth"], report["confirmed_subtotal_eth"]), ("incomplete", None, r.eth(1)))

    def test_legacy_none_and_junk_views_are_unavailable(self):
        for junk in (None, {}, "x", 7):
            with self.subTest(junk=junk):
                report = self.run_views(ROW, junk)
                self.assertEqual(report["rows"][0]["decision"], "unavailable")
                self.assertEqual(report["rows"][0]["details"], [dict(node=B, reason="unknown")])
                self.assertEqual((report["verdict"], report["delta_eth"]), ("incomplete", None))

    def test_missing_view_key_is_an_unknown_gap(self):
        for views, details in (
            ([{H: ROW}, {}], [dict(node=B, reason="unknown")]),
            ([{}, {H: ROW}], [dict(node=A, reason="unknown")]),
            ([{}, {}], [dict(node=A, reason="unknown"), dict(node=B, reason="unknown")]),
        ):
            with self.subTest(details=details):
                report = r.reconcile([H], D, S, 1, views)
                self.assertEqual((report["rows"][0]["decision"], report["rows"][0]["details"]), ("unavailable", details))
                self.assertEqual((report["verdict"], report["delta_eth"], report["confirmed_subtotal_eth"]), ("incomplete", None, "0"))

    def test_successful_report_is_unchanged_by_the_retry_layer(self):
        report, net = self.check(good, claim=r.eth(1))
        self.assertEqual(report, r.reconcile([H], D, S, 1, [{H: ROW}, {H: ROW}]))
        self.assertEqual((report["verdict"], report["rows"][0]["decision"]), ("match", "counted"))
        self.assertNotIn("details", report["rows"][0])
        self.assertEqual({host for host, _ in net.calls}, {HOST_A, HOST_B})
        self.assertEqual({m for _, m in net.calls}, set(METHODS))


class Pipeline(Base):
    def test_one_provider_throttled(self):
        def script(host, method, n):
            if host == HOST_B:
                return httpx.Response(429, content=MARK.encode(), headers={"Retry-After": "60"})
            return good(host, method, n)

        report, net = self.check(script)
        row = report["rows"][0]
        self.assertEqual((row["decision"], row["details"]), ("unavailable", [dict(node=B, reason="http_429")]))
        self.assertEqual((report["verdict"], report["delta_eth"]), ("incomplete", None))
        self.assertEqual(report["confirmed_subtotal_eth"], "0")
        self.assertEqual(net.calls.count((HOST_B, "eth_getTransactionByHash")), 1)
        self.assertSanitized(report)

    def test_both_providers_fail_differently(self):
        def script(host, method, n):
            if host == HOST_A:
                raise httpx.ReadTimeout(MARK)
            return httpx.Response(200, content=b'{"jsonrpc":"2.0","id":1,"note":"' + MARK.encode() + b'"}')

        report, _ = self.check(script)
        details = report["rows"][0]["details"]
        self.assertEqual(report["rows"][0]["decision"], "unavailable")
        self.assertEqual(details, [dict(node=A, reason="timeout"), dict(node=B, reason="invalid_response")])
        self.assertSanitized(report)

    def test_both_providers_agree_on_unsupported(self):
        report, _ = self.check(serving(tx=TX | dict(to=None), rc=RC | dict(to=None)))
        row = report["rows"][0]
        self.assertEqual(row["decision"], "unsupported")
        self.assertEqual(row["details"], [dict(node=A, reason="contract_creation"), dict(node=B, reason="contract_creation")])
        self.assertEqual((report["verdict"], report["delta_eth"], report["confirmed_subtotal_eth"]), ("incomplete", None, "0"))

    def test_same_unsupported_reason_with_different_fields_is_disagreement(self):
        other = "0x" + "8" * 64
        variants = {
            "value": dict(value="0x2"),
            "block hash": dict(blockHash=other),
            "sender": {"from": D},
            "index": dict(transactionIndex="0x1"),
        }
        for name, change in variants.items():
            tx_b = TX | dict(to=None) | change
            rc_b = RC | dict(to=None) | {k: tx_b[k] for k in ("blockHash", "transactionIndex", "from")}
            block_b = BLOCK | dict(hash=tx_b["blockHash"], transactions=[other, H] if name == "index" else [H])
            sources = {HOST_A: (TX | dict(to=None), RC | dict(to=None), BLOCK), HOST_B: (tx_b, rc_b, block_b)}

            def script(host, method, n, sources=sources):
                return ok(dict(zip(METHODS, sources[host], strict=True))[method])

            with self.subTest(name):
                # Each provider's response is individually valid on its own.
                self.assertEqual(self.observe(script, A)[0].reason, "contract_creation")
                self.assertEqual(self.observe(script, B)[0].reason, "contract_creation")
                report, _ = self.check(script)
                row = report["rows"][0]
                self.assertEqual(row["decision"], "disagreement")
                self.assertEqual(row["details"], [dict(node=A, reason="contract_creation"), dict(node=B, reason="contract_creation")])
                self.assertEqual(set(row), {"hash", "source", "decision", "details"})
                self.assertEqual((report["verdict"], report["delta_eth"], report["confirmed_subtotal_eth"]), ("incomplete", None, "0"))
                self.assertSanitized(report)
                self.assertTrue(demo.valid(dict(CASE, hashes=[H], claim_eth="1"), report))

    def test_same_unsupported_fields_from_absent_or_null_chain_id_agree(self):
        no_chain = {k: v for k, v in TX.items() if k != "chainId"}
        report, _ = self.check(
            lambda h, m, n: ok((no_chain if h == HOST_A else TX | dict(chainId=None)) if m == "eth_getTransactionByHash" else METHODS[m])
        )
        self.assertEqual(report["rows"][0]["decision"], "unsupported")
        self.assertTrue(demo.valid(dict(CASE, hashes=[H], claim_eth="1"), report))

    def test_mixed_providers_conflict(self):
        no_chain = {k: v for k, v in TX.items() if k != "chainId"}

        def script(host, method, n):
            return ok(no_chain if host == HOST_B and method == "eth_getTransactionByHash" else METHODS[method])

        report, _ = self.check(script)
        row = report["rows"][0]
        self.assertEqual((row["decision"], row["details"]), ("disagreement", [dict(node=B, reason="missing_chain_id")]))
        self.assertEqual((report["verdict"], report["delta_eth"]), ("incomplete", None))

    def test_untrusted_text_never_reaches_the_report(self):
        poisoned = TX | dict(note=MARK, value=MARK)
        scripts = [
            serving(tx=poisoned),
            lambda h, m, n: httpx.Response(500, content=MARK.encode(), headers={"X-Note": MARK}),
            lambda h, m, n: httpx.Response(429, headers={"Retry-After": MARK}),
            lambda h, m, n: (_ for _ in ()).throw(httpx.ConnectError(MARK)),
            raw(envelope(error={"code": 1, "message": MARK})[:-1] + b',"extra":"' + MARK.encode() + b'"}'),
            raw(json.dumps({"jsonrpc": "2.0", "id": MARK, "result": MARK}).encode()),
        ]
        for i, script in enumerate(scripts):
            with self.subTest(i=i):
                report, _ = self.check(script)
                self.assertSanitized(report)
                self.assertEqual(report["rows"][0]["decision"], "unavailable")


class Cli(unittest.TestCase):
    def main(self, outcome, *args):
        out, err = io.StringIO(), io.StringIO()
        mock = AsyncMock(side_effect=outcome) if isinstance(outcome, BaseException) else AsyncMock(return_value=outcome)
        with patch.object(demo, "run", mock), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = demo.main(["demo.py", *args])
        return code, out.getvalue(), err.getvalue(), mock

    def test_exit_codes_for_verdicts(self):
        missing = [{H: FULL_H, J: FULL_J}, {H: FULL_H}]
        cases = [
            ("match", 0, full()),
            ("mismatch", 1, full(FULL_J | dict(wei="1"))),
            ("incomplete", 2, full(r.Gap("unavailable", "http_429"))),
            ("incomplete", 2, full(FULL_J | dict(wei="2"), FULL_J)),
            ("incomplete", 2, full(r.Gap("unsupported", "missing_status"))),
            ("incomplete", 2, full(r.Gap("unsupported", "missing_status"), r.Gap("unsupported", "missing_status"))),
            ("incomplete", 2, full(r.Gap("unsupported", "missing_status"), r.Gap("unsupported", "contract_creation"))),
            ("incomplete", 2, full(views=missing)),
            ("incomplete", 2, full(views=[{H: r.Gap("unavailable", "timeout")}, {}])),
        ]
        for verdict, code, report in cases:
            with self.subTest(verdict, rows=[x["decision"] for x in report["rows"]]):
                self.assertEqual(report["verdict"], verdict)
                got, out, err, _ = self.main(report)
                self.assertEqual((got, err), (code, ""))
                self.assertEqual(json.loads(out)["verdict"], verdict)
                self.assertEqual(json.loads(out), report)

    def test_claim_override_binds_the_report(self):
        self.assertEqual(self.main(full(claim="2"), "2")[0], 1)
        self.assertEqual(self.main(full(claim="2"))[0], 3)
        self.assertEqual(self.main(full())[0], 0)
        self.assertEqual(self.main(full(), "51000.0")[0], 0)
        self.assertEqual(self.main(full(), "0")[0], 3)

    def test_invalid_reports_exit_3(self):
        good = full()
        incomplete = full(r.Gap("unavailable", "timeout"))
        rows = good["rows"]

        def edit(report, **fields):
            return redigest(report | fields)

        def row(i, report=good, **fields):
            return edit(report, rows=[x | fields if n == i else x for n, x in enumerate(report["rows"])])

        cases = {
            "bare verdict": {"verdict": "match"},
            "no rows": edit(good, rows=[]),
            "rows not list": edit(good, rows={}),
            "row not object": edit(good, rows=[rows[0], rows[1], "x"]),
            "tampered digest": good | dict(sha256="0" * 64),
            "missing digest": {k: v for k, v in good.items() if k != "sha256"},
            "tampered verdict": good | dict(verdict="mismatch"),
            "extra field": edit(good, note=MARK),
            "other network": edit(good, network="Ethereum testnet"),
            "other nodes": edit(good, nodes=list(r.NODES)[::-1]),
            "other scope": edit(good, scope=MARK),
            "other claim": full(claim="50999"),
            "other recipient": full(recipient="0x" + "1" * 40),
            "other sender": full(sender="0x" + "2" * 40),
            "hash order": redigest(r.reconcile([J, H, H], D, S, r.amount(CASE["claim_eth"]), [{H: FULL_H, J: FULL_J}] * 2)),
            "other hash": redigest(r.reconcile([H, H, "0x" + "7" * 64], D, S, r.amount(CASE["claim_eth"]), [{H: FULL_H}] * 2)),
            "fewer hashes": redigest(r.reconcile([H, J], D, S, r.amount(CASE["claim_eth"]), [{H: FULL_H, J: FULL_J}] * 2)),
            "wei hex": row(2, wei="0x1"),
            "wei int": row(2, wei=int(FULL_J["wei"])),
            "wei padded": row(2, wei="0" + FULL_J["wei"]),
            "wei negative": row(2, wei="-1"),
            "success as 1": row(2, success=1),
            "block as bool": row(2, block=True),
            "block as float": row(2, block=5.0),
            "bad block hash": row(2, block_hash=MARK),
            "naive time": row(2, time_utc="1970-01-01T00:00:02"),
            "upper sender": row(2, sender=S.upper().replace("0X", "0x")),
            "missing field": edit(good, rows=[rows[0], rows[1], {k: v for k, v in rows[2].items() if k != "success"}]),
            "row extra field": row(2, details=[]),
            "wrong decision": row(2, decision="no_eth"),
            "unknown decision": row(2, decision="maybe"),
            "duplicate as counted": edit(good, rows=[rows[0], rows[0], rows[2]]),
            "incomplete as match": edit(incomplete, verdict="match", delta_eth="0"),
            "incomplete with delta": edit(incomplete, delta_eth="-1000"),
            "incomplete subtotal": edit(incomplete, confirmed_subtotal_eth="51000"),
            "bad reason": row(2, incomplete, details=[dict(node=A, reason=MARK)]),
            "bad node": row(2, incomplete, details=[dict(node=MARK, reason="timeout")]),
            "detail extra key": row(2, incomplete, details=[dict(node=A, reason="timeout", note=MARK)]),
            "repeated node": row(2, incomplete, details=[dict(node=A, reason="timeout")] * 2),
            "node order": row(2, full(r.Gap("unavailable", "timeout"), r.Gap("unavailable", "timeout")), details=[
                dict(node=B, reason="timeout"), dict(node=A, reason="timeout")]),
            "no details": edit(incomplete, rows=[rows[0], rows[1], {k: v for k, v in incomplete["rows"][2].items() if k != "details"}]),
            "unavailable as unsupported": row(2, incomplete, decision="unsupported"),
            # Same unsupported reason as disagreement is now legitimate (different fields); see
            # test_same_reason_disagreement_shape_is_valid_and_strict. Unavailable gaps can never be a disagreement.
            "unavailable as disagreement": row(2, full(r.Gap("unavailable", "timeout"), r.Gap("unavailable", "timeout")),
                                               decision="disagreement"),
            "unavailable+unsupported as disagreement": row(2, full(r.Gap("unsupported", "missing_status"), r.Gap("unavailable", "timeout")),
                                                           decision="disagreement"),
        }  # fmt: skip
        for name, report in cases.items():
            with self.subTest(name):
                got, out, err, _ = self.main(report)
                self.assertEqual((got, out), (3, ""))
                self.assertEqual(err, "No verdict: check the MCP connection and case inputs.\n")

    def test_uint256_bounds_on_wei_block_and_index(self):
        top = 2**256 - 1
        self.assertEqual(len(str(top)), 78)
        accepted = [("max wei", 1, dict(wei=str(top))), ("max block", 0, dict(block=top)), ("max index", 0, dict(index=top))]
        for name, code, fields in accepted:
            with self.subTest(name):
                self.assertEqual(self.main(full(FULL_J | fields))[0], code)
        # Internally consistent reports built by reconcile itself (fresh digest), yet outside uint256.
        rejected = {
            "wei 2**256": dict(wei=str(top + 1)),
            "wei 78 nines": dict(wei="9" * 78),
            "wei 79 digits": dict(wei="1" + "0" * 78),
            "block 2**256": dict(block=top + 1),
            "index 2**256": dict(index=top + 1),
        }
        for name, fields in rejected.items():
            with self.subTest(name):
                report = full(FULL_J | fields)
                self.assertEqual(report, redigest(report))
                self.assertEqual(self.main(report)[:2], (3, ""))

    def test_zero_input_addresses_are_rejected(self):
        zero = "0x" + "0" * 40
        for field in ("sender", "recipient"):
            with self.subTest(field):
                report = full(**{field: zero})
                self.assertFalse(demo.valid(dict(CASE, **{field: zero}), report))
                with patch.object(Path, "read_text", return_value=json.dumps(dict(CASE, **{field: zero}))):
                    self.assertEqual(self.main(report)[:2], (3, ""))

    def test_same_reason_disagreement_shape_is_valid_and_strict(self):
        a, b = r.Gap("unsupported", "missing_status", "a"), r.Gap("unsupported", "missing_status", "b")
        report = full(b, a)
        row = report["rows"][2]
        self.assertEqual(
            (row["decision"], row["details"]), ("disagreement", [dict(node=A, reason="missing_status"), dict(node=B, reason="missing_status")])
        )
        self.assertNotIn('"a"', json.dumps(row))
        self.assertEqual(self.main(report)[0], 2)
        same = full(a, a)
        self.assertEqual((same["rows"][2]["decision"], self.main(same)[0]), ("unsupported", 2))
        # Same-reason disagreement is accepted only for unsupported reasons, never for unavailable ones.
        twice = [dict(node=A, reason="timeout"), dict(node=B, reason="timeout")]
        self.assertEqual(self.main(redigest(report | dict(rows=report["rows"][:2] + [row | dict(details=twice)])))[0], 3)

    def test_exit_3_prints_no_report_and_no_raw_text(self):
        failures = [
            RuntimeError(MARK),
            OSError(MARK),
            TimeoutError(MARK),
            ExceptionGroup(MARK, [ValueError(MARK)]),
            None,
            [],
            {},
            {"verdict": "maybe"},
            {"verdict": ["match"]},
            {"verdict": None},
        ]
        for outcome in failures:
            with self.subTest(outcome=repr(outcome)[:30]):
                got, out, err, _ = self.main(outcome)
                self.assertEqual((got, out), (3, ""))
                self.assertEqual(err, "No verdict: check the MCP connection and case inputs.\n")

    def test_argument_replaces_only_the_claim(self):
        _, _, _, mock = self.main({"verdict": "match"}, "abc")
        sent = mock.await_args.args[0]
        self.assertEqual(sent, dict(CASE, claim_eth="abc"))
        self.assertEqual(demo.CLIENT_TIMEOUT, 55)

    def test_bad_case_file_exits_3_with_sanitized_stderr(self):
        for text in (None, "{not json", "[]", '"x"', "null"):
            with self.subTest(text=text):
                err = io.StringIO()
                if text is None:
                    reader = patch.object(Path, "read_text", side_effect=FileNotFoundError(MARK))
                else:
                    reader = patch.object(Path, "read_text", return_value=text)
                with reader, contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(err):
                    code = demo.main(["demo.py", "abc"])
                self.assertEqual((code, out.getvalue()), (3, ""))
                self.assertEqual(err.getvalue(), "No verdict: check the MCP connection and case inputs.\n")


class Hardening(Base):
    def normalized(self, tx=TX, rc=RC, block=BLOCK):
        return r.normalize(H, tx, rc, block)

    def test_wrong_chain_never_becomes_unsupported(self):
        no_status = {k: v for k, v in RC.items() if k != "status"}
        for chain in ("0x2", "zz", 1, "", [], {}):
            for label, tx, rc in (
                ("creation", TX | dict(chainId=chain, to=None), RC | dict(to=None)),
                ("no status", TX | dict(chainId=chain), no_status),
            ):
                with self.subTest(chain=chain, shape=label), self.assertRaises((ValueError, TypeError, KeyError, OverflowError)):
                    self.normalized(tx, rc)
        row, _ = self.observe(serving(tx=TX | dict(chainId="0x2", to=None), rc=RC | dict(to=None)))
        self.assertEqual((row.kind, row.reason), ("unavailable", "invalid_data"))

    def test_bad_available_fields_beat_unsupported_labels(self):
        no_chain = {k: v for k, v in TX.items() if k != "chainId"}
        for name, tx, block in (
            ("sender", no_chain | {"from": "0x12"}, BLOCK),
            ("recipient", no_chain | dict(to="0x12"), BLOCK),
            ("value", no_chain | dict(value="zz"), BLOCK),
            ("timestamp", no_chain, BLOCK | dict(timestamp="zz")),
        ):
            with self.subTest(name), self.assertRaises((ValueError, TypeError, KeyError)):
                self.normalized(tx, RC, block)
        with self.assertRaises(ValueError):
            self.normalized(TX | dict(to=None), RC | dict(to=None, status="0x7"))
        with self.assertRaises(r.Fail) as ctx:
            self.normalized(no_chain)
        self.assertEqual(ctx.exception.reason, "missing_chain_id")

    def test_timestamp_oserror_is_invalid_data(self):
        with patch.object(r, "datetime") as fake:
            fake.fromtimestamp.side_effect = OSError(MARK)
            row, _ = self.observe(good)
        self.assertEqual((row.kind, row.reason), ("unavailable", "invalid_data"))
        huge = BLOCK | dict(timestamp=hex(2**62))
        row, _ = self.observe(serving(block=huge))
        self.assertEqual((row.kind, row.reason), ("unavailable", "invalid_data"))


class ChunkStream(httpx.AsyncByteStream):
    """A real asynchronous byte stream that records how many chunks were actually pulled."""

    def __init__(self, chunks):
        self.chunks, self.reads = chunks, 0

    async def __aiter__(self):
        for chunk in self.chunks:
            self.reads += 1
            yield chunk


class InputHygiene(Base):
    def streamed(self, chunks, **headers):
        stream = ChunkStream(chunks)
        return stream, lambda host, method, n: httpx.Response(200, headers=headers, stream=stream)

    def request(self, script):
        net = Net(script)

        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(net)) as client:
                return await r.request_once(client, A, "eth_getBlockByNumber", [])

        return asyncio.run(go()), net

    def test_accept_encoding_identity_is_requested(self):
        seen = []

        def script(host, method, n):
            return ok("0x1")

        net = Net(script)

        def handler(request):
            seen.append(request.headers["accept-encoding"])
            return net(request)

        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await r.request_once(client, A, "eth_blockNumber", [])

        self.assertEqual(asyncio.run(go()), "0x1")
        self.assertEqual(seen, ["identity"])

    def test_non_identity_encoding_refused_before_any_read(self):
        for value in ("gzip", "br", "deflate", "identity, gzip", "gzip, identity", "GZIP"):
            with self.subTest(value):
                stream, script = self.streamed([envelope()], **{"Content-Encoding": value})
                with self.assertRaises(r.Fail) as ctx:
                    self.request(script)
                self.assertEqual(ctx.exception.reason, "invalid_response")
                self.assertEqual(stream.reads, 0)

    def test_preloaded_encoded_response_is_refused(self):
        with self.assertRaises(r.Fail) as ctx:
            self.request(raw(envelope(), headers={"Content-Encoding": "gzip"}))
        self.assertEqual(ctx.exception.reason, "invalid_response")

    def test_identity_stream_is_accepted(self):
        body = envelope()
        stream, script = self.streamed([body[:10], body[10:]], **{"Content-Encoding": "identity"})
        result, _ = self.request(script)
        self.assertEqual((result, stream.reads), ("0x1", 2))

    def test_cap_applies_across_chunks_before_extending(self):
        _, script = self.streamed([b" " * (r.LIMIT - 5), b" " * 10, b" " * 10])
        with self.assertRaises(r.Fail) as ctx:
            self.request(script)
        self.assertEqual(ctx.exception.reason, "too_large")

    def test_preloaded_content_over_cap_is_too_large(self):
        with self.assertRaises(r.Fail) as ctx:
            self.request(raw(b" " * (r.LIMIT + 1)))
        self.assertEqual(ctx.exception.reason, "too_large")

    def test_null_and_absent_status_are_the_same_missing_status(self):
        null_rc = RC | dict(status=None)
        absent_rc = {k: v for k, v in RC.items() if k != "status"}
        for rc in (null_rc, absent_rc):
            with self.assertRaises(r.Fail) as ctx:
                r.normalize(H, TX, rc, BLOCK)
            self.assertEqual(ctx.exception.reason, "missing_status")
        digests = []
        for rc in (null_rc, absent_rc):
            row, _ = self.observe(serving(rc=rc))
            self.assertEqual((row.kind, row.reason), ("unsupported", "missing_status"))
            digests.append(row.digest)
        self.assertEqual(digests[0], digests[1])

    def test_mixed_providers_null_vs_absent_status_agree(self):
        absent_rc = {k: v for k, v in RC.items() if k != "status"}

        def script(host, method, n):
            rc = RC | dict(status=None) if host == HOST_A else absent_rc
            return serving(rc=rc)(host, method, n)

        report, _ = self.check(script)
        self.assertEqual(report["rows"][0]["decision"], "unsupported")
        self.assertNotIn("disagreement", json.dumps(report))

    def test_invalid_non_null_status_is_still_rejected(self):
        for bad in ("0x2", "", 1, False, [], {}):
            with self.subTest(bad), self.assertRaises((ValueError, TypeError)):
                r.normalize(H, TX, RC | dict(status=bad), BLOCK)


if __name__ == "__main__":
    unittest.main()
