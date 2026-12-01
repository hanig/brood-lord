"""brood-hillclimb check_seeding.py: static seeding screen and interleaved live probe."""
import contextlib
import importlib.util
import io
import json
import os
import shlex
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from tests.watchdog_guard import guarded_main

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "brood-hillclimb"
SCRIPT = SKILL / "scripts" / "check_seeding.py"

_spec = importlib.util.spec_from_file_location("_check_seeding_test", SCRIPT)
cs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cs)

# argv: seed mode log [cache_dir]; mode picks the value, the log records each invocation.
FIXTURE = textwrap.dedent("""
    import json, os, sys, time
    seed, mode, log = int(sys.argv[1]), sys.argv[2], sys.argv[3]
    cache = sys.argv[4] if len(sys.argv) > 4 else ""
    n = sum(1 for _ in open(log)) if os.path.exists(log) else 0
    names = ("NUMBA_CACHE_DIR", "TRITON_CACHE_DIR", "TORCHINDUCTOR_CACHE_DIR")
    env = {k: os.environ.get(k) for k in names}
    with open(log, "a") as fh:
        fh.write(json.dumps({"seed": seed, "cache": cache, "env": env,
                             "listing": sorted(os.listdir(env[names[0]]))}) + "\\n")
    if mode == "healthy":
        print("loss", seed + 0.25)
    elif mode == "ignore":
        print("metric 0.5")
    elif mode == "noisy":
        print(seed * 0.001 + n * 10)
    elif mode == "zero":
        print([1.0, 2.0, 3.0, 2.0][n])
    elif mode == "fail":
        sys.exit(4)
    elif mode == "sleep":
        time.sleep(30)
    elif mode == "words":
        print("no number here")
    elif mode == "nan":
        print("epoch 3 loss nan")
    elif mode == "inf":
        print("value 1e999")
    elif mode == "json":
        print("warming up 42")
        print(json.dumps({"acc": seed / 1000.0, "step": 7}))
    elif mode == "regex":
        print("metric=%d.5 done 7" % seed)
    elif mode == "huge":
        print(["1e308", "1e308", "1.1e308", "1.1e308"][n])
    elif mode == "extremes":
        print(["-1e308", "1e308", "-1e308", "1e308"][n])
""")


def run_main(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = guarded_main(lambda: cs.main(argv))
    return code, out.getvalue(), err.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(os.path.realpath(temp.name))

    def write(self, rel, source):
        path = self.tmp / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source))
        return path

    def scan(self, *paths):
        code, out, _ = run_main(["--scan-only", "--json", "--scan"] + [str(p) for p in paths])
        self.assertEqual(code, 0)
        return json.loads(out)

    def cats(self, report):
        return [(r["line"], r["category"], r["symbol"]) for r in report["findings"]]


class TestStaticScan(Base):
    def test_aliased_imports_resolve(self):
        path = self.write("a.py", """\
            import random as r
            from numpy.random import default_rng
            import numpy as np
            r.seed(0)
            rng = default_rng()
            np.random.default_rng(3)
            """)
        self.assertEqual(self.cats(self.scan(path)), [
            (4, "constant_seed", "random.seed"),
            (5, "unseeded_rng", "numpy.random.default_rng"),
            (6, "constant_seed", "numpy.random.default_rng")])

    def test_constant_versus_dynamic_seed(self):
        dynamic = self.write("dyn.py", """\
            import random, torch
            import numpy as np
            random.seed(args.seed)
            np.random.seed(seed)
            torch.manual_seed(cfg.seed + rank)
            run(seed=args.seed, random_state=rs)
            """)
        self.assertEqual(self.scan(dynamic)["findings"], [])
        const = self.write("const.py", """\
            import torch
            torch.manual_seed(0)
            torch.cuda.manual_seed_all(-1)
            make_env(seed=42)
            torch.manual_seed(args.seed)
            """)
        report = self.scan(const)
        self.assertEqual(self.cats(report), [
            (2, "constant_seed", "torch.manual_seed"),
            (3, "constant_seed", "torch.cuda.manual_seed_all"),
            (4, "constant_seed", "seed=")])
        self.assertTrue(all("parameterized seeding also present" in r["detail"] for r in report["findings"]))
        alone = self.write("alone.py", "import random\nrandom.seed(7)\n")
        self.assertIn("no parameterized seeding", self.scan(alone)["findings"][0]["detail"])

    def test_comments_docstrings_and_strings_never_match(self):
        path = self.write("trap.py", '''\
            """random.seed(0); np.random.default_rng(); os.urandom(8)"""
            import random
            # random.seed(0)  torch.manual_seed(1)  uuid.uuid4()
            NOTE = "train_test_split(X, y) DataLoader(ds, shuffle=True)"
            def f():
                """time.time() feeds random.seed(int(time.time()))"""
                return NOTE
            ''')
        report = self.scan(path)
        self.assertEqual((report["findings"], report["files_scanned"]), ([], 1))

    def test_dataloader_needs_generator_and_worker_init(self):
        path = self.write("dl.py", """\
            from torch.utils.data import DataLoader
            import torch
            DataLoader(ds, shuffle=True)
            DataLoader(ds, num_workers=4)
            DataLoader(ds, shuffle=True, generator=g, num_workers=4, worker_init_fn=w)
            torch.utils.data.DataLoader(ds, shuffle=False, num_workers=0)
            DataLoader(ds, **opts)
            """)
        details = [(r["line"], r["detail"]) for r in self.scan(path)["findings"]]
        self.assertEqual(details, [(3, "shuffle=True without generator="),
                                   (4, "num_workers > 0 without worker_init_fn=")])

    def test_sklearn_random_state(self):
        path = self.write("sk.py", """\
            from sklearn.model_selection import train_test_split, KFold
            from sklearn.ensemble import RandomForestClassifier as RFC
            import umap
            train_test_split(X, y)
            KFold(5, shuffle=True, random_state=None)
            RFC(n_estimators=10, random_state=args.seed)
            umap.UMAP()
            """)
        self.assertEqual(self.cats(self.scan(path)), [
            (4, "unseeded_rng", "sklearn.model_selection.train_test_split"),
            (5, "unseeded_rng", "sklearn.model_selection.KFold"),
            (7, "unseeded_rng", "umap.UMAP")])

    def test_kfold_judged_only_when_shuffling(self):
        path = self.write("folds.py", """\
            from sklearn.model_selection import KFold, StratifiedKFold, train_test_split
            KFold(n_splits=5)
            StratifiedKFold(n_splits=5, shuffle=False)
            train_test_split(X, y, shuffle=False)
            KFold(n_splits=5, shuffle=True)
            StratifiedKFold(n_splits=5, shuffle=True)
            KFold(n_splits=5, shuffle=True, random_state=args.seed)
            train_test_split(X, y, shuffle=True)
            """)
        self.assertEqual(self.cats(self.scan(path)), [
            (5, "unseeded_rng", "sklearn.model_selection.KFold"),
            (6, "unseeded_rng", "sklearn.model_selection.StratifiedKFold"),
            (8, "unseeded_rng", "sklearn.model_selection.train_test_split")])
        quiet = self.write("quiet.py", """\
            from sklearn.model_selection import KFold, train_test_split
            KFold(n_splits=5)
            train_test_split(X, y, shuffle=False)
            """)
        self.assertEqual(self.scan(quiet)["findings"], [])

    def test_string_and_bytes_seed_literals_are_constant(self):
        path = self.write("strseed.py", """\
            import random
            random.seed("fixed")
            random.seed(b"fixed")
            random.seed(args.seed)
            run(seed="auto")
            """)
        report = self.scan(path)
        self.assertEqual(self.cats(report), [(2, "constant_seed", "random.seed"),
                                             (3, "constant_seed", "random.seed")])
        self.assertEqual([r["detail"].split(";")[0] for r in report["findings"]],
                         ["string literal seed", "bytes literal seed"])
        dynamic = self.write("dynseed.py", "import random\nrandom.seed(args.seed)\n")
        self.assertEqual(self.scan(dynamic)["findings"], [])

    def test_unseedable_entropy(self):
        path = self.write("ent.py", """\
            import os, uuid, secrets
            from random import SystemRandom
            os.urandom(8)
            SystemRandom().random()
            uuid.uuid4()
            secrets.token_hex(4)
            """)
        found = self.cats(self.scan(path))
        self.assertEqual([c for _, c, _ in found], ["unseedable_entropy"] * 4)
        self.assertEqual([s for _, _, s in found],
                         ["os.urandom", "random.SystemRandom", "uuid.uuid4", "secrets.token_hex"])

    def test_clock_flagged_only_inside_a_seed(self):
        path = self.write("clock.py", """\
            import time, random
            t0 = time.time()
            print("elapsed", time.perf_counter() - t0, time.time_ns())
            random.seed(int(time.time()))
            rng = Generator(seed=time.time_ns())
            """)
        self.assertEqual(self.cats(self.scan(path)), [
            (4, "unseedable_entropy", "time.time"),
            (5, "unseedable_entropy", "time.time_ns")])

    def test_global_rng_needs_a_seed_in_the_same_file(self):
        self.write("pkg/use.py", """\
            import random
            import numpy as np
            import torch
            random.shuffle(xs)
            np.random.rand(3)
            torch.randn(2)
            """)
        report = self.scan(self.tmp / "pkg")
        self.assertEqual([s for _, _, s in self.cats(report)],
                         ["random.shuffle", "numpy.random.rand", "torch.randn"])
        self.assertTrue(all("none in the scanned paths" in r["detail"] for r in report["findings"]))
        self.write("pkg/seed.py", "import random\nimport torch\nrandom.seed(s)\ntorch.manual_seed(s)\n")
        report = self.scan(self.tmp / "pkg")
        rows = {r["symbol"]: r["detail"] for r in report["findings"]}
        self.assertEqual(sorted(rows), ["numpy.random.rand", "random.shuffle", "torch.randn"])
        self.assertIn("seeded in another file; confirm entrypoint runs it", rows["random.shuffle"])
        self.assertIn("seeded in another file", rows["torch.randn"])
        self.assertIn("none in the scanned paths", rows["numpy.random.rand"])
        own = self.write("own.py", "import random\nrandom.seed(s)\nrandom.random()\n")
        self.assertEqual(self.scan(own)["findings"], [])

    def test_unrelated_seeder_does_not_hide_an_unseeded_file(self):
        self.write("proj/unused_seeder.py", "import random\nrandom.seed(7)\n")
        self.write("proj/worker.py", "import random\nx = random.random()\n")
        report = self.scan(self.tmp / "proj")
        worker = [r for r in report["findings"] if Path(r["file"]).name == "worker.py"]
        self.assertEqual([(r["line"], r["category"], r["symbol"]) for r in worker],
                         [(2, "unseeded_rng", "random.random")])
        self.assertIn("seeded in another file", worker[0]["detail"])

    def test_dangling_symlink_in_walked_dir_is_reported_not_fatal(self):
        self.write("tree/train.py", "import os\nos.urandom(1)\n")
        os.symlink(str(self.tmp / "gone.py"), str(self.tmp / "tree" / ".#train.py"))
        report = self.scan(self.tmp / "tree")
        self.assertEqual(report["files_scanned"], 2)
        unreadable = [r for r in report["findings"] if r["category"] == "unreadable_file"]
        self.assertEqual(len(unreadable), 1)
        self.assertEqual((Path(unreadable[0]["file"]).name, unreadable[0]["line"]), (".#train.py", 0))
        self.assertTrue(unreadable[0]["detail"])
        code, out, _ = run_main(["--scan-only", "--scan", str(self.tmp / "tree")])
        self.assertEqual(code, 0)
        self.assertIn(".#train.py:0:unreadable_file", out)

    def test_explicit_unreadable_or_dangling_path_exits_3(self):
        link = self.tmp / "dangling.py"
        os.symlink(str(self.tmp / "gone.py"), str(link))
        code, out, err = run_main(["--scan-only", "--json", "--scan", str(link)])
        self.assertEqual((code, json.loads(out)["status"]), (3, "ERROR"))
        if not hasattr(os, "geteuid") or os.geteuid() == 0:
            self.skipTest("permission bits do not bind this user")
        locked = self.write("locked.py", "import random\n")
        os.chmod(str(locked), 0)
        self.addCleanup(os.chmod, str(locked), 0o600)
        code, out, err = run_main(["--scan-only", "--json", "--scan", str(locked)])
        self.assertEqual((code, json.loads(out)["status"]), (3, "ERROR"))
        self.assertIn("cannot read", err)
        code, _, err = run_main(["--scan-only", "--scan", str(self.tmp)])
        self.assertEqual(code, 0)  # the same file met by a walk is advisory
        self.assertEqual(cs.scan([str(self.tmp)])["findings"][0]["category"],
                         "unreadable_file")

    def _locked_dir(self, rel):
        if not hasattr(os, "geteuid") or os.geteuid() == 0:
            self.skipTest("permission bits do not bind this user")
        locked = self.tmp / rel
        locked.mkdir(parents=True)
        (locked / "hidden.py").write_text("import os\nos.urandom(1)\n")
        os.chmod(str(locked), 0)
        self.addCleanup(os.chmod, str(locked), 0o700)
        return locked

    def test_unreadable_subdirectory_is_advisory(self):
        self.write("tree/ok.py", "import os\nos.urandom(1)\n")
        locked = self._locked_dir("tree/locked")
        report = self.scan(self.tmp / "tree")
        self.assertEqual(report["files_scanned"], 1)
        rows = [r for r in report["findings"] if r["category"] == "unreadable_dir"]
        self.assertEqual([(r["file"], r["line"], r["symbol"]) for r in rows], [(str(locked), 0, "")])
        self.assertTrue(rows[0]["detail"])
        code, out, _ = run_main(["--scan-only", "--scan", str(self.tmp / "tree")])
        self.assertEqual(code, 0)
        self.assertIn("locked:0:unreadable_dir", out)

    def test_unreadable_explicit_directory_exits_3(self):
        locked = self._locked_dir("sealed")
        code, out, err = run_main(["--scan-only", "--json", "--scan", str(locked)])
        self.assertEqual((code, json.loads(out)["status"]), (3, "ERROR"))
        self.assertIn("cannot list scan path", err)

    def test_os_error_in_main_exits_3(self):
        def boom(paths):
            raise PermissionError(13, "denied")
        original, cs.scan = cs.scan, boom
        self.addCleanup(setattr, cs, "scan", original)
        code, out, err = run_main(["--scan-only", "--json"])
        self.assertEqual((code, json.loads(out)["status"]), (3, "ERROR"))
        self.assertIn("denied", err)

    def test_syntax_error_tolerated_and_walk_is_sorted_and_pruned(self):
        self.write("tree/b.py", "import os\nos.urandom(1)\n")
        self.write("tree/a.py", "def f(:\n")
        self.write("tree/.venv/x.py", "import os\nos.urandom(1)\n")
        self.write("tree/__pycache__/y.py", "import os\nos.urandom(1)\n")
        self.write("tree/notes.txt", "import os\nos.urandom(1)\n")
        report = self.scan(self.tmp / "tree")
        self.assertEqual(report["files_scanned"], 2)
        self.assertEqual([n["category"] for n in report["notes"]], ["syntax_error"])
        self.assertTrue(report["notes"][0]["file"].endswith("a.py"))
        self.assertEqual([Path(r["file"]).name for r in report["findings"]], ["b.py"])
        code, out, _ = run_main(["--scan-only", "--scan", str(self.tmp / "tree")])
        self.assertEqual(code, 0)
        self.assertIn("not a verdict", out)
        self.assertIn("b.py:2:unseedable_entropy", out)

    def test_missing_path_and_bad_args_exit_3(self):
        code, out, err = run_main(["--scan-only", "--json", "--scan", str(self.tmp / "absent")])
        self.assertEqual((code, json.loads(out)["status"]), (3, "ERROR"))
        self.assertIn("does not exist", err)
        for argv in (["--scan-only", "--cmd", "x {seed}"], [], ["--bogus"]):
            self.assertEqual(run_main(argv)[0], 3, argv)


class TestLiveProbe(Base):
    def setUp(self):
        super().setUp()
        self.fixture = self.write("fixture.py", FIXTURE)
        self.log = self.tmp / "calls.jsonl"

    def probe(self, mode, *extra, cache_arg=True):
        cmd = "%s %s {seed} %s %s" % (shlex.quote(sys.executable), shlex.quote(str(self.fixture)),
                                      mode, shlex.quote(str(self.log)))
        if cache_arg:
            cmd += " {cache_dir}"
        code, out, err = run_main(["--cmd", cmd, "--json", "--timeout", "20"] + list(extra))
        return code, json.loads(out.strip().splitlines()[-1] if code == 3 else out), err

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_healthy_run_is_interleaved_with_fresh_caches(self):
        root = self.tmp / "caches"
        code, report, _ = self.probe("healthy", "--cache-dir", str(root))
        self.assertEqual((code, report["status"]), (0, "OK"))
        self.assertEqual(report["order"], [101, 202, 101, 303])
        calls = self.calls()
        self.assertEqual([c["seed"] for c in calls], [101, 202, 101, 303])
        want = [str(root / n) for n in ("run-0-s101", "run-1-s202", "run-2-s101", "run-3-s303")]
        self.assertEqual([c["cache"] for c in calls], want)
        for call in calls:
            self.assertEqual(call["env"], dict.fromkeys(cs.CACHE_ENV, call["cache"]))
            self.assertEqual(call["listing"], [])
        self.assertEqual(sorted(p.name for p in root.iterdir()), [Path(w).name for w in want])
        self.assertEqual([r["value"] for r in report["runs"]], [101.25, 202.25, 101.25, 303.25])
        self.assertEqual((report["same_seed_spread"], report["between_seed_spread"], report["ratio"]),
                         (0.0, 202.0, 0.0))
        self.assertEqual(self.probe("healthy", "--cache-dir", str(root))[0], 3)  # never reused

    def test_temporary_caches_are_removed_unless_kept(self):
        code, report, _ = self.probe("healthy", "--seeds", "1", "2", "3", cache_arg=False)
        self.assertEqual((code, report["cache_root"]), (0, None))
        caches = [c["env"]["NUMBA_CACHE_DIR"] for c in self.calls()]
        self.assertEqual(len(set(caches)), 4)
        self.assertFalse(any(os.path.exists(c) for c in caches))
        self.log.unlink()
        code, report, _ = self.probe("healthy", "--keep-cache")
        self.addCleanup(lambda: __import__("shutil").rmtree(report["cache_root"], ignore_errors=True))
        self.assertTrue(all(os.path.isdir(c["cache"]) for c in self.calls()))

    def test_seed_ignored(self):
        code, report, _ = self.probe("ignore")
        self.assertEqual((code, report["status"], report["all_spread"]), (2, "FAIL_IDENTICAL_ACROSS_SEEDS", 0.0))
        code, report, _ = self.probe("ignore", "--metric-kind", "timing")
        self.assertEqual((code, report["status"]), (0, "DETERMINISTIC_TIMING"))

    def test_unseeded_noise_warns(self):
        code, report, _ = self.probe("noisy")
        self.assertEqual((code, report["status"]), (1, "WARN_UNSEEDED_NOISE"))
        self.assertGreaterEqual(report["ratio"], 0.5)
        self.log.unlink()
        code, report, _ = self.probe("noisy", "--metric-kind", "timing")
        self.assertIn("timing variance", report["note"])
        self.log.unlink()
        code, report, _ = self.probe("zero")
        self.assertEqual((code, report["status"], report["ratio"]), (1, "WARN_UNSEEDED_NOISE", None))
        self.assertEqual((report["between_seed_spread"], report["same_seed_spread"]), (0.0, 2.0))
        self.log.unlink()
        code, out, _ = run_main(["--cmd", "%s %s {seed} zero %s" % (
            shlex.quote(sys.executable), shlex.quote(str(self.fixture)), shlex.quote(str(self.log)))])
        self.assertEqual(code, 1)
        self.assertIn("ratio inf", out)
        self.assertIn("order [101, 202, 101, 303]", out)

    def test_huge_finite_values_do_not_overflow_to_ok(self):
        code, report, _ = self.probe("huge")
        self.assertEqual((code, report["status"]), (1, "WARN_UNSEEDED_NOISE"))
        self.assertAlmostEqual(report["ratio"], 1.0)
        self.assertAlmostEqual(report["a_median"] / 1.05e308, 1.0)
        self.assertAlmostEqual(report["same_seed_spread"] / 1e307, 1.0)
        out = cs.verdict([1e308, 1e308, 1.1e308, 1.1e308], "stochastic", 1e-12, 0.5)
        self.assertEqual((out["status"], out["exit_code"]), ("WARN_UNSEEDED_NOISE", 1))
        out = cs.verdict([-1e308, 1e308, 1e308, -1e308], "stochastic", 1e-12, 0.5)
        self.assertEqual((out["status"], out["exit_code"], out["ratio"], out["a_median"]),
                         ("WARN_UNSEEDED_NOISE", 1, 1.0, 0.0))
        out = cs.verdict([-1e308, 1e308, -1e308, 0.0], "stochastic", 1e-12, 0.5)
        self.assertEqual((out["status"], out["ratio"], out["a_median"]), ("OK", 0.0, -1e308))
        mx = sys.float_info.max
        out = cs.verdict([mx, mx, mx, mx], "stochastic", 0.0, 0.5)
        self.assertEqual((out["status"], out["a_median"]), ("FAIL_IDENTICAL_ACROSS_SEEDS", mx))

    def test_opposite_sign_extremes_emit_strict_json(self):
        cmd = "%s %s {seed} extremes %s" % (shlex.quote(sys.executable), shlex.quote(str(self.fixture)),
                                           shlex.quote(str(self.log)))
        code, out, _ = run_main(["--cmd", cmd, "--json", "--timeout", "20"])

        def reject(token):
            raise ValueError("non-standard JSON constant %s" % token)
        report = json.loads(out, parse_constant=reject)
        self.assertNotIn("Infinity", out)
        self.assertNotIn("NaN", out)
        self.assertEqual((code, report["status"], report["ratio"]), (0, "OK", 0.0))
        self.assertEqual((report["same_seed_spread"], report["a_median"]), (0.0, -1e308))
        self.assertEqual((report["between_seed_spread"], report["all_spread"]), (None, None))
        self.log.unlink()
        code, text, _ = run_main(["--cmd", cmd, "--timeout", "20"])
        self.assertEqual(code, 0)
        self.assertIn("between-seed spread beyond the largest double", text)
        mx = sys.float_info.max
        for values in ([-mx, mx, -mx, mx], [-mx, mx, mx, -mx], [mx, -mx, mx, -mx]):
            out = cs.verdict(values, "stochastic", 0.0, 0.5)
            json.dumps(out, allow_nan=False)
            for key in ("same_seed_spread", "between_seed_spread", "all_spread", "ratio", "a_median"):
                self.assertTrue(out[key] is None or abs(out[key]) <= mx, (values, key))
        # A subnormal between-seed spread overflows the ratio itself; the verdict stands.
        out = cs.verdict([-1e150, 0.0, 1e150, 5e-324], "stochastic", 0.0, 0.5)
        self.assertEqual((out["status"], out["exit_code"], out["ratio"]), ("WARN_UNSEEDED_NOISE", 1, None))
        json.dumps(out, allow_nan=False)

    def test_non_finite_numeric_options_exit_3(self):
        cmd = "%s %s {seed} healthy %s" % (shlex.quote(sys.executable), shlex.quote(str(self.fixture)),
                                          shlex.quote(str(self.log)))
        for flag, value in (("--timeout", "inf"), ("--timeout", "nan"), ("--tol", "nan"), ("--tol", "inf"),
                            ("--warn-ratio", "inf"), ("--warn-ratio", "nan")):
            with self.subTest(flag=flag, value=value):
                code, out, err = run_main(["--cmd", cmd, "--json", flag, value])
                self.assertEqual((code, json.loads(out)["status"]), (3, "ERROR"))
                self.assertIn("must be finite", err)
        self.assertFalse(self.log.exists())  # refused before any run

    def test_ratio_below_threshold_is_ok_and_threshold_is_configurable(self):
        code, report, _ = self.probe("noisy", "--warn-ratio", "1.5")
        self.assertEqual((code, report["status"]), (0, "OK"))

    def test_refusals_exit_3(self):
        cases = {"fail": "exited 4", "words": "no numeric token", "nan": "not finite",
                 "inf": "not finite"}
        for mode, needle in cases.items():
            with self.subTest(mode=mode):
                code, report, err = self.probe(mode)
                self.assertEqual((code, report["status"]), (3, "ERROR"))
                self.assertIn(needle, err)
        code, _, err = self.probe("sleep", "--timeout", "0.5")
        self.assertEqual(code, 3)
        self.assertIn("timed out", err)
        self.assertEqual(run_main(["--cmd", "echo 1"])[0], 3)
        self.assertEqual(run_main(["--cmd", "echo {seed}", "--seeds", "5", "5", "6"])[0], 3)
        self.assertEqual(run_main(["--cmd", "echo {seed}", "--seeds", "5", "6"])[0], 3)
        self.assertEqual(run_main(["--cmd", "echo {seed}", "--metric-regex", "x"])[0], 3)
        self.assertEqual(run_main(["--cmd", "echo {seed}", "--scan", str(self.tmp / "absent")])[0], 3)

    def test_metric_json_key_and_regex(self):
        code, report, _ = self.probe("json", "--metric-json-key", "acc")
        self.assertEqual((code, [r["value"] for r in report["runs"]]), (0, [0.101, 0.202, 0.101, 0.303]))
        self.assertEqual(self.probe("json", "--metric-json-key", "missing")[0], 3)
        self.assertEqual(self.probe("regex")[0], 2)  # default reads the trailing 7
        code, report, _ = self.probe("regex", "--metric-regex", r"metric=([0-9.]+)")
        self.assertEqual((code, report["runs"][1]["value"]), (0, 202.5))

    def test_probe_carries_scan_findings(self):
        src = self.write("src/train.py", "import random\nrandom.seed(0)\n")
        code, report, _ = self.probe("healthy", "--scan", str(src.parent))
        self.assertEqual(code, 0)
        self.assertEqual([r["category"] for r in report["scan"]["findings"]], ["constant_seed"])


class TestHygiene(unittest.TestCase):
    def test_skill_tree_avoids_the_word(self):
        offenders = [str(p.relative_to(ROOT)) for p in sorted(SKILL.rglob("*"))
                     if p.is_file() and "significant" in p.read_text(errors="replace").lower()]
        self.assertEqual(offenders, [])
        with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()) as out:
            guarded_main(lambda: cs.main(["--help"]))
        self.assertNotIn("significant", out.getvalue().lower())
        self.assertIn("{seed}", out.getvalue())

    def test_documented_in_skill(self):
        text = (SKILL / "SKILL.md").read_text()
        self.assertIn("scripts/check_seeding.py", text)
        self.assertLessEqual(len(text.splitlines()), 80)
        self.assertIn("check_seeding.py", (SKILL / "references" / "rapid-loop.md").read_text())


if __name__ == "__main__":
    unittest.main()
