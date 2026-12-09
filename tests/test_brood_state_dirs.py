#!/usr/bin/env python3
"""New runtime state is brood-*; an existing legacy hanig-* path keeps being used.

Rule under test, at every default state location: with neither spelling on
disk the brood- path is chosen; with only the legacy hanig- path on disk that
legacy path is chosen and nothing is moved; with both, brood- wins. Explicit
flags and BROOD_*/HANIG_* environment settings win over either default.
"""
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "skills"
GATE = SKILLS / "brood-review-gate" / "scripts"
SWARM = SKILLS / "brood-swarm" / "scripts"
ORCH = SKILLS / "brood-orchestrate" / "scripts"
PROJECT = SKILLS / "brood-project" / "scripts"
CONCLAVE = SKILLS / "brood-conclave" / "scripts"
for _path in (GATE, CONCLAVE, SWARM, ORCH, PROJECT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import coordinator_paths as CP  # noqa: E402
import tracker_audit as TA  # noqa: E402
import linear_sync as LS  # noqa: E402
import report  # noqa: E402
import merge_unit as MU  # noqa: E402
import review as R  # noqa: E402
import review_ledger as RL  # noqa: E402
import review_slurm as RS  # noqa: E402
import model_family as MF  # noqa: E402
import conclave as C  # noqa: E402

SCENARIOS = ("fresh", "legacy", "both")


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Case(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(os.path.realpath(temporary.name))
        self.home = self.tmp / "home"
        self.state = self.home / ".local" / "state"
        self.state.mkdir(parents=True)
        self.project = self.tmp / "project"
        self.project.mkdir()
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in [n for n in os.environ if n.startswith(("BROOD_", "HANIG_"))
                     or n == "XDG_STATE_HOME"]:
            del os.environ[name]  # restored by the patcher above

    def arrange(self, scenario, new, legacy, file=False):
        """Create the on-disk spelling(s) for SCENARIO; return the expected path."""
        made = {"fresh": (), "legacy": (legacy,), "both": (new, legacy)}[scenario]
        for path in made:
            if file:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("{}")
            else:
                path.mkdir(parents=True)
        return legacy if scenario == "legacy" else new

    def each(self, check):
        for scenario in SCENARIOS:
            with self.subTest(scenario=scenario):
                self.setUp()
                check(scenario)


class SwarmCoordinator(Case):
    def project_dirs(self, base):
        new_state, _runs = CP.default_paths(self.project, ())
        name = new_state.parent.name
        return (base / "brood-swarm" / "projects" / name,
                base / "hanig-swarm" / "projects" / name)

    def test_default_project_prefers_brood_and_falls_back_to_legacy(self):
        def check(scenario):
            new, legacy = self.project_dirs(self.state)
            self.assertEqual(new.parent.parent.name, "brood-swarm")
            want = self.arrange(scenario, new, legacy)
            self.assertEqual(CP.default_paths(self.project, ()),
                             (want / "state", want / "runs"))
            state, runs, _ = CP.resolve_paths(cwd=self.project, need_root=True)
            self.assertEqual((state, runs), (want / "state", want / "runs"))
        self.each(check)

    def test_temporary_base_falls_back_to_legacy(self):
        def check(scenario):
            temp = self.tmp / "tmpdir"
            temp.mkdir()
            new_base, legacy_base = temp / "brood-swarm-state", temp / "hanig-swarm-state"
            with mock.patch("tempfile.gettempdir", return_value=str(temp)):
                # HOME's state home is inside an operated worktree: temp is used.
                want_base = self.arrange(scenario, new_base, legacy_base)
                base = CP._external_base([self.home])
                self.assertEqual(base, want_base)
        self.each(check)

    def test_explicit_state_dir_and_root_win_over_legacy(self):
        _new, legacy = self.project_dirs(self.state)
        legacy.mkdir(parents=True)
        chosen = self.tmp / "explicit"
        state, runs, _ = CP.resolve_paths(state_dir=chosen / "s", root=chosen / "r",
                                          cwd=self.project, need_root=True)
        self.assertEqual((state, runs), (chosen / "s", chosen / "r"))


class LinearState(Case):
    def test_binding_prefers_brood_and_falls_back_to_legacy(self):
        def check(scenario):
            new = self.project / ".brood" / "linear-binding.json"
            legacy = self.project / ".hanig" / "linear-binding.json"
            want = self.arrange(scenario, new, legacy, file=True)
            self.assertEqual(TA.default_binding(self.project), want)
            self.assertEqual(report.tracker_sources(self.project, None),
                             {"binding": want})
            self.assertEqual(MU._default_binding(self.project), want)
        self.each(check)

    def test_operation_directory_prefers_brood_and_falls_back_to_legacy(self):
        def check(scenario):
            want = self.arrange(scenario, self.state / "brood-swarm" / "linear-ops",
                                self.state / "hanig-swarm" / "linear-ops")
            self.assertEqual(TA.operation_directory("w", "p"), want / "w" / "p")
        self.each(check)

    def test_operation_directory_falls_back_per_leaf_not_per_parent(self):
        # A new coordinator project creates brood-swarm/; legacy operation
        # records must still be found.
        (self.state / "brood-swarm" / "projects").mkdir(parents=True)
        legacy = self.state / "hanig-swarm" / "linear-ops"
        legacy.mkdir(parents=True)
        self.assertEqual(TA.operation_directory("w", "p"), legacy / "w" / "p")

    def test_operation_directory_environment_wins(self):
        (self.state / "hanig-swarm" / "linear-ops").mkdir(parents=True)
        with mock.patch.dict(os.environ, {"BROOD_LINEAR_OPS_DIR": "/b",
                                          "HANIG_LINEAR_OPS_DIR": "/h"}):
            self.assertEqual(TA.operation_directory("w", "p"), Path("/b/w/p"))
        with mock.patch.dict(os.environ, {"HANIG_LINEAR_OPS_DIR": "/h"}):
            self.assertEqual(TA.operation_directory("w", "p"), Path("/h/w/p"))

    def test_drain_lock_prefers_brood_and_falls_back_to_existing_lock(self):
        def check(scenario):
            name = "linear-drain-w-p.lock"
            want = self.arrange(scenario, self.state / "brood-swarm" / name,
                                self.state / "hanig-swarm" / name, file=True)
            self.assertEqual(LS.drain_lock_path("w", "p"), want)
        self.each(check)

    def test_drain_lock_ignores_a_bare_legacy_parent(self):
        (self.state / "hanig-swarm").mkdir()
        self.assertEqual(LS.drain_lock_path("w", "p"),
                         self.state / "brood-swarm" / "linear-drain-w-p.lock")


class ReviewGate(Case):
    def locations(self, xdg):
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg)}):
            return {"journal": R.review_journal_path().parent,
                    "rounds": RL.round_ledger_root().parent,
                    "slurm": RS.stage_root(dict(os.environ)).parent,
                    "routing": MF.snapshot_dir().parent}

    def test_every_gate_reader_selects_the_same_directory(self):
        def check(scenario):
            xdg = self.tmp / "xdg"
            xdg.mkdir()
            want = self.arrange(scenario, xdg / "brood-review-gate",
                                xdg / "hanig-review-gate")
            self.assertEqual(self.locations(xdg), dict.fromkeys(
                ("journal", "rounds", "slurm", "routing"), want))
        self.each(check)

    def test_home_state_without_xdg(self):
        def check(scenario):
            want = self.arrange(scenario, self.state / "brood-review-gate",
                                self.state / "hanig-review-gate")
            self.assertEqual(RL.round_ledger_root().parent, want)
            self.assertEqual(RS.stage_root({"HOME": str(self.home)}).parent, want)
            self.assertEqual(MF.snapshot_dir().parent, want)
        self.each(check)

    def test_committee_dir_prefers_brood_and_falls_back_to_legacy(self):
        def check(scenario):
            want = self.arrange(scenario, self.home / ".brood-committee",
                                self.home / ".hanig-committee")
            committee = load("_brood_state_committee_" + scenario,
                             GATE / "committee.py")
            self.assertEqual(committee.SESSIONS, want)
        self.each(check)

    def test_committee_environment_wins(self):
        (self.home / ".hanig-committee").mkdir()
        with mock.patch.dict(os.environ, {"HANIG_COMMITTEE_DIR": str(self.tmp / "h")}):
            committee = load("_brood_state_committee_env", GATE / "committee.py")
        self.assertEqual(committee.SESSIONS, self.tmp / "h")


class Conclave(Case):
    def test_state_dir_prefers_brood_and_falls_back_to_legacy(self):
        def check(scenario):
            xdg = self.tmp / "xdg"
            want = self.arrange(scenario, xdg / "brood-conclave", xdg / "hanig-conclave")
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg)}):
                self.assertEqual(C.state_dir(), want)
            self.assertTrue(want.is_dir())
            if scenario == "legacy":
                self.assertFalse((xdg / "brood-conclave").exists())
        self.each(check)


if __name__ == "__main__":
    unittest.main()
