"""Exercise continuation seed authority and atomic plan publication via the CLI."""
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
    """write_scopes continuations: ratified `continues` edge plus live guard.

    Borrows ContinueCommandTests' fixture helpers (below) without rerunning
    its tests.
    """

    def setUp(self):
        ContinueCommandTests.setUp(self)
        sys.path.insert(0, str(SWARM.parent))
        self.unit["write_scopes"] = ["src"]
        self.intent["launch_host"] = os.uname().nodename
        self.us.update(state="READY_FOR_PR", attempts=[str(self.attempt)],
                       job_id="fixture-agent", gpu_hours=0, attempt_launch_facts={"a1": {
                           "unit_id": "old", "attempt_id": "a1", "repo": str(self.repo),
                           "base_commit": self.base, "base_tree": self.intent["base_tree"],
                           "execution_workspace": str(self.repo),
                           "workspace_identity": {"realpath": str(self.repo)},
                           "branch": "swarm-a1", "clean_at_launch": True,
                           "repository_remote": str(self.origin)}})
        self.save()

    def advance(self, plan):
        import swarm as S
        import swarm_state as SS
        state_dir = str(self.state_dir)
        self.assertTrue(SS.acquire_lease(state_dir)[0])
        self.addCleanup(SS.release_lease, state_dir)
        state, calls = SS.load_state(state_dir), []

        def submit(u, *_args, **_kwargs):
            calls.append(u["id"])
            return "engine-" + u["id"], None
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(S, "_submit", side_effect=submit):
            report, _, _ = S.advance(plan, state, state_dir, str(self.tmp / "runs"),
                                     False, accept_plan_change=True)
        return state, calls, "\n".join(report)

    def test_seeded_and_fresh_write_validate_and_dispatch_before_old_is_done(self):
        import swarm_code_launch as SCL
        for mode in ((), ("--fresh",)):
            with self.subTest(mode=mode):
                self.plan["units"] = [self.unit]
                self.state["units"] = {"old": self.us}
                self.dependents()
                self.mapped_draft()
                # A same-scope dependent left on OLD stays unordered with NEW.
                self.assert_refusal("--repoint-dependents", *mode)
                flags = ("--repoint-dependents", "--tickets", str(self.draft_file), *mode)
                preview = self.result_unit(self.continuation(*flags))
                self.assertEqual(preview["continues"], EDGE)
                self.assertEqual("seed" in preview, not mode)
                self.assertEqual(self.result_unit(self.continuation("--write", *flags)), preview)
                before = self.published()
                self.assertEqual(self.result_unit(self.continuation("--write", *flags)), preview)
                self.assertEqual(self.published(), before)
                result = self.run_cli("validate", str(self.plan_path), "--check-seeds")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                plan = self.plan_now()
                self.assertEqual([u.get("needs") for u in plan["units"][1:3]],
                                 [["new"], ["new", "d1"]])
                state, calls, report = self.advance(plan)
                self.assertEqual(calls, ["new"], report)
                self.assertEqual(state["units"]["old"]["state"], "READY_FOR_PR")
                self.assertEqual(state["units"]["new"]["state"], "SUBMITTED")
                error, anchor = SCL._capture_code_launch(
                    self.tmp / ("n" + str(len(mode))), preview,
                    dispatch_source=dict(self.intent, target_commit=self.base))
                self.assertIsNone(error)
                self.assertEqual(anchor["intent"]["continues"], EDGE)

    def test_live_predecessor_refuses_creation_without_mutation(self):
        for change in ({"state": "RUNNING"}, {"state": "FAILED"},
                       {"attempt_produced_heads": {}}, {"bind_pending": True}):
            for mode in ((), ("--fresh",)):
                with self.subTest(change=change, mode=mode):
                    self.state["units"]["old"] = dict(self.us, **change)
                    self.save()
                    self.assert_refusal("predecessor 'old'", *mode)

    def units(self, **extra):
        base = {"kind": "code", "repo": "/r", "target_branch": "main",
                "write_scopes": ["src"], "outputs": ["e"]}
        units = {"old": dict(base, id="old"),
                 "new": dict(base, id="new", continues=dict(EDGE))}
        for uid, fields in extra.items():
            units[uid] = dict(base, id=uid, **fields)
        return units

    def test_static_ordering_table(self):
        import swarm as S
        last = {"continues": {"unit": "new", "attempt": "b1"}}
        ok = [{}, {"last": last, "d": {"needs": ["last"]}},
              {"x": {"write_scopes": ["other"]}},
              {"y": {"write_scopes": ["src/a"], "needs": ["new"]}}]
        refused = [
            ({"new": {}}, "overlap"),
            ({"x": {}}, "overlap"),
            ({"d": {"needs": ["old"]}}, "--repoint-dependents"),
            ({"sib": {"continues": dict(EDGE)}}, "linear"),
            ({"old": {"continues": {"unit": "new", "attempt": "n1"}}}, "cycle"),
            ({"old": {"needs": ["new"]}}, "cycle"),
            ({"new": {"continues": EDGE, "write_scopes": ["src/a"]}}, "write_scopes"),
            ({"new": {"continues": EDGE, "target_branch": "dev"}}, "target_branch"),
            ({"new": {"continues": EDGE, "repo": "/other"}}, "repo"),
            ({"new": {"continues": {"unit": "old"}}}, "exactly unit and attempt"),
            ({"new": {"continues": {"unit": "old", "attempt": "../a1"}}}, "attempt id"),
            ({"new": {"continues": EDGE, "write_scopes": []}}, "non-empty write_scopes"),
            ({"new": {"continues": EDGE, "kind": "slurm"}}, "kind=code"),
            ({"new": {"continues": {"unit": "gone", "attempt": "a1"}}}, "not in the plan"),
        ]
        for extra in ok:
            with self.subTest(ok=extra):
                units = list(self.units(**extra).values())
                S.SV._validate_unit_fields(units)
                S.SV._validate_ids_and_dag(units)
        for extra, message in refused:
            with self.subTest(refused=extra):
                units = list(self.units(**extra).values())
                with self.assertRaisesRegex(S.PlanError, message):
                    S.SV._validate_unit_fields(units)
                    S.SV._validate_ids_and_dag(units)

    def guard_state(self):
        return {"units": {"old": copy.deepcopy(self.us), "new": {
            "state": None, "attempt_dir": None, "attempts": [], "gpu_hours": 0}}}

    def test_live_guard_table(self):
        import swarm_continues as SCN
        units = self.units()
        units["old"] = self.unit
        cases = [
            (lambda s: None, None),
            (lambda s: s["units"]["old"].update(state="DONE"), None),
            (lambda s: s["units"]["old"].update(state="SUPERSEDED"), None),
            (lambda s: s["units"].pop("old"), "no coordinator state"),
            (lambda s: s["units"]["old"].update(attempt_dir=None, state=None), "pins"),
            (lambda s: s["units"]["old"].update(attempt_dir=str(self.tmp / "a2")), "pins"),
            (lambda s: s["units"]["old"].update(state="RUNNING"), "RUNNING"),
            (lambda s: s["units"]["old"].update(state="FAILED"), "FAILED"),
            (lambda s: s["units"]["old"].update(attempt_launch_intents={}), "launch intent"),
            (lambda s: s["units"]["old"].update(attempt_produced_heads={}), "judged head"),
            (lambda s: s["units"]["old"].update(launch_recovery_problem="x"), "unresolved"),
            (lambda s: s["units"]["old"].update(host_judgment="UNJUDGEABLE_HERE"), "unresolved"),
            (lambda s: s["units"]["old"].update(attempt_provider_stops={
                "a1": {"phase": "retained"}}), "unresolved"),
            (lambda s: s["units"]["old"].update(state="SUPERSEDED", terminal_decision={
                "retains_live_resources": True}), "unresolved"),
            (lambda s: s["units"]["new"].update(
                attempt_dir=str(self.tmp / "n1"), attempt_launch_intents={"n1": {}}),
             "was launched with continuation None"),
        ]
        for mutate, message in cases:
            state = self.guard_state()
            mutate(state)
            with self.subTest(message=message):
                problem = SCN.launch_problem(units, state, "new")
                if message is None:
                    self.assertIsNone(problem)
                else:
                    self.assertIn(message, problem)
        # Multi-hop: a stale ancestor two hops up still refuses the tail.
        units["last"] = dict(units["new"], id="last",
                             continues={"unit": "new", "attempt": "n1"})
        state = self.guard_state()
        state["units"]["new"] = dict(copy.deepcopy(self.us), attempt_dir=str(self.tmp / "n1"),
                                     attempt_launch_intents={"n1": dict(
                                         self.intent, unit_id="new", attempt_id="n1",
                                         continues=EDGE)},
                                     attempt_produced_heads={"n1": self.head})
        self.assertIsNone(SCN.launch_problem(units, state, "last"))
        state["units"]["old"]["state"] = "RUNNING"
        self.assertIn("'old'", SCN.launch_problem(units, state, "last"))
        # Reverse direction: a continued unit is never relaunched.
        self.assertIn("continued by 'new'", SCN.launch_problem(units, state, "old"))
        self.assertIn("continued by 'last'", SCN.launch_problem(units, state, "new"))
        # A ratified edit that drops the edge cannot resume the pinned attempt.
        del units["last"], units["new"]["continues"]
        self.assertIn("plan now declares None", SCN.launch_problem(units, state, "new"))

    def test_no_launch_path_submits_while_guard_refuses(self):
        import swarm_advance as SADV
        import swarm_state as SS
        import unit as U
        units = self.units()
        units["old"], units["new"]["provider_resume"] = self.unit, {"max": 1}
        units["new"]["continuation"] = {"max": 1}
        attempt = str(self.tmp / "runs/new/n1")

        def running(state):
            state["units"]["new"].update(
                state="ALLOCATED", attempt_dir=attempt, attempts=[attempt], job_id=None,
                incomplete_since=0, attempt_launch_intents={"n1": dict(
                    self.intent, unit_id="new", attempt_id="n1", continues=EDGE)})

        def dispatch(state, calls, report):
            SADV._dispatch_ready_units(
                {}, units, state, str(self.state_dir), str(self.tmp / "runs"), True,
                None, None, {}, None, report,
                lambda u, *a, **k: (calls.append(u["id"]) or "engine-x", None))

        def recover(state, calls, report):
            running(state)
            with mock.patch.object(SADV.SW, "reconcile_orphan", return_value=(None, "gone")), \
                    mock.patch.object(SADV.SP, "_git", return_value=(0, "", "")):
                SADV._recover_unbound_attempts(
                    units, state, str(self.state_dir), False, {}, None, report,
                    lambda u, *a, **k: (calls.append(u["id"]) or "engine-x", None))

        def resume(state, calls, report):
            running(state)
            with mock.patch.object(SADV.SPRS, "maybe_resume",
                                   side_effect=lambda *a: calls.append("new") or True):
                SADV._handle_post_check_deadline_and_resume(
                    "new", units["new"], state["units"]["new"], state, str(self.state_dir),
                    SADV.FAILED, None, "FAILED", "RUNNING", False, (), report, units=units)

        def nudge(state, calls, report):
            running(state)
            with mock.patch.object(SADV.SE, "_receipt_reason",
                                   return_value=U.REASON_NO_OUTPUTS):
                SADV._settle_incomplete_attempt(
                    "new", units["new"], state["units"]["new"], state, str(self.state_dir),
                    SADV.INCOMPLETE, None, 0, lambda *a: calls.append("new") or True,
                    report, units=units)

        live = lambda s: s["units"]["old"].update(state="RUNNING")
        reset = lambda s: s["units"]["old"].update(state=None, attempt_dir=None)
        with mock.patch.object(SS, "save_state"), \
                mock.patch.object(SADV.SP, "_dispatch_target_for_advance",
                                  return_value=({}, None)), \
                mock.patch.object(SADV.SP, "_dispatch_source_identity",
                                  return_value=({}, None)):
            for path in (dispatch, recover, resume, nudge):
                for mutate, expected in ((lambda s: None, ["new"]), (live, []), (reset, [])):
                    with self.subTest(path=path.__name__, expected=expected):
                        state, calls, report = self.guard_state(), [], []
                        mutate(state)
                        path(state, calls, report)
                        self.assertEqual(calls, expected, report)
            # A reset predecessor is suppressed in the reverse direction too.
            state, calls, report = self.guard_state(), [], []
            reset(state)
            state["units"]["new"]["state"] = "READY_FOR_PR"
            state["units"]["new"]["attempt_dir"] = attempt
            dispatch(state, calls, report)
            self.assertEqual(calls, [], report)
            self.assertIn("continued by 'new'", "\n".join(report))



for _name in ("git", "commit", "save", "run_cli", "continuation", "result_unit",
              "snapshot", "assert_refusal", "plan_now", "mapped_draft",
              "dependents", "published"):
    setattr(ScopedContinuationTests, _name, ContinueCommandTests.__dict__[_name])


if __name__ == "__main__":
    unittest.main()
