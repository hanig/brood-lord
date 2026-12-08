"""Scorer self-test, cross-family judge gate and their init hooks in rapid.py and evolve.py.

    python3 -m unittest tests.test_scorer_selftest
"""
import contextlib
import csv
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from tests.watchdog_guard import guarded_main

ROOT = Path(__file__).resolve().parents[1]
HILL = ROOT / "skills" / "brood-hillclimb" / "scripts"
EVOLVE = ROOT / "skills" / "brood-evolve" / "scripts"


def _load(name, where):
    spec = importlib.util.spec_from_file_location("_selftest_test_" + name, str(where / (name + ".py")))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


for _path in (HILL, EVOLVE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
S = _load("scorer_selftest", HILL)
rapid = _load("rapid", HILL)
E = _load("evolve", EVOLVE)

# A scorer whose behaviour each fixture chooses: a score, or one of the failure modes.
SCORER = """import json, math, sys, time
spec = json.load(open(sys.argv[-1]))
mode = spec.get("mode", "ok")
if mode == "crash":
    sys.exit(4)
if mode == "traceback":
    sys.stderr.write("Traceback (most recent call last):\\n  boom\\n")
    print(json.dumps({"score": spec.get("score", 0.0)}))
    sys.exit(0)
if mode == "text":
    print("score looks fine")
    sys.exit(0)
if mode == "nan":
    print('{"score": NaN}')
    sys.exit(0)
if mode == "sleep":
    time.sleep(10)
print("loading model...")
print(json.dumps({"score": spec["score"]}))
"""
# Model routes are placeholders: families come from vendor and family words, never ids.
GPT_ARM, CLAUDE_ARM = "openai/gpt-placeholder-arm", "anthropic/claude-placeholder-arm"
GEMINI_JUDGE = "google/gemini-placeholder-judge"


def run(main, *argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = guarded_main(lambda: main(list(argv)))
    return code, out.getvalue()


def rows_for(arm, table):
    """table: [(human, judge, count), ...] -> label rows."""
    rows, n = [], 0
    for human, judge, count in table:
        for _ in range(count):
            rows.append({"arm": arm, "item_id": "%s-%d" % (arm, n), "human_label": human, "judge_label": judge})
            n += 1
    return rows


AGREE = [("yes", "yes", 30), ("no", "no", 30)]  # kappa 1.0
WEAK = [("yes", "yes", 20), ("no", "no", 15), ("yes", "no", 5), ("no", "yes", 10)]  # kappa exactly 0.4


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(os.path.realpath(temp.name))
        if rapid.hc.worktree_of(temp.name):
            self.skipTest("temporary directory is inside a Git worktree")
        self.scorer = self.tmp / "score.py"
        self.scorer.write_text(SCORER)
        self.n = 0

    def fixture(self, **spec):
        self.n += 1
        path = self.tmp / ("fx%d.json" % self.n)
        path.write_text(json.dumps(spec))
        return str(path)

    def selftest(self, good, broken, *extra, direction="higher", scorer_file=True):
        out = str(self.tmp / ("selftest%d.json" % self.n))
        argv = ["selftest", "--scorer-cmd", "%s %s {fixture}" % (sys.executable, self.scorer),
                "--good"] + [self.fixture(**g) for g in good] + \
               ["--broken"] + [self.fixture(**b) for b in broken] + \
               ["--direction", direction, "--out", out] + list(extra)
        if scorer_file:
            argv += ["--scorer-file", str(self.scorer)]
        code, text = run(S.main, *argv)
        receipt = json.loads(Path(out).read_text()) if os.path.exists(out) else None
        return code, receipt, text

    def labels(self, rows, name="labels.json"):
        path = self.tmp / name
        path.write_text(json.dumps(rows))
        return str(path)

    def judge(self, rows, *extra, judge=GEMINI_JUDGE, arms=(GPT_ARM, CLAUDE_ARM)):
        out = str(self.tmp / "judge.json")
        argv = ["judge-check", "--judge-model", judge, "--labels", self.labels(rows), "--out", out]
        for arm in arms:
            argv += ["--arm-model", arm]
        code, text = run(S.main, *(argv + list(extra)))
        return code, json.loads(Path(out).read_text()) if os.path.exists(out) else None, text


class TestSelftest(Base):
    def test_good_beating_every_broken_fixture_passes_with_bound_receipt(self):
        code, r, _ = self.selftest([{"score": 0.9}, {"score": 0.8}], [{"score": 0.1}, {"score": 0.3}])
        self.assertEqual(code, 0)
        self.assertEqual((r["kind"], r["schema_version"], r["status"]), ("brood_scorer_selftest.v1", 1, "PASS"))
        self.assertAlmostEqual(r["margin"], 0.5)
        self.assertEqual(r["scorer_sha256"], S.file_sha(str(self.scorer)))
        self.assertEqual(r["scorer_sha256_source"], "file")
        self.assertEqual(len(r["good_fixture_digests"]), 2)
        self.assertEqual(r["broken_fixture_digests"][0], S.file_sha(r["broken_fixtures"][0]))
        for key in ("scorer_cmd", "direction", "good_scores", "broken_scores", "checked_at"):
            self.assertIn(key, r)

    def test_lower_is_better_direction(self):
        self.assertEqual(self.selftest([{"score": 1.0}], [{"score": 5.0}], direction="lower")[0], 0)
        self.assertEqual(self.selftest([{"score": 5.0}], [{"score": 1.0}], direction="lower")[0], 1)

    def test_overlap_or_tie_fails(self):
        code, r, text = self.selftest([{"score": 0.9}, {"score": 0.2}], [{"score": 0.3}])
        self.assertEqual((code, r["status"]), (1, "FAIL"))
        self.assertIn("SELFTEST_FAIL", text)
        self.assertEqual(self.selftest([{"score": 0.5}], [{"score": 0.5}])[0], 1)

    def test_every_failure_mode_on_a_broken_fixture_is_inconclusive_not_caught(self):
        for mode in ("crash", "traceback", "text", "nan"):
            with self.subTest(mode=mode):
                code, r, text = self.selftest([{"score": 0.9}], [{"mode": mode, "score": 0.0}])
                self.assertEqual(code, 3, text)
                self.assertEqual(r["status"], "INCONCLUSIVE")
                self.assertIn("SELFTEST_INCONCLUSIVE", text)
                self.assertIsNone(r["broken_scores"][0])
                self.assertIsNone(r["margin"])
                self.assertEqual(r["inconclusive"][0]["set"], "broken")

    def test_timeout_and_crash_on_good_fixture_are_inconclusive(self):
        code, r, _ = self.selftest([{"mode": "sleep"}], [{"score": 0.1}], "--timeout", "0.5")
        self.assertEqual((code, r["status"]), (3, "INCONCLUSIVE"))
        self.assertIn("timeout", r["inconclusive"][0]["reason"])
        self.assertEqual(self.selftest([{"mode": "crash"}], [{"score": 0.1}])[0], 3)

    def test_inconclusive_beats_an_otherwise_failing_separation(self):
        code, r, _ = self.selftest([{"score": 0.1}], [{"score": 0.9}, {"mode": "crash"}])
        self.assertEqual((code, r["status"]), (3, "INCONCLUSIVE"))

    def test_margin_and_ranges(self):
        self.assertEqual(self.selftest([{"score": 0.6}], [{"score": 0.5}], "--min-margin", "0.2")[0], 1)
        self.assertEqual(self.selftest([{"score": 0.9}], [{"score": 0.5}], "--min-margin", "0.2")[0], 0)
        self.assertEqual(self.selftest([{"score": 0.9}], [{"score": 0.5}], "--good-range", "0.95:1")[0], 1)
        self.assertEqual(self.selftest([{"score": 0.9}], [{"score": 0.5}], "--broken-range", "0:0.2")[0], 1)
        self.assertEqual(self.selftest([{"score": 0.9}], [{"score": 0.1}], "--good-range", "0.8:1",
                                       "--broken-range", "0:0.2")[0], 0)

    def test_command_digest_when_no_scorer_file(self):
        _, r, _ = self.selftest([{"score": 0.9}], [{"score": 0.1}], scorer_file=False)
        self.assertEqual(r["scorer_sha256_source"], "command")
        self.assertRegex(r["scorer_sha256"], "^[0-9a-f]{64}$")

    def test_extreme_finite_scores_pass_without_overflowing_the_receipt(self):
        code, r, text = self.selftest([{"score": 1e308}], [{"score": -1e308}])
        self.assertEqual((code, r["status"]), (0, "PASS"), text)
        self.assertEqual(r["margin"], "2E+308")
        receipt = self.tmp / "extreme.json"
        receipt.write_text(json.dumps(r))
        self.assertEqual(run(S.main, "verify", "--receipt", str(receipt), "--scorer-file", str(self.scorer))[0], 0)
        forged = self.tmp / "forged.json"
        forged.write_text(json.dumps(dict(r, margin="3E+308")))
        self.assertEqual(run(S.main, "verify", "--receipt", str(forged))[0], 1)
        code, r, _ = self.selftest([{"score": 0.3}], [{"score": 0.1}], "--min-margin", "0.2")
        self.assertEqual((code, r["margin"]), (0, 0.2))

    def test_distinct_large_integer_scores_keep_an_exact_margin(self):
        code, r, text = self.selftest([{"score": 9007199254740993}], [{"score": 9007199254740992}])
        self.assertEqual((code, r["status"], r["margin"]), (0, "PASS", 1), text)
        self.assertEqual(r["good_scores"], [9007199254740993])
        receipt = self.tmp / "bigint.json"
        receipt.write_text(json.dumps(r))
        self.assertEqual(run(S.main, "verify", "--receipt", str(receipt), "--scorer-file", str(self.scorer))[0], 0)
        self.assertEqual(self.selftest([{"score": 9007199254740992}], [{"score": 9007199254740993}])[0], 1)

    def test_integer_beyond_the_float_range_is_inconclusive_not_a_crash(self):
        for good, broken in (([{"score": 10 ** 400}], [{"score": 0}]), ([{"score": 1}], [{"score": -10 ** 400}])):
            with self.subTest(good=good):
                code, r, text = self.selftest(good, broken)
                self.assertEqual((code, r["status"], r["margin"]), (3, "INCONCLUSIVE", None), text)
                self.assertIn("SELFTEST_INCONCLUSIVE", text)
                self.assertIn("magnitude unsupported", r["inconclusive"][0]["reason"])
        _, r, _ = self.selftest([{"score": 0.9}], [{"score": 0.1}])
        # A forged huge score is refused; huge range bounds compare exactly and never overflow.
        for change, expect in (({"good_scores": [10 ** 400]}, 1), ({"good_range": [-10 ** 400, 10 ** 400]}, 0),
                               ({"good_range": [10 ** 400, 10 ** 401]}, 1)):
            with self.subTest(change=change):
                forged = self.tmp / "huge.json"
                forged.write_text(json.dumps(dict(r, **change)))
                code, text = run(S.main, "verify", "--receipt", str(forged))
                self.assertEqual(code, expect, text)
                self.assertNotIn("Traceback", text)
                self.assertNotIn("malformed", text)  # re-judged, not swallowed by an exception

    def test_scorer_file_must_appear_in_scorer_cmd(self):
        harness = self.tmp / "harness.py"
        harness.write_text("print(1)\n")
        out = self.tmp / "unbound.json"
        code, text = run(S.main, "selftest", "--scorer-cmd", "%s %s {fixture}" % (sys.executable, self.scorer),
                         "--good", self.fixture(score=0.9), "--broken", self.fixture(score=0.1),
                         "--direction", "higher", "--scorer-file", str(harness), "--out", str(out))
        self.assertEqual(code, 2, text)
        self.assertIn("--scorer-file must appear in --scorer-cmd", text)
        self.assertFalse(out.exists())
        self.assertTrue(S.names_file([sys.executable, str(self.scorer)], str(self.scorer)))
        self.assertFalse(S.names_file([sys.executable, str(self.scorer) + "{fixture}"], str(self.scorer)))
        self.assertTrue(S.names_file(["sh", "-c", "true"], shutil.which("sh")))

    def test_non_finite_or_out_of_range_thresholds_are_refused(self):
        bad = [("--min-margin", "nan"), ("--min-margin", "inf"), ("--good-range", "nan:1"),
               ("--broken-range", "0:inf"), ("--timeout", "nan")]
        for flag, value in bad:
            with self.subTest(flag=flag, value=value), self.assertRaises(SystemExit) as caught:
                self.selftest([{"score": 0.9}], [{"score": 0.1}], flag, value)
            self.assertEqual(caught.exception.code, 2)

    def test_missing_fixture_is_refused(self):
        code, _ = run(S.main, "selftest", "--scorer-cmd", "true", "--good", str(self.tmp / "none"),
                      "--broken", str(self.tmp / "none"), "--direction", "higher")
        self.assertEqual(code, 2)


class TestJudgeCheck(Base):
    def test_family_extraction(self):
        cases = {GPT_ARM: ["openai"], "codex/gpt-placeholder": ["openai"], "claude/placeholder": ["anthropic"],
                 "openrouter/meta/llama-placeholder": ["meta"], "meta/muse-placeholder": ["meta"],
                 "moonshotai/kimi-placeholder": ["moonshot"], "deepseek/deepseek-placeholder": ["deepseek"],
                 "o9-placeholder": ["openai"], "acme/unlisted-placeholder": ["acme"],
                 "mystery-placeholder": [], "claude/gpt-placeholder": ["anthropic", "openai"],
                 "ft:gpt-test-mini:acme:run1:abc123": ["openai"], "unknown/mystery-1": [],
                 "custom-local": [], "acme/custom-1": ["acme"], "x-ai/placeholder": ["xai"],
                 "vendor-a/model-x": ["vendor-a"], "openrouter/vendor-a/model-x": ["vendor-a"],
                 "openrouter/unknown-x": [], "unlisted-local": [], "ft/model-x": [], "local/model-x": [],
                 "vendor-a/two/segments": [], "Vendor_A/model-x": [],
                 "vertex_ai/gemini-placeholder": ["google"], "openrouter/meta/llama3-placeholder": ["meta"]}
        for model, families in cases.items():
            with self.subTest(model=model):
                self.assertEqual(S.family_of(model), families)

    def test_fine_tune_route_shares_its_base_family(self):
        code, r, _ = self.judge(rows_for("A", AGREE * 2), judge="ft:gpt-test-mini:acme:run1:abc123",
                                arms=("openai/gpt-test",))
        self.assertEqual((code, r["disjoint_family"]), (1, False))
        for judge in ("unlisted-local", "custom-local", "openrouter/unknown-x"):
            with self.subTest(judge=judge):
                code, r, _ = self.judge(rows_for("A", AGREE * 2), judge=judge, arms=("openai/gpt-test",))
                self.assertEqual((code, r["disjoint_family"], r["judge_families"]), (1, False, []))

    def test_unlisted_vendor_route_names_its_vendor(self):
        code, r, text = self.judge(rows_for("A", AGREE * 2), judge="vendor-a/model-x", arms=("openai/gpt-test",))
        self.assertEqual((code, r["disjoint_family"], r["judge_families"]), (0, True, ["vendor-a"]), text)
        receipt = self.tmp / "vendor.json"
        receipt.write_text(json.dumps(r))
        self.assertEqual(run(S.main, "verify", "--receipt", str(receipt))[0], 0)
        code, r, _ = self.judge(rows_for("A", AGREE * 2), judge="vendor-a/model-x", arms=("vendor-a/model-y",))
        self.assertEqual((code, r["disjoint_family"]), (1, False))

    def test_non_finite_or_out_of_range_thresholds_are_refused(self):
        bad = [("--min-kappa", "nan"), ("--min-kappa", "inf"), ("--min-kappa", "1.5"), ("--min-kappa", "-2"),
               ("--max-cant-tell", "nan"), ("--max-cant-tell", "1.5"), ("--min-labels", "0")]
        for flag, value in bad:
            with self.subTest(flag=flag, value=value), self.assertRaises(SystemExit) as caught:
                self.judge(rows_for("A", WEAK * 3), flag, value)
            self.assertEqual(caught.exception.code, 2)
        _, good, _ = self.judge(rows_for("A", AGREE * 2))
        for field, value in (("min_kappa", "NaN"), ("min_kappa", "-5"), ("max_cant_tell", "Infinity"),
                             ("max_cant_tell", "5"), ("min_labels", "0"), ("overall_kappa", "NaN"),
                             ("overall_kappa", "1e999"), ("overall_kappa", "-1e999"), ("overall_kappa", "1.5"),
                             ("overall_kappa", "10" + "0" * 400), ("overall_kappa", "true"),
                             ("cant_tell_rate", "-1"), ("n_scored", "-1"), ("n_scored", "999"),
                             ("checked_at", "1e999")):
            with self.subTest(field=field, value=value):
                path = self.tmp / "nonfinite.json"
                path.write_text(json.dumps(dict(good, **{field: "@"})).replace('"@"', value))
                code, text = run(S.main, "verify", "--receipt", str(path))
                self.assertEqual(code, 1, text)
                self.assertNotIn("Traceback", text)
        for value in ("1e999", "2", "-1.01"):
            with self.subTest(per_arm_kappa=value):
                path = self.tmp / "arm.json"
                per_arm = {"A": dict(good["per_arm"]["A"], kappa="@")}
                path.write_text(json.dumps(dict(good, per_arm=per_arm)).replace('"@"', value))
                code, text = run(S.main, "verify", "--receipt", str(path))
                self.assertEqual(code, 1, text)
                self.assertIn("non-finite" if value == "1e999" else "per_arm A kappa", text)

    def test_cohen_kappa_exact_values_and_degenerate_labels(self):
        pairs = [(h, j) for h, j, n in WEAK for _ in range(n)]
        self.assertAlmostEqual(S.cohen_kappa(pairs), 0.4)
        self.assertEqual(S.cohen_kappa([("a", "a"), ("b", "b")]), 1.0)
        self.assertIsNone(S.cohen_kappa([("a", "a")] * 10))  # p_e = 1: never divide by zero
        self.assertIsNone(S.cohen_kappa([]))

    def test_disjoint_agreeing_judge_passes(self):
        code, r, text = self.judge(rows_for("A", AGREE) + rows_for("B", AGREE))
        self.assertEqual(code, 0, text)
        self.assertEqual((r["kind"], r["status"], r["judge_family"]), ("brood_judge_check.v1", "PASS", "google"))
        self.assertEqual(r["arm_families"], [["openai"], ["anthropic"]])
        self.assertTrue(r["disjoint_family"])
        self.assertEqual((r["overall_kappa"], r["n_labels"], r["cant_tell_rate"]), (1.0, 120, 0.0))
        self.assertEqual(set(r["per_arm"]), {"A", "B"})
        self.assertEqual(r["labels_sha256"], S.file_sha(str(self.tmp / "labels.json")))

    def test_shared_or_unknown_family_fails(self):
        rows = rows_for("A", AGREE) + rows_for("B", AGREE)
        for judge in ("openrouter/openai/gpt-placeholder-judge", "claude/placeholder", "mystery-placeholder"):
            with self.subTest(judge=judge):
                code, r, text = self.judge(rows, judge=judge)
                self.assertEqual((code, r["status"], r["disjoint_family"]), (1, "FAIL", False))
                self.assertIn("JUDGE_FAIL", text)
        self.assertEqual(self.judge(rows, arms=(GPT_ARM, "mystery-placeholder"))[0], 1)

    def test_low_kappa_fails(self):
        code, r, _ = self.judge(rows_for("A", WEAK * 2) + rows_for("B", WEAK * 2))
        self.assertEqual((code, r["status"]), (1, "FAIL"))
        self.assertAlmostEqual(r["overall_kappa"], 0.4)

    def test_one_weak_arm_fails_even_when_overall_kappa_clears(self):
        code, r, _ = self.judge(rows_for("A", AGREE * 4) + rows_for("B", WEAK))
        self.assertGreaterEqual(r["overall_kappa"], 0.6)
        self.assertAlmostEqual(r["per_arm"]["B"]["kappa"], 0.4)
        self.assertEqual((code, r["status"]), (1, "FAIL"))

    def test_constant_labels_fail_without_dividing_by_zero(self):
        code, r, _ = self.judge(rows_for("A", [("yes", "yes", 120)]))
        self.assertEqual((code, r["status"], r["overall_kappa"]), (1, "FAIL", None))

    def test_too_few_labels_fail_at_default_and_pass_when_lowered(self):
        rows = rows_for("A", [("yes", "yes", 25), ("no", "no", 25)])
        self.assertEqual(self.judge(rows)[0], 1)
        self.assertEqual(self.judge(rows, "--min-labels", "50")[0], 0)

    def test_cant_tell_markers_and_rate(self):
        rows = rows_for("A", AGREE * 2)
        markers = [{"judge_label": "cant_tell"}, {"judge_label": "cannot_tell"}, {"judge_label": None},
                   {"cant_tell": True}]
        for i, change in enumerate(markers * 5):  # 20 of 120: rate 0.1667 > 0.15
            rows[i].update(change)
        code, r, _ = self.judge(rows)
        self.assertEqual((code, r["n_scored"], r["n_labels"]), (1, 100, 120))
        self.assertAlmostEqual(r["cant_tell_rate"], 20 / 120)
        self.assertEqual(self.judge(rows, "--max-cant-tell", "0.2")[0], 0)

    def test_tsv_labels_and_duplicate_rows(self):
        path = self.tmp / "labels.tsv"
        with open(path, "w", newline="") as handle:
            writer = csv.DictWriter(handle, ["arm", "item_id", "human_label", "judge_label", "cant_tell"],
                                    delimiter="\t")
            writer.writeheader()
            for row in rows_for("A", AGREE * 2):
                writer.writerow(dict(row, cant_tell="0"))
        argv = ["judge-check", "--judge-model", GEMINI_JUDGE, "--arm-model", GPT_ARM, "--labels", str(path)]
        self.assertEqual(run(S.main, *argv)[0], 0)
        rows = rows_for("A", AGREE * 2)
        rows.append(dict(rows[0]))
        self.assertEqual(self.judge(rows)[0], 2)


class TestVerify(Base):
    def write(self, receipt, name="r.json"):
        path = self.tmp / name
        path.write_text(json.dumps(receipt))
        return str(path)

    def test_pass_receipts_verify_and_scorer_file_is_matched(self):
        _, r, _ = self.selftest([{"score": 0.9}], [{"score": 0.1}])
        path = self.write(r)
        self.assertEqual(run(S.main, "verify", "--receipt", path, "--scorer-file", str(self.scorer))[0], 0)
        other = self.tmp / "other.py"
        other.write_text("print(1)\n")
        self.assertEqual(run(S.main, "verify", "--receipt", path, "--scorer-file", str(other))[0], 1)
        _, j, _ = self.judge(rows_for("A", AGREE * 2))
        self.assertEqual(run(S.main, "verify", "--receipt", self.write(j, "j.json"))[0], 0)

    def test_non_pass_tampered_or_wrong_kind_receipts_fail(self):
        _, bad, _ = self.selftest([{"score": 0.1}], [{"score": 0.9}])
        self.assertEqual(run(S.main, "verify", "--receipt", self.write(bad))[0], 1)
        forged = dict(bad, status="PASS")
        code, text = run(S.main, "verify", "--receipt", self.write(forged))
        self.assertEqual(code, 1)
        self.assertIn("disagrees", text)
        _, crashed, _ = self.selftest([{"score": 0.9}], [{"mode": "crash"}])
        self.assertEqual(run(S.main, "verify", "--receipt", self.write(dict(crashed, status="PASS")))[0], 1)
        _, j, _ = self.judge(rows_for("A", WEAK * 3))
        self.assertEqual(run(S.main, "verify", "--receipt", self.write(dict(j, status="PASS")))[0], 1)
        _, good, _ = self.judge(rows_for("A", AGREE * 2))
        self.assertEqual(run(S.main, "verify", "--receipt", self.write(dict(good, overall_kappa=0.5)))[0], 1)
        self.assertEqual(run(S.main, "verify", "--receipt", self.write(dict(good, judge_model=GPT_ARM)),
                             "--kind", "judge")[0], 1)
        self.assertEqual(run(S.main, "verify", "--receipt", self.write(good), "--kind", "selftest")[0], 1)


class InitHooks(Base):
    def setUp(self):
        super().setUp()
        self.state = str(self.tmp / "state")

    def receipts(self, direction="higher", scorer_file=True, good=0.9):
        code, r, _ = self.selftest([{"score": good}], [{"score": 0.5}], direction=direction,
                                   scorer_file=scorer_file)
        path = self.tmp / ("st-%s-%s-%s.json" % (direction, scorer_file, good))
        path.write_text(json.dumps(r))
        return str(path)

    def judge_receipt(self, table=AGREE * 2):
        self.judge(rows_for("A", table))
        return str(self.tmp / "judge.json")


class TestRapidInit(InitHooks):
    def init(self, *extra, harness=None):
        return run(rapid.main, "init", "--harness", *(harness or [str(self.scorer)]), "--editable", "train.py",
                   "--metric", "qps", "--direction", "higher", "--min-effect", "1", "--budget-seconds", "300",
                   "--max-attempts", "60", "--state-dir", self.state, *extra)

    def lock(self):
        return json.loads(Path(self.state, "campaign.lock.json").read_text())

    def test_init_without_flags_is_unchanged(self):
        self.assertEqual(self.init()[0], 0)
        self.assertFalse({"selftest", "judge_check", "require_selftest"} & set(self.lock()))

    def test_bound_pass_receipts_are_recorded(self):
        st, judge = self.receipts(), self.judge_receipt()
        code, text = self.init("--selftest-receipt", st, "--judge-receipt", judge, "--require-selftest")
        self.assertEqual(code, 0, text)
        lock = self.lock()
        self.assertEqual(lock["selftest"]["scorer_sha256"], S.file_sha(str(self.scorer)))
        self.assertEqual(lock["selftest"]["receipt_sha256"], S.file_sha(st))
        self.assertEqual(lock["judge_check"]["judge_family"], "google")
        self.assertTrue(lock["require_selftest"])
        again = self.init("--selftest-receipt", st, "--judge-receipt", judge, "--require-selftest",
                          "--confirm-slots", "6")
        self.assertEqual(again[0], 0, again[1])

    def test_scorer_outside_the_frozen_harness_is_refused(self):
        other = self.tmp / "eval.py"
        other.write_text("frozen v1")
        code, text = self.init("--selftest-receipt", self.receipts(), harness=[str(other)])
        self.assertEqual(code, 2)
        self.assertIn("matches no frozen harness file", text)
        self.assertFalse(os.path.exists(Path(self.state, "campaign.lock.json")))

    def test_require_selftest_refusals(self):
        self.assertEqual(self.init("--require-selftest")[0], 2)
        self.assertEqual(self.init("--require-selftest", "--selftest-receipt", self.receipts(scorer_file=False))[0], 2)
        self.assertEqual(self.init("--require-selftest", "--selftest-receipt", self.receipts(good=0.1))[0], 2)
        self.assertEqual(self.init("--require-selftest", "--selftest-receipt", str(self.tmp / "absent.json"))[0], 2)
        self.assertEqual(self.init("--selftest-receipt", self.receipts(direction="lower", good=0.1))[0], 2)
        self.assertEqual(self.init("--judge-receipt", self.judge_receipt(WEAK * 3))[0], 2)
        self.assertFalse(os.path.exists(Path(self.state, "campaign.lock.json")))

    def test_command_bound_receipt_is_recorded_unbound_without_require(self):
        self.assertEqual(self.init("--selftest-receipt", self.receipts(scorer_file=False))[0], 0)
        self.assertEqual(self.lock()["selftest"]["scorer_sha256_source"], "command")


class TestEvolveInit(InitHooks):
    def init(self, *extra):
        harness = self.tmp / "h"
        harness.mkdir(exist_ok=True)
        (harness / "eval.py").write_text(self.scorer.read_text())
        config = {"base_commit": "a" * 40, "editable": ["src/*.py"], "harness": ["eval.py"],
                  "objective": {"metric": "score", "direction": "higher"},
                  "descriptors": [{"name": "loc", "edges": [10, 20, 40]}],
                  "islands": {"count": 1, "migration_interval": 50}, "meta": {"cadence": 1000},
                  "arms": [{"arm_id": "a", "route": "r1", "style": "diff", "enabled": True}],
                  "budgets": {"max_nodes": 80, "max_evals": 80}, "seed": "s"}
        path = self.tmp / "config.json"
        path.write_text(json.dumps(config))
        return run(E.main, "init", "--state-dir", self.state, "--config", str(path),
                   "--harness-root", str(harness), *extra)

    def lock(self):
        return json.loads(Path(self.state, "campaign.lock.json").read_text())

    def test_init_without_flags_is_unchanged(self):
        self.assertEqual(self.init()[0], 0)
        self.assertEqual(set(self.lock()), {"schema", "harness_root", "config"})

    def test_bound_receipts_are_recorded_and_campaign_still_verifies(self):
        code, text = self.init("--selftest-receipt", self.receipts(), "--judge-receipt", self.judge_receipt(),
                               "--require-selftest")
        self.assertEqual(code, 0, text)
        lock = self.lock()
        self.assertEqual(lock["selftest"]["scorer_sha256"], lock["config"]["harness"]["eval.py"])
        self.assertTrue(lock["require_selftest"])
        self.assertEqual(lock["judge_check"]["overall_kappa"], 1.0)
        self.assertEqual(run(E.main, "verify", "--state-dir", self.state)[0], 0)

    def test_refusals(self):
        for extra in (("--require-selftest",),
                      ("--require-selftest", "--selftest-receipt", self.receipts(scorer_file=False)),
                      ("--selftest-receipt", self.receipts(good=0.1)),
                      ("--selftest-receipt", self.receipts(direction="lower", good=0.1)),
                      ("--judge-receipt", self.judge_receipt(WEAK * 3))):
            with self.subTest(extra=extra):
                self.assertEqual(self.init(*extra)[0], 2)
                self.assertFalse(os.path.exists(Path(self.state, "campaign.lock.json")))

    def test_scorer_hash_mismatch_is_refused(self):
        receipt = self.receipts()
        self.scorer.write_text(SCORER + "# edited after the self-test\n")
        code, text = self.init("--selftest-receipt", receipt)
        self.assertEqual(code, 2)
        self.assertIn("matches no frozen harness file", text)


if __name__ == "__main__":
    unittest.main()
