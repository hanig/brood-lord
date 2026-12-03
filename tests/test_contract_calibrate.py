#!/usr/bin/env python3
"""Tests for `contract.py calibrate`.

The case that matters: a contract of `exists` + `min_size` passes an all-zeros
table exactly as it passes the real one, and calibration must say so before a
run is spent on it. Second: a verifier that rejects garbage only by crashing
on it has not rejected anything.

    python3 tests/test_contract_calibrate.py
"""

import importlib.util
import io
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tests.watchdog_guard import guarded_main

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "skills" / "brood-verified-workflow" / "scripts" / "contract.py"
SPEC = importlib.util.spec_from_file_location("contract_calibrate", SCRIPT)
C = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(C)

CALIBRATED, FAILED, REFUSED = 0, 1, 2

GOOD_TSV = "gene\tvalue\n" + "".join(f"g{i}\t{i * 1.5 + 0.25}\n"
                                     for i in range(40))
# Same header, same row count, same byte length per row: format-valid and
# size-valid, scientifically empty.
WRONG_TSV = "\n".join(
    line if i == 0 else "\t".join([line.split("\t")[0],
                                   "0" * len(line.split("\t")[1])])
    for i, line in enumerate(GOOD_TSV.rstrip("\n").split("\n"))) + "\n"

WEAK = [{"kind": "exists", "path": "out.tsv"},
        {"kind": "min_size", "path": "out.tsv", "bytes": 64}]

# Exits 1 (a clean rejection) on a missing file or degenerate values.
CHECKER = (
    "import os, statistics, sys\n"
    "p = 'out.tsv'\n"
    "if not os.path.isfile(p): sys.exit(1)\n"
    "rows = [l.split('\\t') for l in open(p).read().splitlines()[1:]]\n"
    "vals = [float(r[1]) for r in rows if len(r) == 2]\n"
    "sys.exit(0 if len(vals) >= 10 and statistics.pstdev(vals) > 0 else 1)\n")

# Passes good output, but on degenerate or missing output it raises instead
# of rejecting: ZeroDivisionError / FileNotFoundError, exit 1 with a traceback.
CRASHER = (
    "import statistics\n"
    "rows = [l.split('\\t') for l in open('out.tsv').read().splitlines()[1:]]\n"
    "vals = [float(r[1]) for r in rows]\n"
    "assert 1 / statistics.pstdev(vals) > 0\n")


def py_predicate(source):
    return {"kind": "command",
            "run": f"{shlex.quote(sys.executable)} -c {shlex.quote(source)}"}


def calibrate(*argv):
    out, err = io.StringIO(), io.StringIO()
    code = 0
    with patch.object(sys, "argv", ["contract.py", "calibrate", *map(str, argv)]), \
            redirect_stdout(out), redirect_stderr(err):
        try:
            guarded_main(C.main)
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
    return code, out.getvalue(), err.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.good = self.tmp / "good"
        self.empty = self.tmp / "empty"
        self.wrong = self.tmp / "wrong"
        for d in (self.good, self.empty, self.wrong):
            d.mkdir()
        (self.good / "out.tsv").write_text(GOOD_TSV)
        (self.wrong / "out.tsv").write_text(WRONG_TSV)

    def contract(self, predicates, name="contract.json"):
        path = self.tmp / name
        path.write_text(json.dumps({"predicates": predicates}))
        return path

    def run_json(self, predicates, *extra):
        code, out, err = calibrate("--contract", self.contract(predicates),
                                   "--good", self.good, "--empty", self.empty,
                                   "--wrong", self.wrong, "--json", *extra)
        self.assertIn(code, (CALIBRATED, FAILED), err)
        return code, json.loads(out)

    def fixture(self, report, cls):
        return next(f for f in report["fixtures"] if f["class"] == cls)


class TestFixturesAreHonest(Base):
    def test_wrong_fixture_matches_good_in_format_and_size(self):
        self.assertEqual(len(GOOD_TSV), len(WRONG_TSV))
        self.assertEqual(GOOD_TSV.count("\n"), WRONG_TSV.count("\n"))
        self.assertNotEqual(GOOD_TSV, WRONG_TSV)


class TestWeakContractIsCaught(Base):
    def test_exists_and_min_size_cannot_tell_zeros_from_science(self):
        code, report = self.run_json(WEAK)
        self.assertEqual(code, FAILED)
        self.assertEqual(report["state"], "CALIBRATION_FAILED")
        self.assertEqual(report["schema"], "brood_contract_calibration.v1")
        self.assertTrue(self.fixture(report, "good")["ok"])
        self.assertTrue(self.fixture(report, "empty")["ok"])
        wrong = self.fixture(report, "wrong")
        self.assertFalse(wrong["ok"])
        self.assertIn("accepted output that must fail", wrong["reason"])
        self.assertEqual(len(wrong["culprits"]), 2)
        self.assertTrue(any("min_size" in c for c in wrong["culprits"]))

    def test_text_report_names_the_weak_predicates(self):
        code, out, _ = calibrate("--contract", self.contract(WEAK),
                                 "--good", self.good, "--empty", self.empty,
                                 "--wrong", self.wrong)
        self.assertEqual(code, FAILED)
        self.assertTrue(out.startswith("CALIBRATION_FAILED"))
        self.assertIn("predicate 1 (min_size 'out.tsv')", out)

    def test_contract_written_by_init_is_calibrated_as_declared(self):
        work = self.tmp / "work"
        work.mkdir()
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "init", str(self.tmp / "run"),
             "--command", "true", "--cwd", str(work), "--output", "out.tsv"],
            capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "calibrate", "--contract",
             str(self.tmp / "run" / "contract.json"), "--good", str(self.good),
             "--empty", str(self.empty), "--wrong", str(self.wrong), "--json"],
            capture_output=True, text=True)
        self.assertEqual(r.returncode, FAILED, r.stdout + r.stderr)
        report = json.loads(r.stdout)
        self.assertIsNotNone(report["criteria_digest"])
        self.assertFalse(self.fixture(report, "wrong")["ok"])


class TestStrongContractCalibrates(Base):
    def test_a_non_degeneracy_check_separates_all_three(self):
        code, report = self.run_json(WEAK + [py_predicate(CHECKER)])
        self.assertEqual(code, CALIBRATED, json.dumps(report, indent=1))
        self.assertEqual(report["state"], "CALIBRATED")
        wrong = self.fixture(report, "wrong")["predicates"]
        self.assertEqual([p["outcome"] for p in wrong],
                         ["pass", "pass", "reject"])

    def test_every_wrong_fixture_must_be_rejected(self):
        passing_wrong = self.tmp / "wrong2"
        passing_wrong.mkdir()
        (passing_wrong / "out.tsv").write_text(GOOD_TSV.replace("g1\t", "gX\t"))
        code, report = self.run_json(WEAK + [py_predicate(CHECKER)],
                                     "--wrong", passing_wrong)
        self.assertEqual(code, FAILED)
        oks = [f["ok"] for f in report["fixtures"] if f["class"] == "wrong"]
        self.assertEqual(oks, [True, False])

    def test_a_rejected_good_fixture_fails_calibration(self):
        (self.good / "out.tsv").write_text(WRONG_TSV)
        shutil.rmtree(self.wrong)
        self.wrong.mkdir()
        (self.wrong / "out.tsv").write_text("x")
        code, report = self.run_json(WEAK + [py_predicate(CHECKER)])
        self.assertEqual(code, FAILED)
        good = self.fixture(report, "good")
        self.assertFalse(good["ok"])
        self.assertEqual(good["reason"], "known-good output was rejected")


class TestCrashIsNotRejection(Base):
    def assert_crash_fails(self, predicate, cls):
        code, report = self.run_json([predicate])
        self.assertEqual(code, FAILED, json.dumps(report, indent=1))
        self.assertTrue(self.fixture(report, "good")["ok"])
        bad = self.fixture(report, cls)
        self.assertFalse(bad["ok"])
        self.assertIn("verifier crashed", bad["reason"])
        self.assertEqual(bad["predicates"][0]["outcome"], "crash")
        return bad

    def test_python_traceback_on_wrong_output_is_a_crash(self):
        bad = self.assert_crash_fails(py_predicate(CRASHER), "wrong")
        self.assertIn("traceback", bad["predicates"][0]["detail"])

    def test_python_traceback_on_stdout_is_a_crash(self):
        # `2>&1` moves the traceback to stdout and leaves stderr empty; the
        # exit is still 1, and it is still a crash, not a rejection.
        pred = py_predicate(CRASHER)
        pred["run"] += " 2>&1"
        bad = self.assert_crash_fails(pred, "wrong")
        self.assertIn("traceback", bad["predicates"][0]["detail"])
        self.assertIn("rc=1", bad["predicates"][0]["detail"])

    def test_python_traceback_on_empty_output_is_a_crash(self):
        self.assert_crash_fails(py_predicate(CRASHER), "empty")

    def test_missing_binary_exit_127_is_a_crash(self):
        pred = {"kind": "command", "run": "test -s out.tsv && cut -f2 out.tsv "
                "| grep -q '[1-9]' || brood-no-such-checker-binary out.tsv"}
        for cls in ("empty", "wrong"):
            with self.subTest(fixture=cls):
                bad = self.assert_crash_fails(pred, cls)
                self.assertIn("rc=127", bad["predicates"][0]["detail"])

    def test_a_signal_is_a_crash(self):
        pred = {"kind": "command",
                "run": "cut -f2 out.tsv | grep -q '[1-9]' || kill -KILL $$"}
        self.assert_crash_fails(pred, "wrong")

    def test_an_exit_code_other_than_one_is_a_crash(self):
        pred = {"kind": "command",
                "run": "cut -f2 out.tsv | grep -q '[1-9]' || exit 2"}
        self.assert_crash_fails(pred, "wrong")

    def test_a_timeout_is_a_crash(self):
        pred = {"kind": "command", "timeout": 1,
                "run": "cut -f2 out.tsv | grep -q '[1-9]' || sleep 30"}
        self.assert_crash_fails(pred, "wrong")

    def test_a_crash_beside_a_clean_rejection_still_fails(self):
        code, report = self.run_json(WEAK + [py_predicate(CRASHER)])
        self.assertEqual(code, FAILED)
        empty = self.fixture(report, "empty")
        self.assertEqual([p["outcome"] for p in empty["predicates"]],
                         ["reject", "reject", "crash"])
        self.assertFalse(empty["ok"])

    def test_a_crash_on_good_output_is_reported_as_a_crash(self):
        pred = {"kind": "command", "run": "brood-no-such-checker-binary"}
        code, report = self.run_json([pred])
        self.assertEqual(code, FAILED)
        self.assertIn("never a valid pass", self.fixture(report, "good")["reason"])


class TestRefusals(Base):
    def assert_refused(self, *argv, needle=""):
        code, out, err = calibrate(*argv)
        self.assertEqual(code, REFUSED, out + err)
        self.assertIn(needle, err)
        self.assertEqual(out, "")

    def args(self, contract=None, **over):
        dirs = {"good": self.good, "empty": self.empty, "wrong": self.wrong}
        dirs.update(over)
        argv = ["--contract", contract or self.contract(WEAK)]
        for cls, d in dirs.items():
            if d is not None:
                argv += [f"--{cls}", d]
        return argv

    def test_missing_fixture_directory(self):
        for cls in ("good", "empty", "wrong"):
            with self.subTest(fixture=cls):
                self.assert_refused(*self.args(**{cls: self.tmp / "absent"}),
                                    needle="is not a directory")

    def test_no_wrong_or_no_good_fixture(self):
        self.assert_refused(*self.args(wrong=None), needle="--wrong")
        self.assert_refused(*self.args(empty=None), needle="--empty")
        self.assert_refused(*self.args(good=None))

    def test_malformed_contract_json(self):
        bad = self.tmp / "bad.json"
        bad.write_text("{not json")
        self.assert_refused(*self.args(contract=bad), needle="not valid JSON")

    def test_contract_shapes_that_cannot_be_calibrated(self):
        cases = {
            "no predicates": {"predicates": []},
            "not a JSON object": [],
            "unknown predicate kind": {"predicates": [{"kind": "nope"}]},
            "unrecognised key": {"predicates": [
                {"kind": "min_lines", "path": "out.tsv", "min": 3}]},
            "leaves the fixture": {"predicates": [
                {"kind": "exists", "path": "/etc/hosts"}]},
            "leaves the fixture ": {"predicates": [
                {"kind": "exists", "path": "../good/out.tsv"}]},
            "must be a string": {"predicates": [{"kind": "command", "run": 5}]},
        }
        for needle, body in cases.items():
            with self.subTest(case=needle):
                path = self.tmp / "shape.json"
                path.write_text(json.dumps(body))
                self.assert_refused(*self.args(contract=path),
                                    needle=needle.strip())

    def test_missing_contract_file(self):
        self.assert_refused(*self.args(contract=self.tmp / "absent.json"),
                            needle="is not a file")

    def test_one_directory_cannot_be_two_classes(self):
        self.assert_refused(*self.args(wrong=self.good),
                            needle="one directory cannot have two")


if __name__ == "__main__":
    unittest.main()
