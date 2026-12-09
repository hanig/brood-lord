"""End-of-project cleanup: dry run by default, fail closed, never escape.

State lives at the real per-project default under the module's isolated
XDG_STATE_HOME; tests drive public entry points and inspect the result.
"""
import contextlib
import fcntl
import functools
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scheduler_fixture import isolated_module_state_home as setUpModule  # noqa: E402,F401
from scheduler_fixture import cleanup_module_path as tearDownModule  # noqa: E402,F401
from watchdog_guard import guarded_main  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "brood-project" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import cleanup_project as CL  # noqa: E402
import report as REPORT  # noqa: E402
import coordinator_paths as CP  # noqa: E402

BIG = CL.SMALL + 1
# Captured before any test patches them.
FORBIDDEN_CONTAINERS = CL.FORBIDDEN_CONTAINERS
FORBIDDEN_SUBTREES = CL.FORBIDDEN_SUBTREES


def _write(path, data=b"x"):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    return path


def _tree(path):
    """Every path below `path`, without following links."""
    out = []
    for base, dirs, files in os.walk(str(path)):
        for name in dirs + files:
            out.append(os.path.relpath(os.path.join(base, name), str(path)))
    return sorted(out)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="cleanup-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.project = self.tmp / "proj"
        self.project.mkdir()
        state, runs = CP.default_paths(cwd=str(self.project))
        self.state, self.runs = Path(state), Path(runs)
        self.home = self.state.parent

    def plan(self, units):
        _write(self.project / "plan.json", json.dumps({"project": "p",
                                                        "units": units}))

    def swarm_state(self, states, state_dir=None):
        state_dir = Path(state_dir or self.state)
        _write(state_dir / "swarm-state.json", json.dumps(
            {"schema_version": 1,
             "units": {u: {"state": s} for u, s in states.items()}}))

    def attempt(self, uid, attempt="a1", runs=None):
        d = Path(runs or self.runs) / uid / attempt
        _write(d / "receipt.json", json.dumps({"unit": uid, "ok": True}))
        _write(d / "evidence.md", "small evidence")
        _write(d / "work" / "checkpoint.bin", b"0" * 4096)
        _write(d / "stdout.log", b"1" * 100)
        return d

    def finished(self, states=None):
        states = states or {"a": "DONE", "b": "FAILED"}
        self.plan([{"id": u, "kind": "slurm", "outputs": ["o"]}
                   for u in states])
        self.swarm_state(states)
        return {u: self.attempt(u) for u in states}

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = guarded_main(functools.partial(
                CL.main, [str(self.project), "--json"] + list(argv)))
        return code, json.loads(out.getvalue())


class TestDryRunByDefault(Base):
    def test_dry_run_reports_targets_and_deletes_nothing(self):
        self.finished()
        _write(self.state / "cli-runs" / "t" / "run.json", "{}")
        before = _tree(self.home)
        code, rep = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual(rep["status"], "DRY_RUN")
        self.assertEqual(rep["mode"], "dry_run")
        self.assertEqual(rep["scope"], "keep_receipts")
        self.assertEqual(_tree(self.home), before)
        paths = [t["path"] for t in rep["targets"]]
        self.assertIn(str(self.state / "cli-runs"), paths)
        self.assertIn(str(self.runs / "a" / "a1" / "work"), paths)
        self.assertFalse(any(p.endswith("receipt.json") for p in paths))
        self.assertEqual(rep["bytes_reclaimable"], 2 * (4096 + 100) + 2)
        self.assertEqual(rep["bytes_reclaimed"], 0)

    def test_full_dry_run_deletes_nothing(self):
        self.finished()
        before = _tree(self.home)
        code, rep = self.run_cli("--full")
        self.assertEqual((code, rep["status"], rep["scope"]),
                         (0, "DRY_RUN", "full"))
        self.assertEqual(_tree(self.home), before)
        self.assertEqual(sorted(t["path"] for t in rep["targets"]),
                         sorted([str(self.runs), str(self.state)]))

    def test_json_is_deterministic(self):
        self.finished()
        self.assertEqual(self.run_cli(), self.run_cli())


class TestKeepReceipts(Base):
    def test_apply_keeps_receipts_and_report_still_reads_them(self):
        dirs = self.finished()
        _write(dirs["a"] / "test-output.txt", b"t" * BIG)
        _write(dirs["b"] / "test-output.txt", b"small")
        for keep in ("outbox.jsonl", "recovery-snapshots/s/x",
                     "verify-output/v/stdout.txt", "report.html"):
            _write(self.state / keep, "k")
        _write(self.state / "cli-runs" / "t" / "run.json", "{}")
        _write(self.state / "codex-homes" / "a1" / "auth.json", "{}")
        code, rep = self.run_cli("--apply")
        self.assertEqual((code, rep["status"]), (0, "CLEANED"), rep)
        self.assertEqual(rep["bytes_reclaimed"], rep["bytes_reclaimable"])
        self.assertGreater(rep["bytes_reclaimed"], BIG)
        self.assertEqual(_tree(self.runs / "a"),
                         ["a1", "a1/evidence.md", "a1/receipt.json"])
        self.assertEqual(_tree(self.runs / "b"),
                         ["a1", "a1/evidence.md", "a1/receipt.json",
                          "a1/test-output.txt"])
        self.assertFalse((self.state / "cli-runs").exists())
        self.assertFalse((self.state / "codex-homes").exists())
        for keep in ("swarm-state.json", "outbox.jsonl", "report.html",
                     "recovery-snapshots/s/x", "verify-output/v/stdout.txt"):
            self.assertTrue((self.state / keep).exists(), keep)
        data = REPORT.collect(str(self.project))
        self.assertEqual(sorted(data["receipts"]), ["a", "b"])
        self.assertEqual(data["evidence"]["a"], {"status": "present"})

    def test_unrecorded_unit_runs_are_kept(self):
        self.finished({"a": "DONE"})
        stray = self.attempt("stranger")
        code, rep = self.run_cli("--apply")
        self.assertEqual(code, 0)
        self.assertTrue((stray / "work" / "checkpoint.bin").exists())
        self.assertIn(str(self.runs / "stranger"),
                      [s["path"] for s in rep["skipped"]])

    def test_promote_to_inside_runs_is_never_touched(self):
        dirs = self.finished({"a": "DONE"})
        plan = json.loads((self.project / "plan.json").read_text())
        plan["units"][0]["promote_to"] = str(dirs["a"] / "work")
        _write(self.project / "plan.json", json.dumps(plan))
        code, rep = self.run_cli("--apply")
        self.assertEqual(code, 0)
        self.assertTrue((dirs["a"] / "work" / "checkpoint.bin").exists())
        self.assertFalse((dirs["a"] / "stdout.log").exists())
        code, rep = self.run_cli("--apply", "--full")
        self.assertEqual((code, rep["status"]),
                         (1, "CLEANUP_REFUSED_PROTECTED_PATH"))
        self.assertTrue((dirs["a"] / "work" / "checkpoint.bin").exists())


class TestSymlinksNeverFollowed(Base):
    def setUp(self):
        Base.setUp(self)
        self.outside = self.tmp / "outside"
        _write(self.outside / "precious.txt", "keep me")
        _write(self.outside / "sub" / "deep.txt", "keep me too")

    def test_link_inside_attempt_is_unlinked_not_traversed(self):
        dirs = self.finished({"a": "DONE"})
        os.symlink(str(self.outside), str(dirs["a"] / "data"))
        os.symlink(str(self.outside / "precious.txt"), str(dirs["a"] / "f"))
        code, rep = self.run_cli("--apply")
        self.assertEqual(code, 0, rep)
        self.assertFalse(os.path.lexists(str(dirs["a"] / "data")))
        self.assertFalse(os.path.lexists(str(dirs["a"] / "f")))
        self.assertEqual(_tree(self.outside),
                         ["precious.txt", "sub", "sub/deep.txt"])

    def test_link_in_full_mode_is_unlinked_not_traversed(self):
        dirs = self.finished({"a": "DONE"})
        os.symlink(str(self.outside), str(dirs["a"] / "data"))
        os.symlink(str(self.outside), str(self.state / "cli-runs"))
        code, rep = self.run_cli("--apply", "--full")
        self.assertEqual((code, rep["status"]), (0, "CLEANED"), rep)
        self.assertFalse(self.home.exists())
        self.assertEqual(_tree(self.outside),
                         ["precious.txt", "sub", "sub/deep.txt"])

    def test_symlinked_attempt_directory_is_skipped(self):
        self.finished({"a": "DONE"})
        _write(self.outside / "receipt.json", "{}")
        os.symlink(str(self.outside), str(self.runs / "a" / "linked"))
        code, rep = self.run_cli("--apply")
        self.assertEqual(code, 0)
        self.assertTrue((self.outside / "precious.txt").exists())
        self.assertTrue(os.path.islink(str(self.runs / "a" / "linked")))

    def test_guard_refuses_target_whose_real_parent_escapes(self):
        self.assertFalse(CL._guarded(str(self.outside / "precious.txt"),
                                     [str(self.runs)]))
        self.assertTrue(CL._guarded(str(self.runs / "a" / "x"),
                                    [str(self.runs)]))


class TestRefusals(Base):
    def assertRefused(self, status, code, *argv):
        before = _tree(self.home)
        got, rep = self.run_cli("--apply", *argv)
        self.assertEqual((got, rep["status"]), (code, status), rep)
        self.assertEqual(rep["targets"], [])
        self.assertEqual(_tree(self.home), before)
        return rep

    def test_every_live_state_refuses_even_with_apply_and_full(self):
        for live in CL.LIVE + ("SOMETHING_NEW",):
            with self.subTest(state=live):
                self.finished({"a": "DONE", "b": live})
                rep = self.assertRefused("CLEANUP_REFUSED_LIVE_UNITS", 1)
                self.assertEqual([(r["unit"], r["state"])
                                  for r in rep["live_units"]], [("b", live)])
                self.assertRefused("CLEANUP_REFUSED_LIVE_UNITS", 1, "--full")

    def test_planned_but_unrecorded_unit_is_not_started(self):
        self.finished({"a": "DONE"})
        self.plan([{"id": "a"}, {"id": "later"}])
        rep = self.assertRefused("CLEANUP_REFUSED_LIVE_UNITS", 1)
        self.assertEqual(rep["live_units"][0]["state"], "NOT STARTED")

    def test_unrecovered_states_need_force_terminal(self):
        for held in CL.FORCE_TERMINAL:
            with self.subTest(state=held):
                dirs = self.finished({"a": held})
                self.assertRefused("CLEANUP_REFUSED_LIVE_UNITS", 1)
                code, rep = self.run_cli("--apply", "--force-terminal")
                self.assertEqual((code, rep["status"]), (0, "CLEANED"))
                self.assertFalse((dirs["a"] / "work").exists())

    def test_corrupt_state_refuses_with_exit_2(self):
        self.finished({"a": "DONE"})
        (self.state / "swarm-state.json").write_text("{not json")
        self.assertRefused("CLEANUP_REFUSED_UNREADABLE_STATE", 2)
        self.assertRefused("CLEANUP_REFUSED_UNREADABLE_STATE", 2, "--full")
        (self.state / "swarm-state.json").write_text('{"units": []}')
        self.assertRefused("CLEANUP_REFUSED_UNREADABLE_STATE", 2, "--full")

    def test_corrupt_plan_refuses_with_exit_2(self):
        self.finished({"a": "DONE"})
        (self.project / "plan.json").write_text("[")
        self.assertRefused("CLEANUP_REFUSED_UNREADABLE_STATE", 2)

    def test_held_coordinator_lease_refuses(self):
        self.finished({"a": "DONE"})
        lock = _write(self.state / "lease.lock", "")
        with open(str(lock)) as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertRefused("CLEANUP_REFUSED_COORDINATOR_ACTIVE", 1)
        code, _rep = self.run_cli("--apply")
        self.assertEqual(code, 0)

    def test_state_dir_inside_a_git_worktree_is_refused(self):
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        inside = self.project / "scratch"
        _write(inside / "state" / "swarm-state.json", '{"units": {}}')
        _write(inside / "runs" / "a" / "a1" / "big", "x")
        code, rep = self.run_cli("--apply", "--state-dir",
                                 str(inside / "state"), "--root",
                                 str(inside / "runs"))
        self.assertEqual((code, rep["status"]),
                         (2, "CLEANUP_REFUSED_PATH_POLICY"))
        self.assertTrue((inside / "runs" / "a" / "a1" / "big").exists())

    def test_overlapping_state_and_runs_are_refused(self):
        self.finished({"a": "DONE"})
        code, rep = self.run_cli("--apply", "--state-dir", str(self.state),
                                 "--root", str(self.state / "runs"))
        self.assertEqual((code, rep["status"]),
                         (2, "CLEANUP_REFUSED_PATH_POLICY"))

    def test_full_refuses_retained_worktree_unrecorded_runs_and_outbox(self):
        self.finished({"a": "DONE"})
        wt = _write(self.state / "code-worktrees" / "w" / "file", "work")
        self.assertRefused("CLEANUP_REFUSED_PROTECTED_PATH", 1, "--full")
        os.remove(str(wt))
        os.rmdir(str(wt.parent))
        self.attempt("stranger")
        self.assertRefused("CLEANUP_REFUSED_PROTECTED_PATH", 1, "--full")
        CL._remove(str(self.runs / "stranger"), str(self.runs), [])
        _write(self.state / "outbox.jsonl",
               json.dumps({"key": "k1", "verb": "close"}) + "\n")
        rep = self.assertRefused("CLEANUP_REFUSED_PROTECTED_PATH", 1,
                                 "--full")
        self.assertIn("unacknowledged tracker intent", rep["errors"][0])


class TestFullRemoval(Base):
    def test_full_removes_state_runs_and_empty_project_dir(self):
        self.finished()
        # Link targets are sentinels in the test's temporary directory only.
        sentinel = _write(self.tmp / "sentinel" / "keep.txt", "keep")
        os.symlink(str(sentinel.parent), str(self.state / "a-link"))
        code, rep = self.run_cli("--apply", "--full")
        self.assertEqual((code, rep["status"]), (0, "CLEANED"), rep)
        self.assertTrue(sentinel.exists())
        self.assertFalse(self.home.exists())
        self.assertTrue(self.home.parent.is_dir())
        self.assertTrue(self.project.joinpath("plan.json").exists())

    def test_full_keeps_a_project_dir_holding_foreign_files(self):
        self.finished({"a": "DONE"})
        _write(self.home / "notes.txt", "mine")
        code, _rep = self.run_cli("--apply", "--full")
        self.assertEqual(code, 0)
        self.assertEqual(_tree(self.home), ["notes.txt"])


class TestLegacyTwin(Base):
    def twin(self):
        family = self.home.parent.parent.name
        other = [f for f in CL.FAMILIES if f != family][0]
        return self.home.parent.parent.parent / other / "projects" / \
            self.home.name

    def test_both_families_are_cleaned_and_unrelated_projects_kept(self):
        self.finished({"a": "DONE"})
        twin = self.twin()
        self.swarm_state({"a": "DONE"}, twin / "state")
        old = self.attempt("a", "old", runs=twin / "runs")
        unrelated = self.home.parent / ("other-" + "0" * 12)
        _write(unrelated / "runs" / "a" / "a1" / "big", "x")
        code, rep = self.run_cli("--apply")
        self.assertEqual(code, 0, rep)
        self.assertEqual(len(rep["locations"]), 2)
        self.assertFalse((old / "work").exists())
        self.assertTrue((old / "receipt.json").exists())
        code, rep = self.run_cli("--apply", "--full")
        self.assertEqual(code, 0, rep)
        self.assertFalse(twin.exists())
        self.assertFalse(self.home.exists())
        self.assertTrue((unrelated / "runs" / "a" / "a1" / "big").exists())

    def test_live_unit_in_twin_refuses(self):
        self.finished({"a": "DONE"})
        twin = self.twin()
        self.swarm_state({"a": "RUNNING"}, twin / "state")
        self.attempt("a", runs=twin / "runs")
        code, rep = self.run_cli("--apply")
        self.assertEqual((code, rep["status"]),
                         (1, "CLEANUP_REFUSED_LIVE_UNITS"))
        self.assertTrue((self.runs / "a" / "a1" / "work").exists())

    def test_explicit_paths_never_reach_the_twin(self):
        self.finished({"a": "DONE"})
        twin = self.twin()
        self.swarm_state({"a": "DONE"}, twin / "state")
        old = self.attempt("a", runs=twin / "runs")
        code, rep = self.run_cli("--apply", "--state-dir", str(self.state),
                                 "--root", str(self.runs))
        self.assertEqual((code, len(rep["locations"])), (0, 1))
        self.assertTrue((old / "work").exists())


class TestPruneWorktrees(Base):
    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo)] + list(args),
                              check=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, encoding="utf-8").stdout

    def test_prune_lists_then_removes_only_stale_entries(self):
        self.repo = self.tmp / "repo"
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.git("-c", "user.email=t@e", "-c", "user.name=t", "commit", "-q",
                 "--allow-empty", "-m", "init")
        live, dead = self.tmp / "live-wt", self.tmp / "dead-wt"
        self.git("worktree", "add", "-q", "--detach", str(live))
        self.git("worktree", "add", "-q", "--detach", str(dead))
        CL._remove(str(dead), str(self.tmp), [])
        self.plan([{"id": "a", "kind": "code", "repo": str(self.repo)}])
        self.swarm_state({"a": "DONE"})
        code, rep = self.run_cli("--prune-worktrees")
        self.assertEqual(code, 0, rep)
        entries = [e for p in rep["pruned_worktrees"] for e in p["entries"]]
        self.assertTrue(any("dead-wt" in e for e in entries), entries)
        self.assertIn("dead-wt", self.git("worktree", "list", "--porcelain"))
        code, rep = self.run_cli("--apply", "--prune-worktrees")
        self.assertEqual(code, 0, rep)
        listing = self.git("worktree", "list", "--porcelain")
        self.assertNotIn("dead-wt", listing)
        self.assertIn(str(live.resolve()), listing)
        self.assertTrue(live.is_dir())


class TestForbiddenRoots(Base):
    """Stand-in roots inside this test's temporary directory play the host
    roots: no test here names a real system, root or home path."""

    def setUp(self):
        Base.setUp(self)
        self.fake_root = self.tmp / "fake-root"
        self.fake_system = self.tmp / "fake-system"
        self.fake_home = self.tmp / "fake-users" / "someone"
        self.fake_home.mkdir(parents=True)
        roots = mock.patch.object(CL, "FORBIDDEN_CONTAINERS",
                                  (str(self.fake_root),))
        subtrees = mock.patch.object(CL, "FORBIDDEN_SUBTREES",
                                     (str(self.fake_system),))
        home = mock.patch.object(Path, "home", return_value=self.fake_home)
        for patch in (roots, subtrees, home):
            patch.start()
            self.addCleanup(patch.stop)
        self.runs_elsewhere = self.tmp / "elsewhere-runs"

    def owned(self, state_dir):
        self.swarm_state({"a": "DONE"}, state_dir)
        _write(Path(state_dir) / "cli-runs" / "x", "x")
        _write(Path(state_dir) / "precious.txt", "keep")

    def assertForbidden(self, state_dir, root=None):
        root = root or self.runs_elsewhere
        before = _tree(self.tmp)
        for argv in ((), ("--apply",), ("--apply", "--full")):
            with self.subTest(state_dir=str(state_dir), argv=argv):
                code, rep = self.run_cli(*argv + ("--state-dir", str(state_dir),
                                                  "--root", str(root)))
                self.assertEqual((code, rep["status"]),
                                 (2, "CLEANUP_REFUSED_FORBIDDEN_ROOT"), rep)
                self.assertEqual(rep["targets"], [])
                self.assertEqual(_tree(self.tmp), before)

    def test_forbidden_roots_cover_system_home_and_state_bases(self):
        forbidden = CL._forbidden_roots(str(self.project))
        got = forbidden.containers
        self.assertEqual(forbidden.subtrees,
                         {os.path.realpath(str(self.fake_system)),
                          os.path.normpath(str(self.fake_system))})
        for path in (self.fake_root, self.fake_home, self.fake_home.parent,
                     self.fake_home / ".local" / "state",
                     self.fake_home / ".local" / "state" / "brood-swarm",
                     self.fake_home / ".local/state/hanig-swarm/projects",
                     self.project, Path(os.environ["XDG_STATE_HOME"]),
                     Path(os.environ["XDG_STATE_HOME"]) / "brood-swarm"
                     / "projects"):
            self.assertIn(os.path.realpath(str(path)), got, path)
        self.assertIn(os.path.realpath(tempfile.gettempdir()), got)

    def test_system_roots_constant_names_every_host_root(self):
        # String comparison against the unpatched constants; nothing touched.
        self.assertLessEqual(
            {"/", "/Users", "/tmp", "/private", "/private/tmp",
             "/private/var"}, set(FORBIDDEN_CONTAINERS))
        self.assertLessEqual(
            {"/Applications", "/System", "/Library", "/usr", "/etc", "/opt",
             "/bin", "/sbin", "/lib", "/dev", "/proc", "/sys", "/boot",
             "/Users/Shared"}, set(FORBIDDEN_SUBTREES))
        self.assertFalse(set(FORBIDDEN_CONTAINERS) & set(FORBIDDEN_SUBTREES))

    def test_fake_system_root_is_refused(self):
        self.owned(self.fake_root)
        self.assertForbidden(self.fake_root)

    def test_root_below_a_container_is_permitted(self):
        # A container only forbids itself and its ancestors: a project
        # directory below it is the ordinary case.
        state = self.fake_root / "projects" / "p" / "state"
        self.owned(state)
        code, rep = self.run_cli("--state-dir", str(state), "--root",
                                 str(self.fake_root / "projects" / "p" /
                                     "runs"))
        self.assertEqual((code, rep["status"]), (0, "DRY_RUN"), rep)

    def test_root_inside_a_forbidden_subtree_is_refused(self):
        for path in (self.fake_system, self.fake_system / "app" / "state"):
            self.owned(path)
            self.assertForbidden(path)
        self.assertForbidden(self.tmp / "state",
                             root=self.fake_system / "deep" / "runs")
        # A root containing the subtree is refused too.
        self.owned(self.tmp / "outer" / "state")
        self.assertForbidden(self.tmp / "outer" / "state", root=self.tmp)

    def test_home_and_its_ancestors_are_refused(self):
        for path in (self.fake_home, self.fake_home.parent):
            self.owned(path)
            self.assertForbidden(path)

    def test_shared_state_bases_are_refused(self):
        for path in (self.fake_home / ".local" / "state",
                     self.fake_home / ".local" / "state" / "brood-swarm",
                     self.home.parent):
            self.owned(path)
            self.assertForbidden(path)

    def test_project_and_its_ancestor_are_refused(self):
        self.owned(self.project)
        self.assertForbidden(self.project)
        self.owned(self.tmp / "state")
        self.assertForbidden(self.tmp / "state", root=self.tmp)

    def test_remove_refuses_a_forbidden_entry(self):
        boundary = self.tmp / "b"
        victim = _write(boundary / "keep" / "file", "keep")
        errors = []
        CL._remove(str(victim.parent), str(boundary), errors,
                   forbidden=CL.Forbidden({str(victim.parent)}))
        self.assertTrue(victim.exists())
        self.assertIn("forbidden root", errors[0])
        errors = []
        CL._remove(str(boundary), str(boundary), errors,
                   forbidden=CL.Forbidden({str(boundary)}))
        self.assertTrue(victim.exists())
        self.assertTrue(errors)

    def test_remove_refuses_every_step_in_a_forbidden_subtree(self):
        boundary = self.tmp / "b"
        victim = _write(boundary / "sys" / "deep" / "file", "keep")
        other = _write(boundary / "plain" / "file", "gone")
        subtree = str(boundary / "sys")
        # A boundary containing or inside a subtree refuses up front.
        for root in (boundary, victim.parent):
            errors = []
            CL._remove(str(root), str(root), errors,
                       forbidden=CL.Forbidden((), {subtree}))
            self.assertIn("not a real, permitted cleanup root", errors[0])
            self.assertTrue(victim.exists())
            self.assertTrue(other.exists())

        class InsideOnly(CL.Forbidden):
            # Blind to containment, so only the per-step check can refuse.
            def subtree(self, path):
                return next((r for r in self.subtrees
                             if CL._within(path, r)), None)

        errors = []
        CL._remove(str(boundary), str(boundary), errors,
                   forbidden=InsideOnly((), {subtree}))
        self.assertTrue(victim.exists())
        self.assertFalse(other.exists())
        # The refusal, then the boundary's rmdir failing on the kept entry.
        self.assertEqual(len(errors), 2, errors)
        self.assertIn("%s: forbidden root" % subtree, errors[0])
        self.assertEqual(_tree(boundary), ["sys", "sys/deep", "sys/deep/file"])


class TestCoordinatorOwnership(Base):
    def test_state_dir_without_swarm_state_is_refused(self):
        self.plan([])
        _write(self.state / "cli-runs" / "t" / "run.json", "{}")
        _write(self.runs / "a" / "a1" / "work", "x")
        before = _tree(self.home)
        for argv in ((), ("--apply",), ("--apply", "--full")):
            with self.subTest(argv=argv):
                code, rep = self.run_cli(*argv)
                self.assertEqual(
                    (code, rep["status"]),
                    (1, "CLEANUP_REFUSED_NO_COORDINATOR_STATE"), rep)
                self.assertIn("no swarm-state.json", rep["errors"][0])
                self.assertEqual(_tree(self.home), before)

    def test_explicit_dirs_without_swarm_state_are_refused(self):
        other = self.tmp / "other"
        _write(other / "state" / "notes.txt", "mine")
        before = _tree(other)
        for argv in ((), ("--apply",), ("--apply", "--full")):
            with self.subTest(argv=argv):
                code, rep = self.run_cli(*argv + (
                    "--state-dir", str(other / "state"),
                    "--root", str(other / "runs")))
                self.assertEqual(
                    (code, rep["status"]),
                    (1, "CLEANUP_REFUSED_NO_COORDINATOR_STATE"), rep)
                self.assertEqual(_tree(other), before)

    def test_full_explicit_requires_a_units_object(self):
        other = self.tmp / "other"
        _write(other / "state" / "swarm-state.json", '{"schema_version": 1}')
        _write(other / "runs" / "keep", "k")
        code, rep = self.run_cli("--apply", "--full", "--state-dir",
                                 str(other / "state"), "--root",
                                 str(other / "runs"))
        self.assertEqual((code, rep["status"]),
                         (1, "CLEANUP_REFUSED_NO_COORDINATOR_STATE"), rep)
        self.assertTrue((other / "runs" / "keep").exists())
        code, rep = self.run_cli("--apply", "--full", "--state-dir",
                                 str(self.tmp / "absent" / "state"), "--root",
                                 str(self.tmp / "absent" / "runs"))
        self.assertEqual((code, rep["status"]),
                         (1, "CLEANUP_REFUSED_NO_COORDINATOR_STATE"), rep)

    def test_project_that_never_ran_is_a_clean_no_op(self):
        for argv in ((), ("--apply",), ("--apply", "--full")):
            with self.subTest(argv=argv):
                code, rep = self.run_cli(*argv)
                self.assertEqual(code, 0, rep)
                self.assertEqual(rep["targets"], [])
                self.assertFalse(self.home.exists())


class TestRemoveBoundary(Base):
    def setUp(self):
        Base.setUp(self)
        self.outside = self.tmp / "outside"
        _write(self.outside / "precious.txt", "keep me")
        _write(self.outside / "sub" / "deep.txt", "keep me too")
        self.boundary = self.tmp / "boundary"
        self.boundary.mkdir()

    def test_refuses_a_path_whose_parent_escapes_the_boundary(self):
        errors = []
        CL._remove(str(self.outside / "precious.txt"), str(self.boundary),
                   errors)
        self.assertTrue((self.outside / "precious.txt").exists())
        self.assertIn("outside", errors[0])

    def test_refuses_a_path_reached_through_a_linked_parent(self):
        os.symlink(str(self.outside), str(self.boundary / "via"))
        errors = []
        CL._remove(str(self.boundary / "via" / "sub"), str(self.boundary),
                   errors)
        self.assertEqual(_tree(self.outside),
                         ["precious.txt", "sub", "sub/deep.txt"])
        self.assertTrue(errors)

    def test_refuses_an_intermediate_link_inside_the_boundary(self):
        # runs/a -> runs/real_a: the real parent stays inside the boundary,
        # but the spelled path crosses a symlinked directory.
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp).resolve() / "runs"
            kept = _write(runs / "real_a" / "file", "keep")
            os.symlink(str(runs / "real_a"), str(runs / "a"))
            errors = []
            CL._remove(str(runs / "a" / "file"), str(runs), errors)
            self.assertTrue(kept.exists())
            self.assertEqual(kept.read_text(), "keep")
            self.assertEqual(len(errors), 1)
            self.assertIn("symlinked directory", errors[0])
            errors = []
            CL._remove(str(runs / "a" / "." / "file"), str(runs), errors)
            CL._remove(str(runs / "real_a" / ".." / "real_a" / "file"),
                       str(runs), errors)
            self.assertTrue(kept.exists())
            self.assertEqual(len(errors), 2)

    def test_unlinks_a_link_without_touching_its_target(self):
        os.symlink(str(self.outside), str(self.boundary / "data"))
        errors = []
        CL._remove(str(self.boundary / "data"), str(self.boundary), errors)
        self.assertEqual(errors, [])
        self.assertFalse(os.path.lexists(str(self.boundary / "data")))
        self.assertEqual(_tree(self.outside),
                         ["precious.txt", "sub", "sub/deep.txt"])

    def test_link_as_the_boundary_itself_is_refused(self):
        link = self.tmp / "linked-boundary"
        os.symlink(str(self.outside), str(link))
        errors = []
        CL._remove(str(link), str(link), errors)
        self.assertTrue(os.path.islink(str(link)))
        self.assertEqual(_tree(self.outside),
                         ["precious.txt", "sub", "sub/deep.txt"])
        self.assertTrue(errors)

    def test_recursive_children_are_checked_and_links_unlinked(self):
        _write(self.boundary / "d" / "e" / "f.txt", "x")
        os.symlink(str(self.outside), str(self.boundary / "d" / "e" / "l"))
        errors = []
        CL._remove(str(self.boundary / "d"), str(self.boundary), errors)
        self.assertEqual(errors, [])
        self.assertFalse((self.boundary / "d").exists())
        self.assertEqual(_tree(self.outside),
                         ["precious.txt", "sub", "sub/deep.txt"])

    def test_parent_swapped_for_a_link_mid_call_is_not_crossed(self):
        victim = _write(self.outside / "victim", "keep")
        _write(self.boundary / "d" / "victim", "x")
        real = CL._linked_parent

        def swap(path, boundary):
            found = real(path, boundary)
            os.rename(str(self.boundary / "d"), str(self.boundary / "old"))
            os.symlink(str(self.outside), str(self.boundary / "d"))
            return found

        errors = []
        with mock.patch.object(CL, "_linked_parent", side_effect=swap):
            CL._remove(str(self.boundary / "d" / "victim"),
                       str(self.boundary), errors)
        self.assertEqual(victim.read_text(), "keep")
        self.assertTrue(errors)

    def test_skip_names_keeps_the_entry_and_its_directory(self):
        _write(self.boundary / "lease.lock", "")
        _write(self.boundary / "gone" / "x", "x")
        errors = []
        CL._remove(str(self.boundary), str(self.boundary), errors,
                   skip_names=("lease.lock",))
        self.assertEqual(errors, [])
        self.assertEqual(_tree(self.boundary), ["lease.lock"])


class TestSymlinkedRootsRefused(Base):
    def setUp(self):
        Base.setUp(self)
        self.outside = self.tmp / "outside"
        self.swarm_state({"a": "DONE"}, self.outside / "state")
        self.attempt("a", runs=self.outside / "runs")
        _write(self.outside / "state" / "cli-runs" / "x", "x")

    def assertLinkRefused(self, *argv):
        before = _tree(self.outside)
        for mode in ((), ("--apply",), ("--apply", "--full")):
            with self.subTest(argv=argv, mode=mode):
                code, rep = self.run_cli(*mode + argv)
                self.assertEqual((code, rep["status"]),
                                 (2, "CLEANUP_REFUSED_PATH_POLICY"), rep)
                self.assertIn("symlinked", rep["errors"][0])
                self.assertEqual(_tree(self.outside), before)

    def test_symlinked_state_dir_is_refused(self):
        link = self.tmp / "state-link"
        os.symlink(str(self.outside / "state"), str(link))
        self.assertLinkRefused("--state-dir", str(link), "--root",
                               str(self.outside / "runs"))

    def test_symlinked_root_is_refused(self):
        link = self.tmp / "runs-link"
        os.symlink(str(self.outside / "runs"), str(link))
        self.assertLinkRefused("--state-dir", str(self.outside / "state"),
                               "--root", str(link))

    def test_symlinked_default_project_dir_is_refused(self):
        self.plan([{"id": "a"}])
        self.home.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(str(self.outside), str(self.home))
        self.assertLinkRefused()

    def test_symlinked_default_state_dir_is_refused(self):
        self.plan([{"id": "a"}])
        self.home.mkdir(parents=True)
        os.symlink(str(self.outside / "state"), str(self.state))
        self.assertLinkRefused()

    def test_symlinked_lease_is_refused(self):
        self.finished({"a": "DONE"})
        os.symlink(str(self.outside / "state" / "cli-runs" / "x"),
                   str(self.state / "lease.lock"))
        before = _tree(self.home)
        code, rep = self.run_cli("--apply", "--full")
        self.assertEqual((code, rep["status"]),
                         (2, "CLEANUP_REFUSED_PATH_POLICY"), rep)
        self.assertEqual(_tree(self.home), before)
        self.assertTrue((self.outside / "state" / "cli-runs" / "x").exists())


class TestPromoteToProtection(Base):
    def set_promote(self, value):
        plan = json.loads((self.project / "plan.json").read_text())
        plan["units"][0]["promote_to"] = value
        _write(self.project / "plan.json", json.dumps(plan))

    def test_relative_promote_to_inside_runs_is_kept(self):
        dirs = self.finished({"a": "DONE"})
        self.set_promote(os.path.relpath(str(dirs["a"] / "work"),
                                         str(self.project)))
        code, rep = self.run_cli("--apply")
        self.assertEqual(code, 0, rep)
        self.assertTrue((dirs["a"] / "work" / "checkpoint.bin").exists())
        self.assertFalse((dirs["a"] / "stdout.log").exists())
        code, rep = self.run_cli("--apply", "--full")
        self.assertEqual((code, rep["status"]),
                         (1, "CLEANUP_REFUSED_PROTECTED_PATH"), rep)
        self.assertTrue((dirs["a"] / "work" / "checkpoint.bin").exists())

    def test_state_and_runs_inside_a_promote_to_dir_are_refused(self):
        self.finished({"a": "DONE"})
        _write(self.state / "cli-runs" / "x", "x")
        for value in (str(self.home),
                      os.path.relpath(str(self.home), str(self.project)),
                      os.path.relpath(str(self.runs), str(self.project))):
            self.set_promote(value)
            before = _tree(self.home)
            for argv in ((), ("--apply",), ("--apply", "--full")):
                with self.subTest(promote_to=value, argv=argv):
                    code, rep = self.run_cli(*argv)
                    self.assertEqual((code, rep["status"]),
                                     (2, "CLEANUP_REFUSED_PATH_POLICY"), rep)
                    self.assertIn("protected path", rep["errors"][0])
                    self.assertEqual(_tree(self.home), before)


class TestFullLeaseOrdering(Base):
    def test_lease_released_after_contents_then_unlinked_then_rmdir(self):
        self.finished({"a": "DONE"})
        _write(self.state / "lease.lock", "")
        _write(self.state / "cli-runs" / "x", "x")
        seen = []
        real_release = CL._release

        def release(locks, sd):
            seen.append((sd in locks, sorted(os.listdir(sd))))
            real_release(locks, sd)
            seen.append((sd in locks, sorted(os.listdir(sd))))

        with mock.patch.object(CL, "_release", side_effect=release):
            code, rep = self.run_cli("--apply", "--full")
        self.assertEqual((code, rep["status"]), (0, "CLEANED"), rep)
        # Lock held while the rest went; lease still present at release.
        self.assertEqual(seen, [(True, ["lease.lock"]),
                                (False, ["lease.lock"])])
        self.assertFalse(self.home.exists())

    def test_lease_is_opened_writable_for_nfs_flock(self):
        _write(self.state / "lease.lock", "")
        fd = CL._lease_free(str(self.state))
        self.addCleanup(os.close, fd)
        self.assertEqual(fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE,
                         os.O_RDWR)

    def test_lease_held_by_cleanup_while_contents_are_removed(self):
        self.finished({"a": "DONE"})
        lock = _write(self.state / "lease.lock", "")
        probes = []
        real_remove = CL._remove

        def remove(path, boundary_root, errors, skip_names=(), forbidden=None):
            if skip_names:
                with open(str(lock)) as fh:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        probes.append("free")
                    except OSError:
                        probes.append("held")
            return real_remove(path, boundary_root, errors, skip_names,
                               forbidden)

        with mock.patch.object(CL, "_remove", side_effect=remove):
            code, rep = self.run_cli("--apply", "--full")
        self.assertEqual((code, rep["status"]), (0, "CLEANED"), rep)
        self.assertEqual(probes, ["held"])
        self.assertFalse(self.home.exists())


if __name__ == "__main__":
    unittest.main()
