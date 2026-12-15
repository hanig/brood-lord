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


def git(repo, *args, data=None):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@x.invalid",
                           "-c", "commit.gpgsign=false"] + list(args),
                          input=data, check=True, capture_output=True).stdout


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


def challenge_answer(board, c):
    """The raw LF-split line (one based), or its [start, end) code-point slice."""
    line = (Path(board) / "snapshot" / c["path"]).read_bytes().split(b"\n")[c["line"] - 1].decode("utf-8")
    return line[c["start"]:c["end"]] if "start" in c else line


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

    def new(self, *extra, board=None, spec=None):
        return run(["new", str(board or self.board), "--brief", str(self.phase / "brief.md"), "--mode",
                    "phase-audit", "--phase-id", "demo-phase", "--spec", str(spec or self.phase / "PLAN.md"),
                    "--manifest", str(self.phase / "manifest.json"), "--repo", str(self.repo),
                    "--no-lor"] + list(extra))

    def build(self, *extra, **kw):
        self.scenario(**kw)
        code, out = self.new(*extra)
        self.assertIsNone(code, out)
        return out

    def meta(self):
        return json.loads((self.board / "board.json").read_text())

    def commit_repo(self, files, message):
        """Write (or, for None, delete) tracked files and commit; return the new commit."""
        for rel, text in files.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.unlink() if text is None else path.write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", message)
        return git(self.repo, "rev-parse", "HEAD").decode().strip()

    def commit_index(self, entries):
        """Write a commit without checking it out, even if this filesystem can't represent it."""
        with mock.patch.dict(os.environ, {"GIT_INDEX_FILE": str(self.root / "alternate-index")}):
            git(self.repo, "read-tree", self.commit)
            for mode, oid, path in entries:
                git(self.repo, "update-index", "--add", "--cacheinfo", "%s,%s,%s" % (mode, oid, path))
            tree = git(self.repo, "write-tree").decode().strip()
            return git(self.repo, "commit-tree", tree, "-p", self.commit, "-m", "index fixture").decode().strip()

    def prov(self):
        return P.provenance(self.board, self.meta()["audit"])

    def codes(self):
        return {x["code"] for x in self.prov()["hard"] + self.prov()["missing"]}

    def answer(self, **over):
        lines = {c["stratum"]: challenge_answer(self.board, c) for c in self.meta()["audit"]["read_challenges"]}
        return dict({"read_challenge_lines": lines, "inspected_scope": ["."], "findings": [],
                     "checklist": {i: {"status": "pass", "citations": ["spec/PLAN.md:3"]}
                                   for i in P.CHECKLIST}}, **over)

    def honest(self, votes=True, **over):
        for seat in SEATS:
            write_post(self.board / "r0", seat, self.answer(**over))
            if votes:
                write_post(self.board / "votes" / "p1", seat, {"vote": "approve"})

    def crux(self, stances):
        failing = dict(self.answer()["checklist"], design_and_counts={"status": "fail", "citations": ["n_rows=1200"]})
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
        self.assertEqual(run(base + ["--plan", str(self.phase / "PLAN.md")])[0], 2)

    def test_oversized_manifest_pins_its_digest_and_oversized_spec_is_refused(self):
        self.scenario()
        path = self.phase / "manifest.json"
        path.write_text(path.read_text() + " " * (P.MAX_COPY_BYTES + 1))  # valid JSON, > limit
        with mock.patch.object(P, "hash_large", side_effect=AssertionError("hashed")):
            self.assertIsNone(self.new()[0])
        self.honest()
        verdict = self.verdict()  # validate_verdict([]) is asserted inside
        self.assertEqual(verdict["status"], "pass")
        self.assertIn({"role": "phase_manifest", "path": str(path), "sha256": sha(path.read_bytes())},
                      verdict["pinned_specs"])
        with mock.patch.object(P, "MAX_MANIFEST_BYTES", P.MAX_COPY_BYTES):
            self.assertEqual(self.new(board=self.root / "b2")[0], 2)
        path.write_text(path.read_text().strip())
        (self.phase / "PLAN.md").write_text("#\n" + " " * (P.MAX_COPY_BYTES + 1))
        self.assertEqual(self.new(board=self.root / "b3")[0], 2)
        self.assertFalse((self.root / "b2" / "board.json").exists() or
                         (self.root / "b3" / "board.json").exists())

    def test_same_plan_via_flag_and_relative_manifest_path(self):
        self.scenario()
        (self.root / "plan.json").write_text('{"units": []}\n')
        path = self.phase / "manifest.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), plan="../plan.json")))
        self.assertIsNone(self.new("--plan", str(self.root / "plan.json"))[0])
        (self.root / "other.json").write_text("{}\n")
        self.assertEqual(self.new("--plan", str(self.root / "other.json"), board=self.root / "b2")[0], 2)

    def test_spec_and_plan_named_phase_manifest_do_not_collide(self):
        self.scenario()
        spec = self.phase / "phase-manifest.json"
        plan = self.root / "phase-manifest.json"
        spec.write_text('{"approved": true}\n')
        plan.write_text('{"units": []}\n')
        code, out = self.new("--plan", str(plan), spec=spec)
        self.assertIsNone(code, out)
        snap = self.board / "snapshot"
        self.assertEqual((snap / "spec/spec-phase-manifest.json").read_bytes(), spec.read_bytes())
        self.assertEqual((snap / "spec/plan/phase-manifest.json").read_bytes(), plan.read_bytes())
        self.assertEqual(json.loads((snap / "spec/phase-manifest.json").read_text())["spec"], str(spec))

    def test_spec_named_plan_does_not_block_plan_subdirectory(self):
        self.scenario()
        spec = self.phase / "plan"
        spec.write_text("approved spec\n")
        code, out = self.new("--plan", str(self.phase / "PLAN.md"), spec=spec)
        self.assertIsNone(code, out)
        self.assertEqual((self.board / "snapshot/spec/spec-plan").read_bytes(), spec.read_bytes())
        self.assertTrue((self.board / "snapshot/spec/plan/PLAN.md").is_file())

    def test_case_distinct_runs_have_distinct_snapshot_folders(self):
        self.scenario()  # separate source folders, both with verification.json
        path = self.phase / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest["receipts"][1]["run_id"] = "RUN-A"
        path.write_text(json.dumps(manifest))
        code, out = self.new()
        self.assertIsNone(code, out)
        snap = self.board / "snapshot"
        suffix = sha(b"RUN-A")[:6]
        for source, folder, script, artifact in (("run-a", "run-a", "train.py", "02-metrics.tsv"),
                ("run-b", "RUN-A-" + suffix, "eval.py", "01-findings.json")):
            receipt = self.runs[source] / "verification.json"
            self.assertEqual((snap / "receipts" / folder / receipt.name).read_bytes(), receipt.read_bytes())
            self.assertEqual((snap / "executed_scripts" / folder / "driver" / script).read_bytes(),
                             (self.repo / "scripts" / script).read_bytes())
            self.assertTrue((snap / "artifacts/runs" / folder / artifact).is_file())
        paths = audit._index(self.board)
        self.assertEqual(len(paths), len({p.lower() for p in paths}))
        self.honest()
        verdict = self.verdict()
        self.assertEqual(verdict["status"], "pass")
        self.assertEqual([s["run_id"] for s in verdict["pinned_scripts"]], ["run-a", "RUN-A"])

    def test_case_distinct_git_paths_are_snapshotted_at_pinned_and_run_commits(self):
        files = {"lib/Model.py": b"def fit_upper(): pass\n",
                 "lib/model.py": b"def fit_0(rows): return sum(rows)\n",
                 "Tree/leaf.py": b"leaf = 1\n", "tree": b"tree = 1\n"}
        entries = [("100644", git(self.repo, "hash-object", "-w", "--stdin", data=data).decode().strip(), rel)
                   for rel, data in files.items()]
        base, self.commit = self.commit, self.commit_index(entries)
        self.scenario()
        for ref, folder in ((self.commit, "repo"), (base, "repo_commits/" + self.commit[:12])):
            with self.subTest(stratum=folder):
                self.board = self.root / ("board-" + ref[:12])
                code, out = self.new("--ref", ref)
                self.assertIsNone(code, out)
                snap, manifest = self.board / "snapshot", audit._index(self.board)
                for original, path in (("lib/Model.py", "lib/Model.py"),
                        ("lib/model.py", "lib/model-" + sha(b"lib/model.py")[:6] + ".py"),
                        ("Tree/leaf.py", "Tree/leaf.py"), ("tree", "tree-" + sha(b"tree")[:6])):
                    rel = folder + "/" + path
                    self.assertEqual(manifest[rel]["repo_relpath"], original)
                    self.assertEqual(manifest[rel]["source"], "git:" + self.commit)
                    self.assertEqual((snap / rel).read_bytes(), files[original])
                self.honest()
                self.assertEqual(self.verdict()["status"], "pass")

    def test_observe_returns_unreadable_fact_on_read_error(self):
        for limit, target in ((LARGE, "open"), (LARGE - 1, "hash_large")):
            with self.subTest(target=target), mock.patch.object(
                    P, target, create=(target == "open"), side_effect=PermissionError("denied")):
                observed, data = P._observe(self.ckpt, limit, verify_large=True)
                self.assertEqual(observed, {"exists": True, "readable": False, "sha256": None,
                                            "size_bytes": LARGE, "realpath": str(self.ckpt)})
                self.assertIsNone(data)

    def test_shared_driver_is_copied_and_citable_for_both_runs(self):
        self.scenario(edit=lambda a, b: b.update(entrypoint=a["entrypoint"].copy()))
        with mock.patch.object(P, "_observe", wraps=P._observe) as observe:
            code, out = self.new()
        self.assertIsNone(code, out)
        index = audit._index(self.board)
        for run_id in ("run-a", "run-b"):
            rel = "executed_scripts/%s/driver/train.py" % run_id
            with self.subTest(run_id=run_id):
                self.assertEqual((self.board / "snapshot" / rel).read_text(), TRAIN)
                self.assertTrue(P._valid_citation(rel + ":1", index))
        self.assertEqual(sum(call.args[0] == str(self.repo / "scripts/train.py")
                             for call in observe.call_args_list), 1)

    def test_promoted_artifact_is_also_copied_when_already_a_run_output(self):
        with mock.patch.object(P, "_observe", wraps=P._observe) as observe:
            self.build()
        path = self.runs["run-a"] / "metrics.tsv"
        snap, index = self.board / "snapshot", audit._index(self.board)
        for rel in ("artifacts/runs/run-a/02-metrics.tsv", "artifacts/promoted/01-metrics.tsv"):
            with self.subTest(rel=rel):
                self.assertEqual((snap / rel).read_bytes(), path.read_bytes())
                self.assertTrue(P._valid_citation(rel + ":1", index))
        self.assertEqual(sum(call.args[0] == str(path) for call in observe.call_args_list), 1)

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


class LongLines(Base):
    """Compact 24,808- and 16,591-code-point lines (an artifact and both receipts) are
    challenged on bounded slices through the real packet and round-0 response paths."""

    def build_long(self):
        note = "".join("%d \u00e9\U0001f600" % i for i in range(30000))
        (self.root / "runs" / "run-b" / "findings.json").write_text(json.dumps(
            {"auc": 1, "note": note[:24808 - len('{"auc":1,"note":""}')]}, separators=(",", ":"), ensure_ascii=False) + "\n",
            encoding="utf-8")
        self.scenario()
        self.long = {}
        for run_id, path in self.runs.items():
            path = path / "verification.json"
            data = json.loads(path.read_text())
            data["evidence"] = {"note": ""}
            size = len(json.dumps(data, separators=(",", ":"), ensure_ascii=False))
            data["evidence"]["note"] = note[:16591 - size]
            line = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
            path.write_bytes((line + "\n").encode("utf-8"))
            self.long[run_id] = line
        self.long["findings"] = (self.runs["run-b"] / "findings.json").read_bytes().decode("utf-8").rstrip("\n")
        self.assertEqual(sorted(len(x) for x in self.long.values()), [16591, 16591, 24808])
        code, out = self.new()
        self.assertIsNone(code, out)
        self.assertEqual(self.codes(), set())
        return {c["stratum"]: c for c in self.meta()["audit"]["read_challenges"]}

    def test_long_strata_get_bounded_slices_end_to_end(self):
        challenges = self.build_long()
        self.assertEqual(list(challenges), list(P.STRATA))
        for stratum in ("receipts", "artifacts"):
            c = challenges[stratum]
            self.assertEqual(set(c), {"stratum", "path", "line", "start", "end", "expected_sha256"})
            raw = (self.board / "snapshot" / c["path"]).read_bytes().split(b"\n")[c["line"] - 1]
            text = raw.decode("utf-8")[c["start"]:c["end"]]
            self.assertIn(raw.decode("utf-8"), self.long.values())
            self.assertTrue(0 < len(text) <= 320 and not text[0].isspace() and not text[-1].isspace())
            self.assertEqual(sha(text.encode("utf-8")), c["expected_sha256"])
        self.assertEqual(set(challenges["spec"]), {"stratum", "path", "line", "expected_sha256"})
        self.assertIsNone(run(["round", str(self.board), "0", "--dry-run"])[0])
        packet = (self.board / "r0" / "packets" / "s1.md").read_text()
        answers = self.answer()["read_challenge_lines"]
        for stratum, c in challenges.items():
            self.assertIn("file `%s`, line %d: " % (c["path"], c["line"]), packet)
            self.assertNotIn(c["expected_sha256"], packet)
            self.assertNotIn(answers[stratum].strip(), packet)
            if "start" in c:
                self.assertIn("code points [%d, %d) of that line" % (c["start"], c["end"]), packet)
        self.assertIn("exact text of the code-point range", packet)
        self.assertNotIn("$", packet.split("## Brief")[0])

        def fake(seat_key, seat, packet, images, out_dir, *args, **kw):
            write_post(self.board / "r0", seat_key, self.answer())
            return {"seat": seat_key, "attempts": [], "harness": "lor", "route_model": "m",
                    "effort": "high", "seconds": 0, "urls": 1, "json_ok": True}
        with mock.patch.object(C, "run_seat", fake):
            self.assertIsNone(run(["round", str(self.board), "0"])[0])
        for seat in SEATS:
            write_post(self.board / "votes" / "p1", seat, {"vote": "approve"})
        verdict = self.verdict()
        self.assertEqual(verdict["status"], "pass", verdict["status_reasons"])

    def test_full_padded_or_wrong_slices_fail_and_gates_stay(self):
        challenges = self.build_long()
        good = self.answer()["read_challenge_lines"]
        full = challenge_answer(self.board, dict(challenges["receipts"], start=0, end=None))
        text = good["receipts"]
        for wrong in (full, " " + text, text + " ", text[:-1] + ("x" if text[-1] != "x" else "y")):
            self.honest(votes=False, read_challenge_lines=dict(good, receipts=wrong))
            rows = P.round0_report(self.board, self.meta())
            self.assertFalse(any(r["read_challenge_passed"] for r in rows), repr(wrong[:30]))
        self.honest(votes=False, inspected_scope=["spec"])
        rows = P.round0_report(self.board, self.meta())
        self.assertTrue(all(r["read_challenge_passed"] for r in rows))
        self.assertTrue(all(any("omits" in e for e in r["errors"]) for r in rows))
        broken = self.answer(checklist={})
        self.honest(votes=False, **broken)
        self.assertFalse(any(r["checklist_complete"] for r in P.round0_report(self.board, self.meta())))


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

    def test_malformed_receipt_entrypoint_is_missing_provenance(self):
        for i, bad in enumerate((None, [], {})):
            with self.subTest(entrypoint=bad):
                self.board = self.root / ("malformed-%d" % i)
                self.scenario(b={"entrypoint": bad})
                path = self.runs["run-b"] / "verification.json"
                if bad == {}:
                    path.write_text('{"provenance": {}}')
                self.assertIsNone(self.new()[0])
                if bad != {}:  # an invalid entrypoint need not hide independent I/O evidence
                    self.assertIn("artifacts/runs/run-b/01-findings.json", audit._index(self.board))
                self.honest()
                verdict = self.verdict()
                self.assertEqual(verdict["status"], "incomplete")
                self.assertIn(P.MISSING, self.codes())

    def test_missing_io_file_is_missing_evidence(self):
        self.scenario()
        (self.root / "data" / "rows.tsv").unlink()  # after its receipt recorded size and sha256
        self.assertIsNone(self.new()[0])
        self.honest()
        verdict = self.verdict()
        self.assertEqual(verdict["status"], "incomplete")
        self.assertEqual([(x["code"], x["path"]) for x in verdict["missing_provenance"]],
                         [("MISSING_IO_FILE", str(self.root / "data" / "rows.tsv"))])

    def test_unreadable_io_is_missing_evidence(self):
        rows = self.root / "data" / "rows.tsv"

        def open_rows(path, mode):
            if Path(path) == rows:
                raise PermissionError("unreadable rows")
            return open(path, mode)

        with mock.patch.object(P, "open", create=True, side_effect=open_rows), mock.patch.object(
                P, "hash_large", side_effect=PermissionError("unreadable checkpoint")):
            self.build("--verify-large-digests")
        self.honest()
        verdict = self.verdict()
        self.assertEqual(verdict["status"], "incomplete")
        self.assertEqual(verdict["provenance_hard_fails"], [])
        self.assertEqual({(x["code"], x["path"]) for x in verdict["missing_provenance"]},
                         {("MISSING_PROMOTED_PROVENANCE", str(p)) for p in (rows, self.ckpt)})

    def test_nonstring_input_source_run_id_is_missing_provenance(self):
        for i, value in enumerate((["run-a"], {"run": "run-a"}, 1)):
            with self.subTest(value=value):
                self.board = self.root / ("b%d" % i)
                self.build(edit=lambda a, b: b["inputs"][0].update(source_run_id=value))
                self.honest()
                verdict = self.verdict()
                self.assertEqual(verdict["status"], "incomplete")
                self.assertEqual(verdict["provenance_hard_fails"], [])
                self.assertEqual([x["code"] for x in verdict["missing_provenance"]], [P.MISSING])
                self.assertIn("source_run_id", verdict["missing_provenance"][0]["detail"])

    def assert_large_script_is_missing(self, kind):
        path = self.runs["run-a"] / (kind + ".py")
        path.write_text("# synthetic script\n" + "# padding\n" * (P.MAX_COPY_BYTES // 10 + 1))
        digest = sha(path.read_bytes())
        if kind == "driver":
            entrypoint = {"ep_mode": "legacy_pinned", "ep_path": str(path),
                          "ep_realpath": str(path), "ep_script_sha256": digest,
                          "ep_legacy_pin_reason": "original untracked driver"}
        else:
            entrypoint = {"ep_wrapper_path": str(path), "ep_wrapper_sha256": digest}
        self.build("--verify-large-digests", a=entrypoint)
        self.assertFalse((self.board / "snapshot/executed_scripts/run-a" / kind / path.name).exists())
        self.assertEqual(self.prov()["index"]["observed"][str(path)]["sha256"], digest)
        self.honest()
        verdict = self.verdict()
        self.assertEqual(verdict["status"], "incomplete")
        self.assertEqual(verdict["provenance_hard_fails"], [])
        self.assertEqual([(x["code"], x["path"]) for x in verdict["missing_provenance"]],
                         [("MISSING_PROMOTED_PROVENANCE", str(path))])

    def test_large_legacy_driver_is_missing_even_with_verified_digest(self):
        self.assert_large_script_is_missing("driver")

    def test_large_wrapper_is_missing_even_with_verified_digest(self):
        self.assert_large_script_is_missing("wrapper")

    def test_large_wrapper_can_be_both_missing_and_mismatched(self):
        path = self.runs["run-a"] / "wrapper.py"
        path.write_bytes(b"#" * (P.MAX_COPY_BYTES + 1))
        self.build("--verify-large-digests",
                   a={"ep_wrapper_path": str(path), "ep_wrapper_sha256": "ab" * 32})
        self.honest()
        verdict = self.verdict()
        self.assertEqual(verdict["status"], "incomplete")
        self.assertEqual([x["code"] for x in verdict["missing_provenance"]],
                         ["MISSING_PROMOTED_PROVENANCE"])
        self.assertEqual([x["code"] for x in verdict["provenance_hard_fails"]],
                         ["EXECUTED_SCRIPT_SHA_MISMATCH"])

    def test_committed_run_needs_boolean_clean_tracked_attestation(self):
        for i, value in enumerate((None, "true", 1, "omitted")):
            with self.subTest(value=value):
                self.board = self.root / ("b%d" % i)
                if value == "omitted":
                    self.build(edit=lambda a, b: a["entrypoint"].pop("repo_clean_tracked"))
                else:
                    self.build(a={"ep_repo_clean_tracked": value})
                self.honest()
                verdict = self.verdict()
                self.assertEqual(verdict["status"], "incomplete")
                self.assertEqual(verdict["provenance_hard_fails"], [])
                self.assertEqual([x["code"] for x in verdict["missing_provenance"]],
                                 ["MISSING_PROMOTED_PROVENANCE"])

    def test_large_committed_blob_is_not_loaded_without_verify_large(self):
        big = self.repo / "scripts" / "big.py"
        big.write_text("x = 1\n" * (P.MAX_COPY_BYTES // 6 + 1))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "big")
        self.commit = git(self.repo, "rev-parse", "HEAD").decode().strip()
        limit, blobs, digest = P.MAX_COPY_BYTES, audit._blobs, P._sha256

        def bounded(fn):
            def wrapper(*a):
                out = fn(*a)
                sizes = [len(x) for x in (out if isinstance(out, list) else a[:1])]
                if any(n > limit for n in sizes):
                    raise AssertionError("loaded or hashed %s bytes" % sizes)
                return out
            return wrapper
        self.scenario(a={"ep_path": str(big), "ep_realpath": str(big), "ep_repo_relpath": "scripts/big.py",
                         "ep_script_sha256": sha(big.read_bytes())})
        with mock.patch.object(audit, "_blobs", bounded(blobs)), \
                mock.patch.object(P, "_sha256", bounded(digest)):
            self.assertIsNone(self.new()[0])
        missing = [x for x in self.prov()["missing"] if x["path"] == "scripts/big.py"]
        self.assertEqual([x["code"] for x in missing], ["MISSING_PROMOTED_PROVENANCE"])
        self.assertNotIn("SCRIPT_GIT_BLOB_MISMATCH", self.codes())
        self.board = self.root / "b2"
        self.assertIsNone(self.new("--verify-large-digests")[0])
        # The driver blob now checks out, but neither copy is in the snapshot.
        self.assertEqual({(x["code"], x["path"]) for x in self.prov()["hard"] + self.prov()["missing"]},
                         {("MISSING_PROMOTED_PROVENANCE", "repo/scripts/big.py"),
                          ("MISSING_PROMOTED_PROVENANCE", str(big))})

    def test_evaluate_reads_no_disk(self):
        self.build()
        prov = self.prov()
        with mock.patch.object(os, "stat", side_effect=AssertionError("disk")):
            again = P.evaluate(prov["manifest"], prov["receipts_data"], prov["index"], "demo-phase",
                               self.commit)
        self.assertEqual((again["hard"], again["missing"]), ([], []))

    def test_run_commit_other_than_the_pinned_repo_commit_is_snapshotted(self):
        self.scenario()  # both receipts record commit A
        commit_a = self.commit
        commit_b = self.commit_repo({"lib/model.py": "def fit_0(rows):\n    return sum(rows[:1200])\n"},
                                    "truncate")
        self.assertIsNone(self.new()[0])  # pins HEAD, commit B
        snap, folder = self.board / "snapshot", "repo_commits/" + commit_a[:12]
        self.assertIn("rows[:1200]", (snap / "repo" / "lib" / "model.py").read_text())
        self.assertNotIn("1200", (snap / folder / "lib" / "model.py").read_text())
        self.assertEqual(sorted(p.relative_to(snap / folder).as_posix() for p in (snap / folder).rglob("*")
                                if p.is_file()), ["lib/model.py"])  # only what differs from repo/
        prov = self.prov()
        self.assertEqual(self.codes(), set())
        self.assertEqual(prov["index"]["repo_commits"], {commit_a: {
            "dir": folder, "files": ["lib/model.py"], "excluded": [], "not_at_commit": []}})
        # a board without that tree (an older index) still reports the gap
        stale = dict(prov["index"], repo_commits={})
        again = P.evaluate(prov["manifest"], prov["receipts_data"], stale, "demo-phase", commit_b)
        self.assertEqual(sorted(x["detail"] for x in again["missing"]), [
            "%s: the snapshot holds no library tree for the run's executed commit %s (snapshot/repo is "
            "pinned at %s and repo_commits/ lacks it)" % (r, commit_a, commit_b) for r in ("run-a", "run-b")])
        self.honest()
        verdict = self.verdict()
        self.assertEqual((verdict["status"], verdict["repo_commit"]), ("pass", commit_b))
        self.board = self.root / "b2"
        self.assertIsNone(self.new("--ref", commit_a)[0])
        self.assertEqual(self.codes(), set())
        self.assertNotIn("1200", (self.board / "snapshot" / "repo" / "lib" / "model.py").read_text())
        self.assertFalse((self.board / "snapshot" / "repo_commits").exists())

    def test_run_commit_symlink_and_regular_file_can_have_the_same_blob(self):
        rel = "lib/model.py"
        path = self.repo / rel
        (path.parent / "pass").write_text("def fit_0(rows):\n    return sum(rows)\n")
        path.unlink()
        path.symlink_to("pass")  # relative target within the temporary repo
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "symlink to model")
        linked = self.commit = git(self.repo, "rev-parse", "HEAD").decode().strip()
        path.unlink()
        regular = self.commit_repo({rel: "pass"}, "regular no-op model")
        link_entry = git(self.repo, "ls-tree", linked, "--", rel).split()
        file_entry = git(self.repo, "ls-tree", regular, "--", rel).split()
        self.assertEqual((link_entry[0], file_entry[0]), (b"120000", b"100644"))
        self.assertEqual(link_entry[2], file_entry[2])

        self.build()
        snap, folder = self.board / "snapshot", "repo_commits/" + linked[:12]
        self.assertEqual((snap / "repo" / rel).read_bytes(), b"pass")
        self.assertEqual(self.prov()["index"]["repo_commits"][linked], {
            "dir": folder, "files": [], "excluded": [{"path": rel, "reason": "symlink", "target": "pass"}],
            "not_at_commit": []})
        self.assertFalse(os.path.lexists(snap / folder / rel))
        self.honest()
        verdict = self.verdict()
        self.assertEqual(verdict["status"], "incomplete")
        self.assertEqual([(x["code"], x["path"]) for x in verdict["missing_provenance"]],
                         [("MISSING_PROMOTED_PROVENANCE", folder + "/" + rel)])

        # The inverse mode change must copy the run's regular file, not inherit the exclusion.
        self.board, self.commit = self.root / "b2", regular
        self.build("--ref", linked)
        snap, folder = self.board / "snapshot", "repo_commits/" + regular[:12]
        index = self.prov()["index"]
        self.assertEqual(index["repo_excluded"], [{"path": rel, "reason": "symlink", "target": "pass"}])
        self.assertEqual(index["repo_commits"][regular], {
            "dir": folder, "files": [rel], "excluded": [], "not_at_commit": []})
        self.assertEqual((snap / folder / rel).read_bytes(), b"pass")

    def test_phase_whose_runs_span_two_commits_can_pass(self):
        commit_a, v1 = self.commit, (self.repo / "lib" / "model.py").read_text()
        v2 = "def fit_0(rows):\n    return sum(rows) / len(rows)\n"
        commit_b = self.commit_repo({"lib/model.py": v2}, "v2")
        self.scenario(b={"ep_git_commit": commit_b})  # run-a (train) at A; run-b (eval) at B
        self.assertIsNone(self.new()[0])  # pins HEAD, commit B
        snap, folder = self.board / "snapshot", "repo_commits/" + commit_a[:12]
        self.assertEqual((snap / "repo" / "lib" / "model.py").read_text(), v2)
        self.assertEqual((snap / folder / "lib" / "model.py").read_text(), v1)
        self.assertEqual(self.codes(), set())
        index = audit._index(self.board)
        self.assertEqual(index[folder + "/lib/model.py"]["stratum"], "repo_commits")
        self.assertTrue(P._valid_citation(folder + "/lib/model.py:2", index))
        self.assertFalse(P._valid_citation(folder + "/lib/model.py:3", index))
        self.assertFalse(P._valid_citation(folder + "/scripts/train.py:1", index))  # same at A and B
        self.honest(checklist={i: {"status": "pass", "citations": [folder + "/lib/model.py:2"]}
                               for i in P.CHECKLIST})
        self.assertEqual(self.verdict()["status"], "pass")

    def test_tracked_library_symlink_is_missing_evidence(self):
        rel = "lib/model.py"
        path = self.repo / rel
        (self.root / "external.py").write_bytes(path.read_bytes())
        path.unlink()
        target = "../../external.py"  # outside the repo, still inside the test's temporary root
        path.symlink_to(target)
        git(self.repo, "add", "--", rel)
        git(self.repo, "commit", "-q", "-m", "track a library symlink")
        self.commit = git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.build()
        self.honest()
        verdict = self.verdict()
        self.assertEqual(verdict["status"], "incomplete")
        self.assertEqual([(x["code"], x["path"]) for x in verdict["missing_provenance"]],
                         [("MISSING_PROMOTED_PROVENANCE", "repo/" + rel)])
        self.assertEqual(self.prov()["index"]["repo_excluded"],
                         [{"path": rel, "reason": "symlink", "target": target}])
        self.assertFalse(os.path.lexists(self.board / "snapshot" / "repo" / rel))

    def test_tracked_binary_and_submodule_are_missing_evidence(self):
        native, submodule = "lib/native.so", "vendor/library"
        binary_oid = git(self.repo, "hash-object", "-w", "--stdin", data=b"native\0binary").decode().strip()
        base = self.commit
        self.commit = self.commit_index([("100644", binary_oid, native), ("160000", base, submodule)])
        self.scenario()
        skipped = [{"path": submodule, "reason": "git_submodule"}, {"path": native, "reason": "binary_file"}]
        for ref, folder in ((self.commit, "repo"), (base, "repo_commits/" + self.commit[:12])):
            with self.subTest(stratum=folder):
                self.board = self.root / ("board-" + ref[:12])
                self.assertIsNone(self.new("--ref", ref)[0])
                self.honest()
                verdict = self.verdict()
                self.assertEqual(verdict["status"], "incomplete")
                self.assertTrue(verdict["ratification"]["unanimous"])
                self.assertEqual(verdict["provenance_hard_fails"], [])
                self.assertEqual({(x["code"], x["path"]) for x in verdict["missing_provenance"]},
                                 {("MISSING_PROMOTED_PROVENANCE", folder + "/" + p) for p in (native, submodule)})
                index = self.prov()["index"]
                excluded = (index["repo_excluded"] if folder == "repo"
                            else index["repo_commits"][self.commit]["excluded"])
                self.assertCountEqual(excluded, skipped)
        self.board = self.root / "focused-board"
        self.assertIsNone(self.new("--ref", self.commit, "--focus", "lib/model.py")[0])
        self.honest()
        self.assertEqual(self.verdict()["status"], "pass")

    def test_tracked_file_over_the_copy_limit_is_missing_evidence(self):
        huge = "x = 1\n" * (P.MAX_COPY_BYTES // 6 + 1)
        commit_a = self.commit = self.commit_repo({"lib/huge.py": huge}, "huge")
        self.scenario()
        self.assertIsNone(self.new()[0])
        self.assertFalse((self.board / "snapshot" / "repo" / "lib" / "huge.py").exists())
        self.assertEqual([(x["code"], x["path"]) for x in self.prov()["missing"]],
                         [("MISSING_PROMOTED_PROVENANCE", "repo/lib/huge.py")])
        self.assertIn("is %d bytes" % len(huge), self.prov()["missing"][0]["detail"])
        self.honest()
        self.assertEqual(self.verdict()["status"], "incomplete")
        # the same file at a run's other executed commit is just as missing
        self.commit_repo({"lib/huge.py": None}, "drop huge")
        self.board = self.root / "b2"
        self.assertIsNone(self.new()[0])  # pins HEAD, where lib/huge.py no longer exists
        self.assertEqual([(x["code"], x["path"]) for x in self.prov()["missing"]],
                         [("MISSING_PROMOTED_PROVENANCE", "repo_commits/%s/lib/huge.py" % commit_a[:12])])
        self.assertEqual(self.prov()["index"]["repo_commits"][commit_a]["excluded"],
                         [{"path": "lib/huge.py", "reason": "too_large", "size_bytes": len(huge)}])
        self.honest()
        self.assertEqual(self.verdict()["status"], "incomplete")

    def test_commit_absent_from_this_clone_is_missing_evidence_not_a_mismatch(self):
        absent = "0" * 40
        self.scenario(a={"ep_git_commit": absent})
        self.assertIsNone(self.new()[0])
        prov = self.prov()
        self.assertEqual(prov["hard"], [])
        self.assertTrue(any("git_commit %s is not in this clone" % absent in x["detail"]
                            for x in prov["missing"] if x["code"] == "MISSING_PROMOTED_PROVENANCE"))
        self.honest()
        verdict = self.verdict()
        self.assertEqual(verdict["status"], "incomplete")
        self.assertNotIn("SCRIPT_GIT_BLOB_MISMATCH", [x["code"] for x in verdict["provenance_hard_fails"]])

    def test_declared_size_or_digest_is_checked_when_the_other_is_missing(self):
        for i, (name, edit, want) in enumerate((
                ("3 MiB file, receipt 4 MiB, no sha256",
                 lambda a, b: a["outputs"][0].update(size_bytes=4 << 20, sha256=None),
                 [("DECLARED_ONLY_BINARY", self.ckpt)]),
                ("small file, wrong sha256, no size_bytes",
                 lambda a, b: a["inputs"][0].update(size_bytes=None, sha256="ab" * 32),
                 [("MISSING_PROMOTED_PROVENANCE", self.root / "data" / "rows.tsv")]))):
            with self.subTest(name):
                self.board = self.root / ("b%d" % i)
                self.scenario(edit=edit)
                self.assertIsNone(self.new()[0])
                prov = self.prov()
                self.assertEqual([(x["code"], x["path"]) for x in prov["missing"]],
                                 [(code, str(path)) for code, path in want])
                self.assertEqual([(x["code"], x["path"]) for x in prov["hard"]],
                                 [("BINARY_INTEGRITY_MISMATCH", str(want[0][1]))])

    def test_large_promoted_artifact_with_no_receipt_size_is_missing_not_a_mismatch(self):
        self.scenario(extra=[{"role": "checkpoint", "path": str(self.ckpt), "source_run_id": "run-a"}],
                      edit=lambda a, b: a["outputs"][0].update(size_bytes=None))  # sha256 stays valid
        self.assertIsNone(self.new()[0])
        prov = self.prov()
        self.assertEqual([(x["code"], x["path"]) for x in prov["missing"]],
                         [("DECLARED_ONLY_BINARY", str(self.ckpt))])
        self.assertEqual(prov["hard"], [])
        self.honest()
        verdict = self.verdict()
        self.assertEqual(verdict["status"], "incomplete")
        self.assertNotIn("BINARY_INTEGRITY_MISMATCH", [x["code"] for x in verdict["provenance_hard_fails"]])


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
        self.honest(checklist=dict(good, design_and_counts={"status": "fail", "citations": ["n_rows=1200"]}),
                    findings=[finding()])
        self.assertTrue(P.round0_report(self.board, self.meta())[0]["checklist_complete"])

    def test_citations_must_name_evidence(self):
        index = {p: {"lines": 20} for p in ("executed_scripts/run-a/train.py", "receipts/run-a.json",
                                            "repo/src/file.py", "repo/sha256")}
        for text in ("executed_scripts/run-a/train.py:12", "receipts/run-a.json#provenance.observed_counts.n_rows",
                     "receipts/run-a.json:provenance.observed_counts.n_rows = 1200",
                     "sha256:ed183d67", "sha256:12345678", "n_rows=5000", "file.py:10-20",
                     "$.provenance.inputs", "folds: 16"):
            self.assertTrue(P._valid_citation(text, index), text)
        for text in ("x", "looks good", "ok", "PLAN.md", "sha256:xyz", "", None, 3):
            self.assertFalse(P._valid_citation(text, index), text)
        self.build()
        self.honest(checklist={i: {"status": "pass", "citations": ["x"]} for i in P.CHECKLIST})
        row = P.round0_report(self.board, self.meta())[0]
        self.assertFalse(row["checklist_complete"])
        self.assertEqual(self.verdict()["status"], "incomplete")

    def test_cited_paths_must_exist_in_the_snapshot(self):
        self.build()
        index = audit._index(self.board)
        for text in ("spec/PLAN.md:3", "spec/PLAN.md", "train.py:13", "scripts/train.py:1-13",
                     "lib/model.py:2", "repo/lib", "receipts/run-a/verification.json#provenance.argv",
                     "n_rows=1200 (executed_scripts/run-a/driver/train.py:13)."):
            self.assertTrue(P._valid_citation(text, index), text)
        for text in ("spec/nonexistent", "spec/PLAN.md:99", "nonexistent.py:3", "repo/lib/missing.py",
                     "n_rows=1200 per spec/nonexistent", "receipts/run-c/verification.json#provenance"):
            self.assertFalse(P._valid_citation(text, index), text)
        self.honest(checklist={i: {"status": "pass", "citations": ["spec/nonexistent"]} for i in P.CHECKLIST})
        row = P.round0_report(self.board, self.meta())[0]
        self.assertEqual((row["checklist_complete"], set(row["checklist"].values())), (False, {"missing"}))
        self.assertEqual(self.verdict()["status"], "incomplete")
        self.honest(checklist={i: {"status": "pass", "citations": ["train.py:13", "spec/PLAN.md:3"]}
                               for i in P.CHECKLIST})
        self.assertEqual(self.verdict()["status"], "pass")

    def test_citation_resolves_spec_filename_containing_spaces(self):
        spec = self.phase / "phase plan.md"
        spec.write_text("# approved spec\nphase design\n")
        self.scenario()
        code, out = self.new(spec=spec)
        self.assertIsNone(code, out)
        index = audit._index(self.board)
        index["spec/phase"] = {"lines": 1}  # a shorter indexed prefix must not win
        for text in ("spec/phase plan.md:1", "spec/phase plan.md", "see `spec/phase plan.md:1-2`."):
            with self.subTest(text=text):
                self.assertTrue(P._valid_citation(text, index))
        for text in ("spec/phase plan.md:3", "spec/phase plan.md.backup:1"):
            with self.subTest(text=text):
                self.assertFalse(P._valid_citation(text, index))
        self.honest(checklist={i: {"status": "pass", "citations": ["spec/phase plan.md:1"]}
                               for i in P.CHECKLIST})
        self.assertEqual(self.verdict()["status"], "pass")

    def test_bare_line_citation_resolves_filename_containing_spaces(self):
        spec = self.phase / "phase plan.md"
        spec.write_text("# approved spec\nphase design\n")
        self.scenario()
        code, out = self.new(spec=spec)
        self.assertIsNone(code, out)
        index = audit._index(self.board)
        index["repo/phase"] = {"lines": 1}  # a shorter bare prefix must not win
        index["repo/notes/phase plan.md"] = {"lines": 1}
        valid = ("phase plan.md:1", "see `phase plan.md:1-2`.", "notes/phase plan.md:1")
        for text in valid:
            with self.subTest(text=text):
                self.assertTrue(P._valid_citation(text, index))
        for text in ("phase plan.md:3", "phase plan.md.backup:1", "phase missing.md:1",
                     "notes/phase plan.md:2", "phase plan.md"):
            with self.subTest(text=text):
                self.assertFalse(P._valid_citation(text, index))
        self.honest(checklist={i: {"status": "pass", "citations": [valid[0]]} for i in P.CHECKLIST})
        self.assertEqual(self.verdict()["status"], "pass")

    def test_trailing_slash_stratum_citations_resolve(self):
        self.build()
        index = audit._index(self.board)
        valid = ("repo/", "repo/lib/", "executed_scripts/run-a/driver/train.py:1 imports lib.model from repo/")
        for text in valid:
            with self.subTest(text=text):
                self.assertTrue(P._valid_citation(text, index))
        for text in ("repo/missing/", "repo/lib/model.py/", "repo/lib/:1", "repo/lib/; receipts/missing/"):
            with self.subTest(text=text):
                self.assertFalse(P._valid_citation(text, index))
        self.honest(checklist={i: {"status": "pass", "citations": list(valid)} for i in P.CHECKLIST})
        self.assertEqual(self.verdict()["status"], "pass")

    def test_colon_delimited_citation_snippets_and_json_selectors_resolve(self):
        self.build()
        index = audit._index(self.board)
        valid = ("spec/PLAN.md:3: Train model_a on 5000 rows.",
                 "executed_scripts/run-a/driver/train.py:13: rows = load_rows()",
                 "receipts/run-a/verification.json: provenance.observed_counts.n_rows = 5000",
                 "spec/PLAN.md:2-3: training details", "spec/PLAN.md: approved training plan",
                 "receipts/run-a/verification.json: Reported training provenance.")
        for text in valid + ("receipts/run-a/verification.json: provenance.argv[0] = tag:1",):
            with self.subTest(text=text):
                self.assertTrue(P._valid_citation(text, index))
        for text in ("spec/PLAN.md:4: out of range", "spec/PLAN.md:3-2: reversed range",
                     "spec/PLAN.md:3; spec/nonexistent", "spec/missing.md: approved plan",
                     "receipts/run-a/verification.json:-invalid=1",
                     "receipts/missing.json: provenance.observed_counts.n_rows = 5000"):
            with self.subTest(text=text):
                self.assertFalse(P._valid_citation(text, index))
        self.honest(checklist={item: {"status": "pass", "citations": [citation]}
                               for item, citation in zip(P.CHECKLIST, valid)})
        self.assertEqual(self.verdict()["status"], "pass")

    def test_compact_named_counts_do_not_win_over_indexed_filenames(self):
        self.commit = self.commit_repo({"Makefile": "all:\n\tpython3 scripts/train.py\n"}, "add Makefile")
        self.build()
        index = audit._index(self.board)
        for text in ("n_folds:5", "folds: 16", "auc:0.81", "cv-folds:0.16", "Makefile:2"):
            with self.subTest(text=text):
                self.assertTrue(P._valid_citation(text, index))
        for text in ("x:1", "folds:16", "cv-folds:16", "N_folds:5", "Makefile:9", "Makefile:0.81",
                     "run/n_folds:5", "missing.py:1"):
            with self.subTest(text=text):
                self.assertFalse(P._valid_citation(text, index))
        self.honest(checklist={i: {"status": "pass", "citations": ["n_folds:5"]} for i in P.CHECKLIST})
        self.assertEqual(self.verdict()["status"], "pass")

    def test_line_snippet_keeps_semicolons_in_the_cited_source(self):
        source = "a = 1; b = values[2:6]"
        self.commit = self.commit_repo({"scripts/train.py": TRAIN.replace("rows = load_rows()", source)},
                                       "add semicolon to cited driver line")
        self.build()
        citation = "executed_scripts/run-a/driver/train.py:13: " + source
        self.assertTrue(P._valid_citation(citation, audit._index(self.board)))
        self.honest(checklist={i: {"status": "pass", "citations": [citation]} for i in P.CHECKLIST})
        self.assertEqual(self.verdict()["status"], "pass")

    def test_prose_prefixed_snippet_keeps_semicolons_in_the_cited_source(self):
        source = "a = 1; b = values[2:6]"
        self.commit = self.commit_repo({"scripts/train.py": TRAIN.replace("rows = load_rows()", source)},
                                       "add semicolon to cited driver line")
        self.build()
        full_path = "executed_scripts/run-a/driver/train.py"
        examples = ("see " + full_path + ":13: " + source,
                    "see `train.py:12-13:` " + source,
                    "spec/PLAN.md:3; see " + full_path + ":13:" + source,
                    "see " + full_path + ": " + source,
                    "see train.py: " + source,
                    "see `repo/lib/`: " + source)
        index = audit._index(self.board)
        for citation in examples:
            with self.subTest(citation=citation):
                self.assertTrue(P._valid_citation(citation, index))
        for prefix in ("see repo/missing.py:1; ", "see " + full_path + ":14: ",
                       "receipts/run-a/verification.json:-invalid=1; "):
            with self.subTest(prefix=prefix):
                self.assertFalse(P._valid_citation(prefix + examples[0], index))
        self.assertFalse(P._valid_citation("see repo/missing/train.py:13: " + source, index))
        self.honest(checklist={i: {"status": "pass", "citations": list(examples)} for i in P.CHECKLIST})
        self.assertEqual(self.verdict()["status"], "pass")

    def test_unindexed_extensionless_file_line_is_not_a_count(self):
        self.build()
        index = audit._index(self.board)
        self.assertFalse(P._valid_citation("Rakefile:1", index))
        for citation in ("n_folds:5", "folds: 16", "n_rows=5000", "auc:0.81"):
            with self.subTest(citation=citation):
                self.assertTrue(P._valid_citation(citation, index))
        self.honest(checklist={i: {"status": "pass", "citations": ["Rakefile:1"]} for i in P.CHECKLIST})
        self.assertEqual(self.verdict()["status"], "incomplete")

    def test_markdown_wrapped_snippet_prefixes_resolve(self):
        self.build()
        index = audit._index(self.board)
        citations = ("`spec/PLAN.md:3`: Train model_a on 5000 rows.",
                     "`spec/PLAN.md`: approved training plan",
                     "`receipts/run-a/verification.json`: provenance.observed_counts.n_rows = 5000",
                     "`repo/lib/`: helper modules", "(spec/PLAN.md:3): Train model_a on 5000 rows.")
        for citation in citations + ('  ["train.py:12-13"]: s[2:6]', "`spec/PLAN.md:3`: ",
                                     "see `repo/lib/`: helper modules", "see `spec/PLAN.md:3`: quote"):
            with self.subTest(citation=citation):
                self.assertTrue(P._valid_citation(citation, index))
        for citation in ("`spec/PLAN.md:4`: n_rows=5000", "`repo/missing/`: n_rows=5000",
                         '"train.py:13-12": n_rows=5000', "`spec/PLAN.md`:no separator space"):
            with self.subTest(citation=citation):
                self.assertFalse(P._valid_citation(citation, index))
        self.honest(checklist={i: {"status": "pass", "citations": [citations[0]]} for i in P.CHECKLIST})
        self.assertEqual(self.verdict()["status"], "pass")

    def test_file_level_snippets_do_not_parse_json_or_python_as_paths(self):
        self.build()
        index = audit._index(self.board)
        citations = ('artifacts/runs/run-b/01-findings.json: {"auc":1}',
                     "executed_scripts/run-a/driver/train.py: rows = load_rows()[:5000]")
        for citation in citations:
            with self.subTest(citation=citation):
                self.assertTrue(P._valid_citation(citation, index))
        self.honest(checklist={i: {"status": "pass", "citations": [citations[0]]} for i in P.CHECKLIST})
        self.assertEqual(self.verdict()["status"], "pass")

    def test_file_level_snippets_consume_the_remaining_text(self):
        self.build()
        index = audit._index(self.board)
        examples = ('artifacts/runs/run-b/01-findings.json: {"auc":1}',
                    "executed_scripts/run-a/driver/train.py: rows = load_rows()[:5000]",
                    'artifacts/runs/run-b/01-findings.json: {"note":"x=y"}',
                    'artifacts/runs/run-b/01-findings.json: [1,"x=y"]')
        for snippet in examples:
            for prefix in ("spec/PLAN.md:3; ", "see "):
                with self.subTest(prefix=prefix, snippet=snippet):
                    self.assertTrue(P._valid_citation(prefix + snippet, index))
                    self.assertTrue(P._valid_citation(prefix + snippet + "; repo/missing.py:1", index))
                    self.assertFalse(P._valid_citation("repo/missing.py:1; " + prefix + snippet, index))
        for selector in ("-invalid=1", " -invalid=1"):
            path = "artifacts/runs/run-b/01-findings.json:"
            self.assertFalse(P._valid_citation(path + selector, index))
            self.assertFalse(P._valid_citation("spec/PLAN.md:3; " + path + selector, index))
        self.honest(checklist={i: {"status": "pass", "citations": ["spec/PLAN.md:3; " + examples[0]]}
                               for i in P.CHECKLIST})
        self.assertEqual(self.verdict()["status"], "pass")

    def test_wrapped_snippet_separator_can_be_inside_delimiters(self):
        source = "a = 1; b = values[2:6]"
        self.commit = self.commit_repo({"scripts/train.py": TRAIN.replace("rows = load_rows()", source)},
                                       "add wrapped snippet to driver")
        self.build()
        index = audit._index(self.board)
        citations = ("**executed_scripts/run-a/driver/train.py:13:** " + source,
                     '**artifacts/runs/run-b/01-findings.json:** {"auc":1}',
                     "`repo/lib/`: helper repo/missing.py:1",
                     "`repo/lib/:` helper repo/missing.py:1",
                     "_repo/lib/:_ helper repo/missing.py:1",
                     "[spec/PLAN.md:3:] source values[2:6]")
        for citation in citations:
            with self.subTest(citation=citation):
                self.assertTrue(P._valid_citation(citation, index))
        for citation in ("**executed_scripts/run-a/driver/train.py:14:** " + source,
                         "`repo/missing/:` helper n_rows=5000", "**spec/PLAN.md:**no separator space"):
            with self.subTest(citation=citation):
                self.assertFalse(P._valid_citation(citation, index))
        self.honest(checklist={i: {"status": "pass", "citations": list(citations)} for i in P.CHECKLIST})
        self.assertEqual(self.verdict()["status"], "pass")

    def test_line_snippet_does_not_parse_references_in_remaining_text(self):
        self.build()
        index = audit._index(self.board)
        for text in ("executed_scripts/run-a/driver/train.py:13: rows = load_rows()[:5000]",
                     'artifacts/runs/run-b/01-findings.json:1: {"auc":1}'):
            with self.subTest(text=text):
                self.assertTrue(P._valid_citation(text, index))
                self.assertTrue(P._valid_citation(text + "; repo/missing.py:1", index))
                self.assertTrue(P._valid_citation("spec/PLAN.md:3; " + text + "; repo/missing.py:1", index))
                self.assertFalse(P._valid_citation("spec/PLAN.md:99; " + text, index))
        self.assertFalse(P._valid_citation("train.py:13 repo/missing.py:1", index))
        self.assertFalse(P._valid_citation("train.py:14: rows = load_rows()[:5000]", index))

    def test_spaced_json_citations_accept_wrapped_keys(self):
        self.build()
        index = audit._index(self.board)
        path = "see receipts/run-a/verification.json: "  # not an opaque leading snippet
        for key in ("`provenance.observed_counts.n_rows` = 5000", "(n_rows = 5000)",
                    '"n_rows" = 5000', "`provenance.argv[0]` = tag:1"):
            with self.subTest(key=key):
                self.assertTrue(P._valid_citation(path + key, index))
        self.assertFalse(P._valid_citation(path + "`-invalid` = 1", index))
        self.assertFalse(P._valid_citation(path + "n_rows = 5000; repo/missing.py:1", index))

    def test_stratum_directory_colon_introduces_opaque_description(self):
        self.build()
        index = audit._index(self.board)
        for text in ("repo/: approved library", "repo/lib/: helper modules", "repo/lib: helper modules",
                     "repo/lib/: source signature repo/missing.py:1", "see repo/lib/: helper modules",
                     "spec/PLAN.md:3; repo/lib/: helper modules; repo/missing.py:1",
                     "see repo/lib/: repo/missing.py:1"):
            with self.subTest(text=text):
                self.assertTrue(P._valid_citation(text, index))
        for text in ("repo/missing/: helper modules", "repo/lib/:: extra colon",
                     "repo/missing.py:1; repo/lib/: helper modules",
                     "see repo/lib/:1: directory cannot cite a line"):
            with self.subTest(text=text):
                self.assertFalse(P._valid_citation(text, index))

    def test_unhashable_finding_checklist_item_does_not_support_fail(self):
        self.build()
        checklist = dict(self.answer()["checklist"],
                         design_and_counts={"status": "fail", "citations": ["n_rows=1200"]})
        for item in (["design_and_counts"], {"item": "design_and_counts"}):
            with self.subTest(item=item):
                self.honest(checklist=checklist, findings=[finding(item)])
                row = P.round0_report(self.board, self.meta())[0]
                self.assertFalse(row["checklist_complete"])
                self.assertEqual(row["checklist"]["design_and_counts"], "missing")
                self.assertEqual(self.verdict()["status"], "incomplete")

    def test_json_selectors_and_semicolon_joined_citations(self):
        self.build()
        index = audit._index(self.board)
        valid = ("artifacts/runs/run-b/01-findings.json:auc = 1",
                 "receipts/run-a/verification.json:state = SCIENTIFIC_PASS",
                 "receipts/run-a/verification.json:provenance.observed_counts.n_rows=1200",
                 "receipts/run-a/verification.json#$.provenance.argv[0]",
                 "provenance_index.json:binary_artifacts[0].size_bytes = 3145728",
                 "spec/PLAN.md:3; executed_scripts/run-a/driver/train.py:13")
        for text in valid:
            with self.subTest(text=text):
                self.assertTrue(P._valid_citation(text, index))
        for text in ("spec/PLAN.md:3; executed_scripts/run-a/driver/train.py:99",
                     "spec/PLAN.md:3; repo/nonexistent",
                     "spec/PLAN.md:state = 1",
                     "receipts/run-a/verification.json:-invalid=1",
                     "receipts/run-a/nonexistent.json:state = SCIENTIFIC_PASS",
                     "nonexistent.json:auc = 1", "`nonexistent.json`: auc = 1"):
            with self.subTest(text=text):
                self.assertFalse(P._valid_citation(text, index))
        self.honest(checklist={item: {"status": "pass", "citations": [citation]}
                               for item, citation in zip(P.CHECKLIST, valid)})
        self.assertEqual(self.verdict()["status"], "pass")

    def test_bare_path_line_needs_no_extension_but_must_resolve(self):
        self.commit = self.commit_repo({"Makefile": "all:\n\tpython3 scripts/train.py\n",
                                        "123": "numeric filename\n"}, "bare filenames")
        self.build()
        index = audit._index(self.board)
        for text in ("Makefile:1", "Makefile:1-2", "repo/Makefile:2", "auc:0.81", "folds: 16", "123:1"):
            with self.subTest(text=text):
                self.assertTrue(P._valid_citation(text, index))
        for text in ("x:1", "Makefile:9", "Rakefile:1", "Rakefile:1-2", "see x:1 and Makefile:1",
                     "123:2", "456:1"):
            with self.subTest(text=text):
                self.assertFalse(P._valid_citation(text, index))
        self.honest(checklist={i: {"status": "pass", "citations": ["Makefile:1"]} for i in P.CHECKLIST})
        self.assertEqual(self.verdict()["status"], "pass")
        self.honest(checklist={i: {"status": "pass", "citations": ["x:1"]} for i in P.CHECKLIST})
        self.assertEqual(self.verdict()["status"], "incomplete")

    def test_stratum_qualified_citation_keeps_filename_punctuation(self):
        index = {path: {"lines": 1} for path in ("repo/foo", "repo/bar.py")}
        self.assertFalse(P._valid_citation("repo/foo+bar.py:1", index))
        self.assertFalse(P._valid_citation("repo/foo+bar.py", index))
        self.assertFalse(P._valid_citation("see repo/foo and (repo/foo+bar.py:1).", index))
        index["repo/foo+bar.py"] = {"lines": 1}
        self.assertTrue(P._valid_citation("see [repo/foo+bar.py:1], and repo/bar.py:1.", index))
        self.assertFalse(P._valid_citation("repo/foo+bar.py:2", index))

    def test_stratum_qualified_citation_never_resolves_by_suffix(self):
        (self.phase / "design.md").write_text((self.phase / "PLAN.md").read_text())
        self.commit = self.commit_repo({"spec/PLAN.md": "# repo copy\n"}, "repo spec")
        self.scenario()
        self.assertIsNone(self.new(spec=self.phase / "design.md")[0])
        index = audit._index(self.board)
        self.assertIn("spec/design.md", index)
        self.assertIn("repo/spec/PLAN.md", index)
        self.assertNotIn("spec/PLAN.md", index)
        self.assertFalse(P._valid_citation("spec/PLAN.md:1", index))
        self.assertFalse(P._valid_citation("spec/PLAN.md", index))
        for text in ("repo/spec/PLAN.md:1", "PLAN.md:1", "spec/design.md:3"):
            self.assertTrue(P._valid_citation(text, index), text)
        self.honest(checklist={i: {"status": "pass", "citations": ["spec/PLAN.md:1"]} for i in P.CHECKLIST})
        self.assertEqual(self.verdict()["status"], "incomplete")
        self.honest(checklist={i: {"status": "pass", "citations": ["repo/spec/PLAN.md:1"]} for i in P.CHECKLIST})
        self.assertEqual(self.verdict()["status"], "pass")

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

    def transport(self, calls, reply):
        """A fake run_route: one launch per call; reply(seat) is a post or None."""
        def fake(route, packet, images, workdir, *args, **kw):
            seat = Path(workdir).parts[-3]  # launches/<seat>/<slot>/work
            calls.append(seat)
            data = {"vote": "approve"} if "approve_with_reservations" in packet else reply(seat)
            return True, "x" * 200 + ("" if data is None else "\n```json\n%s\n```" %
                                      json.dumps(data)), "", 0
        return fake

    def test_gaps_block_launches_and_no_finding_vanishes(self):
        self.build()
        failing = dict(self.answer()["checklist"], design_and_counts={
            "status": "fail", "citations": ["spec/PLAN.md:3"]})
        del failing["driver_wiring"]  # a genuine finding in an incomplete post
        replies = {"s1": self.answer(checklist={}), "s3": None,  # s3: unparsed
                   "s2": self.answer(findings=[finding()], checklist=failing)}
        calls = []
        fake = self.transport(calls, lambda seat: replies.get(seat, self.answer()))
        (self.board / "statement.md").write_text("No defect found.")
        (self.board / "r1-cruxes.json").write_text(json.dumps({"cruxes": [{"id": "C1"}]}))
        board = str(self.board)
        with mock.patch.object(C, "run_route", fake):
            self.assertIsNone(run(["round", board, "0"])[0])
            for argv in (["round", board, "1", "--dry-run"], ["ratify", board]):
                self.assertEqual(run(argv)[0], 5, argv)
            self.assertEqual(len(calls), 4)  # no ratifier was spawned
            gaps = P.evidence_gaps(self.board, self.meta(), 0)
            self.assertIn("s3: round 0 post is unparsed", gaps)
            self.assertTrue(all(g.startswith(("s1: checklist ", "s2: checklist driver_wiring",
                                              "s3: round 0 post is unparsed")) for g in gaps))
            replies.clear()  # clean reruns fill the gaps; s2's finding stays in launches/
            self.assertIsNone(run(["round", board, "0", "--seats", "s1,s2,s3", "--force"])[0])
            # A dry run writes r1/ but launches nothing, so ratify needs round 0 only.
            self.assertIsNone(run(["round", board, "1", "--dry-run"])[0])
            self.assertIsNone(run(["ratify", board])[0])
            self.assertEqual(run(["round", board, "0", "--seats", "s2", "--force"])[0], 5)
        self.assertEqual(len(calls), 11)
        self.assertEqual(self.verdict()["status_reasons"], [
            "s2: launches/s2/0000 raised finding F1, which the canonical round 0 post omits, "
            "so it was never examined"])
        with mock.patch.object(audit, "unexamined", return_value=[]):
            self.assertEqual(self.verdict()["status"], "pass")  # positive control
        unverifiable = [{"seat": "s1", "checklist": {"driver_wiring": "unverifiable"}}]
        with mock.patch.object(P, "round0_report", return_value=unverifiable):
            self.assertEqual(P.evidence_gaps(self.board, self.meta(), 0, True),
                             ["s1: checklist driver_wiring is unverifiable"])
            self.assertEqual(P.evidence_gaps(self.board, self.meta(), 0), [])

    def test_findings_in_failed_legacy_or_interrupted_posts_are_never_lost(self):
        self.build()
        failing = dict(self.answer()["checklist"], design_and_counts={
            "status": "fail", "citations": ["spec/PLAN.md:3"]})
        found = self.answer(findings=[finding()], checklist=failing)
        (self.board / "r0").mkdir()  # an old failed run left a post with F1
        for name, body in (("s1.json", found), ("s1.md", "old"), ("s1.meta.json", {
                "failed": True, "attempts": [{}]})):
            (self.board / "r0" / name).write_text(json.dumps(body))
        calls, real = [], C.attempts._write

        def interrupted(path, data, sync=False):  # killed before these metas
            if Path(path).name in ("s2.meta.json", "s3.meta.json"):
                raise KeyboardInterrupt
            return real(path, data, sync)
        replies = {"s2": found, "s3": None}
        fake = self.transport(calls, lambda seat: replies.get(seat, self.answer()))
        (self.board / "statement.md").write_text("No defect found.")
        board = str(self.board)
        with mock.patch.object(C, "run_route", fake):
            with mock.patch.object(C.attempts, "_write", interrupted), \
                    self.assertRaises(KeyboardInterrupt):
                run(["round", board, "0", "--seats", ",".join(SEATS)])
            os.unlink(str(C.attempts.attempt_dir(self.board, "s3", 0) / "s3.md"))  # no outputs
            replies.clear()
            self.assertIsNone(run(["round", board, "0", "--seats", "s2,s3", "--force"])[0])
            self.assertIsNone(run(["ratify", board])[0])
        self.assertEqual(self.verdict()["status_reasons"], ["%s: launches/%s raised finding F1, "
                         "which the canonical round 0 post omits, so it was never examined" % s
                         for s in (("s1", "s1/legacy-round-0"), ("s2", "s2/0000"))])
        for files, bad in (({}, 0), ({"s.md": ""}, 1), ({"s.md": "", "s.meta.json": "{}"}, 0),
                           ({"s.json": "{bad"}, 1)):
            folder = Path(tempfile.mkdtemp(dir=str(self.root)))
            for name, text in files.items():
                (folder / name).write_text(text)
            self.assertEqual(C.attempts.evidence(folder, "s")[1], bad and
                             "a post whose JSON cannot be read" or None, files)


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
