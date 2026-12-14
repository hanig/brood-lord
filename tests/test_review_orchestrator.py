"""Live Lor orchestrator seating (one-way Neon substitution); offline, fake `lor`.

Model ids come from reviewers.json; synthetic ids are not declared models.
"""

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest import mock

from tests.watchdog_guard import guarded_main
import tests.test_lor_provider as TL

C, R = TL.C, TL.R
L, P = R._lor, R._panels
SECRET = "SENSITIVE-METADATA"


def seats():
    return TL.seats()


def lor_id(name):
    return seats()[name]["lor_model"]


def author(name):
    seat = seats()[name]
    return f"{seat['provider']}/{seat['model']}"


class TestOrchestratorSeating(unittest.TestCase):
    # Shared fake-lor fixture, reused without inheriting (and re-running) its tests.
    setUp, mode, calls = TL.TestLor.setUp, TL.TestLor.mode, TL.TestLor.calls
    invoke_review = TL.TestLor.invoke_review

    def orchestrate(self, model, **extra):
        reply = dict({"session_id": "parent", "metadata": SECRET,
                      "agent": {"llm": {"canonical_model_id": model}}}, **extra)
        (self.d / "session").write_text(reply if isinstance(reply, str) else json.dumps(reply))

    def gets(self):
        path = self.d / "gets"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def run_main(self, module, argv):
        out, err, calls = io.StringIO(), io.StringIO(), []
        (self.d / "gets").unlink(missing_ok=True)
        env = {"HANIG_REVIEW_SLURM": "off", "XDG_STATE_HOME": str(self.d / "state")}
        with mock.patch.object(sys, "argv", argv), redirect_stdout(out), redirect_stderr(err), \
                mock.patch.dict(os.environ, env), \
                mock.patch.object(R._subs, "claude_availability", return_value=None), \
                mock.patch.object(R._subs, "codex_availability", return_value=None), \
                mock.patch.dict(R.PROVIDERS, {p: lambda rev, *a, **k: calls.append(rev) or (None, "x")
                                              for p in R.PROVIDERS}), \
                mock.patch.object(C, "ask_member", side_effect=AssertionError("member asked")), \
                mock.patch.object(C, "save_session", side_effect=AssertionError("session saved")), \
                mock.patch.object(R, "reserve_review_round",
                                  side_effect=AssertionError("round reserved")), \
                self.assertRaises(SystemExit) as exit_:
            guarded_main(module.main)
        return exit_.exception.code, out.getvalue() + err.getvalue(), calls

    def review_argv(self, *flags, plan=False):
        path = self.d / "x.py"
        path.write_text("x = 1\n")
        kind = ["--kind", "plan"] if plan else ["--kind", "implementation", "--round", "1",
                                                "--claim", R.HONEST_RUN_CLAIM]
        return ["review.py", "--json", "--file", str(path), *kind, *flags]

    def test_lookup_reads_exact_identity_once_and_skips_without_session(self):
        self.orchestrate(lor_id("astra"))
        for opt_out in ("", "1"):  # the opt-out never hides the orchestrator
            with mock.patch.dict(os.environ, {L.OPT_OUT_PRIMARY: opt_out}):
                self.assertEqual(L.lor_orchestrator_model(), (lor_id("astra"), None))
        [call, _] = self.gets()
        self.assertEqual(call["argv"], ["session", "get", "--session-id", "parent"])
        self.assertNotIn("OPENAI_API_KEY", call["env"])
        self.assertIn("LOR_SESSION_TOKEN", call["env"])
        # Only absent or exactly empty means no Lor session; whitespace is malformed.
        with mock.patch.dict(os.environ, {"LOR_SESSION_ID": ""}):
            self.assertEqual(L.lor_orchestrator_model(), (None, None))
            del os.environ["LOR_SESSION_ID"]
            self.assertEqual(L.lor_orchestrator_model(), (None, None))
        for sid in (" ", "  ", "\t", "\n", " parent", "parent "):
            with self.subTest(sid=sid), mock.patch.dict(os.environ, {"LOR_SESSION_ID": sid}):
                model, why = L.lor_orchestrator_model()
                self.assertIsNone(model)
                self.assertIn("LOR_SESSION_ID is malformed", why)
        self.assertEqual(len(self.gets()), 2)

    def test_whitespace_session_id_refuses_both_clis_before_lookup_or_write(self):
        self.orchestrate(lor_id("astra"))
        argvs = [(R, self.review_argv("--profile", "deep")), (R, self.review_argv(plan=True)),
                 (R, ["review.py", "--list", "--no-probe", "--profile", "deep"]),
                 (C, ["committee.py", "ask", "s", "--prompt", "p"]),
                 (C, ["committee.py", "open", "s", "--problem", "p"]),
                 (C, ["committee.py", "tiebreak", "s", "--stop-and-ask", "x"])]

        def tree():
            return sorted(str(x) for x in self.d.rglob("*") if x.name != "gets")
        for sid in (" ", "\t\n"):
            for module, argv in argvs:
                with self.subTest(sid=sid, argv=argv[:3]), \
                        mock.patch.dict(os.environ, {"LOR_SESSION_ID": sid}):
                    before = tree()
                    code, text, calls = self.run_main(module, argv)
                    self.assertEqual(code if module is R else 4, 4, text)  # committee: die(msg)
                    self.assertIn("cannot identify the active Lor orchestrator", str(code) + text)
                    self.assertIn("LOR_SESSION_ID is malformed", str(code) + text)
                    self.assertEqual((calls, len(self.gets()), tree()), ([], 0, before))

    def test_lookup_refusals_never_disclose_the_reply(self):
        good = {"session_id": "parent", "agent": {"llm": {"canonical_model_id": lor_id("astra")}}}
        dup = json.dumps(good)[:-1] + ', "session_id": "parent"}'
        replies = {"not json " + SECRET: "malformed", dup: "ambiguous",
                   json.dumps(dict(good, session_id="other", m=SECRET)): "did not describe",
                   json.dumps({"session_id": "parent", "agent": {"llm": {}}, "m": SECRET}): "no agent",
                   json.dumps(dict(good, agent={"llm": {"canonical_model_id": 5}})): "no agent",
                   json.dumps([good]): "did not describe"}
        for reply, want in replies.items():
            with self.subTest(want=want):
                (self.d / "session").write_text(reply)
                model, why = L.lor_orchestrator_model()
                self.assertIsNone(model)
                self.assertIn(want, why)
                self.assertNotIn(SECRET, why)
        (self.d / "get-mode").write_text("fail")
        self.assertEqual(L.lor_orchestrator_model(), (None, "lor session get failed (exit 1)"))
        (self.d / "get-mode").write_text("hang")
        with mock.patch.object(L, "SESSION_GET_TIMEOUT", 0.3):
            self.assertIn("timed out", L.lor_orchestrator_model()[1])
        before = len(self.gets())
        for env, want in (({"LOR_SESSION_ID": "bad id"}, "malformed"),
                          ({"PATH": "/nonexistent"}, "not found")):
            with mock.patch.dict(os.environ, env):
                self.assertIn(want, L.lor_orchestrator_model()[1])
        self.assertEqual(len(self.gets()), before)

    def test_failed_lookup_refuses_before_any_call_reservation_or_session_write(self):
        cases = [("session", "not json " + SECRET), ("get-mode", "fail"),
                 ("session", json.dumps({"session_id": "parent", "m": SECRET,
                                         "agent": {"llm": {"canonical_model_id": "bad id"}}}))]
        argvs = [(R, self.review_argv()), (R, self.review_argv(plan=True)),
                 (R, ["review.py", "--list", "--no-probe"]),
                 (C, ["committee.py", "ask", "s", "--prompt", "p"]),
                 (C, ["committee.py", "open", "s", "--problem", "p"]),
                 (C, ["committee.py", "tiebreak", "s", "--stop-and-ask", "x"])]
        for name, content in cases:
            (self.d / name).write_text(content)
            for module, argv in argvs:
                with self.subTest(case=content[:12], argv=argv[:2]):
                    (self.d / "gets").unlink(missing_ok=True)
                    code, text, calls = self.run_main(module, argv)
                    self.assertEqual(code if module is R else 4, 4, text)  # committee: die(msg)
                    self.assertIn("cannot identify the active Lor orchestrator", str(code) + text)
                    self.assertNotIn(SECRET, str(code) + text)
                    self.assertNotIn("SENSITIVE-STDERR", str(code) + text)
                    self.assertEqual((calls, len(self.gets())), ([], 1))
            (self.d / name).unlink()

    def test_astra_orchestrator_seats_neon_in_plan_deep_and_escalation_once(self):
        baseline = {f: set(self.invoke_review(*f)[0]["seat_routes"])
                    for f in (("--profile", "standard"), ("--profile", "deep"))}
        self.orchestrate(lor_id("astra"))
        report, calls = self.invoke_review(plan=True)
        self.assertEqual(set(report["seat_routes"]), {"mythos-5.2", "gemini-neon"})
        self.assertEqual(report["seat_routes"]["gemini-neon"]["model"], lor_id("gemini-neon"))
        self.assertEqual(report["excluded"], [{"name": "astra", "model": seats()["astra"]["model"],
                                               "reason": "active orchestrator; gemini-neon substitutes"}])
        report, calls = self.invoke_review("--profile", "standard")
        self.assertEqual(set(report["seat_routes"]), baseline[("--profile", "standard")])
        report, calls = self.invoke_review("--profile", "deep")
        self.assertEqual(set(report["seat_routes"]),
                         baseline[("--profile", "deep")] - {"astra"} | {"gemini-neon"})
        neon = [r for r in calls if r["name"] == "gemini-neon"]
        self.assertEqual([(r["model"], r["profiles"], r["_orchestrator_replaced"]) for r in neon],
                         [(seats()["gemini-neon"]["model"], seats()["astra"]["profiles"], "astra")])
        self.assertEqual({r["name"] for r in report["results"]}, set(report["seat_routes"]))
        report, calls = self.invoke_review("--profile", "fast", "--escalate")
        self.assertEqual(report["tiers_run"], ["fast", "standard", "deep"])
        self.assertEqual([r["name"] for r in calls].count("gemini-neon"), 1)
        self.assertNotIn("astra", [r["name"] for r in calls])

    def test_explicit_self_is_refused_but_eligible_neon_may_be_named(self):
        self.orchestrate(lor_id("astra"))
        for only in ("astra,sonnet-5.5", "sonnet-5.5,astra-tiebreak"):
            with self.subTest(only=only):
                code, text, calls = self.run_main(R, self.review_argv("--only", only))
                self.assertEqual((code, calls), (4, []))
                self.assertIn("runs as the active Lor orchestrator's model", text)
                self.assertEqual(len(self.gets()), 1)
        (self.d / "gets").unlink()
        report, _ = self.invoke_review("--only", "gemini-neon,sonnet-5.5")
        self.assertEqual(set(report["seat_routes"]), {"gemini-neon", "sonnet-5.5"})

    def test_ineligible_neon_uses_profile_reserves_or_refuses(self):
        self.orchestrate(lor_id("astra"))
        report, _ = self.invoke_review("--author", author("gemini-neon"), plan=True)
        self.assertEqual(set(report["seat_routes"]), {"mythos-5.2", "terra"})
        self.assertIn({"name": "astra", "model": seats()["astra"]["model"],
                       "reason": "active orchestrator"}, report["excluded"])
        for flags in (("--profile", "deep"), ("--profile", "fast", "--escalate")):
            with self.subTest(flags=flags):
                code, text, calls = self.run_main(
                    R, self.review_argv("--author", author("gemini-neon"), *flags))
                self.assertEqual((code, calls), (R.STATES["REVIEW_UNAVAILABLE"], []), text)
                self.assertIn("refusing rather than lowering the panel", text)

    def test_list_reflects_effective_seats(self):
        argv = ["review.py", "--list", "--no-probe", "--profile", "deep"]
        for model, shown, hidden in ((lor_id("astra"), "gemini-neon", "astra"),
                                     ("example/orchestrator", "astra", "gemini-neon")):
            with self.subTest(model=model):
                self.orchestrate(model)
                code, text, _ = self.run_main(R, argv)
                table = text.split("REVIEWER", 1)[1].split("\n\n", 1)[0]
                rows = {line.split()[0] for line in table.splitlines()[1:]}
                self.assertIn(shown, rows)
                self.assertNotIn(hidden, rows)
                self.assertEqual(len(self.gets()), 1)
        self.orchestrate(lor_id("astra"))
        self.assertIn("astra excluded: active orchestrator; gemini-neon substitutes",
                      self.run_main(R, argv)[1])

    def test_committee_profiles_unchanged_and_neon_orchestrator_uses_reserves(self):
        for profile in ("committee", "planning"):
            base = [r["name"] for r in C.pick_members([], [], profile)]
            got = [r["name"] for r in C.pick_members([], [], profile, model=lor_id("astra"))]
            self.assertEqual(got, base)
            self.assertEqual((got.count("gemini-neon"), "astra" in got), (1, False))
        audit = {}
        got = C.pick_members([], [], "committee", audit=audit, model=lor_id("gemini-neon"))
        self.assertNotIn("gemini-neon", [r["name"] for r in got])
        self.assertIn({"name": "gemini-neon", "model": seats()["gemini-neon"]["model"],
                       "reason": "active orchestrator"}, audit["excluded"])
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaisesRegex(
                SystemExit, "astra runs as the active"):
            C.pick_members(["sonnet-5.5,astra"], model=lor_id("astra"))
        self.assertEqual([r["name"] for r in C.pick_members(["gemini-neon,sonnet-5.5"],
                                                            model=lor_id("astra"))],
                         ["sonnet-5.5", "gemini-neon"])

    def tiebreak(self, voters, authors=()):
        args = SimpleNamespace(name="split", timeout=1)
        session = {"members": {"first": {"voters": [seats()[v] for v in voters]}}}
        with mock.patch.object(C, "save_session"), \
                mock.patch.object(C, "decision_reply", return_value=(None, "offline")) as ask, \
                mock.patch.object(C, "finish_decision") as finish:
            C.tiebreak(args, session, {"author": [author(a) for a in authors]})
        chosen = ask.call_args.args[0]["name"] if ask.called else finish.call_args.args[3]
        return chosen, session, finish.call_args.args

    def test_tiebreak_neon_first_then_reserves_else_owner(self):
        self.orchestrate("example/orchestrator")
        self.assertEqual(self.tiebreak(["sonnet-5.5"])[0], "astra-tiebreak")
        self.orchestrate(lor_id("astra"))
        for voters, authors, want in ((["sonnet-5.5"], (), "gemini-neon"),
                                      (["gemini-neon"], (), "mythos-5.2"),
                                      (["sonnet-5.5"], ("gemini-neon",), "mythos-5.2"),
                                      (["gemini-neon"], ("mythos-5.2",), "fern-0.1"),
                                      (["gemini-neon", "mythos-5.2", "fern-0.1"], (), "kimi-k3"),
                                      (["gemini-neon", "mythos-5.2", "fern-0.1", "kimi-k3"], (),
                                       "OWNER")):
            with self.subTest(voters=voters, authors=authors):
                (self.d / "gets").unlink(missing_ok=True)
                chosen, session, finish = self.tiebreak(voters, authors)
                self.assertEqual(chosen, want)
                self.assertEqual(len(self.gets()), 1)
                if want == "OWNER":
                    self.assertIn("active orchestrator", finish[4])
                    continue
                selection = session["tiebreak_selection"]
                self.assertEqual(selection["substituted"], [want])
                self.assertIn({"name": "astra-tiebreak", "model": seats()["astra-tiebreak"]["model"],
                               "reason": "active orchestrator; gemini-neon substitutes"
                               if want == "gemini-neon" else "active orchestrator"},
                              selection["excluded"])
        self.orchestrate(lor_id("gemini-neon"))  # no reverse swap: Neon is only excluded
        self.assertEqual(self.tiebreak(["sonnet-5.5"])[0], "astra-tiebreak")
        self.assertEqual(self.tiebreak(["astra"])[0], "mythos-5.2")

    def test_saved_sessions_refuse_orchestrator_members_including_model_changes(self):
        astra = seats()["astra"]
        voter = {"provider": astra["provider"], "model": astra["model"]}
        sessions = {"astra member": {"astra": dict(voter, history=[])},
                    "earlier model": {"sonnet-5.5": {"provider": "claude", "model": "x-old",
                                                     "history": [], "voters": [voter]}}}
        self.orchestrate(lor_id("astra"))
        for label, members in sessions.items():
            for fn in (C.cmd_ask, C.cmd_review):
                with self.subTest(label=label, fn=fn.__name__):
                    args = SimpleNamespace(name="s", author=[], prompt="p", prompt_file=None,
                                           with_peers=False, timeout=1, label=None)
                    session = {"members": json.loads(json.dumps(members)), "turns": []}
                    with mock.patch.object(C, "load_session", return_value=session), \
                            mock.patch.object(C, "run_turn") as turn, \
                            mock.patch.object(C, "save_session"), redirect_stdout(io.StringIO()):
                        self.assertEqual(fn(args), C.STATES["DIVERGED"])
                    turn.assert_not_called()
                    self.assertIn("refused: active orchestrator", session["resolution"]["reason"])
                    self.assertEqual(list(session["members"]), list(members))
            inputs, error = C.decision_inputs(
                SimpleNamespace(author=[author("terra")], stop_and_ask=None, mandate_file="x"),
                {"members": json.loads(json.dumps(members)), "turns": []})
            self.assertIsNone(inputs)
            self.assertIn("refused: active orchestrator", error)
        self.orchestrate("example/orchestrator")
        session = {"members": {"astra": dict(voter, history=[])}, "turns": []}
        self.assertIsNone(C.session_author_conflict(session, "example/orchestrator"))

    def test_one_lookup_per_committee_invocation_and_show_stays_offline(self):
        self.orchestrate(lor_id("astra"))
        session = {"name": "s", "phase": "plan", "opened_at": "t", "members": {}, "turns": []}
        for runs in (1, 2):
            with mock.patch.object(C, "load_session", return_value=dict(session)), \
                    mock.patch.object(C, "finish_decision", return_value=1) as finish, \
                    mock.patch.object(sys, "argv", ["committee.py", "tiebreak", "s"]), \
                    self.assertRaises(SystemExit):
                guarded_main(C.main)
            self.assertIn("author unknown", finish.call_args.args[4])
            self.assertEqual(len(self.gets()), runs)
        with mock.patch.object(C, "load_session", return_value=dict(session)), \
                mock.patch.object(sys, "argv", ["committee.py", "show", "s"]), \
                redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            guarded_main(C.main)
        self.assertEqual(len(self.gets()), 2)

    def test_identity_matching_covers_lor_routes_and_resolved_pins(self):
        muse, astra = seats()["muse-wonder"], seats()["astra"]
        self.assertNotEqual(muse["model"], muse["lor_model"])
        self.assertTrue(P.runs_as(muse, muse["lor_model"]))
        resolved = dict(astra, model="gpt-test-resolved", _resolved_from=astra["model"])
        self.assertTrue(P.runs_as(resolved, lor_id("astra")))
        ids = P.orchestrator_identities(lor_id("astra"), [resolved])
        kept, excluded = P.exclude_authors([resolved], set(), ids)
        self.assertEqual((kept, excluded[0]["reason"]), ([], "active orchestrator"))
        self.assertFalse(P.runs_as(seats()["gemini-neon"], lor_id("astra")))
        self.assertEqual(P.orchestrator_identities(None, list(seats().values())), frozenset())

    def test_registry_substitute_must_name_another_seat(self):
        data = json.loads(R.CONFIG.read_text())
        for value in ("no-such-seat", "astra"):
            revs = [dict(r, orchestrator_substitute=value) if r["name"] == "astra" else r
                    for r in data["reviewers"]]
            (self.d / "r.json").write_text(json.dumps(dict(data, reviewers=revs)))
            with mock.patch.object(R, "CONFIG", self.d / "r.json"), \
                    mock.patch("sys.stderr", io.StringIO()) as err, self.assertRaises(SystemExit):
                R.load_reviewers()
            self.assertIn("orchestrator_substitute must be another seat's name", err.getvalue())

    def roster(self, edit):
        data = json.loads(R.CONFIG.read_text())
        edit(data)
        (self.d / "roster.json").write_text(json.dumps(data))
        patch = mock.patch.object(R, "CONFIG", self.d / "roster.json")
        patch.start()
        self.addCleanup(patch.stop)

    def test_unmet_plan_substitution_fills_both_seats_at_quorum_one(self):
        self.orchestrate(lor_id("astra"))
        neon = ("--author", author("gemini-neon"))
        single = ("--quorum", "1", "--allow-single-reviewer", "plan seats on one change")
        report, _ = self.invoke_review(*neon, "--profile", "plan", *single)
        panel = set(report["seat_routes"])
        self.assertEqual((len(panel), panel & {"astra", "gemini-neon"}), (2, set()))
        reserves = set(json.loads(R.CONFIG.read_text())["reserves"]["plan"])
        self.assertEqual(len(panel - {"mythos-5.2"} & reserves), 1)

    def test_unmet_substitution_restores_a_larger_profile_or_refuses(self):
        self.orchestrate(lor_id("astra"))
        neon = ("--author", author("gemini-neon"))
        self.roster(lambda d: d["reserves"].update(deep=["deepseek-v4-pro", "luna"]))
        self.orchestrate("example/orchestrator")  # Lor session, no seat runs as it
        want = set(self.invoke_review("--profile", "deep")[0]["seat_routes"])
        self.assertIn("astra", want)
        self.orchestrate(lor_id("astra"))
        report, _ = self.invoke_review(*neon, "--profile", "deep")
        self.assertEqual(set(report["seat_routes"]), want - {"astra"} | {"deepseek-v4-pro"})
        report, _ = self.invoke_review(*neon, "--author", author("sol"), "--profile", "deep")
        self.assertEqual(set(report["seat_routes"]),
                         want - {"astra", "sol"} | {"deepseek-v4-pro", "luna"})
        # Contrast: with no orchestrator conflict, author exclusion still fills to quorum only.
        self.orchestrate("example/orchestrator")
        report, _ = self.invoke_review("--author", author("sol"), "--profile", "deep")
        self.assertEqual(set(report["seat_routes"]), want - {"sol"})
        self.orchestrate(lor_id("astra"))
        # Exhausted (reserves are authors): refuse, never a shorter panel.
        code, text, calls = self.run_main(R, self.review_argv(
            *neon, "--author", author("deepseek-v4-pro"), "--author", author("luna"),
            "--profile", "deep"))
        self.assertEqual((code, calls), (R.STATES["REVIEW_UNAVAILABLE"], []), text)
        self.assertIn("refusing rather than lowering the panel", text)

    def test_unmet_refusal_without_reserves_does_not_claim_reserves(self):
        self.orchestrate(lor_id("astra"))
        code, text, _ = self.run_main(R, self.review_argv(
            "--author", author("gemini-neon"), "--profile", "deep"))
        self.assertEqual(code, R.STATES["REVIEW_UNAVAILABLE"], text)
        self.assertIn("no profile reserve", text)
        self.assertNotIn("reserves leave", text)
        # Binding only when an orchestrator seat's substitute is ineligible: the same
        # Neon-authored deep review runs in full without an orchestrator conflict.
        self.orchestrate("example/orchestrator")
        (self.d / "gets").unlink()
        self.assertIn("astra", self.invoke_review(
            "--author", author("gemini-neon"), "--profile", "deep")[0]["seat_routes"])

    def test_unmet_refusal_names_only_configured_profiles_and_reserves_still_fill(self):
        self.orchestrate(lor_id("astra"))
        neon = ("--author", author("gemini-neon"))
        # The gate-r3 counterexample: quorum 4 remains, but the intended panel does not.
        code, text, calls = self.run_main(R, self.review_argv(*neon, "--profile", "deep",
                                                              "--quorum", "4"))
        self.assertEqual((code, calls), (R.STATES["REVIEW_UNAVAILABLE"], []), text)
        reason = json.loads(text[:text.rindex("}") + 1])["reason"]
        self.assertIn("refusing rather than lowering the panel", reason)
        self.assertIn("Choose another configured profile (--profile fast or --profile "
                      "standard); it is not guaranteed", reason)
        # Only configured profiles are named, and a plan review has no other profile.
        def edit(data):
            for r in data["reviewers"]:
                r["profiles"] = [x for x in r.get("profiles", []) if x != "fast"]
            data["reserves"]["plan"] = []
        self.roster(edit)
        text = self.run_main(R, self.review_argv(*neon, "--profile", "deep"))[1]
        self.assertIn("(--profile standard);", text)
        self.assertNotIn("--profile fast", text)
        code, text, calls = self.run_main(R, self.review_argv(*neon, plan=True))
        self.assertEqual((code, calls), (R.STATES["REVIEW_UNAVAILABLE"], []), text)
        self.assertIn("No other configured profile applies", text)
        self.assertNotIn("--profile", text)
        # Eligible reserves still seat the full intended panel at quorum 4.
        self.roster(lambda d: d["reserves"].update(deep=["deepseek-v4-pro", "luna"]))
        (self.d / "gets").unlink()
        report, _ = self.invoke_review(*neon, "--profile", "deep", "--quorum", "4")
        self.assertEqual(len(report["seat_routes"]), 5)
        self.assertIn("deepseek-v4-pro", report["seat_routes"])
        self.assertNotIn("astra", report["seat_routes"])

    def astra_reserve(self, profile, primaries, reserves):
        """Roster copy: `primaries` join `profile`, Astra leaves it and `reserves` replace its reserves."""
        def edit(data):
            for r in data["reviewers"]:
                profiles = [x for x in r.get("profiles", []) if x != profile]
                r["profiles"] = profiles + [profile] if r["name"] in primaries else profiles
            data["reserves"][profile] = reserves
        self.roster(edit)

    def selections(self):
        """Capture every panel_selection audit record the CLI builds."""
        seen = []
        real = P.panel_selection
        patch = mock.patch.object(P, "panel_selection", side_effect=lambda *a: seen.append(
            real(*a)) or seen[-1])
        patch.start()
        self.addCleanup(patch.stop)
        return seen

    def test_astra_profile_reserve_is_filled_by_neon_in_order_or_refused(self):
        self.astra_reserve("plan", {"mythos-5.2", "sonnet-5.5"}, ["astra", "terra"])
        sonnet, neon = author("sonnet-5.5"), author("gemini-neon")
        swap = {"name": "astra", "model": seats()["astra"]["model"],
                "reason": "active orchestrator; gemini-neon substitutes"}
        self.orchestrate(lor_id("astra"))
        seen = self.selections()
        report, calls = self.invoke_review("--profile", "plan", "--quorum", "2", "--author", sonnet)
        self.assertEqual(set(report["seat_routes"]), {"mythos-5.2", "gemini-neon"})
        self.assertEqual(report["seat_routes"]["gemini-neon"]["model"], lor_id("gemini-neon"))
        self.assertEqual([(r["name"], r.get("_orchestrator_replaced")) for r in calls
                          if r["name"] != "mythos-5.2"], [("gemini-neon", "astra")])
        self.assertIn(swap, report["excluded"])
        self.assertEqual(seen[-1]["substituted"], ["gemini-neon"])
        # Neon ineligible (author): Astra is excluded and the next reserve, in order, fills.
        report, _ = self.invoke_review("--profile", "plan", "--quorum", "2",
                                       "--author", sonnet, "--author", neon)
        self.assertEqual(set(report["seat_routes"]), {"mythos-5.2", "terra"})
        self.assertIn({"name": "astra", "model": seats()["astra"]["model"],
                       "reason": "active orchestrator"}, report["excluded"])
        # No reverse swap and no change without an Astra orchestrator.
        for model in (lor_id("gemini-neon"), "example/orchestrator"):
            self.orchestrate(model)
            report, _ = self.invoke_review("--profile", "plan", "--quorum", "2", "--author", sonnet)
            self.assertEqual(set(report["seat_routes"]), {"mythos-5.2", "astra"})
        # Sole reserve with Neon ineligible: refuse, never seat Astra or a shorter panel.
        self.astra_reserve("plan", {"mythos-5.2", "sonnet-5.5"}, ["astra"])
        self.orchestrate(lor_id("astra"))
        code, text, calls = self.run_main(R, self.review_argv(
            "--profile", "plan", "--quorum", "2", "--author", sonnet, "--author", neon))
        self.assertEqual((code, calls), (R.STATES["REVIEW_UNAVAILABLE"], []), text)

    def test_sole_astra_reserve_seats_neon_at_quorum_two(self):
        self.astra_reserve("plan", {"mythos-5.2", "sonnet-5.5"}, ["astra"])
        self.orchestrate(lor_id("astra"))
        report, calls = self.invoke_review("--profile", "plan", "--quorum", "2",
                                           "--author", author("sonnet-5.5"))
        self.assertEqual(sorted(r["name"] for r in calls), ["gemini-neon", "mythos-5.2"])
        self.assertEqual(report["seat_routes"]["gemini-neon"]["model"], lor_id("gemini-neon"))
        # Neon alone cannot restore two seats: refuse, and do not claim it substituted.
        code, text, calls = self.run_main(R, self.review_argv(
            "--profile", "plan", "--quorum", "2", "--author", author("sonnet-5.5"),
            "--author", author("mythos-5.2")))
        self.assertEqual((code, calls), (R.STATES["REVIEW_UNAVAILABLE"], []), text)
        self.assertIn('"reason": "active orchestrator"', text)
        self.assertNotIn("gemini-neon substitutes", text)

    def test_reserve_swap_skips_a_substitute_seated_by_name_or_identity(self):
        roster, model = list(seats().values()), lor_id("astra")
        neon = seats()["gemini-neon"]
        twin = dict(neon, name="neon-twin")  # same model under another name
        for seated in ([], [neon], [twin]):
            with self.subTest(seated=[r["name"] for r in seated]):
                got, moved, unmet = P.orchestrator_substitutions(
                    [seats()["astra"], seats()["terra"]], roster, model, set(), seated=seated)
                self.assertEqual([r["name"] for r in got],
                                 ["astra" if seated else "gemini-neon", "terra"])
                self.assertEqual((len(moved), unmet), (0, ["astra"]) if seated else (1, []))

    def test_astra_reserve_never_duplicates_a_seated_neon(self):
        self.astra_reserve("plan", {"mythos-5.2", "sonnet-5.5", "gemini-neon"}, ["astra", "terra"])
        self.orchestrate(lor_id("astra"))
        report, calls = self.invoke_review("--profile", "plan", "--quorum", "3",
                                           "--author", author("sonnet-5.5"))
        self.assertEqual(set(report["seat_routes"]), {"mythos-5.2", "gemini-neon", "terra"})
        self.assertEqual([r["name"] for r in calls].count("gemini-neon"), 1)
        self.assertIn({"name": "astra", "model": seats()["astra"]["model"],
                       "reason": "active orchestrator"}, report["excluded"])

    def test_committee_astra_reserve_is_filled_by_neon_without_duplicates(self):
        self.astra_reserve("committee", {"deepseek-v4-pro", "sonnet-5.5"}, ["astra", "terra"])
        model, deepseek = lor_id("astra"), author("deepseek-v4-pro")
        audit = {}
        got = C.pick_members([], [deepseek], "committee", audit=audit, model=model)
        self.assertEqual([(r["name"], r.get("_orchestrator_replaced")) for r in got],
                         [("sonnet-5.5", None), ("gemini-neon", "astra")])
        self.assertEqual(audit["substituted"], ["gemini-neon"])
        self.assertIn({"name": "astra", "model": seats()["astra"]["model"],
                       "reason": "active orchestrator; gemini-neon substitutes"}, audit["excluded"])
        got = C.pick_members([], [deepseek, author("gemini-neon")], "committee", model=model)
        self.assertEqual([r["name"] for r in got], ["sonnet-5.5", "terra"])
        self.assertEqual([r["name"] for r in C.pick_members(
            [], [deepseek], "committee", model="example/orchestrator")], ["sonnet-5.5", "astra"])
        self.astra_reserve("committee", {"deepseek-v4-pro", "sonnet-5.5", "gemini-neon"},
                           ["astra", "terra"])
        audit = {}
        got = [r["name"] for r in C.pick_members([], [deepseek], "committee", audit=audit,
                                                 model=model)]
        self.assertEqual((got.count("gemini-neon"), "astra" in got, got[-1]), (1, False, "terra"))
        self.assertIn({"name": "astra", "model": seats()["astra"]["model"],
                       "reason": "active orchestrator"}, audit["excluded"])

    def test_reserve_swap_passed_over_by_contrast_is_audited_as_exclusion_only(self):
        self.astra_reserve("committee", {"deepseek-v4-pro", "sonnet-5.5"}, ["astra", "terra"])
        audit = {}
        got = C.pick_members([], [author("sonnet-5.5")], "committee", audit=audit,
                             model=lor_id("astra"))
        self.assertEqual([r["name"] for r in got], ["deepseek-v4-pro", "terra"])
        self.assertEqual(audit["substituted"], ["terra"])
        self.assertIn({"name": "astra", "model": seats()["astra"]["model"],
                       "reason": "active orchestrator"}, audit["excluded"])

    def test_tiebreak_astra_reserve_behind_another_primary_seats_neon(self):
        def edit(data):
            for r in data["reviewers"]:
                if r["name"] in ("astra-tiebreak", "sol-tiebreak"):
                    r["enabled"] = r["name"] == "sol-tiebreak"
            data["reserves"]["tiebreak"] = ["astra", "mythos-5.2"]
        self.roster(edit)
        self.orchestrate(lor_id("astra"))
        chosen, session, _ = self.tiebreak(["sol"])
        self.assertEqual(chosen, "gemini-neon")
        selection = session["tiebreak_selection"]
        self.assertEqual(selection["substituted"], ["gemini-neon"])
        self.assertIn({"name": "astra", "model": seats()["astra"]["model"],
                       "reason": "active orchestrator; gemini-neon substitutes"},
                      selection["excluded"])
        chosen, session, _ = self.tiebreak(["sol"], ("gemini-neon",))
        self.assertEqual(chosen, "mythos-5.2")
        self.assertIn({"name": "astra", "model": seats()["astra"]["model"],
                       "reason": "active orchestrator"}, session["tiebreak_selection"]["excluded"])

    def test_audit_keeps_the_primary_swap_when_a_reserve_also_fills(self):
        self.orchestrate(lor_id("astra"))
        audit = {}
        got = C.pick_members([], [author("mythos-5.2")], "plan", audit=audit, model=lor_id("astra"))
        names = [r["name"] for r in got]
        self.assertIn("gemini-neon", names)
        self.assertEqual(audit["substituted"], [n for n in names if n != "mythos-5.2"
                                                and n in audit["substituted"]])
        self.assertEqual(sorted(audit["substituted"]), sorted(set(names) - {"mythos-5.2"}))
        self.assertEqual(len(audit["substituted"]), len(set(audit["substituted"])))

    def test_review_audit_keeps_the_primary_swap_when_a_reserve_also_fills(self):
        self.orchestrate(lor_id("astra"))
        seen = self.selections()
        report, _ = self.invoke_review("--author", author("mythos-5.2"), plan=True)
        panel = set(report["seat_routes"])
        self.assertIn("gemini-neon", panel)
        self.assertEqual(sorted(seen[-1]["substituted"]), sorted(panel))
        self.assertEqual(len(seen[-1]["substituted"]), len(panel))

    def test_lookup_rejects_non_json_constants(self):
        good = json.dumps({"session_id": "parent",
                           "agent": {"llm": {"canonical_model_id": lor_id("astra")}}})
        for token in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(token=token):
                (self.d / "session").write_text(good[:-1] + f', "m": {token}, "s": "{SECRET}"}}')
                model, why = L.lor_orchestrator_model()
                self.assertIsNone(model)
                self.assertIn("malformed", why)
                self.assertNotIn(SECRET, why)
        (self.d / "session").write_text(good[:-1] + ', "m": 1.5e3}')
        self.assertEqual(L.lor_orchestrator_model(), (lor_id("astra"), None))

    def test_plan_seat_with_unknown_maker_is_refused_even_with_an_orchestrator(self):
        def unknown(data):
            for r in data["reviewers"]:
                if r["name"] == "mythos-5.2":
                    r["model"] = "not a model"
        self.roster(unknown)
        for model in (lor_id("astra"), "example/orchestrator"):
            with self.subTest(model=model):
                self.orchestrate(model)
                code, text, calls = self.run_main(R, self.review_argv(plan=True))
                self.assertEqual((code, calls), (4, []), text)
                self.assertIn("derivable model maker", text)


if __name__ == "__main__":
    unittest.main()
