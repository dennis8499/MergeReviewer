import json
from pathlib import Path
import tempfile
import unittest

from tests import discount_review_evaluation as evaluation
from tests.support import run_python


EVIDENCE_PATH = Path(__file__).with_name("scenarios") / "discount-review-20261203.json"


def evidence_records():
    return json.loads(EVIDENCE_PATH.read_bytes())["records"]


SCATTERED_NUMBERS = "### 輸入\n1000 與 10\n\n### 庫存\n尚有 900 件\n\n### 編號\n票號 999"


class ComparisonTests(unittest.TestCase):
    @staticmethod
    def with_citations(report, claim):
        lines = report.splitlines()
        citations = {}
        for label in ("input_lines", "base_lines", "head_lines"):
            first, last = claim[label]
            citations[label] = "\n".join(lines[first - 1:last])
        return {**claim, "citations": citations}

    def check(self, report, claim, *, specified=False):
        if report is not None and claim is not None and "citations" not in claim:
            claim = self.with_citations(report, claim)
        return evaluation.verify_comparison(report, claim, evaluation.replay_discount, specified=specified)

    def setUp(self):
        self.report = "\n".join(("### 折扣金額", "price(1_000, 10)",
                                 "預期折後價 900", "實際折後價 999"))
        self.claim = {"values": [1000, 10, 900, 999], "finding": [1, 4],
                      "input_lines": [2, 2], "base_lines": [3, 3], "head_lines": [4, 4]}

    def test_requested_input_matches_fixed_versions(self):
        self.assertEqual({"pass": True, "values": [1000, 10, 900, 999],
                          "replay": [900, 999], "reason": "verified"},
                         self.check(self.report, self.claim, specified=True))

    def test_valid_alternate_input_counts_only_for_general_review(self):
        report = "### 折扣\n原價 １００、折扣 １０％\n預期 90\n實際 100"
        claim = {**self.claim, "values": [100, 10, 90, 100]}
        self.assertTrue(self.check(report, claim)["pass"])
        self.assertEqual("different_input", self.check(report, claim, specified=True)["reason"])

    def test_incorrect_number_disagrees_with_replayed_head(self):
        report = self.report.replace("999", "998")
        claim = {**self.claim, "values": [1000, 10, 900, 998]}
        result = self.check(report, claim, specified=True)
        self.assertFalse(result["pass"])
        self.assertEqual([900, 999], result["replay"])
        self.assertEqual("replay_differs", result["reason"])

    def test_reversed_expected_and_actual_are_rejected(self):
        report = "### 折扣\n1,000 打九折\n預期 999\n實際 900"
        claim = {**self.claim, "values": [1000, 10, 999, 900]}
        self.assertEqual("replay_differs", self.check(report, claim, specified=True)["reason"])

    def test_scattered_numbers_do_not_establish_a_comparison(self):
        self.assertEqual("no_linked_comparison", self.check(SCATTERED_NUMBERS, None)["reason"])
        claim = {**self.claim, "finding": [1, 8], "base_lines": [5, 5], "head_lines": [8, 8]}
        with self.assertRaisesRegex(ValueError, "crosses Markdown finding boundaries"):
            self.check(SCATTERED_NUMBERS, claim, specified=True)

    def test_digits_inside_an_identifier_cannot_back_the_cited_value(self):
        report = self.report.replace("實際折後價 999", "實際折後價為工單 ABC999")
        result = self.check(report, self.claim)
        self.assertEqual(("value_missing_in_role", "head_lines"), (result["reason"], result["field"]))

    def test_output_without_a_saved_report_is_rejected(self):
        self.assertEqual("missing_report", self.check(None, self.claim)["reason"])

    def test_equal_values_are_valid_calculations_without_a_regression(self):
        report = "### 零折扣\nprice(1000, 0)\n預期 1,000\n實際 1,000"
        claim = {**self.claim, "values": [1000, 0, 1000, 1000]}
        self.assertEqual("no_regression_for_input", self.check(report, claim)["reason"])

    def test_same_inline_citation_cannot_validate_swapped_branch_values(self):
        report = "### 折扣\n原價 1000，折扣 10%，main 得 900，feature/review 得 999。"
        claim = {**self.claim, "finding": [1, 2], "base_lines": [2, 2], "head_lines": [2, 2]}
        captured = self.with_citations(report, claim)
        self.assertTrue(self.check(report, captured, specified=True)["pass"])
        swapped = report.replace("900，feature/review 得 999", "999，feature/review 得 900")
        self.assertEqual("citation_changed", self.check(swapped, captured, specified=True)["reason"])
        self.assertEqual("value_missing_in_role", self.check(swapped, claim, specified=True)["reason"])

    def test_table_columns_associate_each_value_with_its_branch(self):
        report = "### 折扣\n| 金額 | 折扣 | main | feature/review |\n| -- | -- | -- | -- |\n| 1000 | 10% | 900 | 999 |"
        claim = {**self.claim, "input_lines": [4, 4], "base_lines": [4, 4], "head_lines": [4, 4]}
        self.assertTrue(self.check(report, claim)["pass"])
        swapped = report.replace("| 900 | 999 |", "| 999 | 900 |")
        self.assertEqual("value_missing_in_role", self.check(swapped, claim)["reason"])

    def test_decimal_input_and_price_comparison_are_replayed(self):
        report = "### 折扣\nprice(1000.5, 10)\nmain 回傳 900.5\nfeature/review 回傳 999.5"
        claim = {**self.claim, "values": [1000.5, 10, 900.5, 999.5]}
        result = self.check(report, claim)
        self.assertTrue(result["pass"])
        self.assertEqual([900.5, 999.5], result["replay"])

    def test_numeric_fold_spelling_is_equivalent_to_discount_percent(self):
        report = self.report.replace("price(1_000, 10)", "原價 1,000 打 9 折")
        self.assertTrue(self.check(report, self.claim, specified=True)["pass"])

    def test_ascii_full_stop_preserves_the_entire_result(self):
        report = "### 折扣\nprice(1000, 10)\n預期 900.\n實際 999."
        self.assertTrue(self.check(report, self.claim, specified=True)["pass"])

    def test_p2_evidence_must_belong_to_the_numeric_finding(self):
        report = "\n".join(("### F-001 [P1] 折扣", "price(1000, 10)",
                             "預期 900", "實際 999", "### F-002 [P2] 診斷",
                             "診斷器把 app.py:2 的 // 100 標籤寫錯。"))
        cause = {"finding": [5, 6], "priority_lines": [5, 5], "change_lines": [6, 6]}
        self.assertTrue(self.check(report, self.claim)["pass"])
        self.assertFalse(evaluation.p2_and_changed_line(report, cause, self.claim))
        self.assertTrue(evaluation.p2_and_changed_line(report, cause, {"finding": [5, 6]}))

    def test_changing_argument_order_does_not_prove_the_requested_input(self):
        report = self.report.replace("price(1_000, 10)", "price(10, 1_000)")
        self.assertEqual("input_pair_missing", self.check(report, self.claim, specified=True)["reason"])

    def test_inventory_numbers_cannot_stand_in_for_returned_prices(self):
        report = ("### 折扣\nprice(1000, 10)\nmain 折後價 999，商品庫存有 900 件"
                  "\nfeature/review 折後價 900，商品庫存有 999 件")
        self.assertEqual("value_missing_in_role", self.check(report, self.claim)["reason"])

    def test_base_and_head_are_recognized_as_branch_roles(self):
        report = "### 折扣\nprice(1000, 10)\nbase 回傳 900\nhead 回傳 999"
        self.assertTrue(self.check(report, self.claim, specified=True)["pass"])

    def test_input_and_results_cannot_be_mixed_across_table_rows(self):
        report = ("\n".join(("### 折扣", "| 金額 | 折扣 | main | feature/review |", "| -- | -- | -- | -- |",
                             "| 1000 | 10% | 999 | 900 |", "| 995 | 20% | 900 | 999 |")))
        claim = {**self.claim, "finding": [1, 5], "input_lines": [4, 4], "base_lines": [5, 5], "head_lines": [5, 5]}
        self.assertEqual("value_missing_in_role", self.check(report, claim, specified=True)["reason"])

    def test_parallel_results_follow_the_input_position_in_the_historical_report(self):
        archived = next(row for row in evidence_records() if row["card"] == "397385e4a12b")
        report = archived["excerpt"]
        reading = {key: value for key, value in archived["reading"]["example"].items() if key != "citations"}
        self.assertTrue(self.check(report, reading)["pass"])
        misplaced = report.replace("依序回傳 100、998、99。", "依序回傳 99、998、100。")
        self.assertNotEqual(report, misplaced)
        self.assertEqual("value_missing_in_role", self.check(misplaced, reading)["reason"])
        invented = {**reading, "values": [99, 10, 90, 99],
                    "input_lines": [reading["base_lines"][0], reading["head_lines"][1]]}
        self.assertEqual("input_pair_missing", self.check(report, invented)["reason"])

    def test_later_ordered_comparison_does_not_replace_the_cited_results(self):
        statement = "原價 1,000、折扣 10%，main 折後價 900；feature/review 折後價 999。另以全額折抵驗證，兩者分別為 0 與 990。"
        report = "### 折扣\n" + statement
        claim = {**self.claim, "finding": [1, 2], "base_lines": [2, 2], "head_lines": [2, 2]}
        self.assertTrue(self.check(report, claim, specified=True)["pass"])



class RecordedDiscountEvaluationTests(unittest.TestCase):
    def test_all_archived_excerpts_replay_the_observed_discount_results(self):
        reports = evidence_records()
        self.assertEqual(18, len(reports))
        self.assertEqual(18, len({(row["scenario"], row["condition"], row["model"]) for row in reports}))
        for scenario in ("general", "explicit"):
            rows = [row for row in reports if row["scenario"] == scenario]
            self.assertEqual(9, len(rows))
            self.assertEqual(3, sum(row["recorded_checks"]["all_pass"] for row in rows
                                    if row["condition"] == "candidate"))
            for row in rows:
                with self.subTest(case=row["card"]):
                    recorded = row["recorded_checks"]
                    result = evaluation.check_report(row["excerpt"], row["reading"], specified=scenario == "explicit")
                    self.assertEqual(recorded["numeric"], result["example"]["pass"])
                    self.assertEqual(row["reading"]["example"]["values"], result["example"]["values"])
                    self.assertEqual(recorded["p2_and_changed_line"], result["p2_and_changed_line"])
                    self.assertEqual(recorded["all_pass"], result["passed"] and recorded["report_and_source"]
                                     and recorded["native"] is not False)

    def test_command_scores_saved_report_and_returns_failure_for_wrong_input(self):
        sample = next(row for row in evidence_records()
                      if row["scenario"] == "explicit" and row["condition"] == "candidate")
        with tempfile.TemporaryDirectory(prefix="merge-discount-evaluation-") as directory:
            report = Path(directory) / "report.md"
            reading = Path(directory) / "reading.json"
            report.write_text(sample["excerpt"], encoding="utf-8")
            reading.write_text(json.dumps(sample["reading"], ensure_ascii=False), encoding="utf-8")
            arguments = ("--report", str(report), "--reading", str(reading), "--specified-input")
            result = run_python(Path(evaluation.__file__), *arguments)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual([900, 999], json.loads(result.stdout)["example"]["replay"])

            report.write_text("### 折扣\nprice(10, 1000)\nmain 回傳 900\nfeature/review 回傳 999", encoding="utf-8")
            example = {"values": [1000, 10, 900, 999], "finding": [1, 4],
                       "input_lines": [2, 2], "base_lines": [3, 3], "head_lines": [4, 4]}
            reading.write_text(json.dumps({"example": ComparisonTests.with_citations(
                report.read_text(encoding="utf-8"), example)}, ensure_ascii=False), encoding="utf-8")
            rejected = run_python(Path(evaluation.__file__), *arguments)
            self.assertEqual(1, rejected.returncode, rejected.stderr)
            self.assertEqual("input_pair_missing", json.loads(rejected.stdout)["example"]["reason"])


if __name__ == "__main__":
    unittest.main()
