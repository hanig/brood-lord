"""Offline tests for brood-conclave code-audit mode (audit.py and its hooks).

    python3 -m unittest tests.test_conclave_code_audit
"""

import contextlib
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
FIXTURES = ROOT / "tests" / "fixtures" / "completion_audit"
sys.path.insert(0, str(ROOT / "skills" / "brood-conclave" / "scripts"))

import audit  # noqa: E402
import conclave as C  # noqa: E402

SEATS = ["openai", "google", "anthropic", "meta"]


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c",
         "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
        + list(args), check=True, capture_output=True).stdout


def make_repo(root):
    repo = Path(root) / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "assets").mkdir()
    (repo / "src" / "eval.py").write_text("".join(
        "value_%02d = compute_metric(split=%d)\n" % (i, i) for i in range(1, 31)))
    (repo / "src" / "data.py").write_text("def load():\n    return 1\n")
    (repo / "README.md").write_text("Version $Format:%H$\n")
    (repo / ".gitattributes").write_text("src/data.py export-ignore\nREADME.md export-subst\n")
    (repo / "assets" / "logo.png").write_bytes(b"\x89PNG\x00\x01binary")
    (repo / "run.sh").write_text("#!/bin/sh\necho run the evaluation\n")
    (repo / "run.sh").chmod(0o755)
    os.symlink("../../outside", str(repo / "link.py"))
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    return repo


def run(argv):
    out, code = io.StringIO(), None
    with contextlib.redirect_stdout(out), \
            contextlib.redirect_stderr(io.StringIO()):
        try:
            guarded_main(functools.partial(C.main, argv))
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue()


def post(board, k, seat, data=None, failed=False, sub="r%d"):
    folder = Path(board) / (sub % k)
    folder.mkdir(parents=True, exist_ok=True)
    meta = {"seat": seat, "model": "m/" + seat, "harness": "lor"}
    meta.update({"failed": True} if failed else {})
    (folder / (seat + ".meta.json")).write_text(json.dumps(meta))
    if data is not None:
        (folder / (seat + ".json")).write_text(json.dumps(data))
        (folder / (seat + ".md")).write_text(json.dumps(data))


def finding(fid="F1", location="src/eval.py:3-5"):
    return {"id": fid, "title": "test rows leak into scaling",
            "location": location, "symbol": "compute_metric",
            "mechanism": "scaler fit on all rows", "result_impact": "Table 2 AUC is inflated",
            "evidence": "value_03 calls compute_metric(split=3)", "confidence": 80}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self.tmp.name))
        self.repo = make_repo(self.root)
        state = self.root / "state" / "hanig-conclave"
        state.mkdir(parents=True)
        routes = {"openai": ["codex"], "google": ["agy", "opencode"],
                  "anthropic": ["claude", "lor"], "meta": ["pi", "opencode"]}
        (state / "roster.json").write_text(json.dumps({
            "resolved_at": C.utc_now(), "effort": "high", "seats": {
                s: {"model": "family-%s/model-1" % s, "routes": [
                    {"harness": h, "model": "m", "supported": ["high"],
                     "effort": "high"} for h in routes[s]]} for s in SEATS}}))
        self.brief = self.root / "brief.md"
        self.brief.write_text("Headline: Table 2 AUC 0.91 (src/eval.py).")
        patcher = mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")})
        patcher.start()
        os.environ.pop("CONCLAVE_LOR", None)
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.board = self.root / "board"

    def new(self, *extra, board=None):
        return run(["new", str(board or self.board), "--brief",
                    str(self.brief), "--mode", "code-audit", "--repo",
                    str(self.repo), "--no-lor"] + list(extra))

    def meta(self):
        return json.loads((self.board / "board.json").read_text())

    def answer(self, **over):
        challenge = self.meta()["audit"]["read_challenge"]
        line = (self.board / "snapshot" / challenge["path"]).read_text(
        ).split("\n")[challenge["line"] - 1]
        data = {"read_challenge_line": line, "bottom_line": "b",
                "inspected_scope": ["src", "."],
                "uninspected_note": "", "findings": []}
        data.update(over)
        return data

    def votes(self):
        for seat in SEATS:
            post(self.board, 1, seat, {"vote": "approve"}, sub="votes/p%d")

    def seal(self):
        """Record the post checks `round` and `ratify` make."""
        path = self.board / "boundary-state.json"
        done = {c["phase"] for c in (json.loads(path.read_text())["checks"]
                                     if path.exists() else []) if c["ok"]}
        phases = ["round %d post" % k for k in range(3) if (self.board / ("r%d" % k)).is_dir()]
        if (self.board / "votes" / "p1").is_dir():
            phases.append("ratification pass 1 post")
        for phase in phases:
            if phase not in done:
                audit.verify_boundaries(self.board, self.meta(), phase)

    def verdict(self):
        self.seal()
        return audit.compute_verdict(self.board)


class Pinning(Base):
    def test_refusals_leave_no_board(self):
        plain = self.root / "plain"
        plain.mkdir()
        base = ["new", str(self.board), "--brief", str(self.brief)]
        for argv in (base + ["--mode", "code-audit"], base + ["--repo", str(self.repo)],
                     base + ["--mode", "code-audit", "--repo", str(plain)]):
            self.assertEqual(run(argv)[0], 2, argv)
        for extra in (["--allow-dirty"], ["--focus", "nope.py"], ["--ref", "no-such-ref"]):
            self.assertEqual(self.new(*extra)[0], 2, extra)
        self.assertEqual(self.new(board=self.repo / "board")[0], 2)
        (self.repo / "untracked.txt").write_text("x")
        self.assertEqual(self.new()[0], 2)
        self.assertFalse((self.board / "board.json").exists())
        self.assertFalse((self.board / "snapshot").exists())
        self.assertIsNone(run(base + ["--no-lor"])[0])  # general mode: no audit state
        self.assertNotIn("mode", self.meta())
        seats = json.loads((self.board / "roster.json").read_text())["seats"]
        self.assertEqual(seats["google"]["routes"][0]["harness"], "agy")
        self.assertEqual(run(["verdict", str(self.board)])[0], 2)

    def test_snapshot_ignores_export_attributes_and_symlinks(self):
        code, out = self.new()
        self.assertIsNone(code, out)
        meta, snap = self.meta(), self.board / "snapshot"
        commit = git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.assertEqual((meta["mode"], meta["audit"]["commit"], meta["audit"]["head_commit"]),
                         ("code-audit", commit, commit))
        self.assertEqual((snap / "src" / "data.py").read_text(), "def load():\n    return 1\n")
        self.assertEqual((snap / "README.md").read_text(), "Version $Format:%H$\n")
        self.assertFalse(os.path.lexists(str(snap / "link.py")))
        manifest = json.loads((self.board / "manifest.json").read_text())
        for item in manifest["files"]:
            blob = git(self.repo, "cat-file", "blob", "HEAD:" + item["path"])
            self.assertEqual(item["sha256"], hashlib.sha256(blob).hexdigest())
        scope = manifest["scope"]
        self.assertEqual(scope, meta["audit"]["scope"])
        self.assertEqual({x["path"]: x["reason"] for x in scope["excluded"]},
                         {"assets/logo.png": "binary_file", "link.py": "symlink"})
        self.assertEqual(scope["files_total"], scope["files_in_scope"] + len(scope["excluded"]))
        self.assertIn("- `src/eval.py` (30 lines)", (self.board / "repo-manifest.md").read_text())
        seats = json.loads((self.board / "roster.json").read_text())["seats"]
        self.assertEqual({s: [r["harness"] for r in seats[s]["routes"]] for s in SEATS},
                         {"openai": ["codex"], "google": ["opencode"],
                          "anthropic": ["lor"], "meta": ["opencode"]})
        self.assertIn("agy", [x["harness"] for x in seats["google"]["skipped"]])

    def test_focus_keeps_callers_on_disk_but_out_of_scope(self):
        self.assertIsNone(self.new("--focus", "src/eval.py")[0])
        audit_meta = self.meta()["audit"]
        self.assertEqual((audit_meta["scope"]["kind"], audit_meta["scope"]["files_in_scope"],
                          audit_meta["read_challenge"]["path"]), ("focused", 1, "src/eval.py"))
        self.assertIn({"path": "src/data.py", "reason": "outside_focus"},
                      audit_meta["scope"]["excluded"])
        self.assertTrue((self.board / "snapshot" / "src" / "data.py").exists())

    def test_read_challenge_is_hidden_deterministic_and_in_the_packet(self):
        self.assertIsNone(self.new()[0])
        meta = self.meta()
        challenge = meta["audit"]["read_challenge"]
        line = self.answer()["read_challenge_line"].strip()
        self.assertEqual(set(challenge), {"path", "line", "expected_sha256"})
        self.assertNotIn(line, (self.board / "board.json").read_text())
        files = json.loads((self.board / "manifest.json").read_text())["files"]
        self.assertEqual(audit.choose_challenge(self.board / "snapshot", files, meta["id"],
            meta["audit"]["tree_sha"]), challenge)
        self.assertFalse(audit.challenge_passed(challenge, line + "x"))
        self.assertIsNone(run(["round", str(self.board), "0", "--dry-run"])[0])
        packet = (self.board / "r0" / "packets" / "openai.md").read_text()
        self.assertIn("Read file `%s` at line %d inside the snapshot"
                      % (challenge["path"], challenge["line"]), packet)
        self.assertIn(str(self.board / "snapshot"), packet)
        self.assertIn("ONLY critical bugs", packet)
        self.assertNotIn(line, packet)
        (self.root / "l.py").write_bytes(b"# coding: latin-1\ns = '\xe9'\n")
        self.assertEqual(audit.choose_challenge(self.root, [{"path": "l.py", "in_scope": True}],
                                                "b", "t")["line"], 1)


class Boundaries(Base):
    def round0(self, action=None):
        calls, answer = [], self.answer()

        def fake(seat_key, seat, packet, images, out_dir, *args, **kw):
            calls.append((packet, kw.get("attachments")))
            if action and seat_key == "meta":
                action()
            post(self.board, 0, seat_key, answer)
            return {"seat": seat_key, "attempts": [], "harness": "lor",
                    "route_model": "m", "effort": "high", "seconds": 0, "urls": 1, "json_ok": True}
        with mock.patch.object(C, "run_seat", fake):
            code = run(["round", str(self.board), "0"])[0]
        for seat in SEATS:  # so the next round reruns every seat
            (self.board / "r0" / (seat + ".md")).unlink()
        return code, calls

    def state(self):
        return json.loads((self.board / "boundary-state.json").read_text())

    def test_honest_round_passes_and_seat_writes_fail_loudly(self):
        self.assertIsNone(self.new()[0])
        code, calls = self.round0()
        self.assertIsNone(code)
        self.assertEqual([c["ok"] for c in self.state()["checks"]], [True, True])
        for packet, attachments in calls:
            self.assertIn("read_challenge_line", packet)
            self.assertIn(str(self.board / "snapshot"), attachments)
            self.assertIn(str(self.board / "repo-manifest.md"), attachments)
        target = self.board / "snapshot" / "src" / "eval.py"
        original = target.read_bytes()

        def tamper():
            target.chmod(0o644)
            target.write_text("tampered\n")
        cases = [tamper, lambda: (self.board / "snapshot" / "new.py").write_text("x"),
                 lambda: (self.repo / "scratch.py").write_text("x"),
                 lambda: git(self.repo, "commit", "-q", "--allow-empty", "-m", "x")]
        for action in cases:
            self.assertEqual(self.round0(action)[0], 4)
            self.assertFalse(self.state()["snapshot_verified"])
            for path in (self.board / "snapshot" / "new.py", self.repo / "scratch.py"):
                if path.exists():
                    path.unlink()
            target.write_bytes(original)
        problems = [p for v in json.loads((self.board / "boundary-violations.json").read_text())
            for p in v["problems"]]
        for expected in ("modified: src/eval.py", "added: new.py",
                         "repo worktree is dirty", "repo HEAD moved from pinned"):
            self.assertTrue(any(p.startswith(expected) for p in problems), expected)
        verdict = audit.compute_verdict(self.board)
        self.assertEqual(verdict["status"], "incomplete")
        self.assertFalse(verdict["snapshot_verified"])
        with self.assertRaisesRegex(audit.AuditError, "moved from pinned head"):
            audit.verify_boundaries(self.board, self.meta(), "ratify pre")  # between phases


class Verdicts(Base):
    def setUp(self):
        super().setUp()
        code, out = self.new()
        self.assertIsNone(code, out)

    def digest(self):
        return run(["digest", str(self.board), "0"])[1]

    def crux(self, stances, cruxes=None, triage=None):
        body = {"round": 1, "cruxes": cruxes or [{"id": "C1", "statement": "F1 is real",
            "origin_finding_ids": ["openai:F1"]}]}
        if triage is not None:
            body["triage_dismissed"] = triage
        (self.board / "r1-cruxes.json").write_text(json.dumps(body))
        for seat, stance in zip(SEATS, stances):
            evidence = "src/eval.py:4 uses train only" \
                if stance == "disagree" else ""
            post(self.board, 1, seat, {"positions": [
                {"crux": "C1", "stance": stance, "confidence": 80, "counter_evidence": evidence}]})

    def with_finding(self):
        post(self.board, 0, "openai", self.answer(findings=[finding()]))
        for seat in SEATS[1:]:
            post(self.board, 0, seat, self.answer())

    def test_fast_path_clean_and_tamper_evidence(self):
        for seat in SEATS:
            post(self.board, 0, seat, self.answer())
        self.assertIn("FAST_PATH_ELIGIBLE: all 4 seats passed", self.digest())
        self.assertEqual(self.verdict()["incomplete_reasons"],
                         ["ratification: no ratification pass"])
        self.votes()
        unchecked = audit.compute_verdict(self.board)
        self.assertEqual(unchecked["incomplete_reasons"], [
            "snapshot not verified: no passing boundary check after ratification pass 1"])
        self.seal()
        for command in ("tally", "export", "verdict"):  # each writes the verdict
            (self.board / audit.VERDICT_NAME).unlink(missing_ok=True)
            self.assertIn("audit verdict: clean", run([command, str(self.board)])[1], command)
        verdict = json.loads((self.board / audit.VERDICT_NAME).read_text())
        self.assertEqual(verdict["status"], "clean")
        self.assertEqual(audit.validate_verdict(verdict), [])
        self.assertEqual(verdict, audit.compute_verdict(self.board))
        self.assertIn("boundary-state.json", verdict["derived_from"])
        self.assertIsNone(run(["verdict", str(self.board), "--verify"])[0])
        post(self.board, 0, "meta", self.answer(findings=[finding()]))
        code, out = run(["verdict", str(self.board), "--verify"])
        self.assertEqual(code, 1)
        self.assertIn("derived_from r0/meta.json changed", out)

    def test_fast_path_needs_every_seat_valid(self):
        for over in ({"read_challenge_line": "wrong"}, {"inspected_scope": ["src/", "missing.py"]},
                     {"inspected_scope": []}, {"inspected_scope": ["src/eval.py"]},
                     {"uninspected_note": "skip"},
                     {"findings": [finding()]}):
            for seat in SEATS:
                post(self.board, 0, seat, self.answer(**over if seat == "google" else {}))
            self.votes()
            self.assertIn("FAST_PATH_NOT_ELIGIBLE", self.digest(), over)
            self.assertEqual(self.verdict()["status"], "incomplete", over)
        post(self.board, 0, "google", failed=True)
        self.assertIn("FAST_PATH_NOT_ELIGIBLE", self.digest())
        self.assertEqual(self.verdict()["roster"][1]["status"], "failed")

    def test_dispositions(self):
        self.with_finding()
        self.assertIn("openai:F1", self.digest())
        for stances, status, reason in ((["agree"] * 3 + ["disagree"], "critical_bugs_found",
                 "panel_confirmed_3_of_4"),
                (["agree"] * 2 + ["disagree"] * 2, "unresolved_dispute",
                 "panel_split_2_agree_2_disagree_0_uncertain_of_4"),
                (["disagree"] * 3 + ["agree"], "clean", "panel_dismissed_3_of_4")):
            self.crux(stances)
            self.votes()
            verdict = self.verdict()
            self.assertEqual(verdict["status"], status, verdict["incomplete_reasons"])
            bug = (verdict["confirmed_bugs"] + verdict["disputed_bugs"] +
                   verdict["dismissed_bugs"])[0]
            self.assertEqual((bug["disposition_reason"], bug["location"]),
                             (reason, "src/eval.py:3-5"))
            self.assertEqual(audit.validate_verdict(verdict, self.board), [])
            golden = json.loads((FIXTURES / (status + ".json")).read_text())
            shown = (golden["confirmed_bugs"] + golden["disputed_bugs"] + [bug])[0]
            self.assertEqual([list(x) for x in (golden, golden["roster"][0], golden["scope"], shown)],
                [list(x) for x in (verdict, verdict["roster"][0], verdict["scope"], bug)])
        for seat in SEATS[:3]:  # a dismissal needs counter-evidence
            post(self.board, 1, seat, {"positions": [
                {"crux": "C1", "stance": "disagree", "confidence": 90, "reason": "no"}]})
        self.assertEqual(self.verdict()["status"], "unresolved_dispute")
        post(self.board, 0, "google", self.answer(findings=[finding("F9")]))
        self.crux(["disagree"] * 3 + ["agree"], triage=[
            {"origin_finding_id": "google:F9", "reason": "duplicate of C1"}])
        verdict = self.verdict()
        self.assertEqual(verdict["status"], "clean")
        self.assertEqual(verdict["dismissed_bugs"][-1]["crux_id"], "T1")

    def test_incomplete_reasons(self):
        self.with_finding()
        reasons = self.verdict()["incomplete_reasons"]
        self.assertIn("round 0 reported 1 findings but no cross-examination round ran", reasons)
        self.assertIn("finding openai:F1 is in no crux and not triaged", reasons)
        self.crux(["agree"] * 4, cruxes=[{"id": "C1", "origin_finding_ids": [
            "openai:F1", "anthropic:F7"]}])
        self.votes()
        verdict = self.verdict()
        self.assertEqual(verdict["incomplete_reasons"], [
            "crux C1 cites unknown findings: anthropic:F7"])
        self.assertEqual(verdict["confirmed_bugs"][0]["origin_finding_ids"], ["openai:F1"])
        post(self.board, 0, "openai", self.answer(findings=[
            finding(location="src/eval.py:29-31")]))
        self.assertTrue(any("outside the file's 30 lines" in r
                            for r in self.verdict()["incomplete_reasons"]))
        self.assertEqual(audit.location_problem("a:12", {"a:12": {"lines": 2}}), "")
        post(self.board, 0, "openai", self.answer(findings=[finding()]))
        self.crux(["agree"] * 4)
        post(self.board, 1, "meta", {"vote": "object"}, sub="votes/p%d")
        verdict = self.verdict()
        self.assertEqual(verdict["incomplete_reasons"], ["ratification: pass 1: meta is object"])
        self.assertEqual(len(verdict["confirmed_bugs"]), 1)
        self.assertEqual(audit.validate_verdict(verdict), [])
        meta = self.meta()
        meta["seats"] = SEATS[:3]
        (self.board / "board.json").write_text(json.dumps(meta))
        self.assertIn("board has 3 seats", self.verdict()["incomplete_reasons"][0])

    def test_cross_exam_new_findings_must_be_resolved(self):
        self.with_finding()
        self.crux(["agree"] * 4)
        vote, n1 = {"crux": "C1", "stance": "agree", "confidence": 80}, "r1:google:N1"
        post(self.board, 1, "google", {"positions": [vote], "new_findings": [finding("N1")]})
        post(self.board, 1, "openai", {"positions": [vote], "new_findings": [{"id": "N2"}]})
        self.votes()
        reasons = self.verdict()["incomplete_reasons"]
        self.assertIn("openai: round 1 finding N2: missing title", reasons)
        self.assertIn("finding %s is in no crux and not triaged" % n1, reasons)
        post(self.board, 1, "openai", {"positions": [vote]})
        r2 = self.board / "r2-cruxes.json"  # triage needs no round 2 vote
        r2.write_text(json.dumps({"triage_dismissed": [{"origin_finding_id": n1, "reason": "x"}]}))
        verdict = self.verdict()
        self.assertEqual((verdict["status"], verdict["dismissed_bugs"][0]["origin_finding_ids"]),
                         ("critical_bugs_found", [n1]), verdict["incomplete_reasons"])
        self.assertIn("r2-cruxes.json", verdict["derived_from"])
        r2.write_text(json.dumps({"cruxes": [{"id": "C2", "origin_finding_ids": [n1]}]}))
        for seat in SEATS:
            post(self.board, 2, seat, {"positions": [dict(vote, crux="C2")]})
        verdict = self.verdict()
        self.assertIn("ratification: pass 1 predates round 2", verdict["incomplete_reasons"])
        self.assertFalse(verdict["ratification"]["ratified"])
        self.assertEqual([b["crux_id"] for b in verdict["confirmed_bugs"]], ["C1", "C2"])
        self.assertEqual(audit.validate_verdict(verdict, self.board), [])
        (self.board / "r1-cruxes.json").write_text(json.dumps({"cruxes": [  # same-round citations
            {"id": "C1", "origin_finding_ids": ["openai:F1", n1]}],
            "triage_dismissed": [{"origin_finding_id": n1, "reason": "x"}]}))
        reasons = self.verdict()["incomplete_reasons"]
        self.assertIn("crux C1 cites unknown findings: " + n1, reasons)
        self.assertIn("triage entry 1 needs a known finding and a reason", reasons)

class Fixtures(unittest.TestCase):
    def load(self, name):
        return json.loads((FIXTURES / (name + ".json")).read_text())

    def test_goldens_validate_and_match_their_status(self):
        for name in ("clean", "critical_bugs_found", "unresolved_dispute", "incomplete", "focused"):
            verdict = self.load(name)
            self.assertEqual(audit.validate_verdict(verdict), [], name)
            self.assertEqual((verdict["status"], verdict["scope"]["kind"]),
                             ("clean", "focused") if name == "focused" else (name, "full"))
        self.assertEqual(len(self.load("unresolved_dispute")[
            "disputed_bugs"][0]["votes"]["agree"]), 2)

    def test_inconsistent_verdicts_are_rejected(self):
        bug = self.load("critical_bugs_found")["confirmed_bugs"][0]
        for change in (lambda v: v["ratification"].update(ratified=False),
                lambda v: v["disputed_bugs"].append(bug),
                lambda v: v.update(snapshot_verified=False), lambda v: v.update(commit="abc"),
                lambda v: v["roster"].pop(),
                lambda v: v["roster"][0].update(read_challenge_passed=False),
                lambda v: v.update(incomplete_reasons=["x"]),
                lambda v: v["dismissed_bugs"].append(dict(bug, crux_id="")),
                lambda v: v["dismissed_bugs"].append(dict(bug, origin_finding_ids=[]))):
            verdict = self.load("clean")
            change(verdict)
            self.assertTrue(audit.validate_verdict(verdict))
        incomplete = self.load("incomplete")
        incomplete["incomplete_reasons"] = []
        self.assertTrue(audit.validate_verdict(incomplete))


if __name__ == "__main__":
    guarded_main(unittest.main)
