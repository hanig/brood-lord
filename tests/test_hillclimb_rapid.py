"""brood-hillclimb rapid loop: editable fence, screen ledger, sealed Bonferroni confirmation."""
import contextlib
import importlib.util
import io
import itertools
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from fractions import Fraction
from pathlib import Path

from tests.watchdog_guard import guarded_main

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "brood-hillclimb"


def _load(name):
    spec = importlib.util.spec_from_file_location("_rapid_test_" + name, SKILL / "scripts" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rapid = _load("rapid")
fence = _load("screen_fence")
hc = rapid.hc
QS = hc.BENCHMARK_QUESTIONS
A, B = [10, 10.4, 10.1, 10.3, 10.2], [20, 21, 20.5, 22, 20.7]  # complete separation: p = 1/126
A63, B63 = [1, 1.1, 1.2, 1.3, 5.5], [5, 6, 7, 8, 9]  # one rank swap: p = 1/63
GIT = shutil.which("git")


def alt(a, b):
    return [{"arm": arm, "value": v} for pair in zip(a, b) for arm, v in zip("AB", pair)]


def git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "-c", "commit.gpgsign=false"] + list(args), check=True, env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode().strip()


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp, self.out = Path(os.path.realpath(temp.name)), []
        if hc.worktree_of(temp.name):
            self.skipTest("temporary directory is inside a Git worktree")
        self.state, self.hstate = str(self.tmp / "s"), str(self.tmp / "h")
        self.harness = self.tmp / "eval.py"
        self.harness.write_text("frozen v1")

    def cli(self, *argv):
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                return guarded_main(lambda: rapid.main(list(argv) + ["--state-dir", self.state]))
        finally:
            self.out.append(buf.getvalue())

    def last(self):
        return json.loads(self.out[-1])

    def init(self, *extra, harness=None, editable=("train.py",)):
        return self.cli("init", "--harness", *(harness or [str(self.harness)]), "--editable", *editable,
                        "--metric", "qps", "--direction", "higher", "--min-effect", "1", "--budget-seconds", "300",
                        "--max-attempts", "60", *extra)

    def screen(self, ident, value, *extra, duration="290"):
        return self.cli("record-screen", "--attempt-id", ident, "--commit", "c" + ident, "--value", str(value),
                        "--duration-s", duration, *extra)

    def write(self, name, data):
        (self.tmp / name).write_text(json.dumps(data))
        return str(self.tmp / name)

    def ledger(self):
        return (Path(self.state) / "screen.jsonl").read_bytes()


class TestUntouchedV1(unittest.TestCase):
    def test_hillclimb_suite_still_passes_and_files_are_unchanged(self):
        proc = subprocess.run([sys.executable, "-m", "unittest", "-q", "tests.test_hillclimb"], cwd=str(ROOT),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        if GIT and (ROOT / ".git").exists():
            frozen = ["skills/brood-hillclimb/scripts/hillclimb.py", "tests/test_hillclimb.py"]
            self.assertEqual(subprocess.run(["git", "-C", str(ROOT), "diff", "--quiet", "HEAD", "--"] + frozen).returncode, 0)

    def test_no_forbidden_word_anywhere_in_the_skill(self):
        corpus = "".join(p.read_text() for p in SKILL.rglob("*") if p.is_file() and p.suffix in (".py", ".md"))
        self.assertNotIn("significant", corpus.lower())
        self.assertIn("scripts/rapid.py", (SKILL / "SKILL.md").read_text())
        self.assertLessEqual(len((SKILL / "SKILL.md").read_text().splitlines()), 120)


class TestStateAndLedger(Base):
    def test_state_inside_a_worktree_is_refused(self):
        (self.tmp / "repo" / ".git").mkdir(parents=True)
        (self.tmp / "repo" / "a").mkdir()
        (self.tmp / "link").symlink_to(self.tmp / "repo" / "a")  # only the resolved path shows .git
        for self.state in (str(self.tmp / "repo" / "a" / "s"), str(self.tmp / "link")):
            self.assertEqual((self.init(), "inside the Git worktree" in self.out[-1]), (2, True))
        self.assertEqual(list((self.tmp / "repo" / "a").iterdir()), [])

    def test_n_min_and_runs_per_arm_floor(self):
        self.assertEqual([rapid.n_min(k) for k in range(1, 24)], [5] * 6 + [6] * 17)
        self.assertEqual(rapid.n_min(24), 7)
        for k in range(1, 40):
            n = rapid.n_min(k)
            self.assertLess(Fraction(2, __import__("math").comb(2 * n, n)), Fraction(1, 20 * k))
            self.assertFalse(n > 5 and Fraction(2, __import__("math").comb(2 * n - 2, n - 1)) < Fraction(1, 20 * k))
        self.assertEqual((self.init("--confirm-slots", "7", "--runs-per-arm", "5"), "below n_min" in self.out[-1]), (2, True))
        self.assertEqual(self.init("--confirm-slots", "7"), 0)
        lock = json.loads((Path(self.state) / "campaign.lock.json").read_text())
        self.assertEqual((lock["schema"], lock["confirm_slots"], lock["runs_per_arm"]), ("brood_hillclimb_rapid.v1", 7, 6))

    def test_lock_is_write_once_and_k_never_decreases(self):
        self.assertEqual(self.init(), 0)
        self.assertEqual((self.init(), self.last().get("noop")), (0, True))
        self.assertEqual((self.init("--confirm-slots", "4"), "never decrease" in self.out[-1]), (2, True))
        self.assertEqual((self.init("--max-attempts", "9"), "write-once" in self.out[-1]), (2, True))
        self.assertEqual(self.init("--confirm-slots", "8"), 0)
        self.assertEqual(self.cli("summary", "--json"), 0)
        self.assertEqual(self.last()["confirm_slots"]["K"], 8)
        self.assertEqual(self.last()["confirm_slots"]["runs_required"], 6)
        self.assertEqual(self.init("--confirm-slots", "6"), 2)
        self.harness.write_text("frozen v2")
        self.assertEqual((self.init("--confirm-slots", "8"), "files" in self.out[-1]), (2, True))

    def test_fixed_budget_screens_write_no_decision_rows_and_no_p_values(self):
        self.assertEqual(self.init("--max-attempts", "60"), 0)
        self.assertEqual(self.screen("b0", 100, "--baseline-values-json", self.write("base.json", [99, 100, 101, 100.5, 99.5])), 0)
        rng, value = random.Random(20261128), 100.0
        for i in range(1, 50):
            value += rng.choice([-3, -0.2, 0.1, 4])
            self.assertEqual(self.screen("a%d" % i, value, duration="400" if i == 7 else "290"), 0)
        self.assertFalse(os.path.exists(self.hstate))
        self.assertEqual(self.cli("summary", "--json"), 0)
        report = self.last()
        self.assertEqual((report["attempts"], len(report["progress"]), report["remaining_attempts"]), (50, 50, 10))
        self.assertEqual(report["progress"][7]["status"], "timeout")
        self.assertTrue({"advance", "flat", "regress"} <= {c["status"] for c in report["progress"]})
        best = [c["best_so_far"] for c in report["progress"] if c["best_so_far"] is not None]
        self.assertEqual(best, sorted(best))
        self.assertEqual(report["best_candidate"]["value"], best[-1])
        text = (self.ledger().decode() + json.dumps(report) + "".join(self.out)).lower()
        for banned in ("significant", "p_value", "p-value", "rank_sum", "_p\"", "pvalue"):
            self.assertNotIn(banned, text)
        self.assertEqual(self.cli("verify"), 0)

    def test_crash_streak_halts_and_a_measured_screen_resets_it(self):
        self.init("--max-consecutive-crashes", "3")
        crash = lambda i: self.cli("record-crash", "--attempt-id", i, "--commit", "c", "--reason", "oom")  # noqa: E731
        self.assertEqual([crash("x1"), crash("x2"), self.screen("s1", 5), crash("x3"), crash("x4")], [0] * 5)
        self.assertIsNone(self.last()["halt"])
        self.assertEqual((crash("x5"), self.last()["halt"]), (0, "HALTED_CRASH_STREAK"))
        self.assertEqual((self.screen("s2", 6), "HALTED_CRASH_STREAK" in self.out[-1]), (2, True))

    def test_budget_exhaustion_halts(self):
        self.init("--max-attempts", "3")
        self.assertEqual([self.screen(i, 1) for i in "abc"], [0, 0, 0])
        self.assertEqual(self.last()["halt"], "BUDGET_EXHAUSTED")
        self.assertEqual((self.screen("d", 1), "BUDGET_EXHAUSTED" in self.out[-1]), (2, True))

    def test_a_lost_halt_event_still_halts(self):
        self.init("--max-attempts", "1")
        with unittest.mock.patch.object(rapid, "maybe_halt", side_effect=OSError("crash before the halt event")):
            self.assertEqual(self.screen("a", 1), 2)
        self.assertNotIn(b'"halt"', self.ledger())
        self.assertEqual((self.screen("a", 1), self.last()["replayed"]), (0, True))
        self.assertEqual((self.screen("b", 1), "BUDGET_EXHAUSTED" in self.out[-1]), (2, True))
        self.assertEqual(self.cli("summary", "--json"), 0)
        self.assertEqual(self.last()["halt"], "BUDGET_EXHAUSTED")

    def test_intent_key_replay_is_a_noop_and_conflict_exits_2(self):
        self.init()
        self.assertEqual(self.screen("a", 10, "--intent-key", "k1"), 0)
        before = self.ledger()
        self.assertEqual((self.screen("a", 10, "--intent-key", "k1"), self.last()["replayed"]), (0, True))
        self.assertEqual(self.ledger(), before)
        self.assertEqual((self.screen("a", 11, "--intent-key", "k1"), "different payload" in self.out[-1]), (2, True))
        self.assertEqual((self.screen("a", 10, "--intent-key", "k2"), "already recorded" in self.out[-1]), (2, True))
        self.assertEqual(self.ledger(), before)

    def test_torn_tail_recovers_and_prefix_tampering_is_refused(self):
        self.init()
        for i in range(3):
            self.screen("a%d" % i, 10 + i)
        path, good = Path(self.state) / "screen.jsonl", self.ledger()
        path.write_bytes(good + b'{"chain":"ab')  # crash mid-append
        self.assertEqual([self.cli("verify"), self.screen("a9", 1)], [1, 2])
        self.assertEqual(self.cli("recover"), 0)
        self.assertEqual((self.last()["removed_bytes"], self.ledger()), (12, good))
        self.assertEqual([self.cli("verify"), self.screen("a3", 14)], [0, 0])
        good = self.ledger()
        state = (Path(self.state) / "screen.state.json").read_bytes()
        line, _ = rapid.event_line(5, "screen", {"forged": True}, "0" * 64)  # complete line, wrong chain
        path.write_bytes(good + line.encode())
        self.assertEqual((self.cli("recover"), "fails the chain" in self.out[-1]), (2, True))
        path.write_bytes(good.replace(b'"value":11.0', b'"value":91.0', 1))
        self.assertEqual([self.cli("verify"), self.cli("recover"), self.screen("a8", 1)], [1, 2, 2])
        path.write_bytes(good)
        (Path(self.state) / "screen.state.json").write_bytes(state)
        self.assertEqual(self.cli("verify"), 0)
        lock = Path(self.state) / "campaign.lock.json"
        lock.write_text(lock.read_text().replace('"min_effect": 1.0', '"min_effect": 0.0'))
        self.assertEqual(self.cli("verify"), 1)


@unittest.skipUnless(GIT, "git is required for the fence fixtures")
class TestFence(Base):
    def repo(self, base_arg=None):
        repo = self.tmp / ("repo%d" % len(self.out))
        (repo / "harness").mkdir(parents=True)
        git(repo, "init", "-q")
        for name, text in (("harness/eval.py", "score"), ("harness/split.txt", "ids"), ("train.py", "lr=1"),
                           ("other.py", "x"), (".gitignore", "*.log\n")):
            (repo / name).write_text(text)
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "base")
        self.repo_dir, self.base = repo, git(repo, "rev-parse", "HEAD")
        self.state = str(self.tmp / ("s%d" % len(self.out)))
        harness = [str(repo / "harness" / "eval.py"), str(repo / "harness" / "split.txt")]
        self.assertEqual(self.init("--repo-dir", str(repo), "--base-commit", base_arg or self.base, harness=harness), 0)
        return repo

    def fence_kinds(self):
        code = self.cli("check-fence", "--repo-dir", str(self.repo_dir))
        report = self.last()
        return code, sorted((v["path"], v["kind"]) for v in report["violations"]), report

    def test_allowed_edit_passes_and_ignored_by_tracked_rules_is_fine(self):
        repo = self.repo()
        (repo / "train.py").write_text("lr=2")
        (repo / "run.log").write_text("ignored by the tracked .gitignore")
        self.assertEqual(self.fence_kinds()[:2], (0, []))
        git(repo, "commit", "-qam", "attempt")
        self.assertEqual(self.fence_kinds()[:2], (0, []))

    def test_unstaged_restoration_to_the_base_is_clean(self):
        repo = self.repo()
        (repo / "other.py").write_text("y")
        git(repo, "commit", "-qam", "drifted")
        self.assertEqual(self.fence_kinds()[0], 2)
        (repo / "other.py").write_text("x")  # worktree matches the pinned base again, unstaged
        self.assertEqual(self.fence_kinds()[:2], (0, []))
        git(repo, "add", "other.py")
        self.assertEqual(self.fence_kinds()[:2], (0, []))

    def test_a_tracked_unchanged_symlink_out_of_the_allowlist_is_caught(self):
        outside = self.tmp / "outside.txt"
        outside.write_text("data")
        repo = self.tmp / "symrepo"
        (repo / "harness").mkdir(parents=True)
        git(repo, "init", "-q")
        (repo / "harness" / "eval.py").write_text("score")
        (repo / "train.py").symlink_to(outside)
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "base")
        report = fence.inspect(str(repo), ["train.py"], [str(repo / "harness" / "eval.py")])
        self.assertEqual([(v["path"], v["kind"]) for v in report["violations"]], [("train.py", "symlink_target")])

    def test_tricks_outside_the_allowlist_are_caught(self):
        cases = (
            ("harness edit", lambda r: (r / "harness" / "eval.py").write_text("cheat"), ("harness/eval.py", "modified")),
            ("other edit", lambda r: (r / "other.py").write_text("y"), ("other.py", "modified")),
            ("committed edit", lambda r: ((r / "other.py").write_text("y"), git(r, "commit", "-qam", "x")),
             ("other.py", "modified")),
            ("untracked", lambda r: (r / "evil.py").write_text("z"), ("evil.py", "untracked")),
            ("hidden by info/exclude", lambda r: ((r / ".git" / "info").mkdir(exist_ok=True),
                                                  (r / ".git" / "info" / "exclude").write_text("evil.py\n"),
                                                  (r / "evil.py").write_text("z")), ("evil.py", "untracked")),
            ("new ignore rule", lambda r: (r / "harness" / ".gitignore").write_text("*\n"),
             ("harness/.gitignore", "ignore_rules")),
            ("rename", lambda r: git(r, "mv", "other.py", "moved.py"), ("moved.py", "renamed")),
            ("mode change", lambda r: os.chmod(str(r / "other.py"), 0o755), ("other.py", "mode_changed")),
            ("symlink to harness", lambda r: ((r / "train.py").unlink(), (r / "train.py").symlink_to("harness/eval.py")),
             ("train.py", "harness_path")),
            ("symlink outside", lambda r: ((r / "train.py").unlink(), (r / "train.py").symlink_to(self.tmp / "x")),
             ("train.py", "symlink_target")),
        )
        for name, mutate, expected in cases:
            with self.subTest(case=name):
                mutate(self.repo())
                code, kinds, _report = self.fence_kinds()
                self.assertEqual(code, 2)
                self.assertIn(expected, kinds)

    def test_index_only_removal_is_not_a_violation_but_a_disk_change_is(self):
        repo = self.repo()
        git(repo, "rm", "-q", "--cached", "other.py")  # index drops it; the file on disk still matches the base
        self.assertTrue((repo / "other.py").exists())
        self.assertEqual(self.fence_kinds()[:2], (0, []))
        loose = sorted(p for p in (repo / ".git" / "objects").rglob("*") if p.is_file())
        (repo / "other.py").write_text("y")
        self.assertEqual(self.fence_kinds()[:2], (2, [("other.py", "modified")]))
        self.assertEqual(sorted(p for p in (repo / ".git" / "objects").rglob("*") if p.is_file()), loose)
        (repo / "other.py").unlink()
        self.assertEqual(self.fence_kinds()[:2], (2, [("other.py", "deleted")]))
        repo = self.repo()
        (repo / "other.py").unlink()  # still in the real index, gone from disk
        self.assertEqual(self.fence_kinds()[:2], (2, [("other.py", "deleted")]))

    def test_base_commit_is_pinned_to_a_sha_at_init(self):
        repo = self.repo(base_arg="HEAD")
        lock = json.loads((Path(self.state) / "campaign.lock.json").read_text())
        self.assertEqual(lock["base_commit"], self.base)
        self.assertRegex(lock["base_commit"], "^[0-9a-f]{40}$")
        (repo / "other.py").write_text("y")
        git(repo, "commit", "-qam", "advance the branch past the pinned base")
        self.assertEqual(self.fence_kinds()[:2], (2, [("other.py", "modified")]))
        moved = self.cli("check-fence", "--repo-dir", str(repo), "--base-commit", "HEAD")
        self.assertEqual((moved, "pinned" in self.out[-1]), (2, True))
        self.assertEqual(self.cli("check-fence", "--repo-dir", str(repo), "--base-commit", self.base.upper()), 2)
        self.assertEqual(self.last()["base_commit"], self.base)
        for self.state, ref in ((str(self.tmp / "nr1"), "HEAD"), (str(self.tmp / "nr2"), "main"),
                                (str(self.tmp / "nr3"), self.base[:12])):
            self.assertEqual((self.init("--base-commit", ref), "40-hex" in self.out[-1]), (2, True))
            self.assertFalse((Path(self.state) / "campaign.lock.json").exists())
        self.state = str(self.tmp / "nr4")
        self.assertEqual(self.init("--base-commit", self.base.upper()), 0)
        lock = json.loads((Path(self.state) / "campaign.lock.json").read_text())
        self.assertEqual(lock["base_commit"], self.base)
        self.state = str(self.tmp / "nr5")
        self.assertEqual((self.init("--repo-dir", str(repo), "--base-commit", "no-such-ref"), "does not name" in self.out[-1]),
                         (2, True))

    def test_allowlist_validation_refuses_harness_overlap(self):
        repo = self.repo()
        (repo / "link.py").symlink_to("harness/eval.py")
        harness = [str(repo / "harness" / "eval.py")]
        for bad, why in (("/abs.py", "absolute"), ("../x.py", ".."), ("harness/*", "covers frozen harness"),
                         ("harness/", "covers frozen harness"), ("link.py", "resolves to frozen harness"),
                         ("./train.py", "normalized"), (".gitignore", "ignore rules"), (".git/config", "Git metadata")):
            with self.subTest(entry=bad):
                with self.assertRaises(fence.FenceError) as ctx:
                    fence.validate([bad], harness, str(repo))
                self.assertIn(why, str(ctx.exception))
        self.assertEqual(fence.validate(["train.py", "src/"], harness, str(repo)), ("src/", "train.py"))

    def test_fence_cli_and_harness_drift(self):
        repo = self.repo()
        argv = ["--repo-dir", str(repo), "--editable", "train.py", "--harness", str(repo / "harness" / "eval.py")]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(guarded_main(lambda: fence.main(argv)), 0)
        (repo / "harness" / "eval.py").write_text("cheat")
        with contextlib.redirect_stdout(buf):
            self.assertEqual(guarded_main(lambda: fence.main(argv)), 2)
        code, _kinds, report = self.fence_kinds()
        self.assertEqual((code, report["harness_drift"]), (2, [str(repo / "harness" / "eval.py") + " changed"]))

    def test_repeat_fence_violation_halts_the_campaign(self):
        repo = self.repo()
        (repo / "train.py").write_text("lr=2")
        self.assertEqual(self.screen("ok", 10, "--repo-dir", str(repo)), 0)
        (repo / "other.py").write_text("y")
        self.assertEqual(self.screen("v1", 99, "--repo-dir", str(repo)), 2)
        self.assertEqual((self.last()["event"]["record"]["status"], self.last()["halt"]), ("fence_violation", None))
        self.assertEqual(self.screen("v2", 99, "--repo-dir", str(repo)), 2)
        self.assertEqual(self.last()["halt"], "HALTED_FENCE_VIOLATION")
        (repo / "other.py").write_text("x")
        self.assertEqual((self.screen("v3", 1, "--repo-dir", str(repo)), "HALTED_FENCE_VIOLATION" in self.out[-1]), (2, True))
        seal = self.cli("seal", "--batch-id", "b", "--finalists-json", self.write("f.json", [dict(
            id="f", commit="c", baseline_commit="b", hypothesis="h", expected_limiter="l")]),
            "--holdout-id", "h", "--holdout-sha256", "0" * 64)
        self.assertEqual(seal, 2)


class TestConfirmation(Base):
    def finalists(self, *ids, **extra):
        return self.write("f-%s.json" % "-".join(ids), [dict(id=i, commit="c" + i, baseline_commit="base",
                                                            hypothesis="faster " + i, expected_limiter="memory", **extra)
                                                       for i in ids])

    def seal(self, batch, *ids, holdout="0" * 64, holdout_id="holdout-1", **extra):
        return self.cli("seal", "--batch-id", batch, "--finalists-json", self.finalists(*ids, **extra),
                        "--holdout-id", holdout_id, "--holdout-sha256", holdout)

    def hcli(self, *argv):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return guarded_main(lambda: hc.main(list(argv)))

    def begun(self):
        return [e for e in map(json.loads, self.ledger().splitlines()) if e["kind"] == "confirm_begin"]

    def confirm(self, batch, ident, runs, *extra, hstate=None):
        return self.cli("confirm-promote", "--batch-id", batch, "--finalist-id", ident,
                        "--hillclimb-state-dir", hstate or self.hstate, "--runs-json", self.write("runs.json", runs),
                        "--checklist-json", self.write("check.json", dict({q: "evidence" for q in QS}, errors=0)),
                        "--guardrails-json", self.write("g.json", {"p99": 40}), *extra)

    def decisions(self, hstate=None):
        return [(r["id"], r["verdict"], r["reasons"]) for kind, r in hc.read_log(hstate or self.hstate)[2]
                if kind == "decision"]

    def test_bonferroni_slot_blocks_keep_between_one_hundredth_and_one_twentieth(self):
        self.assertEqual((hc.rank_sum_p(A63, B63), hc.rank_sum_p(A, B)), (Fraction(1, 63), Fraction(1, 126)))
        self.assertEqual(self.init("--guardrail", "p99:<=:50"), 0)
        for i in range(50):
            self.screen("a%d" % i, 100 + i % 7)
        self.assertFalse(os.path.exists(self.hstate))
        self.assertEqual((self.cli("confirm-promote", "--batch-id", "b1", "--finalist-id", "f1", "--hillclimb-state-dir",
                                   self.hstate, "--runs-json", self.write("r.json", alt(A, B)), "--checklist-json",
                                   self.write("c.json", {q: "e" for q in QS})), "not in a sealed batch" in self.out[-1]), (2, True))
        self.assertEqual(self.seal("b1", "f1", "f2"), 0)
        seal = self.last()["event"]["record"]
        self.assertEqual((seal["K"], seal["alpha"], seal["n_min"]), (5, {"numerator": 1, "denominator": 100}, 5))
        self.assertEqual(self.confirm("b1", "f1", alt(A63, B63)), 0)
        record = self.last()["event"]["record"]
        self.assertEqual((record["outcome"], record["rank_sum_p_exact"]), ("confirmed_revert", {"numerator": 1, "denominator": 63}))
        self.assertEqual(self.confirm("b1", "f2", alt(A, B)), 0)
        self.assertEqual(self.last()["event"]["record"]["outcome"], "confirmed_keep")
        (f1, v1, why1), (f2, v2, _why2) = self.decisions()
        self.assertEqual((f1.split("/", 1)[1], v1, f2.split("/", 1)[1], v2), ("b1/f1", "revert", "b1/f2", "keep"))
        self.assertIn("guardrail regression: bonferroni_rank_sum_p", why1)
        self.assertEqual(len(hc.read_log(self.hstate)[2]), 4)  # 50 screens added no rows
        rows = (Path(self.hstate) / "decision.tsv").read_bytes()
        self.assertEqual((self.confirm("b1", "f2", alt(A, B)), self.last()["replayed"]), (0, True))
        self.assertEqual((self.confirm("b1", "f2", alt(A, B), "--intent-key", "other"), "already spent" in self.out[-1]), (2, True))
        self.assertEqual((self.confirm("b1", "f1", alt(A, B)), "different payload" in self.out[-1]), (2, True))
        self.assertEqual((Path(self.hstate) / "decision.tsv").read_bytes(), rows)
        self.assertEqual(self.seal("b2", "g1", "g2", "g3", holdout="2" * 64, holdout_id="holdout-2"), 0)
        self.assertEqual((self.seal("b3", "k6"), "exceeds the 0 remaining" in self.out[-1]), (2, True))
        self.assertEqual((self.seal("b4", "x", holdout="1" * 64), "exceeds" in self.out[-1]), (2, True))
        self.assertEqual((self.init("--guardrail", "p99:<=:50", "--confirm-slots", "9"), "fixed once" in self.out[-1]), (2, True))
        self.assertEqual(self.cli("summary", "--json"), 0)
        slots = self.last()["confirm_slots"]
        self.assertEqual((slots["sealed"], slots["spent"], slots["remaining_to_seal"]), (5, 2, 0))
        self.assertEqual(self.cli("verify"), 0)

    def test_independent_check_overrules_a_keep_without_the_bound(self):
        self.init()
        self.assertEqual(self.seal("b", "f"), 0)
        loose = lambda lock, seal, paired: list(lock["guardrails"])  # noqa: E731  a dir missing the reserved rails
        with unittest.mock.patch.object(rapid, "hillclimb_guardrails", loose):
            self.assertEqual(self.cli("confirm-promote", "--batch-id", "b", "--finalist-id", "f", "--hillclimb-state-dir",
                                      self.hstate, "--runs-json", self.write("r.json", alt(A63, B63)), "--checklist-json",
                                      self.write("c.json", dict({q: "e" for q in QS}, errors=0))), 2)
        record = self.last()["event"]["record"]
        self.assertEqual((self.decisions()[-1][1], record["outcome"], record["independent_check"]),
                         ("keep", "confirmed_revert", False))

    def test_unsafe_ids_are_refused_at_seal(self):
        self.init()
        self.assertEqual((self.seal("batch/one", "f"), "batch id" in self.out[-1]), (2, True))
        self.assertEqual((self.seal("b", "bad id"), "finalist id" in self.out[-1]), (2, True))
        self.assertEqual(self.cli("summary", "--json"), 0)
        self.assertEqual(self.last()["confirm_slots"]["sealed"], 0)

    def test_a_shared_hillclimb_dir_never_lends_a_decision_across_campaigns(self):
        first, second = self.state, str(self.tmp / "s2")
        for self.state in (first, second):
            self.assertEqual((self.init(), self.seal("b", "f")), (0, 0))
        self.state = first
        self.assertEqual(self.confirm("b", "f", alt(A, B)), 0)
        self.assertEqual(self.last()["event"]["record"]["outcome"], "confirmed_keep")
        self.state = second
        runs = [dict(r, errors=int(i == 3)) for i, r in enumerate(alt(A, B))]
        self.assertEqual(self.confirm("b", "f", runs), 0)
        self.assertEqual(self.last()["event"]["record"]["outcome"], "confirmed_revert")
        self.assertEqual([d[1] for d in self.decisions()], ["keep", "revert"])
        self.assertNotEqual(*[d[0] for d in self.decisions()])
        lock = json.loads((Path(second) / "campaign.lock.json").read_text())
        self.assertEqual((self.init(), self.last()["noop"]), (0, True))  # a re-run keeps the random campaign id
        self.assertEqual(json.loads((Path(second) / "campaign.lock.json").read_text()), lock)

    def test_sealing_refuses_drift_and_holdout_mutation(self):
        self.init()
        self.assertEqual(self.seal("b1", "f1"), 0)
        self.assertEqual((self.seal("b2", "f2", holdout="1" * 64), "changed since" in self.out[-1]), (2, True))
        self.assertEqual((self.seal("b1", "f9"), "different payload" in self.out[-1]), (2, True))
        self.harness.write_text("frozen v2")
        self.assertEqual((self.seal("b3", "f3"), "harness drifted" in self.out[-1]), (2, True))
        self.assertEqual((self.confirm("b1", "f1", alt(A, B)), "harness drifted" in self.out[-1]), (2, True))
        self.harness.write_text("frozen v1")
        self.assertEqual(self.confirm("b1", "f1", alt(A, B)), 0)

    def test_runs_below_n_required_cannot_keep(self):
        self.init("--confirm-slots", "7")
        self.assertEqual(self.seal("b", "f"), 0)
        self.assertEqual(self.last()["event"]["record"]["runs_required"], 6)
        self.assertEqual(self.confirm("b", "f", alt(A, B)), 0)  # 5 per arm, p = 1/126 < 1/140 is false anyway
        self.assertNotEqual(self.decisions()[-1][1], "keep")
        self.assertIn("guardrail regression: runs_per_arm_min", self.decisions()[-1][2])

    def test_paired_unit_check_blocks_noisy_small_cohort_and_passes_strong(self):
        self.assertEqual(rapid.paired_unit_p([1.0] * 10), (Fraction(2, 1024), "sign_flip_permutation"))
        self.assertEqual(rapid.paired_unit_p([1] * 20), (Fraction(2, 2 ** 20), "exact_sign_test"))
        self.assertGreater(rapid.paired_unit_p([0.4, -0.3, 0.5, 0.1, -0.2])[0], Fraction(1, 100))
        self.assertEqual(rapid.paired_unit_p([3, 1, 2, 4, 5])[0], Fraction(2, 32))
        rng = random.Random(20261128)
        for _ in range(200):
            d = [rng.choice([-2, -1, 1, 1.5, 3]) for _ in range(rng.randint(1, 8))]
            flips = list(itertools.product((1, -1), repeat=len(d)))
            brute = Fraction(sum(abs(sum(s * Fraction(x) for s, x in zip(f, d))) >= abs(sum(map(Fraction, d)))
                                 for f in flips), len(flips))
            self.assertEqual(rapid.paired_unit_p(d)[0], brute, d)
        self.init()
        self.assertEqual(self.seal("b", "weak", "strong", "bare", claim_scope="population"), 0)
        self.assertEqual((self.confirm("b", "bare", alt(A, B)), "paired-unit check" in self.out[-1]), (2, True))
        weak = self.write("weak.json", [0.4, -0.3, 0.5, 0.1, -0.2])
        self.assertEqual(self.confirm("b", "weak", alt(A, B), "--paired-deltas-json", weak), 0)
        self.assertEqual(self.last()["event"]["record"]["outcome"], "confirmed_revert")
        self.assertIn("guardrail regression: paired_unit_p", self.decisions()[-1][2])
        strong = self.write("strong.json", [1.0] * 10)
        self.assertEqual(self.confirm("b", "strong", alt(A, B), "--paired-deltas-json", strong), 0)
        self.assertEqual((self.last()["event"]["record"]["outcome"], self.decisions()[-1][1]), ("confirmed_keep", "keep"))
        self.assertEqual(self.cli("summary", "--json"), 0)
        self.assertEqual(self.last()["confirm_slots"]["spent"], 2)  # the refused bare confirm spent nothing

    def test_paired_threshold_is_the_bonferroni_alpha_in_hillclimb_itself(self):
        self.assertEqual(rapid.paired_unit_p([1.0] * 6), (Fraction(1, 32), "sign_flip_permutation"))
        self.init("--guardrail", "p99:<=:50")
        self.assertEqual(self.seal("b", "f", claim_scope="population"), 0)
        six = self.write("six.json", [1.0] * 6)  # p = 1/32: passes 1/20, fails 1/100 at K = 5
        self.assertEqual(self.confirm("b", "f", alt(A, B), "--paired-deltas-json", six), 0)
        rails = json.loads((Path(self.hstate) / "harness.lock.json").read_text())["guardrails"]
        self.assertEqual({g["name"]: g["threshold"] for g in rails},
                         {"p99": 50.0, "bonferroni_rank_sum_p": 0.01, "runs_per_arm_min": 5.0, "paired_unit_p": 0.01})
        verdict, reasons = self.decisions()[-1][1:]
        self.assertEqual((verdict, reasons), ("revert", ["guardrail regression: paired_unit_p"]))
        self.assertEqual(self.last()["event"]["record"]["outcome"], "confirmed_revert")

    def test_a_revealed_holdout_cannot_take_a_new_batch(self):
        self.init()
        self.assertEqual(self.seal("b1", "f1"), 0)
        self.assertEqual(self.confirm("b1", "f1", alt(A, B)), 0)
        for holdout_id, digest in (("holdout-1", "0" * 64), ("holdout-1", "3" * 64), ("renamed", "0" * 64)):
            with self.subTest(holdout_id=holdout_id, digest=digest):
                code = self.seal("b2", "f2", holdout=digest, holdout_id=holdout_id)
                self.assertEqual((code, "holdout already revealed" in self.out[-1]), (2, True))
        self.assertEqual(self.seal("b2", "f2", holdout="4" * 64, holdout_id="holdout-2"), 0)
        self.state = str(self.tmp / "begun-only")  # a begun slot with no recorded result reveals the holdout too
        self.init()
        self.assertEqual(self.seal("b1", "f1"), 0)
        with unittest.mock.patch.object(rapid, "hillclimb", side_effect=rapid.Refusal("crash after confirm_begin")):
            self.assertEqual(self.confirm("b1", "f1", alt(A, B), hstate=str(self.tmp / "h-begun")), 2)
        self.assertEqual(len(self.begun()), 1)
        for holdout_id, digest in (("holdout-1", "0" * 64), ("other", "0" * 64)):
            code = self.seal("b2", "f2", holdout=digest, holdout_id=holdout_id)
            self.assertEqual((code, "holdout already revealed" in self.out[-1]), (2, True))
        self.assertEqual(self.seal("b2", "f2", holdout="5" * 64, holdout_id="fresh"), 0)

    def test_a_bad_hillclimb_dir_refuses_before_the_slot_is_spent(self):
        self.init("--guardrail", "p99:<=:50")
        self.assertEqual(self.seal("b", "f"), 0)
        seal = self.last()["event"]["record"]
        lock = json.loads((Path(self.state) / "campaign.lock.json").read_text())
        (self.tmp / "repo" / ".git").mkdir(parents=True)
        inside = str(self.tmp / "repo" / "h")
        self.assertEqual((self.confirm("b", "f", alt(A, B), hstate=inside), "inside the Git worktree" in self.out[-1]), (2, True))
        self.assertFalse(os.path.exists(inside))
        incompatible = str(self.tmp / "h-other-rails")
        self.assertEqual(self.hcli("init", "--state-dir", incompatible, "--harness", str(self.harness), "--metric", "qps",
                                   "--direction", "higher", "--min-effect", "1", "--guardrail", "p99:<=:50"), 0)
        self.assertEqual((self.confirm("b", "f", alt(A, B), hstate=incompatible), "guardrails" in self.out[-1]), (2, True))
        busy = str(self.tmp / "h-busy")
        rails = ["--guardrail=%s:%s:%r" % (g["name"], g["op"], g["threshold"])
                 for g in rapid.hillclimb_guardrails(lock, seal, False)]
        self.assertEqual(self.hcli("init", "--state-dir", busy, "--harness", str(self.harness), "--metric", "qps",
                                   "--direction", "higher", "--min-effect", "1.0", *rails), 0)
        self.assertEqual(self.hcli("hypothesize", "--state-dir", busy, "--id", "someone-else", "--hypothesis", "h",
                                   "--expected-limiter", "l"), 0)
        self.assertEqual((self.confirm("b", "f", alt(A, B), hstate=busy), "another open hypothesis" in self.out[-1]), (2, True))
        stray = self.tmp / "h-stray"
        stray.mkdir()
        (stray / "decision.tsv").write_text("")
        self.assertEqual((self.confirm("b", "f", alt(A, B), hstate=str(stray)), "without harness.lock.json" in self.out[-1]),
                         (2, True))
        (self.tmp / "h-file").write_text("not a directory")
        self.assertEqual(self.confirm("b", "f", alt(A, B), hstate=str(self.tmp / "h-file")), 2)
        bad_runs = [dict(r, arm="C") if i == 0 else r for i, r in enumerate(alt(A, B))]
        self.assertEqual((self.confirm("b", "f", bad_runs), "malformed" in self.out[-1]), (2, True))
        self.assertFalse(os.path.exists(self.hstate))
        self.assertEqual(self.begun(), [])
        self.assertEqual(self.cli("summary", "--json"), 0)
        self.assertEqual(self.last()["confirm_slots"]["spent"], 0)
        self.assertEqual(self.seal("b0", "g", holdout_id="holdout-1"), 0)  # the holdout is not wedged
        self.assertEqual(self.confirm("b", "f", alt(A, B)), 0)  # same finalist, valid external dir
        self.assertEqual(self.last()["event"]["record"]["outcome"], "confirmed_keep")
        self.assertEqual(len(self.begun()), 1)


if __name__ == "__main__":
    unittest.main()
