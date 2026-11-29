"""brood-evolve dispatch bridge, end to end on real Git, real swarm.py validate and real rapid.py.

    python3 -m unittest tests.test_evolve_dispatch

Only the brood-swarm coordinator state (swarm-state.json) is a fixture: no agent or
scheduler runs offline, so each test writes the judged unit state a coordinator would.
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.watchdog_guard import guarded_main

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "brood-evolve" / "scripts"
SWARM = ROOT / "skills" / "brood-swarm" / "scripts" / "swarm.py"
RAPID = ROOT / "skills" / "brood-hillclimb" / "scripts" / "rapid.py"
sys.path.insert(0, str(SCRIPTS))

import evolve as E  # noqa: E402
import evolve_dispatch as D  # noqa: E402

ROUTE_A, ROUTE_B = "claude/evo-fixture-a", "codex/evo-fixture-b"  # undeclared fixture ids
QS = D.rapid_module()[0].hc.BENCHMARK_QUESTIONS
A, B = [10, 10.4, 10.1, 10.3, 10.2], [20, 21, 20.5, 22, 20.7]  # rank-sum p = 1/126 < 1/100
A63, B63 = [1, 1.1, 1.2, 1.3, 5.5], [5, 6, 7, 8, 9]  # p = 1/63: Bonferroni blocks keep
SNIPPETS = ["def area(w, h):\n    return w * h\n",
            "import math\n\n\ndef hyp(a, b):\n    return math.sqrt(a * a + b * b)\n",
            "class Stack:\n    def __init__(self):\n        self.items = []\n\n"
            "    def push(self, x):\n        self.items.append(x)\n",
            "def fizz(n):\n    out = []\n    for i in range(n):\n        out.append('fizz' if i % 3 == 0 else str(i))\n"
            "    return out\n",
            "WORDS = {'alpha': 1, 'beta': 2}\n\n\ndef lookup(key):\n    return WORDS.get(key, -1)\n",
            "async def fetch(queue):\n    while not queue.empty():\n        yield await queue.get()\n"]


def alt(a, b):
    return [{"arm": arm, "value": v} for pair in zip(a, b) for arm, v in zip("AB", pair)]


@unittest.skipUnless(shutil.which("git"), "needs git")
class World(unittest.TestCase):
    seed = "s1"  # with these scores: arm_a draft -> arm_b child -> arm_a grandchild
    novelty = None

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(os.path.realpath(temp.name))
        if E.worktree_of(str(self.tmp)):
            self.skipTest("temporary directory is inside a Git worktree")
        self.repo, self.n = self.tmp / "repo", 0
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "src" / "solver.py").write_text("def solve():\n    return 0\n")
        (self.repo / "README.md").write_text("fixture\n")
        (self.repo / "eval.py").write_text("print('frozen scorer')\n")
        self.git("init", "-q")
        self.base = self.commit(None, {})
        self.git("branch", "-f", "evolve-base", self.base)
        (self.tmp / "h").mkdir()
        shutil.copy(str(self.repo / "eval.py"), str(self.tmp / "h" / "eval.py"))
        self.state, self.swarm = str(self.tmp / "evolve"), self.tmp / "swarm"
        self.swarm.mkdir()
        cfg = {"base_commit": self.base, "editable": ["src/*.py"], "harness": ["eval.py"],
               "objective": {"metric": "score", "direction": "higher"},
               "descriptors": [{"name": "loc", "edges": [10, 20, 30, 40, 50]}],
               "islands": {"count": 1, "migration_interval": 1000}, "meta": {"cadence": 1000},
               "arms": [{"arm_id": "arm_a", "route": ROUTE_A, "style": "diff", "enabled": True},
                        {"arm_id": "arm_b", "route": ROUTE_B, "style": "diff", "enabled": True}],
               "budgets": {"max_nodes": 40, "max_evals": 40}, "seed": self.seed}
        if self.novelty:
            cfg["novelty"] = self.novelty
        self.evolve("init", "--config", self.put(cfg), "--harness-root", str(self.tmp / "h"))

    # ------------------------------------------------------------ helpers
    def git(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        return subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c",
                               "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
                              + list(args), check=True, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE).stdout.decode().strip()

    def commit(self, parent, files):
        if parent:
            self.git("checkout", "-q", "--detach", parent)
        for rel, text in files.items():
            (self.repo / rel).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "c%d" % len(files))
        return self.git("rev-parse", "HEAD")

    def put(self, payload, name=None):
        self.n += 1
        path = self.tmp / (name or "in%d.json" % self.n)
        path.write_text(json.dumps(payload))
        return str(path)

    def cli(self, main, argv, code):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = guarded_main(lambda: main(argv))
        self.assertEqual(rc, code, err.getvalue() + out.getvalue())
        return json.loads(out.getvalue()) if out.getvalue().strip() else err.getvalue()

    def evolve(self, cmd, *args, code=0):
        return self.cli(E.main, [cmd, "--state-dir", self.state] + list(args), code)

    def dispatch(self, cmd, *args, code=0):
        return self.cli(D.main, [cmd, "--state-dir", self.state] + list(args), code)

    def node(self, nid):
        return json.loads((Path(self.state) / "archive.json").read_text())["nodes"][nid]

    def validate(self, plan_path):
        proc = subprocess.run([sys.executable, str(SWARM), "validate", plan_path], cwd=str(self.tmp),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("plan is valid", proc.stdout)
        return json.loads(Path(plan_path).read_text())

    def unit_state(self, uid, state, head=None, attempt=None, **extra):
        path = self.swarm / D.SWARM_STATE
        doc = json.loads(path.read_text()) if path.exists() else {"units": {}}
        attempt = attempt or "%s-a%d" % (uid, len(doc["units"]) + 1)
        adir = self.tmp / "attempts" / attempt
        adir.mkdir(parents=True, exist_ok=True)
        us = dict({"state": state, "attempt_dir": str(adir)}, **extra)
        if head:
            us["attempt_produced_heads"] = {attempt: head}
        doc["units"][uid] = us
        path.write_text(json.dumps(doc))
        return adir

    def mutate_plan(self):
        out = str(self.tmp / ("mutate%d.json" % self.n))
        self.n += 1
        self.dispatch("emit-mutate-plan", "--repo", str(self.repo), "--target-branch", "evolve-base",
                      "--out", out)
        return self.validate(out)

    def ingest_code(self, slot, head, code=0):
        self.unit_state("evolve-" + slot, "READY_FOR_PR", head)
        return self.dispatch("ingest-code", "--slot", slot, "--repo", str(self.repo),
                             "--swarm-state-dir", str(self.swarm), code=code)

    def eval_plan(self):
        out = str(self.tmp / ("eval%d.json" % self.n))
        self.n += 1
        self.dispatch("emit-eval-plan", "--scorer", "python3 /frozen/score.py", "--out", out,
                      "--sbatch=--time=00:10:00", "--sbatch=--mem=2G")
        return self.validate(out)

    def receipt(self, nid, status="SCORED", score=1.0, loc=5, **over):
        adir = self.unit_state("evolve-eval-" + nid, "DONE")
        bind = json.loads((Path(self.state) / D.BIND).read_text())
        rec = dict({"attempt_id": adir.name, "node_id": nid, "git_commit": bind["evals"][nid]["git_commit"],
                    "harness_sha256": bind["evals"][nid]["harness_sha256"], "status": status,
                    "metrics": {"score": score}, "behavior": {"loc": loc}}, **over)
        (adir / D.RECEIPT).write_text(json.dumps(rec))
        return adir

    def ingest_eval(self, nid, code=0):
        return self.dispatch("ingest-eval", "--node", nid, "--swarm-state-dir", str(self.swarm),
                             code=code)

    def generation(self, files, score, loc, batch=1):
        slots = self.evolve("plan-next", "--batch", str(batch))["slots"]
        plan = self.mutate_plan()
        bind, nodes = D.load_bind(self.state), []
        for slot in slots:
            parent = D.commit_of({"base_commit": self.base}, bind, slot["parent_id"])
            nodes.append(self.ingest_code(slot["slot"], self.commit(parent, files(slot))))
        self.eval_plan()
        for mut in nodes:
            self.receipt(mut["node_id"], score=score, loc=loc)
            self.ingest_eval(mut["node_id"])
        return slots, plan, nodes

    def rapid(self, *argv, code=0):
        return self.cli(D.rapid_module()[0].main, list(argv) + ["--state-dir", str(self.tmp / "rapid")], code)

    def rapid_init(self, harness):
        return self.rapid("init", "--harness", str(harness), "--editable", "src/solver.py", "--metric", "score",
                          "--direction", "higher", "--min-effect", "0.1", "--budget-seconds", "60",
                          "--max-attempts", "10", "--base-commit", self.base)

    def arms(self):
        return {k: v["pulls"] for k, v in self.evolve("status")["arms"].items()}


class StagePlans(World):
    def test_both_stages_pass_real_validate_and_stage_b_never_needs_a_code_unit(self):
        slots = self.evolve("plan-next", "--batch", "2")["slots"]
        plan = self.mutate_plan()
        units = {u["id"]: u for u in plan["units"]}
        self.assertEqual(sorted(units), ["evolve-g0s0", "evolve-g0s1"])
        for slot in slots:
            u = units["evolve-" + slot["slot"]]
            route = {"arm_a": ROUTE_A, "arm_b": ROUTE_B}[slot["arm_id"]]
            self.assertEqual((u["kind"], u["scope"], u["provider"], u["backend"]),
                             ("code", ["src/*.py"], route, route.split("/")[0]))
            self.assertIn(self.base, u["prompt"])
            self.assertIn("eval.py", u["prompt"])
        for i, slot in enumerate(slots):
            mut = self.ingest_code(slot["slot"], self.commit(self.base, {"src/solver.py": SNIPPETS[i]}))
            self.assertEqual(mut["status"], "QUEUED_EVAL")
        out = str(self.tmp / "stage_b.json")
        self.assertIn("scheduler", self.dispatch("emit-eval-plan", "--scorer", "sbatch run.sh", "--out", out,
                                                 code=2))
        stage_b = self.eval_plan()
        bind = D.load_bind(self.state)
        self.assertEqual(len(stage_b["units"]), 2)
        for u in stage_b["units"]:
            nid = u["id"].rsplit("-", 1)[1]
            self.assertEqual((u["kind"], u["outputs"], u.get("needs")), ("slurm", [D.RECEIPT], None))
            self.assertIn(bind["nodes"][nid]["git_commit"], u["command"])
            self.assertIn(D.harness_digest(E.open_campaign(self.state)[1]), u["command"])
        self.assertNotIn("evolve-g0s", json.dumps(stage_b))


class IngestCode(World):
    def test_git_derived_facts_are_filed_and_the_fence_ignores_the_callers_claims(self):
        slots = [s["slot"] for s in self.evolve("plan-next", "--batch", "3")["slots"]]
        self.mutate_plan()
        head = self.commit(self.base, {"src/solver.py": SNIPPETS[0]})
        mut = self.ingest_code(slots[0], head)
        node = self.node(mut["node_id"])
        diff = subprocess.run(["git", "-C", str(self.repo), "diff", "--src-prefix=a/", "--dst-prefix=b/",
                               "--no-renames", self.base, head, "--"], stdout=subprocess.PIPE).stdout
        self.assertEqual((node["status"], node["changed_paths"]), ("QUEUED_EVAL", ["src/solver.py"]))
        self.assertEqual(node["tree_sha256"], self.git("rev-parse", head + "^{tree}"))
        self.assertEqual(node["diff_sha256"], E.sha(diff))
        self.assertIsNotNone(node["canonical_ast_sha256"])

        self.unit_state("evolve-" + slots[1], "RUNNING", head)
        self.assertIn("not READY_FOR_PR", self.dispatch(
            "ingest-code", "--slot", slots[1], "--repo", str(self.repo), "--swarm-state-dir", str(self.swarm),
            code=2))
        self.assertIn("changes nothing", self.ingest_code(slots[1], self.commit(self.base, {}), code=2))
        # The attempt claims a clean editable diff; only the Git commit is believed.
        bad = self.commit(self.base, {"src/solver.py": SNIPPETS[1], "eval.py": "print('rigged')\n"})
        self.unit_state("evolve-" + slots[1], "READY_FOR_PR", bad, changed_paths=["src/solver.py"], diff="")
        mut = self.dispatch("ingest-code", "--slot", slots[1], "--repo", str(self.repo),
                            "--swarm-state-dir", str(self.swarm))
        self.assertEqual(mut["status"], "FENCE_VIOLATION")
        self.assertIn("eval.py", mut["reason"])
        mut = self.ingest_code(slots[2], self.commit(self.base, {"README.md": "edited\n"}))
        self.assertEqual((mut["status"], mut["changed_paths"]), ("FENCE_VIOLATION", ["README.md"]))
        self.assertEqual(self.evolve("verify")["ok"], True)


class IngestEval(World):
    def test_receipts_bind_commit_harness_and_attempt_and_infra_never_penalizes(self):
        slots = self.evolve("plan-next", "--batch", "5")["slots"]
        self.mutate_plan()
        nids = [self.ingest_code(s["slot"], self.commit(self.base, {"src/solver.py": SNIPPETS[i]}))["node_id"]
                for i, s in enumerate(slots)]
        self.assertEqual([self.node(n)["status"] for n in nids], ["QUEUED_EVAL"] * 5)
        self.eval_plan()
        n1, n2, n3, n4, n5 = nids
        bind = D.load_bind(self.state)
        before = self.arms()
        self.receipt(n1, git_commit=bind["nodes"][n2]["git_commit"])
        self.receipt(n2, harness_sha256="0" * 64)
        for nid, why in ((n1, "git_commit"), (n2, "harness_sha256")):
            out = self.ingest_eval(nid)
            self.assertEqual(out["status"], "INVALID_EVAL")
            self.assertIn(why, out["note"])
        self.assertEqual(self.arms(), before)  # an evaluator integrity failure charges no arm

        good = self.receipt(n4, score=3.0)
        self.assertEqual(self.ingest_eval(n4)["status"], "ELITE")
        stolen = self.receipt(n3)
        (stolen / D.RECEIPT).write_text((good / D.RECEIPT).read_text().replace(n4, n3))
        self.assertIn("replayed receipt", self.ingest_eval(n3, code=2))
        self.unit_state("evolve-eval-" + n3, "DONE", attempt=good.name)
        self.assertIn("already evaluated node " + n4, self.ingest_eval(n3, code=2))
        self.assertEqual(self.node(n3)["status"], "QUEUED_EVAL")

        before, reserved = self.arms(), self.evolve("status")["evals_reserved"]
        self.unit_state("evolve-eval-" + n3, "PREEMPTED")
        self.receipt(n5, status="PREEMPTED")
        for nid in (n3, n5):
            self.assertEqual(self.ingest_eval(nid)["status"], "EVAL_INFRA_FAILED")
        self.assertEqual(self.arms(), before)
        self.assertEqual(self.evolve("status")["evals_reserved"], reserved - 2)
        self.assertEqual(self.ingest_eval(n5)["replayed"], True)


class EndToEnd(World):
    def test_multi_generation_promotion_confirms_through_untouched_hillclimb(self):
        _s0, _p0, (n1,) = self.generation(lambda s: {"src/solver.py": SNIPPETS[0]}, 1.0, 5)
        slots1, _p1, (n2,) = self.generation(lambda s: {"src/solver.py": SNIPPETS[0] + SNIPPETS[1]}, 0.5, 15)
        slots2, plan2, (n3,) = self.generation(
            lambda s: {"src/solver.py": SNIPPETS[0] + SNIPPETS[1] + SNIPPETS[2]}, 2.0, 25)
        n1, n2, n3 = n1["node_id"], n2["node_id"], n3["node_id"]
        self.assertEqual([(s[0]["arm_id"], s[0]["parent_id"]) for s in (slots1, slots2)],
                         [("arm_b", n1), ("arm_a", n2)])
        self.assertEqual([self.node(n)["status"] for n in (n1, n2, n3)], ["ELITE"] * 3)
        prompt = plan2["units"][0]["prompt"]
        self.assertIn("+import math", prompt)  # the base -> parent diff is injected
        self.assertIn("Inspiration %s" % n1, prompt)
        notes = self.tmp / "meta.md"
        notes.write_text("%s %s %s\n## Directives\n- prefer pure functions\n" % (n1, n2, n3))
        self.evolve("record-meta", "--text-file", str(notes))
        self.evolve("plan-next")
        self.assertIn("prefer pure functions", self.mutate_plan()["units"][0]["prompt"])

        self.rapid_init(self.tmp / "h" / "eval.py")
        packet_path = str(self.tmp / "packet.json")
        packet = self.dispatch("emit-promotion", "--node", n3, "--node", n1, "--rapid-state-dir",
                               str(self.tmp / "rapid"), "--batch-id", "b1", "--holdout-id", "h1",
                               "--holdout-sha256", "0" * 64, "--out", packet_path)
        by = {f["node_id"]: f for f in packet["finalists"]}
        self.assertEqual(by[n3]["lineage"], [n1, n2, n3])
        self.assertEqual(by[n3]["authors"], sorted([ROUTE_A, ROUTE_B]))
        self.assertEqual(by[n1]["authors"], [ROUTE_A])
        self.assertEqual(json.loads(Path(packet_path).read_text())["batch_id"], "b1")
        self.assertEqual([self.node(n)["status"] for n in (n1, n3)], ["PROMOTION_REQUESTED"] * 2)
        self.assertEqual(self.rapid("summary", "--json")["sealed_batches"][0]["finalists"], [n3, n1])
        again = self.dispatch("emit-promotion", "--node", n3, "--node", n1, "--rapid-state-dir",
                              str(self.tmp / "rapid"), "--batch-id", "b1", "--holdout-id", "h1",
                              "--holdout-sha256", "0" * 64, "--out", packet_path)
        self.assertTrue(again["seal_replayed"])

        spec = str(self.tmp / "review_spec.json")
        self.assertIn("run confirm-promote first", self.dispatch("ingest-confirmation", "--node", n3,
                                                                  "--out", spec, code=2))
        self.assertFalse(os.path.exists(spec))
        hstate = str(self.tmp / "hc")
        check = self.put(dict({q: "evidence" for q in QS}, errors=0))
        for nid, (a, b) in ((n3, (A, B)), (n1, (A63, B63))):
            self.rapid("confirm-promote", "--batch-id", "b1", "--finalist-id", nid, "--hillclimb-state-dir",
                       hstate, "--runs-json", self.put(alt(a, b)), "--checklist-json", check)
        out = self.dispatch("ingest-confirmation", "--node", n3, "--out", spec)
        self.assertEqual((out["decision"], out["releasable"], self.node(n3)["status"]),
                         ("keep", True, "CONFIRMED_KEEP"))
        argv = json.loads(Path(spec).read_text())["argv"]
        authors = [argv[i + 1] for i, x in enumerate(argv) if x == "--author"]
        self.assertEqual(authors, sorted([ROUTE_A, ROUTE_B]))
        self.assertTrue(argv[1].endswith("brood-review-gate/scripts/review.py"))
        self.assertEqual(self.dispatch("ingest-confirmation", "--node", n3, "--out", spec)["releasable"], True)

        os.unlink(spec)
        out = self.dispatch("ingest-confirmation", "--node", n1, "--out", spec)
        self.assertEqual((out["decision"], out["releasable"], out["review_spec"], self.node(n1)["status"]),
                         ("revert", False, None, "CONFIRMED_REVERT"))
        self.assertFalse(os.path.exists(spec))
        hc = D.rapid_module()[0].hc
        rows = hc.read_log(hstate)[2]
        self.assertEqual(sorted(r["verdict"] for k, r in rows if k == "decision"), ["keep", "revert"])
        self.assertEqual(len(rows), 4)  # hypothesis + decision per finalist, all written by hillclimb.py

    def test_promotion_refuses_a_rapid_campaign_on_another_harness(self):
        self.generation(lambda s: {"src/solver.py": SNIPPETS[0]}, 1.0, 5)
        other = self.tmp / "other_eval.py"
        other.write_text("print('frozen scorer')\n")
        self.rapid_init(other)
        out = self.dispatch("emit-promotion", "--node", "n0001", "--rapid-state-dir", str(self.tmp / "rapid"),
                            "--batch-id", "b1", "--holdout-id", "h1", "--holdout-sha256", "0" * 64,
                            "--out", str(self.tmp / "p.json"), code=2)
        self.assertIn("differs from the rapid campaign lock", out)
        self.assertEqual(self.node("n0001")["status"], "ELITE")

    def promote(self, *nodes, batch="b1", code=0):
        argv = [x for nid in nodes for x in ("--node", nid)]
        return self.dispatch("emit-promotion", *argv, "--rapid-state-dir", str(self.tmp / "rapid"),
                             "--batch-id", batch, "--holdout-id", "h1", "--holdout-sha256", "0" * 64,
                             "--out", str(self.tmp / "p.json"), code=code)

    def test_emit_promotion_resumes_after_a_crash_before_dispatch_json_is_saved(self):
        _s, _p, (n1,) = self.generation(lambda s: {"src/solver.py": SNIPPETS[0]}, 1.0, 5)
        _s, _p, (n2,) = self.generation(lambda s: {"src/solver.py": SNIPPETS[0] + SNIPPETS[1]}, 2.0, 25)
        n1, n2 = n1["node_id"], n2["node_id"]
        self.rapid_init(self.tmp / "h" / "eval.py")
        real = D.evolve

        def crash_on_n2(state_dir, command, *argv, **kw):
            if command == "request-promotion" and n2 in argv:
                raise D.Refusal("simulated crash after sealing and requesting " + n1)
            return real(state_dir, command, *argv, **kw)

        with mock.patch.object(D, "evolve", side_effect=crash_on_n2):
            self.assertIn("simulated crash", self.promote(n1, n2, code=2))
        self.assertEqual([self.node(n)["status"] for n in (n1, n2)], ["PROMOTION_REQUESTED", "ELITE"])
        self.assertEqual(self.rapid("summary", "--json")["sealed_batches"][0]["finalists"], [n1, n2])
        bind_path = Path(self.state) / D.BIND
        bind = json.loads(bind_path.read_text())
        self.assertEqual(sorted(bind["promotions"]), [n1])  # bound before the loop moved on
        bind["promotions"] = {}  # the crash also lost that save
        bind_path.write_text(json.dumps(bind))

        self.assertIn("outside batch b2", self.promote(n1, batch="b2", code=2))
        packet = self.promote(n1, n2)
        self.assertTrue(packet["seal_replayed"])
        self.assertEqual([f["node_id"] for f in packet["finalists"]], [n1, n2])
        self.assertEqual([self.node(n)["status"] for n in (n1, n2)], ["PROMOTION_REQUESTED"] * 2)
        promos = json.loads(bind_path.read_text())["promotions"]
        self.assertEqual({k: v["batch_id"] for k, v in promos.items()}, {n1: "b1", n2: "b1"})
        self.assertEqual(self.evolve("verify")["ok"], True)

    def test_a_request_with_the_batch_intent_but_no_rapid_seal_is_not_resumable(self):
        _s, _p, (n1,) = self.generation(lambda s: {"src/solver.py": SNIPPETS[0]}, 1.0, 5)
        n1 = n1["node_id"]
        self.rapid_init(self.tmp / "h" / "eval.py")
        self.evolve("request-promotion", "--node", n1, "--intent-key", "dispatch:promote:b1:" + n1)
        self.assertIn("outside batch b1", self.promote(n1, code=2))
        self.assertEqual(self.rapid("summary", "--json")["sealed_batches"], [])

    def test_protected_scripts_are_untouched(self):
        paths = ["skills/brood-swarm/scripts/unit.py", "skills/brood-hillclimb/scripts/hillclimb.py"]
        for ref in ("HEAD", "origin/main"):
            if subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--verify", "--quiet", ref],
                              stdout=subprocess.PIPE).returncode:
                continue
            proc = subprocess.run(["git", "-C", str(ROOT), "diff", "--stat", ref, "--"] + paths,
                                  stdout=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(proc.stdout, "", ref)


class RedirectHints(World):
    novelty = {"mode": "redirect"}

    def test_a_redirect_hint_author_is_excluded_from_review(self):
        slots = self.evolve("plan-next", "--batch", "2")["slots"]
        self.mutate_plan()
        self.assertEqual([(s["action"], s["arm_id"]) for s in slots], [("draft", "arm_a"), ("draft", "arm_b")])
        n1 = self.ingest_code(slots[0]["slot"], self.commit(self.base, {"src/solver.py": SNIPPETS[0]}))
        hint = self.ingest_code(slots[1]["slot"], self.commit(self.base, {"src/solver.py": SNIPPETS[0] + "# x\n"}))
        n1, hint = n1["node_id"], hint["node_id"]
        self.assertEqual(self.node(hint)["status"], "NEAR_SKIPPED")
        self.eval_plan()
        self.receipt(n1, score=1.0, loc=5)
        self.ingest_eval(n1)
        child_slots, plan, (child,) = self.generation(
            lambda s: {"src/solver.py": SNIPPETS[0] + SNIPPETS[1]}, 2.0, 25)
        slot, child = child_slots[0], child["node_id"]
        self.assertEqual((slot["arm_id"], slot["parent_id"], slot["inspiration_ids"], slot["hints"]),
                         ("arm_a", n1, [], [hint]))
        self.assertIn("Redirect hint " + hint, plan["units"][0]["prompt"])
        self.assertEqual(self.node(child)["status"], "ELITE")
        self.rapid_init(self.tmp / "h" / "eval.py")
        packet = self.dispatch("emit-promotion", "--node", child, "--rapid-state-dir", str(self.tmp / "rapid"),
                               "--batch-id", "b1", "--holdout-id", "h1", "--holdout-sha256", "0" * 64,
                               "--out", str(self.tmp / "p.json"))
        self.assertEqual(packet["finalists"][0]["lineage"], sorted([n1, hint, child]))
        self.assertEqual(packet["authors"], sorted([ROUTE_A, ROUTE_B]))
        hstate, check = str(self.tmp / "hc"), self.put(dict({q: "evidence" for q in QS}, errors=0))
        self.rapid("confirm-promote", "--batch-id", "b1", "--finalist-id", child, "--hillclimb-state-dir",
                   hstate, "--runs-json", self.put(alt(A, B)), "--checklist-json", check)
        argv = self.dispatch("ingest-confirmation", "--node", child, "--out", str(self.tmp / "spec.json"))["argv"]
        self.assertIn(ROUTE_B, [argv[i + 1] for i, x in enumerate(argv) if x == "--author"])


if __name__ == "__main__":
    unittest.main()
