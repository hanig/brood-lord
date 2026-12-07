"""The completion codebase audit gate in report.py.

A repository-bearing project completes only when every repository its code
units changed carries a full, ratified `clean` brood-conclave code-audit
verdict at its exact clean HEAD, or an owner waiver covers it. These tests
drive the real CLI against real Git repositories and the frozen PR 1 golden
fixtures, and pin that plain report.py stays informational.
"""
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scheduler_fixture import isolated_module_state_home as setUpModule  # noqa: E402
from scheduler_fixture import cleanup_module_path as tearDownModule  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "brood-project" / "scripts"
FIXTURES = ROOT / "tests" / "fixtures" / "completion_audit"
sys.path.insert(0, str(SCRIPTS))
import completion_audit as CA  # noqa: E402

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
       "-c", "commit.gpgsign=false"]


def fixture(name):
    return json.loads((FIXTURES / (name + ".json")).read_text())


def git(repo, *args):
    return subprocess.run(GIT + ["-C", str(repo)] + list(args), check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True).stdout.strip()


def make_repo(path, files=None):
    path.mkdir(parents=True)
    subprocess.run(GIT + ["init", "-q", str(path)], check=True)
    for name, text in (files or {"src/a.py": "x = 1\n"}).items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "init")
    return path


def verdict_for(repo, name="clean", repo_field=None):
    v = fixture(name)
    v["repo"] = str(repo_field or repo)
    v["commit"] = git(repo, "rev-parse", "HEAD")
    v["tree_sha"] = git(repo, "rev-parse", "HEAD^{tree}")
    return v


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # Deliberately NOT realpath'd: on macOS this is /var/..., which git
        # reports as /private/var/..., so repo matching is exercised too.
        self.tmp = Path(self._tmp.name)
        self.project = self.tmp / "project"
        self.project.mkdir()
        self.external = self.tmp / "external"
        self.env = dict(os.environ, XDG_STATE_HOME=str(self.tmp / "defaults"),
                        HOME=str(self.tmp))

    def plan(self, units, name="p", where=None):
        where = where or self.project
        (where / "plan.json").write_text(json.dumps(
            {"project": name, "units": units}))

    def write(self, name, obj):
        path = self.tmp / name
        path.write_text(obj if isinstance(obj, str) else json.dumps(obj))
        return str(path)

    def cli(self, *args, project=None):
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "report.py"),
             str(project or self.project),
             "--state-dir", str(self.external / "state"),
             "--root", str(self.external / "runs")] + [str(a) for a in args],
            cwd=str(self.tmp), env=self.env, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)

    def gate(self, *args):
        """(exit code, completion_audit) from --json --require-audit."""
        result = self.cli("--json", "--require-audit", *args)
        return result.returncode, json.loads(result.stdout)["completion_audit"]

    def one_repo(self, name="code"):
        repo = make_repo(self.tmp / name)
        self.plan([{"id": "c1", "kind": "code", "repo": str(repo)}])
        return repo


class TestVerdictValidator(unittest.TestCase):
    def test_every_golden_fixture_validates(self):
        names = sorted(p.stem for p in FIXTURES.glob("*.json"))
        self.assertEqual(names, ["clean", "critical_bugs_found", "focused",
                                 "incomplete", "unresolved_dispute"])
        for name in names:
            with self.subTest(fixture=name):
                self.assertEqual(CA.validate_verdict(fixture(name)), [])

    def test_unknown_schema_version_is_rejected(self):
        for version in (2, 0, "1", None):
            v = fixture("clean")
            v["schema_version"] = version
            with self.subTest(version=version):
                self.assertTrue(CA.validate_verdict(v))
        v = fixture("clean")
        del v["schema_version"]
        self.assertTrue(CA.validate_verdict(v))

    def test_inconsistent_verdicts_are_rejected(self):
        def mutate(name, fn):
            v = fixture(name)
            fn(v)
            return v
        cases = {
            "not an object": "clean",
            # The vote set shrinks with the roster, so only the seat floor
            # can refuse this one.
            "three seats": mutate("clean", lambda v: v["ratification"][
                "votes"].pop(v["roster"].pop()["seat"])),
            "unratified clean": mutate(
                "clean", lambda v: v["ratification"].update(ratified=False)),
            "failed read challenge": mutate(
                "clean", lambda v: v["roster"][0].update(read_challenge_passed=False)),
            "no files inspected": mutate(
                "clean", lambda v: v["roster"][1].update(inspected_files_count=0)),
            "invalid scope path": mutate(
                "clean", lambda v: v["roster"][2].update(invalid_scope_paths=["x"])),
            "seat did not answer": mutate(
                "clean", lambda v: v["roster"][3].update(status="failed")),
            "clean with a confirmed bug": mutate(
                "clean", lambda v: v.update(
                    confirmed_bugs=fixture("critical_bugs_found")["confirmed_bugs"])),
            "unverified snapshot": mutate(
                "clean", lambda v: v.update(snapshot_verified=False)),
            "uppercase commit": mutate(
                "clean", lambda v: v.update(commit=v["commit"].upper())),
            "short commit": mutate("clean", lambda v: v.update(commit="abc123")),
            "relative repo": mutate("clean", lambda v: v.update(repo="work")),
            "bad derived digest": mutate(
                "clean", lambda v: v["derived_from"].update({"board.json": "x"})),
            "missing scope_note": mutate("clean", lambda v: v.pop("scope_note")),
            "unknown status": mutate("clean", lambda v: v.update(status="ok")),
            "critical without a bug": mutate(
                "critical_bugs_found", lambda v: v.update(confirmed_bugs=[])),
            "dispute with a confirmed bug": mutate(
                "unresolved_dispute", lambda v: v.update(
                    confirmed_bugs=v["disputed_bugs"])),
            "incomplete without reasons": mutate(
                "incomplete", lambda v: v.update(incomplete_reasons=[])),
            "clean with reasons": mutate(
                "clean", lambda v: v.update(incomplete_reasons=["x"])),
            "bug without origins": mutate(
                "critical_bugs_found",
                lambda v: v["confirmed_bugs"][0].update(origin_finding_ids=[])),
            "bug without votes": mutate(
                "critical_bugs_found", lambda v: v["confirmed_bugs"][0].pop("votes")),
            "focused without focus": mutate(
                "focused", lambda v: v["scope"].update(focus=[])),
            "full with a focus": mutate(
                "clean", lambda v: v["scope"].update(focus=["src"])),
            "full with an outside_focus exclusion": mutate(
                "clean", lambda v: v["scope"].update(excluded=[
                    {"path": "src/critical.py", "reason": "outside_focus"}])),
        }
        for label, v in cases.items():
            with self.subTest(case=label):
                self.assertTrue(CA.validate_verdict(
                    "not an object" if label == "not an object" else v))


class TestWaiverValidator(Base):
    GOOD = {"schema_version": 1, "approver": "Owner", "reason": "spike repo",
            "date": "2026-12-06", "scope": "*"}

    def test_valid_waivers_load(self):
        for change in ({}, {"scope": "all"}, {"scope": ["../code"]},
                       {"date": "2026-12-06T10:00:00Z"}, {"project": "p"}):
            with self.subTest(change=change):
                path = self.write("w.json", dict(self.GOOD, **change))
                waiver, errors = CA.load_waiver(path)
                self.assertEqual(errors, [])
                self.assertIsNotNone(waiver)

    def test_invalid_waivers_are_refused_with_a_reason(self):
        cases = {
            "bare string": '"waived"',
            "not json": "{approver: owner",
            "no approver": dict(self.GOOD, approver=""),
            "no reason": {k: v for k, v in self.GOOD.items() if k != "reason"},
            "bad date": dict(self.GOOD, date="last tuesday"),
            "empty scope list": dict(self.GOOD, scope=[]),
            "unknown scope word": dict(self.GOOD, scope="everything"),
            "schema 2": dict(self.GOOD, schema_version=2),
            "blank project": dict(self.GOOD, project=""),
        }
        for label, body in cases.items():
            with self.subTest(case=label):
                waiver, errors = CA.load_waiver(self.write("w.json", body))
                self.assertIsNone(waiver)
                self.assertTrue(errors)
        waiver, errors = CA.load_waiver(str(self.tmp / "absent.json"))
        self.assertIsNone(waiver)
        self.assertIn("unreadable", errors[0])


class TestDiscoveryAndFreshness(Base):
    def test_no_code_unit_is_not_applicable(self):
        found = CA.discover_plan_repos(
            {"units": [{"id": "s", "kind": "slurm"}]}, str(self.project))
        self.assertEqual(found, {"applicable": False, "repos": [],
                                 "unresolvable": [], "plan_error": None})

    def test_missing_or_malformed_units_are_a_plan_error(self):
        for plan in ({}, {"units": "corrupted"}, {"units": None},
                     {"units": [{"id": "c", "kind": "code"}, "x"]}, [], None):
            with self.subTest(plan=plan):
                found = CA.discover_plan_repos(plan, str(self.project))
                self.assertTrue(found["plan_error"])
                ca = CA.evaluate_completion_audit(plan, str(self.project))
                self.assertIs(ca["eligible"], False)
                self.assertEqual(ca["summary_status"], "INVALID PLAN")
                self.assertIn(found["plan_error"], ca["errors"])

    def test_missing_and_non_git_repos_are_unresolvable(self):
        (self.tmp / "plain").mkdir()
        found = CA.discover_plan_repos({"units": [
            {"id": "a", "kind": "code"},
            {"id": "b", "kind": "code", "repo": "  "},
            {"id": "c", "kind": "code", "repo": str(self.tmp / "plain")},
            {"id": "d", "kind": "code", "repo": str(self.tmp / "absent")},
        ]}, str(self.project))
        self.assertTrue(found["applicable"])
        self.assertEqual(found["repos"], [])
        self.assertEqual([u["unit_id"] for u in found["unresolvable"]],
                         ["a", "b", "c", "d"])

    def test_repos_dedupe_by_toplevel_in_first_seen_order(self):
        one, two = make_repo(self.tmp / "one"), make_repo(self.tmp / "two")
        found = CA.discover_plan_repos({"units": [
            {"id": "a", "kind": "code", "repo": "../two"},
            {"id": "b", "kind": "code", "repo": str(one / "src")},
            {"id": "c", "kind": "code", "repo": str(two)},
        ]}, str(self.project))
        self.assertEqual(found["repos"], [
            {"repo": os.path.realpath(str(two)), "unit_ids": ["a", "c"]},
            {"repo": os.path.realpath(str(one)), "unit_ids": ["b"]}])

    def test_freshness_states(self):
        repo = make_repo(self.tmp / "code")
        head = git(repo, "rev-parse", "HEAD")
        self.assertEqual(CA.check_repo_freshness(repo, head)["freshness"], "FRESH")
        (repo / "new.py").write_text("y = 2\n")
        dirty = CA.check_repo_freshness(repo, head)
        self.assertEqual((dirty["freshness"], dirty["dirty"]), ("DIRTY", True))
        self.assertEqual(CA.check_repo_freshness(
            repo, head, own_outputs=[str(repo / "new.py")])["freshness"], "FRESH")
        os.remove(repo / "new.py")
        (repo / "src" / "a.py").write_text("x = 3\n")
        self.assertEqual(CA.check_repo_freshness(repo, head)["freshness"], "DIRTY")
        # A modified tracked file stays dirty even at the report's own path.
        self.assertEqual(CA.check_repo_freshness(
            repo, head, own_outputs=[str(repo / "src" / "a.py")])["freshness"],
            "DIRTY")
        git(repo, "commit", "-q", "-am", "next")
        stale = CA.check_repo_freshness(repo, head)
        self.assertEqual(stale["freshness"], "STALE")
        self.assertNotEqual(stale["head"], head)
        (self.tmp / "plain").mkdir()
        unreadable = CA.check_repo_freshness(self.tmp / "plain", head)
        self.assertEqual(unreadable["freshness"], "REPO_UNREADABLE")
        self.assertIsNone(unreadable["head"])


class TestReportInformational(Base):
    def test_plain_report_exits_zero_and_renders_every_format(self):
        self.one_repo()
        result = self.cli("--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        for key in ("schema_version", "verdict", "why", "units", "gaps",
                    "tracker_section", "completion_audit"):
            self.assertIn(key, data)
        self.assertEqual(data["completion_audit"]["summary_status"], "NOT RUN")
        for flag in ((), ("--fragment",)):
            out = self.tmp / ("r%d.html" % len(flag))
            result = self.cli("--out", out, *flag)
            self.assertEqual(result.returncode, 0, result.stderr)
            page = out.read_text()
            self.assertIn("Completion Codebase Audit", page)
            self.assertIn(">NOT RUN<", page)
            self.assertEqual(page.startswith("<!doctype"), not flag)

    def test_plain_report_stays_zero_on_blocking_verdicts(self):
        repo = self.one_repo()
        audit = self.write("v.json", verdict_for(repo, "critical_bugs_found"))
        result = self.cli("--json", "--completion-audit", audit)
        self.assertEqual(result.returncode, 0, result.stderr)
        ca = json.loads(result.stdout)["completion_audit"]
        self.assertEqual(ca["summary_status"], "BLOCKED (CRITICAL_BUGS_FOUND)")
        self.assertFalse(ca["eligible"])


class TestRequireAudit(Base):
    def test_no_audit_refuses_with_a_reason_and_still_writes(self):
        self.one_repo()
        out = self.tmp / "r.html"
        result = self.cli("--require-audit", "--out", out)
        self.assertEqual(result.returncode, 1)
        self.assertIn("completion audit refused (NOT RUN)", result.stderr)
        self.assertTrue(out.is_file())

    def test_fresh_full_clean_passes_in_html_fragment_and_json(self):
        repo = self.one_repo()
        audit = self.write("v.json", verdict_for(repo))
        code, ca = self.gate("--completion-audit", audit)
        self.assertEqual(code, 0)
        self.assertEqual(ca["summary_status"], "CLEAN")
        row, = ca["repos"]
        self.assertEqual((row["verdict_status"], row["scope_kind"],
                          row["freshness"], row["display_status"]),
                         ("clean", "full", "FRESH", "CLEAN"))
        for flag in ((), ("--fragment",)):
            out = self.tmp / ("r%d.html" % len(flag))
            result = self.cli("--require-audit", "--completion-audit", audit,
                              "--out", out, *flag)
            self.assertEqual(result.returncode, 0, result.stderr)
            page = out.read_text()
            self.assertIn(">CLEAN<", page)
            self.assertIn(row["audited_commit"], page)

    def test_each_blocking_verdict_refuses(self):
        expected = {"critical_bugs_found": "CRITICAL_BUGS_FOUND",
                    "unresolved_dispute": "UNRESOLVED_DISPUTE",
                    "incomplete": "INCOMPLETE", "focused": "FOCUSED"}
        repo = self.one_repo()
        for name, status in expected.items():
            with self.subTest(fixture=name):
                audit = self.write("v.json", verdict_for(repo, name))
                code, ca = self.gate("--completion-audit", audit)
                self.assertEqual(code, 1)
                self.assertEqual(ca["repos"][0]["display_status"], status)
                self.assertEqual(ca["repos"][0]["freshness"], "FRESH")
        out = self.tmp / "r.html"
        audit = self.write("v.json", verdict_for(repo, "critical_bugs_found"))
        self.cli("--completion-audit", audit, "--out", out)
        page = out.read_text()
        self.assertIn("src/eval.py:3-5", page)
        self.assertIn("scaler fit on all rows", page)

    def test_stale_and_dirty_clean_verdicts_refuse(self):
        repo = self.one_repo()
        audit = self.write("v.json", verdict_for(repo))
        (repo / "untracked.py").write_text("z = 1\n")
        code, ca = self.gate("--completion-audit", audit)
        self.assertEqual((code, ca["repos"][0]["display_status"]), (1, "DIRTY"))
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "after audit")
        code, ca = self.gate("--completion-audit", audit)
        self.assertEqual((code, ca["repos"][0]["display_status"]), (1, "STALE"))
        self.assertEqual(ca["repos"][0]["verdict_status"], "clean")

    def test_every_repository_needs_its_own_verdict(self):
        one, two = make_repo(self.tmp / "one"), make_repo(self.tmp / "two")
        self.plan([{"id": "a", "kind": "code", "repo": str(one)},
                   {"id": "b", "kind": "code", "repo": "../two"}])
        first = self.write("v1.json", verdict_for(one))
        second = self.write("v2.json", verdict_for(two))
        code, ca = self.gate("--completion-audit", first)
        self.assertEqual(code, 1)
        self.assertEqual([r["display_status"] for r in ca["repos"]],
                         ["CLEAN", "NOT RUN"])
        code, ca = self.gate("--completion-audit", first,
                             "--completion-audit", second)
        self.assertEqual((code, ca["summary_status"]), (0, "CLEAN"))

    def test_symlinked_verdict_path_matches_the_plan_repo(self):
        repo = self.one_repo()
        alias = self.tmp / "alias"
        alias.symlink_to(repo)
        audit = self.write("v.json", verdict_for(repo, repo_field=alias))
        code, ca = self.gate("--completion-audit", audit)
        self.assertEqual((code, ca["unmatched_audits"]), (0, []))

    def test_invalid_duplicate_and_unmatched_audits(self):
        repo = self.one_repo()
        bad = verdict_for(repo)
        bad["schema_version"] = 2
        code, ca = self.gate("--completion-audit", self.write("bad.json", bad))
        self.assertEqual((code, ca["repos"][0]["display_status"]), (1, "INVALID"))
        code, ca = self.gate("--completion-audit", self.write("junk.json", "{"))
        self.assertEqual(code, 1)
        self.assertTrue(ca["errors"])
        good = self.write("v.json", verdict_for(repo))
        code, ca = self.gate("--completion-audit", good, "--completion-audit", good)
        self.assertEqual(code, 1)
        self.assertIn("second verdict", " ".join(ca["errors"]))
        other = make_repo(self.tmp / "other")
        stray = self.write("s.json", verdict_for(other))
        code, ca = self.gate("--completion-audit", good, "--completion-audit", stray)
        self.assertEqual(code, 0)
        self.assertEqual(len(ca["unmatched_audits"]), 1)

    def test_owner_waivers(self):
        one, two = make_repo(self.tmp / "one"), make_repo(self.tmp / "two")
        self.plan([{"id": "a", "kind": "code", "repo": str(one)},
                   {"id": "b", "kind": "code", "repo": str(two)}])
        base = dict(TestWaiverValidator.GOOD)
        code, ca = self.gate("--completion-audit-waived", self.write("w.json", base))
        self.assertEqual((code, ca["summary_status"]), (0, "WAIVED"))
        self.assertEqual(ca["repos"][0]["waiver"]["approver"], "Owner")
        out = self.tmp / "r.html"
        self.cli("--completion-audit-waived", self.write("w.json", base),
                 "--out", out)
        self.assertIn("spike repo", out.read_text())
        partial = self.write("w.json", dict(base, scope=["../two"]))
        code, ca = self.gate("--completion-audit-waived", partial)
        self.assertEqual(code, 1)
        self.assertEqual([r["display_status"] for r in ca["repos"]],
                         ["NOT RUN", "WAIVED"])
        code, ca = self.gate("--completion-audit-waived", partial,
                             "--completion-audit", self.write("v.json", verdict_for(one)))
        self.assertEqual((code, ca["summary_status"]), (0, "CLEAN"))
        for label, body in (("malformed", "{"),
                            ("no approver", dict(base, approver="")),
                            ("other project", dict(base, project="q"))):
            with self.subTest(waiver=label):
                code, ca = self.gate("--completion-audit-waived",
                                     self.write("w.json", body))
                self.assertEqual(code, 1)
                self.assertTrue(ca["errors"])

    def test_full_scope_with_outside_focus_exclusion_refuses(self):
        repo = self.one_repo()
        v = verdict_for(repo)
        v["scope"]["excluded"] = [{"path": "src/critical.py",
                                   "reason": "outside_focus"}]
        code, ca = self.gate("--completion-audit", self.write("v.json", v))
        self.assertEqual(code, 1)
        self.assertEqual(ca["repos"][0]["display_status"], "INVALID")
        self.assertFalse(ca["eligible"])

    def test_missing_or_corrupt_plan_refuses(self):
        code, ca = self.gate()
        self.assertEqual((code, ca["summary_status"]), (1, "INVALID PLAN"))
        result = self.cli("--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        (self.project / "plan.json").write_text(json.dumps({"units": "x"}))
        code, ca = self.gate()
        self.assertEqual((code, ca["summary_status"]), (1, "INVALID PLAN"))
        self.assertFalse(ca["eligible"])

    def test_not_applicable_and_unresolvable_plans(self):
        self.plan([{"id": "s", "kind": "slurm", "outputs": ["o"]}])
        code, ca = self.gate()
        self.assertEqual((code, ca["summary_status"]), (0, "NOT APPLICABLE"))
        code, ca = self.gate("--completion-audit", self.write("junk.json", "{"))
        self.assertEqual(code, 1)
        (self.tmp / "plain").mkdir()
        self.plan([{"id": "c", "kind": "code", "repo": "../plain"}])
        waiver = self.write("w.json", TestWaiverValidator.GOOD)
        code, ca = self.gate("--completion-audit-waived", waiver)
        self.assertEqual(code, 1)
        self.assertEqual(ca["repos"][0]["display_status"], "UNRESOLVABLE_REPO")

    def test_a_report_written_into_the_audited_repo_passes_twice(self):
        repo = make_repo(self.tmp / "code", {"src/a.py": "x = 1\n"})
        self.plan([{"id": "c1", "kind": "code", "repo": "."}], where=repo)
        git(repo, "add", "plan.json")
        git(repo, "commit", "-q", "-m", "plan")
        audit = self.write("v.json", verdict_for(repo))
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                result = self.cli("--require-audit", "--completion-audit",
                                  audit, project=repo)
                self.assertEqual(result.returncode, 0, result.stderr)
        (repo / "stray.py").write_text("")
        result = self.cli("--require-audit", "--completion-audit", audit,
                          project=repo)
        self.assertEqual(result.returncode, 1)
        self.assertIn("DIRTY", result.stderr)

    def test_a_dot_dot_prefixed_report_in_the_repo_passes_twice(self):
        # "..report.html" lives inside the repo; only a ".." path component
        # means outside it.
        repo = make_repo(self.tmp / "code", {"src/a.py": "x = 1\n"})
        self.plan([{"id": "c1", "kind": "code", "repo": "."}], where=repo)
        git(repo, "add", "plan.json")
        git(repo, "commit", "-q", "-m", "plan")
        audit = self.write("v.json", verdict_for(repo))
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                result = self.cli("--require-audit", "--completion-audit",
                                  audit, "--out", repo / "..report.html",
                                  project=repo)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_repo_whose_name_ends_in_a_space_passes(self):
        repo = self.one_repo("code ")
        audit = self.write("v.json", verdict_for(repo))
        code, ca = self.gate("--completion-audit", audit)
        self.assertEqual(code, 0, ca)
        self.assertEqual(ca["summary_status"], "CLEAN")
        row, = ca["repos"]
        self.assertEqual(row["freshness"], "FRESH")
        self.assertTrue(row["repo"].endswith("code "), row["repo"])

    def test_an_out_over_a_tracked_file_is_refused_untouched(self):
        repo = self.one_repo()
        audit = self.write("v.json", verdict_for(repo))
        source = repo / "src" / "a.py"
        before = source.read_bytes()
        link = self.tmp / "link.html"
        os.symlink(str(source), str(link))
        hardlink = self.tmp / "ext.html"  # outside the repo, same inode
        os.link(str(source), str(hardlink))
        targets = [source, link, hardlink]
        if os.path.exists(str(repo / "SRC" / "A.PY")):  # case-insensitive fs
            targets.append(repo / "SRC" / "A.PY")
        for out in targets:
            for flag in ((), ("--fragment",)):
                with self.subTest(out=str(out), flag=flag):
                    result = self.cli("--require-audit", "--completion-audit",
                                      audit, "--out", out, *flag)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("would overwrite a tracked file in audited "
                                  "repository", result.stderr)
                    self.assertEqual(source.read_bytes(), before)
                    self.assertEqual(git(repo, "status", "--porcelain",
                                         "--untracked-files=all"), "")
        # An untracked report path in the same repository is still allowed.
        result = self.cli("--require-audit", "--completion-audit", audit,
                          "--out", repo / "src" / "report.html")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_case_variant_of_a_tracked_path_is_judged_exactly(self):
        repo = make_repo(self.tmp / "code", {"src/a.py": "x = 1\n"})
        top = CA.git_toplevel(str(repo))
        variant = os.path.join(top, "src", "A.py")
        # The tracked file is gone from disk, so no inode can match: only a
        # case-folded pathspec would refuse the distinct path src/A.py.
        os.unlink(os.path.join(top, "src", "a.py"))
        self.assertIsNone(CA.tracked_output_error([top], variant))
        self.assertIsNotNone(CA.tracked_output_error(
            [top], os.path.join(top, "src", "a.py")))
        git(repo, "checkout", "--", "src/a.py")
        # Present again: an existing alias (case-insensitive filesystem) is
        # the tracked file and refuses; a distinct absent path is allowed.
        expect = os.path.exists(variant)
        self.assertEqual(CA.tracked_output_error([top], variant) is not None,
                         expect)
        self.assertIsNone(CA.tracked_output_error([None, "", top], os.path.join(
            top, "src", "new.html")))

    def test_a_code_unit_without_a_repo_refuses_without_crashing(self):
        (self.project / "plan.json").write_text(json.dumps(
            {"project": "p", "units": [{"id": "c1", "kind": "code"}]}))
        out = self.tmp / "r.html"
        result = self.cli("--require-audit", "--out", out)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("UNRESOLVABLE_REPO", out.read_text())
        self.assertIn("completion audit refused", result.stderr)

    def test_an_untracked_symlink_out_in_the_repo_passes_twice(self):
        repo = make_repo(self.tmp / "code", {"src/a.py": "x = 1\n"})
        self.plan([{"id": "c1", "kind": "code", "repo": "."}], where=repo)
        git(repo, "add", "plan.json")
        git(repo, "commit", "-q", "-m", "plan")
        audit = self.write("v.json", verdict_for(repo))
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        os.symlink(str(elsewhere / "out.html"), str(repo / "report.html"))
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                result = self.cli("--require-audit", "--completion-audit",
                                  audit, "--out", repo / "report.html",
                                  project=repo)
                self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((elsewhere / "out.html").is_file())

if __name__ == "__main__":
    unittest.main()
