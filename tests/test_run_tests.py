"""scripts/run_tests.py runs the same modules discovery does, isolates each
one, and fails the run when any module fails or runs nothing."""

import ast
import contextlib
import io
import importlib.util
import json
import os
import re
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from tests.watchdog_guard import guarded_main

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("run_tests", ROOT / "scripts" / "run_tests.py")
RT = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(RT)


def write_tree(root, files):
    for name, body in files.items():
        path = Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body))


PASSING = '''
    import unittest
    class T(unittest.TestCase):
        def test_ok(self):
            pass
        @unittest.skip("demo")
        def test_skipped(self):
            pass
    if __name__ == "__main__":
        unittest.main()
'''
FAILING = '''
    import unittest
    class T(unittest.TestCase):
        def test_bad(self):
            self.fail("boom")
'''
EMPTY = '''
    import unittest
'''
# Fails unless the runner gave it a fresh, private HOME/TMPDIR and no
# inherited variables.
ISOLATED = '''
    import os, tempfile, unittest
    class T(unittest.TestCase):
        def test_env(self):
            self.assertNotIn("RUN_TESTS_LEAK", os.environ)
            home = os.environ["HOME"]
            self.assertEqual(home, os.path.realpath(home))
            scratch = os.path.realpath(os.path.dirname(home))
            self.assertTrue(os.path.realpath(tempfile.gettempdir()).startswith(scratch))
            for key in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME",
                        "XDG_CACHE_HOME", "XDG_DATA_HOME", "TMPDIR"):
                path = os.environ[key]
                self.assertTrue(os.path.realpath(path).startswith(scratch), key)
                self.assertEqual(os.listdir(path), [], key)
                open(os.path.join(path, "marker"), "w").close()
'''


class TestDefaultWorkers(unittest.TestCase):
    def test_one_cpu_affinity_overrides_208_machine_cpus(self):
        with mock.patch.object(os, "sched_getaffinity", create=True,
                               return_value={7}) as affinity, \
                mock.patch.object(os, "cpu_count", return_value=208) as count:
            self.assertEqual(RT.default_workers(), 1)
            affinity.assert_called_once_with(0)
            count.assert_not_called()

    def test_eight_cpu_affinity(self):
        with mock.patch.object(os, "sched_getaffinity", create=True,
                               return_value=set(range(8))), \
                mock.patch.object(os, "cpu_count", return_value=208):
            self.assertEqual(RT.default_workers(), 8)

    def test_empty_affinity_still_gives_one_worker(self):
        with mock.patch.object(os, "sched_getaffinity", create=True,
                               return_value=set()):
            self.assertEqual(RT.default_workers(), 1)

    def test_without_affinity_uses_cpu_count_with_positive_floor(self):
        with mock.patch.object(os, "sched_getaffinity", create=True) as affinity:
            del os.sched_getaffinity
            try:
                for count, expected in ((4, 4), (None, 1), (0, 1), (-1, 1)):
                    with self.subTest(cpu_count=count), \
                            mock.patch.object(os, "cpu_count", return_value=count):
                        self.assertEqual(RT.default_workers(), expected)
            finally:
                os.sched_getaffinity = affinity


class TestModuleSet(unittest.TestCase):
    def test_matches_discovery_default_pattern(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_tree(tmp, {"test_a.py": "", "testb.py": "", "helper.py": "",
                             "test-c.py": "", "sub/test_d.py": ""})
            self.assertEqual(RT.discover_modules(tmp), ["test_a", "testb"])

    def test_tests_has_no_package_subdirectory_discovery_would_recurse_into(self):
        packages = [str(p.parent.relative_to(ROOT))
                    for p in (ROOT / "tests").glob("*/__init__.py")]
        self.assertEqual(packages, [], "discover would load test modules from "
                         "these packages, and run_tests.py would not")

    def test_discovery_load_agrees_on_a_sample_tree(self):
        names = set()
        loader = unittest.TestLoader()
        with tempfile.TemporaryDirectory() as tmp:
            write_tree(tmp, {"test_x.py": PASSING, "testy.py": PASSING,
                             "not_a_test.py": PASSING})
            sys.path.insert(0, tmp)
            try:
                suite = loader.discover(tmp, top_level_dir=tmp)
            finally:
                sys.path.remove(tmp)
                for name in ("test_x", "testy", "not_a_test"):
                    sys.modules.pop(name, None)

            def walk(s):
                for item in s:
                    if isinstance(item, unittest.TestSuite):
                        walk(item)
                    else:
                        names.add(type(item).__module__)
            walk(suite)
            self.assertEqual(sorted(names), RT.discover_modules(tmp))


class TestScheduling(unittest.TestCase):
    def test_slowest_first_and_unknown_modules_first(self):
        durations = {"test_fast": 1.0, "test_slow": 30.0, "test_mid": 5.0}
        self.assertEqual(
            RT.schedule(["test_fast", "test_new", "test_slow", "test_mid"], durations),
            ["test_new", "test_slow", "test_mid", "test_fast"])

    def test_bad_durations_file_means_no_durations(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "d.json"
            path.write_text("{not json")
            self.assertEqual(RT.load_durations(path), {})
            path.write_text(json.dumps({"test_a": 2, "test_b": "x"}))
            self.assertEqual(RT.load_durations(path), {"test_a": 2.0})


MANY = '''
    import unittest
    class T(unittest.TestCase):
        def test_a(self): __import__('time').sleep(0.6)
        def test_b(self): __import__('time').sleep(0.6)
        def test_c(self): __import__('time').sleep(0.1)
        def test_d(self): self.fail("chunk boom")
        def test_e(self): pass
'''


class TestSplit(unittest.TestCase):
    def test_chunks_cover_every_id_once(self):
        ids = ["t%d" % i for i in range(11)]
        parts = RT.chunk(ids, 4)
        self.assertEqual(len(parts), 4)
        self.assertEqual(sorted(sum(parts, [])), sorted(ids))
        self.assertEqual(RT.chunk(ids[:2], 6), [["t0"], ["t1"]])

    def test_split_modules_share_no_state_across_tests(self):
        for module, parts in RT.SPLIT.items():
            self.assertIs(type(parts), int, module)
            self.assertGreaterEqual(parts, 2, module)
            path = ROOT / "tests" / (module + ".py")
            self.assertTrue(path.is_file(), module)
            tree = ast.parse(path.read_text())
            shared = sorted({n.name for n in ast.walk(tree)
                             if isinstance(n, ast.FunctionDef)
                             and n.name in ("setUpClass", "tearDownClass", "load_tests")})
            self.assertEqual(shared, [], "%s cannot be split by test id" % module)

    def test_unlistable_split_module_runs_whole_and_reports_its_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_tree(root / "tests", {"test_broken.py": "import no_such_module_x\n"})
            plan, removed = RT.plan_jobs(["test_broken"], {}, split={"test_broken": 3},
                                         root=root)
            self.assertEqual(removed, 0)
            self.assertEqual([(j[0], j[2]) for j in plan], [("test_broken", None)])
            result = RT.run_module("test_broken", root=root)
            self.assertFalse(result["ok"])
            self.assertIn("no_such_module_x", result["output"])


class TestFast(unittest.TestCase):
    def test_excluded_tests_are_left_out_and_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_tree(root / "tests", {"test_many.py": MANY, "test_pass.py": PASSING})
            slow = {"test_many.T.test_a", "test_many.T.test_b"}
            plan, removed = RT.plan_jobs(["test_many", "test_pass"], {}, split={},
                                         root=root, exclude=slow)
            self.assertEqual(removed, 2)
            by_label = {j[0]: j[2] for j in plan}
            self.assertEqual(by_label["test_pass"], None)
            self.assertEqual(sorted(by_label["test_many"]),
                             ["test_many.T.test_c", "test_many.T.test_d", "test_many.T.test_e"])
            every = {"test_many.T.test_" + c for c in "abcde"}
            plan, removed = RT.plan_jobs(["test_many"], {}, split={}, root=root,
                                         exclude=every)
            self.assertEqual((plan, removed), ([], 5))

    def test_only_selectable_slow_ids_are_recorded(self):
        timed = {"test_m.T.test_slow": 9.0, "test_m.T.test_quick": 0.2,
                 "tests.review_sandbox_worker.DelegatedReviewTests.runTest": 30.0}
        self.assertEqual(RT.slow_entries(timed, ["test_m"]), {"test_m.T.test_slow": 9.0})

    def test_parse_timings(self):
        out = ("Slowest test durations\n" + "-" * 70 + "\n"
               "52.507s    test_x (test_m.TestX.test_x)\n"
               "0.100s     test_y (test_m.TestX.test_y)\n\nRan 2 tests in 52.6s\n")
        self.assertEqual(RT.parse_timings(out),
                         {"test_m.TestX.test_x": 52.507, "test_m.TestX.test_y": 0.1})
        self.assertEqual(RT.parse_timings("Ran 2 tests in 0.1s\nOK\n"), {})


class TestParse(unittest.TestCase):
    def test_summaries(self):
        self.assertEqual(RT.parse_result("...\nRan 3 tests in 0.1s\n\nOK (skipped=2)\n"),
                         (3, 2, "OK (skipped=2)"))
        self.assertEqual(
            RT.parse_result("Ran 1 test in 0.0s\n\nFAILED (failures=1, errors=2)\n"),
            (1, 0, "FAILED (failures=1, errors=2)"))
        self.assertEqual(RT.parse_result("Traceback ...\nImportError: x\n"), (0, 0, ""))


class TestVerdict(unittest.TestCase):
    def test_zero_tests_with_exit_zero_is_a_failure(self):
        # Python 3.9 to 3.11 exit 0 for a module with no tests; 3.12 exits 5.
        self.assertFalse(RT.module_ok(0, 0))
        self.assertFalse(RT.module_ok(1, 4))
        self.assertFalse(RT.module_ok(None, 4))
        self.assertTrue(RT.module_ok(0, 4))


class TestRunModule(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        write_tree(self.root / "tests", {"test_pass.py": PASSING, "test_fail.py": FAILING,
                                         "test_empty.py": EMPTY, "test_iso.py": ISOLATED})

    def test_outcomes(self):
        ok = RT.run_module("test_pass", root=self.root)
        self.assertTrue(ok["ok"], ok["output"])
        self.assertEqual((ok["ran"], ok["skipped"]), (2, 1))
        bad = RT.run_module("test_fail", root=self.root)
        self.assertFalse(bad["ok"])
        self.assertIn("boom", bad["output"])
        empty = RT.run_module("test_empty", root=self.root)
        self.assertFalse(empty["ok"], "a module that runs no tests must fail")

    def test_each_run_gets_a_fresh_private_environment(self):
        os.environ["RUN_TESTS_LEAK"] = "1"
        self.addCleanup(os.environ.pop, "RUN_TESTS_LEAK", None)
        for _ in range(2):  # the marker from the first run must not survive
            result = RT.run_module("test_iso", root=self.root)
            self.assertTrue(result["ok"], result["output"])

    def test_timeout_fails_the_module(self):
        write_tree(self.root / "tests", {"test_slow.py": '''
            import time, unittest
            class T(unittest.TestCase):
                def test_sleep(self):
                    time.sleep(30)
        '''})
        result = RT.run_module("test_slow", timeout=1, root=self.root)
        self.assertFalse(result["ok"])
        self.assertIn("timed out", result["output"])


class TestMain(unittest.TestCase):
    def test_default_and_explicit_jobs_reach_the_pool(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_tree(root / "tests", {"test_%s.py" % name: PASSING
                                       for name in ("a", "b", "c")})
            for argv, expected in (([], 1), (["-j", "3"], 3), (["--jobs", "3"], 3)):
                with self.subTest(argv=argv), \
                        mock.patch.object(os, "sched_getaffinity", create=True,
                                          return_value={7}), \
                        mock.patch.object(os, "cpu_count", return_value=208), \
                        mock.patch.object(RT.concurrent.futures, "ThreadPoolExecutor",
                                          wraps=RT.concurrent.futures.ThreadPoolExecutor) as pool:
                    code, out = self.run_main(root, argv)
                    self.assertEqual(code, 0, out)
                    pool.assert_called_once_with(expected)

    def test_nonpositive_jobs_are_usage_errors(self):
        for flag in ("-j", "--jobs"):
            for jobs in ("0", "-1", "-208"):
                with self.subTest(flag=flag, jobs=jobs):
                    err = io.StringIO()
                    with contextlib.redirect_stderr(err), \
                            mock.patch.object(RT, "discover_modules", return_value=[]), \
                            self.assertRaises(SystemExit) as exc:
                        RT.main([flag, jobs])
                    self.assertEqual(exc.exception.code, 2)
                    self.assertIn("--jobs must be at least 1", err.getvalue())

    def test_help_explains_default(self):
        out = io.StringIO()
        # Keep argparse from splitting API names inside words on narrow terminals.
        with mock.patch.dict(os.environ, {"COLUMNS": "200"}), \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as exc:
            RT.main(["--help"])
        self.assertEqual(exc.exception.code, 0)
        help_text = " ".join(out.getvalue().split())
        self.assertIn("parallel workers (default: len(os.sched_getaffinity(0)) "
                      "where available, otherwise os.cpu_count() or 1; minimum 1)",
                      help_text)

    def test_help_description_is_independent_of_terminal_width(self):
        # Exhaustive regression cases: narrow, conventional and wide terminals.
        for width in (30, 80, 200):
            with self.subTest(columns=width), \
                    mock.patch.dict(os.environ, {"COLUMNS": str(width)}):
                self.test_help_explains_default()

    def run_main(self, root, argv, split=None, shared=None):
        saved = (RT.ROOT, RT.TESTS, RT.DURATIONS, RT.SPLIT, RT.SLOW, RT.SLOW_SECONDS,
                 RT.SHARED)
        RT.SPLIT = split or {}
        RT.SHARED = shared
        RT.SLOW = root / "tests" / "slow_tests.json"
        RT.SLOW_SECONDS = 0.5
        RT.ROOT, RT.TESTS = root, root / "tests"
        RT.DURATIONS = RT.TESTS / "durations.json"
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                code = guarded_main(lambda: RT.main(argv))
        finally:
            (RT.ROOT, RT.TESTS, RT.DURATIONS, RT.SPLIT, RT.SLOW, RT.SLOW_SECONDS,
             RT.SHARED) = saved
        return code, out.getvalue()

    def test_exit_status_and_durations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_tree(root / "tests", {"test_pass.py": PASSING, "test_fail.py": FAILING})
            code, out = self.run_main(root, ["-j", "2", "test_pass"])
            self.assertEqual(code, 0, out)
            code, out = self.run_main(root, ["-j", "2", "--update-durations"])
            self.assertEqual(code, 1, out)
            self.assertIn("FAILED (1 modules: test_fail)", out)
            self.assertIn("boom", out)
            recorded = json.loads((root / "tests" / "durations.json").read_text())
            self.assertEqual(sorted(recorded), ["test_fail", "test_pass"])

    def test_split_module_runs_every_test_and_fails_with_its_chunk(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_tree(root / "tests", {"test_many.py": MANY})
            code, out = self.run_main(root, ["-j", "2", "--update-durations"],
                                      split={"test_many": 2})
            self.assertEqual(code, 1, out)
            self.assertIn("test_many[1/2]", out)
            self.assertIn("test_many[2/2]", out)
            self.assertIn("Ran 5 tests in 1 modules (2 processes)", out)
            self.assertIn("FAILED (1 modules: test_many)", out)
            self.assertIn("chunk boom", out)
            recorded = json.loads((root / "tests" / "durations.json").read_text())
            self.assertEqual(list(recorded), ["test_many"])
            chunks = [float(m) for m in re.findall(r"\s([\d.]+)s  test_many\[", out)]
            self.assertEqual(len(chunks), 2, out)
            self.assertAlmostEqual(recorded["test_many"], sum(chunks), delta=0.15)
            code, out = self.run_main(root, ["--no-split"], split={"test_many": 2})
            self.assertIn("Ran 5 tests in 1 modules (1 processes)", out)

    def test_fast_runs_everything_but_the_recorded_slow_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_tree(root / "tests", {"test_many.py": MANY})
            (root / "tests" / "slow_tests.json").write_text(
                json.dumps({"test_many.T.test_d": 9.0}))
            code, out = self.run_main(root, ["--fast"])
            self.assertEqual(code, 0, out)  # test_d, the failing one, was left out
            self.assertIn("Ran 4 tests", out)
            self.assertIn("[--fast: 1 slow tests not run]", out)
            with self.assertRaises(SystemExit):
                with contextlib.redirect_stderr(io.StringIO()):
                    self.run_main(root, ["--fast", "--update-durations"])

    @unittest.skipIf(sys.version_info < (3, 12), "unittest --durations needs 3.12")
    def test_update_durations_records_slow_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_tree(root / "tests", {"test_many.py": MANY})
            (root / "tests" / "slow_tests.json").write_text(
                json.dumps({"test_many.T.test_gone": 9.0, "test_other.T.test_x": 7.0}))
            self.run_main(root, ["--update-durations"])
            slow = json.loads((root / "tests" / "slow_tests.json").read_text())
            self.assertEqual(sorted(slow), ["test_many.T.test_a", "test_many.T.test_b",
                                            "test_other.T.test_x"])

    def test_unknown_module_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_tree(root / "tests", {"test_pass.py": PASSING})
            with self.assertRaises(SystemExit):
                with contextlib.redirect_stderr(io.StringIO()):
                    self.run_main(root, ["test_nope"])

    def test_module_env_isolates_all_xdg_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = RT.module_env(tmp, base={"PATH": "/usr/bin",
                                           "XDG_STATE_HOME": "/leaked/state",
                                           "XDG_CACHE_HOME": "/leaked/cache",
                                           "XDG_DATA_HOME": "/leaked/data"})
            root = Path(tmp)
            self.assertEqual(env["HOME"], str((root / "h").resolve()))
            self.assertTrue((root / "h").is_dir())
            for key, sub in (("XDG_CONFIG_HOME", "c"),
                             ("XDG_STATE_HOME", "s"), ("XDG_CACHE_HOME", "k"),
                             ("XDG_DATA_HOME", "d"), ("TMPDIR", "t")):
                self.assertEqual(env[key], str(root / sub))
                self.assertTrue((root / sub).is_dir())
            # Keep TMPDIR suffix compact for macOS 104-byte AF_UNIX paths.
            self.assertLessEqual(len(env["TMPDIR"]) - len(str(root)), 4)

    def test_module_env_keeps_tmpdir_lexical_across_short_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deep = root / ("x" * 80)
            deep.mkdir()
            short = root / "s"
            short.symlink_to(deep, target_is_directory=True)
            env = RT.module_env(short, base={"PATH": "/usr/bin"})
            self.assertEqual(env["TMPDIR"], str(short / "t"))
            self.assertEqual(env["HOME"], str((short / "h").resolve()))

    def test_plan_jobs_matches_unittest_discover_test_id_multiset(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            names = ("test_rt_parity_a", "test_rt_parity_b")
            write_tree(root / "tests", {
                names[0] + ".py": MANY,
                names[1] + ".py": PASSING,
            })
            saved = {name: sys.modules.pop(name, None) for name in names}
            loader = unittest.TestLoader()
            sys.path.insert(0, str(root / "tests"))
            try:
                suite = loader.discover(str(root / "tests"), top_level_dir=str(root / "tests"))
            finally:
                sys.path.remove(str(root / "tests"))
                for name, prev in saved.items():
                    if prev is None:
                        sys.modules.pop(name, None)
                    else:
                        sys.modules[name] = prev

            def walk(s):
                for item in s:
                    if isinstance(item, unittest.TestSuite):
                        yield from walk(item)
                    else:
                        yield item.id()

            discovered = sorted(walk(suite))
            modules = RT.discover_modules(root / "tests")
            jobs, removed = RT.plan_jobs(modules, {}, split={names[0]: 2}, root=root)
            self.assertEqual(removed, 0)
            planned = []
            for _label, module, ids, _weight, _expected in jobs:
                planned.extend(ids if ids is not None else RT.list_tests(module, root=root))
            self.assertEqual(sorted(planned), discovered)

    def test_release_validation_workflow_invokes_run_tests(self):
        workflow = (ROOT / ".github" / "workflows" / "release-validation.yml").read_text(encoding="utf-8")
        self.assertIn('python3 -B -u scripts/run_tests.py -j "$runner_jobs"', workflow)
        self.assertNotIn("unittest discover -s tests", workflow)


# A synthetic copy of the test_review / collection-guard arrangement. The
# shared library caches one expensive "worker" run per process and logs every
# launch; each test body logs its own execution. A MODE file in the tree root
# injects failures: "parent", "guard", "empty-run" (the delegate collects
# nothing when run, but lists normally) or "empty" (collects nothing at all).
SHARED_LIB = '''
    from pathlib import Path
    import sys
    ROOT = Path(__file__).resolve().parents[1]
    _RUN = None
    def mode():
        p = ROOT / "MODE"
        return p.read_text().strip() if p.exists() else ""
    def log(name, line):
        with open(str(ROOT / name), "a") as f:
            f.write(line + "\\n")
    def report():
        global _RUN
        if _RUN is None:
            log("launches.log", "launch")
            _RUN = {"collected": ["a", "b"]}
        return _RUN
'''
SHARED_DELEGATE = '''
    import sys, unittest
    import shared_lib
    class Delegated(unittest.TestCase):
        def runTest(self):
            shared_lib.log("bodies.log", "parent")
            self.assertIs(shared_lib.report(), shared_lib.report())
            self.assertNotEqual(shared_lib.mode(), "parent", "parent boom")
    def load_tests(loader, tests, pattern):
        m = shared_lib.mode()
        if m == "empty" or (m == "empty-run" and sys.argv[0] != "-c"):
            return unittest.TestSuite()
        return unittest.TestSuite([Delegated()])
'''
SHARED_HOST = '''
    import unittest
    import shared_lib
    class Guard(unittest.TestCase):
        def test_guard(self):
            shared_lib.log("bodies.log", "guard")
            self.assertTrue(shared_lib.report()["collected"])
            self.assertNotEqual(shared_lib.mode(), "guard", "guard boom")
    class Other(unittest.TestCase):
        def test_a(self):
            shared_lib.log("bodies.log", "host_a")
        def test_b(self):
            shared_lib.log("bodies.log", "host_b")
        def test_c(self):
            shared_lib.log("bodies.log", "host_c")
'''
SHARED_IDS = ("test_deleg", "test_host.Guard.test_guard")


class TestSharedReviewWorker(unittest.TestCase):
    """One supervised worker per run when the delegate and its guard are both
    selected; the guard and the delegated parent each run exactly once."""

    run_main = TestMain.run_main

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        write_tree(self.root / "tests", {
            "shared_lib.py": SHARED_LIB, "test_deleg.py": SHARED_DELEGATE,
            "test_host.py": SHARED_HOST, "test_iso.py": ISOLATED})

    def go(self, argv, mode="", split=None, slow=None):
        for name in ("launches.log", "bodies.log"):
            (self.root / name).unlink() if (self.root / name).exists() else None
        (self.root / "MODE").write_text(mode)
        if slow is not None:
            (self.root / "tests" / "slow_tests.json").write_text(json.dumps(slow))
        code, out = self.run_main(self.root, argv, split={"test_host": 2} if split is None
                                  else split, shared=SHARED_IDS)
        logs = []
        for name in ("launches.log", "bodies.log"):
            path = self.root / name
            logs.append(sorted(path.read_text().split()) if path.exists() else [])
        return code, out, logs[0], logs[1]

    ALL = ["guard", "host_a", "host_b", "host_c", "parent"]

    def test_default_run_launches_one_worker_and_runs_guard_and_parent_once(self):
        for argv, split in (([], None), (["test_deleg", "test_host"], None),
                            (["-j", "1", "test_host", "test_deleg"], None), ([], {})):
            with self.subTest(argv=argv, split=split):
                code, out, launches, bodies = self.go(argv, split=split)
                self.assertEqual(code, 0, out)
                self.assertEqual(launches, ["launch"], out)
                self.assertEqual(bodies, self.ALL, out)
                self.assertIn("test_deleg+guard", out)
                self.assertIn("Ran %d tests" % (6 if not argv else 5), out)

    def test_pair_holds_only_the_delegate_and_guard(self):
        jobs, removed = RT.plan_jobs(["test_deleg", "test_host", "test_iso"], {},
                                     split={"test_host": 2}, root=self.root,
                                     shared=SHARED_IDS)
        self.assertEqual(removed, 0)
        by_label = {j[0]: j for j in jobs}
        self.assertEqual(by_label["test_deleg+guard"][2], list(SHARED_IDS))
        self.assertEqual(by_label["test_deleg+guard"][4], 2)
        self.assertIsNone(by_label["test_iso"][2])
        self.assertIsNone(by_label["test_iso"][4])
        hosted = [t for j in jobs if j[1] == "test_host" for t in j[2]]
        self.assertEqual(sorted(hosted), ["test_host.Other.test_a", "test_host.Other.test_b",
                                          "test_host.Other.test_c"])
        self.assertNotIn("test_deleg", [j[1] for j in jobs if j[0] != "test_deleg+guard"])

    def test_failures_propagate_in_both_directions(self):
        for mode in ("parent", "guard"):
            with self.subTest(mode=mode):
                code, out, launches, bodies = self.go([], mode=mode)
                self.assertEqual(code, 1, out)
                self.assertEqual(launches, ["launch"], out)
                self.assertEqual(bodies, self.ALL, out)
                self.assertIn("%s boom" % mode, out)
                self.assertIn("FAILED (2 modules: test_deleg, test_host)", out)

    def test_a_delegate_collecting_nothing_fails_even_beside_a_passing_guard(self):
        code, out, launches, bodies = self.go([], mode="empty-run")
        self.assertEqual(code, 1, out)
        self.assertEqual(bodies, ["guard", "host_a", "host_b", "host_c"], out)
        self.assertIn("ran 1 tests, expected 2", out)
        self.assertIn("test_deleg+guard", out)
        # Unlistable as well: the old separate jobs, and the empty module fails.
        code, out, launches, bodies = self.go([], mode="empty")
        self.assertEqual(code, 1, out)
        self.assertNotIn("test_deleg+guard", out)
        self.assertIn("FAILED (1 modules: test_deleg)", out)
        self.assertEqual(launches, ["launch"], out)

    def test_subsets_run_only_what_was_selected(self):
        for argv, bodies_expected in ((["test_deleg"], ["parent"]),
                                      (["test_host"], ["guard", "host_a", "host_b", "host_c"]),
                                      (["test_iso"], [])):
            with self.subTest(argv=argv):
                code, out, launches, bodies = self.go(argv)
                self.assertEqual(code, 0, out)
                self.assertEqual(bodies, bodies_expected, out)
                self.assertEqual(launches, ["launch"] if bodies_expected else [], out)
                self.assertNotIn("+guard", out)

    def test_exceptional_modes_keep_separate_processes(self):
        # (argv, slow tests, bodies run, worker launches: one per process)
        cases = ((["--no-split"], {}, self.ALL, 2),
                 (["--timeout", "120"], {}, self.ALL, 2),
                 (["--update-durations"], {}, self.ALL, 2),
                 (["test_deleg", "test_host", "test_deleg"], {},
                  sorted(self.ALL + ["parent"]), 3),
                 (["--fast"], {"test_host.Guard.test_guard": 9.0},
                  ["host_a", "host_b", "host_c", "parent"], 1))
        for argv, slow, expected, launched in cases:
            with self.subTest(argv=argv):
                code, out, launches, bodies = self.go(argv, slow=slow)
                self.assertEqual(code, 0, out)
                self.assertNotIn("+guard", out)
                self.assertEqual(bodies, expected, out)
                self.assertEqual(len(launches), launched, out)

    def test_fast_exclusion_still_shares_when_the_guard_is_kept(self):
        code, out, launches, bodies = self.go(["--fast"], slow={"test_host.Other.test_a": 9.0})
        self.assertEqual(code, 0, out)
        self.assertEqual(launches, ["launch"], out)
        self.assertEqual(bodies, ["guard", "host_b", "host_c", "parent"], out)
        self.assertIn("[--fast: 1 slow tests not run]", out)

    def test_fast_stale_delegate_id_keeps_sharing_but_a_real_one_does_not(self):
        code, out, launches, bodies = self.go(
            ["--fast"], slow={"test_deleg.RemovedCase.test_old": 9.0})
        self.assertEqual(code, 0, out)
        self.assertEqual(launches, ["launch"], out)
        self.assertEqual(bodies, self.ALL, out)
        self.assertIn("test_deleg+guard", out)
        code, out, launches, bodies = self.go(
            ["--fast"], slow={"test_deleg.Delegated.runTest": 9.0})
        self.assertEqual(code, 0, out)
        self.assertNotIn("+guard", out)
        self.assertEqual(bodies, ["guard", "host_a", "host_b", "host_c"], out)

    def test_split_failure_names_the_selected_module_not_an_imported_case(self):
        write_tree(self.root / "tests", {
            "helper_cases.py": '''
                import unittest
                class Cases(unittest.TestCase):
                    def test_fail(self):
                        self.fail("imported boom")
                    def test_ok(self):
                        pass
            ''',
            "test_imports.py": "from helper_cases import Cases\n"})
        code, out, _launches, _bodies = self.go(["test_imports"],
                                                split={"test_imports": 2})
        self.assertEqual(code, 1, out)
        self.assertIn("imported boom", out)
        self.assertIn("FAILED (1 modules: test_imports)", out)

    def test_an_expected_zero_count_never_passes_an_empty_run(self):
        (self.root / "MODE").write_text("empty")
        result = RT.run_module("test_deleg", root=self.root, ids=list(SHARED_IDS),
                               label="test_deleg+guard", expected=0)
        self.assertFalse(result["ok"], result["output"])
        self.assertEqual(result["modules"], ["test_deleg", "test_host"])

    def test_real_pair_names_existing_modules_and_guard(self):
        delegate, guard = RT.SHARED
        self.assertIn(delegate, RT.discover_modules())
        module, cls, method = guard.split(".")
        source = (ROOT / "tests" / (module + ".py")).read_text()
        tree = ast.parse(source)
        found = [f for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == cls
                 for f in n.body if isinstance(f, ast.FunctionDef) and f.name == method]
        self.assertEqual(len(found), 1)
        # The guard method itself must call the shared worker's review_report,
        # directly, through an import alias, or as a module attribute.
        names = {"review_report"} | {
            a.asname for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
            for a in n.names if a.name == "review_report" and a.asname}
        calls = [c for c in ast.walk(found[0]) if isinstance(c, ast.Call) and (
            isinstance(c.func, ast.Name) and c.func.id in names
            or isinstance(c.func, ast.Attribute) and c.func.attr == "review_report")]
        self.assertTrue(calls, guard + " no longer calls review_report")


if __name__ == "__main__":
    unittest.main()
