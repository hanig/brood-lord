"""Offline tests for brood-conclave phase-audit mode: python3 -m unittest tests.test_conclave_phase_audit"""

import contextlib
import copy
import functools
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.watchdog_guard import guarded_main

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "phase_audit"
sys.path.insert(0, str(ROOT / "skills" / "brood-conclave" / "scripts"))

import audit  # noqa: E402
import conclave as C  # noqa: E402
import phase_audit as P  # noqa: E402

SEATS, LARGE = ["s1", "s2", "s3", "s4"], 3 * 1024 * 1024
TRAIN = "".join("from lib.model import fit_%d\n" % i for i in range(12)) + "rows = load_rows()\n"
CAP = {"observed_counts": {"n_rows": 1200}, "expected_bounds": {"n_rows": {"min": 5000}}}
FILES = (("repo/lib/model.py", "def fit_0(rows):\n    return sum(rows)\n"),
         ("repo/scripts/train.py", TRAIN), ("repo/scripts/eval.py", "import lib.model\n"),
         ("phase/brief.md", "Phase demo-phase: model_a on cache_v1."),
         ("phase/PLAN.md", "# demo-phase\n\nTrain model_a on 5000 rows.\n"),
         ("data/rows.tsv", "".join("%d\t1\n" % i for i in range(50))),
         ("runs/run-a/metrics.tsv", "fold\tauc\n0\t0.81\n"), ("runs/run-b/findings.json", '{"auc": 1}\n'))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@x.invalid",
                           "-c", "commit.gpgsign=false"] + list(args),
                          check=True, capture_output=True).stdout


def run(argv):
    out, code = io.StringIO(), None
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        try:
            guarded_main(functools.partial(C.main, argv))
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue()


def write_post(folder, seat, data):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / (seat + ".meta.json")).write_text(json.dumps({"model": "m/" + seat, "harness": "lor"}))
    (folder / (seat + ".json")).write_text(json.dumps(data))
    (folder / (seat + ".md")).write_text(json.dumps(data))


def finding(item="design_and_counts"):
    return {"id": "F1", "checklist_item": item, "title": "silent row cap",
            "location": "executed_scripts/run-a/driver/train.py:13", "mechanism": "rows truncated",
            "result_impact": "AUC from 1,200 rows", "evidence": "n_rows 1200", "confidence": 80}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(os.path.realpath(tmp.name))
        self.repo, self.board, self.phase = root / "repo", root / "board", root / "phase"
        for rel, text in FILES:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(text)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "init")
        self.commit = git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.runs = {r: root / "runs" / r for r in ("run-a", "run-b")}
        self.ckpt = self.runs["run-a"] / "model_a.ckpt"
        with open(str(self.ckpt), "wb") as handle:  # sparse zeros
            handle.truncate(LARGE)
        state = root / "state" / "brood-conclave"
        state.mkdir(parents=True)
        routes = dict(zip(SEATS, (["codex"], ["agy", "opencode"], ["claude", "lor"], ["pi", "opencode"])))
        (state / "roster.json").write_text(json.dumps({"resolved_at": C.utc_now(), "effort": "high",
            "seats": {s: {"model": "m-" + s, "routes": [{"harness": h, "model": "m", "effort": "high",
                      "supported": ["high"]} for h in routes[s]]} for s in SEATS}}))
        patcher = mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(root / "state")})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CONCLAVE_LOR", None)

    def io(self, path, role, **over):
        data = Path(path).read_bytes() if Path(path).stat().st_size < LARGE else b"\0" * LARGE
        return dict({"role": role, "path": str(path), "size_bytes": len(data), "sha256": sha(data)},
                    **over)

    def receipt(self, script, inputs, outputs, over):
        data = json.loads((FIXTURES / "promoted_receipt_v1.json").read_text())
        prov, path = data["provenance"], self.repo / "scripts" / script
        prov.update(inputs=inputs, outputs=outputs)
        prov["entrypoint"].update(path=str(path), realpath=str(path), git_commit=self.commit,
                                  repo_relpath="scripts/" + script, script_sha256=sha(path.read_bytes()))
        for key, value in (over or {}).items():
            ep = key.startswith("ep_")
            (prov["entrypoint"] if ep else prov)[key[3:] if ep else key] = value
        return data

    def scenario(self, a=None, b=None, extra=(), edit=None, only_a=False):
        ra = self.receipt("train.py", [self.io(self.root / "data" / "rows.tsv", "dataset")],
                          [self.io(self.ckpt, "checkpoint"),
                           self.io(self.runs["run-a"] / "metrics.tsv", "metrics")], a)
        rb = self.receipt("eval.py", [self.io(self.ckpt, "checkpoint", source_run_id="run-a")],
                          [self.io(self.runs["run-b"] / "findings.json", "findings")], b)
        if edit:
            edit(ra["provenance"], rb["provenance"])
        for run_id, data in (("run-a", ra), ("run-b", rb)):
            (self.runs[run_id] / "verification.json").write_text(json.dumps(data, indent=2))
        runs = ["run-a"] if only_a else ["run-a", "run-b"]
        (self.phase / "manifest.json").write_text(json.dumps({
            "schema_version": 1, "phase_id": "demo-phase",
            "receipts": [{"run_id": r, "path": str(self.runs[r] / "verification.json")} for r in runs],
            "promoted_artifacts": [{"role": "metrics", "path": str(self.runs["run-a"] / "metrics.tsv"),
                                    "source_run_id": "run-a"}] + ([] if only_a else [
                {"role": "findings", "path": str(self.runs["run-b"] / "findings.json")}]) + list(extra)}))

    def new(self, *extra, board=None):
        return run(["new", str(board or self.board), "--brief", str(self.phase / "brief.md"), "--mode",
                    "phase-audit", "--phase-id", "demo-phase", "--spec", str(self.phase / "PLAN.md"),
                    "--manifest", str(self.phase / "manifest.json"), "--repo", str(self.repo),
                    "--no-lor"] + list(extra))

    def build(self, *extra, **kw):
        self.scenario(**kw)
        code, out = self.new(*extra)
        self.assertIsNone(code, out)
        return out

    def meta(self):
        return json.loads((self.board / "board.json").read_text())

    def prov(self):
        return P.provenance(self.board, self.meta()["audit"])

    def codes(self):
        return {x["code"] for x in self.prov()["hard"] + self.prov()["missing"]}

    def answer(self, **over):
        lines = {c["stratum"]: (self.board / "snapshot" / c["path"]).read_text().split("\n")[c["line"] - 1]
                 for c in self.meta()["audit"]["read_challenges"]}
        return dict({"read_challenge_lines": lines, "inspected_scope": ["."], "findings": [],
                     "checklist": {i: {"status": "pass", "citations": ["spec/PLAN.md:3"]}
                                   for i in P.CHECKLIST}}, **over)

    def honest(self, votes=True, **over):
        for seat in SEATS:
            write_post(self.board / "r0", seat, self.answer(**over))
            if votes:
                write_post(self.board / "votes" / "p1", seat, {"vote": "approve"})

    def crux(self, stances):
        failing = dict(self.answer()["checklist"], design_and_counts={"status": "fail", "citations": ["c"]})
        write_post(self.board / "r0", "s1", self.answer(findings=[finding()], checklist=failing))
        (self.board / "r1-cruxes.json").write_text(json.dumps({"cruxes": [
            {"id": "C1", "statement": "F1 is real", "origin_finding_ids": ["s1:F1"]}]}))
        for seat, stance in zip(SEATS, stances):
            write_post(self.board / "r1", seat, {"positions": [{"crux": "C1", "stance": stance,
                       "confidence": 80, "counter_evidence": "spec/PLAN.md:3"}]})

    def verdict(self):
        path = self.board / "boundary-state.json"
        done = {c["phase"] for c in json.loads(path.read_text())["checks"]} if path.exists() else set()
        for phase in ["round %d post" % k for k in (0, 1) if (self.board / ("r%d" % k)).is_dir()] + (
                ["ratification pass 1 post"] if (self.board / "votes").is_dir() else []):
            if phase not in done:
                P.verify_boundaries(self.board, self.meta(), phase)
        verdict = P.compute_verdict(self.board)
        self.assertEqual(P.validate_verdict(verdict), [], verdict["status_reasons"])
        return verdict


class Board(Base):
    def test_refusals_leave_no_board(self):
        self.scenario()
        base = ["new", str(self.board), "--brief", str(self.phase / "brief.md"), "--no-lor"]
        self.assertEqual(run(base + ["--mode", "phase-audit", "--repo", str(self.repo)])[0], 2)
        self.assertEqual(run(base + ["--phase-id", "demo-phase"])[0], 2)
        self.assertEqual(self.new(board=self.repo / "board")[0], 2)
        self.assertEqual(self.new("--phase-id", "bad id")[0], 2)
        good = json.loads((self.phase / "manifest.json").read_text())
        os.symlink("verification.json", str(self.runs["run-a"] / "link.json"))
        linked = copy.deepcopy(good)
        linked["receipts"][0]["path"] = str(self.runs["run-a"] / "link.json")
        for bad in (dict(good, promoted_artifacts=good["promoted_artifacts"] * 2), linked,
                    dict(good, extra=1), dict(good, phase_id="other"),
                    dict(good, receipts=good["receipts"][:1] * 2)):
            (self.phase / "manifest.json").write_text(json.dumps(bad))
            self.assertEqual(self.new()[0], 2, bad)
        self.assertFalse((self.board / "board.json").exists() or (self.board / "snapshot").exists())

    def test_strata_and_large_binary_never_copied_or_hashed(self):
        with mock.patch.object(P, "hash_large", side_effect=AssertionError("hashed")):
            self.assertNotIn("DETERMINISTIC", self.build())
        snap = self.board / "snapshot"
        self.assertEqual((snap / "executed_scripts/run-a/driver/train.py").read_text(), TRAIN)
        for rel in ("spec/PLAN.md", "spec/phase-manifest.json", "receipts/run-b/verification.json",
                    "artifacts/runs/run-b/01-findings.json", "repo/lib/model.py",
                    "provenance_index.json"):
            self.assertTrue((snap / rel).is_file(), rel)
        self.assertLess(max(p.stat().st_size for p in snap.rglob("*")), 1 << 20)
        index = json.loads((snap / "provenance_index.json").read_text())
        self.assertEqual({(b["role"], b["digest_source"], b["size_bytes"]) for b in
                          index["binary_artifacts"]}, {("checkpoint", "receipt_attested", LARGE)})
        self.assertEqual([c["stratum"] for c in self.meta()["audit"]["read_challenges"]], list(P.STRATA))
        roster = json.loads((self.board / "roster.json").read_text())["seats"]
        self.assertNotIn("agy", [r["harness"] for r in roster["s2"]["routes"]])
        self.honest()
        verdict, golden = self.verdict(), json.loads((FIXTURES / "verdict_pass.json").read_text())
        self.assertEqual(verdict["status"], "pass")
        self.assertEqual(list(golden), list(verdict))
        for key in ("pinned_scripts", "pinned_binary_artifacts", "seats"):
            self.assertEqual(list(golden[key][0]), list(verdict[key][0]), key)

    def test_verify_large_digests_upgrades_and_catches_byte_mismatch(self):
        self.build("--verify-large-digests")
        self.assertEqual([b["digest_source"] for b in self.prov()["binaries"]], ["reverified"] * 2)
        with open(str(self.ckpt), "r+b") as handle:  # same size, one byte differs
            handle.seek(LARGE // 2)
            handle.write(b"\1")
        for flags, codes in (((), set()), (("--verify-large-digests",), {"BINARY_INTEGRITY_MISMATCH"})):
            self.board = self.root / ("b%d" % len(flags))
            self.assertIsNone(self.new(*flags)[0])
            self.assertEqual(self.codes(), codes, flags)

    def test_read_challenge_spans_strata_and_never_leaks(self):
        self.build()
        self.assertIsNone(run(["round", str(self.board), "0", "--dry-run"])[0])
        packet = (self.board / "r0" / "packets" / "s1.md").read_text()
        lines = self.answer()["read_challenge_lines"]
        for c in self.meta()["audit"]["read_challenges"]:
            self.assertEqual(set(c), {"stratum", "path", "line", "expected_sha256"})
            self.assertIn("file `%s`, line %d" % (c["path"], c["line"]), packet)
            self.assertNotIn(lines[c["stratum"]].strip(), packet)
            self.assertNotEqual(c["path"], "spec/phase-manifest.json")
        self.assertNotIn("$", packet.split("## Brief")[0])
        self.honest(votes=False, read_challenge_lines=dict(lines, receipts="wrong"))
        self.assertFalse(any(r["read_challenge_passed"] for r in P.round0_report(self.board, self.meta())))


class Provenance(Base):
    CASES = {
        "ghost_scratch_driver": ("SCRIPT_GIT_BLOB_MISMATCH", "ghost"),
        "executed_sha_mismatch": ("EXECUTED_SCRIPT_SHA_MISMATCH", "edited"),
        "unbacked": ("UNBACKED_PROMOTED_ARTIFACT", "unbacked"),
        "silent_1200_cap": ("COUNT_BOUND_VIOLATION", {"b": CAP}),
        "no_counts": ("COUNT_BOUND_VIOLATION", {"b": {"observed_counts": {}}}),
        "lineage": ("BROKEN_RUN_LINEAGE", {"edit": lambda a, b: b["inputs"][0].update(sha256="ab" * 32)}),
        "binary_size": ("BINARY_INTEGRITY_MISMATCH", "grow"),
        "not_promoted": ("MISSING_PROMOTED_PROVENANCE", {"a": {"result_tier": "exploratory"}}),
        "bad_version": ("MISSING_PROMOTED_PROVENANCE", {"a": {"provenance_schema_version": True}}),
        "declared_only": ("DECLARED_ONLY_BINARY", {"edit": lambda a, b: b["inputs"][0].update(sha256=None)}),
        "phase": ("PHASE_ID_MISMATCH", {"b": {"phase_id": "other-phase"}}),
        "legacy": ("INVALID_LEGACY_PIN", {"b": {"ep_mode": "legacy_pinned"}}),
        "dirty": ("DIRTY_REPO_PROVENANCE", {"a": {"ep_repo_clean_tracked": False}}),
        "large_promoted_without_receipt": ("DECLARED_ONLY_BINARY", "cache"),
    }

    def arrange(self, how):
        kw = how if isinstance(how, dict) else {}
        if how in ("ghost", "edited"):  # a driver copy outside the repo is what ran
            ghost = self.root / "scratch" / "train.py"
            ghost.parent.mkdir()
            ghost.write_text(TRAIN.replace("load_rows()", "load_rows()[:1200]"))
            kw = {"a": {"ep_path": str(ghost)}}
            kw["a"].update({"ep_script_sha256": sha(ghost.read_bytes())} if how == "ghost" else {})
        if how == "cache":
            with open(str(self.root / "cache.bin"), "wb") as handle:
                handle.truncate(LARGE)
            kw = {"extra": [{"role": "cache", "path": str(self.root / "cache.bin")}]}
        if how == "unbacked":
            (self.root / "summary.json").write_text('{"auc": 0.93}\n')
            kw = {"extra": [{"role": "summary", "path": str(self.root / "summary.json")}]}
        self.scenario(**kw)
        if how == "grow":
            with open(str(self.ckpt), "ab") as handle:
                handle.write(b"\0")
        self.assertIsNone(self.new()[0])

    def test_each_incident_is_caught_deterministically(self):
        for name, (code, how) in self.CASES.items():
            with self.subTest(name):
                self.setUp()
                self.arrange(how)
                codes = self.codes()
                self.assertIn(code, codes)
                self.honest()
                verdict, hard = self.verdict(), code in P.HOLD_CODES
                self.assertEqual(verdict["status"], "incomplete" if codes & set(P.MISSING_CODES)
                                 else "hold_rework")
                self.assertIn(code, [x["code"] for x in verdict[
                    "provenance_hard_fails" if hard else "missing_provenance"]])
                # every seat approved with no finding: a hard fail still cannot be outvoted
                self.assertTrue(verdict["ratification"]["unanimous"] and verdict["quorum"]["met"])
                self.assertEqual(verdict["confirmed_bugs"], [])
                if how == "ghost":  # path drift is an advisory note, never a failure
                    self.assertTrue(any("resolves to" in n for n in verdict["advisory_notes"]))

    def test_evaluate_reads_no_disk(self):
        self.build()
        prov = self.prov()
        with mock.patch.object(os, "stat", side_effect=AssertionError("disk")):
            again = P.evaluate(prov["manifest"], prov["receipts_data"], prov["index"], "demo-phase")
        self.assertEqual((again["hard"], again["missing"]), ([], []))


class Status(Base):
    def test_precedence_keeps_defects_visible_under_incomplete(self):
        self.build()
        self.honest()
        for stances, status in ((["agree"] * 2 + ["disagree"] * 2, "unresolved_dispute"),
                                (["agree"] * 3 + ["disagree"], "hold_rework"),
                                (["disagree"] * 3 + ["agree"], "pass")):
            self.crux(stances)
            self.assertEqual(self.verdict()["status"], status)
        self.crux(["agree"] * 4)
        unsure = dict(self.answer()["checklist"], provenance_and_caches={"status": "unverifiable"})
        write_post(self.board / "r0", "s4", self.answer(checklist=unsure))
        verdict = self.verdict()
        self.assertEqual((verdict["status"], len(verdict["confirmed_bugs"])), ("incomplete", 1))
        self.assertEqual(verdict["checklist_summary"]["provenance_and_caches"]["unverifiable"], ["s4"])

    def test_incomplete_beats_hold_and_keeps_hard_fails(self):
        self.build(b=CAP, edit=lambda a, b: a["outputs"][0].update(sha256=None))
        self.honest()
        verdict = self.verdict()
        self.assertEqual(verdict["status"], "incomplete")
        self.assertEqual([x["code"] for x in verdict["provenance_hard_fails"]], ["COUNT_BOUND_VIOLATION"])
        self.assertEqual([x["code"] for x in verdict["missing_provenance"]], ["DECLARED_ONLY_BINARY"])

    def test_checklist_needs_every_item_and_citations(self):
        self.build()
        good = self.answer()["checklist"]
        for bad in ({k: v for k, v in good.items() if k != "driver_wiring"},
                    dict(good, driver_wiring={"status": "pass", "citations": []}),
                    dict(good, driver_wiring={"status": "fail", "citations": ["x:1"]}),
                    dict(good, driver_wiring={"status": "maybe"})):
            self.honest(checklist=bad)
            row = P.round0_report(self.board, self.meta())[0]
            self.assertEqual((row["checklist_complete"], row["checklist"]["driver_wiring"]),
                             (False, "missing"))
            verdict = self.verdict()
            self.assertEqual(verdict["status"], "incomplete")
            self.assertEqual(verdict["checklist_summary"]["driver_wiring"]["missing"], sorted(SEATS))
        self.honest(checklist=dict(good, design_and_counts={"status": "fail", "citations": ["c"]}),
                    findings=[finding()])
        self.assertTrue(P.round0_report(self.board, self.meta())[0]["checklist_complete"])

    def test_boundary_tampering_is_detected(self):
        self.build()
        self.honest()
        self.verdict()
        for name in ("snapshot/receipts/run-a/verification.json", "snapshot_manifest.json"):
            target = self.board / name
            target.chmod(0o644)
            original = target.read_bytes()
            target.write_text("{}")
            self.assertEqual((P.compute_verdict(self.board)["snapshot_verified"]), False, name)
            target.write_bytes(original)
        target = self.board / "snapshot" / "repo" / "lib" / "model.py"
        target.chmod(0o644)
        target.write_text("x")
        with self.assertRaisesRegex(audit.AuditError, "modified: repo/lib/model.py"):
            P.verify_boundaries(self.board, self.meta(), "round 2 pre")
        self.assertEqual(P.compute_verdict(self.board)["status"], "incomplete")

    def test_cli_round_ratify_verdict_and_verify(self):
        self.build()
        answer, calls = self.answer(), []

        def fake(seat_key, seat, packet, images, out_dir, *args, **kw):
            calls.append((packet, kw.get("attachments")))
            write_post(Path(out_dir), seat_key, answer if Path(out_dir).name == "r0" else {"vote": "approve"})
            return {"seat": seat_key, "attempts": [], "harness": "lor", "route_model": "m",
                    "effort": "high", "seconds": 0, "urls": 1, "json_ok": True}
        with mock.patch.object(C, "run_seat", fake):
            self.assertIsNone(run(["round", str(self.board), "0"])[0])
            self.assertIn("FAST_PATH_ELIGIBLE", run(["digest", str(self.board), "0"])[1])
            (self.board / "statement.md").write_text("No defect found.")
            code, out = run(["ratify", str(self.board)])
        self.assertIsNone(code, out)
        self.assertIn("phase-audit verdict: pass", out)
        self.assertIn("phase `demo-phase`", calls[-1][0])
        self.assertEqual([str(self.board / "snapshot")], calls[0][1])
        self.assertIsNone(run(["verify-verdict", str(self.board)])[0])
        self.assertIsNone(run(["verdict", str(self.board), "--verify"])[0])
        write_post(self.board / "r0", "s4", dict(answer, findings=[finding()]))
        code, out = run(["verify-verdict", str(self.board)])
        self.assertEqual(code, 1)
        self.assertIn("differs from a fresh recomputation", out)


class Fixtures(unittest.TestCase):
    def load(self, name):
        return json.loads((FIXTURES / ("verdict_%s.json" % name)).read_text())

    def test_goldens_validate_and_match_their_status(self):
        for name in P.STATUSES:
            self.assertEqual(P.validate_verdict(self.load(name)), [], name)
            self.assertEqual(self.load(name)["status"], name)
        incomplete = self.load("incomplete")
        self.assertTrue(incomplete["provenance_hard_fails"] and incomplete["confirmed_bugs"])
        receipt = json.loads((FIXTURES / "promoted_receipt_v1.json").read_text())["provenance"]
        self.assertEqual((receipt["provenance_schema_version"], receipt["result_tier"]), (1, "promoted"))
        self.assertEqual(set(receipt["entrypoint"]), {
            "mode", "path", "realpath", "repo_relpath", "git_commit", "repo_clean_tracked",
            "script_sha256", "wrapper_path", "wrapper_sha256", "legacy_pin_reason"})

    def test_inconsistent_verdicts_are_rejected(self):
        flag = {"code": "COUNT_BOUND_VIOLATION", "detail": "x", "path": None}
        for name, change in (
                ("pass", lambda v: v["provenance_hard_fails"].append(flag)),
                ("pass", lambda v: v["missing_provenance"].append(dict(flag, code="DECLARED_ONLY_BINARY"))),
                ("pass", lambda v: v.update(snapshot_verified=False)),
                ("pass", lambda v: v["ratification"].update(unanimous=False)),
                ("pass", lambda v: v["seats"][0].update(checklist_complete=False)),
                ("pass", lambda v: v["checklist_summary"]["driver_wiring"]["unverifiable"].append("x")),
                ("pass", lambda v: v["pinned_binary_artifacts"][0].update(digest_source="declared_only")),
                ("pass", lambda v: v.update(legacy_pinned_runs=["run-a"])),
                ("pass", lambda v: v.update(mode="code-audit")),
                ("pass", lambda v: v["quorum"].update(answered_seats=3)),
                ("hold_rework", lambda v: v.update(status="unresolved_dispute")),
                ("hold_rework", lambda v: v.update(status="pass")),
                ("hold_rework", lambda v: v["provenance_hard_fails"].append(dict(flag, code="X"))),
                ("unresolved_dispute", lambda v: v.update(status="pass")),
                ("incomplete", lambda v: v.update(status="hold_rework")),
                ("incomplete", lambda v: v.update(status="pass"))):
            verdict = self.load(name)
            change(verdict)
            self.assertTrue(P.validate_verdict(verdict), name)


if __name__ == "__main__":
    guarded_main(unittest.main)
