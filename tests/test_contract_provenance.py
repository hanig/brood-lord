#!/usr/bin/env python3
"""Promoted provenance for contract.py (`init --promoted --phase-id`).

A promoted phase result must name committed driver code, digests of what it
read and wrote, and the counts the job itself observed. Every breach below is
exit 4 CONTRACT_VIOLATED, never SCIENTIFIC_PASS, and a contract declared
without --promoted behaves exactly as before.

Runs contract.main() in-process under guarded_main, in throwaway git
repositories inside a TemporaryDirectory. No cluster, no network.
"""

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
from tests.watchdog_guard import guarded_main  # noqa: E402

SCRIPT = REPO / "skills" / "brood-verified-workflow" / "scripts" / "contract.py"
FIXTURE = REPO / "tests" / "fixtures" / "phase_audit" / "promoted_receipt_v1.json"
PROV_MODULE = "_brood_verified_workflow_provenance"
PASS, VIOLATED, INCOMPLETE = 0, 4, 6
BIG = 2 * 1024 * 1024 + 1
BOUNDS = {"n_rows": {"min": 5000}, "n_folds": {"equals": 5}}
GOOD_COUNTS = {"n_rows": 5000, "n_folds": 5, "n_seeds": 3}

# The frozen provenance_schema_version 1 shape: every key, in order.
FROZEN_KEYS = ["provenance_schema_version", "result_tier", "phase_id",
               "entrypoint", "argv", "inputs", "outputs", "observed_counts",
               "expected_bounds"]
FROZEN_ENTRYPOINT = ["mode", "path", "realpath", "repo_relpath", "git_commit",
                     "repo_clean_tracked", "script_sha256", "wrapper_path",
                     "wrapper_sha256", "legacy_pin_reason"]
FROZEN_INPUT = ["role", "path", "size_bytes", "sha256", "source_run_id"]
FROZEN_OUTPUT = ["role", "path", "size_bytes", "sha256"]
HEX64 = re.compile(r"[0-9a-f]{64}\Z")


def _load_contract():
    spec = importlib.util.spec_from_file_location("contract_provenance_cut",
                                                  str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


C = _load_contract()


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Base(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(os.path.realpath(td.name))
        env = {"HOME": str(self.tmp), "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CEILING_DIRECTORIES": str(self.tmp)}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            os.environ.pop(k, None)
        self.repo = self.tmp / "repo"
        (self.repo / "scripts").mkdir(parents=True)
        (self.repo / "lib").mkdir()
        self.train = self.repo / "scripts" / "train.py"
        self.train.write_text("print('train')\n")
        (self.repo / "lib" / "util.py").write_text("X = 1\n")
        self.git("init", "-q")
        self.commit("init")
        self.scratch = self.tmp / "scratch"
        self.scratch.mkdir()
        self.data = self.tmp / "data" / "input.tsv"
        self.data.parent.mkdir()
        self.data.write_bytes(b"a\tb\n" * 100)
        self.out = self.tmp / "out" / "model.ckpt"
        self.out.parent.mkdir()
        self.run_dir = self.tmp / "run"

    def git(self, *args):
        r = subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t",
                            "-c", "user.email=t@example.invalid",
                            "-c", "commit.gpgsign=false", *args],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def commit(self, msg):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", msg)

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with mock.patch.object(sys, "argv", ["contract.py", *argv]), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            try:
                guarded_main(C.main)
            except SystemExit as e:
                if isinstance(e.code, int) or e.code is None:
                    code = e.code or 0
                else:
                    code = 1
                    err.write(str(e.code))
        return code, out.getvalue(), err.getvalue()

    def promoted_init(self, *extra, script="scripts/train.py",
                      command="python3 scripts/train.py --config c.json",
                      inputs=True, bounds=BOUNDS, cwd=None):
        argv = ["init", str(self.run_dir), "--cwd", str(cwd or self.repo),
                "--command", command, "--output", str(self.out),
                "--provenance-output", "checkpoint={}".format(self.out)]
        argv += ["--promoted", "--phase-id", "demo-phase"]
        if script is not None:
            argv += ["--script", script]
        if inputs:
            argv += ["--provenance-input", "dataset={}".format(self.data)]
        if bounds is not None:
            argv += ["--expected-bounds", json.dumps(bounds)]
        return self.cli(*(argv + list(extra)))

    def assert_init_ok(self, *a, **kw):
        code, out, err = self.promoted_init(*a, **kw)
        self.assertEqual(code, 0, err)

    def assert_refused(self, result, needle):
        code, _, err = result
        self.assertEqual(code, VIOLATED, err)
        self.assertIn("CONTRACT_VIOLATED", err)
        self.assertIn(needle, err)
        self.assertFalse((self.run_dir / "contract.json").exists())

    def finish(self, counts=GOOD_COUNTS, payload=b"weights" * 100):
        self.out.write_bytes(payload)
        if counts is not None:
            (self.run_dir / "observed_counts.json").write_text(
                json.dumps(counts))
        code, _, err = self.cli("record", str(self.run_dir), "--exit-code", "0")
        self.assertEqual(code, 0, err)

    def check(self, *extra):
        code, out, err = self.cli("check", str(self.run_dir), "--json", *extra)
        receipt = json.loads((self.run_dir / "verification.json").read_text())
        return code, receipt

    def assert_violated(self, needle, *extra):
        code, receipt = self.check(*extra)
        self.assertEqual(code, VIOLATED, receipt["reasons"])
        self.assertEqual(receipt["state"], "CONTRACT_VIOLATED")
        self.assertTrue(any(needle in r for r in receipt["reasons"]),
                        receipt["reasons"])
        return receipt

    def contract(self):
        return json.loads((self.run_dir / "contract.json").read_text())

    def write_contract(self, c):
        (self.run_dir / "contract.json").write_text(json.dumps(c))


class TestPromotedInitRefusals(Base):
    def test_missing_phase_id_is_refused(self):
        code, _, err = self.cli(
            "init", str(self.run_dir), "--cwd", str(self.repo), "--command",
            "python3 scripts/train.py", "--output", str(self.out),
            "--promoted", "--script", "scripts/train.py")
        self.assertEqual(code, VIOLATED, err)
        self.assertIn("--phase-id", err)
        self.assertFalse((self.run_dir / "contract.json").exists())

    def test_missing_script_is_refused(self):
        self.assert_refused(self.promoted_init(script=None), "--script")

    def test_scratch_driver_outside_git_is_refused(self):
        ghost = self.scratch / "ghost.py"
        ghost.write_text("print('ghost')\n")
        self.assert_refused(
            self.promoted_init(script=str(ghost),
                               command="python3 {}".format(ghost)),
            "not inside a git repository")

    def test_symlink_in_repo_pointing_outside_git_is_refused(self):
        ghost = self.scratch / "ghost.py"
        ghost.write_text("print('ghost')\n")
        link = self.repo / "scripts" / "ghost.py"
        os.symlink(str(ghost), str(link))
        self.assert_refused(
            self.promoted_init(script="scripts/ghost.py",
                               command="python3 scripts/ghost.py"),
            "symlink")

    def test_tracked_git_symlink_is_refused(self):
        os.symlink("train.py", str(self.repo / "scripts" / "link.py"))
        self.commit("tracked symlink")
        self.assertTrue(self.git("ls-tree", "HEAD", "scripts/link.py")
                        .startswith("120000"))
        self.assert_refused(
            self.promoted_init(script="scripts/link.py",
                               command="python3 scripts/link.py"),
            "120000")

    def test_untracked_script_in_repo_is_refused(self):
        (self.repo / "scripts" / "new.py").write_text("print(1)\n")
        self.assert_refused(
            self.promoted_init(script="scripts/new.py",
                               command="python3 scripts/new.py"),
            "not tracked at HEAD")

    def test_uncommitted_edit_to_driver_is_refused(self):
        self.train.write_text("print('edited')\n")
        self.assert_refused(self.promoted_init(), "differs from HEAD")

    def test_dirty_tracked_library_is_refused(self):
        (self.repo / "lib" / "util.py").write_text("X = 2\n")
        self.assert_refused(self.promoted_init(), "differ from HEAD")

    def test_staged_only_library_change_is_refused(self):
        (self.repo / "lib" / "util.py").write_text("X = 3\n")
        self.git("add", "lib/util.py")
        self.assert_refused(self.promoted_init(), "differ from HEAD")

    def test_argv_that_runs_another_script_is_refused(self):
        self.assert_refused(
            self.promoted_init(command="python3 {}".format(
                self.scratch / "other.py")),
            "does not invoke the declared --script")

    def test_untracked_file_does_not_make_the_tree_dirty(self):
        (self.repo / "notes.txt").write_text("scratch notes\n")
        self.assert_init_ok()

    def test_promoted_only_flag_without_promoted_is_refused(self):
        code, _, err = self.cli(
            "init", str(self.run_dir), "--cwd", str(self.repo), "--command",
            "true", "--output", str(self.out), "--phase-id", "demo-phase")
        self.assertEqual(code, 2, err)
        self.assertIn("only with --promoted", err)
        self.assertFalse((self.run_dir / "contract.json").exists())

    def test_malformed_bounds_are_refused(self):
        for bad in ({"n_rows": {"at_least": 5}}, {"n_rows": {"min": True}},
                    {"n_rows": {"min": 9, "max": 1}}, {}):
            with self.subTest(bounds=bad):
                self.assert_refused(self.promoted_init(bounds=bad), "bound")

    def test_malformed_input_digest_is_refused(self):
        spec = json.dumps({"role": "dataset", "path": str(self.data),
                           "size_bytes": self.data.stat().st_size,
                           "sha256": "NOT-HEX"})
        self.assert_refused(
            self.promoted_init("--provenance-input", spec, inputs=False),
            "64 lowercase hex")

    def test_wrong_input_digest_is_refused(self):
        spec = json.dumps({"role": "dataset", "path": str(self.data),
                           "size_bytes": self.data.stat().st_size,
                           "sha256": "0" * 64})
        self.assert_refused(
            self.promoted_init("--provenance-input", spec, inputs=False),
            "not the declared")

    def test_large_input_needs_compute_node_digest_or_hash_large(self):
        big = self.tmp / "data" / "big.bin"
        big.write_bytes(b"\0" * BIG)
        self.assert_refused(
            self.promoted_init("--provenance-input", "big={}".format(big)),
            "> 2 MiB")
        self.assert_init_ok("--provenance-input", "big={}".format(big),
                            "--hash-large")
        self.assertEqual(self.contract()["provenance_contract"]["inputs"][1]
                         ["sha256"], sha(big.read_bytes()))

    def test_large_input_with_compute_node_metadata_is_not_hashed(self):
        big = self.tmp / "data" / "big.bin"
        big.write_bytes(b"\0" * BIG)
        spec = {"role": "big", "path": str(big), "size_bytes": BIG,
                "sha256": "a" * 64, "source_run_id": "run-7"}
        P = C._provenance()
        hashed = []
        real = P.sha256_file
        with mock.patch.object(P, "sha256_file",
                               lambda p: hashed.append(str(p)) or real(p)):
            self.assert_init_ok("--provenance-input", json.dumps(spec))
        self.assertIn(str(self.data), hashed)
        self.assertNotIn(str(big), hashed)
        rec = self.contract()["provenance_contract"]["inputs"][1]
        self.assertEqual((rec["sha256"], rec["source_run_id"]),
                         ("a" * 64, "run-7"))
        spec["size_bytes"] = BIG + 5
        code, _, err = self.promoted_init("--force", "--provenance-input",
                                          json.dumps(spec))
        self.assertEqual(code, VIOLATED, err)
        self.assertIn("not the declared", err)


class TestPromotedCheck(Base):
    def test_clean_committed_run_passes_with_frozen_block(self):
        self.assert_init_ok()
        c = self.contract()
        self.assertIs(c["promoted"], True)
        self.assertEqual(c["criteria_digest"], C.criteria_digest(c))
        self.finish()
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])
        block = receipt["provenance"]
        self.assertEqual(list(block), FROZEN_KEYS)
        self.assertEqual(list(block["entrypoint"]), FROZEN_ENTRYPOINT)
        for rec in block["inputs"]:
            self.assertEqual(list(rec), FROZEN_INPUT)
        for rec in block["outputs"]:
            self.assertEqual(list(rec), FROZEN_OUTPUT)
        ep = block["entrypoint"]
        self.assertEqual(block["provenance_schema_version"], 1)
        self.assertEqual(block["result_tier"], "promoted")
        self.assertEqual(block["phase_id"], "demo-phase")
        self.assertEqual(ep["mode"], "committed")
        self.assertEqual(ep["realpath"], str(self.train))
        self.assertEqual(ep["repo_relpath"], "scripts/train.py")
        self.assertEqual(ep["git_commit"], self.git("rev-parse", "HEAD"))
        self.assertIs(ep["repo_clean_tracked"], True)
        self.assertEqual(ep["script_sha256"], sha(self.train.read_bytes()))
        self.assertIsNone(ep["legacy_pin_reason"])
        self.assertEqual(block["argv"], ["python3", "scripts/train.py",
                                         "--config", "c.json"])
        self.assertEqual(block["inputs"], [{
            "role": "dataset", "path": str(self.data),
            "size_bytes": self.data.stat().st_size,
            "sha256": sha(self.data.read_bytes()), "source_run_id": None}])
        self.assertEqual(block["outputs"], [{
            "role": "checkpoint", "path": str(self.out),
            "size_bytes": self.out.stat().st_size,
            "sha256": sha(self.out.read_bytes())}])
        self.assertEqual(block["observed_counts"], GOOD_COUNTS)
        self.assertEqual(block["expected_bounds"], BOUNDS)

    def test_block_shape_matches_the_frozen_fixture_when_present(self):
        if not FIXTURE.exists():
            self.skipTest("frozen fixture not in this tree")
        fx = json.loads(FIXTURE.read_text())
        fx = fx.get("provenance", fx)
        self.assertEqual(sorted(fx), sorted(FROZEN_KEYS))
        self.assertEqual(sorted(fx["entrypoint"]), sorted(FROZEN_ENTRYPOINT))
        self.assertEqual(sorted(fx["inputs"][0]), sorted(FROZEN_INPUT))
        self.assertEqual(sorted(fx["outputs"][0]), sorted(FROZEN_OUTPUT))

    def test_wrapper_is_locked_and_recorded(self):
        wrapper = self.repo / "scripts" / "run.sh"
        wrapper.write_text("#!/bin/sh\npython3 scripts/train.py\n")
        self.commit("wrapper")
        self.assert_init_ok("--wrapper", "scripts/run.sh",
                            command="sh scripts/run.sh")
        self.finish()
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])
        ep = receipt["provenance"]["entrypoint"]
        self.assertEqual(ep["wrapper_sha256"], sha(wrapper.read_bytes()))
        wrapper.write_text("#!/bin/sh\npython3 /elsewhere/ghost.py\n")
        self.assert_violated("wrapper")

    def test_post_init_driver_edit_is_violation(self):
        self.assert_init_ok()
        self.finish()
        self.train.write_text("print('edited after init')\n")
        self.assert_violated("edited after init")

    def test_post_init_driver_edit_committed_is_still_violation(self):
        self.assert_init_ok()
        self.finish()
        self.train.write_text("print('edited and committed')\n")
        self.commit("sneaky")
        self.assert_violated("edited after init")

    def test_submit_refuses_after_driver_edit(self):
        self.assert_init_ok()
        self.train.write_text("print('edited')\n")
        code, _, err = self.cli("submit", str(self.run_dir))
        self.assertEqual(code, VIOLATED, err)
        self.assertIn("refusing to submit", err)

    def test_record_warns_after_driver_edit_but_keeps_evidence(self):
        self.assert_init_ok()
        self.train.write_text("print('edited')\n")
        code, _, err = self.cli("record", str(self.run_dir), "--exit-code", "0")
        self.assertEqual(code, 0)
        self.assertIn("WARNING: promoted provenance", err)
        self.assertTrue((self.run_dir / "attempts.jsonl").exists())

    def test_missing_observed_counts_is_violation(self):
        # No bounds, so only the missing file itself can refuse the pass.
        self.assert_init_ok(bounds=None)
        self.finish(counts=None)
        receipt = self.assert_violated("the job must write the counts")
        self.assertIsNone(receipt["provenance"]["observed_counts"])

    def test_empty_observed_counts_is_violation(self):
        self.assert_init_ok()
        self.finish(counts={})
        self.assert_violated("non-empty")

    def test_non_numeric_or_negative_counts_are_violation(self):
        for bad in ({"n_rows": -1, "n_folds": 5}, {"n_rows": True, "n_folds": 5},
                    {"n_rows": "5000", "n_folds": 5}):
            with self.subTest(counts=bad):
                self.assert_init_ok("--force")
                self.finish(counts=bad)
                self.assert_violated("non-negative")

    def test_min_bound_violation(self):
        self.assert_init_ok()
        self.finish(counts={"n_rows": 1200, "n_folds": 5})
        self.assert_violated("n_rows = 1200 is below min 5000")

    def test_equals_bound_violation(self):
        self.assert_init_ok()
        self.finish(counts={"n_rows": 5000, "n_folds": 4})
        self.assert_violated("n_folds = 4 does not equal 5")

    def test_max_bound_violation(self):
        self.assert_init_ok(bounds={"n_neg": {"max": 10000}})
        self.finish(counts={"n_neg": 10001})
        self.assert_violated("above max 10000")

    def test_bound_without_observed_count_is_violation(self):
        self.assert_init_ok()
        self.finish(counts={"n_rows": 5000})
        self.assert_violated("do not report it")

    def test_counts_without_bounds_pass(self):
        self.assert_init_ok(bounds=None)
        self.finish()
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])
        self.assertEqual(receipt["provenance"]["expected_bounds"], {})

    def test_input_drift_is_violation(self):
        self.assert_init_ok()
        self.finish()
        self.data.write_bytes(b"x\ty\n" * 100)
        self.assert_violated("content changed")

    def test_malformed_locked_input_digest_is_violation(self):
        self.assert_init_ok()
        self.finish()
        c = self.contract()
        c["provenance_contract"]["inputs"][0]["sha256"] = "zz"
        self.write_contract(c)
        self.assert_violated("64-hex sha256")

    def test_missing_output_is_violation(self):
        self.assert_init_ok()
        (self.run_dir / "observed_counts.json").write_text(
            json.dumps(GOOD_COUNTS))
        self.cli("record", str(self.run_dir), "--exit-code", "0")
        self.assert_violated("does not exist")

    def test_large_output_needs_digest_and_is_never_bulk_hashed(self):
        self.assert_init_ok()
        self.finish(payload=b"\1" * BIG)
        P = C._provenance()
        hashed = []
        real = P.sha256_file
        with mock.patch.object(P, "sha256_file",
                               lambda p: hashed.append(str(p)) or real(p)):
            self.assert_violated("no compute-node sha256")
            (self.run_dir / "output_digests.json").write_text(json.dumps(
                [{"path": str(self.out), "size_bytes": BIG - 7,
                  "sha256": "b" * 64}]))
            self.assert_violated("size_bytes equal to the file's")
            (self.run_dir / "output_digests.json").write_text(json.dumps(
                [{"path": str(self.out), "size_bytes": BIG,
                  "sha256": "NOTHEX"}]))
            self.assert_violated("64-hex sha256")
        self.assertNotIn(str(self.out), hashed)

    def test_large_output_with_compute_node_digest_passes(self):
        self.assert_init_ok()
        self.finish(payload=b"\2" * BIG)
        code, out, err = self.cli("digest", str(self.run_dir))
        self.assertEqual(code, 0, err)
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])
        self.assertEqual(receipt["provenance"]["outputs"][0]["sha256"],
                         sha(self.out.read_bytes()))

    def test_large_output_passes_with_hash_large(self):
        self.assert_init_ok()
        self.finish(payload=b"\3" * BIG)
        code, receipt = self.check("--hash-large")
        self.assertEqual(code, PASS, receipt["reasons"])

    def test_small_output_contradicting_its_digest_is_violation(self):
        self.assert_init_ok()
        self.finish()
        (self.run_dir / "output_digests.json").write_text(json.dumps(
            {"outputs": [{"path": str(self.out),
                          "size_bytes": self.out.stat().st_size,
                          "sha256": "c" * 64}]}))
        self.assert_violated("does not match its compute-node sha256")

    def test_dropping_promoted_fields_cannot_pass(self):
        self.assert_init_ok()
        self.finish()
        c = self.contract()
        del c["promoted"]
        del c["provenance_contract"]
        self.write_contract(c)
        code, receipt = self.check()
        self.assertEqual(code, INCOMPLETE, receipt["reasons"])
        self.assertNotIn("provenance", receipt)

    def test_malformed_locked_bounds_are_violation_not_crash(self):
        self.assert_init_ok()
        self.finish()
        c = self.contract()
        c["provenance_contract"]["expected_bounds"] = ["n_rows"]
        self.write_contract(c)
        receipt = self.assert_violated("expected_bounds is not an object")
        self.assertEqual(receipt["provenance"]["expected_bounds"], {})

    def test_promoted_without_provenance_contract_is_violation(self):
        self.assert_init_ok()
        self.finish()
        c = self.contract()
        del c["provenance_contract"]
        self.write_contract(c)
        self.assert_violated("provenance_contract is missing")


class TestLegacyPinned(Base):
    def setUp(self):
        super().setUp()
        self.ghost = self.scratch / "ghost.py"
        self.ghost.write_bytes(b"print('legacy')\n")
        self.cmd = "python3 {}".format(self.ghost)

    def legacy(self, *extra):
        return self.promoted_init("--legacy-pinned", *extra,
                                  script=str(self.ghost), command=self.cmd)

    def test_missing_sha_is_refused(self):
        self.assert_refused(self.legacy("--legacy-pin-reason", "old run"),
                            "--script-sha256")

    def test_missing_reason_is_refused(self):
        self.assert_refused(
            self.legacy("--script-sha256", sha(self.ghost.read_bytes())),
            "--legacy-pin-reason")

    def test_wrong_sha_is_refused(self):
        self.assert_refused(
            self.legacy("--script-sha256", "f" * 64,
                        "--legacy-pin-reason", "old run"),
            "not the pinned")

    def test_pin_flags_without_legacy_pinned_are_refused(self):
        self.assert_refused(
            self.promoted_init("--script-sha256", "f" * 64),
            "only with --legacy-pinned")

    def test_valid_pin_passes_and_catches_post_init_edit(self):
        code, _, err = self.legacy("--script-sha256",
                                   sha(self.ghost.read_bytes()),
                                   "--legacy-pin-reason", "pre-2026 driver")
        self.assertEqual(code, 0, err)
        self.finish()
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])
        ep = receipt["provenance"]["entrypoint"]
        self.assertEqual(ep["mode"], "legacy_pinned")
        self.assertEqual(ep["legacy_pin_reason"], "pre-2026 driver")
        self.assertIsNone(ep["git_commit"])
        self.assertIsNone(ep["repo_relpath"])
        self.assertEqual(ep["script_sha256"], sha(self.ghost.read_bytes()))
        self.ghost.write_bytes(b"print('swapped')\n")
        self.assert_violated("edited after init")


class TestNonPromotedUnchanged(Base):
    def test_plain_contract_has_no_promoted_fields_or_block(self):
        code, _, err = self.cli("init", str(self.run_dir), "--cwd",
                                str(self.repo), "--command", "true",
                                "--output", str(self.out))
        self.assertEqual(code, 0, err)
        c = self.contract()
        self.assertNotIn("promoted", c)
        self.assertNotIn("provenance_contract", c)
        legacy = json.dumps({k: c.get(k) for k in C.DIGESTED_FIELDS},
                            sort_keys=True, default=str)
        self.assertEqual(c["criteria_digest"],
                         hashlib.sha256(legacy.encode()).hexdigest()[:16])
        self.out.write_bytes(b"result\n")
        self.cli("record", str(self.run_dir), "--exit-code", "0")
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])
        self.assertNotIn("provenance", receipt)

    def test_dirty_tree_is_still_fine_without_promoted(self):
        (self.repo / "lib" / "util.py").write_text("X = 9\n")
        code, _, err = self.cli("init", str(self.run_dir), "--cwd",
                                str(self.repo), "--command", "true",
                                "--output", str(self.out))
        self.assertEqual(code, 0, err)
        self.assertTrue(self.contract()["repo"]["dirty"])



class TestRound2Entrypoint(Base):
    """The locked driver must be the program argv EXECUTES (round 2)."""

    def test_argv_json_that_disagrees_with_command_is_refused(self):
        ghost = self.scratch / "ghost.py"
        ghost.write_text("print('ghost')\n")
        self.assert_refused(
            self.promoted_init("--argv-json",
                               json.dumps(["python3", "scripts/train.py"]),
                               command="python3 {}".format(ghost)),
            "does not match --command")

    def test_driver_as_trailing_argument_is_refused(self):
        ghost = self.scratch / "ghost.py"
        ghost.write_text("print('ghost')\n")
        self.assert_refused(
            self.promoted_init(command="python3 {} scripts/train.py".format(
                ghost)),
            "it executes {}".format(ghost))

    def test_argv_json_equal_to_command_is_accepted(self):
        self.assert_init_ok("--argv-json", json.dumps(
            ["python3", "scripts/train.py", "--config", "c.json"]))

    def test_pwd_in_command_is_expanded_to_cwd(self):
        for cmd in ('python3 "$PWD/scripts/train.py"',
                    "python3 ${PWD}/scripts/train.py --x 1"):
            with self.subTest(command=cmd):
                self.assert_init_ok("--force", command=cmd)
                argv = self.contract()["provenance_contract"]["argv"]
                self.assertEqual(argv[1], str(self.train))

    def test_pwd_in_argv_json_is_expanded_before_comparing(self):
        self.assert_init_ok(
            "--argv-json", json.dumps(["python3", "$PWD/scripts/train.py"]),
            command="python3 {}".format(self.train))

    def test_quoted_literal_pwd_arguments_are_not_expanded(self):
        self.assert_init_ok("--argv-json", json.dumps(
            ["python3", "scripts/train.py", "$PWD", "${PWD}"]),
            command=r"python3 scripts/train.py \$PWD '${PWD}'")
        self.assertEqual(self.contract()["provenance_contract"]["argv"][-2:],
                         ["$PWD", "${PWD}"])

    def test_literal_pwd_is_not_mistaken_for_the_driver(self):
        self.assert_refused(self.promoted_init(
            command="python3 '$PWD/scripts/train.py'"),
            "does not invoke the declared --script")

    def test_symlink_parent_is_refused_before_dotdot(self):
        nested = self.scratch / "nested"
        nested.mkdir()
        (self.scratch / "train.py").write_text("print('not locked')\n")
        (self.repo / "scripts" / "alias").symlink_to(nested)
        self.assert_refused(self.promoted_init(
            command="python3 scripts/alias/../train.py"),
            "uses symlink")

    def test_compound_command_is_not_a_static_argv(self):
        self.assert_refused(self.promoted_init(
            command="python3 scripts/train.py; python3 other.py"),
            "single simple shell command")

    def test_wrapper_must_be_the_executed_program(self):
        wrapper = self.repo / "scripts" / "run.sh"
        wrapper.write_text("#!/bin/sh\npython3 scripts/train.py\n")
        self.commit("wrapper")
        self.assert_refused(
            self.promoted_init("--wrapper", "scripts/run.sh",
                               command="python3 scripts/train.py"),
            "does not invoke the declared --wrapper")

    def test_launcher_forms_reach_the_driver(self):
        P = C._provenance()
        cwd = str(self.repo)
        train = str(self.train)
        for cmd in (
                "python3 scripts/train.py",
                "/usr/bin/python3.11 -u -B -W ignore scripts/train.py --x 1",
                "python3 -W ignore -OO scripts/train.py",
                "env -u FOO OMP_NUM_THREADS=1 python3 scripts/train.py",
                "CUDA_VISIBLE_DEVICES=0 python scripts/train.py",
                "./scripts/train.py", "scripts/train.py --x",
                "srun -n 4 -lN2 --mem=8G --ntasks 4 python3 scripts/train.py",
                "srun --exclusive -- python3 scripts/train.py",
                "torchrun --nproc_per_node 4 --standalone scripts/train.py",
                "torchrun --nproc-per-node=4 scripts/train.py --lr 1",
                "srun torchrun --nnodes 2 scripts/train.py",
                "accelerate launch --num_processes 2 --multi_gpu "
                "--mixed_precision=bf16 scripts/train.py",
                "mpirun -np 4 python3 scripts/train.py",
                "bash -ex scripts/train.py", "sh scripts/train.py"):
            with self.subTest(command=cmd):
                argv, assignments = P.resolve_argv(cmd, None, cwd)
                self.assertEqual(P.executed_entrypoint(
                    argv, cwd, shell_assignments=assignments), train)

    def test_bypass_and_unclassifiable_forms_are_refused(self):
        P = C._provenance()
        cwd = str(self.repo)
        ghost = str(self.scratch / "ghost.py")
        for cmd in (
                "python3 {g} scripts/train.py",
                "python3 -u {g} scripts/train.py",
                "python3 -W ignore {g} scripts/train.py",
                "python3 -c 'import runpy' scripts/train.py",
                "python3 -Bc pass scripts/train.py",
                "python3 - scripts/train.py",
                "bash -c 'python3 {g}' scripts/train.py",
                "sh -s scripts/train.py", "sh -ec 'x' scripts/train.py",
                "env -S 'python3 {g}' scripts/train.py",
                "env -C /tmp python3 scripts/train.py",
                "srun -l {g} scripts/train.py",
                "srun -D /tmp python3 scripts/train.py",
                "srun --chdir=/tmp python3 scripts/train.py",
                "srun --made-up {g} scripts/train.py",
                "torchrun --standalone {g} scripts/train.py",
                "torchrun --stand {g} scripts/train.py",
                "torchrun --bogus {g} scripts/train.py",
                "accelerate launch --cpu {g} scripts/train.py",
                "accelerate config scripts/train.py",
                "mpirun -wdir /tmp python3 scripts/train.py",
                "train.py", "python3", "env X=1"):
            cmd = cmd.format(g=ghost)
            with self.subTest(command=cmd):
                argv, assignments = P.resolve_argv(cmd, None, cwd)
                try:
                    ran = P.executed_entrypoint(
                        argv, cwd, shell_assignments=assignments)
                except P._Refuse:
                    continue
                self.assertNotEqual(ran, str(self.train), cmd)


class TestRound3Entrypoint(Base):
    """Declaration and parser policy only; fixtures are never executed."""

    def test_empty_operand_is_retained_with_or_without_argv_json(self):
        for extra in ((), ("--argv-json", json.dumps(
                ["python3", "scripts/train.py", "--prefix", ""]))):
            with self.subTest(explicit=bool(extra)):
                self.assert_init_ok("--force", *extra, command=(
                    'python3 scripts/train.py --prefix ""'))
                self.assertEqual(self.contract()["provenance_contract"]["argv"],
                                 ["python3", "scripts/train.py", "--prefix", ""])

    def test_empty_program_is_refused(self):
        self.assert_refused(self.promoted_init(command='"" scripts/train.py'),
                            "non-empty")

    def test_optional_srun_arguments_do_not_consume_the_program(self):
        P = C._provenance()
        for name in ("nice", "propagate", "bcast", "compress", "kill-command",
                     "resv-ports", "exclusive", "immediate", "kill-on-bad-exit",
                     "no-kill", "overlap", "pty"):
            for eq in ("", "=1"):
                option = "--" + name + eq
                with self.subTest(option=option):
                    self.assertEqual(P.executed_entrypoint([
                        "srun", option, "python3", "-B", "scripts/train.py"
                    ], self.repo, shell_assignments=()), str(self.train))

    def test_required_srun_options_still_consume_a_separate_argument(self):
        self.assert_init_ok(command=(
            "srun --account lab --export ALL,OMP_NUM_THREADS=2 "
            "python3 -B scripts/train.py"))

    def test_srun_refuses_unlocked_hooks(self):
        for name in ("prolog", "epilog", "task-prolog", "task-epilog"):
            for sep in (" ", "="):
                with self.subTest(name=name, sep=sep):
                    self.assert_command_refused(
                        "srun --{}{}hook.sh python3 scripts/train.py".format(
                            name, sep), "additional executable")

    def test_parallel_launchers_refuse_multiple_programs(self):
        for launcher in ("srun", "mpirun", "mpiexec"):
            with self.subTest(launcher=launcher):
                self.assert_command_refused(
                    "{} -n 1 python3 scripts/train.py : -n 1 ./other.py".format(
                        launcher), "standalone ':'")
        self.assert_init_ok(command=(
            "srun -n 1 python3 scripts/train.py --range 1:5"))

    def test_parallel_launchers_refuse_startup_exports(self):
        for options, name in (
                ("srun --export=ALL,PYTHONPATH=", "PYTHONPATH"),
                ("srun --export ALL,PATH", "PATH"),
                ("srun --export=SLURM_CONTAINER=bundle", "SLURM_CONTAINER"),
                ("mpirun -x OMPI_MCA_mca_base_env_list", "OMPI_MCA_mca_base_env_list"),
                ("mpirun -x LD_PRELOAD=", "LD_PRELOAD"),
                ("mpirun -x=DYLD_INSERT_LIBRARIES=", "DYLD_INSERT_LIBRARIES"),
                ("mpirun -genv PYTHONHOME value", "PYTHONHOME"),
                ("mpiexec -env BASH_ENV value", "BASH_ENV")):
            with self.subTest(options=options):
                self.assert_command_refused(
                    options + " python3 scripts/train.py", name)
        for options in ("mpirun -x OMP_NUM_THREADS=2",
                        "mpiexec -genv FOO a -env BAR b"):
            with self.subTest(options=options):
                self.assert_init_ok("--force", command=(
                    options + " python3 scripts/train.py"))

    def test_assignments_only_in_shell_prefix_or_env(self):
        P = C._provenance()
        for prefix in (("srun",), ("mpirun",), ("mpiexec",),
                       ("torchrun", "--no_python"),
                       ("accelerate", "launch", "--no_python")):
            with self.subTest(prefix=prefix):
                # A bare word in program position is a program, not a
                # shell assignment or an excuse to continue the walk.
                with self.assertRaisesRegex(P._Refuse, "looked up on PATH"):
                    P.executed_entrypoint([*prefix, "FOO=1"], self.repo,
                                          shell_assignments=())
        self.assert_init_ok(command=(
            "FOO=1 srun env -- BAR=2 python3 scripts/train.py"))

    def test_quoted_assignment_prefix_is_a_program_word(self):
        word = "A=/fixture/driver.sh"
        argv_json = json.dumps([word, "python3", "scripts/train.py"])
        for prefix in ("'" + word + "'", '"' + word + '"',
                       word.replace("=", r"\="), word.replace("=", '""=')):
            with self.subTest(prefix=prefix):
                command = prefix + " python3 scripts/train.py"
                self.assert_refused(self.promoted_init(
                    "--argv-json", argv_json, command=command),
                    "it executes {}".format(self.repo / word))

    def test_quoted_assignment_value_and_quoted_env_operand_are_allowed(self):
        self.assert_init_ok(command=(
            'A="${PWD}/space here" env \'B=other value\' python3 scripts/train.py'))
        self.assertEqual(self.contract()["provenance_contract"]["argv"],
                         ["A={}/space here".format(self.repo), "env",
                          "B=other value", "python3", "scripts/train.py"])

    def test_shell_shopt_name_is_not_a_script_operand(self):
        for option in ("-O", "+O"):
            with self.subTest(option=option):
                self.assert_init_ok("--force", command=(
                    "bash {} nullglob scripts/train.py".format(option)))

    def test_shell_accepts_only_fixed_named_options(self):
        self.assert_command_refused(
            "zsh -o nullglob scripts/train.py", "shell option")
        for option in ("errexit", "nounset", "pipefail", "xtrace", "noclobber"):
            with self.subTest(option=option):
                self.assert_init_ok("--force", command=(
                    "zsh -o {} +o {} scripts/train.py".format(option, option)))

    def assert_command_refused(self, command, reason, **kwargs):
        contract = self.run_dir / "contract.json"
        try:
            self.assert_refused(self.promoted_init(command=command, **kwargs),
                                reason)
        finally:
            if contract.exists():
                contract.unlink()

    def test_interactive_and_custom_shell_startup_are_refused(self):
        for flags in ("-i", "-xi", "--interactive", "--rcfile empty.conf",
                      "--init-file empty.conf"):
            with self.subTest(flags=flags):
                self.assert_command_refused(
                    "bash {} scripts/train.py".format(flags), "shell option")

    def test_shell_plus_s_does_not_read_stdin(self):
        driver = self.repo / "scripts" / "train.sh"
        driver.write_text("#!/bin/sh\n:\n")
        self.commit("shell driver")
        self.assert_command_refused("bash -s scripts/train.sh", "stdin")
        self.assert_init_ok(script="scripts/train.sh",
                            command="bash +s scripts/train.sh")

    def test_zsh_b_ends_option_parsing(self):
        driver = self.repo / "-e"
        driver.write_text("# inert script operand\n")
        self.commit("option-shaped script")
        self.assert_command_refused("zsh -b -e scripts/train.py", "it executes")
        self.assert_init_ok(script="./-e", command="zsh -b -e scripts/train.py")

    def test_login_and_interactive_shell_modes_are_refused(self):
        for shell in ("bash", "zsh", "sh"):
            for flags in ("-l", "-xl", "--login", "-i", "--interactive",
                          "-o interactive", "-o login", "-o INTER_ACTIVE",
                          "--rcfile empty", "--init-file=empty"):
                with self.subTest(shell=shell, flags=flags):
                    self.assert_command_refused(
                        "{} {} scripts/train.py".format(shell, flags),
                        "shell option")

    def test_added_startup_environment_names_are_refused(self):
        for name in ("PATH", "PYTHONHOME", "PYTHONUSERBASE", "LD_LIBRARY_PATH",
                     "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH"):
            for prefix in ("", "env ", "env -- "):
                with self.subTest(name=name, prefix=prefix):
                    self.assert_command_refused(
                        "{}{}= python3 scripts/train.py".format(prefix, name),
                        name)

    def test_env_refuses_non_identifier_assignment_operands(self):
        name = "scripts/option=value"
        (self.repo / name).write_text("# inert file\n")
        self.commit("equals-shaped operand")
        for prefix in ("env ", "env -- "):
            with self.subTest(prefix=prefix):
                self.assert_refused(self.promoted_init(
                    script=name, command=prefix + name), "shell identifier")
        self.assert_init_ok(command="env FOO=1 python3 scripts/train.py a=b")

    def test_startup_and_import_assignments_are_refused(self):
        for name in ("BASH_ENV", "ENV", "ZDOTDIR", "PYTHONPATH",
                     "PYTHONSTARTUP", "PYTHONSAFEPATH", "LD_PRELOAD"):
            for prefix in ("", "env -- ", "srun env "):
                with self.subTest(name=name, prefix=prefix):
                    self.assert_command_refused(
                        "{}{}= python3 scripts/train.py".format(prefix, name),
                        name)

    def test_python_module_flags_are_refused_but_script_operands_still_work(self):
        for flags in ("-m scripts.train", "-mscripts.train", "-I -m scripts.train",
                      "-P -m scripts.train", "-s -m scripts.train",
                      "-uI -m scripts.train", "-Pm scripts.train",
                      "-m torch.distributed.run --nproc_per_node 2 scripts/train.py"):
            with self.subTest(flags=flags):
                self.assert_command_refused(
                    "python3 " + flags, "must invoke the locked script path")
        self.assert_init_ok(command="python3 -I scripts/train.py -m value")

    def test_launchers_refuse_module_mode(self):
        for launcher in ("torchrun", "accelerate launch"):
            for flag in ("-m", "--module"):
                with self.subTest(launcher=launcher, flag=flag):
                    self.assert_command_refused(
                        "{} {} scripts.train".format(launcher, flag),
                        "must invoke the locked script path")

    def test_explicit_interpreters_require_a_trusted_path(self):
        for program in ("./python3", str(self.scratch / "python3"),
                        str(self.scratch / "env"), str(self.scratch / "bash"),
                        str(self.scratch / "srun")):
            with self.subTest(program=program):
                self.assert_command_refused(
                    "{} scripts/train.py".format(program),
                    "does not invoke the declared --script")
        self.assert_init_ok(command="/usr/bin/python3 scripts/train.py")

    def test_explicit_path_must_stay_trusted_after_symlink_resolution(self):
        P = C._provenance()
        # Simulate a symlink; do not create any path in a system directory.
        program = "/opt/site/bin/python3"
        target = str(self.scratch / "python3")
        canonicalize = os.path.realpath
        with mock.patch.object(os.path, "realpath", side_effect=(
                lambda p, **kw: target if p == program else canonicalize(p, **kw))):
            self.assert_command_refused(
                program + " scripts/train.py", "does not invoke")

    def test_python_warning_policy_cannot_name_a_category(self):
        for option in ("-W default::evil.Warning", "-Wdefault::evil.Warning",
                       "-BW default::evil.Warning", "-W d", "-W ''"):
            with self.subTest(option=option):
                self.assert_command_refused(
                    "python3 {} scripts/train.py".format(option),
                    "python -W requires a built-in warning action")

    def test_bare_python_warning_actions_are_allowed(self):
        for option in ("-W default", "-Werror", "-BWignore", "-W always",
                       "-Wmodule", "-W once"):
            with self.subTest(option=option):
                self.assert_init_ok("--force", command=(
                    "python3 {} scripts/train.py".format(option)))

    def test_home_cannot_redirect_startup(self):
        home = shlex.quote(str(self.tmp / "fakehome"))
        for prefix in ("HOME={}", "env HOME={}", "srun --export=ALL,HOME={}",
                       "mpirun -x HOME={}", "mpirun -genv HOME {}",
                       "mpirun -env HOME {}"):
            with self.subTest(prefix=prefix):
                self.assert_command_refused(prefix.format(home) +
                                            " python3 scripts/train.py", "HOME")

    def test_symlink_entrypoint_operands_are_refused(self):
        alias = self.repo / "alias.py"
        alias.symlink_to(self.train)
        (self.repo / "alias-dir").symlink_to(self.train.parent)
        for command in ("python3 alias.py", "sh alias.py", "./alias.py",
                        "torchrun alias.py", "accelerate launch alias.py",
                        "python3 alias-dir/train.py",
                        "python3 alias-dir/../scripts/train.py"):
            with self.subTest(command=command):
                self.assert_command_refused(command, "symlink")

    def test_command_operand_is_rechecked_at_submit_and_check(self):
        # The declared path stays intact. A separate path component in the
        # command becomes a symlink only after init (and still resolves to the
        # same driver), so checking the declared lock alone cannot catch it.
        component = self.repo / "untracked-dir"
        component.mkdir()
        self.assert_init_ok(command="python3 untracked-dir/../scripts/train.py")
        component.rmdir()
        component.symlink_to(self.train.parent)
        with mock.patch.object(C.shutil, "which", return_value="sbatch"), \
                mock.patch.object(C, "run", return_value=(0, "123", "")) as submit:
            code, _, err = self.cli("submit", str(self.run_dir))
        self.assertEqual(code, VIOLATED, err)
        self.assertIn("symlink", err)
        submit.assert_not_called()
        self.finish()
        self.assert_violated("symlink")

    def test_python_interactive_option_is_refused(self):
        for flag in ("-i", "-Bi"):
            with self.subTest(flag=flag):
                self.assert_command_refused(
                    "python3 {} scripts/train.py".format(flag), "option -i")

    def test_python_help_and_version_modes_are_refused(self):
        for flag in ("-h", "-V", "-BV"):
            with self.subTest(flag=flag):
                self.assert_command_refused(
                    "python3 {} scripts/train.py".format(flag),
                    "option -{}".format(flag[-1]))

    def test_python_implementation_and_bytecode_options_are_refused(self):
        for options, reason in (
                ("-X presite=unused", "option -X"),
                ("-X pycache_prefix=unused", "option -X"),
                ("-BXpycache_prefix=unused", "option -X"),
                ("--check-hash-based-pycs never", "--check-hash-based-pycs"),
                ("--check-hash-based-pycs=never", "--check-hash-based-pycs")):
            with self.subTest(options=options):
                self.assert_command_refused(
                    f"python3 {options} scripts/train.py", reason)

    def test_python_environment_uses_an_allowlist(self):
        for name in ("PYTHONPLATLIBDIR", "PYTHONPYCACHEPREFIX", "PYTHONOPTIMIZE",
                     "PYTHONCOERCECLOCALE", "PYTHON_FUTURE_OPTION"):
            for prefix in (f"{name}=unused", f"env {name}=unused",
                           f"srun --export=ALL,{name}=unused",
                           f"mpirun -x {name}=unused"):
                with self.subTest(prefix=prefix):
                    self.assert_command_refused(prefix + " python3 scripts/train.py",
                                                "changes startup or import behavior")
        self.assert_init_ok(command=(
            "PYTHONUNBUFFERED=1 env PYTHONHASHSEED=0 python3 scripts/train.py"))

    def test_parallel_exports_require_identifiers_and_refuse_bash_functions(self):
        for name, reason in (("BASH_FUNC_python3%%", "must be a shell identifier"),
                             ("bad-name", "must be a shell identifier"),
                             ("9NAME", "must be a shell identifier"),
                             (" FOO", "must be a shell identifier"),
                             ("BASH_FUNC_example", "changes startup or import behavior")):
            for prefix in (f"srun --export=ALL,'{name}=unused'",
                           f"srun --export 'ALL,{name}'",
                           f"mpirun -x '{name}=unused'", f"mpirun -x='{name}'",
                           f"mpirun -genv '{name}' unused", f"mpiexec -env '{name}' unused"):
                with self.subTest(prefix=prefix):
                    self.assert_command_refused(prefix + " python3 scripts/train.py",
                                                reason)
        for option in ("-genv", "-env"):
            with self.subTest(option=option):
                self.assert_command_refused(
                    f"mpirun {option} FOO=BAR unused python3 scripts/train.py",
                    "must be a shell identifier")
        self.assert_command_refused("BASH_FUNC_example=unused python3 scripts/train.py",
                                    "changes startup or import behavior")
        self.assert_command_refused("env BASH_FUNC_example=unused python3 scripts/train.py",
                                    "changes startup or import behavior")

    def test_srun_slurm_and_interpreter_startup_assignments_are_refused(self):
        for assignment, launcher in (
                ("SLURM_WORKING_DIR=/tmp/alt", "srun "),
                ("SLURM_EXPORT_ENV=ALL,PATH=/tmp/alt", "srun "),
                ("SLURM_PROLOG=hook.sh", "srun "),
                ("SLURM_PROLOG_FLAGS=1", "srun "),
                ("SLURM_EPILOG=hook.sh", "srun "),
                ("SLURM_EPILOG_FLAGS=1", "srun "),
                ("SLURM_TASK_PROLOG=hook.sh", "srun "),
                ("SLURM_TASK_EPILOG=hook.sh", "srun "),
                ("SLURM_CONTAINER=bundle", "srun "),
                ("OMPI_MCA_mca_base_env_list=OMP_NUM_THREADS=2", "mpirun "),
                ("PRTE_MCA_example=1", "mpirun "),
                ("PMIX_MCA_example=1", "mpiexec "),
                ("LD_AUDIT=/tmp/audit.so", ""),
                ("PYTHONINSPECT=1", "")):
            for prefix in ("", "env -- "):
                with self.subTest(assignment=assignment, prefix=prefix):
                    self.assert_command_refused(
                        prefix + assignment + " " + launcher +
                        "python3 scripts/train.py", assignment.split("=", 1)[0])

    def test_mpirun_refuses_hydra_startup_assignments(self):
        for name in ("HYDRA_LAUNCHER_EXEC", "HYDRA_BOOTSTRAP_EXEC",
                     "HYDRA_PROXY_EXEC"):
            for prefix in (f"{name}=unused mpirun", f"env {name}=unused mpirun",
                           f"mpirun -genv {name} unused", f"mpirun -env {name} unused"):
                with self.subTest(prefix=prefix):
                    self.assert_command_refused(prefix + " python3 scripts/train.py",
                                                name)

    def test_shell_refuses_debugger(self):
        self.assert_command_refused("bash --debugger scripts/train.py",
                                    "shell option '--debugger'")

    def test_shell_refuses_named_options_for_stdin_or_startup(self):
        (self.repo / "scripts" / "train.sh").write_text("#!/bin/sh\n:\n")
        self.commit("inert shell driver")
        for prefix in ("zsh -o stdin", "zsh +o nostdin", "sh -o stdin",
                       "zsh -o shinstdin", "zsh +o noshinstdin",
                       "zsh +o nointeractive", "zsh +o nologin", "zsh -o rcs",
                       "zsh +o NO_GLOBAL_RCS"):
            with self.subTest(prefix=prefix):
                self.assert_command_refused(prefix + " scripts/train.sh",
                                            "shell option", script="scripts/train.sh")

    def test_mpirun_refuses_all_mca_overrides(self):
        for flag in ("--mca", "-mca", "--gmca", "-gmca"):
            for key in ("mca_base_env_list", "plm_rsh_agent", "orte_launch_agent",
                        "mca_param_files", "mca_base_override_param_file",
                        "mca_base_component_path", "btl"):
                with self.subTest(flag=flag, key=key):
                    self.assert_command_refused(
                        "mpirun {} {} placeholder python3 scripts/train.py".format(
                            flag, key), "promoted commands cannot pass mpirun MCA overrides")

    def test_srun_refuses_container_override(self):
        for sep in (" ", "="):
            with self.subTest(sep=sep):
                self.assert_command_refused(
                    "srun --container{}bundle python3 scripts/train.py".format(
                        sep), "--container changes the execution environment")


class TestCycle2Init(Base):
    def test_regular_package_cannot_be_selected_by_module_name(self):
        pkg = self.repo / "task"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("# inert initializer\n")
        (pkg / "__main__.py").write_text("# inert entrypoint\n")
        (pkg / "train.py").write_text("# inert module\n")
        self.commit("regular package with a module and an entrypoint")
        for module, script in (("task", "task/__main__.py"),
                               ("task.train", "task/train.py")):
            with self.subTest(module=module):
                self.assert_refused(self.promoted_init(
                    script=script, command="python3 -m " + module),
                    "must invoke the locked script path")
        self.assert_init_ok(script="task/train.py",
                            command="python3 task/train.py")

    def test_namespace_entrypoint_cannot_be_selected_by_module_name(self):
        pkg = self.repo / "unittest"
        pkg.mkdir()
        (pkg / "__main__.py").write_text("# inert namespace entrypoint\n")
        self.commit("local namespace entrypoint")
        self.assert_refused(self.promoted_init(
            script="unittest/__main__.py", command="python3 -m unittest"),
            "must invoke the locked script path")

    def test_relative_bounds_file_is_resolved_against_declared_cwd(self):
        (self.repo / "bounds.json").write_text(json.dumps(BOUNDS))
        # Do not let a file in the process cwd shadow the declared bounds.
        (self.tmp / "bounds.json").write_text('{"n_rows":{"min":1}}')
        start = os.getcwd()
        try:
            os.chdir(self.tmp)
            self.assert_init_ok("--expected-bounds", "bounds.json", bounds=None)
        finally:
            os.chdir(start)
        self.assertEqual(self.contract()["provenance_contract"]["expected_bounds"],
                         BOUNDS)
        self.finish(counts={"n_rows": 1, "n_folds": 5})
        self.assert_violated("below min")


class TestRound2TreeIdentity(Base):
    """Imported library code is part of the lock (round 2)."""

    def setUp(self):
        super().setUp()
        self.train.write_text("import sys\nfrom pathlib import Path\n"
                              "sys.path.insert(0, str(Path(__file__).parents[1]))\n"
                              "from lib.util import X\nprint(X)\n")
        self.commit("import the tracked library")

    def submit(self):
        return self.cli("submit", str(self.run_dir))

    def test_library_edit_after_init_fails_submit_and_check(self):
        self.assert_init_ok()
        (self.repo / "lib" / "util.py").write_text("X = 99\n")
        code, _, err = self.submit()
        self.assertEqual(code, VIOLATED, err)
        self.assertIn("differ from the locked commit", err)
        self.finish()
        receipt = self.assert_violated("differ from the locked commit")
        self.assertTrue(any("repo_clean_tracked no longer holds" in r
                            for r in receipt["reasons"]), receipt["reasons"])

    def assert_hidden_library_edit_refused(self, flag, tag):
        self.assert_init_ok()
        self.git("update-index", "--" + flag, "lib/util.py")
        (self.repo / "lib" / "util.py").write_text("X = 99\n")
        self.assertIn(tag + " lib/util.py", self.git("ls-files", "-v").splitlines())
        self.assertEqual(self.git("diff", "HEAD", "--"), "")

        self.finish()
        with self.subTest(stage="check"):
            self.assert_violated(flag)

        (self.run_dir / "job.sbatch").write_text("#!/bin/sh\n")
        with self.subTest(stage="submit"), \
                mock.patch.object(C.shutil, "which", return_value="sbatch"), \
                mock.patch.object(C, "run", return_value=(0, "123", "")) as run:
            code, _, err = self.submit()
            self.assertEqual(code, VIOLATED, err)
            self.assertIn(flag, err)
            run.assert_not_called()

        self.run_dir = self.tmp / "flagged-init"
        with self.subTest(stage="init"):
            self.assert_refused(self.promoted_init(), flag)

    def test_assume_unchanged_library_edit_is_refused(self):
        self.assert_hidden_library_edit_refused("assume-unchanged", "h")

    def test_skip_worktree_library_edit_is_refused(self):
        self.assert_hidden_library_edit_refused("skip-worktree", "S")

    def test_staged_library_edit_after_init_fails(self):
        self.assert_init_ok()
        (self.repo / "lib" / "util.py").write_text("X = 98\n")
        self.git("add", "lib/util.py")
        code, _, err = self.submit()
        self.assertEqual(code, VIOLATED, err)
        self.assertIn("staged files", err)

    def test_head_moved_to_a_new_commit_fails_even_when_clean(self):
        self.assert_init_ok()
        (self.repo / "lib" / "util.py").write_text("X = 97\n")
        self.commit("library change after init")
        self.assertEqual(self.git("status", "--porcelain"), "")
        code, _, err = self.submit()
        self.assertEqual(code, VIOLATED, err)
        self.assertIn("differ from the locked commit", err)
        self.finish()
        self.assert_violated("differ from the locked commit")

    def test_head_moved_to_an_empty_commit_fails(self):
        self.assert_init_ok()
        self.git("commit", "-q", "--allow-empty", "-m", "new identity")
        self.assertEqual(self.git("diff", "HEAD^", "HEAD"), "")
        self.finish()
        self.assert_violated("moved from the locked commit")

    def test_untouched_tree_still_passes(self):
        self.assert_init_ok()
        self.finish()
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])


class TestPromotedSubmit(Base):
    def test_submit_refuses_a_batch_script_running_a_different_program(self):
        self.assert_init_ok()
        script = self.run_dir / "job.sbatch"
        other = self.scratch / "other.py"
        other.write_text("# inert alternative program\n")
        unrelated = "#!/bin/sh\npython3 {}\n".format(shlex.quote(str(other)))
        script.write_text(unrelated)
        with mock.patch.object(C.shutil, "which", return_value="sbatch"), \
                mock.patch.object(C, "run", return_value=(0, "123", "")) as submit:
            code, _, err = self.cli("submit", str(self.run_dir))
        self.assertEqual(code, VIOLATED, err)
        self.assertIn("job.sbatch", err)
        self.assertEqual(script.read_text(), unrelated)
        self.assertFalse((self.run_dir / "attempts.jsonl").exists())
        submit.assert_not_called()

    def test_submit_force_sends_regenerated_batch_to_scheduler(self):
        script = self.run_dir / "job.sbatch"
        driver = self.repo / "scripts" / "train.sh"
        driver.write_text('#!/bin/sh\nprintf "%s\\n" "$PWD" > "$1"\n')
        self.commit("add a shell driver")
        renamed = self.tmp / "operator's repo"
        self.repo.rename(renamed)
        self.repo = renamed
        command = 'sh "$PWD/scripts/train.sh" ' + shlex.quote(str(self.out))
        self.assert_init_ok(script="scripts/train.sh", command=command)
        script.write_text("#!/bin/sh\nexit 0\n")

        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        received = self.tmp / "received.sbatch"
        flags = self.tmp / "scheduler-args"
        sbatch = bin_dir / "sbatch"
        sbatch.write_text(
            "#!/bin/sh\ncat > {}\nprintf '%s\\n' \"$@\" > {}\nprintf '123\\n'\n"
            .format(shlex.quote(str(received)), shlex.quote(str(flags))))
        sbatch.chmod(0o700)
        with mock.patch.dict(os.environ, {"PATH": str(bin_dir) + os.pathsep +
                                          os.environ["PATH"]}):
            code, _, err = self.cli("submit", str(self.run_dir), "--force",
                                    "--sbatch-arg=--time=01:00:00")
        self.assertEqual(code, PASS, err)
        self.assertEqual(received.read_bytes(), script.read_bytes())
        self.assertEqual(flags.read_text().splitlines(),
                         ["--parsable", "--time=01:00:00"])
        local = subprocess.run(["/bin/sh", str(received)], cwd=self.run_dir,
                               capture_output=True, text=True)
        self.assertEqual(local.returncode, 0, local.stderr)
        self.assertEqual(self.out.read_text().strip(), str(self.repo))

    def test_submit_and_check_without_the_init_shell_prefixes(self):
        # The programs may exist only on a compute node; validation classifies
        # their explicit paths without looking them up on this machine.
        venv = "/fixture-envs/venv"
        conda = "/fixture-envs/conda"
        with mock.patch.dict(os.environ, {"VIRTUAL_ENV": venv,
                                          "CONDA_PREFIX": conda}), \
                mock.patch.object(sys, "prefix", "/fixture-envs/unused"):
            self.assert_init_ok(command=(
                f"{conda}/bin/env {venv}/bin/python3 scripts/train.py"))
        pc = self.contract()["provenance_contract"]

        with mock.patch.dict(os.environ):
            os.environ.pop("VIRTUAL_ENV", None)
            os.environ.pop("CONDA_PREFIX", None)
            with mock.patch.object(C.shutil, "which", return_value="sbatch"), \
                    mock.patch.object(C, "run", return_value=(0, "123", "")):
                code, _, err = self.cli("submit", str(self.run_dir))
            self.assertEqual(code, PASS, err)
            self.finish()
            code, receipt = self.check()
            self.assertEqual(code, PASS, receipt["reasons"])
        self.assertEqual(pc["trusted_prefixes"], [conda, venv])

    def test_production_window_hashes_relative_output_from_contract_cwd(self):
        relative = "model.ckpt"
        before, after = b"before the job\n", b"from this job\n"
        (self.repo / relative).write_bytes(before)
        driver = self.repo / "scripts" / "train.sh"
        driver.write_text("#!/bin/sh\nprintf '%s\\n' 'from this job' > model.ckpt\n")
        self.git("add", "--", "scripts/train.sh")
        self.git("commit", "-qm", "add a shell driver")
        code, _, err = self.cli(
            "init", str(self.run_dir), "--cwd", str(self.repo), "--promoted",
            "--phase-id", "demo-phase", "--command", "sh scripts/train.sh",
            "--script", "scripts/train.sh", "--output", relative,
            "--require-production-evidence")
        self.assertEqual(code, PASS, err)
        (self.run_dir / relative).write_bytes(after)  # wrong cwd yields no change
        with mock.patch.object(C.shutil, "which", return_value="sbatch"), \
                mock.patch.object(C, "run", return_value=(0, "123", "")) as sbatch:
            code, _, err = self.cli("submit", str(self.run_dir))
        self.assertEqual(code, PASS, err)
        job = subprocess.run(["/bin/sh"], input=sbatch.call_args.kwargs["input_text"],
                             cwd=self.run_dir, capture_output=True, text=True)
        self.assertEqual(job.returncode, 0, job.stderr)
        raw = json.loads((self.run_dir / C.PRODUCTION_EVIDENCE_FILE).read_text())
        window = raw["window"][relative]
        self.assertEqual(window["before"], sha(before))
        self.assertEqual(window["after"], sha(after))
        self.assertTrue(window["written_in_window"])
        (self.run_dir / "observed_counts.json").write_text(json.dumps(GOOD_COUNTS))
        code, _, err = self.cli("record", str(self.run_dir), "--exit-code", "0")
        self.assertEqual(code, PASS, err)
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])

    def test_generated_batch_mode_respects_umask(self):
        self.assert_init_ok()
        mask = os.umask(0o027)
        try:
            with mock.patch.object(C.shutil, "which", return_value="sbatch"), \
                    mock.patch.object(C, "run", return_value=(0, "123", "")):
                code, _, err = self.cli("submit", str(self.run_dir))
        finally:
            os.umask(mask)
        self.assertEqual(code, PASS, err)
        self.assertEqual((self.run_dir / "job.sbatch").stat().st_mode & 0o777, 0o640)

    def test_submit_refuses_scheduler_arguments_that_replace_the_batch(self):
        self.assert_init_ok()
        for arg in ("other.sbatch", "--wrap=true", "--wra=true", "--export=HOME"):
            with self.subTest(arg=arg), \
                    mock.patch.object(C, "run") as submit:
                code, _, err = self.cli("submit", str(self.run_dir),
                                        "--sbatch-arg=" + arg)
                self.assertEqual(code, VIOLATED, err)
                self.assertIn("unsupported promoted --sbatch-arg", err)
                submit.assert_not_called()


class TestRound2Outputs(Base):
    def test_every_output_is_covered_by_provenance(self):
        results = self.tmp / "out" / "results.ckpt"
        unrelated = self.tmp / "out" / "unrelated.ckpt"
        code, _, err = self.cli(
            "init", str(self.run_dir), "--cwd", str(self.repo),
            "--command", "python3 scripts/train.py",
            "--output", str(results),
            "--provenance-output", "checkpoint={}".format(unrelated),
            "--promoted", "--phase-id", "demo-phase",
            "--script", "scripts/train.py")
        self.assertEqual(code, 0, err)
        outs = self.contract()["provenance_contract"]["outputs"]
        self.assertEqual(outs, [
            {"role": "checkpoint", "path": str(unrelated)},
            {"role": "output", "path": str(results)}])
        unrelated.write_bytes(b"u" * 10)
        (self.run_dir / "observed_counts.json").write_text(
            json.dumps(GOOD_COUNTS))
        self.cli("record", str(self.run_dir), "--exit-code", "0")
        self.assert_violated("{} does not exist".format(results))
        results.write_bytes(b"r" * 10)
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])
        self.assertEqual(
            [(o["role"], o["path"]) for o in receipt["provenance"]["outputs"]],
            [("checkpoint", str(unrelated)), ("output", str(results))])
        self.assertEqual(receipt["provenance"]["outputs"][1]["sha256"],
                         sha(b"r" * 10))

    def test_explicit_role_for_an_output_is_not_duplicated(self):
        self.assert_init_ok()
        self.assertEqual(self.contract()["provenance_contract"]["outputs"],
                         [{"role": "checkpoint", "path": str(self.out)}])


    def test_explicit_role_follows_declared_output_not_a_retargeted_alias(self):
        alias = self.out.with_name("alias.ckpt")
        alias.symlink_to(self.out)
        code, _, err = self.cli(
            "init", str(self.run_dir), "--cwd", str(self.repo),
            "--command", "python3 scripts/train.py", "--output", str(self.out),
            "--provenance-output", "checkpoint={}".format(alias), "--promoted",
            "--phase-id", "demo-phase", "--script", "scripts/train.py")
        self.assertEqual(code, 0, err)
        alias.unlink()
        alias.write_bytes(b"not the declared output")
        self.finish(payload=b"declared output")
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])
        self.assertEqual(receipt["provenance"]["outputs"], [{
            "role": "checkpoint", "path": str(self.out), "size_bytes": 15,
            "sha256": sha(b"declared output")}])


class TestRound2StaleDigest(Base):
    def digested_big_output(self):
        self.assert_init_ok()
        self.finish(payload=b"\2" * BIG)
        code, _, err = self.cli("digest", str(self.run_dir))
        self.assertEqual(code, 0, err)
        return json.loads((self.run_dir / "output_digests.json").read_text())

    def test_digest_fails_without_writing_partial_output_digests(self):
        missing = self.out.with_name("missing.ckpt")
        self.assert_init_ok("--output", str(missing))
        self.out.write_bytes(b"available output")
        code, stdout, stderr = self.cli("digest", str(self.run_dir))
        self.assertNotEqual(code, 0)
        self.assertEqual(stdout, "")
        self.assertIn("cannot digest output {}".format(missing), stderr)
        self.assertFalse((self.run_dir / "output_digests.json").exists())

    def test_digest_records_stat_identity_but_receipt_schema_is_frozen(self):
        doc = self.digested_big_output()
        st = os.stat(str(self.out))
        entry = doc["outputs"][0]
        self.assertEqual((entry["mtime_ns"], entry["ino"], entry["dev"]),
                         (st.st_mtime_ns, st.st_ino, st.st_dev))
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])
        self.assertEqual(list(receipt["provenance"]["outputs"][0]),
                         FROZEN_OUTPUT)

    def test_digest_remains_valid_across_mount_device_numbers(self):
        doc = self.digested_big_output()
        doc["outputs"][0]["dev"] += 1
        (self.run_dir / "output_digests.json").write_text(json.dumps(doc))
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])

    def test_same_length_rewrite_after_digest_is_stale(self):
        self.digested_big_output()
        before = os.stat(str(self.out)).st_mtime_ns
        self.out.write_bytes(b"\3" * BIG)
        os.utime(str(self.out), ns=(before + 10 ** 9, before + 10 ** 9))
        receipt = self.assert_violated("stale compute-node digest")
        self.assertIsNone(receipt["provenance"]["outputs"][0]["sha256"])

    def test_replaced_file_with_restored_mtime_is_stale(self):
        self.digested_big_output()
        st = os.stat(str(self.out))
        tmp = self.out.with_name("swap.tmp")
        tmp.write_bytes(b"\4" * BIG)
        os.replace(str(tmp), str(self.out))
        os.utime(str(self.out), ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertNotEqual(os.stat(str(self.out)).st_ino, st.st_ino)
        self.assert_violated("ino")


class TestRound2Freshness(Base):
    def test_counts_written_half_a_second_before_init_are_stale(self):
        self.assert_init_ok()
        self.finish()
        created = (self.run_dir / "contract.json").stat().st_mtime_ns
        counts = str(self.run_dir / "observed_counts.json")
        old = created - 500000000 + 123
        os.utime(counts, ns=(old, old))
        self.assert_violated("predate this contract")

    def test_counts_written_after_init_are_fresh(self):
        self.assert_init_ok()
        self.finish()
        created = (self.run_dir / "contract.json").stat().st_mtime_ns
        counts = str(self.run_dir / "observed_counts.json")
        os.utime(counts, ns=(created + 1000, created + 1000))
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])


class TestRound3FileIdentity(Base):
    def declare_large_input(self):
        payload = b"a" * BIG
        self.data.write_bytes(payload)
        self.assert_init_ok("--provenance-input", json.dumps({
            "role": "dataset", "path": str(self.data), "size_bytes": BIG,
            "sha256": sha(payload),
        }), inputs=False)
        return self.data.stat()

    def test_unchanged_large_input_is_not_rehashed_and_keeps_receipt_shape(self):
        before = self.declare_large_input()
        locked = self.contract()["provenance_contract"]["inputs"][0]
        self.assertEqual((locked["mtime_ns"], locked["ino"], locked["dev"]),
                         (before.st_mtime_ns, before.st_ino, before.st_dev))
        self.finish()
        P = C._provenance()
        with mock.patch.object(P, "sha256_file", wraps=P.sha256_file) as hashed:
            code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])
        self.assertNotIn(mock.call(str(self.data)), hashed.call_args_list)
        self.assertEqual(list(receipt["provenance"]["inputs"][0]), FROZEN_INPUT)

    def test_large_input_same_size_rewrite_is_refused_at_submit_and_check(self):
        before = self.declare_large_input()
        self.data.write_bytes(b"b" * BIG)
        later = before.st_mtime_ns + 2 * 10 ** 9
        os.utime(self.data, ns=(later, later))
        self.assertEqual(self.data.stat().st_ino, before.st_ino)
        with self.subTest(stage="check"):
            self.finish()
            self.assert_violated("mtime_ns")
        self.assert_violated("content changed", "--hash-large")
        (self.run_dir / "job.sbatch").write_text("#!/bin/sh\n")
        with mock.patch.object(C.shutil, "which", return_value="sbatch"), \
                mock.patch.object(C, "run", return_value=(0, "123", "")) as run:
            code, _, err = self.cli("submit", str(self.run_dir))
        self.assertEqual(code, VIOLATED, err)
        self.assertIn("mtime_ns", err)
        run.assert_not_called()

    def test_large_input_replacement_with_unchanged_mtime_is_refused(self):
        before = self.declare_large_input()
        replacement = self.data.with_name("replacement")
        replacement.write_bytes(b"c" * BIG)
        os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(replacement, self.data)
        self.assertNotEqual(self.data.stat().st_ino, before.st_ino)
        self.assertEqual(self.data.stat().st_mtime_ns, before.st_mtime_ns)
        self.finish()
        self.assert_violated("ino")

    def test_large_output_needs_both_mtime_and_inode_without_local_hashing(self):
        self.assert_init_ok()
        payload = b"a" * BIG
        self.finish(payload=payload)
        st = self.out.stat()
        digest_file = self.run_dir / "output_digests.json"
        full = {"path": str(self.out), "size_bytes": BIG, "sha256": sha(payload),
                "ino": st.st_ino, "mtime_ns": st.st_mtime_ns}
        for key in ("mtime_ns", "ino"):
            with self.subTest(missing=key):
                entry = {k: v for k, v in full.items() if k != key}
                digest_file.write_text(json.dumps([entry]))
                self.assert_violated("missing {}".format(key))
                code, receipt = self.check("--hash-large")
                self.assertEqual(code, PASS, receipt["reasons"])

    def test_large_output_metadata_without_identity_cannot_certify_a_rewrite(self):
        self.assert_init_ok()
        payload = b"a" * BIG
        self.finish(payload=payload)
        (self.run_dir / "output_digests.json").write_text(json.dumps([{
            "path": str(self.out), "size_bytes": BIG, "sha256": sha(payload),
        }]))
        self.out.write_bytes(b"b" * BIG)
        receipt = self.assert_violated("missing mtime_ns")
        self.assertIsNone(receipt["provenance"]["outputs"][0]["sha256"])
        self.assert_violated("does not match its compute-node sha256",
                             "--hash-large")


class TestCycle2StatIdentity(Base):
    PAYLOAD = b"a" * BIG

    def input_args(self, **identity):
        return ("--provenance-input", json.dumps({
            "role": "dataset", "path": str(self.data),
            "size_bytes": len(self.PAYLOAD), "sha256": sha(self.PAYLOAD),
            **identity,
        }))

    def track_large_input(self):
        self.data = self.repo / "input[1].tsv"
        self.data.write_bytes(self.PAYLOAD)
        (self.repo / "input1.tsv").write_text("tracked neighbor\n")
        self.commit("track large input and a neighboring path")

    def test_touched_large_tracked_input_is_not_bulk_read_by_git(self):
        self.assert_large_tracked_input_not_bulk_read(symlink=False)

    def test_symlinked_large_tracked_input_is_not_bulk_read_by_git(self):
        self.assert_large_tracked_input_not_bulk_read(symlink=True)

    def assert_large_tracked_input_not_bulk_read(self, *, symlink):
        self.PAYLOAD = b"a" * (3 << 20)
        self.track_large_input()
        if symlink:
            alias = self.scratch / "input.tsv"
            alias.symlink_to(self.data)
            self.data = alias
        # Git sends a stat-changed file's bytes to its clean filter if read.
        # tee is an identity filter; the marker is outside the temporary repo.
        marker = self.tmp / "git-read-input"
        (self.repo / ".gitattributes").write_text("input?1?.tsv filter=readprobe\n")
        self.commit("instrument Git reads")
        self.git("config", "filter.readprobe.clean", "tee " + shlex.quote(str(marker)))

        def touch():
            st = self.data.stat()
            os.utime(self.data, ns=(st.st_atime_ns, st.st_mtime_ns - 2 * 10 ** 9))

        touch()
        self.assert_init_ok(*self.input_args(), inputs=False)
        self.assertFalse(marker.exists(), "init diff read the large input")
        with mock.patch.object(C.shutil, "which", return_value="sbatch"), \
                mock.patch.object(C, "run", return_value=(0, "123", "")) as submit:
            code, _, err = self.cli("submit", str(self.run_dir))
        self.assertEqual(code, PASS, err)
        submit.assert_called_once()
        self.assertFalse(marker.exists(), "submit diff read the large input")
        self.finish()
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])
        self.assertFalse(marker.exists(), "record or check diff read the large input")

        touch()
        self.assert_violated("mtime_ns")
        self.assertFalse(marker.exists(), "input stat verification read its content")
        code, receipt = self.check("--hash-large")
        self.assertEqual(code, PASS, receipt["reasons"])
        self.assertEqual(marker.read_bytes(), self.PAYLOAD)

    def test_unreachable_input_path_cannot_exclude_a_tracked_file(self):
        self.track_large_input()
        self.data.write_bytes(self.PAYLOAD[:-1] + b"b")
        self.data = self.repo / "missing" / ".." / self.data.name
        self.assert_refused(self.promoted_init(*self.input_args(), inputs=False),
                            "tracked files in")

    def test_small_committed_library_cannot_be_padded_out_of_diff(self):
        library = self.repo / "lib" / "util.py"
        padded = b"X = 2\n" + b"#" * BIG
        library.write_bytes(padded)
        self.assert_refused(self.promoted_init(
            "--provenance-input", json.dumps({"role": "data", "path": str(library),
                                              "size_bytes": len(padded),
                                              "sha256": sha(padded)}), inputs=False),
            "tracked files in")

    def test_large_tracked_output_must_match_committed_size_to_skip_diff(self):
        self.out = self.repo / "model.ckpt"
        self.out.write_bytes(self.PAYLOAD)
        self.commit("track a large output")
        self.out.write_bytes(self.PAYLOAD + b"b")
        self.assert_refused(self.promoted_init(inputs=False), "tracked files in")

    def test_touched_large_tracked_output_is_not_bulk_read(self):
        self.PAYLOAD = b"a" * (3 << 20)
        self.out = self.repo / "model.ckpt"
        self.out.write_bytes(self.PAYLOAD)
        (self.repo / ".gitattributes").write_text("model.ckpt filter=readprobe\n")
        self.commit("track and instrument large output")
        marker = self.tmp / "git-read-output"
        self.git("config", "filter.readprobe.clean", "tee " + shlex.quote(str(marker)))
        st = self.out.stat()
        os.utime(self.out, ns=(st.st_atime_ns, st.st_mtime_ns - 2 * 10 ** 9))
        with mock.patch.object(C, "sha256_file", wraps=C.sha256_file) as hashed:
            self.assert_init_ok(inputs=False)
        self.assertFalse(marker.exists(), "init diff read the large output")
        self.assertNotIn(self.out, [call.args[0] for call in hashed.call_args_list])
        self.assertFalse(self.contract()["repo"]["dirty"])
        with mock.patch.object(C.shutil, "which", return_value="sbatch"), \
                mock.patch.object(C, "run", return_value=(0, "123", "")):
            code, _, err = self.cli("submit", str(self.run_dir))
        self.assertEqual(code, PASS, err)
        self.finish(payload=self.PAYLOAD)
        code, _, err = self.cli("digest", str(self.run_dir))
        self.assertEqual(code, PASS, err)
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])
        self.assertFalse(marker.exists(), "submit, record or check diff read the output")
        code, receipt = self.check("--hash-large")
        self.assertEqual(code, PASS, receipt["reasons"])
        self.assertEqual(marker.read_bytes(), self.PAYLOAD)

    def test_large_input_exclusion_keeps_neighbor_and_staged_edits_in_scope(self):
        self.track_large_input()
        self.assert_init_ok(*self.input_args(), inputs=False)
        self.finish()
        neighbor = self.repo / "input1.tsv"
        neighbor.write_text("modified neighbor\n")
        self.assert_violated("differ from the locked commit")
        self.git("checkout", "--", neighbor.name)
        self.data.write_bytes(self.PAYLOAD[:-1] + b"b")
        self.git("add", "--", self.data.name)
        self.assert_violated("staged files")

    def test_off_node_large_input_without_identity_uses_size_when_staged(self):
        self.data.unlink()
        self.assert_init_ok(*self.input_args(), inputs=False)
        locked = self.contract()["provenance_contract"]["inputs"][0]
        self.assertFalse(locked["locally_verified"])
        self.assertNotIn("mtime_ns", locked)
        self.assertNotIn("ino", locked)
        self.data.write_bytes(self.PAYLOAD)
        self.finish()
        P = C._provenance()
        with mock.patch.object(P, "sha256_file", wraps=P.sha256_file) as hashed:
            code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])
        self.assertNotIn(mock.call(str(self.data)), hashed.call_args_list)
        self.assertEqual(receipt["provenance"]["inputs"][0]["sha256"],
                         sha(self.PAYLOAD))
        self.data.write_bytes(self.PAYLOAD + b"a")
        self.assert_violated("bytes, not the locked")
        self.data.write_bytes(self.PAYLOAD)
        with mock.patch.object(C.shutil, "which", return_value="sbatch"), \
                mock.patch.object(C, "run", return_value=(0, "123", "")) as run:
            code, _, err = self.cli("submit", str(self.run_dir))
        self.assertEqual(code, PASS, err)
        run.assert_called_once()

    def test_hash_large_init_refuses_unreadable_attested_input(self):
        self.data.unlink()
        self.assert_refused(
            self.promoted_init("--hash-large", *self.input_args(), inputs=False),
            "cannot be read with --hash-large")

    def test_hash_large_requires_unstaged_off_node_input(self):
        self.data.unlink()
        self.assert_init_ok(*self.input_args(), inputs=False)
        locked = self.contract()["provenance_contract"]["inputs"][0]
        self.assertIs(locked["locally_verified"], False)
        self.finish()
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])
        self.assert_violated("input {} unreadable".format(self.data),
                             "--hash-large")
        self.data.write_bytes(self.PAYLOAD)
        code, receipt = self.check("--hash-large")
        self.assertEqual(code, PASS, receipt["reasons"])

    def test_compute_node_identity_is_locked_and_compared_when_staged(self):
        self.data.write_bytes(self.PAYLOAD)
        st = self.data.stat()
        staged = self.data.with_name("staged")
        self.data.rename(staged)
        identity = {"mtime_ns": st.st_mtime_ns, "ino": st.st_ino,
                    "dev": st.st_dev + 1}
        self.assert_init_ok(*self.input_args(**identity), inputs=False)
        locked = self.contract()["provenance_contract"]["inputs"][0]
        self.assertFalse(locked["locally_verified"])
        self.assertEqual({key: locked[key] for key in identity}, identity)
        staged.rename(self.data)
        self.finish()
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])
        self.assertEqual(list(receipt["provenance"]["inputs"][0]), FROZEN_INPUT)
        changed = st.st_mtime_ns + 2 * 10 ** 9
        os.utime(self.data, ns=(changed, changed))
        self.assert_violated("mtime_ns")
        staged.write_bytes(self.PAYLOAD)
        os.utime(staged, ns=(st.st_atime_ns, st.st_mtime_ns))
        staged.replace(self.data)
        self.assert_violated("ino")

    def test_partial_compute_identity_is_checked_and_invalid_values_refused(self):
        self.data.unlink()
        for key in ("mtime_ns", "ino", "dev"):
            with self.subTest(key=key):
                self.assert_refused(self.promoted_init(
                    *self.input_args(**{key: True}), inputs=False),
                    key + " is not an integer")
        tick = 1700000000 * 10 ** 9
        self.assert_init_ok(*self.input_args(mtime_ns=tick), inputs=False)
        self.data.write_bytes(self.PAYLOAD)
        os.utime(self.data, ns=(tick, tick))
        self.finish()
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])
        os.utime(self.data, ns=(tick, tick + 10 ** 9))
        self.assert_violated("mtime_ns")

    def test_init_refuses_a_stale_attested_input_identity(self):
        self.data.write_bytes(self.PAYLOAD)
        st = self.data.stat()
        tick = st.st_mtime_ns + 10 ** 9
        self.data.write_bytes(b"b" * BIG)
        os.utime(self.data, ns=(tick, tick))
        self.assert_refused(self.promoted_init(
            *self.input_args(mtime_ns=st.st_mtime_ns, ino=st.st_ino), inputs=False),
            "differs from its compute-node stat identity (mtime_ns")

    def test_stale_digest_without_compute_stat_is_attestation_until_rehashed(self):
        self.data.write_bytes(b"b" * BIG)
        self.assert_init_ok(*self.input_args(), inputs=False)
        self.finish()
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])
        self.assertEqual(receipt["provenance"]["inputs"][0]["sha256"],
                         sha(self.PAYLOAD))
        self.assert_violated("input {} content changed".format(self.data),
                             "--hash-large")

    def test_same_stat_output_rewrite_is_detected_only_when_rehashed(self):
        self.assert_init_ok()
        self.finish(payload=self.PAYLOAD)
        second = 10 ** 9
        tick = (self.out.stat().st_mtime_ns // second + 1) * second
        os.utime(self.out, ns=(tick, tick))
        code, _, err = self.cli("digest", str(self.run_dir))
        self.assertEqual(code, PASS, err)
        self.out.write_bytes(b"b" * BIG)
        os.utime(self.out, ns=(tick, tick))
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])
        self.assertEqual(receipt["provenance"]["outputs"][0]["sha256"],
                         sha(self.PAYLOAD))
        self.assert_violated("does not match its compute-node sha256",
                             "--hash-large")


class TestRound3CountsFilesystemClock(Base):
    def test_counts_stamped_in_same_filesystem_tick_are_fresh(self):
        with mock.patch.object(C.time, "time_ns", return_value=1700000000400000000):
            self.assert_init_ok()
        self.finish()
        # Emulate a filesystem using a truncated/coarse clock, on both
        # files. Write order is init then counts despite equal timestamps.
        tick = 1700000000 * 10 ** 9
        for name in ("contract.json", "observed_counts.json"):
            os.utime(self.run_dir / name, ns=(tick, tick))
        code, receipt = self.check()
        self.assertEqual(code, PASS, receipt["reasons"])


class TestRound2LargeDriver(Base):
    def test_large_committed_driver_needs_hash_large(self):
        big = self.repo / "scripts" / "big.py"
        big.write_bytes(b"print('big')\n" + b"#" * BIG + b"\n")
        self.commit("large driver")
        P = C._provenance()
        hashed = []
        real = P.sha256_file
        with mock.patch.object(P, "sha256_file",
                               lambda p, *a: hashed.append(str(p))
                               or real(p, *a)):
            self.assert_refused(
                self.promoted_init(script="scripts/big.py",
                                   command="python3 scripts/big.py"),
                "--hash-large")
        self.assertNotIn(str(big), hashed)
        self.assert_init_ok("--hash-large", script="scripts/big.py",
                            command="python3 scripts/big.py")
        self.assertEqual(
            self.contract()["provenance_contract"]["entrypoint"]
            ["script_sha256"], sha(big.read_bytes()))

if __name__ == "__main__":
    unittest.main(verbosity=2)
