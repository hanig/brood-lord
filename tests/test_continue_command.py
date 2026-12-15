"""Exercise continuation seed authority and atomic plan publication via the CLI."""
import contextlib
import copy
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from tests import test_validate_seeds as seed_fixture
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SWARM = ROOT / "skills/brood-swarm/scripts/swarm.py"


class ContinueCommandTests(unittest.TestCase):
    def setUp(self):
        with mock.patch.dict(os.environ, {k: v for k, v in os.environ.items()
                                          if not k.startswith("GIT_")}, clear=True):
            seed_fixture.ValidateSeedsTests.setUp(self)
        self.tmp = self.tmp.resolve()
        self.repo, self.origin = self.repo.resolve(), self.origin.resolve()
        self.git("remote", "set-url", "origin", str(self.origin))
        self.root = self.base
        self.base = self.commit("recorded base")
        self.git("checkout", "-qb", "swarm-a1")
        self.head = self.commit("judged head")
        self.tip = self.commit("later branch tip")
        self.git("push", "-q", "origin", "swarm-a1")
        self.git("checkout", "-qb", "override", self.base)
        self.override = self.commit("explicit override")
        self.git("push", "-q", "origin", "override")
        self.git("checkout", "-qb", "unrelated", self.root)
        self.unrelated = self.commit("does not descend from recorded base")
        self.git("push", "-q", "origin", "unrelated")
        self.git("checkout", "-q", "main")
        self.target = self.commit("advanced target")
        self.git("push", "-q", "origin", "main")
        self.unit = {"id": "old", "kind": "code", "repo": str(self.repo),
                     "target_branch": "main", "provider": "codex",
                     "mode": "full-access", "prompt": "old prompt",
                     "scope": ["tests/*"], "inputs": [], "outputs": ["evidence.md"],
                     "max_attempts": 1, "tracker": "ARC-2189"}
        self.plan = {"name": "continuations", "units": [self.unit]}
        self.plan_path = self.tmp / "plan.json"
        self.attempt = self.tmp / "attempts/a1"
        self.attempt.mkdir(parents=True)
        self.intent = {"schema_version": 5, "unit_id": "old", "attempt_id": "a1",
                       "repo": str(self.repo), "base_commit": self.base,
                       "base_tree": self.git("rev-parse", self.base + "^{tree}"),
                       "repository_remote": str(self.origin),
                       "repository_remote_raw": str(self.origin),
                       "branch": "swarm-a1", "judgment_ref": "refs/heads/swarm-a1",
                       "target_branch": "main", "worktree_slug": "a1",
                       "launch_host": "fixture", "captured_at": "fixture"}
        self.us = {"attempt_dir": str(self.attempt),
                   "attempt_launch_intents": {"a1": self.intent},
                   "attempt_produced_heads": {"a1": self.head}}
        self.state = {"units": {"old": self.us}}
        self.state_dir = self.tmp / "state"
        self.state_dir.mkdir()
        self.prompt = self.tmp / "prompt.txt"
        self.prompt.write_bytes("New prompt\r\n\n  caf\u00e9\t\r\n".encode("utf-8"))
        self.save()

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], env=self.env,
                              check=True, capture_output=True, text=True,
                              timeout=30).stdout.strip()

    def commit(self, message):
        (self.repo / "file.txt").write_text(message + "\n")
        self.git("add", "file.txt")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def save(self):
        self.plan_path.write_text(json.dumps(self.plan, indent=4) + "\n")
        (self.state_dir / "swarm-state.json").write_text(json.dumps(self.state))

    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(SWARM), *args], cwd=str(self.tmp),
                              env=self.env, capture_output=True, text=True, timeout=60)

    def continuation(self, *args):
        return self.run_cli("continue", str(self.plan_path), "--state-dir",
                            str(self.state_dir), "--unit", "old", "--new-id", "new",
                            "--prompt-file", str(self.prompt), *args)

    def result_unit(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def snapshot(self):
        # The shared seed check may write fetch metadata, as validate does.
        # Include checkout/index/ref identities alongside all non-Git bytes.
        return (seed_fixture.ValidateSeedsTests.snapshot(self),
                self.git("rev-parse", "HEAD"),
                self.git("ls-files", "--stage"), self.git("show-ref"),
                self.git("worktree", "list", "--porcelain"))

    def test_preview_matches_hand_computation_without_publishing(self):
        before = self.snapshot()
        unit = self.result_unit(self.continuation())
        expected_base = self.git("merge-base", "origin/main", self.head)
        self.git("merge-base", "--is-ancestor", self.base, self.head)
        self.git("merge-base", "--is-ancestor", expected_base, self.target)
        self.assertEqual(unit["seed"], {"ref": "refs/heads/swarm-a1",
                         "head": self.head, "base": expected_base,
                         "evidence": str(self.attempt / "evidence.md")})
        self.assertEqual(unit["prompt"].encode("utf-8"), self.prompt.read_bytes())
        expected = dict(self.unit, id="new", seed=unit["seed"], prompt=unit["prompt"],
                        description="Continuation of old",
                        author_history=[{"unit": "old", "attempt": "a1", "identity": None}])
        self.assertEqual(unit, expected)
        self.assertEqual(self.snapshot(), before)

    def test_multihop_carries_captured_history_and_unknowns_without_mirrors(self):
        sys.path.insert(0, str(SWARM.parent))
        import swarm_continue as SC
        import swarm_code_launch as SCL
        ancestor = {"unit": "ancestor", "attempt": "z0", "identity": "p/ancestor"}
        # The plan and latest intent carry different lineage: reading just
        # either one must lose a real record. A's legacy a1 is unknown.
        self.unit["author_history"] = [ancestor]
        captured_only = {"unit": "older", "attempt": "z1", "identity": None}
        self.us["attempt_launch_intents"]["a2"] = dict(
            self.intent, schema_version=6, attempt_id="a2", provider="p/second",
            author_history=[captured_only])
        args = SimpleNamespace(unit="old", new_id="middle", state_dir=str(self.state_dir),
                               head_ref=None, prompt_file=str(self.prompt))
        state_before = copy.deepcopy(self.state)
        middle = SC._continuation(self.plan, self.state, args)
        expected = [ancestor, {"unit": "old", "attempt": "a1", "identity": None},
                    captured_only, {"unit": "old", "attempt": "a2", "identity": "p/second"}]
        self.assertEqual(middle["author_history"], expected)
        self.assertEqual(self.state, state_before)
        self.plan["units"].append(middle)
        middle.update(provider="p/third")
        # Freeze B's history via the real capture path. Its seed keeps the
        # old head; the cached source here is the coordinator's base observation.
        source = dict(self.intent, target_commit=self.base)
        error, anchor = SCL._capture_code_launch(
            self.tmp / "b1", middle, dispatch_source=source)
        self.assertIsNone(error)
        self.assertEqual(anchor["intent"]["author_history"], expected)
        self.git("push", "-q", "origin", self.head + ":refs/heads/swarm-b1")
        self.state["units"]["middle"] = {
            "attempt_dir": str(self.tmp / "b1"),
            "attempt_launch_intents": {"b1": anchor["intent"]},
            "attempt_produced_heads": {"b1": self.head}}
        # Routing edits and removal of B's plan history cannot erase the
        # captured history or change either predecessor's frozen identity.
        middle.update(provider="changed/provider", model="changed-model", author_history=[])
        self.unit.update(provider="changed/old", model="changed-old-model")
        args.unit, args.new_id = "middle", "last"
        state_before = copy.deepcopy(self.state)
        last = SC._continuation(self.plan, self.state, args)
        self.assertEqual(last["author_history"], expected + [
            {"unit": "middle", "attempt": "b1", "identity": "p/third"}])
        self.assertEqual(self.state, state_before)
        for us in self.state["units"].values():
            self.assertFalse([key for key in us if "author" in key])

    def test_write_appends_exactly_one_valid_unit(self):
        preview = self.result_unit(self.continuation())
        self.plan_path.chmod(0o640)
        written = self.result_unit(self.continuation("--write"))
        self.assertEqual(written, preview)
        self.assertEqual(json.loads(self.plan_path.read_text()),
                         dict(self.plan, units=[self.unit, preview]))
        self.assertEqual(self.plan_path.stat().st_mode & 0o777, 0o640)
        result = self.run_cli("validate", str(self.plan_path), "--check-seeds")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_head_precedence(self):
        unit = self.result_unit(self.continuation("--head-ref", "refs/heads/override"))
        self.assertEqual(unit["seed"]["head"], self.override)
        self.assertEqual(unit["seed"]["ref"], "refs/heads/override")
        self.assertEqual(self.result_unit(self.continuation())["seed"]["head"], self.head)
        self.us["attempt_produced_heads"] = {"older-attempt": self.override}
        self.save()
        self.assertEqual(self.result_unit(self.continuation())["seed"]["head"], self.tip)

    def assert_refusal(self, message, *args):
        before = self.snapshot()
        result = self.continuation("--write", *args)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(message, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.snapshot(), before)

    def test_duplicate_id_refused(self):
        self.plan["units"].append(dict(self.unit, id="new"))
        self.save()
        self.assert_refusal("already exists")

    def test_old_missing_refused(self):
        self.plan["units"] = []
        self.save()
        self.assert_refusal("OLD unit")

    def test_no_recorded_attempt_refused(self):
        del self.us["attempt_dir"]
        self.save()
        self.assert_refusal("no recorded attempt")

    def test_non_descendant_refused(self):
        # A merge-base exists, but the recorded launch base is not an ancestor.
        self.assert_refusal("recorded base/head ancestry", "--head-ref", "refs/heads/unrelated")

    def test_unresolved_ref_refused_without_fallback(self):
        self.assert_refusal("seed.ref", "--head-ref", "")
        self.assert_refusal("does not resolve", "--head-ref", "refs/heads/missing")
        self.us["attempt_produced_heads"] = {}
        self.git("push", "-q", "origin", ":refs/heads/swarm-a1")
        self.save()
        self.assert_refusal("does not resolve")

    def test_evidence_head_has_no_effect(self):
        (self.attempt / "evidence.md").write_text(json.dumps({"head": self.tip}))
        (self.attempt / "receipt.json").write_text(json.dumps({"head": self.override}))
        before = self.snapshot()
        self.assertEqual(self.result_unit(self.continuation())["seed"]["head"], self.head)
        self.assertEqual(self.snapshot(), before)

    def test_remote_only_objects_use_shared_fetch_without_publishing(self):
        fresh = self.tmp / "fresh"
        self.git("clone", "-q", "--no-local", "--single-branch", "--branch", "main",
                 str(self.origin), str(fresh))
        self.repo = fresh
        self.unit["repo"] = self.intent["repo"] = str(fresh)
        self.save()
        before = self.snapshot()
        absent = subprocess.run(["git", "-C", str(fresh), "cat-file", "-e", self.head],
                                env=self.env, capture_output=True)
        self.assertNotEqual(absent.returncode, 0)
        self.assertEqual(self.result_unit(self.continuation())["seed"]["head"], self.head)
        self.assertEqual(self.git("cat-file", "-t", self.head), "commit")
        self.assertEqual(self.git("for-each-ref", "refs/hanig-swarm-seeds/"), "")
        self.assertEqual(self.snapshot(), before)

    def test_validation_failure_does_not_publish(self):
        self.unit["inputs"] = "not a list"
        self.save()
        self.assert_refusal("inputs")

    def apply_tickets(self, *args):
        return self.result_unit(self.continuation(
            "--write", "--tickets", str(self.draft_file), *args))

    def published(self):
        return [(p.read_bytes(), p.stat().st_ino) for p in (self.plan_path, self.draft_file)]

    def plan_now(self):
        return json.loads(self.plan_path.read_text())

    def mapped_draft(self):
        sys.path.insert(0, str(ROOT / "skills/brood-project/scripts"))
        import tickets as T
        self.draft_file = self.tmp / "tickets.json"
        d = T.draft(self.plan)
        d["approval"] = {"state": "granted", "content_digest": "keep-exact"}
        for i in d["issues"]:
            i.update(identifier="ARC-2189", linear_id="issue-id",
            extra={"text": "café\r\n", "number": 1})
        self.draft_file.write_text(json.dumps(d))
        return d

    def dependents(self):
        self.plan["units"].extend([
            dict(self.unit, id="d1", needs=["old"]),
            dict(self.unit, id="d2", needs=["old", "d1"])])
        self.save()

    def test_chained_repoints(self):
        self.dependents()
        d = self.mapped_draft()
        flags = ("--write", "--repoint-dependents", "--tickets", str(self.draft_file))
        self.result_unit(self.continuation(*flags))
        p = self.plan_now()
        self.assertEqual([u.get("needs") for u in p["units"][:3]],
            [None, ["new"], ["new", "d1"]])
        got = json.loads(self.draft_file.read_text())
        self.assertEqual(got, dict(d, issues=d["issues"] + [
            dict(d["issues"][0], unit="new", continuation_of="old")]))
        before = self.published()
        self.result_unit(self.continuation(*flags))
        self.assertEqual(before, self.published())
        self.state["units"]["new"] = dict(self.us, attempt_launch_intents={
            "a1": dict(self.intent, unit_id="new")})
        (self.state_dir / "swarm-state.json").write_text(json.dumps(self.state))
        self.result_unit(self.continuation(*flags, "--unit", "new", "--new-id", "last"))
        p = self.plan_now()
        self.assertEqual([u.get("needs") for u in p["units"][:3]],
            [None, ["last"], ["last", "d1"]])
        import tickets as T
        got = json.loads(self.draft_file.read_text())
        self.assertEqual(got["issues"][-1], dict(got["issues"][-2],
            unit="last", continuation_of="new"))
        self.assertEqual(T.check(p, got), [])

    def test_started_dependents_refuse(self):
        self.dependents()
        self.mapped_draft()
        for record in ({"attempts": ["past"]}, {"attempt_dir": "past"},
            {"attempt_launch_intents": {"past": {}}}):
            with self.subTest(record=record):
                self.state["units"]["d2"] = record
                self.save()
                self.assert_refusal("d2", "--repoint-dependents", "--tickets",
            str(self.draft_file))

    def test_repoint_is_opt_in(self):
        self.dependents()
        self.result_unit(self.continuation("--write"))
        self.assertEqual(self.plan_now()["units"][:3],
            self.plan["units"])

    def test_ticket_refusals_precede_write(self):
        d = self.mapped_draft()
        self.draft_file.write_text(json.dumps(dict(d, issues=[])))
        self.assert_refusal("old", "--tickets", str(self.draft_file))
        for extra in ({"unit_digest": "different"}, {"extra": {"text": "café\r\n", "number": True}}):
            conflict = dict(d["issues"][0], unit="new", continuation_of="old", **extra)
            self.draft_file.write_text(json.dumps(dict(d, issues=d["issues"] + [conflict])))
            self.assert_refusal("new", "--tickets", str(self.draft_file))

    def test_crash_recovery_and_fsync(self):
        self.crash_recovery()

    def crash_recovery(self, advance_refs=False, fresh=False):
        sys.path.insert(0, str(SWARM.parent))
        import swarm_continue as SC
        self.dependents()
        if advance_refs:
            self.unit["target_branch"] = self.intent["target_branch"] = "retry-target"
            self.us["attempt_produced_heads"]["a1"] = self.tip
            self.git("push", "-q", "origin", self.base + ":refs/heads/retry-target")
            self.save()
        self.mapped_draft()
        before_draft = self.draft_file.read_bytes()
        args = SimpleNamespace(plan=str(self.plan_path), state_dir=str(self.state_dir),
            unit="old", new_id="new", prompt_file=str(self.prompt),
            head_ref="refs/heads/swarm-a1" if advance_refs else None,
            write=True, repoint_dependents=True,
            tickets=str(self.draft_file))
        if fresh:
            args.fresh = True
        original = SC._append
        writes, events = [], []
        real_sync, real_replace = SC.os.fsync, SC.os.replace

        def sync(fd):
            events.append("fsync")
            return real_sync(fd)

        def replace(src, dst):
            self.assertEqual(events[-1], "fsync")
            events.append("rename")
            return real_replace(src, dst)

        def crash(path, *rest):
            writes.append(path.name)
            original(path, *rest)
            raise OSError("injected crash after first publication")

        with mock.patch.object(SC, "_append", side_effect=crash), \
                mock.patch.object(SC.os, "fsync", side_effect=sync), \
                mock.patch.object(SC.os, "replace", side_effect=replace):
            self.assertEqual(SC.continue_plan(args, lambda p: None), 1)
        self.assertEqual(writes, ["plan.json"])
        self.assertEqual(self.draft_file.read_bytes(), before_draft)
        self.assertEqual(self.plan_now()["units"][1]["needs"], ["new"])
        before_plan = self.plan_path.read_bytes()
        if advance_refs:
            self.git("checkout", "-q", "swarm-a1")
            self.commit("advanced head")
            self.git("push", "-q", "origin", "swarm-a1")
            self.git("push", "-q", "origin", self.head + ":refs/heads/retry-target")
        with mock.patch.object(SC, "_append", wraps=original) as append, \
                mock.patch.object(SC.os, "fsync", side_effect=sync), \
                mock.patch.object(SC.os, "replace", side_effect=replace):
            self.assertEqual(SC.continue_plan(args, lambda p: None), 0)
            self.assertEqual([c.args[0].name for c in append.call_args_list], ["tickets.json"])
            append.reset_mock()
            self.assertEqual(SC.continue_plan(args, lambda p: None), 0)
            append.assert_not_called()
        self.assertEqual(events, ["fsync", "rename", "fsync", "rename"])
        self.assertEqual(before_plan, self.plan_path.read_bytes())
        if fresh:
            published = self.plan_now()["units"][-1]
            self.assertEqual(published["id"], "new")
            self.assertNotIn("seed", published)
            self.assertEqual(json.loads(self.draft_file.read_text())["issues"][-1][
                "continuation_of"], "old")

    def test_exact_draft_copy(self):
        d = self.mapped_draft()
        i = d["issues"][0]
        i.update(precise="NUMBER", huge="BIG")
        d["issues"].append(dict(i, unit="new", continuation_of="old", precise="DIFFERENT"))
        raw = json.dumps(d).replace('"NUMBER"', '0.12345678901234567891')
        self.draft_file.write_text(raw.replace('"DIFFERENT"', '0.12345678901234567892'))
        self.assert_refusal("new", "--tickets", str(self.draft_file))
        d["issues"].pop()
        value = "z"
        for _ in range(600):
            value = [value]
        d["nested_metadata"] = i["nested"] = value
        raw = json.dumps(d, ensure_ascii=False).replace("café", "café\\/")
        raw = raw.replace('"BIG"', "1" * 5000)
        self.draft_file.write_text(raw.replace('"NUMBER"', '0.12345678901234567891'))
        self.apply_tickets()
        after = self.draft_file.read_text()
        self.assertEqual([i["precise"] for i in json.loads(after, parse_float=str, parse_int=str)["issues"]],
            ["0.12345678901234567891"] * 2)
        self.assertEqual(after.count("1" * 5000), 2)
        self.assertIn('café\\/', after)
        self.assertEqual(after.count('café\\/'), 2)
        self.assertEqual(json.loads(after, parse_int=str)["nested_metadata"], value)
        import tickets as T
        self.assertEqual(T.check(self.plan_now(), json.loads(after, parse_int=str)), [])
        before = self.draft_file.read_bytes()
        self.apply_tickets()
        self.assertEqual(before, self.draft_file.read_bytes())

    def test_recovery_after_ref_advances(self):
        self.crash_recovery(advance_refs=True)

    def test_bad_drafts_refuse_without_writes(self):
        self.mapped_draft()
        for malformed in ([], {"issues": [[]]}):
            self.draft_file.write_text(json.dumps(malformed))
            self.assert_refusal("cannot continue", "--tickets", str(self.draft_file))
            r = self.continuation("--write", "--tickets", str(self.draft_file))
            self.assertNotIn("Traceback", r.stderr)


    # --- swarm.py continue --fresh: clean-slate restart from target_branch ---

    def import_continue(self):
        sys.path.insert(0, str(SWARM.parent))
        import swarm_authors as SA
        import swarm_continue as SC
        return SA, SC

    def fresh_expected(self, unit):
        SA, _ = self.import_continue()
        expected = {k: v for k, v in self.unit.items() if k != "seed"}
        expected.update(id="new", prompt=unit["prompt"],
                        description="Clean-slate restart of old",
                        author_history=SA.collect_author_history(self.unit, self.us))
        return expected

    def test_fresh_and_head_ref_are_mutually_exclusive(self):
        # argparse refuses the pair as a usage error (exit 2) before any plan
        # I/O: a missing plan path yields the same usage error, not a read error.
        before = self.snapshot()
        for plan in (str(self.plan_path), str(self.tmp / "absent-plan.json")):
            result = self.run_cli("continue", plan, "--state-dir", str(self.state_dir),
                                  "--unit", "old", "--new-id", "new", "--prompt-file",
                                  str(self.prompt), "--fresh", "--head-ref",
                                  "refs/heads/override", "--write")
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("not allowed with argument", result.stderr)
            self.assertNotIn("cannot continue", result.stderr)
            self.assertEqual(result.stdout, "")
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.tmp / "absent-plan.json").exists())
        # Programmatic callers bypass argparse and still hit the PlanError guard.
        _, SC = self.import_continue()
        args = SimpleNamespace(plan=str(self.plan_path), state_dir=str(self.state_dir),
                               unit="old", new_id="new", prompt_file=str(self.prompt),
                               head_ref="refs/heads/override", fresh=True, write=True)
        before = self.snapshot()
        self.assertEqual(SC.continue_plan(args, lambda p: None), 1)
        self.assertEqual(self.snapshot(), before)

    def test_fresh_refuses_blank_prompt_but_seeded_behavior_is_unchanged(self):
        for blank in (b"", b" \t\r\n\n  "):
            self.prompt.write_bytes(blank)
            self.assert_refusal("--fresh requires a non-empty --prompt-file", "--fresh")
            # The seeded path keeps its prior behavior: it accepts the same
            # bytes verbatim, since the seed itself carries the prior work.
            unit = self.result_unit(self.continuation())
            self.assertIn("seed", unit)
            self.assertEqual(unit["prompt"].encode("utf-8"), blank)
        # Non-blank prompts keep their exact bytes, surrounding whitespace included.
        raw = "\n  restart: why it failed\r\n\tkeep X\n\n".encode("utf-8")
        self.prompt.write_bytes(raw)
        unit = self.result_unit(self.continuation("--fresh"))
        self.assertEqual(unit["prompt"].encode("utf-8"), raw)

    def test_fresh_ignores_only_a_leading_bom_when_judging_blankness(self):
        # A UTF-8 byte-order mark is encoding metadata, not instructions: a
        # BOM followed only by whitespace is still a blank restart prompt.
        for blank in (b"\xef\xbb\xbf", b"\xef\xbb\xbf\n", b"\xef\xbb\xbf\r\n",
                      b"\xef\xbb\xbf \t\r\n\n"):
            self.prompt.write_bytes(blank)
            self.assert_refusal("--fresh requires a non-empty --prompt-file", "--fresh")
            # The legacy seeded path still accepts the same bytes verbatim.
            unit = self.result_unit(self.continuation())
            self.assertIn("seed", unit)
            self.assertEqual(unit["prompt"].encode("utf-8"), blank)
        # A nonblank prompt keeps every byte, its leading BOM included.
        raw = b"\xef\xbb\xbf\nrestart: keep invariant X\r\n"
        self.prompt.write_bytes(raw)
        unit = self.result_unit(self.continuation("--fresh", "--write"))
        self.assertEqual(unit["prompt"].encode("utf-8"), raw)
        self.assertEqual(self.plan_now()["units"][-1], unit)

    def test_fresh_carries_real_identities_across_mixed_history(self):
        _, SC = self.import_continue()
        ancestor = {"unit": "ancestor", "attempt": "z0", "identity": "p/ancestor"}
        captured = {"unit": "older", "attempt": "z1", "identity": "p/older"}
        self.unit["author_history"] = [ancestor]
        self.unit["seed"] = {"ref": "refs/heads/swarm-a1", "base": self.base,
                             "head": self.head}
        # a1 is a legacy intent (identity unknown); a2 froze a real provider
        # and its own captured history.
        self.us["attempt_launch_intents"]["a2"] = dict(
            self.intent, schema_version=6, attempt_id="a2", provider="p/second",
            author_history=[captured])
        args = SimpleNamespace(unit="old", new_id="new", state_dir=str(self.state_dir),
                               head_ref=None, prompt_file=str(self.prompt), fresh=True)
        state_before = copy.deepcopy(self.state)
        new = SC._continuation(self.plan, self.state, args)
        self.assertNotIn("seed", new)
        self.assertEqual(new["author_history"], [
            ancestor, {"unit": "old", "attempt": "a1", "identity": None},
            captured, {"unit": "old", "attempt": "a2", "identity": "p/second"}])
        self.assertEqual(self.state, state_before)
        self.assertEqual(self.unit["author_history"], [ancestor])

    def test_fresh_keeps_control_plane_refusals(self):
        del self.us["attempt_dir"]
        self.save()
        self.assert_refusal("no recorded attempt", "--fresh")
        self.us["attempt_dir"] = str(self.attempt)
        self.unit["kind"] = "slurm"
        self.save()
        self.assert_refusal("continue requires a code unit", "--fresh")
        self.unit["kind"] = "code"
        self.us["attempt_launch_intents"] = {}
        self.save()
        self.assert_refusal("cannot continue", "--fresh")
        self.us["attempt_launch_intents"] = {"a1": self.intent}
        self.unit["target_branch"] = "missing-target"
        self.save()
        self.assert_refusal("cannot continue", "--fresh")

    def test_fresh_omits_seed_even_from_seeded_old_and_validates(self):
        before = self.snapshot()
        unit = self.result_unit(self.continuation("--fresh"))
        self.assertNotIn("seed", unit)
        self.assertEqual(unit, self.fresh_expected(unit))
        self.assertEqual(unit["prompt"].encode("utf-8"), self.prompt.read_bytes())
        self.assertEqual(self.snapshot(), before)
        # OLD is itself a seeded continuation: the restart must inherit none.
        self.unit["seed"] = {"ref": "refs/heads/swarm-a1", "base": self.base,
                             "head": self.head, "evidence": "../prior/evidence.md"}
        self.save()
        unit = self.result_unit(self.continuation("--fresh", "--write"))
        self.assertNotIn("seed", unit)
        self.assertEqual(unit, self.fresh_expected(unit))
        self.assertEqual(unit["author_history"],
                         [{"unit": "old", "attempt": "a1", "identity": None}])
        self.assertEqual(self.plan_now()["units"], [self.unit, unit])
        result = self.run_cli("validate", str(self.plan_path), "--check-seeds")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_fresh_works_on_unpushed_attempt_and_leaves_old_refs_unchanged(self):
        self.git("push", "-q", "origin", ":refs/heads/swarm-a1")
        self.git("update-ref", "refs/recovery/old-a1", self.tip)
        self.us["attempt_produced_heads"] = {}
        self.save()
        # The seeded path needs the drifted head on origin; --fresh does not.
        self.assert_refusal("does not resolve")
        local = self.git("rev-parse", "refs/heads/swarm-a1", "refs/recovery/old-a1")
        remote = self.git("ls-remote", str(self.origin))
        before = self.snapshot()
        unit = self.result_unit(self.continuation("--fresh", "--write"))
        self.assertNotIn("seed", unit)
        self.assertEqual(self.git("rev-parse", "refs/heads/swarm-a1",
                                  "refs/recovery/old-a1"), local)
        self.assertEqual(self.git("ls-remote", str(self.origin)), remote)
        self.assertNotIn("swarm-a1", remote)
        after = self.snapshot()
        # Only plan.json changed; every Git ref, index, HEAD and worktree is identical.
        self.assertEqual(after[1:], before[1:])

    def test_fresh_still_validates_old_declared_seed_but_not_old_output(self):
        # OLD's own failed output need not be on origin: with no declared seed
        # the restart derives and validates without it.
        self.git("push", "-q", "origin", ":refs/heads/swarm-a1")
        self.us["attempt_produced_heads"] = {}
        self.save()
        self.assertNotIn("seed", self.result_unit(self.continuation("--fresh")))
        # A seed OLD already declares is an input of the plan, not OLD's
        # output; full-plan validation keeps checking it, so a stale one
        # (ref deleted or force-moved off the declared range) refuses the
        # restart with no plan, state, ref or worktree change.
        self.unit["seed"] = {"ref": "refs/heads/swarm-a1", "base": self.base,
                             "head": self.head}
        self.save()
        self.assert_refusal("cannot be fetched", "--fresh")
        self.git("push", "-q", "origin", self.unrelated + ":refs/heads/swarm-a1")
        self.assert_refusal("is not reachable in order from seed.ref", "--fresh")
        result = self.run_cli("validate", str(self.plan_path), "--check-seeds")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        # Restoring the declared seed's reachability (an authorized step
        # outside `continue`) lets the same restart through, still unseeded.
        self.git("push", "-qf", "origin", self.tip + ":refs/heads/swarm-a1")
        unit = self.result_unit(self.continuation("--fresh", "--write"))
        self.assertNotIn("seed", unit)
        self.assertEqual(self.plan_now()["units"], [self.unit, unit])
        result = self.run_cli("validate", str(self.plan_path), "--check-seeds")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_fresh_repoints_and_maps_tickets_idempotently(self):
        self.dependents()
        d = self.mapped_draft()
        flags = ("--write", "--fresh", "--repoint-dependents",
                 "--tickets", str(self.draft_file))
        unit = self.result_unit(self.continuation(*flags))
        self.assertNotIn("seed", unit)
        p = self.plan_now()
        self.assertEqual([u.get("needs") for u in p["units"][:3]],
                         [None, ["new"], ["new", "d1"]])
        self.assertEqual(json.loads(self.draft_file.read_text()), dict(d, issues=d["issues"] + [
            dict(d["issues"][0], unit="new", continuation_of="old")]))
        before = self.published()
        self.assertEqual(self.result_unit(self.continuation(*flags)), unit)
        self.assertEqual(before, self.published())
        # A rerun whose derived unit differs from the published one refuses.
        self.prompt.write_text("a different prompt\n")
        self.assert_refusal("already exists and differs", "--fresh",
                            "--repoint-dependents", "--tickets", str(self.draft_file))

    def test_fresh_crash_recovery(self):
        self.crash_recovery(fresh=True)

    def test_cross_mode_published_reruns_refuse(self):
        self.mapped_draft()
        tickets = ("--tickets", str(self.draft_file))
        seeded = self.result_unit(self.continuation("--write", *tickets))
        self.assertIn("seed", seeded)
        self.assert_refusal("created as a seeded continuation; cannot rerun with --fresh",
                            "--fresh", *tickets)
        self.assert_refusal("created as a seeded continuation; cannot rerun with --fresh",
                            "--fresh", "--repoint-dependents")
        self.plan["units"] = [self.unit]
        self.mapped_draft()
        self.save()
        fresh = self.result_unit(self.continuation("--write", "--fresh", *tickets))
        self.assertNotIn("seed", fresh)
        self.assert_refusal("created as a clean-slate restart (--fresh); "
                            "cannot rerun as a seeded continuation", *tickets)
        self.assert_refusal("created as a clean-slate restart (--fresh); "
                            "cannot rerun as a seeded continuation", "--repoint-dependents")

    def test_fresh_dispatch_allocates_worktree_at_target_tip(self):
        _, SC = self.import_continue()
        import swarm as S
        import swarm_preflight as SP
        from tests.test_attempt_worktrees import FakePaseo
        from tests.scheduler_fixture import codex_environment
        # OLD carries a seed too, so a leak would reach the worker prompt.
        self.unit["seed"] = {"ref": "refs/heads/swarm-a1", "base": self.base,
                             "head": self.head}
        args = SimpleNamespace(unit="old", new_id="new", state_dir=str(self.state_dir),
                               head_ref=None, prompt_file=str(self.prompt), fresh=True)
        new = SC._continuation(self.plan, self.state, args)
        self.assertNotIn("seed", new)
        # target_branch advances after planning and before dispatch: the
        # worktree must start at the tip observed at dispatch, not at planning.
        planned = self.target
        self.target = self.commit("target advanced after planning")
        self.git("push", "-q", "origin", "main")
        self.assertNotEqual(self.target, planned)
        attempt = self.tmp / "runs/new/attempt-1"
        attempt.mkdir(parents=True)
        state = {"units": {}}
        fake = FakePaseo(self, self.tmp / "managed", S.U.run)
        env = dict(self.env, **codex_environment(self.tmp / "codex-fixture"))
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(S.U, "run", fake), \
                mock.patch.object(SP, "_installed_skill_snapshot",
                                  return_value={"skills": [], "errors": []}):
            job, error = S._submit(new, str(attempt), False, state, str(self.state_dir))
        self.assertIsNone(error)
        self.assertTrue(job)
        record = state["units"]["new"]
        intent = record["attempt_launch_intents"][attempt.name]
        self.assertNotIn("seed", intent)
        self.assertEqual(intent["base_commit"], self.target)
        facts = record["attempt_launch_facts"][attempt.name]
        workspace = facts["execution_workspace"]
        self.assertEqual(self.git("-C", workspace, "rev-parse", "HEAD"), self.target)
        self.assertEqual(self.git("-C", workspace, "rev-parse", "HEAD^"), planned)
        for drifted in (self.head, self.tip):
            self.assertNotEqual(self.target, drifted)
            ancestor = subprocess.run(
                ["git", "-C", workspace, "merge-base", "--is-ancestor", drifted, "HEAD"],
                env=self.env, capture_output=True)
            self.assertNotEqual(ancestor.returncode, 0)
        self.assertEqual(intent["author_history"],
                         [{"unit": "old", "attempt": "a1", "identity": None}])
        self.assertNotIn("CARRY FORWARD", fake.launches[0][-1])




EDGE = {"unit": "old", "attempt": "a1"}


class ScopedContinuationTests(unittest.TestCase):

    def setUp(self):
        ContinueCommandTests.setUp(self)
        sys.path.insert(0, str(SWARM.parent))
        self.unit["write_scopes"] = ["src"]
        self.intent["launch_host"] = os.uname().nodename
        facts = dict(self.intent, execution_workspace=str(self.repo), clean_at_launch=True,
                     workspace_identity={"realpath": str(self.repo)})
        self.us.update(state="READY_FOR_PR", attempts=[str(self.attempt)], gpu_hours=0,
                       job_id="fixture-agent", attempt_launch_facts={"a1": facts})
        self.save()
        base = {"kind": "code", "repo": str(self.repo), "target_branch": "main",
                "write_scopes": ["src"], "outputs": ["e"]}
        self.units = lambda **extra: {uid: dict(base, id=uid, **f) for uid, f in {
            "old": {}, "new": {"continues": dict(EDGE)}, **extra}.items()}

    def test_seeded_and_fresh_write_validate_and_dispatch_before_old_is_done(self):
        import swarm as S
        import swarm_code_launch as SCL
        import swarm_state as SS
        state_dir = str(self.state_dir)
        for mode in ((), ("--fresh",)):
            with self.subTest(mode=mode):
                self.plan["units"], self.state["units"] = [self.unit], {"old": self.us}
                self.dependents()
                self.mapped_draft()
                self.assert_refusal("--repoint-dependents", *mode)
                flags = ("--repoint-dependents", "--tickets", str(self.draft_file), *mode)
                preview = self.result_unit(self.continuation(*flags))
                self.assertEqual((preview["continues"], "seed" in preview), (EDGE, not mode))
                self.assertEqual(self.result_unit(self.continuation("--write", *flags)), preview)
                before = self.published()
                self.assertEqual(self.result_unit(self.continuation("--write", *flags)), preview)
                self.assertEqual(self.published(), before)
                result = self.run_cli("validate", str(self.plan_path), "--check-seeds")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertTrue(SS.acquire_lease(state_dir)[0])
                self.addCleanup(SS.release_lease, state_dir)
                state, calls = SS.load_state(state_dir), []
                with mock.patch.dict(os.environ, self.env, clear=True), \
                        mock.patch.object(S, "_submit", side_effect=lambda u, *a, **k: (
                            calls.append(u["id"]) or "engine-" + u["id"], None)):
                    S.advance(self.plan_now(), state, state_dir, str(self.tmp / "runs"),
                              False, accept_plan_change=True)
                self.assertEqual(calls, ["new"])
                self.assertEqual([state["units"][u]["state"] for u in ("old", "new")],
                                 ["READY_FOR_PR", "SUBMITTED"])
                error, anchor = SCL._capture_code_launch(
                    self.tmp / ("n" + str(len(mode))), preview,
                    dispatch_source=dict(self.intent, target_commit=self.base))
                self.assertEqual((error, anchor["intent"]["continues"]), (None, EDGE))
                # Exact frozen copy of the roots, in the intent persisted before submit.
                frozen = anchor["intent"]["write_scopes"]
                self.assertEqual(frozen, preview["write_scopes"])
                preview["write_scopes"].append("elsewhere")
                self.assertEqual(frozen, ["src"])
                error, anchor = SCL._capture_code_launch(
                    self.tmp / ("u" + str(len(mode))), dict(preview, write_scopes=[]),
                    dispatch_source=dict(self.intent, target_commit=self.base))
                self.assertNotIn("write_scopes", anchor["intent"])  # unscoped: nothing frozen

    def test_inadmissible_predecessor_refuses_creation_without_mutation(self):
        for change in ({"state": "FAILED"}, {"attempt_produced_heads": {}}):
            for mode in ((), ("--fresh",)):
                with self.subTest(change=change, mode=mode):
                    self.state["units"]["old"] = dict(self.us, **change)
                    self.save()
                    self.assert_refusal("predecessor 'old'", *mode)

    def test_static_ordering_table(self):
        import swarm as S
        edge = lambda **f: {"continues": dict(EDGE), **f}
        for extra, message in [
                ({}, None), ({"x": {"write_scopes": ["other"]}}, None),
                ({"last": {"continues": {"unit": "new", "attempt": "b1"}},
                  "d": {"needs": ["last"]}}, None),
                ({"y": {"write_scopes": ["src/a"], "needs": ["new"]}}, None),
                ({"new": {}}, "overlap"), ({"x": {}}, "overlap"),
                ({"d": {"needs": ["old"]}}, "--repoint-dependents"),
                ({"sib": edge()}, "linear"),
                ({"old": {"continues": {"unit": "new", "attempt": "n1"}}}, "cycle"),
                ({"old": {"needs": ["new"]}}, "cycle"),
                ({"new": edge(write_scopes=["src/a"])}, "different write_scopes"),
                ({"old": {"write_scopes": ["src", "d"]}, "new": edge(write_scopes=["d", "src"])},
                 None), ({"new": edge(write_scopes=["src", "src"])}, "different write_scopes"),
                ({"new": edge(repo=str(self.repo) + "/")}, "declaration spelling exactly"),
                ({"new": edge(target_branch="dev")}, "different target_branch"),
                ({"new": edge(repo="/other")}, "different repo"),
                ({"new": {"continues": {"unit": "old"}}}, "exactly unit and attempt"),
                ({"new": {"continues": {"unit": "old", "attempt": "../a1"}}}, "attempt id"),
                ({"new": edge(write_scopes=[])}, "non-empty write_scopes"),
                ({"new": edge(kind="slurm")}, "kind=code"),
                ({"new": {"continues": {"unit": "gone", "attempt": "a1"}}}, "not in the plan")]:
            with self.subTest(extra=extra):
                units = list(self.units(**extra).values())
                with (self.assertRaisesRegex(S.PlanError, message) if message
                      else contextlib.nullcontext()):
                    S.SV._validate_unit_fields(units)
                    S.SV._validate_ids_and_dag(units)
        plain = {"units": [dict(self.units()["old"], repo="repo")]}  # no edge: legacy digest
        self.assertEqual(S.SPR.plan_digest(plain), "269cac772d69fcf4f9c8db0a2c64abdf"
                         "3e2914ba7951bd2be9b3ea8922c9c8e4")

    def guard(self, **old):
        import swarm_continues as SCN
        state = {"units": {"old": dict(copy.deepcopy(self.us), **old), "new": {
            "state": None, "attempt_dir": None, "attempts": [], "gpu_hours": 0}}}
        return SCN.launch_problem(dict(self.units(), old=self.unit), state, "new"), state

    def test_live_guard_table(self):
        import swarm_continues as SCN
        for old, message in [
                ({}, None), ({"state": "DONE"}, None), ({"state": "SUPERSEDED"}, None),
                ({"attempt_dir": None, "state": None}, "pins"),
                ({"attempt_dir": str(self.tmp / "a2")}, "pins"),
                ({"state": "RUNNING"}, "RUNNING"),
                ({"attempt_launch_intents": {}}, "launch intent"),
                ({"attempt_produced_heads": {}}, "judged head"),
                ({"attempt_produced_heads": {"a1": "bad"}}, "valid object id"),
                ({"attempt_launch_intents": {"a1": dict(self.intent, repo="/x")}}, "in repo"),
                ({"attempt_launch_intents": {"a1": dict(self.intent, continues={
                    "unit": "root", "attempt": "r1"})}}, "plan now declares None"),
                ({"launch_recovery_problem": "x"}, "unresolved"),
                ({"host_judgment": "UNJUDGEABLE_HERE"}, "unresolved"),
                ({"attempt_provider_stops": {"a1": {"phase": "retained"}}}, "unresolved"),
                ({"state": "SUPERSEDED", "terminal_decision": {
                    "retains_live_resources": True}}, "unresolved")]:
            with self.subTest(old=old):
                problem = self.guard(**old)[0]
                self.assertTrue(problem is None if message is None else message in (problem or ""),
                                problem)
                self.assertNotIn("restore its recorded", problem or "")  # new never launched
        (self.repo / "src").mkdir()  # a subpath resolves to the same repository
        self.assertIsNone(SCN.launch_problem(dict(self.units(), old=dict(
            self.unit, repo=str(self.repo / "src"))), self.guard()[1], "new"))
        units, state = dict(self.units(), old=self.unit), {"units": {}}
        self.assertIn("no coordinator state", SCN.launch_problem(units, state, "new"))
        state = self.guard()[1]
        units["last"] = dict(units["new"], id="last", continues={"unit": "new", "attempt": "n1"})
        state["units"]["new"] = dict(copy.deepcopy(self.us), attempt_dir=str(self.tmp / "n1"),
                                     attempt_produced_heads={"n1": self.head},
                                     attempt_launch_facts={"n1": dict(
                                         self.us["attempt_launch_facts"]["a1"],
                                         unit_id="new", attempt_id="n1")},
                                     attempt_launch_intents={"n1": dict(
                                         self.intent, unit_id="new", attempt_id="n1",
                                         continues=EDGE)})
        self.assertIsNone(SCN.launch_problem(units, state, "last"))
        self.assertIn("continued by 'new'", SCN.launch_problem(units, state, "old"))
        self.assertIn("continued by 'last'", SCN.launch_problem(units, state, "new"))
        state["units"]["old"]["state"] = "RUNNING"  # stale ancestor two hops up
        self.assertIn("'old'", SCN.launch_problem(units, state, "last"))
        del units["last"], units["new"]["continues"]  # ratified edit drops the edge
        self.assertIn("plan now declares None", SCN.launch_problem(units, state, "new"))
        state["units"]["new"]["attempt_dir"] = None  # a retry cleared it; the pin stays
        self.assertIn("restore its recorded", SCN.launch_problem(units, state, "new"))
        # The recorded pin, not the plan, keeps OLD suppressed and NEW's place.
        state["units"]["old"]["state"] = "READY_FOR_PR"
        units["nxt"] = dict(units["old"], id="nxt", continues=dict(EDGE))
        for edit in ({"needs": ["old"]}, None):
            units.pop("new") if edit is None else units["new"].update(edit)
            for run_state in ("RUNNING", "ABANDONED"):
                state["units"]["new"]["state"] = run_state
                with self.subTest(edit=edit, new=run_state):
                    self.assertRegex(SCN.launch_problem(units, state, "old"),
                                     "continued by 'new', 'nxt'.*restore its recorded")
                    self.assertEqual("recorded successor 'new'" in (
                        SCN.launch_problem(units, state, "nxt") or ""), run_state == "RUNNING")
        state["units"]["new"]["attempt_launch_intents"]["n1"]["continues"] = "?"
        self.assertIn("continued by 'new'", SCN.launch_problem(units, state, "old"))

    def test_recorded_descendant_rival_table(self):
        import swarm_continues as SCN
        held = {"terminal_decision": {"retains_live_resources": True}}
        # Recorded writers {unit: (state, pinned units, extra)}, never in the plan.
        for chain, rec, blocked in [
                (False, {}, None), (True, {}, None),  # READY_FOR_PR ancestors admit
                (False, {"b": ("DONE", "old"), "c": ("RUNNING", "b")}, "'c'"),
                (False, {"b": ("RUNNING", "old"), "c": ("DONE", "b")}, "'b'"),
                (False, {"b": ("DONE", "old"), "c": ("DONE", "b")}, None),
                (False, {"b": ("DONE", "old"), "c": ("FAILED", "b"),
                         "e": ("RUNNING", "c")}, "'e'"),
                (False, {"b": ("DONE", "old"), "c": ("ABANDONED", "b", held)}, "'c'"),
                (False, {"b": ("DONE", "old", {"launch_recovery_problem": "x"})}, "'b'"),
                (False, {"b": ("DONE", "old", {"attempt_provider_stops": {
                    "b0": {"phase": "retained"}}})}, "'b'"),
                (False, {"b": ("DONE", "old", "c"), "c": ("DONE", "b")}, None),  # cycle
                (False, {"p": ("DONE", "q"), "q": ("RUNNING", "p")}, None),  # unrelated
                (False, {"d": ("ALLOCATED", "old")}, None),  # the writer's own recovery
                (True, {"x": ("RUNNING", "old")}, "'x'"),  # fork above the parent
                (True, {"x": ("DONE", "old"), "y": ("RUNNING", "x")}, "'y'"),
                (True, {"x": ("DONE", "old"), "y": ("DONE", "x")}, None)]:
            with self.subTest(chain=chain, rec=rec):
                units = {"old": self.unit, "u": dict(self.unit, id="u", write_scopes=["z"])}
                state = self.guard()[1]
                parent = "old"
                if chain:  # old -> mid (READY_FOR_PR, launched) -> d
                    parent, units["mid"] = "mid", dict(self.units()["new"], id="mid")
                    state["units"]["mid"] = dict(
                        copy.deepcopy(self.us), attempt_dir=str(self.tmp / "m1"),
                        attempt_produced_heads={"m1": self.head},
                        attempt_launch_facts={"m1": dict(self.us["attempt_launch_facts"]["a1"],
                                                         unit_id="mid", attempt_id="m1")},
                        attempt_launch_intents={"m1": dict(self.intent, unit_id="mid",
                                                           attempt_id="m1", continues=EDGE)})
                pin = {"unit": parent, "attempt": "m1" if chain else "a1"}
                units["d"] = dict(units["old"], id="d", continues=pin)
                for uid, (st, *pins) in rec.items():
                    extra = pins.pop() if isinstance(pins[-1], dict) else {}
                    intents = {f"{uid}{i}": dict(self.intent, unit_id=uid, continues=(
                        pin if p == parent else {"unit": p, "attempt": "?"}))
                        for i, p in enumerate(pins)}
                    state["units"][uid] = dict(state=st, attempt_dir=str(self.tmp / (uid + "0")),
                                               attempt_launch_intents=intents, **extra)
                before = copy.deepcopy(state)
                problem = SCN.launch_problem(units, state, "d")
                self.assertEqual(state, before)
                self.assertIsNone(SCN.launch_problem(units, state, "u"))
                if blocked is None:
                    self.assertIsNone(problem)
                else:
                    self.assertRegex(problem or "", "recorded successor " + blocked + " is")

    def test_frozen_scope_writer_table(self):
        import swarm_continues as SCN
        held = {"terminal_decision": {"retains_live_resources": True}}
        stop = {"attempt_provider_stops": {"l0": {"phase": "retained"}}}
        # R3: old DONE; mid DONE needs old; left (RUNNING, continues old,
        # needs mid) omitted by a ratified edit; right continues mid.
        for left, right, blocked in [
                ({}, {}, "'left'"),
                ({"state": "DONE"}, {}, None),
                ({"state": "FAILED"}, {}, None),
                ({"scopes": ["docs"]}, {}, None),  # disjoint
                ({"scopes": ["src/deep"]}, {}, "'left'"),  # nested
                ({"scopes": None}, {}, None),  # pre-feature: nothing synthesized
                ({"scopes": "src"}, {}, "'left'"),  # unreadable fails closed
                ({"state": "ABANDONED", **held}, {}, "'left'"),
                ({"state": "FAILED", **stop}, {}, "'left'"),
                ({"state": "WEIRD"}, {}, "'left'"),
                ({"state": None}, {}, "'left'"),
                # The attempted writer keeps its own frozen roots.
                ({}, {"plan": ["docs"], "frozen": ["src"]}, "'left'"),
                ({}, {"plan": None, "frozen": ["src"]}, "'left'"),
                ({"state": "DONE"}, {"plan": ["docs"], "frozen": ["src"]}, None),
                ({}, {"plan": ["docs"], "frozen": ["docs"]}, None),
                ({}, {"plan": ["docs"], "frozen": "src"}, "unreadable"),
                ({"state": "DONE"}, {"frozen": ["src"], "state": "ALLOCATED"}, None)]:
            with self.subTest(left=left, right=right):
                state = self.guard(state="DONE")[1]
                del state["units"]["new"]
                units = {"old": self.unit,
                         "mid": dict(self.unit, id="mid", needs=["old"]),
                         "right": dict(self.unit, id="right",
                                       continues={"unit": "mid", "attempt": "m1"}),
                         "plain": dict(self.unit, id="plain", write_scopes=["src/x"]),
                         "far": dict(self.unit, id="far", write_scopes=["z"]),
                         "bare": {k: v for k, v in self.unit.items() if k != "write_scopes"}}
                state["units"]["mid"] = dict(
                    copy.deepcopy(self.us), state="DONE", attempt_dir=str(self.tmp / "m1"),
                    attempt_produced_heads={"m1": self.head},
                    attempt_launch_facts={"m1": dict(self.us["attempt_launch_facts"]["a1"],
                                                     unit_id="mid", attempt_id="m1")},
                    attempt_launch_intents={"m1": dict(self.intent, unit_id="mid",
                                                       attempt_id="m1", write_scopes=["src"])})
                left = dict(left)
                intent = dict(self.intent, unit_id="left", attempt_id="l0", continues=EDGE)
                scopes = left.pop("scopes", ["src"])
                if scopes is not None:
                    intent["write_scopes"] = scopes
                state["units"]["left"] = dict({"state": "RUNNING", **left},
                                              attempt_dir=str(self.tmp / "l0"),
                                              attempt_launch_intents={"l0": intent})
                if "plan" in right:
                    units["right"].pop("write_scopes")
                    if right["plan"] is not None:
                        units["right"]["write_scopes"] = right["plan"]
                if "frozen" in right:
                    state["units"]["right"] = {
                        "state": right.get("state", "FAILED"), "attempt_dir": None,
                        "attempt_launch_intents": {"r0": dict(
                            self.intent, unit_id="right", attempt_id="r0",
                            continues={"unit": "mid", "attempt": "m1"},
                            write_scopes=right["frozen"])}}
                before = copy.deepcopy(state)
                problem = SCN.launch_problem(units, state, "right")
                self.assertEqual(state, before)
                if blocked is None:
                    self.assertIsNone(problem)
                else:
                    self.assertIn(blocked, problem or "")
                if not right and scopes == ["src"]:  # a plain overlapping writer too
                    self.assertEqual(SCN.launch_problem(units, state, "plain") is None,
                                     problem is None)
                for free in ("far", "bare"):  # disjoint and unscoped writers unaffected
                    self.assertEqual(SCN.launch_problem(units, state, free) is None,
                                     free == "bare" or scopes != "src")  # unreadable: all
                # mid (DONE ancestor) and left's own retry are never self-blocked.
                state["units"]["mid"]["state"] = "READY_FOR_PR"
                if blocked is None:
                    self.assertIsNone(SCN.launch_problem(units, state, "right"))

    def test_live_attempt_roots_not_historical_union(self):
        import swarm as S
        import swarm_continues as SCN
        stop = {"attempt_provider_stops": {"x1": {"phase": "retained"}}}
        # X's x1 (src) is torn down and its retry x2 (docs) runs, after a
        # ratified roots edit; only the identified live attempt's roots count.
        for x, src, docs in [
                ({}, None, "'X'"),
                ({"order": ("x2", "x1")}, None, "'X'"),  # never dict order
                ({"cur": "x1"}, "'X'", None),
                ({"cur": None}, "'X'", "'X'"), ({"cur": "x3"}, "'X'", "'X'"),
                ({"launch_recovery_pending": True}, "'X'", "'X'"),
                ({"bind_pending": True}, "'X'", "'X'"),
                ({"legacy": True}, "'X'", None),  # x2 froze no roots: union kept
                (stop, "'X'", "'X'"),
                ({"attempt_provider_stops": []}, "'X'", "'X'"),  # unreadable: all
                ({"state": "FAILED", "cur": None}, None, None)]:
            with self.subTest(x=x):
                x = dict(x)
                cur, order = x.pop("cur", "x2"), x.pop("order", ("x1", "x2"))
                legacy = x.pop("legacy", False)
                state = self.guard(state="DONE")[1]
                del state["units"]["new"]
                roots = {"x1": ["src"], "x2": ["docs"]}
                state["units"]["X"] = dict({"state": "RUNNING", **x}, attempt_dir=(
                    str(self.tmp / cur) if cur else None), attempt_launch_intents={
                    a: dict(self.intent, unit_id="X", attempt_id=a, write_scopes=roots[a])
                    for a in order})
                if legacy:
                    del state["units"]["X"]["attempt_launch_intents"]["x2"]["write_scopes"]
                units = {"old": self.unit,
                         "X": dict(self.unit, id="X", needs=["old"], write_scopes=["docs"]),
                         "Y": dict(self.unit, id="Y", continues={"unit": "old", "attempt": "a1"}),
                         "Ys": dict(self.unit, id="Ys", repo="/other-repo"),
                         "Yd": dict(self.unit, id="Yd", write_scopes=["docs/a"])}
                before = copy.deepcopy(state)
                for y, blocked in (("Y", src), ("Ys", src), ("Yd", docs)):
                    problem = SCN.launch_problem(units, state, y)
                    self.assertEqual(problem is None, blocked is None, (y, problem))
                    self.assertIn(blocked or "", problem or "")
                self.assertEqual(state, before)
        # X's own resume: its live docs roots, not x1's, meet a running src
        # writer; its frozen docs roots still count when the plan says src.
        state["units"]["W"] = {"state": "RUNNING", "attempt_dir": str(self.tmp / "w0"),
                               "attempt_launch_intents": {"w0": dict(
                                   self.intent, unit_id="W", write_scopes=["src"])}}
        state["units"]["X"].update(state="RUNNING", attempt_dir=str(self.tmp / "x2"))
        state["units"]["X"].pop("attempt_provider_stops", None)
        self.assertIsNone(SCN.launch_problem(units, state, "X"))
        state["units"]["W"]["attempt_launch_intents"]["w0"]["write_scopes"] = ["docs"]
        units["X"]["write_scopes"] = ["src"]
        self.assertIn("'W'", SCN.launch_problem(units, state, "X"))
        # Boundary: write_scopes are plan-global, like validate, across repos.
        with self.assertRaisesRegex(S.PlanError, "overlap"):
            S.SV._validate_ids_and_dag([dict(self.unit), dict(self.unit, id="o", repo="/r")])

    def test_roots_are_demanded_and_released_per_attempt(self):
        import swarm_advance as SADV
        import swarm_continues as SCN
        import unit as U
        keep = {"x1": {"phase": "retained"}}
        mk = lambda u, a, r: dict(self.intent, unit_id=u, attempt_id=a, write_scopes=r)
        base = self.guard(state="DONE")[1]
        del base["units"]["new"]
        units = {"old": self.unit, "X": dict(self.unit, id="X", write_scopes=["src"]),
                 "Y": dict(self.unit, id="Y", continues={"unit": "old", "attempt": "a1"}),
                 "Ys": dict(self.unit, id="Ys"), "Yd": dict(self.unit, id="Yd",
                                                            write_scopes=["docs"])}
        # Rival release: X's x2 (docs) is DONE; only x1's retained stop keeps src.
        for x, src, docs in [({"attempt_provider_stops": keep}, "'X'", None),
                             ({"attempt_provider_stops": {"x1": {"phase": "released"}}},
                              None, None),
                             ({}, None, None),
                             ({"attempt_provider_stops": {"x1": "?"}}, "'X'", None),
                             ({"attempt_provider_stops": ["x1"]}, "'X'", "'X'"),
                             ({"state": "RUNNING"}, None, "'X'")]:
            with self.subTest(x=x):
                state = copy.deepcopy(base)
                state["units"]["X"] = dict({"state": "DONE", **x},
                                           attempt_dir=str(self.tmp / "x2"),
                                           attempt_launch_intents={"x1": mk("X", "x1", ["src"]),
                                                                   "x2": mk("X", "x2", ["docs"])})
                for y, blocked in (("Y", src), ("Ys", src), ("Yd", docs)):
                    problem = SCN.launch_problem(units, state, y)
                    self.assertEqual(problem is None, blocked is None, (y, problem))
        # A validated ancestor is exempt for its pinned attempt only.
        for stops, blocked in (({}, False), ({"a0": {"phase": "retained"}}, True)):
            state = copy.deepcopy(base)
            state["units"]["old"]["attempt_launch_intents"]["a0"] = mk("old", "a0", ["src"])
            state["units"]["old"]["attempt_provider_stops"] = stops
            self.assertEqual(SCN.launch_problem(units, state, "Y") is not None, blocked)
        state["units"]["X"] = {"attempt_launch_intents": ["x1"]}
        self.assertIn("unreadable recorded launch intents", SCN.launch_problem(units, state, "X"))
        # Demand, at the real call sites: a bound nudge of identified x2 uses
        # its frozen docs; a new allocation adds the plan's src.
        calls, retry = [], {"state": "PREEMPTED", "attempt_dir": None}  # a retry's x3
        nudge = lambda st, r: SADV._settle_incomplete_attempt(
            "X", units["X"], st["units"]["X"], st, str(self.state_dir), SADV.INCOMPLETE,
            None, 0, lambda *a: calls.append("nudge") or True, r, units=units)
        dispatch = lambda st, r: SADV._dispatch_ready_units(
            {}, {"old": self.unit, "X": units["X"]}, st, str(self.state_dir),
            str(self.tmp / "runs"), True, None, None,
            {}, None, r, lambda u, *a, **k: (calls.append("dispatch") or "engine-x", None))
        for run, x, w, ok in [(nudge, {}, ["src"], True), (nudge, {}, ["docs"], False),
                              (nudge, {}, ["z"], True),
                              (nudge, {"bind_pending": True}, ["src"], False),
                              (dispatch, retry, ["src"], False), (dispatch, retry, ["z"], True)]:
            with self.subTest(run=run is nudge, x=x, w=w):
                state = copy.deepcopy(base)
                state["units"]["X"] = dict(
                    {"state": "RUNNING", "attempt_dir": str(self.tmp / "x2"),
                     "incomplete_since": 0, "attempts": [], "gpu_hours": 0}, **x,
                    attempt_launch_intents={"x1": mk("X", "x1", ["archive"]),
                                            "x2": mk("X", "x2", ["docs"])})
                state["units"]["W"] = {"state": "RUNNING", "attempt_dir": str(self.tmp / "w0"),
                                       "attempt_launch_intents": {"w0": mk("W", "w0", w)}}
                calls.clear()
                with mock.patch.object(SADV.SS, "save_state"), \
                        mock.patch.object(SADV.SE, "_receipt_reason",
                                          return_value=U.REASON_NO_OUTPUTS):
                    run(state, [])
                self.assertEqual(bool(calls), ok, calls)

    def test_plan_only_edge_onto_live_unit_fails_closed_until_removed(self):
        import swarm_continues as SCN
        # Unsupported: a hand-ratified edge onto a RUNNING unit (`continue`
        # refuses it). The live unit is never relaunched while the edge stands;
        # removing the never-attempted declaration restores it.
        state = self.guard()[1]
        state["units"]["new"] = dict(copy.deepcopy(self.us), state="RUNNING",
                                     attempt_dir=str(self.tmp / "n1"),
                                     attempt_launch_intents={"n1": dict(
                                         self.intent, unit_id="new", attempt_id="n1",
                                         continues=EDGE, write_scopes=["src"])})
        units = dict(self.units(), old=self.unit)
        units["c"] = dict(units["new"], id="c", continues={"unit": "new", "attempt": "n1"})
        self.assertRegex(SCN.launch_problem(units, state, "new"),
                         "continued by 'c'.*removes or re-points the never-attempted")
        self.assertIn("'RUNNING', not quiescent", SCN.launch_problem(units, state, "c"))
        del units["c"]
        self.assertIsNone(SCN.launch_problem(units, state, "new"))

    def test_no_launch_path_submits_while_guard_refuses(self):
        import swarm_advance as SADV
        import unit as U
        units = dict(self.units(), old=dict(self.unit))
        for x in ("old", "new"):
            units[x].update(provider_resume={"max": 1}, continuation={"max": 1}, max_attempts=2)
        attempt, d = str(self.tmp / "runs/new/n1"), str(self.state_dir)
        fake = lambda u, *a, **k: (self.calls.append(u["id"]) or "engine-x", None)
        paths = {
            "dispatch": lambda st, r: SADV._dispatch_ready_units(
                {}, units, st, d, str(self.tmp / "runs"), True, None, None, {}, None, r, fake),
            "recover": lambda st, r: SADV._recover_unbound_attempts(
                units, st, d, False, {}, None, r, fake),
            "resume": lambda st, r, x="new": SADV._handle_post_check_deadline_and_resume(
                x, units[x], st["units"][x], st, d, SADV.FAILED, None, "FAILED",
                "RUNNING", False, (), r, units=units),
            "nudge": lambda st, r, x="new": SADV._settle_incomplete_attempt(
                x, units[x], st["units"][x], st, d, SADV.INCOMPLETE, None, 0,
                lambda *a: self.calls.append(x), r, units=units),
            # A retry only clears attempt_dir; the guarded dispatch resubmits.
            "retry": lambda st, r, x="new": (SADV._apply_retry_and_teardown(
                x, units[x], st["units"][x], st, d, st["units"][x]["attempt_dir"],
                "PREEMPTED", "ALLOCATED", None, None, False, ("PREEMPTED",), 1, (),
                None, r), paths["dispatch"](st, r))}
        with self.assertRaises(TypeError):  # every resume caller passes the plan units
            SADV._settle_incomplete_attempt("new", {}, {}, {}, d, 0, None, 0, None, [])
        with mock.patch.object(SADV.SS, "save_state"), \
                mock.patch.object(SADV.SW, "reconcile_orphan", return_value=(None, "gone")), \
                mock.patch.object(SADV.SP, "_git", side_effect=lambda r, *a, _git=SADV.SP._git,
                                  **k: (0, "", "") if "show-ref" in a else _git(r, *a, **k)), \
                mock.patch.object(SADV.SPRS, "maybe_resume",
                                  side_effect=lambda *a: self.calls.append(a[1])), \
                mock.patch.object(SADV.SE, "_receipt_reason", return_value=U.REASON_NO_OUTPUTS), \
                mock.patch.object(SADV.SP, "_dispatch_target_for_advance", return_value=({}, None)), \
                mock.patch.object(SADV.SP, "_dispatch_source_identity", return_value=({}, None)):
            for name, run in paths.items():
                for old, expected in (({}, ["new"]), ({"state": "RUNNING"}, []),
                                      ({"state": None, "attempt_dir": None}, [])):
                    with self.subTest(path=name, old=old):
                        _, state = self.guard(**old)
                        if name != "dispatch":
                            state["units"]["new"].update(
                                state="ALLOCATED", attempt_dir=attempt, incomplete_since=0,
                                attempt_launch_intents={"n1": dict(
                                    self.intent, unit_id="new", attempt_id="n1", continues=EDGE)})
                        self.calls, report = [], []
                        run(state, report)
                        self.assertEqual(self.calls, expected, report)
                # Reverse direction: a continued predecessor is never relaunched,
                # even once a ratified edit replaced a RUNNING successor's edge.
                for edited in (False, True):
                    with self.subTest(path=name, reverse=True, edited=edited):
                        _, state = self.guard(state=None, attempt_dir=None)
                        state["units"]["new"].update(state="READY_FOR_PR", attempt_dir=attempt)
                        if edited:
                            units["new"] = dict(units["new"], needs=["old"])
                            del units["new"]["continues"]
                            state["units"]["new"].update(state="RUNNING", attempt_launch_intents={
                                "n1": dict(self.intent, unit_id="new", attempt_id="n1",
                                           continues=EDGE)})
                        if name != "dispatch":
                            state["units"]["old"].update(
                                state="ALLOCATED", incomplete_since=0, job_id=None,
                                attempt_dir=str(self.attempt))
                        self.calls, report = [], []
                        run(state, report) if name in ("dispatch", "recover") else run(
                            state, report, "old")
                        units["new"] = dict(units["new"], continues=dict(EDGE))
                        units["new"].pop("needs", None)
                        self.assertEqual(self.calls, [])
                        self.assertIn("continued by 'new'", "\n".join(report))


for _name in ("git", "commit", "save", "run_cli", "continuation", "result_unit",
              "snapshot", "assert_refusal", "plan_now", "mapped_draft",
              "dependents", "published"):
    setattr(ScopedContinuationTests, _name, ContinueCommandTests.__dict__[_name])


if __name__ == "__main__":
    unittest.main()
