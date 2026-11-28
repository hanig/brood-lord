"""Offline tests for brood-evolve: ledger, archive projection and policy math.

    python3 -m unittest tests.test_evolve_core
"""
import contextlib
import hashlib
import io
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.watchdog_guard import guarded_main

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "brood-evolve"
sys.path.insert(0, str(SKILL / "scripts"))

import evolve as E  # noqa: E402
import evolve_policy as P  # noqa: E402

ARMS = [{"arm_id": "a-diff", "route": "r1", "style": "diff", "enabled": True},
        {"arm_id": "b-rewrite", "route": "r2", "style": "rewrite", "enabled": True},
        {"arm_id": "c-cross", "route": "r3", "style": "crossover", "enabled": True}]


def base_config():
    return {"base_commit": "a" * 40, "editable": ["src/*.py"], "harness": ["eval.py"],
            "objective": {"metric": "score", "direction": "higher", "min_delta": 0.0,
                          "guardrails": [{"metric": "latency", "op": "<=", "threshold": 10}]},
            "descriptors": [{"name": "loc", "edges": [10, 20, 40]}],
            "islands": {"count": 1, "migration_interval": 50},
            "meta": {"cadence": 1000}, "arms": ARMS,
            "budgets": {"max_nodes": 80, "max_evals": 80}, "seed": "test-seed"}


def udiff(old, new, ctx=(), path="src/a.py"):
    head = "@@ -1,%d +1,%d @@" % (len(ctx) + len(old), len(ctx) + len(new))
    lines = (["--- a/" + path, "+++ b/" + path, head] + [" " + c for c in ctx]
             + ["-" + l for l in old] + ["+" + l for l in new])
    return "\n".join(lines) + "\n"


class Camp:
    def __init__(self, tc, harness_root=None, init_code=0, **over):
        self.tc, self.n, self.trees = tc, 0, 0
        tmp = tempfile.TemporaryDirectory()
        tc.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.harness = Path(harness_root) if harness_root else self.dir / "h"
        self.harness.mkdir(exist_ok=True)
        (self.harness / "eval.py").write_text("print('frozen')\n")
        cfg = base_config()
        for key, value in over.items():
            cfg[key] = dict(cfg[key], **value) if isinstance(cfg.get(key), dict) else value
        self.state = str(self.dir / "state")
        self.init_out = self.call("init", "--config", self.put(cfg), "--harness-root",
                                  str(self.harness), code=init_code)

    def put(self, payload):
        self.n += 1
        path = self.dir / ("in%d.json" % self.n)
        path.write_text(json.dumps(payload))
        return str(path)

    def call(self, cmd, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = guarded_main(lambda: E.main([cmd, "--state-dir", self.state] + list(args)))
        self.tc.assertEqual(rc, code, err.getvalue() + out.getvalue())
        return json.loads(out.getvalue()) if out.getvalue().strip() else err.getvalue()

    def plan(self, batch=1, code=0, key=None):
        extra = ["--intent-key", key] if key else []
        return self.call("plan-next", "--batch", str(batch), *extra, code=code)

    def mutate(self, slot, diff=None, tree=None, paths=("src/a.py",), sources=None, code=0):
        self.trees += 1
        payload = {"slot": slot, "tree_sha256": tree or "%040x" % self.trees,
                   "diff": diff or udiff(["pass"], ["x = %d" % self.trees]),
                   "changed_paths": list(paths)}
        if sources:
            payload["sources"] = sources
        return self.call("record-mutation", "--input", self.put(payload), code=code)

    def evaluate(self, node, status="SCORED", score=1.0, loc=5, latency=1, code=0, **extra):
        payload = dict({"node": node, "status": status,
                        "metrics": {"score": score, "latency": latency},
                        "behavior": {"loc": loc}}, **extra)
        return self.call("record-eval", "--input", self.put(payload), code=code)

    def step(self, status="SCORED", **kw):
        slot = self.plan()["slots"][0]
        mut = self.mutate(slot["slot"], **{k: kw.pop(k) for k in ("diff", "sources", "tree")
                                           if k in kw})
        ev = self.evaluate(mut["node_id"], status, **kw) if mut["status"] == "QUEUED_EVAL" else None
        return slot, mut, ev

    def archive(self):
        return json.loads((Path(self.state) / "archive.json").read_text())


class ConfigAndBins(unittest.TestCase):
    def test_cadence_below_min_citations_is_refused_at_init(self):
        err = Camp(self, meta={"cadence": 1, "min_citations": 3}, init_code=2).init_out
        self.assertIn("meta.cadence must be >= meta.min_citations", err)
        Camp(self, meta={"cadence": 3, "min_citations": 3})

    def test_infeasible_scratchpad_size_is_refused_at_init(self):
        err = Camp(self, meta={"cadence": 3, "min_citations": 3, "max_chars": 20},
                   init_code=2).init_out
        self.assertIn("meta.max_chars must be >= 48", err)
        Camp(self, meta={"cadence": 3, "min_citations": 3, "max_chars": 47}, init_code=2)
        c = Camp(self, meta={"cadence": 3, "min_citations": 3, "max_chars": 48})
        ids = [c.step(score=s)[1]["node_id"] for s in (1.0, 2.0, 3.0)]
        note = Path(c.dir, "meta.md")
        note.write_text("## Directives\n%s %s %s\n" % tuple(ids))  # the minimal record fits
        self.assertEqual(c.call("record-meta", "--text-file", str(note))["cites"], ids)
        wide = Camp(self, budgets={"max_nodes": 10000, "max_evals": 80}, init_code=2,
                    meta={"cadence": 3, "min_citations": 3, "max_chars": 48}).init_out
        self.assertIn("max_chars must be >= 51", wide)  # n10000 is six characters

    def test_overlong_integers_refuse_or_invalidate_without_overflow(self):
        huge = 10 ** 400
        self.assertFalse(P.finite(huge))
        self.assertTrue(P.finite(10 ** 300))
        for over in ({"budgets": {"max_nodes": huge, "max_evals": 80}},
                     {"novelty": {"audit_rate": huge}},
                     {"descriptors": [{"name": "loc", "edges": [1, huge]}]},
                     {"objective": {"metric": "score", "direction": "higher", "min_delta": huge}}):
            with self.subTest(config=list(over)):
                self.assertIn("finite", Camp(self, init_code=2, **over).init_out)
        c = Camp(self)
        for kw, want in (({"score": huge}, "INVALID_EVAL"), ({"loc": huge}, "INVALID_EVAL"),
                         ({"latency": huge}, "DOMINATED")):
            with self.subTest(**{k: "10**400" for k in kw}):
                node = c.mutate(c.plan()["slots"][0]["slot"])["node_id"]
                self.assertEqual(c.evaluate(node, **kw)["status"], want)
        self.assertTrue(c.call("verify")["ok"])

    def test_zscores_stay_finite_on_large_finite_fitness(self):
        for fits in ({"a": 1e200, "b": 2e200}, {"a": 1e200, "b": 2e200, "c": -1e200},
                     {"a": -1e308, "b": 1e308}, {"a": 1.7e308, "b": 1.7e308},
                     {"a": 5e-324, "b": 0.0}):
            z = P.zscores(fits)
            self.assertTrue(all(math.isfinite(v) for v in z.values()), (fits, z))
            self.assertAlmostEqual(math.fsum(z.values()), 0.0, places=9)
        self.assertEqual(P.zscores({"a": -1e308, "b": 1e308}), {"a": -1.0, "b": 1.0})
        small = {"a": 1.0, "b": 2.0, "c": 7.5}  # power-of-two scaling keeps ordinary bits
        mean = math.fsum(small.values()) / 3
        sd = math.sqrt(math.fsum((v - mean) ** 2 for v in small.values()) / 3)
        self.assertEqual(P.zscores(small), {k: (v - mean) / sd for k, v in small.items()})
        c = Camp(self)
        c.step(score=1e200)
        _, _, ev = c.step(score=2e200)
        self.assertTrue(math.isfinite(ev["reward"]) and ev["status"] == "ELITE", ev)
        self.assertTrue(c.call("verify")["ok"])

    def test_fitness_cannot_be_a_behavior_descriptor(self):
        cfg = base_config()
        cfg["harness"] = {"eval.py": "0" * 64}
        cfg["descriptors"] = [{"name": "score", "edges": [1, 2]}]
        with self.assertRaisesRegex(P.ConfigError, "fitness cannot be a behavior axis"):
            P.normalize_config(cfg)
        with self.assertRaises(AssertionError):
            Camp(self, descriptors=[{"name": "score", "edges": [1]}])

    def test_bisect_right_bins_and_non_finite_values_refused(self):
        axes = [{"name": "loc", "edges": [10, 20]}]
        self.assertEqual(P.cell_of(axes, {"loc": 9.99}), "0")
        self.assertEqual(P.cell_of(axes, {"loc": 10}), "1")
        self.assertEqual(P.cell_of(axes, {"loc": 25}), "2")
        for bad in (float("nan"), float("inf"), "NaN", True, None):
            with self.assertRaises(ValueError):
                P.cell_of(axes, {"loc": bad})

    def test_debug_bounds_cannot_be_loosened(self):
        for key, value in (("max_consecutive", 3), ("max_total", 4), ("max_children", 3),
                           ("max_fraction", 0.31)):
            cfg = base_config()
            cfg["harness"] = {"eval.py": "0" * 64}
            cfg["debug"] = {key: value}
            with self.subTest(key=key), self.assertRaises(P.ConfigError):
                P.normalize_config(cfg)

    def test_non_finite_descriptor_is_recorded_invalid_not_binned(self):
        c = Camp(self)
        slot = c.plan()["slots"][0]
        node = c.mutate(slot["slot"])["node_id"]
        path = Path(c.dir, "nan.json")
        path.write_text('{"node": "%s", "status": "SCORED", "metrics": {"score": 1, '
                              '"latency": 1}, "behavior": {"loc": NaN}}' % node)
        out = c.call("record-eval", "--input", str(path))
        self.assertEqual(out["status"], "INVALID_EVAL")
        self.assertIsNone(c.archive()["nodes"][node]["cell"])


class Selection(unittest.TestCase):
    def test_ucb1_tries_every_arm_once_then_prefers_the_best_mean(self):
        planned, picks = {}, []
        for _ in range(3):
            arm = P.select_arm(ARMS, {}, planned, 1.0, ["n0001"])
            planned[arm] = planned.get(arm, 0) + 1
            picks.append(arm)
        self.assertEqual(picks, ["a-diff", "b-rewrite", "c-cross"])
        stats = {"a-diff": (50, 5.0), "b-rewrite": (50, 45.0), "c-cross": (50, 5.0)}
        self.assertEqual(P.select_arm(ARMS, stats, {}, 1.0, ["n0001"]), "b-rewrite")

    def test_crossover_needs_inspirations_and_a_non_crossover_arm_at_init(self):
        cross = [dict(ARMS[2])]
        with self.assertRaisesRegex(ValueError, "non-crossover"):
            P.select_arm(cross, {}, {}, 1.0, [])
        self.assertEqual(P.select_arm(cross, {}, {}, 1.0, ["n0001"]), "c-cross")
        stats = {"a-diff": (9, 0.0), "c-cross": (1, 9.0)}  # crossover has the best UCB
        self.assertEqual(P.select_arm([ARMS[0]] + cross, stats, {}, 1.0, []), "a-diff")
        only = [dict(ARMS[0], enabled=False), dict(ARMS[1], enabled=False), cross[0]]
        err = Camp(self, arms=only, init_code=2).init_out
        self.assertIn("diff or rewrite", err)

    def test_arm_reward_is_clamped_to_unit_interval(self):
        self.assertEqual(P.arm_reward(-3.0, 2.0), 0.0)
        self.assertEqual(P.arm_reward(1.0, 1.0), 0.0)
        self.assertAlmostEqual(P.arm_reward(9.0, -4.0), 1.0)
        values = [P.arm_reward(z / 4.0, 0.5) for z in range(-20, 40)]
        self.assertTrue(all(0.0 <= v <= 1.0 for v in values))
        self.assertEqual(values, sorted(values))

    def test_weighted_sampling_follows_fitness_and_offspring(self):
        pool, z = ["a", "b", "c"], {"a": -1.0, "b": 0.0, "c": 1.0}
        sel = {"mode": "weighted", "lambda": 1.0, "exploration": 0.0, "ucb_c": 1.0}

        def counts(offspring):
            tally = {"a": 0, "b": 0, "c": 0}
            for i in range(3000):
                tally[P.select_parent(P.rng_for("s", i, 0), pool, z, offspring, [], sel)[0]] += 1
            return tally
        flat = counts({"a": 0, "b": 0, "c": 0})
        self.assertGreater(flat["c"], flat["b"])
        self.assertGreater(flat["b"], flat["a"])
        tired = counts({"a": 0, "b": 0, "c": 9})
        self.assertLess(tired["c"], flat["c"] / 3)
        w = P.shinka_weights(pool, z, {"a": 0, "b": 1, "c": 0}, 1.0)
        self.assertAlmostEqual(w[1], 0.25)

    def test_ucb_offspring_switch_is_deterministic(self):
        sel = {"mode": "ucb_offspring", "lambda": 1.0, "exploration": 0.2, "ucb_c": 1.0}
        got = P.select_parent(P.rng_for("s", 0, 0), ["a", "b"], {"a": 0.0, "b": 0.0},
                              {"a": 5, "b": 0}, [], sel)
        self.assertEqual(got, ("b", "ucb_offspring"))

    def test_batch_draws_parents_without_replacement_and_logs_offspring(self):
        c = Camp(self)
        for score in (1.0, 2.0, 3.0):
            c.step(score=score)
        slots = c.plan(batch=3)["slots"]
        parents = [s["parent_id"] for s in slots]
        self.assertEqual(len(set(parents)), 3, parents)
        for s in slots:
            self.assertEqual(s["action"], "improve")
            self.assertEqual(len(s["parent_offspring"]), 2)


HASH_SEED_PROBE = (
    "import sys; sys.path.insert(0, sys.argv[1]); import evolve_policy as P\n"
    "z = {'n%04d' % i: (i * 7 % 5) - 2.0 for i in range(9)}\n"
    "sel = {'mode': 'weighted', 'lambda': 1.0, 'exploration': 0.2, 'ucb_c': 1.0}\n"
    "print([P.select_parent(P.rng_for('s', g, 0), sorted(z), z, dict.fromkeys(z, 0),"
    " ['n0001', 'n0004'], sel) for g in range(40)])\n"
    "print(P.hunk_features('+x = y.mean()\\n-x = 1\\n'), P.audit_draw('s', 'near:n0001'))\n")


class Determinism(unittest.TestCase):
    def run_campaign(self, harness, hash_seed):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state, files = os.path.join(tmp.name, "state"), []

        def call(*argv, payload=None):
            if payload is not None:
                files.append(os.path.join(tmp.name, "p%d" % len(files)))
                Path(files[-1]).write_text(payload if isinstance(payload, str)
                                           else json.dumps(payload))
                argv += (files[-1],)
            proc = subprocess.run(
                [sys.executable, str(SKILL / "scripts" / "evolve.py"), argv[0], "--state-dir",
                 state] + list(argv[1:]), env=dict(os.environ, PYTHONHASHSEED=hash_seed),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            self.assertIn(proc.returncode, (0, 3), proc.stderr)
            return json.loads(proc.stdout)
        cfg = dict(base_config(), islands={"count": 2, "migration_interval": 3},
                   meta={"cadence": 4})
        call("init", "--harness-root", harness, "--config", payload=cfg)
        k = 0
        for _ in range(6):
            out = call("plan-next", "--batch", "2")
            if not out["slots"] and out["status"] == "SCRATCHPAD_DUE":
                call("record-meta", "--text-file",
                     payload="n0001 n0002 n0003\n## Directives\n- smaller loops\n")
                out = call("plan-next", "--batch", "2")
            for slot in out["slots"]:
                k += 1
                mut = call("record-mutation", "--input", payload={
                    "slot": slot["slot"], "tree_sha256": "%040x" % k,
                    "diff": udiff(["pass"], ["y = f(%d)" % k]), "changed_paths": ["src/a.py"]})
                if mut["status"] == "QUEUED_EVAL":
                    call("record-eval", "--input", payload={
                        "node": mut["node_id"], "status": "BUGGY" if k % 4 == 0 else "SCORED",
                        "metrics": {"score": (k * 7) % 11, "latency": 1},
                        "behavior": {"loc": (k * 13) % 50}})
            if out["migration_due"]:
                call("migrate")
        self.assertGreater(k, 6)
        return hashlib.sha256(Path(state, "nodes.jsonl").read_bytes()).hexdigest()

    def test_campaign_ledger_is_identical_across_hash_seeds(self):
        with tempfile.TemporaryDirectory() as harness:
            Path(harness, "eval.py").write_text("print('frozen')\n")
            self.assertEqual(self.run_campaign(harness, "0"), self.run_campaign(harness, "4242"))

    def test_policy_draws_are_identical_across_hash_seeds(self):
        outs = {subprocess.run([sys.executable, "-c", HASH_SEED_PROBE, str(SKILL / "scripts")],
                               env=dict(os.environ, PYTHONHASHSEED=seed), check=True,
                               stdout=subprocess.PIPE, universal_newlines=True).stdout
                for seed in ("0", "1", "987654")}
        self.assertEqual(len(outs), 1, outs)


class StateDir(unittest.TestCase):
    def test_state_inside_a_worktree_is_refused_by_path_and_by_symlink(self):
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw, "repo")
            (repo / ".git").mkdir(parents=True)
            (repo / "evolve").mkdir()
            Path(raw, "link").symlink_to(repo / "evolve")  # only realpath reaches the repo
            for state in (repo / "evolve", Path(raw, "link")):
                with self.subTest(state=str(state)):
                    err = io.StringIO()
                    with contextlib.redirect_stderr(err):
                        rc = guarded_main(lambda: E.main(["status", "--state-dir", str(state)]))
                    self.assertEqual(rc, 2)
                    self.assertIn("inside the Git worktree", err.getvalue())

    def test_lock_is_write_once_and_harness_drift_refuses_eval(self):
        c = Camp(self)
        lock = json.loads((Path(c.state) / "campaign.lock.json").read_text())
        self.assertEqual(lock["schema"], "brood_evolve_campaign.v1")
        self.assertEqual(lock["config"]["parent_selector"]["mode"], "weighted")
        self.assertEqual(lock["config"]["novelty"]["mode"], "audit_sample")
        self.assertIn("already initialized",
                      c.call("init", "--config", c.put(base_config()), "--harness-root",
                             str(c.harness), code=2))
        slot = c.plan()["slots"][0]
        node = c.mutate(slot["slot"])["node_id"]
        (c.harness / "eval.py").write_text("print('edited')\n")
        self.assertIn("harness drifted", c.evaluate(node, code=2))


class IslandsAndMigration(unittest.TestCase):
    def test_islands_stay_separate_and_migration_protects_island_best(self):
        c = Camp(self, islands={"count": 2, "migration_interval": 50})
        slots = c.plan(batch=2)["slots"]
        self.assertEqual([(s["action"], s["island"]) for s in slots], [("draft", 0), ("draft", 1)])
        a = c.mutate(slots[0]["slot"])["node_id"]
        b = c.mutate(slots[1]["slot"])["node_id"]
        c.evaluate(a, score=5.0, loc=5)
        c.evaluate(b, score=3.0, loc=5)
        arch = c.archive()
        self.assertEqual([i["members"] for i in arch["islands"]], [[a], [b]])
        for s in c.plan(batch=2)["slots"]:
            self.assertEqual(s["parent_id"], [a, b][s["island"]])
        before = (len(arch["nodes"]), arch["evals_reserved"])
        moves = c.call("migrate")["moves"]
        self.assertEqual({(m["node_id"], m["to"], m["placed"]) for m in moves},
                         {(a, 1, False), (b, 0, False)})
        arch = c.archive()
        self.assertEqual(arch["islands"][0]["cells"], {"0": a})
        self.assertEqual(arch["islands"][1]["cells"], {"0": b})
        self.assertIn(a, arch["islands"][1]["members"])
        self.assertEqual((len(arch["nodes"]), arch["evals_reserved"]), before)

    def test_migrant_fills_an_empty_cell_without_displacing_the_best(self):
        nodes = {"x": {"island": 0, "fitness": 9.0, "cell": "2"},
                 "y": {"island": 1, "fitness": 1.0, "cell": "0"}}
        islands = [{"members": ["x"], "cells": {"2": "x"}},
                   {"members": ["y"], "cells": {"0": "y"}}]
        self.assertEqual(P.ring_migrants(islands, nodes), [(0, 1, "x"), (1, 0, "y")])
        self.assertEqual(P.island_best(islands[1], nodes), "y")


class DebugPolicy(unittest.TestCase):
    def node(self, status="BUGGY", depth=0, lineage=0):
        return {"status": status, "debug_depth": depth, "lineage_debug": lineage}

    def test_debug_allowance_bounds(self):
        cfg = {"debug": P.DEFAULTS["debug"]}
        self.assertTrue(P.debug_allowed(self.node(), cfg, 0))
        self.assertTrue(P.debug_allowed(self.node(depth=1, lineage=1), cfg, 1))
        self.assertFalse(P.debug_allowed(self.node(depth=2, lineage=2), cfg, 0))
        self.assertFalse(P.debug_allowed(self.node(depth=0, lineage=3), cfg, 0))
        self.assertFalse(P.debug_allowed(self.node(), cfg, 2))
        for status in ("EVAL_INFRA_FAILED", "FENCE_VIOLATION", "INVALID_EVAL", "DEAD"):
            self.assertFalse(P.debug_allowed(self.node(status), cfg, 0))

    def test_campaign_respects_depth_children_and_budget_fraction(self):
        c = Camp(self, debug={"probability": 1.0, "max_fraction": 0.3})
        debug_slots = 0
        for k in range(40):
            slot, mut, ev = c.step(status="BUGGY" if k % 2 == 0 else "SCORED", score=k)
            debug_slots += slot["action"] == "debug"
            arch = c.archive()
            self.assertLessEqual(arch["debug_planned"], 0.3 * arch["slots_issued"] + 1e-9)
        self.assertGreater(debug_slots, 2)
        nodes = arch["nodes"]
        for n in nodes.values():
            self.assertLessEqual(n["debug_depth"], 2)
            self.assertLessEqual(n["lineage_debug"], 3)
        self.assertTrue(all(v <= 2 for v in arch["debug_children"].values()))
        self.assertIn("DEAD", {n["status"] for n in nodes.values()})

    def test_non_canonical_and_escaping_paths_are_fence_violations(self):
        c = Camp(self, editable=["*"])
        for paths in (["./eval.py"], ["./sub/../eval.py"], ["sub/../eval.py"], ["a//eval.py"],
                      ["../eval.py"], ["/abs/eval.py"], [""], ["."], ["src/"]):
            with self.subTest(paths=paths):
                out = c.mutate(c.plan()["slots"][0]["slot"], paths=paths)
                self.assertEqual(out["status"], "FENCE_VIOLATION", out)
        self.assertEqual(c.mutate(c.plan()["slots"][0]["slot"], paths=["src/a.py"])["status"],
                         "QUEUED_EVAL")
        for over in ({"harness": ["./eval.py"]}, {"harness": ["../h/eval.py"]},
                     {"harness": ["eval.py", "eval.py"]},
                     {"editable": ["./src/*.py"]}, {"editable": ["../*"]},
                     {"editable": ["/abs/*"]}):
            with self.subTest(config=over):
                self.assertIn("canonical", Camp(self, init_code=2, **over).init_out)

    def test_infra_failed_debug_children_do_not_spend_the_parent_allowance(self):
        c = Camp(self, debug={"probability": 1.0, "max_fraction": 0.3})
        for score in range(5):  # no BUGGY node yet, so none of these is a debug slot
            c.step(score=float(score))
        _, buggy, _ = c.step(status="BUGGY")
        bid = buggy["node_id"]
        for in_flight in (2, 1):  # max_children (2) in flight at once, then one more
            slots = [c.plan()["slots"][0] for _ in range(in_flight)]
            for slot in slots:
                self.assertEqual((slot["action"], slot["parent_id"]), ("debug", bid))
                self.assertEqual(c.archive()["nodes"][bid]["status"], "BUGGY")
            for slot in slots:
                c.evaluate(c.mutate(slot["slot"])["node_id"], "EVAL_INFRA_FAILED")
            arch = c.archive()
            self.assertEqual(arch["nodes"][bid]["status"], "BUGGY")
            self.assertEqual((arch["debug_children"][bid], arch["debug_planned"]), (0, 0))
        for k in range(2):  # two real debug evaluations spend the allowance
            slot = c.plan()["slots"][0]
            self.assertEqual((slot["action"], slot["parent_id"]), ("debug", bid))
            c.evaluate(c.mutate(slot["slot"])["node_id"], score=10.0 + k)
            self.assertEqual(c.archive()["nodes"][bid]["status"], "DEAD" if k else "BUGGY")
        self.assertNotIn(bid, [s["parent_id"] for s in c.plan(batch=2)["slots"]])
        self.assertTrue(c.call("verify")["ok"])

    def test_diff_headers_are_fenced_even_when_changed_paths_omit_them(self):
        hunk = "@@ -1 +1 @@\n-x\n+y\n"
        cases = {
            "plus": udiff(["x"], ["y"], path="eval.py"),
            "minus": "--- a/eval.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n",
            "git": "diff --git a/eval.py b/eval.py\nindex 1..2 100644\n",
            "rename": ("diff --git a/src/a.py b/src/b.py\nsimilarity index 90%\n"
                       "rename from eval.py\nrename to src/b.py\n"),
            "copy": "copy from src/a.py\ncopy to eval.py\n",
            "second": udiff(["x"], ["y"]) + udiff(["x"], ["y"], path="eval.py"),
            "timestamp": "--- a/src/a.py\t2026-01-01\n+++ b/eval.py\t2026-01-01\n" + hunk,
            "quoted": '--- "a/src/a.py"\n+++ "b/\\145val.py"\n' + hunk,
            "outside": udiff(["x"], ["y"], path="docs/x.md"),
        }
        c = Camp(self)
        for name, diff in sorted(cases.items()):
            for paths in ([], ["src/a.py"]):
                with self.subTest(case=name, changed_paths=paths):
                    out = c.mutate(c.plan()["slots"][0]["slot"], diff=diff, paths=paths)
                    self.assertEqual(out["status"], "FENCE_VIOLATION", out)
                    self.assertIn("eval.py" if name != "outside" else "docs/x.md", out["reason"])
        for bad in ("--- src/a.py\n+++ src/a.py\n" + hunk, "diff --git a/x b/y b/z\n",
                    '+++ "b/eval.py\n', "--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1,2 @@\n-x\n x\n",
                    "--- a/src/a.py\n+++ b/src/a.py\n@@ -1,3 +1,3 @@\n x\n"):
            with self.subTest(malformed=bad):
                self.assertIn("malformed or ambiguous",
                              c.mutate(c.plan()["slots"][0]["slot"], diff=bad, code=2))
        content = ("--- a/src/a.py\n+++ b/src/a.py\n@@ -1,2 +1,2 @@\n"
                   "--- eval.py\n-x\n+++ b/eval.py\n+y\n")  # hunk body lines, not headers
        self.assertEqual(P.diff_paths(content), ["src/a.py"])
        self.assertEqual(c.mutate(c.plan()["slots"][0]["slot"], diff=content)["status"],
                         "QUEUED_EVAL")
        self.assertTrue(c.call("verify")["ok"])

    def test_binary_deletion_and_addition_headers_parse_and_are_fenced(self):
        gone = "Binary files a/src/x.png and /dev/null differ\n"
        self.assertEqual(P.diff_paths(gone), ["src/x.png"])
        self.assertEqual(P.diff_paths("Binary files /dev/null and b/src/x.png differ\n"),
                         ["src/x.png"])
        self.assertEqual(P.diff_paths('Binary files "a/src/x y.png" and /dev/null differ\n'),
                         ["src/x y.png"])
        self.assertEqual(P.diff_paths('Binary files /dev/null and "b/src/x y.png" differ\n'),
                         ["src/x y.png"])
        self.assertEqual(P.diff_paths("Binary files a/src/x and y.png and /dev/null differ\n"),
                         ["src/x and y.png"])
        ok = Camp(self, editable=["src/*"])
        out = ok.mutate(ok.plan()["slots"][0]["slot"], diff=gone, paths=["src/x.png"])
        self.assertEqual(out["status"], "QUEUED_EVAL", out)
        c = Camp(self)
        for path in ("src/x.png", "eval.py"):
            for paths in ([], ["src/a.py"]):
                with self.subTest(path=path, changed_paths=paths):
                    diff = "Binary files a/%s and /dev/null differ\n" % path
                    out = c.mutate(c.plan()["slots"][0]["slot"], diff=diff, paths=paths)
                    self.assertEqual(out["status"], "FENCE_VIOLATION", out)
                    self.assertIn(path, out["reason"])

    def test_infra_failed_node_is_invisible_to_every_novelty_check(self):
        src = {"src/a.py": "LR = 0.1\ndef f(x):\n    return x * LR\n"}
        diff = udiff(["    return x"], ["    return x * scale + bias"])
        for mode in P.NOVELTY_MODES:
            with self.subTest(mode=mode):
                c = Camp(self, novelty={"mode": mode, "skeleton_cap": 0, "redirect_base_cap": 0})
                first = c.mutate(c.plan()["slots"][0]["slot"], diff=diff, tree="d" * 40,
                                 sources=src)
                self.assertEqual((first["node_id"], first["status"]), ("n0001", "QUEUED_EVAL"))
                c.evaluate("n0001", "EVAL_INFRA_FAILED")
                self.assertEqual(c.archive()["skeletons"], {})
                retry = c.mutate(c.plan()["slots"][0]["slot"], diff=diff, tree="d" * 40,
                                 sources=src)
                self.assertEqual(retry["status"], "QUEUED_EVAL", retry)
                self.assertEqual(retry["novelty"], {"near": False})
                self.assertEqual(c.archive()["hints"], {})
                self.assertTrue(c.call("verify")["ok"])

    def test_infra_failure_fence_and_tamper_are_excluded(self):
        c = Camp(self)
        _, first, _ = c.step(score=2.0)
        slot = c.plan()["slots"][0]
        node = c.mutate(slot["slot"])["node_id"]
        before = c.archive()
        out = c.evaluate(node, "EVAL_INFRA_FAILED")
        after = c.archive()
        self.assertTrue(out["excluded"])
        self.assertEqual(after["arms"], before["arms"])
        self.assertEqual(after["nodes"][first["node_id"]]["offspring_count"], 0)
        self.assertEqual(after["evals_reserved"], before["evals_reserved"] - 1)
        slot = c.plan()["slots"][0]
        node = c.mutate(slot["slot"])["node_id"]
        before = c.archive()
        self.assertEqual(c.evaluate(node, "SCORED", tamper=True)["status"], "INVALID_EVAL")
        self.assertEqual(c.archive()["arms"], before["arms"])
        slot = c.plan()["slots"][0]
        fence = c.mutate(slot["slot"], paths=("eval.py",))
        self.assertEqual(fence["status"], "FENCE_VIOLATION")
        nodes = c.archive()["nodes"]
        self.assertEqual(nodes[first["node_id"]]["offspring_count"], 0)
        self.assertFalse(any(s["action"] == "debug" for s in c.plan(batch=3)["slots"]))


class Novelty(unittest.TestCase):
    def test_exact_tree_is_rejected_but_alpha_renamed_ast_reuses_nothing(self):
        c = Camp(self)
        _, first, _ = c.step(score=1.0, tree="b" * 40,
                             sources={"src/a.py": "def score(x):\n    return x + 1\n"})
        slot = c.plan()["slots"][0]
        dup = c.mutate(slot["slot"], tree="b" * 40)
        self.assertEqual((dup["status"], dup["reuse_of"]), ("DUPLICATE", first["node_id"]))
        self.assertEqual(dup["receipt"]["status"], "ELITE")
        slot = c.plan()["slots"][0]
        twin = c.mutate(slot["slot"], tree="c" * 40,
                        sources={"src/a.py": "def score(y):\n    return y + 1\n"})
        self.assertNotEqual(twin["status"], "DUPLICATE")
        self.assertIsNone(twin["reuse_of"])
        self.assertTrue(twin["novelty"]["cluster"].startswith("ast:"))
        self.assertEqual(P.program_hashes({"a": "def score(x): return x"}),
                         P.program_hashes({"a": "def score(y): return y"}))

    def test_incremental_hunks_keep_surgical_edits_and_catch_sibling_renames(self):
        ctx = ["import numpy as np"] + ["value_%d = compute(%d)" % (i, i) for i in range(60)]
        base = udiff(["    return x"], ["    return x * scale + bias"], ctx)
        renamed = udiff(["    return y"], ["    return y * gain + offset"], ctx)
        surgical = udiff(["    return x"], ["    return np.clip(x, 0, 1)"], ctx)
        f = {k: P.hunk_features(v) for k, v in
             (("base", base), ("renamed", renamed), ("surgical", surgical))}
        self.assertEqual(P.similarity(f["base"], f["renamed"]), 1.0)
        self.assertLess(P.similarity(f["base"], f["surgical"]), 0.5)
        mean, median = (P.hunk_features(udiff(["s = 0"], ["s = x.%s()" % m])) for m in
                        ("mean", "median"))
        self.assertLess(P.similarity(mean, median), 0.85)
        c = Camp(self)
        _, parent, _ = c.step(score=1.0)
        a = c.mutate(c.plan()["slots"][0]["slot"], diff=base)
        b = c.mutate(c.plan()["slots"][0]["slot"], diff=surgical)
        d = c.mutate(c.plan()["slots"][0]["slot"], diff=renamed)
        self.assertEqual((a["status"], b["status"]), ("QUEUED_EVAL", "QUEUED_EVAL"))
        self.assertEqual(d["novelty"]["neighbor"], a["node_id"])
        self.assertNotEqual(d["status"], "DUPLICATE")

    def winning_seed(self, cluster, win=True):
        for i in range(500):
            if (P.audit_draw("seed-%d" % i, cluster) < 0.2) == win:
                return "seed-%d" % i
        raise AssertionError("no seed")

    def test_audit_lottery_is_one_in_five_and_capped_by_spent_ordinary_compute(self):
        hits = sum(P.audit_draw("s", "near:n%04d" % i) < 0.2 for i in range(4000))
        self.assertTrue(700 < hits < 900, hits)
        self.assertFalse(P.audit_funded(8, 0, 9))
        self.assertTrue(P.audit_funded(9, 0, 9))
        self.assertFalse(P.audit_funded(17, 1, 9))
        self.assertTrue(P.audit_funded(18, 1, 9))
        c = Camp(self, seed=self.winning_seed("near:n0002"), debug={"max_children": 0})
        c.step(score=5.0)
        base = udiff(["    return x"], ["    return x * scale + bias"])
        twin = udiff(["    return y"], ["    return y * gain + offset"])
        first = c.mutate(c.plan()["slots"][0]["slot"], diff=base)
        early = c.mutate(c.plan()["slots"][0]["slot"], diff=twin)
        self.assertEqual(early["status"], "NEAR_SKIPPED")
        self.assertEqual((early["novelty"]["funded"], early["novelty"]["p"]), (False, 0.0))
        c.evaluate(first["node_id"], latency=99)
        for _ in range(7):  # guardrail-failing children spend ordinary compute, stay out of the pool
            c.step(latency=99)
        self.assertEqual(c.archive()["ordinary_spent"], 9)
        audit = c.mutate(c.plan()["slots"][0]["slot"], diff=twin)
        self.assertEqual((audit["status"], audit["audit"]), ("QUEUED_EVAL", True))
        self.assertEqual(audit["novelty"]["p"], 0.2)
        again = c.mutate(c.plan()["slots"][0]["slot"], diff=twin)
        self.assertEqual((again["status"], again["novelty"]["p"]), ("NEAR_SKIPPED", 0.0))
        c.evaluate(audit["node_id"], latency=99)
        self.assertEqual(c.archive()["ordinary_spent"], 9, "audits never fund audits")

    def test_redirect_attaches_hints_and_earns_numeric_cap(self):
        src = "LR = %s\ndef f(x):\n    return x * LR\n"
        for earned in (False, True):
            with self.subTest(earned=earned):
                c = Camp(self, novelty={"mode": "redirect"}, debug={"max_children": 0})
                _, root, _ = c.step(score=1.0, sources={"src/a.py": src % "0.1"},
                                    diff=udiff([], ["LR = 0.1", "def f(x):", "    return x * LR"]))
                statuses = []
                for k, lr in enumerate(("0.2", "0.3", "0.4", "0.5")):
                    slot = c.plan()["slots"][0]
                    mut = c.mutate(slot["slot"], sources={"src/a.py": src % lr},
                                   diff=udiff(["LR = 0.1"], ["LR = " + lr]))
                    statuses.append(mut["status"])
                    if mut["status"] == "QUEUED_EVAL":
                        good = earned and k == 0
                        c.evaluate(mut["node_id"], score=9.0 if good else 0.5,
                                   latency=1 if good else 99)
                want = ["QUEUED_EVAL"] * (3 if earned else 2)
                self.assertEqual(statuses, want + ["NEAR_SKIPPED"] * (4 - len(want)))
                hints = c.archive()["hints"]
                self.assertEqual(list(hints), [root["node_id"]])
                again = [s for s in c.plan(batch=2)["slots"] if s["parent_id"] == root["node_id"]]
                self.assertEqual(again[0]["hints"], hints[root["node_id"]])

    def test_deep_expression_sources_degrade_to_tokens_without_crashing(self):
        chain = "x = " + " + ".join(["a"] * 700) + "\n"
        hashes = P.program_hashes({"src/a.py": chain})
        self.assertEqual(hashes, P.program_hashes({"src/a.py": chain}))
        self.assertTrue(all(len(h) == 64 for h in hashes))
        self.assertTrue(P.hunk_features(udiff(["pass"], [chain.rstrip()]))["shingles"])
        tilde = "x = " + "~" * 20000 + "1"  # newer parsers overflow their stack on this
        self.assertIsInstance(P.hunk_features(udiff(["pass"], [tilde]))["astgrams"], list)
        self.assertEqual(len(P.program_hashes({"src/a.py": tilde})), 2)
        c = Camp(self)
        out = c.mutate(c.plan()["slots"][0]["slot"], sources={"src/a.py": chain},
                       diff=udiff(["pass"], [chain.rstrip()]))
        self.assertEqual(out["status"], "QUEUED_EVAL", out)
        self.assertTrue(c.call("verify")["ok"])

    def test_infra_failed_audit_refunds_its_unit_and_reopens_its_cluster(self):
        c = Camp(self, seed=self.winning_seed("near:n0002"), debug={"max_children": 0})
        c.step(score=5.0)
        base = udiff(["    return x"], ["    return x * scale + bias"])
        twin = udiff(["    return y"], ["    return y * gain + offset"])
        first = c.mutate(c.plan()["slots"][0]["slot"], diff=base)
        c.evaluate(first["node_id"], latency=99)
        for _ in range(8):
            c.step(latency=99)
        audit = c.mutate(c.plan()["slots"][0]["slot"], diff=twin)
        self.assertEqual((audit["status"], audit["audit"]), ("QUEUED_EVAL", True))
        self.assertEqual(c.archive()["audit_units"], 1)
        self.assertIn("near:n0002", c.archive()["clusters"])
        c.evaluate(audit["node_id"], "EVAL_INFRA_FAILED")
        arch = c.archive()
        self.assertEqual(arch["audit_units"], 0)
        self.assertNotIn("near:n0002", arch["clusters"])
        again = c.mutate(c.plan()["slots"][0]["slot"], diff=twin)
        self.assertEqual((again["status"], again["audit"]), ("QUEUED_EVAL", True), again)
        self.assertEqual(c.archive()["audit_units"], 1)
        self.assertEqual(c.archive()["clusters"]["near:n0002"]["admitted"], again["node_id"])
        self.assertTrue(c.call("verify")["ok"])

    def test_hunk_body_lines_that_look_like_file_headers_are_changed_lines(self):
        one, many = udiff(["--1"], ["pass"]), udiff(["--999"], ["pass"])
        self.assertIn("---1", one)
        self.assertEqual(P.canonical_hunks(one), [["-", "-", "-", "1"], ["+", "pass"]])
        self.assertNotEqual(P.hunk_features(one), P.hunk_features(many))
        self.assertLess(P.similarity(P.hunk_features(one), P.hunk_features(many)), 0.5)
        plus = udiff(["pass"], ["++x"])
        self.assertEqual(P.canonical_hunks(plus), [["-", "pass"], ["+", "+", "+", "v0"]])
        self.assertEqual(P.canonical_hunks("-x\n+y\n"), [["-", "v0"], ["+", "v1"]])
        c = Camp(self)
        c.step(score=1.0)
        a = c.mutate(c.plan()["slots"][0]["slot"], diff=one)
        b = c.mutate(c.plan()["slots"][0]["slot"], diff=many)
        self.assertEqual((a["status"], b["status"]), ("QUEUED_EVAL", "QUEUED_EVAL"), b)

    def test_debug_child_of_buggy_parent_is_exempt_from_similarity(self):
        c = Camp(self, debug={"probability": 1.0, "max_fraction": 0.3})
        fix = udiff(["    return x"], ["    return x * scale + bias"])
        _, buggy, _ = c.step(status="BUGGY", diff=fix)
        c.step(score=1.0)
        c.step(score=2.0)
        slot = c.plan()["slots"][0]
        self.assertEqual((slot["action"], slot["parent_id"]), ("debug", buggy["node_id"]))
        self.assertEqual(c.mutate(slot["slot"], diff=fix)["status"], "QUEUED_EVAL")


class MetaAndLedger(unittest.TestCase):
    def test_scratchpad_gate_and_citation_check(self):
        c = Camp(self, meta={"cadence": 3})
        ids = [c.step(score=s)[1]["node_id"] for s in (1.0, 2.0, 3.0)]
        out = c.plan(batch=2)
        self.assertEqual((out["status"], out["slots"]), ("SCRATCHPAD_DUE", []))
        note = Path(c.dir, "meta.md")
        for text, why in (("%s %s\n## Directives\n- x\n" % tuple(ids[:2]), "at least 3"),
                          ("%s %s %s\nno directives\n" % tuple(ids), "Directives"),
                          ("%s %s %s\n## Directives\n" % tuple(ids) + "y" * 2000, "at most")):
            note.write_text(text)
            self.assertIn(why, c.call("record-meta", "--text-file", str(note), code=2))
        note.write_text("Wins came from %s, %s and %s.\n## Directives\n- keep it small\n"
                        % tuple(ids))
        self.assertEqual(c.call("record-meta", "--text-file", str(note))["cites"], ids)
        out = c.plan()
        self.assertEqual(out["status"], "OK")
        self.assertIn("keep it small", out["directives"])

    def test_torn_tail_recovery_and_idempotent_intent_keys(self):
        c = Camp(self)
        c.step(score=1.0)
        first = c.plan(key="k1")
        again = c.plan(key="k1")
        self.assertTrue(again.pop("replayed"))
        self.assertEqual(again, first)
        self.assertIn("different payload", c.plan(batch=2, key="k1", code=2))
        ledger, state = Path(c.state, "nodes.jsonl"), Path(c.state, "nodes.state.json")
        committed = state.read_bytes()
        c.mutate(first["slots"][0]["slot"])
        state.write_bytes(committed)  # crash between ledger fsync and state update
        self.assertIn("run recover", c.call("status", code=2))
        out = c.call("recover")
        self.assertEqual((out["adopted_lines"], out["dropped_bytes"]), (1, 0))
        good = ledger.read_bytes()
        with ledger.open("ab") as handle:
            handle.write(b'{"seq": 9, "ev')
        self.assertIn("run recover", c.plan(code=2))
        self.assertEqual(c.call("recover")["dropped_bytes"], len(b'{"seq": 9, "ev'))
        self.assertEqual(ledger.read_bytes(), good)
        self.assertTrue(c.call("verify")["ok"])

    def test_verify_detects_edited_ledger_and_projection(self):
        c = Camp(self)
        c.step(score=1.0)
        archive = Path(c.state, "archive.json")
        text = archive.read_text()
        archive.write_text(text.replace('"scored_total": 1', '"scored_total": 7'))
        self.assertIn("deterministic rebuild", " ".join(c.call("verify", code=1)["problems"]))
        archive.write_text(text)
        ledger = Path(c.state, "nodes.jsonl")
        good = ledger.read_text()
        ledger.write_text(good.replace('"score":1.0', '"score":9.0'))
        self.assertFalse(c.call("verify", code=1)["ok"])
        self.assertIn("refused", c.call("recover", code=2))
        lines = good.splitlines()  # a re-chained line whose outcome lies still fails replay
        rec = json.loads(lines[-1])
        rec["event"]["outcome"]["reward"] = 0.5
        lines[-1] = E.line_for(rec["seq"], rec["prev"], rec["event"])[0].decode().rstrip()
        ledger.write_text("\n".join(lines) + "\n")
        self.assertIn("diverges on replay", " ".join(c.call("verify", code=1)["problems"]))

    def test_promotion_lifecycle(self):
        c = Camp(self)
        _, elite, _ = c.step(score=4.0)
        _, low, _ = c.step(score=1.0)
        self.assertIn("ELITE", c.call("request-promotion", "--node", low["node_id"], code=2))
        self.assertEqual(c.call("request-promotion", "--node", elite["node_id"])["status"],
                         "PROMOTION_REQUESTED")
        out = c.call("record-confirmation", "--node", elite["node_id"], "--decision", "keep",
                     "--evidence", "stage B receipt")
        self.assertEqual(out["status"], "CONFIRMED_KEEP")
        with self.assertRaises(ValueError):
            P.walk("SCORED", ["CONFIRMED_KEEP"])

    def test_hard_budget_exhaustion_halts(self):
        c = Camp(self, budgets={"max_nodes": 3, "max_evals": 2})
        c.step(score=1.0)
        c.step(score=2.0)
        out = c.plan(code=3)
        self.assertEqual((out["status"], out["slots"]), ("BUDGET_EXHAUSTED", []))
        self.assertTrue(c.call("status")["budget_exhausted"])


class SkillPackaging(unittest.TestCase):
    def test_skill_is_model_invocable_concise_and_bounded(self):
        text = (SKILL / "SKILL.md").read_text()
        self.assertNotIn("disable-model-invocation", text)
        self.assertFalse((SKILL / "agents").exists())
        self.assertLessEqual(len(text.splitlines()), 180)
        self.assertIn("## Host capability boundary", text)
        self.assertIn("\nname: brood-evolve\n", text)
        self.assertTrue((SKILL / "references" / "protocol.md").is_file())


if __name__ == "__main__":
    unittest.main()
