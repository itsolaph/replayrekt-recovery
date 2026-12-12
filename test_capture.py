"""Offline tests for verify_capture.py. They run on temporary copies of the data."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

import verify_capture as vc

HERE = Path(__file__).resolve().parent
REPORT = "recovery-102012.json"


class CaptureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        shutil.copy(HERE / "case.json", self.root / "case.json")
        shutil.copytree(HERE / "evidence", self.root / "evidence")

    def read(self, name):
        return json.loads((self.root / "evidence" / name).read_text())

    def write(self, name, data):
        (self.root / "evidence" / name).write_text(json.dumps(data, indent=2))

    def reject(self, fragment):
        with self.assertRaises(vc.VerificationError) as ctx:
            vc.verify(self.root)
        self.assertIn(fragment, str(ctx.exception))

    def edit_report(self, mutate, reseal=True):
        """Mutate the mismatch report and keep the trace response in step with it."""
        report = self.read(REPORT)
        mutate(report)
        if reseal:
            report["sha256"] = vc.checksum(report)
        self.write(REPORT, report)
        trace = self.read("agent-trace.json")
        trace["response"] = report
        self.write("agent-trace.json", trace)

    def test_valid_capture(self):
        _, results = vc.verify(self.root)
        self.assertEqual(results["102012"][:2], (51000 * vc.UNIT, -51012 * vc.UNIT))
        self.assertEqual(results["51000"][:2], (51000 * vc.UNIT, 0))
        self.assertIn("not authentication", vc.summarize(results))

    def test_repository_data_is_valid(self):
        vc.verify(HERE)

    def test_corrupt_value_breaks_checksum(self):
        self.edit_report(lambda r: r["rows"][0].update(wei="52000000000000000000000"), reseal=False)
        self.reject("checksum does not match")

    def test_recomputed_checksum_with_wrong_inclusion(self):
        def mutate(report):
            report["rows"][2]["decision"] = "counted"
            report["confirmed_subtotal_eth"] = "51012"
            report["delta_eth"] = "-51000"

        self.edit_report(mutate)
        self.reject("contradicts its evidence")

    def test_recomputed_checksum_with_wrong_subtotal(self):
        def mutate(report):
            report["confirmed_subtotal_eth"] = "51012"
            report["delta_eth"] = "-51000"

        self.edit_report(mutate)
        self.reject("subtotal differs")

    def test_recomputed_checksum_with_wrong_verdict(self):
        self.edit_report(lambda r: r.update(verdict="match"))
        self.reject("verdict")

    def test_duplicate_must_stay_a_duplicate(self):
        self.edit_report(lambda r: r["rows"][1].update(decision="counted"))
        self.reject("duplicate")

    def test_incomplete_row_rejected(self):
        self.edit_report(lambda r: r["rows"][2].update(decision="unavailable"))
        self.reject("row 3")

    def test_row_order_enforced(self):
        self.edit_report(lambda r: r["rows"].reverse())
        self.reject("cited order")

    def test_changed_trace_arguments(self):
        trace = self.read("agent-trace.json")
        trace["arguments"]["claim_eth"] = "51000"
        self.write("agent-trace.json", trace)
        self.reject("trace arguments differ")

    def test_changed_trace_hash_order(self):
        trace = self.read("agent-trace.json")
        trace["arguments"]["hashes"].reverse()
        self.write("agent-trace.json", trace)
        self.reject("trace arguments differ")

    def test_wrong_trace_response(self):
        trace = self.read("agent-trace.json")
        trace["response"] = self.read("recovery-51000.json")
        self.write("agent-trace.json", trace)
        self.reject("trace response differs")

    def test_trace_response_with_recomputed_checksum(self):
        trace = self.read("agent-trace.json")
        trace["response"]["delta_eth"] = "0"
        trace["response"]["sha256"] = vc.checksum(trace["response"])
        self.write("agent-trace.json", trace)
        self.reject("trace response differs")

    def test_wrong_trace_identity(self):
        trace = self.read("agent-trace.json")
        trace["tool"] = "mcp__other__check_recovery"
        self.write("agent-trace.json", trace)
        self.reject("trace tool")

    def test_duplicate_json_key_rejected(self):
        path = self.root / "case.json"
        path.write_text(path.read_text().replace('"claim_eth": "51000"', '"claim_eth": "1", "claim_eth": "51000"'))
        self.reject("duplicate JSON key")

    def test_missing_file_is_rejection(self):
        (self.root / "evidence" / "agent-trace.json").unlink()
        self.reject("cannot read")

    def edit_both(self, mutate_51000, mutate_102012=None):
        """Edit the 51000 report; optionally edit the mismatch report and keep the trace in step."""
        report = self.read("recovery-51000.json")
        mutate_51000(report)
        report["sha256"] = vc.checksum(report)
        self.write("recovery-51000.json", report)
        if mutate_102012:
            self.edit_report(mutate_102012)

    def test_changed_12_eth_row_with_rechecksum(self):
        self.edit_report(lambda r: r["rows"][2].update(wei="13000000000000000000"))
        self.reject("12 ETH")

    def test_changed_12_eth_row_in_both_reports(self):
        def mutate(report):
            report["rows"][2]["wei"] = "13000000000000000000"

        self.edit_both(mutate, mutate)
        self.reject("12 ETH")

    def test_coherent_but_different_51000_baseline(self):
        def mutate(report):
            report["rows"][0]["wei"] = "52000000000000000000000"
            report["confirmed_subtotal_eth"] = "52000"
            report["delta_eth"] = "1000"
            report["verdict"] = "mismatch"

        self.edit_both(mutate)
        self.reject("51000 ETH")

    def test_coherent_different_baseline_in_both_reports(self):
        def mutate(report):
            report["rows"][0]["wei"] = "52000000000000000000000"
            report["confirmed_subtotal_eth"] = "52000"
            report["delta_eth"] = "-50012" if report["claim_eth"] == "102012" else "1000"
            report["verdict"] = "mismatch"

        self.edit_both(mutate, mutate)
        self.reject("51000 ETH")

    def test_inconsistent_cross_report_metadata(self):
        self.edit_both(lambda r: r.update(nodes=["https://example.invalid"]))
        self.reject("node list differs")

    def test_cross_report_rows_must_be_equal(self):
        self.edit_both(lambda r: r["rows"][0].update(block=r["rows"][0]["block"] + 1))
        self.reject("reports disagree on rows")

    def test_cross_report_pair_must_be_equal(self):
        self.edit_both(lambda r: r.update(recipient="0x" + "1" * 40))
        self.reject("address pair differs")

    def test_verdict_independent_of_stored_totals(self):
        self.edit_both(lambda r: r.update(verdict="mismatch"))
        self.reject("verdict")


if __name__ == "__main__":
    unittest.main()
