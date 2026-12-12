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


if __name__ == "__main__":
    unittest.main(verbosity=2)
