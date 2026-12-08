"""results_check.py: the comparative-results validator, and report.py's
read-only display of its receipt.

The validator is driven through its real CLI on real TSV files; report.py
through its real CLI on a real project directory. report.py must never read a
result column: it validates and renders the receipt only.
"""
import ast
import contextlib
import io
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scheduler_fixture import isolated_module_state_home as setUpModule  # noqa: E402
from scheduler_fixture import cleanup_module_path as tearDownModule  # noqa: E402
from watchdog_guard import guarded_main  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "brood-project" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import results_check as RC  # noqa: E402


def tsv(rows):
    return "".join("\t".join(str(c) for c in row) + "\n" for row in rows)


PAIRED = [("model", "gene_id", "pearson_r"),
          ("ridge", "g1", 0.50), ("ridge", "g2", 0.40), ("ridge", "g3", 0.30),
          ("ridge", "g4", 0.20),
          ("model_v2", "g1", 0.55), ("model_v2", "g2", 0.46),
          ("model_v2", "g3", 0.33), ("model_v2", "g4", 0.27)]
# Paired differences: 0.05, 0.06, 0.03, 0.07 -> mean 0.0525.
PAIRED_MEAN = 0.0525
# sd 0.017078, se 0.0085391, t(0.975, df=3) 3.18245 (published table):
# the paired 95% interval is [0.025325, 0.079675].
PAIRED_CI = (0.025325, 0.079675)
SUMMARY_HEAD = ("arm", "delta_vs_baseline", "ci95_low", "ci95_high")
INDEPENDENT = [("model", "pearson_r"), ("ridge", 0.1), ("ridge", 0.2),
               ("ridge", 0.3), ("model_v2", 0.4), ("model_v2", 0.6)]
# Welch: diff 0.3, se 0.11547, df 1.68421 -> 95% interval [-0.29770, 0.89770].
INDEPENDENT_CI = (-0.29770, 0.89770)


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        (self.tmp / "results").mkdir()

    def put(self, name, text):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if isinstance(text, str) else tsv(text))
        return path

    def comparison(self, **over):
        c = {"id": "cmp_primary",
             "claim": "Candidate beats Ridge baseline on held-out Pearson r",
             "source_tsv": "results/fig1.tsv", "design": "paired",
             "arm_column": "model", "unit_column": "gene_id",
             "metric_column": "pearson_r", "baseline_arm": "ridge",
             "candidate_arms": ["model_v2"]}
        c.update(over)
        return {k: v for k, v in c.items() if v is not None}

    def diagnostic(self, **over):
        d = {"id": "diag_leakage",
             "claim": "0 donor overlap between train and held-out test",
             "source_tsv": "results/leak.tsv", "count_column": "overlap_count",
             "expected_zero_filter": {"split": "test"},
             "detector_id": "holdout_groups.py", "detector_version": "abc123",
             "planted_positive": {
                 "fixture_tsv": "results/planted.tsv",
                 "count_column": "overlap_count",
                 "detector_id": "holdout_groups.py",
                 "detector_version": "abc123", "min_detected": 1}}
        d.update(over)
        return {k: v for k, v in d.items() if v is not None}

    def spec(self, comparisons=(), diagnostics=(), **over):
        s = {"schema_version": 1, "project": "example-study",
             "comparisons": list(comparisons),
             "zero_diagnostics": list(diagnostics)}
        s.update(over)
        return self.put("spec.json", json.dumps(s))

    def run_cli(self, *argv):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = guarded_main(lambda: RC.main([str(a) for a in argv]))
        return code, out.getvalue(), err.getvalue()

    def check(self, spec_path=None):
        """(exit, receipt) from `check --spec ... --out ... --json`."""
        receipt_path = self.tmp / "verdict.json"
        code, out, err = self.run_cli(
            "check", "--spec", spec_path or self.tmp / "spec.json",
            "--out", receipt_path, "--json")
        receipt = json.loads(out) if out.strip() else None
        if receipt is not None:
            self.assertEqual(json.loads(receipt_path.read_text()), receipt)
        return code, receipt

    def codes(self, receipt):
        return [e["code"] for e in receipt["errors"]]

    def planted_world(self, observed="0", planted="3"):
        self.put("results/leak.tsv", [("split", "overlap_count"),
                                      ("train", "5"), ("test", observed)])
        self.put("results/planted.tsv", [("split", "overlap_count"),
                                         ("test", planted)])


class TestTQuantile(unittest.TestCase):
    def test_matches_published_two_sided_95_percent_table(self):
        for df, expected in ((1, 12.7062), (2, 4.3027), (5, 2.5706),
                             (10, 2.2281), (30, 2.0423)):
            with self.subTest(df=df):
                self.assertAlmostEqual(RC.t_quantile(0.975, df), expected,
                                       places=3)


class TestComparisons(Base):
    def test_paired_without_summary_computes_the_difference_interval(self):
        self.put("results/fig1.tsv", PAIRED)
        self.spec([self.comparison(min_detectable_difference=0.01)])
        code, r = self.check()
        self.assertEqual(code, 0, r["errors"])
        self.assertEqual(r["status"], "PASS")
        c = r["comparisons"][0]
        self.assertEqual(c["min_detectable_difference"], 0.01)
        cand = c["candidates"][0]
        self.assertEqual(cand["n_paired"], 4)
        self.assertAlmostEqual(cand["mean_delta"], PAIRED_MEAN)
        self.assertEqual(cand["interval_source"], "computed")
        # sd of (0.05,0.06,0.03,0.07) = 0.01708; t(3)=3.1824; se=0.008539
        self.assertAlmostEqual(cand["ci_low"], PAIRED_MEAN - 3.18245 * 0.0085391,
                               places=4)
        self.assertAlmostEqual(cand["ci_high"], PAIRED_MEAN + 3.18245 * 0.0085391,
                               places=4)
        self.assertTrue(cand["interval_excludes_zero"])

    def test_paired_summary_agreeing_with_raw_rows_passes(self):
        self.put("results/fig1.tsv", PAIRED)
        self.put("results/sum.tsv", [
            SUMMARY_HEAD, ("model_v2", PAIRED_MEAN) + PAIRED_CI])
        self.spec([self.comparison(summary_tsv="results/sum.tsv")])
        code, r = self.check()
        self.assertEqual(code, 0, r["errors"])
        cand = r["comparisons"][0]["candidates"][0]
        self.assertEqual(cand["interval_source"], "summary_tsv")
        self.assertEqual((cand["ci_low"], cand["ci_high"]), PAIRED_CI)
        self.assertAlmostEqual(cand["computed"]["ci_low"], PAIRED_CI[0],
                               places=5)
        self.assertIn(str(self.tmp / "results" / "sum.tsv"),
                      r["input_digests"])

    def test_summary_interval_disagreeing_with_raw_rows_fails(self):
        """A zero-width or narrowed interval around the right delta is not
        the interval the raw rows give."""
        self.put("results/fig1.tsv", PAIRED)
        for low, high in ((0.0525, 0.0525), (0.0524, 0.0526),
                          (PAIRED_CI[0], 0.0800), (0.0250, PAIRED_CI[1])):
            with self.subTest(low=low, high=high):
                self.put("results/sum.tsv", [
                    SUMMARY_HEAD, ("model_v2", PAIRED_MEAN, low, high)])
                self.spec([self.comparison(summary_tsv="results/sum.tsv")])
                code, r = self.check()
                self.assertEqual(code, 1)
                self.assertEqual(self.codes(r),
                                 ["RESULTS_SUMMARY_INTERVAL_MISMATCH"])

    def test_ci_tol_widens_only_the_interval_comparison(self):
        self.put("results/fig1.tsv", PAIRED)
        self.put("results/sum.tsv", [
            SUMMARY_HEAD, ("model_v2", PAIRED_MEAN, 0.025, 0.080)])
        self.spec([self.comparison(summary_tsv="results/sum.tsv",
                                   ci_tol=1e-3)])
        code, r = self.check()
        self.assertEqual(code, 0, r["errors"])
        self.spec([self.comparison(summary_tsv="results/sum.tsv")])
        code, r = self.check()
        self.assertEqual(self.codes(r), ["RESULTS_SUMMARY_INTERVAL_MISMATCH"])

    def test_one_paired_unit_with_summary_has_no_checkable_interval(self):
        self.put("results/fig1.tsv", [PAIRED[0], ("ridge", "g1", 0.5),
                                      ("model_v2", "g1", 0.6)])
        self.put("results/sum.tsv", [SUMMARY_HEAD, ("model_v2", 0.1, 0.0, 0.2)])
        self.spec([self.comparison(summary_tsv="results/sum.tsv")])
        code, r = self.check()
        self.assertEqual(self.codes(r), ["RESULTS_NO_INTERVAL"])

    def test_summary_delta_disagreeing_with_raw_rows_fails(self):
        self.put("results/fig1.tsv", PAIRED)
        self.put("results/sum.tsv", [
            ("arm", "delta_vs_baseline", "ci95_low", "ci95_high"),
            ("model_v2", 0.0600, 0.03, 0.08)])
        self.spec([self.comparison(summary_tsv="results/sum.tsv")])
        code, r = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(self.codes(r), ["RESULTS_SUMMARY_MISMATCH"])

    def test_summary_interval_must_contain_an_ordered_delta(self):
        self.put("results/fig1.tsv", PAIRED)
        for low, high in ((0.06, 0.08), (0.08, 0.03), ("", 0.08),
                          ("nan", 0.08)):
            with self.subTest(low=low, high=high):
                self.put("results/sum.tsv", [
                    ("arm", "delta_vs_baseline", "ci95_low", "ci95_high"),
                    ("model_v2", PAIRED_MEAN, low, high)])
                self.spec([self.comparison(summary_tsv="results/sum.tsv")])
                code, r = self.check()
                self.assertEqual(code, 1)
                self.assertEqual(self.codes(r),
                                 ["RESULTS_SUMMARY_INVALID_INTERVAL"])

    def test_summary_missing_the_candidate_row_fails(self):
        self.put("results/fig1.tsv", PAIRED)
        self.put("results/sum.tsv", [
            ("arm", "delta_vs_baseline", "ci95_low", "ci95_high"),
            ("other", PAIRED_MEAN, 0.03, 0.08)])
        self.spec([self.comparison(summary_tsv="results/sum.tsv")])
        code, r = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(self.codes(r), ["RESULTS_SUMMARY_MISSING_ROW"])

    def test_missing_baseline_fails(self):
        rows = [PAIRED[0]] + [r for r in PAIRED[1:] if r[0] != "ridge"]
        self.put("results/fig1.tsv", rows)
        self.spec([self.comparison()])
        code, r = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(r["status"], "FAIL")
        self.assertEqual(self.codes(r), ["RESULTS_MISSING_BASELINE"])

    def test_baseline_arm_is_matched_exactly_not_case_folded(self):
        rows = [PAIRED[0]] + [(("Ridge",) + r[1:]) if r[0] == "ridge" else r
                              for r in PAIRED[1:]]
        self.put("results/fig1.tsv", rows)
        self.spec([self.comparison()])
        code, r = self.check()
        self.assertEqual(self.codes(r), ["RESULTS_MISSING_BASELINE"])

    def test_missing_candidate_fails(self):
        self.put("results/fig1.tsv", PAIRED)
        self.spec([self.comparison(candidate_arms=["model_v2", "model_v3"])])
        code, r = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(self.codes(r), ["RESULTS_MISSING_CANDIDATE"])
        statuses = [c["status"] for c in r["comparisons"][0]["candidates"]]
        self.assertEqual(statuses, ["PASS", "FAIL"])

    def test_non_finite_metric_fails(self):
        for bad in ("nan", "inf", "", "n/a", "1_0"):
            with self.subTest(value=bad):
                rows = list(PAIRED)
                rows[1] = ("ridge", "g1", bad)
                self.put("results/fig1.tsv", rows)
                self.spec([self.comparison()])
                code, r = self.check()
                self.assertEqual(self.codes(r), ["RESULTS_NONFINITE_METRIC"])

    def test_an_ordinary_zero_metric_is_not_flagged(self):
        rows = list(PAIRED)
        rows[1] = ("ridge", "g1", 0)
        self.put("results/fig1.tsv", rows)
        self.spec([self.comparison()])
        code, r = self.check()
        self.assertEqual(code, 0, r["errors"])

    def test_duplicate_arm_unit_row_fails(self):
        self.put("results/fig1.tsv", PAIRED + [("model_v2", "g1", 0.9)])
        self.spec([self.comparison()])
        code, r = self.check()
        self.assertEqual(self.codes(r), ["RESULTS_DUPLICATE_UNIT"])

    def test_empty_unit_ids_are_not_paired_with_each_other(self):
        self.put("results/fig1.tsv", PAIRED + [("ridge", "", 0),
                                               ("model_v2", "", 0.1)])
        self.spec([self.comparison()])
        code, r = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(self.codes(r), ["RESULTS_MISSING_UNIT"])

    def test_welch_df_survives_variances_that_underflow_when_squared(self):
        self.put("results/ind.tsv", [("model", "pearson_r"),
                                     ("ridge", 0), ("ridge", 1e-100),
                                     ("model_v2", 0), ("model_v2", 2e-100)])
        self.spec([self.comparison(source_tsv="results/ind.tsv",
                                   design="independent", unit_column=None)])
        code, r = self.check()
        self.assertEqual(code, 0, r["errors"])
        cand = r["comparisons"][0]["candidates"][0]
        self.assertTrue(math.isfinite(cand["computed"]["df"]))
        self.assertTrue(math.isfinite(cand["ci_low"]))
        self.assertTrue(math.isfinite(cand["ci_high"]))
        self.assertLess(cand["ci_low"], 5e-101)
        self.assertGreater(cand["ci_high"], 5e-101)

    def test_tolerance_jitter_cannot_make_an_interval_exclude_zero(self):
        """The raw rows give [-0.000077, 0.000177]; a reported [0.00001,
        0.00018] is within ci_tol but must not claim zero is excluded."""
        self.put("results/fig1.tsv", [PAIRED[0],
                                      ("ridge", "g1", 0), ("ridge", "g2", 0),
                                      ("model_v2", "g1", 0.00004),
                                      ("model_v2", "g2", 0.00006)])
        self.put("results/sum.tsv", [
            SUMMARY_HEAD, ("model_v2", 0.00005, 0.00001, 0.00018)])
        self.spec([self.comparison(summary_tsv="results/sum.tsv")])
        code, r = self.check()
        self.assertEqual(code, 0, r["errors"])
        cand = r["comparisons"][0]["candidates"][0]
        self.assertLess(cand["computed"]["ci_low"], 0)
        self.assertEqual((cand["ci_low"], cand["ci_high"]), (0.00001, 0.00018))
        self.assertIs(cand["interval_excludes_zero"], False)

    def test_paired_units_that_do_not_all_match_fail(self):
        disjoint = [PAIRED[0]] + [
            (r[0], r[1] + ("_b" if r[0] == "model_v2" else ""), r[2])
            for r in PAIRED[1:]]
        partial = [r for r in PAIRED if r[:2] != ("model_v2", "g4")]
        for name, rows in (("disjoint", disjoint), ("partial", partial)):
            with self.subTest(name):
                self.put("results/fig1.tsv", rows)
                self.spec([self.comparison()])
                code, r = self.check()
                self.assertEqual(code, 1)
                self.assertEqual(self.codes(r), ["RESULTS_UNMATCHED_PAIRS"])

    def test_one_paired_unit_without_summary_has_no_interval(self):
        self.put("results/fig1.tsv", [PAIRED[0], ("ridge", "g1", 0.5),
                                      ("model_v2", "g1", 0.6)])
        self.spec([self.comparison()])
        code, r = self.check()
        self.assertEqual(self.codes(r), ["RESULTS_NO_INTERVAL"])

    def test_independent_design_never_pairs_and_uses_welch(self):
        self.put("results/fig1.tsv", INDEPENDENT)
        self.spec([self.comparison(design="independent", unit_column=None)])
        code, r = self.check()
        self.assertEqual(code, 0, r["errors"])
        cand = r["comparisons"][0]["candidates"][0]
        self.assertNotIn("n_paired", cand)
        self.assertEqual((cand["n_baseline"], cand["n_candidate"]), (3, 2))
        self.assertAlmostEqual(cand["mean_delta"], 0.3)
        self.assertTrue(cand["computed"]["method"].startswith("Welch"))
        self.assertAlmostEqual(cand["ci_low"], INDEPENDENT_CI[0], places=4)
        self.assertAlmostEqual(cand["ci_high"], INDEPENDENT_CI[1], places=4)

    def test_independent_arm_with_one_row_has_no_interval(self):
        rows = [("model", "pearson_r"), ("ridge", 0.1), ("ridge", 0.2),
                ("model_v2", 0.4)]
        self.put("results/fig1.tsv", rows)
        self.spec([self.comparison(design="independent", unit_column=None)])
        code, r = self.check()
        self.assertEqual(self.codes(r), ["RESULTS_NO_INTERVAL"])

    def test_independent_summary_needs_only_candidate_rows(self):
        """The baseline is checked in the source TSV; the summary carries
        differences, so no baseline row is demanded there."""
        self.put("results/fig1.tsv", INDEPENDENT)
        self.put("results/sum.tsv", [SUMMARY_HEAD,
                                     ("model_v2", 0.3) + INDEPENDENT_CI])
        self.spec([self.comparison(design="independent", unit_column=None,
                                   summary_tsv="results/sum.tsv")])
        code, r = self.check()
        self.assertEqual(code, 0, r["errors"])
        cand = r["comparisons"][0]["candidates"][0]
        self.assertEqual(cand["interval_source"], "summary_tsv")
        self.put("results/sum.tsv", [SUMMARY_HEAD,
                                     ("model_v2", 0.3, 0.2, 0.4)])
        code, r = self.check()
        self.assertEqual(self.codes(r), ["RESULTS_SUMMARY_INTERVAL_MISMATCH"])

    def test_independent_baseline_is_still_required_in_the_source(self):
        self.put("results/fig1.tsv", [r for r in INDEPENDENT
                                      if r[0] != "ridge"])
        self.put("results/sum.tsv", [SUMMARY_HEAD,
                                     ("model_v2", 0.3) + INDEPENDENT_CI])
        self.spec([self.comparison(design="independent", unit_column=None,
                                   summary_tsv="results/sum.tsv")])
        code, r = self.check()
        self.assertEqual(self.codes(r), ["RESULTS_MISSING_BASELINE"])

    def test_missing_column_and_unreadable_source_fail_the_check(self):
        self.put("results/fig1.tsv", PAIRED)
        self.spec([self.comparison(metric_column="spearman")])
        code, r = self.check()
        self.assertEqual(self.codes(r), ["RESULTS_MISSING_COLUMN"])
        self.spec([self.comparison(source_tsv="results/absent.tsv")])
        code, r = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(self.codes(r), ["RESULTS_SOURCE_UNREADABLE"])

    def test_ragged_rows_and_repeated_headers_are_unreadable(self):
        for text in ("model\tgene_id\tpearson_r\nridge\tg1\n",
                     "model\tmodel\tpearson_r\nridge\tg1\t0.5\n"):
            with self.subTest(text=text):
                self.put("results/fig1.tsv", text)
                self.spec([self.comparison()])
                code, r = self.check()
                self.assertEqual(self.codes(r), ["RESULTS_SOURCE_UNREADABLE"])

    def test_row_interval_columns_are_checked_for_order(self):
        rows = [PAIRED[0] + ("diff_ci_low", "diff_ci_high")] + [
            r + (0.0, 0.1) for r in PAIRED[1:]]
        self.put("results/fig1.tsv", rows)
        ic = {"low": "diff_ci_low", "high": "diff_ci_high"}
        self.spec([self.comparison(interval_columns=ic)])
        code, r = self.check()
        self.assertEqual(code, 0, r["errors"])
        self.assertEqual(r["comparisons"][0]["row_intervals_checked"], 8)
        rows[2] = rows[2][:3] + (0.2, 0.1)
        self.put("results/fig1.tsv", rows)
        code, r = self.check()
        self.assertEqual(self.codes(r), ["RESULTS_ROW_INTERVAL_INVALID"])


class TestSpecRefusals(Base):
    def assert_refused(self, spec_path=None):
        code, out, err = self.run_cli("check", "--spec",
                                      spec_path or self.tmp / "spec.json")
        self.assertEqual(code, 2, out + err)
        self.assertIn("error:", err)
        self.assertFalse((self.tmp / "verdict.json").exists())

    def test_invalid_specs_exit_2(self):
        self.put("results/fig1.tsv", PAIRED)
        cases = {
            "bad design": [self.comparison(design="crossover")],
            "paired without unit column": [self.comparison(unit_column=None)],
            "candidate arms as a string": [
                self.comparison(candidate_arms="model_v2")],
            "baseline also a candidate": [
                self.comparison(candidate_arms=["ridge"])],
            "non-positive mdd": [
                self.comparison(min_detectable_difference=-0.1)],
            "boolean mdd": [self.comparison(min_detectable_difference=True)],
            "summary column without summary": [
                self.comparison(summary_diff_column="d")],
            "non-positive ci_tol": [
                self.comparison(summary_tsv="results/fig1.tsv", ci_tol=0)],
        }
        for name, comps in cases.items():
            with self.subTest(name):
                self.spec(comps)
                self.assert_refused()

    def test_schema_and_shape_refusals(self):
        self.spec([self.comparison()], schema_version=2)
        self.assert_refused()
        self.spec([], [])
        self.assert_refused()
        self.spec([self.comparison(), self.comparison()])
        self.assert_refused()
        self.put("spec.json", "{not json")
        self.assert_refused()
        self.assert_refused(self.tmp / "absent.json")
        self.spec([self.comparison()], zero_diagnostics="x")
        self.assert_refused()
        self.spec([], [self.diagnostic(planted_positive={
            "fixture_tsv": "x.tsv", "detector_id": "d",
            "detector_version": "v", "min_detected": 0})])
        self.assert_refused()

    def test_usage_errors_exit_2(self):
        self.assertEqual(self.run_cli()[0], 2)
        self.assertEqual(self.run_cli("check")[0], 2)


class TestZeroDiagnostics(Base):
    def test_zero_with_a_firing_planted_positive_passes(self):
        self.planted_world()
        self.spec([], [self.diagnostic()])
        code, r = self.check()
        self.assertEqual(code, 0, r["errors"])
        d = r["zero_diagnostics"][0]
        self.assertTrue(d["reports_zero"])
        self.assertEqual(d["observed_count"], 0)
        self.assertEqual(d["planted_positive"]["detected"], 3)
        self.assertIn(str(self.tmp / "results" / "planted.tsv"),
                      r["input_digests"])

    def test_the_filter_selects_the_declared_rows_only(self):
        self.planted_world()
        self.spec([], [self.diagnostic(expected_zero_filter=None)])
        code, r = self.check()
        self.assertEqual(self.codes(r), ["RESULTS_NONZERO_DIAGNOSTIC"])
        self.assertEqual(r["zero_diagnostics"][0]["observed_count"], 5)

    def test_unplanted_zero_fails(self):
        self.planted_world()
        self.spec([], [self.diagnostic(planted_positive=None)])
        code, r = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(self.codes(r), ["RESULTS_UNPLANTED_ZERO"])

    def test_every_weak_planted_positive_fails(self):
        self.planted_world()
        base = self.diagnostic()["planted_positive"]
        os.symlink("leak.tsv", str(self.tmp / "results" / "alias.tsv"))
        self.put("results/silent.tsv", [("split", "overlap_count"),
                                        ("test", "0")])
        cases = {
            "same file": dict(base, fixture_tsv="results/leak.tsv"),
            "symlinked same file": dict(base, fixture_tsv="results/alias.tsv"),
            "other version": dict(base, detector_version="zzz999"),
            "other detector": dict(base, detector_id="other.py"),
            "fixture missing": dict(base, fixture_tsv="results/none.tsv"),
            "fixture finds nothing": dict(base,
                                          fixture_tsv="results/silent.tsv"),
            "below min_detected": dict(base, min_detected=4),
            "fixture lacks the column": dict(base, count_column="hits"),
        }
        for name, planted in cases.items():
            with self.subTest(name):
                self.spec([], [self.diagnostic(planted_positive=planted)])
                code, r = self.check()
                self.assertEqual(code, 1)
                self.assertEqual(self.codes(r), ["RESULTS_UNPLANTED_ZERO"])

    def test_nonzero_count_refutes_the_declared_zero(self):
        """With or without a valid planted positive, observing findings
        refutes a claim of zero."""
        for planted in (None, self.diagnostic()["planted_positive"]):
            with self.subTest(planted=bool(planted)):
                self.planted_world(observed="2")
                self.spec([], [self.diagnostic(planted_positive=planted)])
                code, r = self.check()
                self.assertEqual(code, 1)
                self.assertEqual(r["status"], "FAIL")
                self.assertEqual(self.codes(r),
                                 ["RESULTS_NONZERO_DIAGNOSTIC"])
                d = r["zero_diagnostics"][0]
                self.assertEqual(d["status"], "FAIL")
                self.assertFalse(d["reports_zero"])
                self.assertEqual(d["observed_count"], 2)

    def test_empty_or_invalid_counts_fail(self):
        self.put("results/leak.tsv", [("split", "overlap_count"),
                                      ("train", "0")])
        self.spec([], [self.diagnostic()])
        code, r = self.check()
        self.assertEqual(self.codes(r), ["RESULTS_DIAGNOSTIC_EMPTY"])
        for bad in ("-1", "", "nan"):
            with self.subTest(count=bad):
                self.put("results/leak.tsv", [("split", "overlap_count"),
                                              ("test", bad)])
                code, r = self.check()
                self.assertEqual(self.codes(r),
                                 ["RESULTS_DIAGNOSTIC_INVALID_COUNT"])


class TestReceipt(Base):
    def passing(self):
        self.put("results/fig1.tsv", PAIRED)
        self.planted_world()
        self.spec([self.comparison()], [self.diagnostic()])
        code, r = self.check()
        self.assertEqual(code, 0, r["errors"])
        return r

    def verify(self):
        return self.run_cli("verify", "--receipt", self.tmp / "verdict.json")

    def test_receipt_fields_and_digests(self):
        r = self.passing()
        for key in ("schema_version", "kind", "project", "spec_path",
                    "spec_sha256", "status", "comparisons",
                    "zero_diagnostics", "input_digests", "errors",
                    "checked_at", "receipt_sha256"):
            self.assertIn(key, r)
        self.assertEqual(r["kind"], "brood_results_check.v1")
        self.assertEqual(r["spec_sha256"], RC.sha256_file(self.tmp / "spec.json"))
        self.assertEqual(sorted(r["input_digests"]), sorted(
            str(self.tmp / "results" / n)
            for n in ("fig1.tsv", "leak.tsv", "planted.tsv")))
        for path, digest in r["input_digests"].items():
            self.assertEqual(RC.sha256_file(path), digest)
        self.assertEqual(r["comparisons"][0]["source_sha256"],
                         r["input_digests"][str(self.tmp / "results/fig1.tsv")])
        self.assertEqual(RC.receipt_digest(r), r["receipt_sha256"])

    def test_verify_fresh_pass(self):
        self.passing()
        code, out, _ = self.verify()
        self.assertEqual(code, 0, out)
        self.assertTrue(out.startswith("PASS"))

    def test_verify_reports_stale_inputs(self):
        for target in ("results/fig1.tsv", "results/leak.tsv",
                       "results/planted.tsv", "spec.json"):
            with self.subTest(changed=target):
                self.passing()
                path = self.tmp / target
                path.write_text(path.read_text() + "\n")
                code, out, _ = self.verify()
                self.assertEqual(code, 1, out)
                self.assertTrue(out.startswith("STALE"), out)
        self.passing()
        (self.tmp / "results" / "fig1.tsv").unlink()
        code, out, _ = self.verify()
        self.assertEqual((code, out.split(":")[0]), (1, "STALE"))

    def test_verify_fail_receipt_exits_1(self):
        rows = [PAIRED[0]] + [r for r in PAIRED[1:] if r[0] != "ridge"]
        self.put("results/fig1.tsv", rows)
        self.spec([self.comparison()])
        self.check()
        code, out, _ = self.verify()
        self.assertEqual(code, 1)
        self.assertIn("RESULTS_MISSING_BASELINE", out)

    def test_tampered_or_malformed_receipts_are_invalid(self):
        r = self.passing()
        path = self.tmp / "verdict.json"

        def tampered(fn):
            obj = json.loads(json.dumps(r))
            fn(obj)
            return obj

        def fail_but_pass(o):
            o["comparisons"][0]["status"] = "FAIL"
            o["receipt_sha256"] = RC.receipt_digest(o)

        cases = {
            "status edited": tampered(lambda o: o.update(status="FAIL")),
            "kind": tampered(lambda o: o.update(kind="other")),
            "schema": tampered(lambda o: o.update(schema_version=2)),
            "no digests": tampered(lambda o: o.update(input_digests={})),
            "relative digest key": tampered(lambda o: o.update(
                input_digests={"rel.tsv": "0" * 64})),
            "inconsistent status": tampered(fail_but_pass),
            "not an object": [],
        }
        for name, obj in cases.items():
            with self.subTest(name):
                path.write_text(json.dumps(obj))
                code, out, _ = self.verify()
                self.assertEqual(code, 2, out)
                self.assertTrue(out.startswith("INVALID"), out)
        path.write_text("{")
        self.assertEqual(self.verify()[0], 2)


class TestReportIntegration(Base):
    def setUp(self):
        Base.setUp(self)
        self.project = self.tmp / "project"
        self.project.mkdir()
        (self.project / "plan.json").write_text(json.dumps(
            {"project": "example-study", "units": []}))
        self.env = dict(os.environ, XDG_STATE_HOME=str(self.tmp / "defaults"),
                        HOME=str(self.tmp))

    def report(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "report.py"), str(self.project),
             "--state-dir", str(self.tmp / "ext" / "state"),
             "--root", str(self.tmp / "ext" / "runs")]
            + [str(a) for a in args],
            cwd=str(self.tmp), env=self.env, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)

    def json_report(self, *args):
        result = self.report("--json", *args)
        return result.returncode, json.loads(result.stdout)["results_check"]

    def make_receipt(self, passing=True):
        rows = PAIRED if passing else [PAIRED[0]] + [
            r for r in PAIRED[1:] if r[0] != "ridge"]
        self.put("results/fig1.tsv", rows)
        self.spec([self.comparison()])
        self.check()
        return self.tmp / "verdict.json"

    def test_without_a_receipt_reads_unchecked_and_exits_0(self):
        code, rc = self.json_report()
        self.assertEqual((code, rc["status"]), (0, "UNCHECKED"))
        out = self.tmp / "r.html"
        for extra in ((), ("--fragment",)):
            with self.subTest(extra=extra):
                result = self.report("--out", out, *extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                html = out.read_text()
                self.assertIn("<h2>Results Check</h2>", html)
                self.assertIn("UNCHECKED", html)

    def test_require_without_a_receipt_writes_then_exits_1(self):
        out = self.tmp / "r.html"
        result = self.report("--out", out, "--require-results-check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("results check refused (UNCHECKED)", result.stderr)
        self.assertTrue(out.is_file())

    def test_passing_receipt_renders_checked_claims(self):
        receipt = self.make_receipt()
        code, rc = self.json_report("--results-check", receipt,
                                    "--require-results-check")
        self.assertEqual((code, rc["status"]), (0, "PASS"))
        self.assertEqual(rc["n_comparisons"], 1)
        out = self.tmp / "r.html"
        result = self.report("--out", out, "--results-check", receipt,
                             "--require-results-check")
        self.assertEqual(result.returncode, 0, result.stderr)
        html = out.read_text()
        self.assertIn("Candidate beats Ridge baseline", html)
        self.assertIn('<span class="pill p-DONE">checked</span>', html)
        self.assertNotIn(">unchecked<", html)

    def test_failing_receipt_labels_claims_unchecked_and_gates(self):
        receipt = self.make_receipt(passing=False)
        code, rc = self.json_report("--results-check", receipt)
        self.assertEqual((code, rc["status"]), (0, "FAIL"))
        self.assertEqual(rc["errors"][0]["code"], "RESULTS_MISSING_BASELINE")
        out = self.tmp / "r.html"
        result = self.report("--fragment", "--out", out, "--results-check",
                             receipt, "--require-results-check")
        self.assertEqual(result.returncode, 1)
        html = out.read_text()
        self.assertIn("RESULTS_MISSING_BASELINE", html)
        self.assertIn(">unchecked<", html)

    def test_stale_receipt_is_unchecked_and_gates(self):
        receipt = self.make_receipt()
        with open(self.tmp / "results" / "fig1.tsv", "a") as fh:
            fh.write("model_v2\tg5\t0.9\n")
        code, rc = self.json_report("--results-check", receipt,
                                    "--require-results-check")
        self.assertEqual((code, rc["status"]), (1, "STALE"))
        out = self.tmp / "r.html"
        self.report("--out", out, "--results-check", receipt)
        html = out.read_text()
        self.assertIn("STALE", html)
        self.assertIn(">unchecked<", html)

    def test_invalid_receipt_gates(self):
        bad = self.put("bad.json", json.dumps({"kind": "nope"}))
        code, rc = self.json_report("--results-check", bad,
                                    "--require-results-check")
        self.assertEqual((code, rc["status"]), (1, "INVALID"))
        code, rc = self.json_report("--results-check", self.tmp / "none.json")
        self.assertEqual((code, rc["status"]), (0, "INVALID"))

    def test_receipt_for_another_project_is_invalid_and_gates(self):
        receipt = self.make_receipt()
        code, rc = self.json_report("--results-check", receipt)
        self.assertEqual((code, rc["status"]), (0, "PASS"))
        for key in ("project", "name"):
            with self.subTest(plan_key=key):
                (self.project / "plan.json").write_text(json.dumps(
                    {key: "project-b", "units": []}))
                code, rc = self.json_report("--results-check", receipt,
                                            "--require-results-check")
                self.assertEqual((code, rc["status"]), (1, "INVALID"))
                self.assertIn("'example-study' does not match plan project "
                              "'project-b'", rc["detail"])
        out = self.tmp / "r.html"
        result = self.report("--out", out, "--results-check", receipt,
                             "--require-results-check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("results check refused (INVALID)", result.stderr)
        self.assertNotIn(">checked<", out.read_text())

    def test_plan_without_project_or_name_refuses_a_receipt(self):
        receipt = self.make_receipt()
        (self.project / "plan.json").write_text(json.dumps({"units": []}))
        code, rc = self.json_report("--results-check", receipt,
                                    "--require-results-check")
        self.assertEqual((code, rc["status"]), (1, "INVALID"))
        self.assertEqual(rc["detail"], "plan declares no project or name to "
                         "match results-check receipt")

    def test_report_reads_no_result_columns(self):
        """report.py validates the receipt; it parses no TSV itself."""
        tree = ast.parse((SCRIPTS / "report.py").read_text())
        imported = {a.name for n in ast.walk(tree)
                    if isinstance(n, ast.Import) for a in n.names}
        imported |= {n.module for n in ast.walk(tree)
                     if isinstance(n, ast.ImportFrom)}
        self.assertNotIn("csv", imported)
        self.assertIn("results_check", imported)


if __name__ == "__main__":
    unittest.main()
