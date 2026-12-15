"""Offline verdict and report gates through guarded_main and the real CLI."""
import ast
import contextlib
import functools
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scheduler_fixture import isolated_module_state_home as setUpModule  # noqa: E402
from scheduler_fixture import cleanup_module_path as tearDownModule  # noqa: E402
from watchdog_guard import guarded_main  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "brood-project" / "scripts"
CA_FIXTURES = ROOT / "tests" / "fixtures" / "completion_audit"
REGISTRY = ROOT / "skills" / "brood-swarm" / "scripts" / "declaration_registry.py"
sys.path.insert(0, str(SCRIPTS))
import phase_audit_check as PA  # noqa: E402
import report as R  # noqa: E402

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
       "-c", "commit.gpgsign=false"]
BIG = 3 << 20


def git(repo, *args):
    return subprocess.run(GIT + ["-C", str(repo)] + list(args), check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True).stdout.strip()


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def bug(crux="c1"):
    return {"crux_id": crux, "location": "scripts/train.py:3",
            "mechanism": "test split leaks into train",
            "result_impact": "inflates the headline metric",
            "disposition_reason": "three seats agree",
            "origin_finding_ids": ["s1-f1"],
            "votes": {"agree": ["s1", "s2"], "disagree": ["s3"],
                      "uncertain": []}}


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.project = self.tmp / "project"
        self.project.mkdir()
        self.external = self.tmp / "external"
        self.repo = self.project / "code"
        (self.repo / "scripts").mkdir(parents=True)
        self.script = self.repo / "scripts" / "train.py"
        self.script.write_text("print('train')\n")
        subprocess.run(GIT + ["init", "-q", str(self.repo)], check=True)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "init")
        self.commit = git(self.repo, "rev-parse", "HEAD")
        self.spec = self.project / "PLAN.md"
        self.spec.write_text("# Phase 1\nTrain and evaluate.\n")
        self.manifest = self.project / "manifest.json"
        self.manifest.write_text('{"schema_version": 1}\n')
        run = self.project / "runs" / "run-a"
        run.mkdir(parents=True)
        self.receipt = run / "verification.json"
        self.metrics = run / "metrics.tsv"
        self.metrics.write_text("arm\tauc\nbase\t0.7\n")
        self.findings = self.project / "findings.json"
        self.findings.write_text('{"findings": []}\n')
        self.binary = run / "model.ckpt"
        with open(self.binary, "wb") as fh:
            fh.truncate(BIG)
        self.plan([{"id": "u1", "kind": "slurm", "phase": "phase-1"}])

    def plan(self, units, **extra):
        (self.project / "plan.json").write_text(json.dumps(
            dict({"project": "p", "units": units}, **extra)))

    def use_external_repo(self):
        self.repo = self.repo.rename(self.tmp / "code")
        self.script = self.repo / "scripts" / "train.py"
        self.plan([{"id": "u", "kind": "code", "repo": "../code", "phase": "phase-1"}])

    def pin_receipt(self, v, *, driver_index=0, **entrypoint):
        pin, = v["pinned_receipts"]
        driver = v["pinned_scripts"][driver_index]
        ep = {k: driver[k] for k in ("mode", "path", "repo_relpath", "git_commit")}
        ep.update(script_sha256=driver["sha256"])
        ep.update(entrypoint)
        path = Path(pin["path"])
        provenance = {
            "provenance_schema_version": 1, "result_tier": "promoted",
            "phase_id": v["phase_id"], "entrypoint": ep,
            "outputs": [{"path": os.path.relpath(self.project / r["path"], path.parent),
                         "sha256": r["sha256"]} for key in PA.RESULT_ROWS for r in v[key]],
        }
        path.write_text(json.dumps({"state": "SCIENTIFIC_PASS", "provenance": provenance}))
        pin["sha256"] = sha(path)

    def legacy_verdict(self, phase="phase-1"):
        v = self.verdict(phase=phase)
        v["pinned_scripts"][0].update(mode="legacy_pinned", repo_relpath=None, git_commit=None)
        v["legacy_pinned_runs"] = ["run-a"]
        self.pin_receipt(v)
        return v

    def verdict(self, status="pass", phase="phase-1"):
        seats = ["s1", "s2", "s3", "s4"]
        receipt = self.receipt if phase == "phase-1" else self.receipt.with_name(phase + ".json")
        v = {
            "schema_version": 1, "mode": "phase-audit", "phase_id": phase,
            "status": "pass",
            "status_reasons": ["4 seats ratified; no hard fail"],
            "board_id": "0123456789ab",
            "generated_at": "2026-12-01T12:00:00Z",
            "repo_commit": self.commit, "spec_sha256": sha(self.spec),
            "plan_sha256": None,
            "snapshot_manifest_sha256": "c" * 64, "snapshot_verified": True,
            "pinned_specs": [
                {"role": "spec", "path": str(self.spec), "sha256": sha(self.spec)},
                {"role": "phase_manifest", "path": str(self.manifest),
                 "sha256": sha(self.manifest)}],
            "pinned_scripts": [{
                "run_id": "run-a", "mode": "committed",
                "path": str(self.script), "repo_relpath": "scripts/train.py",
                "git_commit": self.commit, "sha256": sha(self.script),
                "digest_source": "reverified"}],
            "pinned_receipts": [{"run_id": "run-a", "path": str(receipt)}],
            "pinned_artifacts": [
                {"role": "metrics", "path": str(self.metrics),
                 "sha256": sha(self.metrics), "source_run_id": "run-a"},
                {"role": "findings", "path": str(self.findings),
                 "sha256": sha(self.findings), "source_run_id": "run-a"}],
            "pinned_binary_artifacts": [{
                "role": "checkpoint", "path": str(self.binary),
                "size_bytes": BIG, "sha256": sha(self.binary),
                "source_run_id": "run-a", "digest_source": "receipt_attested"}],
            "legacy_pinned_runs": [], "provenance_hard_fails": [],
            "missing_provenance": [], "advisory_notes": [],
            "checklist_summary": {item: {"pass": list(seats), "fail": [],
                                         "unverifiable": [], "missing": []}
                                  for item in PA.CHECKLIST},
            "seats": [{"seat": s, "model": "m-" + s, "harness": "lor",
                       "status": "answered", "read_challenge_passed": True,
                       "inspected_files_count": 9, "invalid_scope_paths": [],
                       "checklist_complete": True} for s in seats],
            "confirmed_bugs": [], "disputed_bugs": [], "dismissed_bugs": [],
            "ratification": {"pass_number": 1, "unanimous": True,
                             "votes": {s: "approve" for s in seats}},
            "quorum": {"required_seats": 4, "answered_seats": 4, "met": True},
        }
        if status == "hold_rework":
            v.update(status=status, status_reasons=["confirmed bug c1"],
                     confirmed_bugs=[bug()])
        elif status == "unresolved_dispute":
            v.update(status=status, status_reasons=["disputed bug c1"],
                     disputed_bugs=[bug()])
        elif status == "incomplete":
            v.update(status=status, status_reasons=["missing provenance"],
                     missing_provenance=[{
                         "code": "MISSING_PROMOTED_PROVENANCE",
                         "detail": "run-a has no provenance block",
                         "path": str(receipt)}])
        self.pin_receipt(v)
        return v

    def write(self, name, obj):
        path = self.tmp / name
        path.write_text(obj if isinstance(obj, str) else json.dumps(obj))
        return str(path)

    def main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        argv = [str(self.project), "--state-dir", str(self.external / "state"),
                "--root", str(self.external / "runs")] + [str(a) for a in args]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = guarded_main(functools.partial(R.main, argv))
        return code, out.getvalue(), err.getvalue()

    def gate(self, *args):
        code, out, err = self.main("--json", "--require-phase-audit", *args)
        return code, json.loads(out)["phase_audit"], err

    def phase_row(self, result, phase="phase-1"):
        return next(r for r in result["phases"] if r["phase_id"] == phase)


class TestPhaseAudit(Base):
    def audit(self, verdict=None, name="v.json"):
        return self.write(name, self.verdict() if verdict is None else verdict)

    def waive(self, **changes):
        return self.write("waiver.json", dict({"schema_version": 1, "phase_id": "phase-1",
            "approver": "Owner <exact>", "reason": "Review archive lost & unrecoverable",
            "date": "2026-12-11"}, **changes))

    def assert_status(self, flags, expected, exit_code, **fields):
        code, result, err = self.gate(*flags)
        self.assertEqual(code, exit_code, err)
        row = self.phase_row(result)
        self.assertEqual(row["display_status"], expected, row)
        for k, v in fields.items():
            self.assertEqual(row[k], v)
        return row

    def test_foreign_project_rejected_even_without_plan_pin(self):
        path = self.audit()
        self.project = self.tmp / "other"
        self.project.mkdir()
        (self.project / "PLAN.md").write_text("Different spec\n")
        self.plan([{"id": "u", "kind": "slurm", "phase": "phase-1"}])
        row = self.assert_status(("--phase-audit", path), "STALE", 1,
                                 eligible=False, freshness="STALE")
        self.assertEqual(row["freshness_issues"][0]["code"], "PROJECT_MISMATCH")

    def test_live_plan_and_declared_code_repo_bindings(self):
        plan = self.project / "plan.json"
        self.plan([{"id": "u", "kind": "code", "repo": "code", "phase": "phase-1"}])
        v = self.verdict()
        v["plan_sha256"] = sha(plan)
        copy = self.project / "plan-copy.json"
        copy.write_bytes(plan.read_bytes())
        v["pinned_specs"].append(dict(role="plan", path=str(copy), sha256=sha(copy)))
        self.assert_status(("--phase-audit", self.audit(v)), "PASS", 0)
        v["repo_commit"] = "0" * 40
        for restore in (False, True):
            if restore:
                v["repo_commit"] = self.commit
                plan.write_bytes(plan.read_bytes() + b"\n")
            row = self.assert_status(("--phase-audit", self.audit(v)), "STALE", 1)
            self.assertEqual(row["freshness_issues"][0]["code"], "PROJECT_MISMATCH")

    def test_committed_driver_must_be_in_a_declared_repo(self):
        self.plan([{"id": "u", "kind": "code", "repo": "code", "phase": "phase-1"}])
        v = self.verdict()
        self.assert_verdict(v, "PASS", 0)
        other = self.tmp / "other-code"
        script = other / "scripts" / "train.py"
        script.parent.mkdir(parents=True)
        script.write_text("print('other project')\n")
        git(other, "init", "-q")
        git(other, "add", "-A")
        git(other, "commit", "-qm", "other driver")
        driver, = v["pinned_scripts"]
        driver.update(path=str(script), git_commit=git(other, "rev-parse", "HEAD"),
                      sha256=sha(script))
        self.pin_receipt(v)
        row = self.assert_verdict(v, "STALE", 1)
        self.assertFalse(row["eligible"])
        self.assertEqual(row["freshness_issues"][0]["code"], "PROJECT_MISMATCH")

    def test_committed_blob_path_must_be_relative_to_git_toplevel(self):
        # Both lookups below can find a valid blob at the claimed Git path.
        # Neither claimed path denotes the script named by the receipt.
        top = self.repo / "train.py"
        top.write_bytes(self.script.read_bytes())
        git(self.repo, "add", "train.py")
        git(self.repo, "commit", "-qm", "top-level train")
        self.commit = git(self.repo, "rev-parse", "HEAD")
        nested = self.repo / "nested" / "scripts" / "train.py"
        nested.parent.mkdir(parents=True)
        nested.write_text("print('not the committed script')\n")
        for declared in (False, True):
            if declared:
                self.plan([{"id": "u", "kind": "code", "repo": "code", "phase": "phase-1"}])
            for path, rel in ((self.script, "train.py"), (nested, "scripts/train.py")):
                with self.subTest(declared=declared, path=path):
                    v = self.verdict()
                    v["pinned_scripts"][0].update(path=str(path), repo_relpath=rel,
                                                  sha256=sha(self.repo / rel))
                    self.pin_receipt(v)
                    issue, = self.assert_verdict(v, "STALE", 1)["freshness_issues"]
                    self.assertEqual(issue["code"], "PROJECT_MISMATCH")

    def pin_plan(self, v):
        plan = self.project / "plan.json"
        v["plan_sha256"] = sha(plan)
        v["pinned_specs"].append(dict(role="plan", path=str(plan), sha256=v["plan_sha256"]))
        return plan

    def test_committed_driver_survives_later_worktree_symlink(self):
        self.plan([{"id": "u", "kind": "code", "repo": "code"}],
                  phases=["phase-1", "phase-2"])
        path = self.audit()
        flags = ("--phase", "phase-1", "--phase-audit", path)
        self.assert_status(flags, "PASS", 0, freshness="FRESH")
        target = self.script.with_name("train_v2.py")
        self.script.rename(target)
        target.write_text("print('train v2')\n")
        self.script.symlink_to(target.name)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "phase 2 driver refactor")
        self.assert_status(flags, "PASS", 0, freshness="FRESH")
        # The live leaf is irrelevant even if its new target is outside all roots.
        self.script.unlink()
        target = target.rename(self.tmp / "train_v2.py")
        self.script.symlink_to(target)
        self.assert_status(flags, "PASS", 0, freshness="FRESH")

    def test_committed_driver_survives_later_directory_symlink(self):
        self.plan([{"id": "u", "kind": "code", "repo": "code"}],
                  phases=["phase-1", "phase-2"])
        path = self.audit()
        flags = ("--phase", "phase-1", "--phase-audit", path)
        self.assert_status(flags, "PASS", 0, freshness="FRESH")

        scripts = self.repo / "scripts"
        drivers = scripts.rename(self.repo / "drivers")
        (drivers / "train.py").write_text("print('train v2')\n")
        scripts.symlink_to("drivers", target_is_directory=True)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "phase 2 move scripts to drivers")
        with self.subTest(target="inside the repo"):
            code, result, err = self.gate(*flags)
            row = self.phase_row(result)
            self.assertEqual((row["display_status"], row["freshness"], code),
                             ("PASS", "FRESH", 0), err or row["freshness_issues"])

        scripts.unlink()
        scripts.symlink_to(drivers.rename(self.tmp / "drivers"), target_is_directory=True)
        with self.subTest(target="outside the allowed roots"):
            code, result, err = self.gate(*flags)
            row = self.phase_row(result)
            self.assertEqual((row["display_status"], row["freshness"], code),
                             ("PASS", "FRESH", 0), err or row["freshness_issues"])

    def test_committed_driver_can_live_in_a_project_below_repo_root(self):
        # With no declared code repo, a driver can be inside the project even
        # though its Git worktree root is above the project directory.
        self.script = self.project / "train.py"
        self.script.write_text("print('train')\n")
        git(self.tmp, "init", "-q")
        git(self.tmp, "add", "project/train.py")
        git(self.tmp, "commit", "-qm", "driver in nested project")
        self.commit = git(self.tmp, "rev-parse", "HEAD")
        v = self.verdict()
        driver, = v["pinned_scripts"]
        driver.update(path="./train.py", repo_relpath="project/train.py")
        self.pin_receipt(v, path="../../train.py")
        with tempfile.TemporaryDirectory() as state:
            self.external = Path(state)
            self.assert_status(("--phase-audit", self.audit(v)), "PASS", 0, freshness="FRESH")

    def test_named_waiver_authorizes_live_plan_mismatch(self):
        v = self.verdict()
        plan = self.pin_plan(v)
        waiver = ("--phase", "phase-1", "--phase-audit", self.audit(v), "--phase-audit-waived")
        plan.write_bytes(plan.read_bytes() + b"\n")
        row = self.assert_status(waiver + (self.waive(),), "WAIVED", 0, freshness="STALE")
        self.assertEqual(row["freshness_issues"][0]["code"], "PROJECT_MISMATCH")
        self.assert_status(waiver + (self.waive(phase_id="all"),), "STALE", 1)
        self.assert_status(waiver + (self.waive(scoped_artifact_hashes={
            str(plan): v["plan_sha256"]}),), "WAIVER_STALE", 1)
        self.audit(dict(v, status="bogus"))
        self.assert_status(waiver + (self.waive(),), "INVALID", 1)

    def assert_verdict(self, v, status, code, *flags):
        return self.assert_status(("--phase-audit", self.audit(v), *flags), status, code)

    def test_external_identical_spec_needs_live_plan_pin(self):
        v = self.verdict()
        self.project = self.tmp / "other"
        self.project.mkdir()
        (self.project / "PLAN.md").write_bytes(self.spec.read_bytes())
        self.plan([{"id": "different", "kind": "slurm", "phase": "phase-1"}])
        row = self.assert_verdict(v, "STALE", 1)
        self.assertEqual(row["freshness_issues"][0]["code"], "PROJECT_MISMATCH")
        link = self.project / "linked-spec.md"
        link.symlink_to(self.spec)
        v["pinned_specs"][0]["path"] = str(link)
        self.assert_verdict(v, "STALE", 1)
        self.pin_plan(v)
        self.assert_verdict(v, "PASS", 0, "--root", self.spec.parent)

    def test_relative_spec_binds_without_a_plan_pin(self):
        v = self.verdict()
        v["pinned_specs"][0]["path"] = "PLAN.md"
        self.assert_verdict(v, "PASS", 0)
        for key in PA.PIN_ROWS:
            for row in v[key]:
                row["path"] = os.path.relpath(self.project / row["path"], self.project)
        self.assert_verdict(v, "PASS", 0)

    def test_copied_spec_cannot_bind_foreign_evidence_without_a_plan_pin(self):
        self.project = self.tmp / "other"
        self.project.mkdir()
        copy = self.project / "PLAN.md"
        copy.write_bytes(self.spec.read_bytes())
        self.spec = copy
        self.repo = self.repo.rename(self.project / "code")
        self.script = self.repo / "scripts" / self.script.name
        self.manifest = self.manifest.rename(self.project / self.manifest.name)
        self.findings = self.findings.rename(self.project / self.findings.name)
        self.plan([{"id": "different", "kind": "slurm", "phase": "phase-1"}])
        v = self.verdict()
        for pinned in (False, True):
            if pinned:
                self.pin_plan(v)
            for spec_path in (str(copy), "PLAN.md"):
                v["pinned_specs"][0]["path"] = spec_path
                for relative in (False, True):
                    with self.subTest(pinned=pinned, spec_path=spec_path, relative_evidence=relative):
                        pins = {key: [dict(r, path=os.path.relpath(r["path"], self.project))
                                      for r in v[key]] for key in ("pinned_receipts", *PA.RESULT_ROWS)}
                        candidate = dict(v, **pins) if relative else v
                        issue, = self.assert_verdict(candidate, "STALE", 1)["freshness_issues"]
                        self.assertEqual(issue["code"], "PROJECT_MISMATCH")

        # Move the run under each allowed root and re-attest its paths.
        for root in (self.external / "runs", self.project / "runs"):
            with self.subTest(root=root):
                root.mkdir(parents=True)
                run = self.receipt.parent.rename(root / "run-a")
                self.receipt, self.metrics, self.binary = (
                    run / p.name for p in (self.receipt, self.metrics, self.binary))
                v = self.verdict()
                self.pin_plan(v)
                self.assert_verdict(v, "PASS", 0)

    def test_relative_spec_binds_external_declared_repo_and_run_root(self):
        self.use_external_repo()
        runs = self.external / "runs"
        runs.parent.mkdir()
        (self.project / "runs").rename(runs)
        self.receipt = runs / "run-a" / self.receipt.name
        self.metrics = runs / "run-a" / self.metrics.name
        self.binary = runs / "run-a" / self.binary.name
        self.manifest = self.manifest.rename(runs / "manifest.json")
        v = self.verdict()
        v["pinned_specs"][0]["path"] = "PLAN.md"
        self.findings.unlink()
        v["pinned_artifacts"].pop()
        self.pin_receipt(v)
        alias = self.external / "runs-alias"
        alias.symlink_to(runs, target_is_directory=True)
        for root in (runs, alias):
            with self.subTest(run_root=root):
                self.assert_status(("--phase-audit", self.audit(v), "--root", root),
                                   "PASS", 0, freshness="FRESH")

        # A valid declared commit and a local manifest cannot authorize foreign receipts/results.
        local_manifest = self.project / self.manifest.name
        local_manifest.write_bytes(self.manifest.read_bytes())
        v["pinned_specs"][1]["path"] = str(local_manifest)
        for spec_path in ("PLAN.md", str(self.spec)):
            with self.subTest(spec_path=spec_path):
                v["pinned_specs"][0]["path"] = spec_path
                issue, = self.assert_verdict(v, "STALE", 1, "--root",
                                             self.external / "other-runs")["freshness_issues"]
                self.assertEqual((issue["code"], issue["path"]), ("PROJECT_MISMATCH", str(self.receipt)))

    def test_missing_project_binding_fields_are_invalid_and_never_raise(self):
        for absent in ("plan_sha256", "spec"):
            with self.subTest(absent=absent):
                v = self.verdict()
                if absent == "plan_sha256":
                    del v[absent]
                else:
                    v["pinned_specs"] = [r for r in v["pinned_specs"] if r["role"] != "spec"]
                row = self.assert_verdict(v, "INVALID", 1)
                self.assertTrue(row["errors"])
                # Defense in depth: validation rejects both, but the helper must not throw.
                issue = PA._project_mismatch(v, self.project, {"applicable": False})
                if absent == "spec":
                    self.assertEqual(issue["code"], "PROJECT_MISMATCH")
                else:
                    self.assertIsNone(issue)

    def test_pass_requires_joined_run_ids(self):
        for key, field, run in (
            ("pinned_scripts", "run_id", "run-b"),
            ("pinned_receipts", "run_id", "run-b"),
            *((key, "source_run_id", run) for key in ("pinned_artifacts", "pinned_binary_artifacts")
              for run in (None, "run-b")),
        ):
            with self.subTest(key=key, run=run):
                v = self.verdict()
                v[key].append(dict(v[key][0], **{field: run}))
                self.assert_verdict(v, "INVALID", 1)

    def test_pass_needs_a_driver_besides_a_wrapper(self):
        v = self.verdict()
        driver, = v["pinned_scripts"]
        scratch = self.repo / "scratch.sh"
        scratch.write_text("#!/bin/sh\n")
        wrapper = dict(driver, mode="wrapper", path=str(scratch),
                       sha256=sha(scratch), repo_relpath=None, git_commit=None)
        v["pinned_scripts"] = [driver, wrapper]
        self.assert_verdict(v, "PASS", 0)
        v["pinned_scripts"] = [wrapper]
        self.assert_verdict(v, "INVALID", 1)

    def test_only_script_wrappers_may_omit_path(self):
        for key in ("pinned_specs", "pinned_receipts", "pinned_artifacts", "pinned_binary_artifacts"):
            with self.subTest(key=key):
                v = self.verdict()
                v[key][0].update(mode="wrapper", path=None)
                self.assert_verdict(v, "INVALID", 1)
        v = self.verdict()
        v["pinned_artifacts"][0]["path"] = None
        self.assertEqual(PA.check_freshness(v, str(self.project))["issues"][0]["code"], "UNPINNED")

    def test_pass_requires_all_pin_digests_and_binary_sizes(self):
        waiver = ("--phase-audit-waived", self.waive(phase_id="all"))
        pins = [(key, "sha256") for key in PA.SMALL_ROWS + ("pinned_binary_artifacts",)]
        for key, field in pins + [("pinned_binary_artifacts", "size_bytes")]:
            with self.subTest(key=key, field=field):
                v = self.verdict()
                v[key][-1][field] = None
                self.assert_verdict(v, "INVALID", 1, *waiver)

    def test_pass_needs_executed_driver_receipt_and_result(self):
        for keys in (("pinned_scripts", "pinned_artifacts", "pinned_binary_artifacts"),
                     ("pinned_scripts",), ("pinned_receipts",),
                     ("pinned_artifacts", "pinned_binary_artifacts")):
            with self.subTest(keys=keys):
                v = dict(self.verdict(), **dict.fromkeys(keys, []))
                self.assert_status(("--phase-audit", self.audit(v)), "INVALID", 1)

    def test_pass_cannot_claim_an_unpinned_wrapper(self):
        v = self.verdict()
        self.script.unlink()
        wrapper = dict(v["pinned_scripts"][0], mode="wrapper", repo_relpath=None, git_commit=None)
        for changes in (dict(path=None, sha256=None, digest_source="declared_only"),
                        dict(path=None), dict(sha256=None), dict(sha256="bad"),
                        dict(digest_source="declared_only")):
            v["pinned_scripts"] = [dict(wrapper, **changes)]
            self.assert_status(("--phase-audit", self.audit(v)), "INVALID", 1)
        v["pinned_scripts"] = [dict(wrapper, path=None)]
        fresh = PA.check_freshness(v, str(self.project))
        self.assertEqual(fresh["freshness"], "STALE")
        self.assertEqual(fresh["issues"][0]["code"], "UNPINNED")

    def test_all_four_statuses_and_precedence(self):
        for status in PA.STATUSES:
            with self.subTest(status=status):
                v = self.verdict(status)
                if status != "pass":
                    v["disputed_bugs"] = [bug("dispute")]
                if status == "incomplete":
                    v["confirmed_bugs"] = [bug("confirmed")]
                self.assertEqual(PA.validate_verdict(v), [])
                self.assert_status(("--phase-audit", self.audit(v)), status.upper(),
                                   int(status != "pass"), verdict_status=status,
                                   freshness="FRESH")

    def test_missing_fields_and_inconsistent_pass_are_rejected(self):
        v = self.verdict()
        for k in v:
            with self.subTest(missing=k):
                self.assertTrue(PA.validate_verdict({a: b for a, b in v.items() if a != k}))
        for fields in ({"schema_version": 1.0}, {"schema_version": True},
                       {"phase_id": "a\n"}, {"generated_at": "yesterday"},
                       {"snapshot_verified": False}, {"confirmed_bugs": [bug()]},
                       {"disputed_bugs": [bug()]}, {"repo_commit": "123"},
                       {"provenance_hard_fails": [{"code": "BROKEN_RUN_LINEAGE",
                                                  "detail": "x", "path": None}]}):
            with self.subTest(fields=fields):
                self.assertTrue(PA.validate_verdict(dict(v, **fields)))
        for key, changes in (("quorum", {"answered_seats": 3}),
                             ("ratification", {"unanimous": False}),
                             ("ratification", {"pass_number": None}),
                             ("ratification", {"votes": {}})):
            with self.subTest(key=key, changes=changes):
                self.assertTrue(PA.validate_verdict(dict(v, **{key: dict(v[key], **changes)})))
        for key in ("read_challenge_passed", "checklist_complete"):
            v = self.verdict()
            v["seats"][0][key] = False
            self.assertTrue(PA.validate_verdict(v), key)
        for stance in ("fail", "unverifiable", "missing", None):
            v = self.verdict()
            item = v["checklist_summary"]["driver_wiring"]
            seat = item["pass"].pop()
            if stance:
                item[stance].append(seat)
            self.assert_status(("--phase-audit", self.audit(v)), "INVALID", 1)
        v = self.verdict()
        v["pinned_scripts"][0].update(mode="legacy_pinned", run_id=[])
        self.assert_status(("--phase-audit", self.audit(v)), "INVALID", 1)
        v = self.verdict()
        v["pinned_receipts"][0]["sha256"] += "\n"
        self.assertTrue(PA.validate_verdict(v))

    def test_declared_only_is_incomplete(self):
        v = self.verdict("incomplete")
        v["pinned_binary_artifacts"][0].update(digest_source="declared_only", sha256=None)
        self.pin_receipt(v)
        v["missing_provenance"].append({"code": "DECLARED_ONLY_BINARY", "detail": "no digest",
                                        "path": str(self.binary)})
        self.assertEqual(PA.validate_verdict(v), [])
        self.assertTrue(PA.validate_verdict(dict(v, status="pass", missing_provenance=[])))
        row = self.assert_status(("--phase-audit", self.audit(v)), "INCOMPLETE", 1,
                                 freshness="FRESH")
        self.assertEqual(row["freshness_issues"], [])
        self.assertTrue(row["provenance_gaps"])

    def test_non_applicable_and_informational(self):
        code, out, err = self.main("--json", "--phase-audit", self.audit(self.verdict("hold_rework")))
        self.assertEqual(code, 0, err)
        self.assertFalse(json.loads(out)["phase_audit"]["eligible"])
        self.plan([])
        code, result, err = self.gate()
        self.assertEqual(code, 0, err)
        self.assertEqual(result["summary_status"], "NOT APPLICABLE")

    def test_fresh_after_head_moves_and_commit_must_exist(self):
        v = self.verdict()
        (self.repo / "README.md").write_text("later work\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "later")
        self.assert_status(("--phase-audit", self.audit(v)), "PASS", 0)
        v["pinned_scripts"][0]["git_commit"] = "0" * 40
        self.pin_receipt(v)
        row = self.assert_status(("--phase-audit", self.audit(v)), "STALE", 1)
        self.assertEqual(row["freshness_issues"][0]["code"], "COMMIT_MISSING")

    def test_all_small_pins_detect_live_edits(self):
        for name in ("findings", "receipt", "spec", "metrics", "manifest"):
            with self.subTest(file=name):
                path = self.audit()
                target = getattr(self, name)
                original = target.read_bytes()
                target.write_bytes(original + b"edited\n")
                try:
                    row = self.assert_status(("--phase-audit", path), "STALE", 1,
                                             verdict_status="pass", freshness="STALE")
                finally:
                    target.write_bytes(original)
                issue = row["freshness_issues"][0]
                self.assertEqual((issue["code"], issue["path"]), ("SHA_MISMATCH", str(target)))

    def test_receipt_lineage_rejects_unrelated_repins(self):
        v = self.verdict()
        receipt = json.loads(self.receipt.read_text())
        prov = receipt["provenance"]
        project_output, findings, binary = prov["outputs"]
        other_script = {"script_sha256": "0" * 64}
        cases = {
            "unrelated run": dict(prov, entrypoint=other_script, outputs=[{"sha256": "1" * 64}]),
            "schema version": dict(prov, provenance_schema_version=True),
            "tier": dict(prov, result_tier="exploratory"),
            "phase": dict(prov, phase_id="other-phase"),
            "driver": dict(prov, entrypoint=other_script),
            "small result": dict(prov, outputs=[findings, binary]),
            "binary result": dict(prov, outputs=[project_output, findings]),
            "unattested output path": dict(prov, outputs=[{"sha256": project_output["sha256"]},
                                                          findings, binary]),
            "separate path and digest": dict(prov, outputs=[
                dict(project_output, sha256="0" * 64), dict(project_output, path="elsewhere.tsv"),
                findings, binary]),
            "unrepresentable output path": dict(prov, outputs=[
                dict(project_output, path="\ud800/metrics.tsv"), findings, binary]),
            "malformed outputs": dict(prov, outputs=[{"sha256": []}]),
            "absent provenance": None,
        }
        self.assert_verdict(v, "PASS", 0)
        for label, replacement in cases.items():
            with self.subTest(label=label):
                self.receipt.write_text(json.dumps(dict(receipt, provenance=replacement)))
                v["pinned_receipts"][0]["sha256"] = sha(self.receipt)
                row = self.assert_verdict(v, "STALE", 1)
                self.assertFalse(row["eligible"])
                issue, = row["freshness_issues"]
                self.assertEqual(issue["code"], "RECEIPT_LINEAGE_MISMATCH")
                self.assertEqual(issue["path"], str(self.receipt))

    def test_receipt_binds_result_path_and_digest(self):
        self.metrics = self.project / "results" / "a.tsv"
        self.metrics.parent.mkdir()
        self.metrics.write_text("arm\tauc\nbase\t0.7\n")
        v = self.verdict()
        self.assert_verdict(v, "PASS", 0)
        for key, source, copy in (
            ("pinned_artifacts", self.metrics, self.metrics.with_name("b.tsv")),
            ("pinned_binary_artifacts", self.binary, self.binary.with_name("copy.ckpt")),
        ):
            with self.subTest(key=key):
                copy.write_bytes(source.read_bytes())
                pin = v[key][0]
                pin["path"] = str(copy.relative_to(self.project))
                try:
                    row = self.assert_verdict(v, "STALE", 1)
                    issue, = row["freshness_issues"]
                    self.assertEqual(issue["code"], "RECEIPT_LINEAGE_MISMATCH")
                    self.assertIn(pin["path"], issue["detail"])
                finally:
                    pin["path"] = str(source)

        # A receipt may name the promoted destination itself as an output.
        v["pinned_artifacts"][0]["path"] = str(self.metrics.with_name("b.tsv"))
        self.pin_receipt(v)
        self.assert_verdict(v, "PASS", 0)

    def test_receipt_output_path_resolves_ancestor_aliases(self):
        v = self.verdict()
        (self.project / "linked-run").symlink_to(self.metrics.parent, target_is_directory=True)
        v["pinned_artifacts"][0]["path"] = "linked-run/metrics.tsv"
        v["pinned_binary_artifacts"][0]["path"] = "linked-run/model.ckpt"
        self.assert_verdict(v, "PASS", 0)

    def test_unrepresentable_json_paths_fail_cleanly(self):
        for path in ("\ud800/PLAN.md", "\ud800"):
            with self.subTest(spec_path=repr(path)):
                v = self.verdict()
                v["pinned_specs"][0]["path"] = path
                audit, out = self.audit(v), self.tmp / "report.html"
                row = self.assert_status(("--phase-audit", audit), "INVALID", 1)
                self.assertIn("pinned_specs rows are malformed", row["errors"][0])
                code, _, err = self.main("--require-phase-audit", "--phase-audit", audit,
                                         "--out", out)
                self.assertEqual(code, 1, err)
                self.assertIn("pinned_specs rows are malformed", out.read_text())
            with self.subTest(entrypoint_path=repr(path)):
                v = self.verdict()
                self.pin_receipt(v, path=path)
                issue, = self.assert_verdict(v, "STALE", 1)["freshness_issues"]
                self.assertEqual(issue["code"], "RECEIPT_LINEAGE_MISMATCH")

    def test_receipt_binds_driver_identity_not_only_its_digest(self):
        v = self.verdict()
        scratch = self.tmp / "scratch.py"
        scratch.write_bytes(self.script.read_bytes())
        self.pin_receipt(v, path=os.path.relpath(self.script, self.receipt.parent))
        self.assert_verdict(v, "PASS", 0)
        for changes in (dict(mode="legacy_pinned", path=str(scratch), repo_relpath=None, git_commit=None),
                        dict(mode="legacy_pinned"), dict(path=str(scratch)),
                        dict(repo_relpath="scripts/other.py"), dict(git_commit="0" * 40)):
            with self.subTest(entrypoint=changes):
                self.pin_receipt(v, **changes)
                row = self.assert_verdict(v, "STALE", 1)
                issue, = row["freshness_issues"]
                self.assertEqual(issue["code"], "RECEIPT_LINEAGE_MISMATCH")

    def test_receipt_can_match_any_pinned_driver_for_its_run(self):
        other = self.script.with_name("other.py")
        other.write_text("print('other driver')\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "another driver")
        self.commit = git(self.repo, "rev-parse", "HEAD")
        v = self.verdict()
        driver, = v["pinned_scripts"]
        v["pinned_scripts"].append(dict(driver, path=str(other), repo_relpath="scripts/other.py",
                                        sha256=sha(other)))
        self.pin_receipt(v, driver_index=1)
        with self.subTest("entrypoint is second"):
            self.assert_status(("--phase-audit", self.audit(v)), "PASS", 0, freshness="FRESH")
        v["pinned_scripts"].reverse()
        with self.subTest("entrypoint is first"):
            self.assert_verdict(v, "PASS", 0)

        # Every script must still have a valid pin, and one full driver identity
        # (rather than a digest from one row and path/commit from another) must match.
        v["pinned_scripts"][1]["sha256"] = "0" * 64
        row = self.assert_verdict(v, "STALE", 1)
        self.assertIn("SHA_MISMATCH", {issue["code"] for issue in row["freshness_issues"]})
        v["pinned_scripts"][1]["sha256"] = sha(self.script)
        self.pin_receipt(v, script_sha256=sha(self.script))
        issue, = self.assert_verdict(v, "STALE", 1)["freshness_issues"]
        self.assertEqual(issue["code"], "RECEIPT_LINEAGE_MISMATCH")

    def test_symlinked_workspace_keeps_driver_and_receipt_fresh(self):
        self.use_external_repo()
        real_project = self.project
        aliases = self.tmp / "aliases"
        aliases.mkdir()
        workspace_link = aliases / "workspace"
        project_link = aliases / "project"
        workspace_link.symlink_to(self.tmp, target_is_directory=True)
        project_link.symlink_to(real_project, target_is_directory=True)
        v = self.verdict()
        self.pin_receipt(v, path="../../../code/scripts/train.py")
        for project, driver_path, receipt_path in (
            (real_project, self.script, "runs/run-a/verification.json"),
            (workspace_link / "project", self.script, "runs/run-a/verification.json"),
            (project_link, "../code/scripts/train.py", "runs/run-a/verification.json"),
            (project_link, "../code//scripts/./train.py", "runs/run-a/verification.json"),
            (real_project, project_link / "../code/scripts/train.py",
             project_link / "runs/run-a/verification.json"),
        ):
            with self.subTest(project=project, driver=driver_path, receipt=receipt_path):
                self.project = project
                v["pinned_scripts"][0]["path"] = str(driver_path)
                v["pinned_receipts"][0]["path"] = str(receipt_path)
                self.assert_status(("--phase-audit", self.audit(v)), "PASS", 0, freshness="FRESH")
                self.assertEqual(PA.check_freshness(v, project)["freshness"], "FRESH")

    def test_relative_driver_symlink_parent(self):
        self.use_external_repo()
        anchor = self.tmp / 'anchor'
        anchor.mkdir()
        (self.project / 'link').symlink_to(anchor, target_is_directory=True)
        v = self.verdict()
        v['pinned_scripts'][0]['path'] = 'link/../code/scripts/train.py'
        self.pin_receipt(v, path=str(self.script))
        self.assert_verdict(v, 'PASS', 0)

    def test_missing_and_non_regular_pins(self):
        path = self.audit()
        self.receipt.unlink()
        row = self.assert_status(("--phase-audit", path), "STALE", 1)
        self.assertEqual(row["freshness_issues"][0]["code"], "MISSING")
        self.receipt.mkdir()
        row = self.assert_status(("--phase-audit", path), "STALE", 1)
        self.assertEqual(row["freshness_issues"][0]["code"], "NOT_REGULAR")

    def test_small_pins_remain_bounded_even_with_opt_in(self):
        path = self.audit()
        with mock.patch.object(PA, "SMALL_LIMIT", 8), mock.patch.object(
                PA, "sha256_file", wraps=PA.sha256_file) as hashed:
            row = self.assert_status(("--phase-audit", path, "--verify-large-digests"), "STALE", 1)
        self.assertIn("OVERSIZE", {x["code"] for x in row["freshness_issues"]})
        self.assertNotIn(str(self.findings), [c.args[0] for c in hashed.call_args_list])

    def test_binary_default_size_only_then_explicit_digest(self):
        v = self.verdict()
        binary = v["pinned_binary_artifacts"][0]
        # The producer mirrors promoted binaries in both lists.
        alias = self.tmp / "project-alias"
        alias.symlink_to(self.project, target_is_directory=True)
        mirror = {k: binary[k] for k in ("role", "sha256", "source_run_id")}
        v["pinned_artifacts"].append(dict(mirror, path=str(alias / self.binary.relative_to(self.project))))
        path = self.audit(v)
        large = ("--phase-audit", path, "--verify-large-digests")
        self.assert_status(large, "PASS", 0)
        with self.binary.open("r+b") as f:
            f.write(b"changed")
        with mock.patch.object(PA, "sha256_file", wraps=PA.sha256_file) as hashed:
            self.assert_status(("--phase-audit", path), "PASS", 0)
            self.assertNotIn(str(self.binary), [c.args[0] for c in hashed.call_args_list])
            row = self.assert_status(large, "STALE", 1)
            self.assertIn(str(self.binary), [c.args[0] for c in hashed.call_args_list])
            self.assertEqual(row["freshness_issues"][0]["code"], "SHA_MISMATCH")
        with self.binary.open("ab") as f:
            f.write(b"x")
        row = self.assert_status(("--phase-audit", path), "STALE", 1)
        self.assertEqual(row["freshness_issues"][0]["code"], "SIZE_MISMATCH")
        self.binary.unlink()
        row = self.assert_status(("--phase-audit", path), "STALE", 1)
        self.assertEqual(row["freshness_issues"][0]["code"], "MISSING")

    def test_small_binary_pins_rehash_even_when_also_mirrored(self):
        for size in (1024, PA.SMALL_LIMIT):
            with self.binary.open("wb") as f:
                f.truncate(size)
            v = self.verdict()
            binary = v["pinned_binary_artifacts"][0]
            binary["size_bytes"] = size
            self.pin_receipt(v)
            mirror = {k: binary[k] for k in ("role", "path", "sha256", "source_run_id")}
            for mirrored in (False, True):
                with self.subTest(size=size, mirrored=mirrored):
                    if mirrored:
                        v["pinned_artifacts"].append(mirror)
                    self.assert_verdict(v, "PASS", 0)
                    with self.binary.open("r+b") as f:
                        f.write(b"changed")
                    try:
                        row = self.assert_verdict(v, "STALE", 1)
                        self.assertEqual({(i["code"], i["path"]) for i in row["freshness_issues"]},
                                         {("SHA_MISMATCH", str(self.binary))})
                    finally:
                        with self.binary.open("r+b") as f:
                            f.write(b"\0" * len(b"changed"))

    def test_required_coverage_in_plan_order_and_duplicate_refusal(self):
        self.plan([{"id": "u", "kind": "slurm", "phase": "phase-1", "phase_id": "phase-2"}],
                  phases=["phase-0", {"id": "phase-1"}])
        path = self.audit()
        code, result, _ = self.gate("--phase-audit", path)
        self.assertEqual(code, 1)
        self.assertEqual([(r["phase_id"], r["display_status"]) for r in result["phases"]],
                         [("phase-0", "NOT RUN"), ("phase-1", "PASS"), ("phase-2", "NOT RUN")])
        for v in (self.verdict(), self.verdict("hold_rework")):
            self.assert_status(("--phase-audit", path, "--phase-audit", self.audit(v, "v2.json")),
                               "INVALID", 1)

    def test_no_phase_metadata_requires_evidence_and_evaluates_supplied_phases(self):
        self.plan([{"id": "u", "kind": "slurm"}])
        for flags in ((), ("--phase-audit-waived", self.waive(phase_id="*"))):
            code, result, err = self.gate(*flags)
            self.assertEqual(code, 1, err)
            self.assertEqual(result["summary_status"], "NOT RUN")
        path = self.audit()
        self.assert_status(("--phase-audit", path), "PASS", 0)
        other = self.audit(self.verdict("hold_rework", "beta"), "other.json")
        self.assertEqual(self.gate("--phase-audit", path, "--phase-audit", other)[0], 1)

    def test_metadata_free_plan_cannot_waive_omitted_legacy_verdict_with_wildcard(self):
        self.plan([{"id": "u", "kind": "slurm"}])
        self.audit(self.legacy_verdict())  # The report is not given this verdict.
        for wildcard in ("*", "all"):
            with self.subTest(wildcard=wildcard):
                code, result, err = self.gate("--phase-audit-waived", self.waive(phase_id=wildcard))
                self.assertEqual(code, 1, err)
                self.assertFalse(result["eligible"])
                row, = result["phases"]
                self.assertEqual(row["display_status"], "NOT RUN")
                self.assertIsNone(row["waiver"])
        self.assert_status(("--phase-audit-waived", self.waive()), "WAIVED", 0)

    def test_waiver_scope_keeps_literal_all_and_preserves_an_independent_pass(self):
        self.plan([{"id": "u", "kind": "slurm"}])
        first = self.audit(name="phase1.json")
        held = self.audit(self.verdict("hold_rework", "phase-2"), "phase2.json")
        with self.subTest(scope="wildcard waiver of a failing phase"):
            code, result, err = self.gate("--phase-audit", first, "--phase-audit", held,
                                           "--phase-audit-waived", self.waive(phase_id="all"))
            self.assertEqual(code, 0, err)
            self.assertEqual([(r["phase_id"], r["display_status"]) for r in result["phases"]],
                             [("phase-1", "PASS"), ("phase-2", "WAIVED")])
            self.assertIsNone(self.phase_row(result)["waiver"])
        with self.subTest(scope="matching waiver for literal phase all"):
            legacy = self.audit(self.legacy_verdict("all"), "all.json")
            code, result, err = self.gate("--phase-audit", legacy,
                                           "--phase-audit-waived", self.waive(phase_id="all"))
            self.assertEqual(code, 0, err)
            self.assertEqual(self.phase_row(result, "all")["display_status"], "WAIVED")
            code, result, err = self.gate("--phase-audit", legacy,
                                           "--phase-audit-waived", self.waive(phase_id="*"))
            self.assertEqual(code, 1, err)
            self.assertEqual(self.phase_row(result, "all")["display_status"], "LEGACY_PINNED")

    def test_waiver_covers_failing_verdict_and_html_preserves_its_text(self):
        flags = ("--phase-audit-waived", self.waive())
        self.assert_status(flags, "WAIVED", 0)
        self.assert_status(flags + ("--phase-audit", self.audit(self.verdict("hold_rework"))),
                           "WAIVED", 0, verdict_status="hold_rework")
        out = self.tmp / "report.html"
        code, _, err = self.main("--require-phase-audit", "--out", out, *flags)
        self.assertEqual(code, 0, err)
        section = out.read_text().split("Phase Spec-vs-Results Audits", 1)[1].split("</section>")[0]
        for text in (">WAIVED<", "Owner &lt;exact&gt;", "Review archive lost &amp; unrecoverable",
                     "2026-12-11"):
            self.assertIn(text, section)
        self.assertNotIn(">PASS<", section)

    def test_malformed_invalidates_and_changed_scope_is_stale(self):
        audit_flags = ("--phase-audit", self.audit())
        for changes in ({"approver": ""}, {"reason": None}, {"phase_id": "../a"},
                        {"date": "2026-02-30"}, {"schema_version": 1.0},
                        {"scoped_artifact_hashes": {str(self.findings): "bad"}}):
            with self.subTest(changes=changes):
                self.assertEqual(self.gate(*audit_flags, "--phase-audit-waived", self.waive(**changes))[0], 1)
        flags = ("--phase-audit-waived", self.waive(scoped_artifact_hashes={
            str(self.findings): sha(self.findings), "runs/run-a/metrics.tsv": sha(self.metrics)}))
        self.assert_status(flags, "WAIVED", 0)
        self.metrics.write_text("changed")
        self.assert_status(flags, "WAIVER_STALE", 1)

    def test_large_waiver_pin_requires_explicit_rehash(self):
        flags = ("--phase-audit-waived", self.waive(scoped_artifact_hashes={
            str(self.binary): sha(self.binary)}))
        with mock.patch.object(PA, "sha256_file", wraps=PA.sha256_file) as hashed:
            self.assert_status(flags, "WAIVER_STALE", 1)
            hashed.assert_not_called()
        self.assert_status(flags + ("--verify-large-digests",), "WAIVED", 0)

    def test_legacy_needs_a_named_waiver(self):
        v = self.legacy_verdict()
        flags = ("--phase-audit", self.audit(v))
        self.assert_status(flags, "LEGACY_PINNED", 1)
        self.assert_status(flags + ("--phase-audit-waived", self.waive(phase_id="all")),
                           "LEGACY_PINNED", 1)
        self.assert_status(flags + ("--phase-audit-waived", self.waive()), "WAIVED", 0)

    def test_declared_or_requested_all_is_a_named_waiver(self):
        for phases in (["all", "phase-1"], []):
            with self.subTest(declared=phases):
                self.plan([], phases=phases)
                for scope, expected, exit_code in (("all", "WAIVED", 0), ("*", "NOT RUN", 1)):
                    code, result, err = self.gate("--phase", "all", "--phase-audit-waived",
                                                  self.waive(phase_id=scope))
                    self.assertEqual(code, exit_code, err)
                    row = self.phase_row(result, "all")
                    self.assertEqual(row["display_status"], expected)
                    self.assertIsNone(row["audit_file"])
        self.plan([], phases=["all", "phase-1"])
        v = self.verdict("hold_rework")
        flags = ("--phase", "phase-1", "--phase-audit-waived", self.waive(phase_id="all"))
        self.assert_verdict(v, "HOLD_REWORK", 1, *flags)

    def test_omitting_legacy_verdict_does_not_allow_wildcard(self):
        v = self.legacy_verdict()
        self.audit(v)  # Deliberately omit this verdict from the report.
        for wildcard in ("*", "all"):
            self.assert_status(("--phase-audit-waived", self.waive(phase_id=wildcard)),
                               "NOT RUN", 1)
        self.assert_status(("--phase-audit-waived", self.waive()), "WAIVED", 0)

    def test_unused_stale_wildcard_blocks_gate(self):
        wild = self.tmp / "wild.json"
        wild.write_bytes(Path(self.waive(phase_id="all", scoped_artifact_hashes={
            str(self.spec): "0" * 64})).read_bytes())
        v = self.legacy_verdict()
        code, result, err = self.gate("--phase-audit", self.audit(v),
                                      "--phase-audit-waived", wild,
                                      "--phase-audit-waived", self.waive())
        self.assertEqual(code, 1)
        self.assertFalse(result["eligible"])
        self.assertIn("WAIVER_STALE", err)
        self.assertIn(str(wild), err)

    def test_repeatable_phase_selectors_gate_only_selected_phases(self):
        self.plan([], phases=["phase-1", "phase-2", "phase-3"])
        path = self.audit()
        flags = ("--phase-audit", path)
        self.assert_status(flags, "PASS", 1)
        self.assert_status(flags + ("--phase", "phase-1"), "PASS", 0)
        flags += ("--phase", "phase-1", "--phase", "phase-2")
        code, result, _ = self.gate(*flags, "--phase-audit-waived", self.waive(phase_id="phase-2"))
        self.assertEqual(code, 0)
        self.assertEqual([r["phase_id"] for r in result["phases"]], ["phase-1", "phase-2"])
        code, _, err = self.main("--phase", "typo")
        self.assertEqual(code, 2)
        self.assertIn("unknown", err)

    def test_phase_selection_does_not_hide_invalid_verdict_files(self):
        self.plan([], phases=["phase-1", "phase-2"])
        first = self.audit()
        second = self.verdict("hold_rework", "phase-2")
        held = self.audit(second, "p2.json")
        corrupt = self.audit(dict(second, schema_version=0), "p2-corrupt.json")
        duplicate = self.audit(second, "p2-duplicate.json")
        flags = ("--phase", "phase-1", "--phase-audit", first)
        self.assert_status(flags + ("--phase-audit", held), "PASS", 0)
        for other, expected in (
            ((corrupt,), ("p2-corrupt.json", "schema_version")),
            ((held, duplicate), ("phase phase-2 has 2 verdict files", "p2-duplicate.json")),
            ((held, corrupt), ("phase phase-2 has 2 verdict files", "p2-corrupt.json", "schema_version")),
        ):
            with self.subTest(files=other):
                more = tuple(arg for path in other for arg in ("--phase-audit", path))
                code, result, err = self.gate(*flags, *more)
                self.assertEqual(code, 1, err)
                self.assertFalse(result["eligible"])
                self.assertEqual(result["summary_status"], "BLOCKED (INVALID)")
                self.assertEqual([r["phase_id"] for r in result["phases"]], ["phase-1"])
                self.assertEqual(self.phase_row(result)["display_status"], "PASS")
                for text in expected:
                    self.assertIn(text, "\n".join(result["errors"]))

    def test_two_phases_share_driver_at_distinct_commits(self):
        self.plan([], phases=["phase-1", "phase-2"])
        first = self.audit(name="phase1.json")
        self.script.write_text("print('v2')\n")
        git(self.repo, "commit", "-qam", "phase 2")
        self.commit = git(self.repo, "rev-parse", "HEAD")
        second = self.audit(self.verdict(phase="phase-2"), "phase2.json")
        code, result, err = self.gate("--phase-audit", first, "--phase-audit", second)
        self.assertEqual(code, 0, err)
        self.assertEqual([(r["freshness"], r["display_status"]) for r in result["phases"]],
                         [("FRESH", "PASS"), ("FRESH", "PASS")])

    def test_gate_composition(self):
        self.plan([{"id": "u", "kind": "code", "repo": str(self.repo), "phase": "phase-1"}])
        v = json.loads((CA_FIXTURES / "clean.json").read_text())
        v.update(repo=str(self.repo), commit=self.commit, tree_sha=git(self.repo, "rev-parse", "HEAD^{tree}"))
        completion = ("--require-audit", "--completion-audit", self.write("completion.json", v))
        phase = ("--require-phase-audit", "--phase-audit", self.audit())
        out = self.tmp / "report.html"
        code, _, err = self.main(*completion, *phase, "--out", out)
        self.assertEqual(code, 0, err)
        for title in ("Completion Codebase Audit", "Results Check", "Phase Spec-vs-Results Audits"):
            self.assertIn(title, out.read_text())
        self.findings.write_text("edited")
        for flags, refused, not_refused in ((completion + phase, "phase audit", "completion audit"),
                (phase[1:] + ("--require-audit",), "completion audit", "phase audit"),
                (phase[1:] + ("--require-results-check",), "results check", "phase audit")):
            code, _, err = self.main("--json", *flags)
            self.assertEqual(code, 1, err)
            self.assertIn(refused + " refused", err)
            self.assertNotIn(not_refused + " refused", err)

    def test_out_cannot_clobber_audit_or_waiver_evidence(self):
        audit = self.audit()
        waiver = self.waive(scoped_artifact_hashes={str(self.spec): sha(self.spec)})
        hardlink, symlink = self.tmp / "hardlink", self.tmp / "symlink"
        os.link(self.script, hardlink)
        symlink.symlink_to(self.receipt)
        for flags in ((), ("--require-phase-audit",)):
            for target in (Path(audit), Path(waiver), self.findings, self.spec,
                           self.binary, hardlink, symlink):
                with self.subTest(target=target, flags=flags):
                    before = target.read_bytes()
                    code, _, err = self.main(*flags, "--phase-audit", audit,
                                             "--phase-audit-waived", waiver, "--out", target)
                    self.assertEqual(code, 2, err)
                    self.assertIn("would overwrite", err)
                    self.assertEqual(target.read_bytes(), before)

    def test_invalid_waiver_cannot_clobber_scoped_evidence(self):
        before = self.findings.read_bytes()
        waiver = self.waive(approver="", scoped_artifact_hashes={"findings.json": sha(self.findings)})
        code, _, err = self.main("--phase-audit-waived", waiver, "--out", self.findings)
        self.assertEqual(code, 2, err)
        self.assertIn("would overwrite", err)
        self.assertEqual(self.findings.read_bytes(), before)

    def test_cli_exit_end_to_end(self):
        proc = subprocess.run([sys.executable, str(SCRIPTS / "report.py"), str(self.project),
            "--state-dir", str(self.external / "state"), "--root", str(self.external / "runs"),
            "--json", "--require-phase-audit", "--phase-audit", self.audit(self.verdict("hold_rework"))],
            cwd=self.tmp, env=dict(os.environ, XDG_STATE_HOME=str(self.tmp), HOME=str(self.tmp)),
            capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["phase_audit"]["summary_status"], "BLOCKED (HOLD_REWORK)")


class TestDeclaredExecutionInputs(Base):
    """A driver run from a linked worktree, and a large external reference input."""
    SIZE = 3145728
    LARGE = ("--verify-large-digests",)

    def setUp(self):
        super().setUp()
        self.external = self.tmp  # --root is T/runs, outside the project
        self.R, self.W = self.tmp / "repo", self.tmp / "worktrees" / "exec"
        (self.R / "scripts").mkdir(parents=True)
        (self.R / "scripts" / "run.py").write_text("print('run')\n")
        (self.R / "README.md").write_text("tracked\n")
        git(self.tmp, "init", "-q", "repo")
        git(self.R, "add", "-A")
        git(self.R, "commit", "-qm", "driver")
        self.H = git(self.R, "rev-parse", "HEAD")
        git(self.R, "worktree", "add", "-q", "--detach", str(self.W), self.H)
        (self.R / "README.md").write_text("R's own checkout advances\n")
        git(self.R, "commit", "-qam", "later")
        self.place(self.tmp / "reference" / "example.gmt")

    def place(self, path):
        """Make PATH the large reference input G."""
        self.G = Path(path)
        self.G.parent.mkdir(parents=True, exist_ok=True)
        with open(self.G, "wb") as fh:
            fh.write(b"SET\tgene\n")
            fh.truncate(self.SIZE)

    def build(self, worktree=True, refs=0, runs=1, root=None):
        root = root or (self.W if worktree else self.R)
        driver = str(root / "scripts" / "run.py")
        self.units = [{"id": "lib", "kind": "code", "phase": "phaseX", "repo": str(self.R),
                       "target_branch": "main"}]
        self.prov, v = {}, self.verdict()
        v.update(phase_id="phaseX", repo_commit=self.H, pinned_scripts=[], pinned_receipts=[],
                 pinned_artifacts=[], pinned_binary_artifacts=[])
        gmt = {"role": "gmt", "path": str(self.G), "size_bytes": self.SIZE, "sha256": sha(self.G),
               "source_run_id": None}
        for n in range(1, runs + 1):
            run, rdir = "run%d" % n, self.tmp / "runs" / ("run%d" % n)
            rdir.mkdir(parents=True, exist_ok=True)
            (rdir / "metrics.tsv").write_text("auc\t0.%d\n" % n)
            used = [gmt] if n <= refs else []
            self.units.append({"id": run, "kind": "slurm", "phase": "phaseX", "inputs": (
                [str(root)] if worktree else []) + [e["path"] for e in used] + ["cohort.tsv"]})
            self.prov[run] = {
                "provenance_schema_version": 1, "result_tier": "promoted", "phase_id": "phaseX",
                "entrypoint": dict(mode="committed", path=driver, realpath=driver,
                                   repo_relpath="scripts/run.py", git_commit=self.H,
                                   repo_clean_tracked=True, script_sha256=sha(driver),
                                   wrapper_path=None),
                "inputs": [dict(e) for e in used],
                "outputs": [{"path": "metrics.tsv", "sha256": sha(rdir / "metrics.tsv")}]}
            v["pinned_scripts"].append({"run_id": run, "mode": "committed", "path": driver,
                                        "repo_relpath": "scripts/run.py", "git_commit": self.H,
                                        "sha256": sha(driver), "digest_source": "reverified"})
            v["pinned_receipts"].append({"run_id": run, "path": str(rdir / "verification.json")})
            v["pinned_artifacts"].append({"role": "metrics", "path": str(rdir / "metrics.tsv"),
                                          "sha256": sha(rdir / "metrics.tsv"), "source_run_id": run})
            v["pinned_binary_artifacts"] += [dict(e, digest_source="reverified") for e in used]
        return self.seal(v)

    def seal(self, v):
        """Write plan.json and the receipts, then pin both in the verdict."""
        self.plan(self.units, phases=["phaseX"])
        plan = self.project / "plan.json"
        v["plan_sha256"] = sha(plan)
        v["pinned_specs"] = [r for r in v["pinned_specs"] if r["role"] != "plan"] + [
            {"role": "plan", "path": str(plan), "sha256": sha(plan)}]
        for pin in v["pinned_receipts"]:
            Path(pin["path"]).write_text(json.dumps(
                {"state": "SCIENTIFIC_PASS", "provenance": self.prov[pin["run_id"]]}))
            pin["sha256"] = sha(pin["path"])
        return v

    def check(self, v, status, text=None, *flags):
        code, result, err = self.gate("--phase-audit", self.write("v.json", v), *flags)
        row = self.phase_row(result, "phaseX")
        self.assertEqual((code, row["display_status"]), (int(status not in ("PASS", "WAIVED")), status),
                         (err, row["errors"], row["freshness_issues"]))
        if text:
            self.assertIn(text, json.dumps(row))
        return row

    def test_worktree_driver_reference_input_and_both_pass_end_to_end(self):
        v = self.build()
        self.check(v, "PASS")
        with mock.patch.dict(os.environ, GIT_DIR=str(self.tmp / "missing"), GIT_WORK_TREE="/"):
            # Ambient Git redirection never chooses the repository a worktree check reads.
            self.assertEqual(PA._linked_worktree(str(self.W), self.H, PA._worktree_snapshot(
                [str(self.R / "scripts")])), (str(self.R), None))
        self.check(dict(v, status="hold_rework", status_reasons=["bug"], confirmed_bugs=[bug()]),
                   "STALE", "evidence must be in")  # Only a pass can use the exceptions.
        (self.W / "untracked.log").write_text("untracked files do not dirty W\n")
        self.check(v, "PASS")
        spaced = self.tmp / "worktrees" / "exec two"
        git(self.R, "worktree", "add", "-q", "--detach", str(spaced), self.H)
        self.check(self.build(root=spaced), "PASS")
        self.check(self.build(worktree=False, refs=1), "PASS", None, *self.LARGE)
        v = self.build(refs=8, runs=9)
        self.assertEqual(len(v["pinned_binary_artifacts"]), 8)
        self.assertIn(PA.RECEIPTED, PA.validate_verdict(v))  # standalone eligibility unchanged
        with mock.patch.object(PA, "sha256_file", wraps=PA.sha256_file) as hashed:
            self.check(v, "PASS", None, *self.LARGE)
        self.assertEqual([c.args[0] for c in hashed.call_args_list].count(str(self.G)), 1)
        self.check(v, "STALE", "use --verify-large-digests to rehash")
        code, _, err = self.main("--phase-audit", self.write("v.json", v), "--out", self.G)
        self.assertEqual(code, 2, err)
        self.assertIn("would overwrite", err)
        self.assertEqual(self.cli(v)["summary_status"], "PASS")

    def cli(self, v, code=0, **env):
        """The phase_audit section from report.py in a child process with only ENV's Git config."""
        base = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG")}
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS / "report.py"), str(self.project), "--state-dir",
             str(self.tmp / "state"), "--root", str(self.tmp / "runs"), "--json",
             "--require-phase-audit", "--verify-large-digests", "--phase-audit",
             self.write("v.json", v)], cwd=self.tmp, capture_output=True, text=True,
            env=dict(base, XDG_STATE_HOME=str(self.tmp), HOME=str(self.tmp), **env))
        self.assertEqual(proc.returncode, code, proc.stderr)
        return json.loads(proc.stdout)["phase_audit"]

    def test_project_inside_the_repo(self):
        self.project = self.R / ".swarm" / "phaseX"
        self.project.mkdir(parents=True)
        for name in ("spec", "manifest"):
            old = getattr(self, name)
            setattr(self, name, self.project / old.name)
            getattr(self, name).write_bytes(old.read_bytes())
        self.check(self.build(refs=1), "PASS", None, *self.LARGE)

    def test_worktree_driver_refusals(self):
        ep = lambda: self.prov["run1"]["entrypoint"]  # noqa: E731
        cases = {
            "inputs name no single": [
                lambda v: self.units[1]["inputs"].remove(str(self.W)),
                lambda v: self.units[1]["inputs"].append(str(self.W)),
                lambda v: self.units[1]["inputs"].__setitem__(0, str(self.W) + "/"),
                lambda v: self.units[1]["inputs"].__setitem__(0, str(self.W) + "/../exec")],
            "declares 0 units": [lambda v: self.units[1].update(id="run9")],
            "declares 2 units": [lambda v: self.units.append(dict(self.units[1]))],
            "inputs is not a JSON list": [lambda v: self.units[1].update(inputs=str(self.W))],
            "not declared in phase": [lambda v: self.units[1].update(phase="phaseY"),
                                      lambda v: self.units[1].update(phase_id="phaseY")],
            "entrypoint does not attest": [
                lambda v: ep().update(repo_clean_tracked=False),
                lambda v: ep().update(repo_clean_tracked=1),
                lambda v: ep().update(realpath=str(self.R / "scripts" / "run.py")),
                lambda v: ep().update(wrapper_path="wrap.sh"),
                lambda v: ep().pop("wrapper_path")],
        }
        for text, mutations in cases.items():
            for n, mutate in enumerate(mutations):
                with self.subTest(text=text, case=n):
                    v = self.build()
                    mutate(v)
                    self.check(self.seal(v), "STALE", text)
        v = self.build()
        v["plan_sha256"] = None
        v["pinned_specs"].pop()
        self.check(v, "STALE", "no verified live plan pin")
        v = self.build()
        wrapper = self.W / "wrap.sh"
        wrapper.write_text("#!/bin/sh\n")
        v["pinned_scripts"].append(dict(v["pinned_scripts"][0], mode="wrapper", path=str(wrapper),
                                        sha256=sha(wrapper), repo_relpath=None, git_commit=None))
        self.check(v, "STALE", '"path": "%s"' % wrapper)  # Other W contents stay foreign.
        (self.project / "plan.json").write_text("{}")
        self.check(v, "STALE", "live plan does not match verdict")

    def test_worktree_linkage_refusals(self):
        later = git(self.R, "rev-parse", "HEAD")
        clone, fake, alias = (self.tmp / "worktrees" / n for n in ("clone", "fake", "alias"))
        git(self.tmp, "clone", "-q", "--no-checkout", "repo", str(clone))
        git(clone, "checkout", "-q", "--detach", self.H)
        (fake / "scripts").mkdir(parents=True)
        (fake / "scripts" / "run.py").write_bytes((self.W / "scripts" / "run.py").read_bytes())
        (fake / ".git").write_text("gitdir: %s\n" % (self.R / ".git" / "worktrees" / "exec"))
        alias.symlink_to(self.W, target_is_directory=True)
        unregistered = self.tmp / "worktrees" / "pruned"
        git(self.R, "worktree", "add", "-q", "--detach", str(unregistered), self.H)
        unregistered.rename(self.tmp / "away")
        git(self.R, "worktree", "prune")
        (self.tmp / "away").rename(unregistered)
        for root, text in ((clone, "shares no Git common directory"),
                           (unregistered, "is not a canonical Git worktree root"),
                           (fake, "is not a linked worktree registered"),
                           (alias, "is not a canonical Git worktree root"),
                           (self.W / "scripts", "is not a canonical Git worktree root")):
            with self.subTest(root=root):
                nested = root.name == "scripts"
                v = self.build(root=self.W if nested else root)
                if nested:  # W/scripts declared as the root of W/scripts/run.py
                    self.units[1]["inputs"][0] = str(root)
                    v["pinned_scripts"][0]["repo_relpath"] = "run.py"
                    self.prov["run1"]["entrypoint"]["repo_relpath"] = "run.py"
                    self.seal(v)
                self.check(v, "STALE", text)
        for change, text in (
                (lambda: git(self.W, "checkout", "-q", "--detach", later), "HEAD is not"),
                (lambda: (self.W / "README.md").write_text("edited\n"), "has tracked changes"),
                (lambda: self.W.rename(self.tmp / "moved"), "not a canonical Git worktree root")):
            with self.subTest(text=text):
                v = self.build()
                change()
                try:
                    self.check(v, "STALE", text)
                    waiver = {"schema_version": 1, "phase_id": "phaseX", "approver": "Owner",
                              "reason": "r", "date": "2026-12-15"}
                    named = self.check(v, "WAIVED", None, "--phase-audit-waived",
                                       self.write("w.json", waiver))
                    self.assertEqual(named["freshness_issues"][0]["code"], "PROJECT_MISMATCH")
                    self.check(v, "STALE", None, "--phase-audit-waived",
                               self.write("w.json", dict(waiver, phase_id="all")))
                finally:
                    if not self.W.exists():
                        self.tmp.joinpath("moved").rename(self.W)
                    git(self.W, "checkout", "-q", "-f", "--detach", self.H)

    def test_reference_input_refusals(self):
        gmt = lambda run="run1": self.prov[run]["inputs"]  # noqa: E731
        sibling = self.G.with_name("sibling.gmt")
        sibling.write_bytes(self.G.read_bytes())
        link = self.G.with_name("link.gmt")
        link.symlink_to(self.G)
        pin = {"role": "gmt", "path": str(self.G), "sha256": sha(self.G), "source_run_id": "run1"}
        cases = {
            "do not match its 0 declared": [
                lambda v: v["pinned_binary_artifacts"][0].update(path=str(sibling))],
            "not declared and receipted once by run1": [
                lambda v: self.units[1]["inputs"].remove(str(self.G)),
                lambda v: self.units[1]["inputs"].append(str(self.G)),
                lambda v: gmt().append(dict(gmt()[0])),
                lambda v: gmt()[0].update(source_run_id="run2"),
                lambda v: gmt()[0].pop("source_run_id"),
                lambda v: gmt()[0].update(size_bytes=None)],
            "not declared and receipted once by run2": [lambda v: gmt("run2").append(gmt()[0])],
            "do not match its 1 declared": [
                lambda v: gmt()[0].update(role="reference"),
                lambda v: v["pinned_binary_artifacts"][0].update(role="reference"),
                lambda v: gmt()[0].update(sha256="0" * 64),
                lambda v: gmt()[0].update(size_bytes=self.SIZE - 1),
                lambda v: v["pinned_binary_artifacts"].append(dict(v["pinned_binary_artifacts"][0]))],
            "not declared in phase": [lambda v: self.units[1].update(phase="phaseY")],
            "is an output of run2": [
                lambda v: self.prov["run2"]["outputs"].append({"path": str(self.G),
                                                               "sha256": sha(self.G)})],
            "also pinned as other evidence": [lambda v: v["pinned_artifacts"].append(pin)],
            "exact absolute path": [lambda v: v["pinned_binary_artifacts"][0].update(
                path=os.path.relpath(self.G, self.project))],
            "is an alias": [lambda v: (
                self.units[1]["inputs"].__setitem__(0, str(link)), gmt()[0].update(path=str(link)),
                v["pinned_binary_artifacts"][0].update(path=str(link)))],
            "receipted result artifacts": [lambda v: v.update(pinned_artifacts=[])],
            "conflicting sizes or digests": [lambda v: (
                self.units[2]["inputs"].append(str(self.G)), gmt("run2").append(dict(
                    gmt()[0], sha256="0" * 64)), v["pinned_binary_artifacts"].append(dict(
                        v["pinned_binary_artifacts"][0], sha256="0" * 64)))],
        }
        for text, mutations in cases.items():
            for n, mutate in enumerate(mutations):
                with self.subTest(text=text, case=n):
                    v = self.build(worktree=False, refs=1, runs=2)
                    mutate(v)
                    self.check(self.seal(v), "INVALID", text, *self.LARGE)
        v = self.build(worktree=False, refs=1, runs=2)
        self.check(v, "INVALID", "the run1 receipt is outside the allowed roots", "--root",
                   self.tmp / "other-runs", *self.LARGE)
        with open(self.project / "plan.json", "a") as fh:
            fh.write("\n")  # Still declares G, but is not the plan the verdict pinned.
        self.check(v, "INVALID", "no verified live plan pin", *self.LARGE)
        v["plan_sha256"] = None
        v["pinned_specs"].pop()
        self.check(v, "INVALID", "no verified live plan pin", *self.LARGE)
        v = self.build(worktree=False, refs=1)
        self.units[1]["inputs"].remove(str(self.G))
        self.seal(v)
        self.check(v, "INVALID", "is not a declared reference input", "--phase-audit-waived",
                   self.write("w.json", {"schema_version": 1, "phase_id": "phaseX",
                                         "approver": "Owner", "reason": "r",
                                         "date": "2026-12-15"}), *self.LARGE)

    def test_authorized_reference_input_content_is_rehashed(self):
        v = self.build(worktree=False, refs=1)
        with open(self.G, "r+b") as fh:
            fh.write(b"CHANGED")
        self.check(v, "STALE", "SHA_MISMATCH", *self.LARGE)
        self.check(v, "STALE", "use --verify-large-digests")
        with open(self.G, "ab") as fh:
            fh.write(b"x")
        self.check(v, "STALE", "SIZE_MISMATCH", *self.LARGE)
        self.G.unlink()
        self.G.mkdir()
        self.check(v, "STALE", "NOT_REGULAR", *self.LARGE)

    def test_repeated_authority_needs_distinct_receipt_files(self):
        runs = self.tmp / "runs"

        def reuse(v, spelling):  # run2's pin names run1's receipt file
            first = Path(v["pinned_receipts"][0]["path"])
            other = runs / "run2" / spelling
            if spelling == "hard.json":
                os.link(first, other)
            elif spelling == "alias.json":
                other.symlink_to(first)
            else:
                other = first if spelling == "same" else runs / "run2" / ".." / "run1" / first.name
            v["pinned_receipts"][1].update(path=str(other), sha256=sha(first))

        for spelling in ("same", "dotdot", "alias.json", "hard.json"):
            for results in ("drop", "borrow"):
                for worktree, refs, runs_n, status in ((True, 8, 9, "INVALID"), (False, 8, 9, "INVALID"),
                                                       (True, 0, 2, "STALE")):
                    with self.subTest(spelling=spelling, results=results, refs=refs, wt=worktree):
                        v = self.build(worktree, refs, runs_n)
                        reuse(v, spelling)
                        art = v["pinned_artifacts"]
                        if results == "drop":
                            del art[1]
                        else:
                            art[1] = dict(art[0], source_run_id="run2")
                        try:
                            self.check(v, status, "shares its receipt file", *self.LARGE)
                        finally:
                            for p in runs.glob("run2/*.json"):
                                if p.name != "verification.json":
                                    p.unlink()
        v = self.build(True, 8, 9)
        self.check(dict(v, pinned_artifacts=[]), "INVALID", "receipted result artifacts", *self.LARGE)
        self.check(v, "PASS", None, *self.LARGE)  # 8 distinct consumers, one other receipt

    def test_worktree_must_be_detached_and_relative_pointers_follow_git(self):
        attached = self.tmp / "worktrees" / "attached"
        git(self.R, "worktree", "add", "-q", "-b", "exec-branch", str(attached), self.H)
        self.check(self.build(root=attached), "STALE", "is not detached")
        relative = self.tmp / "worktrees" / "relative"
        try:
            git(self.R, "worktree", "add", "-q", "--relative-paths", "--detach", str(relative), self.H)
        except subprocess.CalledProcessError:
            self.skipTest("this Git cannot write relative worktree pointers")
        self.assertFalse(os.path.isabs((self.R / ".git" / "worktrees" / "relative" / "gitdir")
                                       .read_text().strip()))
        self.check(self.build(root=relative), "PASS")

    def test_reference_input_stays_disjoint_from_other_evidence(self):
        def declare(v, path, run="run1", role="aux"):
            entry = {"role": role, "path": str(path), "size_bytes": Path(path).stat().st_size,
                     "sha256": sha(path), "source_run_id": None}
            self.units[int(run[3:])]["inputs"].append(str(path))
            self.prov[run]["inputs"].append(entry)
            v["pinned_binary_artifacts"].append(dict(entry, digest_source="reverified"))

        def output(v, name, make):
            target = self.tmp / "runs" / "run2" / name
            make(target)
            self.prov["run2"]["outputs"].append({"path": name, "sha256": sha(self.G)})

        untracked = self.W / "scripts" / "helper.py"
        untracked.write_text("print('helper')\n")
        (self.project / "notes.txt").write_text("notes\n")
        other = self.tmp / "worktrees" / "other"  # a worktree of R that no driver uses
        git(self.R, "worktree", "add", "-q", "--detach", str(other), self.H)
        unpinned = self.tmp / "runs" / "run3" / "verification.json"  # a run the verdict omits
        unpinned.parent.mkdir(parents=True)
        unpinned.write_text("{}")
        cases = {
            "inside a registered worktree or Git directory": [
                lambda v: declare(v, self.W / "README.md"), lambda v: declare(v, untracked),
                lambda v: declare(v, other / "README.md")],
            "inside the project roots": [
                lambda v: declare(v, self.R / "README.md", run="run2"),
                lambda v: declare(v, unpinned), lambda v: declare(v, self.project / "notes.txt")],
            "declared as an output": [lambda v: self.units.append(
                {"id": "run3", "kind": "slurm", "phase": "phaseX", "outputs": [str(self.G)]})],
            "is also the pinned path": [
                lambda v: output(v, "alias.out", lambda t: t.symlink_to(self.G)),
                lambda v: output(v, "hard.out", lambda t: os.link(self.G, t)),
                lambda v: (os.link(self.G, self.tmp / "runs" / "run2" / "copy.out"),
                           v["pinned_artifacts"].append(dict(v["pinned_artifacts"][1], path=str(
                               self.tmp / "runs" / "run2" / "copy.out"), sha256=sha(self.G)))),
                lambda v: (os.link(self.G, self.G.with_name("twin.out")),
                           declare(v, self.G.with_name("twin.out"), run="run2", role="twin"))],
        }
        for text, mutations in cases.items():
            for n, mutate in enumerate(mutations):
                with self.subTest(text=text, case=n):
                    v = self.build(True, 1, 2)
                    mutate(v)
                    try:
                        self.check(self.seal(v), "INVALID", text, *self.LARGE)
                    finally:
                        for p in [*(self.tmp / "runs" / "run2").glob("*.out"), *self.G.parent.glob("*.out")]:
                            p.unlink()
        table = self.tmp / "reference" / "table.bin"  # role and name are data, not magic
        table.write_bytes(b"\x00\x01")
        v = self.build(True, 1, 2)
        declare(v, table, run="run2", role="annotation")
        self.check(self.seal(v), "PASS", None, *self.LARGE)

    def test_only_the_exception_scrubs_process_local_git_config(self):
        probe = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "brood.probe",
                 "GIT_CONFIG_VALUE_0": "seen"}
        seen = []
        real = subprocess.run

        def spy(argv, **kw):
            if "--literal-pathspecs" in argv:  # phase_audit_check's own Git reads
                seen.append((argv[argv.index("-C") + 2:], kw["env"].get("GIT_CONFIG_COUNT")))
            return real(argv, **kw)

        with mock.patch.dict(os.environ, probe):
            self.assertEqual(PA._git(str(self.R), "config", "--get", "brood.probe"), b"seen\n")
            self.assertIsNone(PA._git(str(self.R), "config", "--get", "brood.probe", scrub=True))
            with mock.patch.object(PA.subprocess, "run", spy):
                self.check(self.build(worktree=False), "PASS")
                self.assertTrue(seen and all(env == "1" for _, env in seen), seen)
                seen.clear()
                self.check(self.build(), "PASS")
        exception = [(args[0], env) for args, env in seen if args[0] in ("rev-parse", "status", "ls-tree")]
        self.assertEqual({cmd for cmd, _ in exception}, {"rev-parse", "status", "ls-tree"})
        self.assertFalse(any(env for _, env in exception), seen)

    def test_reference_input_outside_every_registered_worktree(self):
        wt = self.tmp / "worktrees"
        sib, locked, gone = wt / "exec2", wt / "locked", wt / "gone"
        for path in (sib, locked, gone):
            git(self.R, "worktree", "add", "-q", "--detach", str(path), self.H)
        git(self.R, "worktree", "lock", "--reason", "kept", str(locked))
        git(self.R, "worktree", "remove", "-f", str(gone))  # Re-registered, then left prunable:
        git(self.R, "worktree", "add", "-q", "--detach", str(gone), self.H)
        shutil.rmtree(gone)
        gone.mkdir()
        separate = self.tmp / "gitdirs" / "repo2"  # a declared repo's Git dir outside its checkout
        separate.parent.mkdir()
        git(self.tmp, "init", "-q", "--separate-git-dir", str(separate), "repo2")
        git(self.tmp / "repo2", "commit", "-q", "--allow-empty", "-m", "empty")
        for nested in (self.W / "vendor" / "sub", sib / "vendor" / "sub", self.tmp / "reference"):
            nested.mkdir(parents=True, exist_ok=True)
            git(nested, "init", "-q")  # Independent repos: only containment decides.
        refused = [self.W / "vendor" / "sub" / "a.gmt", sib / "vendor" / "sub" / "a.gmt",
                   locked / "a.gmt", gone / "a.gmt", separate / "a.gmt", self.W / "a.gmt"]
        allowed = [self.tmp / "reference" / "example.gmt", wt / "execution" / "a.gmt",
                   wt / "exec2x" / "a.gmt", self.tmp / "repository" / "a.gmt"]
        for path in refused + allowed:
            with self.subTest(path=path):
                self.place(path)
                v = self.build(True, 1, 2)
                self.units.append({"id": "lib2", "kind": "code", "phase": "phaseX",
                                   "repo": str(self.tmp / "repo2"), "target_branch": "main"})
                self.check(self.seal(v), "INVALID" if path in refused else "PASS",
                           "registered worktree or Git directory" if path in refused else None,
                           *self.LARGE)
                self.G.unlink()

    def test_worktree_enumeration_is_strict_and_supports_older_git(self):
        spaced = self.tmp / "worktrees" / "exec two"
        git(self.R, "worktree", "add", "-q", "--detach", str(spaced), self.H)
        real, listed = PA._git, []

        def older(repo, *args, scrub=False):  # Git before 2.36 rejects `worktree list -z`
            if args[:2] == ("worktree", "list"):
                listed.append(args)
                if "-z" in args:
                    return None
            return real(repo, *args, scrub=scrub)

        with mock.patch.object(PA, "_git", older):
            self.check(self.build(root=spaced, refs=1), "PASS", None, *self.LARGE)
            self.place(self.W / "vendor" / "a.gmt")
            self.check(self.build(refs=1), "INVALID", "registered worktree", *self.LARGE)
        self.assertIn(("worktree", "list", "--porcelain"), listed)
        head = "HEAD %s" % self.H
        good = [["worktree %s" % self.R, head, "branch refs/heads/main"],
                ["worktree %s" % self.W, head, "detached", "locked a reason"],
                ["worktree %s" % spaced, head, "detached", "prunable gitdir file points nowhere"]]

        def snapshot(records, sep="\n", tail=None):
            text = "".join(sep.join(r) + sep * 2 for r in records) if tail is None else tail
            out = [os.fsencode(text), None] if sep == "\n" else [os.fsencode(text)]
            with mock.patch.object(PA, "_git", lambda repo, *a, scrub=False: (
                    out.pop() if a[:2] == ("worktree", "list") else real(repo, *a, scrub=scrub))):
                return PA._worktree_snapshot([str(self.R)])

        for sep in ("\n", "\0"):
            snap = snapshot(good, sep)
            self.assertEqual(sorted(r for r, _ in snap["linked"].values()), [str(self.W), str(spaced)])
            self.assertTrue({str(self.R), str(self.W), str(spaced), str(self.R / ".git")} <= snap["roots"])
        forged = "%s\n%s\ndetached\n\nworktree %s" % (spaced, head, self.tmp / "elsewhere")
        for records, tail in (
                (good[:2], None), (good + [["worktree %s" % (self.tmp / "x"), head]], None),
                ([good[0], good[1], ["worktree %s" % forged, head, "detached"]], None),
                ([good[0], good[1] + ["frozen"], good[2]], None),
                ([good[0], good[1] + [head], good[2]], None),
                ([["worktree repo"] + good[0][1:], good[1], good[2]], None),
                ([good[0][:1] + ["", head], good[1], good[2]], None),
                (good, "".join("\n".join(r) + "\n\n" for r in good)[:-1]), (good, ""),
                (good, "\n")):
            with self.subTest(records=records, tail=tail):
                self.assertIsNone(snapshot(records, tail=tail))
        with mock.patch.object(PA, "_git", lambda repo, *a, scrub=False: None if a[:2] == (
                "worktree", "list") else real(repo, *a, scrub=scrub)):
            self.assertIsNone(PA._worktree_snapshot([str(self.R)]))
            self.check(self.build(), "STALE", "cannot enumerate the registered worktrees")
            with mock.patch.dict(os.environ, GIT_CONFIG_COUNT="0"):
                self.check(self.build(worktree=False, refs=1), "INVALID",
                           "worktrees of the declared code repos; these checks ignore process-local",
                           *self.LARGE)

    def test_exception_git_reads_ignore_process_local_config_actionably(self):
        probe = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "brood.probe",
                 "GIT_CONFIG_VALUE_0": "seen"}
        self.assertEqual(self.cli(self.build(refs=1), **probe)["summary_status"], "PASS")
        (self.W / "README.md").write_text("edited\n")
        for env, noted in ((probe, True), ({}, False)):
            with self.subTest(noted=noted):
                row = self.phase_row(self.cli(self.build(), 1, **env), "phaseX")
                text = json.dumps(row)
                self.assertIn("has tracked changes", text)
                self.assertEqual("ignore process-local GIT_CONFIG" in text, noted, text)


class TestIndependenceAndDeclarations(unittest.TestCase):
    def test_checker_imports_only_stdlib_and_its_own_skill(self):
        tree = ast.parse((SCRIPTS / "phase_audit_check.py").read_text())
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add(node.module)
            elif isinstance(node, ast.Call):
                self.assertNotIn(getattr(node.func, "id", getattr(node.func, "attr", "")),
                                 ("__import__", "import_module", "spec_from_file_location"))
        self.assertEqual(names, {"datetime", "hashlib", "json", "os", "re", "stat", "subprocess",
                                 "completion_audit"})

    def test_declarations_registered_and_references_check(self):
        for skill in ("brood-orchestrate", "brood-project"):
            directory = ROOT / "skills" / skill
            registry = json.loads((directory / "declarations.json").read_text())
            text = next(d["normative_text"] for d in registry["declarations"]
                        if d["id"] == "phase.spec-audit")
            for phrase in ("--mode phase-audit", "--require-phase-audit", "--promoted --phase-id",
                           "completion.codebase-audit"):
                self.assertIn(phrase, text)
            for action in ("check-body", "check-references"):
                proc = subprocess.run([sys.executable, str(REGISTRY), "--skill-dir", str(directory),
                                       action], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    guarded_main(unittest.main)
