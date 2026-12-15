"""Per-project point-release resolution (docs/plan-model-resolution.md).

Every case runs against a temporary state home, so nothing here reads or
writes the real ~/.local/state.
"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "skills" / "brood-review-gate"
sys.path.insert(0, str(GATE / "scripts"))
sys.path.insert(0, str(ROOT / "skills" / "brood-swarm" / "scripts"))

import model_family as MF  # noqa: E402
import resolve_models as RM  # noqa: E402
import review as R  # noqa: E402
import swarm_routing as SR  # noqa: E402

SOL = {"listing": "openai", "vendor": "", "prefix": "gpt-", "separator": ".",
       "suffix": "-sol", "major": 6}
DEEPSEEK = dict(SOL, listing="openrouter", vendor="deepseek",
                prefix="deepseek-v", suffix="-pro", major=4)
KIMI = dict(SOL, listing="openrouter", vendor="moonshotai",
            prefix="kimi-k", suffix="-code", major=2)
DEEPSEEK_IDS = ["deepseek/" + name for name in (
    "deepseek-v4-pro", "deepseek-v4-pro-0813", "deepseek-v4-pro-0813:batch",
    "deepseek-v4-flash-0731", "deepseek-v4.1-flash-1017",
    "deepseek-v4-flash-vision-exp")]
KIMI_IDS = ["moonshotai/" + name for name in (
    "kimi-k2.7-code", "kimi-k3", "kimi-k3:batch", "kimi-k2.6", "kimi-k2-thinking")]


def fixture_roster():
    """The shipped roster with both Sol seats pinned to gpt-6-sol.

    Reader and resolver tests need a pin with a known newer point release,
    and must not depend on which release main happens to ship.
    """
    roster = []
    for seat in shipped()[0]:
        seat = dict(seat)
        if seat["name"] in ("sol", "sol-tiebreak"):
            seat["enabled"] = True
            seat["model"] = "gpt-6-sol"
            seat["_max_output_tokens_accepted"] = dict(
                seat["_max_output_tokens_accepted"], model="gpt-6-sol")
        if seat["name"] != "astra-tiebreak":
            roster.append(seat)
    return roster


def shipped():
    reviewers = json.loads((GATE / "reviewers.json").read_text(encoding="utf-8"))
    agents = json.loads((ROOT / "skills/brood-swarm/agents.json")
                        .read_text(encoding="utf-8"))
    return reviewers["reviewers"], agents


class StateHome(unittest.TestCase):
    """A private state home and project directory per test."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.state = base / "state"
        self.project = base / "project"
        self.project.mkdir()
        env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.state)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("HANIG_ROUTING_SNAPSHOTS", None)
        self.digests = MF.config_digests(R.CONFIG, R.AGENTS_CONFIG)

    def snapshot(self, **reviewers):
        return {"schema": MF.SCHEMA, "project": str(self.project),
                "project_key": MF.project_key(self.project),
                "config_sha256": self.digests, "resolved_at": "t",
                "reviewers": reviewers, "agent_default": None}


class TestFamilyParser(unittest.TestCase):
    def test_membership_is_exactly_vendor_prefix_version_suffix(self):
        accepted = {"gpt-6-sol": (6, 0), "gpt-6.1-sol": (6, 1),
                    "gpt-6.10-sol": (6, 10), "gpt-7-sol": (7, 0)}
        for model, version in accepted.items():
            with self.subTest(model=model):
                self.assertEqual(MF.version_of(model, SOL), version)
        for model in ("gpt-6-sol-pro", "gpt-6-sol:batch", "gpt-6.1-sol-2026-09-30",
                      "openai/gpt-6-sol", "gpt-6.1.2-sol", "gpt--sol", "gpt-x-sol",
                      "gpt-6-solar", "sol", "", None, "gpt-6-luna",
                      "/gpt-6.1-sol", "gpt-6.1-sol/", "x//gpt-6.1-sol",
                      "gpt-" + "9" * 5000 + "-sol"):
            with self.subTest(model=model):
                self.assertIsNone(MF.version_of(model, SOL))

    def test_vendor_paths_and_hyphen_separator(self):
        kimi = dict(SOL, listing="openrouter", vendor="moonshotai",
                    prefix="kimi-k", suffix="-code", major=2)
        self.assertEqual(MF.version_of("moonshotai/kimi-k2.7-code", kimi), (2, 7))
        self.assertIsNone(MF.version_of("kimi-k2.7-code", kimi))
        self.assertIsNone(MF.version_of("othercorp/kimi-k2.7-code", kimi))
        self.assertIsNone(MF.version_of("x/moonshotai/kimi-k2.7-code", kimi))
        opus = dict(SOL, prefix="claude-opus-", separator="-", suffix="", major=5)
        self.assertEqual(MF.version_of("claude-opus-5-5", opus), (5, 5))
        self.assertIsNone(MF.version_of("claude-opus-5.5", opus))
        self.assertEqual(MF.split_id("gpt-6-sol"), ("", "gpt-6-sol"))

    def test_versions_compare_as_integers(self):
        chosen, _newer = MF.select(["gpt-6.2-sol", "gpt-6.10-sol", "gpt-6.9-sol"],
                                   SOL, "gpt-6.1-sol")
        self.assertEqual(chosen, "gpt-6.10-sol")

    def test_invalid_family_declarations_are_refused(self):
        for bad in (None, dict(SOL, listing="unknown-provider"), dict(SOL, listing="paseo:"),
                    dict(SOL, prefix=""), dict(SOL, separator="_"),
                    dict(SOL, major="6"), dict(SOL, major=True), dict(SOL, major=-1)):
            with self.subTest(family=bad):
                with self.assertRaises(MF.FamilyError):
                    MF.check_family(bad)

    def test_snapshot_and_other_unknown_family_fields_are_refused(self):
        seat = next(r for r in shipped()[0] if r["name"] == "deepseek-v4-pro")
        agents = shipped()[1]
        for key in ("snapshot", "unknown"):
            for value in ("0813", "813", "08130", "ab12", None):
                family = dict(DEEPSEEK, **{key: value})
                with self.subTest(key=key, value=value):
                    with self.assertRaisesRegex(MF.FamilyError, "unknown family field"):
                        MF.check_family(family)
                    with self.assertRaises(MF.FamilyError):
                        RM.validate_config([dict(seat, family=family)], None)
                    default = dict(agents["default"],
                                   family=dict(family, listing="paseo:codex"))
                    with self.assertRaises(MF.FamilyError):
                        RM.validate_config([], dict(agents, default=default))

    def test_named_family_is_an_exact_pin_through_resolver_and_reader(self):
        seat = next(r for r in shipped()[0] if r["name"] == "gemini-argon")
        family = MF.check_family(seat["family"])
        self.assertEqual((family["vendor"], family["prefix"],
                          family["named_version"], family["major"]),
                         ("google", "gemini-4-", "argon", 0))
        self.assertEqual(MF.version_of(seat["model"], family), (0, 0))
        RM.validate_config(*shipped())
        candidates = ["google/gemini-3-argon", "google/gemini-4.1-argon",
                      "google/gemini-5-argon", "google/gemini-4-argon-2",
                      "google/gemini-4-argon:free", "google/gemini-4-argon-preview",
                      "google/gemini-4-other", "other/gemini-4-argon",
                      "gemini-4-argon", "Google/gemini-4-argon",
                      "google/Gemini-4-argon", "google/gemini-4-Argon",
                      "google/gemini-4-argon "]
        self.assertEqual(MF.select(candidates + [seat["model"]], family,
                                   seat["model"]), (None, []))
        for model in candidates:
            with self.subTest(model=model):
                self.assertIsNone(MF.version_of(model, family))
                entry = {"model": model, "record": dict(
                    seat["_max_output_tokens_accepted"], model=model)}
                self.assertIsNone(MF.reviewer_override(seat, entry))
        for bad in (None, "", "0", "Argon", " argon", "argon ", "a/b", True):
            with self.subTest(named_version=bad), self.assertRaises(MF.FamilyError):
                MF.check_family(dict(family, named_version=bad))
        with self.assertRaises(MF.FamilyError):
            MF.check_family(dict(family, major=1))

    def test_every_shipped_pin_is_in_its_family_at_its_major(self):
        reviewers, agents = shipped()
        declared = [(r["name"], r["model"], r["family"])
                    for r in reviewers if r.get("family")]
        default = agents["default"]
        declared.append(("agent-default", default["provider"].split("/", 1)[1],
                         default["family"]))
        for orch, seat in sorted((agents.get("default_by_orchestrator") or {}).items()):
            declared.append(("agent-default:" + orch,
                             seat["provider"].split("/", 1)[1],
                             seat["family"]))
        self.assertGreaterEqual(len(declared), 10)
        for name, model, family in declared:
            with self.subTest(seat=name):
                MF.check_family(family)
                version = MF.version_of(model, family)
                self.assertIsNotNone(version, model)
                self.assertEqual(version[0], family["major"])

    def test_terra_family_admits_only_same_variant_point_releases(self):
        seat = next(r for r in shipped()[0] if r["name"] == "terra")
        family = MF.check_family(seat["family"])
        self.assertEqual(family, dict(SOL, listing="paseo:codex", suffix="-terra"))
        self.assertEqual(seat["model"], "gpt-6.1-terra")
        self.assertEqual(MF.version_of(seat["model"], family), (6, 1))
        invalid = ["gpt-6.2-sol", "gpt-6.2-luna", "gpt-6.2-terra-preview",
                   "gpt-6.2-terra:batch", "openai/gpt-6.2-terra"]
        for model in invalid:
            with self.subTest(model=model):
                self.assertIsNone(MF.version_of(model, family))
        self.assertEqual(MF.select(invalid + [seat["model"], "gpt-6.2-terra",
                                             "gpt-7-terra"], family, seat["model"]),
                         ("gpt-6.2-terra", ["gpt-7-terra"]))
        registry = json.loads((ROOT / "models.json").read_text(encoding="utf-8"))
        self.assertIn("codex/" + seat["model"], {r["id"] for r in registry["models"]})

    def test_native_sonnet_catalog_uses_exact_ids_and_preserves_the_seat(self):
        seat = next(r for r in shipped()[0] if r["name"] == "sonnet-5.5")
        self.assertEqual((seat["provider"], seat["model"]),
                         ("claude", "claude-sonnet-5-5"))
        self.assertIn("committee", seat["profiles"])
        self.assertEqual(seat["max_output_tokens"], 128000)
        self.assertEqual(seat["effort"], "high")
        family = MF.check_family(seat["family"])
        self.assertEqual(family, {"listing": "paseo:claude", "vendor": "",
                                 "prefix": "claude-sonnet-", "separator": "-",
                                 "suffix": "", "major": 5})
        accepted = seat["_max_output_tokens_accepted"]
        for field in ("provider", "model", "max_output_tokens", "effort"):
            self.assertEqual(accepted[field], seat[field])
        self.assertTrue(any(r["provider"] == "anthropic"
                            for r in seat["_max_output_tokens_history"]))
        self.assertTrue(any(r["provider"] == "openrouter"
                            for r in seat["_max_output_tokens_history"]))
        catalog = [seat["model"], "claude-sonnet-5-6", "claude-sonnet-5-10",
                   "claude-sonnet-6-0"]
        invalid = ["anthropic/claude-sonnet-5-11", "claude-sonnet-5.11",
                   "claude-sonnet-5-11-20261012", "claude-sonnet-5-11-preview",
                   "claude-sonnet-5-11:batch", "claude-opus-5-11"]
        for model in invalid:
            with self.subTest(model=model):
                self.assertIsNone(MF.version_of(model, family))
        self.assertEqual(MF.select(catalog + invalid, family, seat["model"]),
                         ("claude-sonnet-5-10", ["claude-sonnet-6-0"]))


class TestCandidates(unittest.TestCase):
    def test_catalog_candidates_never_join_the_family_or_selection(self):
        for ids, family, pin, expected in (
                (DEEPSEEK_IDS, DEEPSEEK, DEEPSEEK_IDS[0], ([DEEPSEEK_IDS[1]], [])),
                (KIMI_IDS, KIMI, KIMI_IDS[0], ([], [KIMI_IDS[1]])),
                (KIMI_IDS, dict(KIMI, suffix="", major=3), KIMI_IDS[1], ([], []))):
            with self.subTest(pin=pin):
                self.assertEqual(MF.candidates(ids * 2, family, pin), expected)
                self.assertEqual(MF.select(ids, family, pin), (None, []))
                for model in expected[0] + expected[1]:
                    self.assertIsNone(MF.version_of(model, family))
                self.assertEqual(MF.candidates([], family, pin), ([], []))

    def test_candidates_are_exact_sorted_catalog_ids_not_dates(self):
        pin = DEEPSEEK_IDS[0]
        ids = [pin + tail for tail in (
            "-1017", "-0813", "-0813", "-0813:batch", "-0813-vision-exp",
            "-08130", "-813", "-20260813", "-ab12", "-0813\n", "-０８１３")]
        self.assertEqual(MF.candidates(ids, DEEPSEEK, pin),
                         ([pin + "-0813", pin + "-1017"], []))
        ids = ["moonshotai/kimi-k4-thinking", "moonshotai/kimi-k3",
               "moonshotai/kimi-k3", "moonshotai/kimi-k3.1", "moonshotai/kimi-k3-code",
               "other/kimi-k9", "moonshotai/other-k9", "/moonshotai/kimi-k9",
               "moonshotai/kimi-k" + "9" * 5000, None]
        self.assertEqual(MF.candidates(ids, KIMI, KIMI_IDS[0]),
                         ([], sorted(set(ids[:4]))))
        hyphen = dict(KIMI, separator="-")
        self.assertEqual(MF.candidates(["moonshotai/kimi-k3-1-code",
                                        "moonshotai/kimi-k3-1-thinking"],
                                       hyphen, "moonshotai/kimi-k2-7-code"),
                         ([], ["moonshotai/kimi-k3-1-thinking"]))

    def test_hyphen_family_accepts_dot_prefixed_variant(self):
        model = "moonshotai/kimi-k3.foo"
        self.assertEqual(MF.candidates([model], dict(KIMI, separator="-"),
                                       "moonshotai/kimi-k2-7-code"), ([], [model]))

    def test_dot_separator_is_version_not_variant(self):
        family = dict(KIMI, suffix="")
        model = "moonshotai/kimi-k3.5"
        self.assertEqual(MF.version_of(model, family), (3, 5))
        # A second separator must not become a suffix through backtracking.
        self.assertEqual(MF.candidates([model, model + ".1"], family,
                                       "moonshotai/kimi-k2.7"), ([], []))

    def test_hyphen_numeric_minor_is_never_a_candidate(self):
        family = dict(KIMI, separator="-", suffix="", major=3)
        pin = "moonshotai/kimi-k3"
        listed = ["moonshotai/kimi-k3-1017"]
        self.assertEqual(MF.version_of(listed[0], family), (3, 1017))
        self.assertEqual(MF.select(listed, family, pin), (listed[0], []))
        self.assertEqual(MF.candidates(listed, family, pin), ([], []))

    def test_named_versions_have_no_candidates(self):
        seat = next(r for r in shipped()[0] if r["name"] == "gemini-argon")
        self.assertEqual(MF.candidates([seat["model"] + "-0813",
                                        "google/gemini-4-5"],
                                       seat["family"], seat["model"]), ([], []))


class TestSelection(unittest.TestCase):
    def test_greatest_same_major_point_release_above_the_pin(self):
        listed = ["gpt-6-sol", "gpt-6.1-sol", "gpt-6.2-sol", "gpt-6.2-sol-pro",
                  "gpt-6.3-sol:batch", "gpt-7-sol", "gpt-7.1-sol", "gpt-5.9-sol"]
        chosen, newer = MF.select(listed, SOL, "gpt-6-sol")
        self.assertEqual(chosen, "gpt-6.2-sol")
        self.assertEqual(newer, ["gpt-7-sol", "gpt-7.1-sol"])

    def test_nothing_at_or_below_the_pin_is_chosen(self):
        self.assertEqual(MF.select(["gpt-6-sol", "gpt-6.1-sol"], SOL, "gpt-6.1-sol"),
                         (None, []))
        self.assertEqual(MF.select([], SOL, "gpt-6-sol"), (None, []))

    def test_a_pin_outside_its_family_is_a_configuration_error(self):
        with self.assertRaises(MF.FamilyError):
            MF.select(["gpt-6.1-sol"], SOL, "gpt-6-luna")


class TestProbes(unittest.TestCase):
    SEAT = {"name": "sol", "provider": "openai", "model": "gpt-6-sol",
            "effort": "xhigh", "max_output_tokens": 128000, "family": SOL}
    VERDICT = json.dumps({"verdict": "upheld", "findings": [], "claims": [
        {"claim_index": 1, "status": "supported", "reason": "prose only"}]})
    GOOD = {"text": VERDICT, "in_tokens": 11, "out_tokens": 5, "reasoning_tokens": 0,
            "served_model": "gpt-6.1-sol", "status": "completed", "response_id": "r"}

    def probe(self, response, error=None):
        call = mock.Mock(return_value=(response, error))
        with mock.patch.dict(R.PROVIDERS, {"openai": call}):
            result = RM.probe_reviewer(self.SEAT, "gpt-6.1-sol", 1)
        return result, call

    def test_a_passing_probe_is_a_typed_budget_record_for_the_exact_id(self):
        (record, why), call = self.probe(dict(self.GOOD))
        self.assertIsNone(why)
        requested = call.call_args.args[0]
        self.assertEqual((requested["model"], requested["effort"],
                          requested["max_output_tokens"]),
                         ("gpt-6.1-sol", "xhigh", 128000))
        for key, value in {"model": "gpt-6.1-sol", "provider": "openai",
                           "max_output_tokens": 128000, "effort": "xhigh",
                           "outcome": "completed", "output_tokens": 5}.items():
            self.assertEqual(record[key], value, key)

    def test_every_failure_mode_keeps_the_pin(self):
        cases = {"error": (None, "HTTP 500"),
                 "incomplete": (dict(self.GOOD, status="incomplete"), None),
                 "empty": (dict(self.GOOD, text="  "), None),
                 "not a verdict": (dict(self.GOOD, text="OK"), None),
                 "no tokens": (dict(self.GOOD, out_tokens=0), None),
                 "bool tokens": (dict(self.GOOD, out_tokens=True), None),
                 "other model": (dict(self.GOOD, served_model="gpt-6-sol"), None),
                 "snapshot": (dict(self.GOOD, served_model="gpt-6.1-sol-2026-09-30"),
                              None),
                 "no model": (dict(self.GOOD, served_model=None), None)}
        for label, (response, error) in cases.items():
            with self.subTest(case=label):
                (record, why), _call = self.probe(response, error)
                self.assertIsNone(record)
                self.assertTrue(why)

    def paseo(self, inspected, archive_fails=False):
        calls = []

        def fake(argv, timeout, cwd=None):
            calls.append(argv[0])
            if argv[0] == "run":
                return {"agentId": "a1", "status": "completed"}
            if argv[0] == "inspect":
                return inspected
            if argv[0] == "ls":
                return []
            if archive_fails:
                raise RuntimeError("paseo archive exited 1: daemon gone")
            return {"status": "archived"}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp}), \
                mock.patch.object(RM, "_paseo", side_effect=fake):
            result = RM.probe_agent("codex", "gpt-6.1-astra", "high", 5)
        return result, calls

    def test_paseo_canary_must_inspect_as_exactly_what_was_requested(self):
        good = {"Provider": "codex", "Model": "gpt-6.1-astra", "Thinking": "high"}
        (probe, why), calls = self.paseo(good)
        self.assertIsNone(why)
        self.assertEqual(probe["Model"], "gpt-6.1-astra")
        self.assertEqual(calls, ["run", "inspect", "ls", "archive"])
        for key, value in (("Model", "gpt-6-astra"), ("Thinking", "auto"),
                           ("Provider", "claude")):
            with self.subTest(mismatch=key):
                (probe, why), calls = self.paseo(dict(good, **{key: value}))
                self.assertIsNone(probe)
                self.assertIn("inspected", why)
                self.assertEqual(calls, ["run", "inspect", "ls", "archive"])

    def test_an_archive_failure_survives_an_inspect_failure(self):
        def fake(argv, timeout, cwd=None):
            if argv[0] == "run":
                return {"agentId": "a1"}
            raise RuntimeError("paseo %s exited 1" % argv[0])
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp}), \
                mock.patch.object(RM, "_paseo", side_effect=fake), \
                redirect_stderr(io.StringIO()):
            probe, why = RM.probe_agent("codex", "gpt-6.1-astra", "high", 5)
        self.assertIsNone(probe)
        self.assertIn("inspect exited", why)
        self.assertIn("left unarchived", why)

    def test_an_archive_reply_counts_only_when_it_says_archived(self):
        with mock.patch.object(RM, "_paseo", return_value={"status": "failed"}), \
                redirect_stderr(io.StringIO()) as err:
            self.assertIn("'failed'", RM._archive("a1"))
        self.assertIn("not archived", err.getvalue())
        with mock.patch.object(RM, "_paseo", return_value={"status": "archived"}):
            self.assertIsNone(RM._archive("a1"))

    def test_a_title_match_with_an_unusable_id_is_reported(self):
        def fake(argv, timeout, cwd=None):
            if argv[0] == "ls":
                return [{"id": 7, "name": "resolve-canary-x"}]
            return {"status": "archived"}
        with mock.patch.object(RM, "_paseo", side_effect=fake), \
                redirect_stderr(io.StringIO()) as err:
            reason = RM._archive_orphans(None, "resolve-canary-x", ".")
        self.assertIn("unusable id", reason)
        self.assertIn("unusable id", err.getvalue())

    def test_a_failed_lookup_is_printed(self):
        def fake(argv, timeout, cwd=None):
            if argv[0] == "ls":
                raise RuntimeError("daemon gone")
            return {"status": "archived"}
        with mock.patch.object(RM, "_paseo", side_effect=fake), \
                redirect_stderr(io.StringIO()) as err:
            reason = RM._archive_orphans("a1", "resolve-canary-x", ".")
        self.assertIn("could not look up", reason)
        self.assertIn("could not look up", err.getvalue())

    def test_a_failed_archive_is_reported_not_swallowed(self):
        good = {"Provider": "codex", "Model": "gpt-6.1-astra", "Thinking": "high"}
        with redirect_stderr(io.StringIO()) as err:
            (probe, why), calls = self.paseo(good, archive_fails=True)
        self.assertIn("not archived", err.getvalue())
        self.assertIn("daemon gone", probe["archive_error"])
        with redirect_stderr(io.StringIO()):
            (probe, why), _calls = self.paseo(dict(good, Model="x"), archive_fails=True)
        self.assertIn("left unarchived", why)

    def test_a_malformed_paseo_reply_fails_the_probe_and_never_raises(self):
        replies = {"run is a list": {"run": [], "inspect": {}},
                   "run has no id": {"run": {"agentId": 7}, "inspect": {}},
                   "inspect is a list": {"run": {"agentId": "a1"}, "inspect": []},
                   "inspect is a string": {"run": {"agentId": "a1"}, "inspect": "x"}}
        for label, reply in replies.items():
            def fake(argv, timeout, cwd=None, reply=reply):
                return reply.get(argv[0], {"status": "archived"})
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp}), \
                    mock.patch.object(RM, "_paseo", side_effect=fake):
                probe, why = RM.probe_agent("codex", "gpt-6.1-astra", "high", 5)
            self.assertIsNone(probe)
            self.assertTrue(why)

    def test_a_run_that_fails_after_creating_an_agent_still_archives_it(self):
        archived = []

        def fake(argv, timeout, cwd=None):
            if argv[0] == "run":
                raise RM.PaseoError("paseo run exited 1: wait timeout",
                                    {"agentId": "orphan"})
            if argv[0] == "ls":
                return []
            archived.append(argv[1])
            return {"status": "archived"}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp}), \
                mock.patch.object(RM, "_paseo", side_effect=fake):
            probe, why = RM.probe_agent("codex", "gpt-6.1-astra", "high", 5)
        self.assertIsNone(probe)
        self.assertEqual(archived, ["orphan"])
        self.assertIn("wait timeout", why)

    def test_a_run_reporting_no_id_is_still_archived_by_title(self):
        seen = {"archived": []}

        def fake(argv, timeout, cwd=None):
            if argv[0] == "run":
                seen["title"] = argv[argv.index("--title") + 1]
                return {"agentId": 7}
            if argv[0] == "ls":
                return [{"id": "made", "name": seen["title"]}]
            seen["archived"].append(argv[1])
            return {"status": "archived"}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp}), \
                mock.patch.object(RM, "_paseo", side_effect=fake):
            probe, why = RM.probe_agent("codex", "gpt-6.1-astra", "high", 5)
        self.assertIsNone(probe)
        self.assertIn("no agentId", why)
        self.assertEqual(seen["archived"], ["made"])

    def test_a_killed_run_is_archived_by_its_unique_title(self):
        seen = {}

        def fake(argv, timeout, cwd=None):
            if argv[0] == "run":
                seen["title"] = argv[argv.index("--title") + 1]
                raise subprocess.TimeoutExpired(["paseo", "run"], timeout)
            if argv[0] == "ls":
                return [{"id": "other", "name": "resolve-canary-elsewhere"},
                        {"id": "mine", "name": seen["title"]}]
            seen.setdefault("archived", []).append(argv[1])
            return {"status": "archived"}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp}), \
                mock.patch.object(RM, "_paseo", side_effect=fake):
            probe, why = RM.probe_agent("codex", "gpt-6.1-astra", "high", 5)
        self.assertIsNone(probe)
        self.assertTrue(seen["title"].startswith("resolve-canary-"))
        self.assertEqual(seen["archived"], ["mine"])

    def test_a_timed_out_paseo_run_keeps_the_id_it_printed(self):
        timeout = subprocess.TimeoutExpired(["paseo", "run"], 5,
                                            output=b'banner\n{"agentId": "t1"}')
        with mock.patch.object(RM.subprocess, "run", side_effect=timeout):
            with self.assertRaises(RM.PaseoError) as raised:
                RM._paseo(["run"], 5)
        self.assertEqual(raised.exception.payload, {"agentId": "t1"})
        self.assertIn("timed out", str(raised.exception))

    def test_a_nonzero_paseo_exit_keeps_the_json_it_printed(self):
        done = subprocess.CompletedProcess([], 1, stdout='banner\n{"agentId": "a9"}',
                                           stderr="boom")
        with mock.patch.object(RM.subprocess, "run", return_value=done):
            with self.assertRaises(RM.PaseoError) as raised:
                RM._paseo(["run"], 5)
        self.assertEqual(raised.exception.payload, {"agentId": "a9"})

    def test_a_malformed_listing_raises_the_handled_error(self):
        for listing, reply in (("openrouter", {"data": [{"name": "x"}]}),
                               ("paseo:codex", [{"id": "gpt-6-astra"}, {"model": "y"}]),
                               ("paseo:codex", {"id": "gpt-6-astra"}),
                               ("paseo:codex", "gpt-6-astra"),
                               ("openrouter", []), ("openrouter", {"data": {"id": 1}})):
            with self.subTest(listing=listing, reply=reply):
                with mock.patch.object(RM, "_paseo", return_value=reply), \
                        mock.patch.object(RM, "_get_json", return_value=reply):
                    with self.assertRaises(RuntimeError):
                        RM.list_ids(listing, 5)

    def test_paseo_output_is_parsed_after_its_banner(self):
        done = subprocess.CompletedProcess(
            [], 0, stdout='Created workspace w - x\nTip\n{"agentId": "a1"}\n', stderr="")
        with mock.patch.object(RM.subprocess, "run", return_value=done):
            self.assertEqual(RM._paseo(["run"], 5), {"agentId": "a1"})


class TestSnapshotStorage(StateHome):
    def test_snapshot_lives_under_the_state_home_and_is_written_atomically(self):
        path = MF.write_snapshot(self.project, self.snapshot())
        self.assertEqual(path.parent, self.state / "brood-review-gate" / "routing")
        self.assertEqual(json.loads(path.read_text())["project_key"],
                         MF.project_key(self.project))
        self.assertEqual([p.name for p in path.parent.iterdir()], [path.name])

    def test_a_state_home_inside_the_project_is_refused(self):
        with mock.patch.dict(os.environ,
                             {"XDG_STATE_HOME": str(self.project / "state")}):
            with self.assertRaises(OSError):
                MF.write_snapshot(self.project, self.snapshot())
            self.assertFalse((self.project / "state").exists())

    def test_a_work_tree_configured_by_git_environment_is_respected(self):
        meta = Path(self.tmp.name) / "meta"
        work = Path(self.tmp.name) / "work"
        (work / "app").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(meta)], check=True)
        env = {"GIT_DIR": str(meta / ".git"), "GIT_WORK_TREE": str(work),
               "XDG_STATE_HOME": str(work / "state")}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(MF.git_toplevel(work / "app"),
                             Path(os.path.realpath(work)))
            with self.assertRaises(OSError):
                MF.check_state_location(work / "app")

    def test_a_work_tree_path_ending_in_whitespace_is_kept_exactly(self):
        repo = Path(self.tmp.name) / "repo "
        (repo / "app").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        self.assertEqual(MF.git_toplevel(repo / "app"),
                         Path(os.path.realpath(repo)))
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(repo / "state")}):
            with self.assertRaises(OSError):
                MF.check_state_location(repo / "app")

    def test_git_paths_are_decoded_exactly_as_the_os_does(self):
        for raw in (b"/tmp/repo\rname\n", b"/tmp/repo\xffname\n", b"/tmp/r \n"):
            done = subprocess.CompletedProcess([], 0, stdout=raw, stderr=b"")
            with self.subTest(raw=raw), \
                    mock.patch.object(MF.subprocess, "run", return_value=done), \
                    mock.patch.object(MF.os.path, "realpath", side_effect=lambda p: p):
                self.assertEqual(str(MF.git_toplevel("/x")), os.fsdecode(raw[:-1]))

    def test_the_routing_directory_is_owner_only(self):
        target = MF.ensure_snapshot_dir()
        self.assertEqual(os.stat(target).st_mode & 0o777, 0o700)

    def test_projects_in_one_repository_do_not_share_and_subdirs_find_theirs(self):
        (self.project / ".git").mkdir()
        a, b = self.project / "a", self.project / "b"
        (a / "deep").mkdir(parents=True)
        b.mkdir()
        self.assertNotEqual(MF.snapshot_path(a), MF.snapshot_path(b))
        MF.write_snapshot(a, dict(self.snapshot(), project=str(a),
                                  project_key=MF.project_key(a)))
        path, _data, project = MF.find_snapshot(a / "deep")
        self.assertEqual((path, Path(os.path.realpath(project))),
                         (MF.snapshot_path(a), Path(os.path.realpath(a))))
        self.assertEqual(MF.find_snapshot(b)[0], None)


class TestReaders(StateHome):
    ENTRY = {"model": "gpt-6.1-sol",
             "record": {"model": "gpt-6.1-sol", "provider": "openai",
                        "max_output_tokens": 128000, "effort": "high",
                        "outcome": "completed", "output_tokens": 5}}

    def roster(self):
        return fixture_roster()

    def apply(self, snapshot, roster=None):
        MF.write_snapshot(self.project, snapshot)
        return MF.apply_to_reviewers(roster or self.roster(), self.digests,
                                     start=self.project)

    def test_a_matching_snapshot_moves_only_its_valid_seats(self):
        out, notes = self.apply(self.snapshot(**{"sol": self.ENTRY}))
        seats = {r["name"]: r for r in out}
        self.assertEqual(seats["sol"]["model"], "gpt-6.1-sol")
        self.assertEqual(seats["sol"]["_resolved_from"], "gpt-6-sol")
        self.assertEqual(seats["sol"]["_max_output_tokens_accepted"]["model"],
                         "gpt-6.1-sol")
        self.assertEqual(seats["sol-tiebreak"]["model"], "gpt-6-sol")
        self.assertEqual(notes, [])

    def test_any_config_byte_change_falls_back_to_the_pins(self):
        MF.write_snapshot(self.project, self.snapshot(**{"sol": self.ENTRY}))
        changed = dict(self.digests, **{"reviewers.json": "0" * 64})
        out, notes = MF.apply_to_reviewers(self.roster(), changed, start=self.project)
        self.assertEqual({r["name"]: r["model"] for r in out}["sol"], "gpt-6-sol")
        self.assertIn("does not match", notes[0])

    def test_entries_failing_the_live_checks_keep_the_pin(self):
        bad = {"older": dict(self.ENTRY, model="gpt-5.9-sol"),
               "same as pin": dict(self.ENTRY, model="gpt-6-sol"),
               "new major": dict(self.ENTRY, model="gpt-7-sol"),
               "other family": dict(self.ENTRY, model="gpt-6.1-luna"),
               "record names another": dict(self.ENTRY, record=dict(
                   self.ENTRY["record"], model="gpt-6-sol")),
               # A snapshot probed at the pre-2026-12-14 xhigh effort.
               "record effort": dict(self.ENTRY, record=dict(
                   self.ENTRY["record"], effort="xhigh")),
               "record cap": dict(self.ENTRY, record=dict(
                   self.ENTRY["record"], max_output_tokens=64000)),
               "record provider": dict(self.ENTRY, record=dict(
                   self.ENTRY["record"], provider="openrouter")),
               "no tokens": dict(self.ENTRY, record=dict(
                   self.ENTRY["record"], output_tokens=0)),
               "no record": {"model": "gpt-6.1-sol"}}
        for label, entry in bad.items():
            if label in ("older", "new major") or entry["model"] != self.ENTRY["model"]:
                entry = dict(entry, record=dict(entry.get("record") or {},
                                                model=entry["model"]))
            with self.subTest(case=label):
                out, notes = self.apply(self.snapshot(**{"sol": entry}))
                self.assertEqual({r["name"]: r["model"] for r in out}["sol"],
                                 "gpt-6-sol")
                self.assertTrue(any("sol" in note for note in notes))

    def test_the_gate_never_breaks_on_resolution_and_falls_back_to_pins(self):
        broken = Path(self.tmp.name) / "agents-dir"
        broken.mkdir()
        loads = mock.Mock(side_effect=[self.roster(), OSError("reviewers.json gone")])
        with mock.patch.object(R, "AGENTS_CONFIG", broken), \
                mock.patch.object(R, "load_reviewers", loads), \
                redirect_stderr(io.StringIO()) as err:
            effective = R.load_effective_reviewers(start=self.project)
        self.assertEqual([r["model"] for r in effective],
                         [r["model"] for r in self.roster()])
        self.assertEqual(loads.call_count, 1)
        self.assertIn("using pins", err.getvalue())
        with mock.patch.dict(os.environ, {"HANIG_ROUTING_SNAPSHOTS": "off"}), \
                mock.patch.object(R, "AGENTS_CONFIG", broken), \
                mock.patch.object(R, "load_reviewers", return_value=self.roster()), \
                redirect_stderr(io.StringIO()) as err:
            R.load_effective_reviewers(start=self.project)
        self.assertEqual(err.getvalue(), "")

    def test_an_unreadable_snapshot_means_pins_never_an_ancestor(self):
        (self.project / ".git").mkdir()
        child = self.project / "app"
        child.mkdir()
        MF.write_snapshot(self.project, self.snapshot(**{"sol": self.ENTRY}))
        path = MF.snapshot_path(child)
        path.write_text("{not json")
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(MF.find_snapshot(child), (None, None, None))
        self.assertIn("using the pins", err.getvalue())
        path.write_text("[]")
        with redirect_stderr(io.StringIO()):
            self.assertEqual(MF.find_snapshot(child), (None, None, None))
        path.unlink()
        self.assertEqual(MF.find_snapshot(child)[0], MF.snapshot_path(self.project))

    def test_a_gate_without_the_module_uses_the_pins_quietly(self):
        real_import = __import__

        def no_family(name, *args, **kwargs):
            if name == "model_family":
                raise ModuleNotFoundError("No module named 'model_family'",
                                          name="model_family")
            return real_import(name, *args, **kwargs)
        with mock.patch("builtins.__import__", side_effect=no_family), \
                mock.patch.object(R, "load_reviewers", return_value=self.roster()), \
                redirect_stderr(io.StringIO()) as err:
            effective = R.load_effective_reviewers(start=self.project)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual([r["model"] for r in effective],
                         [r["model"] for r in self.roster()])

    def test_a_broken_installed_module_is_reported(self):
        real_import = __import__

        def broken(name, *args, **kwargs):
            if name == "model_family":
                raise ModuleNotFoundError("No module named 'helper'", name="helper")
            return real_import(name, *args, **kwargs)
        with mock.patch("builtins.__import__", side_effect=broken), \
                mock.patch.object(R, "load_reviewers", return_value=self.roster()), \
                redirect_stderr(io.StringIO()) as err:
            R.load_effective_reviewers(start=self.project)
        self.assertIn("could not be loaded", err.getvalue())

    def test_an_unloadable_module_is_reported_and_uses_the_pins(self):
        real_import = __import__

        def unreadable(name, *args, **kwargs):
            if name == "model_family":
                raise PermissionError("model_family.py: permission denied")
            return real_import(name, *args, **kwargs)
        with mock.patch("builtins.__import__", side_effect=unreadable), \
                mock.patch.object(R, "load_reviewers", return_value=self.roster()), \
                redirect_stderr(io.StringIO()) as err:
            effective = R.load_effective_reviewers(start=self.project)
        self.assertIn("could not be loaded, using pins", err.getvalue())
        self.assertEqual([r["model"] for r in effective],
                         [r["model"] for r in self.roster()])

    def test_the_off_switch_ignores_snapshots(self):
        MF.write_snapshot(self.project, self.snapshot(**{"sol": self.ENTRY}))
        with mock.patch.dict(os.environ, {"HANIG_ROUTING_SNAPSHOTS": "off"}):
            out, _notes = MF.apply_to_reviewers(self.roster(), self.digests,
                                                start=self.project)
        self.assertEqual({r["name"]: r["model"] for r in out}["sol"], "gpt-6-sol")

    def test_author_exclusion_sees_the_effective_model(self):
        MF.write_snapshot(self.project, self.snapshot(**{"sol": self.ENTRY}))
        with mock.patch.object(R, "load_reviewers", return_value=self.roster()), \
                redirect_stderr(io.StringIO()) as err:
            effective = R.load_effective_reviewers(start=self.project)
        self.assertIn("sol resolved gpt-6-sol -> gpt-6.1-sol", err.getvalue())
        models = R.author_model_ids(["codex/gpt-6.1-sol"], effective)
        _kept, excluded = R.exclude_authors(effective, models)
        self.assertEqual({r["name"] for r in excluded}, {"sol"})

    def test_a_resolved_seat_that_fails_its_review_falls_back_to_its_pin(self):
        seat = {"name": "sol", "provider": "openai", "model": "gpt-6.1-sol",
                "effort": "xhigh", "_resolved_from": "gpt-6-sol",
                "_max_output_tokens_accepted": {"model": "gpt-6.1-sol"},
                "_pinned_accepted": {"model": "gpt-6-sol"}}
        verdict = json.dumps({"verdict": "upheld", "findings": [], "claims": []})
        asked = []

        def provider(rev, prompt, timeout, deadline=None):
            asked.append((rev["model"], rev["_max_output_tokens_accepted"]["model"],
                          "_resolved_from" in rev))
            if rev["model"] == "gpt-6.1-sol":
                return None, "no content: finish_reason='length'"
            return {"text": verdict, "in_tokens": 1, "out_tokens": 2}, None
        with mock.patch.dict(R.PROVIDERS, {"openai": provider}), \
                redirect_stderr(io.StringIO()) as err:
            result = R.run_one(seat, "prompt", 5)
        self.assertTrue(result["ok"])
        self.assertEqual(result["model"], "gpt-6-sol")
        self.assertEqual(result["fell_back_from"], "gpt-6.1-sol")
        self.assertIn("no content", result["resolved_error"])
        self.assertEqual(asked, [("gpt-6.1-sol", "gpt-6.1-sol", True),
                                 ("gpt-6-sol", "gpt-6-sol", False)])
        self.assertIn("fell back", err.getvalue())
        with mock.patch.dict(R.PROVIDERS, {"openai": provider}):
            pinned_only = R.run_one(dict(seat, model="gpt-6.1-sol",
                                         _resolved_from=None), "prompt", 5)
        self.assertFalse(pinned_only["ok"])

    def test_an_author_on_the_pin_keeps_the_seat_but_loses_the_fallback(self):
        seat = {"name": "sol", "provider": "openai", "model": "gpt-6.1-sol",
                "_resolved_from": "gpt-6-sol",
                "_max_output_tokens_accepted": {"model": "gpt-6.1-sol"},
                "_pinned_accepted": {"model": "gpt-6-sol"}}
        kept, excluded = R.exclude_authors([seat], R.author_model_ids(
            ["codex/gpt-6-sol"], [seat]))
        self.assertEqual(excluded, [])
        self.assertTrue(kept[0]["_no_pin_fallback"])
        asked = []

        def provider(rev, prompt, timeout, deadline=None):
            asked.append(rev["model"])
            return None, "HTTP 500"
        with mock.patch.dict(R.PROVIDERS, {"openai": provider}):
            result = R.run_one(kept[0], "prompt", 5)
        self.assertEqual(asked, ["gpt-6.1-sol"])
        self.assertFalse(result["ok"])
        _kept, excluded = R.exclude_authors([seat], R.author_model_ids(
            ["codex/gpt-6.1-sol"], [seat]))
        self.assertEqual([r["name"] for r in excluded], ["sol"])

    def test_a_usable_refutation_is_never_retried_on_the_pin(self):
        seat = {"name": "sol", "provider": "openai", "model": "gpt-6.1-sol",
                "_resolved_from": "gpt-6-sol",
                "_max_output_tokens_accepted": {"model": "gpt-6.1-sol"},
                "_pinned_accepted": {"model": "gpt-6-sol"}}
        refuted = json.dumps({"verdict": "refuted", "findings": [], "claims": []})
        asked = []

        def provider(rev, prompt, timeout, deadline=None):
            asked.append(rev["model"])
            return {"text": refuted, "in_tokens": 1, "out_tokens": 2}, None
        with mock.patch.dict(R.PROVIDERS, {"openai": provider}):
            result = R.run_one(seat, "prompt", 5)
        self.assertTrue(result["ok"])
        self.assertEqual(result["verdict"], "refuted")
        self.assertEqual(asked, ["gpt-6.1-sol"])

    def test_the_committee_keeps_the_pins_even_with_a_snapshot(self):
        import committee
        MF.write_snapshot(self.project, self.snapshot(**{"sol-tiebreak": dict(
            self.ENTRY, record=dict(self.ENTRY["record"]))}))
        with mock.patch.object(committee.R, "load_reviewers",
                               return_value=self.roster()), \
                mock.patch.object(os, "getcwd", return_value=str(self.project)):
            seat, error = committee.tiebreaker()
        self.assertIsNone(error)
        self.assertEqual(seat["model"], "gpt-6-sol")
        self.assertNotIn("_resolved_from", seat)

    def test_swarm_adopts_a_valid_agent_default_without_network_code(self):
        import swarm as S
        agents = shipped()[1]
        MF.write_snapshot(self.project, dict(self.snapshot(), agent_default={
            "provider": "codex/gpt-6.2-sol",
            "probe": {"Provider": "codex", "Model": "gpt-6.2-sol",
                      "Thinking": agents["thinking_by_model"]["codex/gpt-6.1-sol"]}}))
        plan = self.project / ".swarm" / "plan.json"
        plan.parent.mkdir()
        pinned, table = S.DEFAULT_AGENT_PROVIDER, dict(S.THINKING_BY_MODEL)
        self.addCleanup(setattr, SR, "DEFAULT_AGENT_PROVIDER", pinned)
        self.addCleanup(setattr, SR, "THINKING_BY_MODEL", table)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(S.apply_agent_resolution(plan), "codex/gpt-6.2-sol")
        self.assertEqual(S.default_thinking_for({}), table[pinned])
        self.assertEqual(S.default_thinking_for({"provider": "codex/other"}),
                         S.DEFAULT_AGENT_THINKING)
        check = subprocess.run(
            [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
             "import swarm; swarm.apply_agent_resolution(sys.argv[2]); "
             "assert 'review' not in sys.modules and 'committee' not in sys.modules"
             " and 'resolve_models' not in sys.modules",
             str(ROOT / "skills/brood-swarm/scripts"), str(plan)],
            capture_output=True, text=True, timeout=60,
            env=dict(os.environ, XDG_STATE_HOME=str(self.state)))
        self.assertEqual(check.returncode, 0, check.stderr)

    def test_one_thinking_rule_for_resolver_reader_and_swarm(self):
        import swarm as S
        default = {"provider": "codex/gpt-6.1-sol", "thinking": "medium"}
        table = {"codex/gpt-6.1-sol": "high", "codex/gpt-6.2-sol": "xhigh"}
        self.assertEqual(MF.agent_thinking(default, table, "codex/gpt-6.2-sol"), "xhigh")
        self.assertEqual(MF.agent_thinking(default, table, "codex/gpt-6.2-astra"), "high")
        self.assertEqual(MF.agent_thinking(default, {}, "codex/gpt-6.2-astra"), "medium")
        family = shipped()[1]["default"]["family"]
        default = dict(default, family=family)
        entry = lambda thinking: {"provider": "codex/gpt-6.2-sol", "probe": {
            "Provider": "codex", "Model": "gpt-6.2-sol", "Thinking": thinking}}
        self.assertIsNone(MF.agent_default_override(default, table, entry("high")))
        self.assertEqual(MF.agent_default_override(default, table, entry("xhigh")),
                         "codex/gpt-6.2-sol")
        entry = lambda thinking: {"provider": "codex/gpt-6.3-sol", "probe": {
            "Provider": "codex", "Model": "gpt-6.3-sol", "Thinking": thinking}}
        agents = json.loads(json.dumps(shipped()[1]))
        agents["thinking_by_model"]["codex/gpt-6.3-sol"] = "xhigh"
        fake = Path(self.tmp.name) / "agents.json"
        fake.write_text(json.dumps(agents))
        digests = MF.config_digests(R.CONFIG, fake)
        MF.write_snapshot(self.project, dict(self.snapshot(), config_sha256=digests,
                                             agent_default=entry("xhigh")))
        table_before = dict(S.THINKING_BY_MODEL)
        self.addCleanup(setattr, SR, "THINKING_BY_MODEL", table_before)
        self.addCleanup(setattr, SR, "DEFAULT_AGENT_PROVIDER", S.PINNED_AGENT_PROVIDER)
        with mock.patch.object(SR, "AGENTS_FILE", fake), \
                mock.patch.object(SR, "THINKING_BY_MODEL", dict(table_before)), \
                redirect_stderr(io.StringIO()):
            self.assertEqual(S.apply_agent_resolution(self.project / "plan.json"),
                             "codex/gpt-6.3-sol")
            self.assertEqual(S.default_thinking_for({}), "xhigh")

    def test_swarm_resolution_never_outlives_its_plan(self):
        import swarm as S
        agents = shipped()[1]
        MF.write_snapshot(self.project, dict(self.snapshot(), agent_default={
            "provider": "codex/gpt-6.2-sol",
            "probe": {"Provider": "codex", "Model": "gpt-6.2-sol",
                      "Thinking": agents["thinking_by_model"]["codex/gpt-6.1-sol"]}}))
        other = Path(self.tmp.name) / "other"
        other.mkdir()
        self.addCleanup(setattr, SR, "DEFAULT_AGENT_PROVIDER", S.PINNED_AGENT_PROVIDER)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(S.apply_agent_resolution(self.project / "plan.json"),
                             "codex/gpt-6.2-sol")
            self.assertIn("codex/gpt-6.2-sol", S.THINKING_BY_MODEL)
            self.assertEqual(S.apply_agent_resolution(other / "plan.json"),
                             S.PINNED_AGENT_PROVIDER)
        self.assertEqual(S.THINKING_BY_MODEL, S.PINNED_THINKING_BY_MODEL)

    def test_swarm_never_breaks_on_resolution(self):
        import swarm as S
        self.addCleanup(setattr, SR, "DEFAULT_AGENT_PROVIDER", S.PINNED_AGENT_PROVIDER)
        with mock.patch.object(SR, "_model_family", side_effect=OSError("unreadable")), \
                redirect_stderr(io.StringIO()) as err:
            self.assertEqual(S.apply_agent_resolution(self.project / "plan.json"),
                             S.PINNED_AGENT_PROVIDER)
        self.assertIn("using the pin", err.getvalue())

    def test_swarm_keeps_the_pin_for_a_mismatched_agent_probe(self):
        import swarm as S
        MF.write_snapshot(self.project, dict(self.snapshot(), agent_default={
            "provider": "codex/gpt-6.2-sol",
            "probe": {"Provider": "codex", "Model": "gpt-6-astra", "Thinking": "high"}}))
        pinned = S.DEFAULT_AGENT_PROVIDER
        self.addCleanup(setattr, SR, "DEFAULT_AGENT_PROVIDER", pinned)
        self.assertEqual(S.apply_agent_resolution(self.project / "plan.json"), pinned)


class TestCandidateReports(StateHome):
    def run_cli(self, catalog, flags=(), roster=None, agents=None, fail_probe=False):
        agents_path = Path(self.tmp.name) / "agents.json"
        agents_path.write_text(json.dumps(agents if agents is not None else shipped()[1]))
        argv = ["resolve_models.py", "--project", str(self.project)] + list(flags)
        def listing(key, timeout):
            if catalog is None:
                raise OSError("fixture listing failure")
            return catalog
        def reviewer(seat, model, timeout):
            return (None, "fixture probe failure") if fail_probe else (
                dict(seat["_max_output_tokens_accepted"], model=model), None)
        def agent(route, model, thinking, timeout):
            return (None, "fixture probe failure") if fail_probe else (
                dict(Provider=route, Model=model, Thinking=thinking), None)
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(R, "AGENTS_CONFIG", agents_path), \
                mock.patch.object(R, "load_reviewers", return_value=roster or shipped()[0]), \
                mock.patch.object(RM, "list_ids", side_effect=listing), \
                mock.patch.object(RM, "utc_now", return_value="fixed"), \
                mock.patch.object(RM, "probe_reviewer", side_effect=reviewer) as rp, \
                mock.patch.object(RM, "probe_agent", side_effect=agent) as ap, \
                redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit) as stopped:
                RM.main()
        self.assertEqual(stopped.exception.code, 0)
        path = MF.snapshot_path(self.project)
        return out.getvalue(), path.read_bytes() if path.exists() else None, rp, ap

    def test_shipped_seats_print_candidates_in_text_and_json_without_adoption(self):
        ids = DEEPSEEK_IDS + KIMI_IDS
        baseline, old_snapshot, _, _ = self.run_cli([])
        output, snapshot, reviewer, agent = self.run_cli(ids)
        lines = output.splitlines(keepends=True)
        candidate_lines = [line for line in lines if line.startswith("CANDIDATE")]
        self.assertEqual(candidate_lines, [
            "%-15s %-16s %s  %s\n" % ("CANDIDATE", name, pin, detail)
            for name, pin, detail in (
                ("deepseek-v4-pro", DEEPSEEK_IDS[0],
                 "dated snapshot, not adopted: " + DEEPSEEK_IDS[1]),)])
        # 2026-11-26: kimi-k2.7-code is disabled (kimi-k3 took its seats), so a
        # disabled seat reports no candidate; the cross-variant wording stays
        # covered by test_candidates_follow_all_existing_reports_for_reviewers_and_agent.
        self.assertFalse(any("kimi-k2.7-code" in line for line in candidate_lines))
        self.assertEqual("".join(line for line in lines if not line.startswith("CANDIDATE")),
                         baseline)
        self.assertEqual(snapshot, old_snapshot)
        reviewer.assert_not_called()
        agent.assert_not_called()
        output, _, _, _ = self.run_cli(ids, flags=("--json",))
        rows = json.loads(output)["seats"]
        self.assertEqual(["%-15s %-16s %s  %s\n" % (
            row["status"], row["seat"], row["pinned"], row["detail"])
            for row in rows if row["status"] == "CANDIDATE"], candidate_lines)

    def test_hyphen_numeric_minor_resolves_without_a_candidate_report(self):
        pin, point = "moonshotai/kimi-k3", "moonshotai/kimi-k3-1017"
        family = dict(KIMI, separator="-", suffix="", major=3)
        seat = dict(next(r for r in shipped()[0] if r["name"] == "kimi-k3"),
                    family=family)
        default = dict(provider="codex/" + pin, thinking="high",
                       family=dict(family, listing="paseo:codex"))
        agents = dict(default=default, thinking_by_model={default["provider"]: "high"})
        for flags, fail in (((), False), (("--dry-run",), False), ((), True)):
            with self.subTest(flags=flags, fail=fail):
                output, snapshot, _, _ = self.run_cli([point], flags, [seat], agents, fail)
                self.assertNotIn("CANDIDATE", output)
                if not flags and not fail:
                    data = json.loads(snapshot)
                    self.assertEqual(data["reviewers"][seat["name"]]["model"], point)
                    self.assertEqual(data["agent_default"]["provider"], "codex/" + point)

    def test_omitting_family_keeps_an_adopted_dated_pin_exact(self):
        pin = DEEPSEEK_IDS[1]
        seat = dict(next(r for r in shipped()[0] if r["name"] == "deepseek-v4-pro"),
                    model=pin)
        del seat["family"]
        agents = dict(default=dict(provider="codex/" + pin, thinking="high"),
                      thinking_by_model={"codex/" + pin: "high"})
        output, snapshot, reviewer, agent = self.run_cli(
            [pin, "deepseek/deepseek-v4.1-pro"], ("--json",), [seat], agents)
        self.assertEqual(json.loads(output)["seats"], [])
        self.assertEqual(json.loads(snapshot)["reviewers"], {})
        self.assertIsNone(json.loads(snapshot)["agent_default"])
        reviewer.assert_not_called()
        agent.assert_not_called()

    def test_candidates_follow_all_existing_reports_for_reviewers_and_agent(self):
        seat = dict(next(r for r in shipped()[0] if r["name"] == "deepseek-v4-pro"))
        pin = seat["model"]
        default = dict(provider="codex/" + pin, thinking="high",
                       family=dict(DEEPSEEK, listing="paseo:codex"))
        agents = dict(default=default, thinking_by_model={default["provider"]: "high"})
        point = "deepseek/deepseek-v4.1-pro"
        for status, catalog, flags, fail in (
                ("PINNED", [pin], (), False),
                ("WOULD_PROBE", [point], ("--dry-run",), False),
                ("RESOLVED", [point], (), False),
                ("PROBE_FAILED", [point], (), True),
                ("LISTING_FAILED", None, (), False)):
            with self.subTest(status=status):
                old_ids = None if catalog is None else catalog + ["deepseek/deepseek-v5-pro"]
                ids = None if old_ids is None else old_ids + [
                    pin + "-0813", "deepseek/deepseek-v5-flash"]
                before, old_snapshot, rp_before, ap_before = self.run_cli(
                    old_ids, flags, [seat], agents, fail)
                output, snapshot, rp, ap = self.run_cli(ids, flags, [seat], agents, fail)
                lines = output.splitlines(keepends=True)
                self.assertEqual("".join(l for l in lines if not l.startswith("CANDIDATE")), before)
                self.assertEqual(snapshot, old_snapshot)
                self.assertEqual(rp.call_args_list, rp_before.call_args_list)
                self.assertEqual(ap.call_args_list, ap_before.call_args_list)
                self.assertEqual(sum(l.startswith(status) for l in lines), 2)
                candidates = [l for l in lines if l.startswith("CANDIDATE")]
                self.assertEqual(len(candidates), 0 if catalog is None else 4)
                if catalog is not None:
                    for name in (seat["name"], "agent-default"):
                        own = [l for l in lines if l.split()[1:2] == [name]]
                        self.assertEqual([l.split()[0] for l in own],
                                         ["NEW_GENERATION", status, "CANDIDATE", "CANDIDATE"])
                        self.assertIn("dated snapshot, not adopted: " + pin + "-0813", own[-2])
                        self.assertIn("newer generation with a different variant, not adopted: "
                                      "deepseek/deepseek-v5-flash", own[-1])


class TestResolveEndToEnd(StateHome):
    LISTINGS = {"openai": ["gpt-6-sol", "gpt-6.1-sol", "gpt-6.1-sol-pro", "gpt-7-sol",
                           "gpt-6-luna", "gpt-6-astra", "gpt-6.1-terra"],
                "anthropic": ["claude-sonnet-5-5"],
                "openrouter": ["moonshotai/kimi-k2.7-code",
                               "deepseek/deepseek-v4-pro"],
                "paseo:codex": ["gpt-6-astra", "gpt-6-sol", "gpt-6-luna", "gpt-6.1-terra"],
                "paseo:claude": ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]}

    def run_resolver(self, *flags, probe=None):
        def record(seat, candidate, timeout):
            return ({"model": candidate, "provider": seat["provider"],
                     "max_output_tokens": seat.get("max_output_tokens"),
                     "effort": seat.get("effort"), "outcome": "completed",
                     "output_tokens": 3}, None)
        argv = ["resolve_models.py", "--project", str(self.project), "--json"] + list(flags)
        out = io.StringIO()
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(RM.R, "load_reviewers", return_value=fixture_roster()), \
                mock.patch.object(RM, "list_ids", side_effect=lambda l, t: self.LISTINGS[l]), \
                mock.patch.object(RM, "probe_reviewer", side_effect=probe or record) as p, \
                mock.patch.object(RM, "probe_agent") as agent, \
                redirect_stdout(out):
            with self.assertRaises(SystemExit) as stopped:
                RM.main()
        self.assertEqual(stopped.exception.code, 0)
        self.assertFalse(agent.called, "no newer default Sol is listed")
        return json.loads(out.getvalue()), p

    def test_resolves_point_releases_and_reports_new_generations(self):
        report, probe = self.run_resolver()
        status = {(l["seat"], l["status"]) for l in report["seats"]}
        self.assertIn(("sol", "RESOLVED"), status)
        self.assertIn(("sol-tiebreak", "RESOLVED"), status)
        self.assertIn(("sol", "NEW_GENERATION"), status)
        self.assertIn(("luna", "PINNED"), status)
        self.assertIn(("terra", "PINNED"), status)
        self.assertEqual({c.args[1] for c in probe.call_args_list}, {"gpt-6.1-sol"})
        snapshot = json.loads(Path(report["snapshot"]).read_text())
        self.assertEqual(set(snapshot["reviewers"]), {"sol", "sol-tiebreak"})
        self.assertEqual(snapshot["config_sha256"], self.digests)

    def test_shipped_astra_seats_resolve_independently_and_committee_keeps_pin(self):
        # Exhaustive three-seat enumeration: both Astra seats and the Sol author.
        roster = shipped()[0]
        listings = dict(self.LISTINGS, openai=["gpt-6.4-astra", "gpt-6.3-sol"])
        def record(seat, candidate, timeout):
            return ({"model": candidate, "provider": seat["provider"],
                     "effort": seat["effort"], "max_output_tokens": 128000,
                     "outcome": "completed", "output_tokens": 3}, None)
        argv = ["resolve_models.py", "--project", str(self.project), "--json"]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(RM.R, "load_reviewers", return_value=roster), \
                mock.patch.object(RM, "list_ids", side_effect=lambda l, t: listings[l]), \
                mock.patch.object(RM, "probe_reviewer", side_effect=record), \
                mock.patch.object(RM, "probe_agent") as agent, \
                redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit) as stopped:
                RM.main()
        self.assertEqual(stopped.exception.code, 0)
        self.assertFalse(agent.called)
        snapshot = json.loads(Path(json.loads(out.getvalue())["snapshot"]).read_text())
        self.assertEqual(set(snapshot["reviewers"]), {"astra", "astra-tiebreak", "sol"})
        effective, _ = MF.apply_to_reviewers(roster, self.digests, start=self.project)
        for name, model in (("astra", "gpt-6.4-astra"),
                            ("astra-tiebreak", "gpt-6.4-astra"),
                            ("sol", "gpt-6.3-sol")):
            self.assertEqual(next(r for r in effective if r["name"] == name)["model"], model)
        import committee
        with mock.patch.object(committee.R, "load_reviewers", return_value=roster):
            seat, error = committee.tiebreaker()
        self.assertIsNone(error)
        self.assertEqual((seat["name"], seat["model"]), ("astra-tiebreak", "gpt-6.3-astra"))

    def test_native_catalog_resolution_is_admitted_by_the_review_reader(self):
        listings = dict(self.LISTINGS, **{
            "paseo:claude": [
                "claude-sonnet-5-5", "claude-sonnet-5-6", "claude-sonnet-6-0",
                "anthropic/claude-sonnet-5-7", "claude-sonnet-5.7"]})
        with mock.patch.object(self, "LISTINGS", listings):
            report, probe = self.run_resolver("--only", "sonnet-5.5")
        statuses = {(row["seat"], row["status"]) for row in report["seats"]}
        self.assertEqual(statuses, {("sonnet-5.5", "RESOLVED"),
                                    ("sonnet-5.5", "NEW_GENERATION")})
        self.assertEqual(probe.call_count, 1)
        seat, candidate, _timeout = probe.call_args.args
        self.assertEqual((seat["provider"], candidate),
                         ("claude", "claude-sonnet-5-6"))
        roster, diagnostics = MF.apply_to_reviewers(
            shipped()[0], self.digests, start=self.project)
        resolved = next(r for r in roster if r["name"] == "sonnet-5.5")
        self.assertEqual((resolved["provider"], resolved["model"]),
                         ("claude", candidate))
        self.assertEqual(resolved["_resolved_from"], "claude-sonnet-5-5")
        self.assertFalse(diagnostics)

    def test_absent_paseo_skips_its_listings_and_keeps_every_pin(self):
        argv = ["resolve_models.py", "--project", str(self.project), "--json"]
        # A PATH holding only git: paseo is absent, project discovery works.
        empty = Path(self.tmp.name) / "git-only-bin"
        empty.mkdir()
        (empty / "git").symlink_to(shutil.which("git"))
        real_run = subprocess.run
        absent = []

        def run(argv, *args, **kwargs):
            if Path(argv[0]).name != "paseo":
                return real_run(argv, *args, **kwargs)
            # The real exec must fail to find paseo; nothing may be spawned.
            try:
                done = real_run(argv, *args, **kwargs)
            except FileNotFoundError:
                absent.append(argv)
                raise
            self.fail("paseo was executed: %r" % (done,))
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.dict(os.environ, {"PATH": str(empty), "OPENAI_API_KEY": "k"}), \
                mock.patch.object(RM, "_get_json", return_value={"data": []}), \
                mock.patch.object(RM.subprocess, "run", side_effect=run), \
                mock.patch.object(RM, "probe_agent",
                                  side_effect=AssertionError("canary ran")), \
                redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit) as stopped:
                RM.main()
        self.assertEqual(stopped.exception.code, 0)
        self.assertTrue(absent, "the absent-paseo path was never exercised")
        report = json.loads(out.getvalue())
        rows = {(l["seat"], l["status"]) for l in report["seats"]}
        for name in ["agent-default"] + ["agent-default:" + orch for orch in
                                         shipped()[1].get("default_by_orchestrator", {})]:
            self.assertIn((name, "LISTING_SKIPPED"), rows)
        skipped = [l for l in report["seats"] if l["status"] == "LISTING_SKIPPED"]
        self.assertTrue(all(l["detail"] == RM.PASEO_ABSENT for l in skipped))
        self.assertNotIn("LISTING_FAILED", {status for _seat, status in rows})
        snapshot = json.loads(Path(report["snapshot"]).read_text())
        self.assertIsNone(snapshot["agent_default"])
        self.assertEqual(snapshot["agent_defaults_by_orchestrator"], {})

    def test_a_malformed_listing_keeps_the_pin(self):
        argv = ["resolve_models.py", "--project", str(self.project), "--json"]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(RM, "_get_json", return_value=[]), \
                mock.patch.object(RM, "_paseo", return_value={"not": "a list"}), \
                mock.patch.dict(os.environ, {"OPENAI_API_KEY": "k"}), \
                redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit) as stopped:
                RM.main()
        self.assertEqual(stopped.exception.code, 0)
        statuses = {l["status"] for l in json.loads(out.getvalue())["seats"]}
        self.assertEqual(statuses, {"LISTING_FAILED"})

    def test_any_failure_inside_one_seat_keeps_its_pin_and_spares_the_others(self):
        def probe(seat, candidate, timeout):
            if seat["name"] == "sol":
                raise AttributeError("'list' object has no attribute 'get'")
            return ({"model": candidate, "provider": seat["provider"],
                     "max_output_tokens": seat.get("max_output_tokens"),
                     "effort": seat.get("effort"), "outcome": "completed",
                     "output_tokens": 3}, None)
        report, _probe = self.run_resolver(probe=probe)
        status = {(l["seat"], l["status"]) for l in report["seats"]}
        self.assertIn(("sol", "SEAT_FAILED"), status)
        self.assertIn(("sol-tiebreak", "RESOLVED"), status)
        failed = [l for l in report["seats"] if l["status"] == "SEAT_FAILED"]
        self.assertIn("AttributeError", failed[0]["detail"])
        self.assertEqual(set(json.loads(Path(report["snapshot"]).read_text())
                             ["reviewers"]), {"sol-tiebreak"})

    def test_a_failed_probe_writes_no_entry(self):
        report, _probe = self.run_resolver(probe=lambda s, c, t: (None, "HTTP 500"))
        self.assertIn(("sol", "PROBE_FAILED"),
                      {(l["seat"], l["status"]) for l in report["seats"]})
        self.assertEqual(json.loads(Path(report["snapshot"]).read_text())["reviewers"],
                         {})

    def test_dry_run_probes_and_writes_nothing(self):
        report, probe = self.run_resolver("--dry-run")
        self.assertIsNone(report["snapshot"])
        self.assertFalse(probe.called)
        self.assertFalse((self.state / "brood-review-gate").exists())

    def exit_code(self, **patches):
        argv = ["resolve_models.py", "--project", str(self.project)]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(RM, "list_ids", side_effect=AssertionError("listed")), \
                mock.patch.object(RM, "probe_reviewer", side_effect=AssertionError("probed")), \
                redirect_stderr(io.StringIO()) as err, redirect_stdout(io.StringIO()):
            with mock.patch.multiple(RM.R, **patches):
                with self.assertRaises(SystemExit) as stopped:
                    RM.main()
        return stopped.exception.code, err.getvalue()

    def test_any_configuration_error_stops_before_any_seat_starts(self):
        roster = [dict(r) for r in shipped()[0]]
        # These mutations exercise ordered point releases, not named pins.
        seat = next(r for r in roster if r["name"] == "sol")
        self.assertNotIn("named_version", seat["family"])
        seat["family"] = dict(seat["family"], separator="_")
        code, err = self.exit_code(load_reviewers=mock.Mock(return_value=roster))
        self.assertEqual(code, 4)
        self.assertIn("separator", err)
        roster = [dict(r) for r in shipped()[0]]
        seat = next(r for r in roster if r["name"] == "sol")
        self.assertNotIn("named_version", seat["family"])
        seat["family"] = dict(seat["family"], major=seat["family"]["major"] + 1)
        code, err = self.exit_code(load_reviewers=mock.Mock(return_value=roster))
        self.assertEqual(code, 4)
        self.assertIn("not in its family", err)

    def test_a_reviewer_family_must_list_from_its_own_provider(self):
        roster = [dict(r) for r in shipped()[0]]
        seat = next(r for r in roster if r["name"] == "sol")
        seat["family"] = dict(seat["family"], listing="openrouter")
        code, err = self.exit_code(load_reviewers=mock.Mock(return_value=roster))
        self.assertEqual(code, 4)
        self.assertIn("must equal its provider", err)

    def test_the_agent_default_lists_from_its_own_paseo_route(self):
        agents = json.loads(json.dumps(shipped()[1]))
        agents["default"]["family"]["listing"] = "openai"
        with self.assertRaises(MF.FamilyError) as raised:
            RM.validate_config([], agents)
        self.assertIn("paseo:codex", str(raised.exception))

    def test_malformed_reviewers_json_exits_4_before_any_listing(self):
        bad = Path(self.tmp.name) / "reviewers.json"
        bad.write_text('{"reviewers": [1,],}')
        code, err = self.exit_code(CONFIG=bad)
        self.assertEqual(code, 4)
        self.assertIn("REVIEW_ERROR", err)

    def test_malformed_agents_json_is_a_configuration_error(self):
        bad = Path(self.tmp.name) / "agents.json"
        for body in ("{", "[]", "null", '{"default": 3}', json.dumps(
                {"default": {"provider": "codex", "family": shipped()[1]["default"]["family"]},
                 "thinking_by_model": {}})):
            with self.subTest(body=body):
                bad.write_text(body)
                code, err = self.exit_code(AGENTS_CONFIG=bad)
                self.assertEqual(code, 4, err)

    def test_agents_json_rules_match_swarm_exactly(self):
        import swarm as S
        good = shipped()[1]
        cases = [good, [], {"default": 3, "thinking_by_model": {}},
                 dict(good, thinking_by_model={}),
                 dict(good, thinking_by_model={"codex/m": 7}),
                 dict(good, thinking_by_model={"codex": "high"}),
                 dict(good, thinking_by_model={"codex/m ": "high"}),
                 dict(good, default=dict(good["default"], provider="codex")),
                 dict(good, default=dict(good["default"], provider="codex/m/")),
                 dict(good, default=dict(good["default"], thinking=" high ")),
                 dict(good, default=dict(good["default"], thinking="")),
                 dict(good, default={"provider": "codex/m", "thinking": "high"}),
                 # A thinking id is an opaque token: slashes are not segments.
                 dict(good, thinking_by_model=dict(good["thinking_by_model"],
                                                   **{"codex/gpt-6.1-sol": "high//x"})),
                 dict(good, default=dict(good["default"], thinking="a/b")),
                 dict(good, default_by_orchestrator={}),
                 dict(good, default_by_orchestrator=[]),
                 dict(good, default_by_orchestrator={"Bad": {"provider": "claude/m", "thinking": "high"}}),
                 dict(good, default_by_orchestrator={"openai": {"provider": "openai/gpt-5", "thinking": "high"}}),
                 dict(good, default_by_orchestrator={"codex": {"provider": "claude", "thinking": "high"}}),
                 dict(good, default_by_orchestrator={"codex": {"provider": "claude/m", "thinking": ""}}),
                 dict(good, default_by_orchestrator={"claude": {"provider": "claude/claude-opus-5-5", "thinking": "high"}}),
                 dict(good, forbid_when_orchestrator={}),
                 dict(good, forbid_when_orchestrator={"claude": {"routes": [], "model_substrings": []}}),
                 dict(good, forbid_when_orchestrator={"claude": {"routes": "claude", "model_substrings": ["opus"]}}),
                 dict(good, forbid_when_orchestrator={"Bad": {"routes": ["claude"], "model_substrings": ["opus"]}})]
        path = Path(self.tmp.name) / "agents.json"
        for body in cases:
            with self.subTest(body=body):
                path.write_text(json.dumps(body))
                try:
                    S.load_agent_routing(path)
                    swarm_ok = True
                except SystemExit:
                    swarm_ok = False
                try:
                    RM.validate_config([], body)
                    resolver_ok = True
                except MF.FamilyError:
                    resolver_ok = False
                self.assertEqual(resolver_ok, swarm_ok)

    def test_the_state_location_is_checked_before_any_canary_exists(self):
        inside = self.project / ".state"
        argv = ["resolve_models.py", "--project", str(self.project)]
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(inside)}), \
                mock.patch.object(sys, "argv", argv), \
                mock.patch.object(RM, "list_ids", side_effect=AssertionError("listed")), \
                redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as stopped:
                RM.main()
        self.assertEqual(stopped.exception.code, 4)
        self.assertIn("inside project", err.getvalue())
        self.assertFalse(inside.exists())

    def test_the_agent_default_is_probed_at_its_effective_thinking(self):
        listings = dict(self.LISTINGS, **{"paseo:codex": ["gpt-6-astra", "gpt-6.3-sol"]})
        agents = shipped()[1]
        want = agents["thinking_by_model"][agents["default"]["provider"]]
        argv = ["resolve_models.py", "--project", str(self.project), "--json",
                "--only", "agent-default"]
        probe = mock.Mock(return_value=({"Provider": "codex", "Model": "gpt-6.3-sol",
                                         "Thinking": want}, None))
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(RM, "list_ids", side_effect=lambda l, t: listings[l]), \
                mock.patch.object(RM, "probe_agent", probe), \
                redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit):
                RM.main()
        self.assertEqual(probe.call_args.args[:3], ("codex", "gpt-6.3-sol", want))
        snapshot = json.loads(Path(json.loads(out.getvalue())["snapshot"]).read_text())
        self.assertEqual(snapshot["agent_default"]["provider"], "codex/gpt-6.3-sol")

    def test_a_failed_write_keeps_this_projects_previous_snapshot(self):
        self.run_resolver()
        path = MF.snapshot_path(self.project)
        before = path.read_bytes()
        argv = ["resolve_models.py", "--project", str(self.project)]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(RM.R, "load_reviewers", return_value=fixture_roster()), \
                mock.patch.object(RM, "list_ids", side_effect=lambda l, t: self.LISTINGS[l]), \
                mock.patch.object(RM, "probe_reviewer", return_value=(None, "down")), \
                mock.patch.object(RM.MF, "write_snapshot", side_effect=OSError("disk full")), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as stopped:
                RM.main()
        self.assertEqual(stopped.exception.code, 4)
        self.assertEqual(path.read_bytes(), before)
        self.assertIn("stays in force", err.getvalue())
        stale = json.loads(before)
        stale["config_sha256"] = {"reviewers.json": "0" * 64, "agents.json": None}
        path.write_text(json.dumps(stale))
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(RM.R, "load_reviewers", return_value=fixture_roster()), \
                mock.patch.object(RM, "list_ids", side_effect=lambda l, t: self.LISTINGS[l]), \
                mock.patch.object(RM, "probe_reviewer", return_value=(None, "down")), \
                mock.patch.object(RM.MF, "write_snapshot", side_effect=OSError("disk full")), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit):
                RM.main()
        self.assertIn("readers use the pins", err.getvalue())
        self.assertNotIn("stays in force", err.getvalue())

    def test_a_partial_run_ignores_a_malformed_previous_reviewers_map(self):
        self.run_resolver()
        path = MF.snapshot_path(self.project)
        data = json.loads(path.read_text())
        data["reviewers"] = [1, 2]
        path.write_text(json.dumps(data))
        report, _probe = self.run_resolver("--only", "sol")
        self.assertEqual(set(json.loads(Path(report["snapshot"]).read_text())
                             ["reviewers"]), {"sol"})

    def test_a_partial_run_keeps_the_other_seats(self):
        self.run_resolver()
        report, _probe = self.run_resolver("--only", "sol")
        snapshot = json.loads(Path(report["snapshot"]).read_text())
        self.assertEqual(set(snapshot["reviewers"]), {"sol", "sol-tiebreak"})


class TestOrchestratorHighestOpus(StateHome):
    OPUS_FAMILY = {
        "listing": "paseo:claude",
        "vendor": "",
        "prefix": "claude-opus-",
        "separator": "-",
        "suffix": "",
        "major": 5,
        "any_major": True,
    }

    def test_any_major_family_validation_and_selection(self):
        self.assertEqual(MF.check_family(self.OPUS_FAMILY), self.OPUS_FAMILY)
        for bad in (
            dict(self.OPUS_FAMILY, any_major="true"),
            dict(self.OPUS_FAMILY, any_major=1),
            dict(self.OPUS_FAMILY, any_major=None),
            dict(self.OPUS_FAMILY, major=0, named_version="argon", any_major=True),
            dict(self.OPUS_FAMILY, major=0, named_version="argon", any_major=False),
        ):
            with self.subTest(bad=bad), self.assertRaises(MF.FamilyError):
                MF.check_family(bad)
        listed = [
            "claude-opus-4-8",
            "claude-opus-5",
            "claude-opus-5-5",
            "claude-opus-5-6",
            "claude-opus-6",
            "claude-opus-6-2",
            "claude-opus-6[1m]",
            "claude-fable-6-0",
        ]
        self.assertEqual(
            MF.select(listed, self.OPUS_FAMILY, "claude-opus-5-5"),
            ("claude-opus-6-2", []),
        )
        self.assertEqual(
            MF.select(["claude-opus-5", "claude-opus-5-5"], self.OPUS_FAMILY, "claude-opus-5-5"),
            (None, []),
        )
        seat = {"provider": "claude/claude-opus-5-5", "thinking": "high",
                "family": self.OPUS_FAMILY}
        good_entry = {"provider": "claude/claude-opus-6",
                      "probe": {"Provider": "claude", "Model": "claude-opus-6",
                                "Thinking": "high"}}
        self.assertEqual(MF.agent_default_override(seat, {}, good_entry),
                         "claude/claude-opus-6")
        for bad_entry in (
            dict(good_entry, provider="claude/claude-opus-5"),
            dict(good_entry, provider="claude/claude-opus-5-5"),
            dict(good_entry, probe=dict(good_entry["probe"], Model="claude-opus-5-5")),
            dict(good_entry, probe=dict(good_entry["probe"], Thinking="medium")),
        ):
            with self.subTest(entry=bad_entry):
                self.assertIsNone(MF.agent_default_override(seat, {}, bad_entry))

    def test_resolve_models_probes_highest_opus_once_and_preserves_partial_runs(self):
        listings = dict(
            TestResolveEndToEnd.LISTINGS,
            **{"paseo:claude": ["claude-opus-5", "claude-opus-5-5",
                                "claude-opus-6", "claude-opus-6[1m]"]}
        )
        probe = mock.Mock(return_value=({"Provider": "claude", "Model": "claude-opus-6",
                                         "Thinking": "high"}, None))
        argv = ["resolve_models.py", "--project", str(self.project), "--json"]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(RM.R, "load_reviewers", return_value=fixture_roster()), \
                mock.patch.object(RM, "list_ids", side_effect=lambda l, t: listings[l]), \
                mock.patch.object(RM, "probe_reviewer", return_value=(None, "skip")), \
                mock.patch.object(RM, "probe_agent", probe), \
                redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit) as stopped:
                RM.main()
        self.assertEqual(stopped.exception.code, 0)
        # Both codex and antigravity resolve to claude/claude-opus-6 with ONE probe.
        self.assertEqual(probe.call_count, 1)
        self.assertEqual(probe.call_args.args[:3], ("claude", "claude-opus-6", "high"))
        report = json.loads(out.getvalue())
        statuses = {(r["seat"], r["status"], r["detail"]) for r in report["seats"]}
        self.assertIn(("agent-default:codex", "RESOLVED", "claude/claude-opus-6"), statuses)
        self.assertIn(("agent-default:antigravity", "RESOLVED", "claude/claude-opus-6"), statuses)
        self.assertTrue(any(r["seat"] == "agent-default:codex" and r["status"] == "CANDIDATE"
                            and "claude-opus-6[1m]" in r["detail"] for r in report["seats"]))
        snap = json.loads(Path(report["snapshot"]).read_text())
        self.assertEqual(snap["agent_defaults_by_orchestrator"]["codex"]["provider"],
                         "claude/claude-opus-6")
        self.assertEqual(snap["agent_defaults_by_orchestrator"]["antigravity"]["provider"],
                         "claude/claude-opus-6")
        # Partial --only preserves other orchestrator seats.
        argv2 = ["resolve_models.py", "--project", str(self.project), "--json",
                 "--only", "agent-default:codex"]
        with mock.patch.object(sys, "argv", argv2), \
                mock.patch.object(RM.R, "load_reviewers", return_value=fixture_roster()), \
                mock.patch.object(RM, "list_ids", side_effect=lambda l, t: listings[l]), \
                mock.patch.object(RM, "probe_agent", probe), \
                redirect_stdout(io.StringIO()) as out2:
            with self.assertRaises(SystemExit) as stopped2:
                RM.main()
        self.assertEqual(stopped2.exception.code, 0)
        snap2 = json.loads(Path(json.loads(out2.getvalue())["snapshot"]).read_text())
        self.assertEqual(set(snap2["agent_defaults_by_orchestrator"]),
                         {"codex", "antigravity"})

    def test_swarm_applies_orchestrator_default_and_fails_closed(self):
        import swarm as S
        self.addCleanup(setattr, SR, "DEFAULT_AGENT_PROVIDER", S.PINNED_AGENT_PROVIDER)
        self.addCleanup(setattr, SR, "DEFAULT_AGENT_THINKING", S.PINNED_AGENT_THINKING)
        self.addCleanup(setattr, SR, "ACTIVE_ORCHESTRATOR", None)
        self.addCleanup(SR.THINKING_BY_MODEL.update, S.PINNED_THINKING_BY_MODEL)
        ag_plan = self.project / "plan-ag.json"
        cd_plan = self.project / "plan-codex.json"
        cl_plan = self.project / "plan-claude.json"
        no_plan = self.project / "plan-none.json"
        ag_plan.write_text(json.dumps({"orchestrator": "antigravity", "units": []}))
        cd_plan.write_text(json.dumps({"orchestrator": "codex", "units": []}))
        cl_plan.write_text(json.dumps({"orchestrator": "claude", "units": []}))
        no_plan.write_text(json.dumps({"units": []}))
        # Offline fallback without snapshot: non-Claude -> claude/claude-opus-5-5; Claude/absent -> default.
        self.assertEqual(S.apply_agent_resolution(ag_plan), "claude/claude-opus-5-5")
        self.assertEqual(S.default_thinking_for({}), "high")
        self.assertEqual(S.apply_agent_resolution(cd_plan), "claude/claude-opus-5-5")
        self.assertEqual(S.apply_agent_resolution(cl_plan), S.PINNED_AGENT_PROVIDER)
        self.assertEqual(S.apply_agent_resolution(no_plan), S.PINNED_AGENT_PROVIDER)
        # With probed Opus 6 snapshot: non-Claude adopts Opus 6; Claude/absent stay on Sol default.
        snap = dict(self.snapshot(), agent_defaults_by_orchestrator={
            "antigravity": {"provider": "claude/claude-opus-6",
                            "probe": {"Provider": "claude", "Model": "claude-opus-6",
                                      "Thinking": "high"}},
            "codex": {"provider": "claude/claude-opus-6",
                      "probe": {"Provider": "claude", "Model": "claude-opus-6",
                                "Thinking": "high"}},
        })
        MF.write_snapshot(self.project, snap)
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(S.apply_agent_resolution(ag_plan), "claude/claude-opus-6")
        self.assertIn("antigravity resolved", err.getvalue())
        self.assertEqual(S.default_thinking_for({}), "high")
        # Path-only resolution records per-plan entry without requiring plan= arg.
        ag_dict = json.loads(ag_plan.read_text())
        self.assertEqual(SR.effective_default_provider(ag_dict), "claude/claude-opus-6")
        with redirect_stderr(io.StringIO()):
            self.assertEqual(S.apply_agent_resolution(cd_plan), "claude/claude-opus-6")
        # Switching to claude or omitted orchestrator resets state cleanly (no leakage).
        self.assertEqual(S.apply_agent_resolution(cl_plan), S.PINNED_AGENT_PROVIDER)
        self.assertEqual(S.apply_agent_resolution(no_plan), S.PINNED_AGENT_PROVIDER)
        self.assertEqual(SR.effective_default_provider(ag_dict), "claude/claude-opus-6")
        self.assertNotIn("claude/claude-opus-6", S.THINKING_BY_MODEL)
        # Project A's resolved snapshot for codex never leaks into direct validation
        # of a separate project B dict sharing the same orchestrator.
        plan_a = {"orchestrator": "codex", "units": []}
        with redirect_stderr(io.StringIO()):
            self.assertEqual(S.apply_agent_resolution(cd_plan, plan=plan_a),
                             "claude/claude-opus-6")
        self.addCleanup(SR._PLAN_RESOLUTIONS.clear)
        plan_b = {"orchestrator": "codex", "root": str(self.project / "other")}
        self.assertEqual(SR.effective_default_provider(plan_a), "claude/claude-opus-6")
        self.assertEqual(SR.effective_default_provider(plan_b), "claude/claude-opus-5-5")
        import swarm_validate as SV
        with mock.patch.dict(SR.FORBID_WHEN_ORCHESTRATOR,
                             {"codex": {"routes": [], "model_substrings": ["opus-6"]}}):
            u_b = {"id": "b", "kind": "code", "prompt": "implement fix",
                   "outputs": ["out.txt"], "repo": str(self.project),
                   "target_branch": "main", "mode": "bypass"}
            SV._validate_orchestrator(plan_b, [u_b])
            with self.assertRaises(S.PlanError):
                SV._validate_orchestrator(plan_a, [u_b])
        # Resolving another plan B afterward preserves plan A's own bound resolution.
        plan_c = {"orchestrator": "claude", "units": []}
        S.apply_agent_resolution(cl_plan, plan=plan_c)
        self.assertEqual(SR.effective_default_provider(plan_a), "claude/claude-opus-6")
        self.assertEqual(SR.effective_default_provider(plan_c), S.PINNED_AGENT_PROVIDER)
        # default_thinking_for(unit, plan=...) preserves per-plan default thinking
        # even after another plan with a different default thinking becomes active.
        custom_agents = json.loads(SR.AGENTS_FILE.read_text(encoding="utf-8"))
        custom_agents["default_by_orchestrator"]["codex"]["provider"] = "claude/claude-opus-5-6"
        custom_agents["default_by_orchestrator"]["codex"]["thinking"] = "medium"
        custom_path = Path(self.tmp.name) / "agents-custom-thinking.json"
        custom_path.write_text(json.dumps(custom_agents), encoding="utf-8")
        plan_med = {"orchestrator": "codex", "units": [{"id": "a", "kind": "code"}]}
        plan_hi = {"orchestrator": "claude", "units": [{"id": "b", "kind": "code"}]}
        with mock.patch.object(SR, "AGENTS_FILE", custom_path), \
                mock.patch.object(SR, "_model_family", return_value=None):
            S.apply_agent_resolution(cd_plan, plan=plan_med)
            self.assertEqual(SR.default_thinking_for(plan_med["units"][0], plan=plan_med), "medium")
            S.apply_agent_resolution(cl_plan, plan=plan_hi)
            self.assertEqual(SR.effective_default_provider(plan_med), "claude/claude-opus-5-6")
            self.assertEqual(SR.default_thinking_for(plan_med["units"][0], plan=plan_med), "medium")
            self.assertEqual(SR.default_thinking_for(plan_hi["units"][0], plan=plan_hi), "high")
        # Cache is bounded and retains no strong references to plan dicts.
        SR._PLAN_RESOLUTIONS.clear()
        with mock.patch.object(SR, "_model_family", return_value=None):
            for idx in range(SR._MAX_PLAN_RESOLUTIONS + 25):
                S.apply_agent_resolution(
                    cd_plan, plan={"orchestrator": "codex", "name": f"p-{idx}", "units": []})
        self.assertLessEqual(len(SR._PLAN_RESOLUTIONS), SR._MAX_PLAN_RESOLUTIONS)
        self.assertTrue(all(isinstance(k, str) for k in SR._PLAN_RESOLUTIONS))
        # Resolver and reader both refuse candidates forbidden by forbid_when_orchestrator.
        forbid_agents = json.loads(SR.AGENTS_FILE.read_text(encoding="utf-8"))
        forbid_rule = {"routes": [], "model_substrings": ["6"]}
        forbid_agents["forbid_when_orchestrator"]["codex"] = forbid_rule
        snap_out = {"agent_defaults_by_orchestrator": {}}
        from types import SimpleNamespace
        RM._resolve_agent_seat(
            "agent-default:codex", "codex",
            forbid_agents["default_by_orchestrator"]["codex"], forbid_agents,
            lambda _listing: (["claude-opus-5-6", "claude-opus-6"], None),
            lambda route, model, thinking: (
                {"Provider": route, "Model": model, "Thinking": thinking}, None),
            lambda *args: None, snap_out, SimpleNamespace(dry_run=False))
        self.assertNotIn("codex", snap_out["agent_defaults_by_orchestrator"])
        # Even if a snapshot already contains a forbidden entry, model_family refuses it.
        forbid_path = Path(self.tmp.name) / "agents-forbid.json"
        forbid_path.write_text(json.dumps(forbid_agents), encoding="utf-8")
        f_digests = MF.config_digests(R.CONFIG, forbid_path)
        MF.write_snapshot(self.project, dict(
            self.snapshot(), config_sha256=f_digests,
            agent_defaults_by_orchestrator={
                "codex": {"provider": "claude/claude-opus-6",
                          "probe": {"Provider": "claude", "Model": "claude-opus-6",
                                    "Thinking": "high"}}}))
        self.assertEqual(
            MF.resolved_orchestrator_agent("codex", forbid_agents, f_digests,
                                           start=self.project),
            ("claude/claude-opus-5-5", None))

    def test_validate_plan_orchestrator_rules_and_digest(self):
        import swarm as S
        import swarm_plan_rules as SPR
        base_unit = {
            "id": "u1", "kind": "code", "prompt": "implement fix",
            "outputs": ["out.txt"], "repo": str(self.project),
            "target_branch": "main", "mode": "full-access",
        }
        with mock.patch.object(S.shutil, "which", return_value="/usr/bin/paseo"):
            # Invalid orchestrator values are refused.
            for bad in ("CLAUDE", " claude", "unknown", "", None, 42):
                with self.subTest(bad_orch=bad), self.assertRaises(S.PlanError):
                    S.validate_plan({"orchestrator": bad, "units": [dict(base_unit)]})
            # When orchestrator is claude, Opus spellings and bare claude are refused.
            for bad_over in (
                {"provider": "claude/claude-opus-5-5"},
                {"provider": "claude/claude-opus-6"},
                {"provider": "claude/opus"},
                {"provider": "CLAUDE/Opus"},
                {"provider": "claude", "model": "claude-opus-5-5"},
                {"provider": "claude", "model": "opus"},
                {"provider": "claude"},
                {"provider": "claude", "model": ""},
                {"provider": "claude/claude-opus-5-5", "model": "claude-sonnet-5-5"},
                {"provider": "pi/anthropic/claude-opus-5-5"},
                {"model": "claude-opus-5-5"},
            ):
                with self.subTest(bad_unit=bad_over), self.assertRaises(S.PlanError):
                    S.validate_plan({"orchestrator": "claude",
                                     "units": [dict(base_unit, **bad_over)]})
            # Allowed when orchestrator is claude: omitted provider (defaults to Sol),
            # explicit Sol, explicit Sonnet, and non-Opus words containing 'opus' inside another word.
            for ok_over in (
                {},
                {"provider": "codex/gpt-6.2-sol"},
                {"provider": "claude/claude-sonnet-5-5", "mode": "bypass"},
                {"provider": "claude", "model": "claude-sonnet-5-5", "mode": "bypass"},
                {"provider": "custom/octopus-1"},
            ):
                with self.subTest(ok_unit=ok_over):
                    S.validate_plan({"orchestrator": "claude",
                                     "units": [dict(base_unit, **ok_over)]})
            # When orchestrator is antigravity/codex, Opus is allowed and missing-mode hint uses bypass.
            for orch in ("antigravity", "codex"):
                S.validate_plan({"orchestrator": orch,
                                 "units": [dict(base_unit, mode="bypass")]})
                S.validate_plan({"orchestrator": orch,
                                 "units": [dict(base_unit, provider="claude/claude-opus-5-5",
                                                mode="bypass")]})
                no_mode = dict(base_unit)
                del no_mode["mode"]
                with self.assertRaises(S.PlanError) as raised:
                    S.validate_plan({"orchestrator": orch, "units": [no_mode]})
                self.assertIn('"bypass"', str(raised.exception))
        # Digest stability: absent orchestrator unchanged; present orchestrator enters digest.
        p_none = {"units": [dict(base_unit)]}
        p_ag = {"orchestrator": "antigravity", "units": [dict(base_unit)]}
        p_cl = {"orchestrator": "claude", "units": [dict(base_unit)]}
        self.assertNotEqual(SPR.plan_digest(p_none), SPR.plan_digest(p_ag))
        self.assertNotEqual(SPR.plan_digest(p_ag), SPR.plan_digest(p_cl))


if __name__ == "__main__":
    unittest.main()
