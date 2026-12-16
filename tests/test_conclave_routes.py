"""Offline tests for brood-conclave's mixed seat routing (routes.py).

Synthetic catalogs and model ids only; fake `claude`, `codex` and `lor`
executables run as real processes. Nothing here calls a provider.

    python3 -m unittest tests.test_conclave_routes
"""

import contextlib
import functools
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_conclave_subscriptions import calls, fake_env
from tests.watchdog_guard import guarded_main

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "brood-conclave" / "scripts"))

import conclave as C  # noqa: E402
import routes as R  # noqa: E402

SEATS = ["openai", "google", "anthropic", "meta"]
EFFORTS = ["low", "medium", "high", "xhigh"]
HEADLINE, LISTED, NEWER = "gpt-9.3-astra", "gpt-9.2-astra", "gpt-9.4-astra"

FAKE_LOR = r'''#!%(python)s
import json, sys
from pathlib import Path
args = sys.argv[1:]
with open(%(log)r, "a") as handle:
    handle.write(json.dumps(args) + "\n")
if args[:2] == ["model", "list"]:
    print(json.dumps({"models": []}))
elif args[:2] == ["session", "start"]:
    print(json.dumps({"session_id": "s-" + args[args.index("--canonical-model-id") + 1]}))
elif args[:2] == ["session", "inspect"]:
    text = "A fake Lor answer. " * 12 + '\n```json\n{"bottom_line": "x", "vote": "approve"}\n```\n'
    for event in ({"message": {"role": "MESSAGE_ROLE_USER", "content": [{"text": "t"}]}},
                  {"model_response_id": "r1", "message": {
                      "role": "MESSAGE_ROLE_ASSISTANT", "content": [{"text": text}]}},
                  {"finish": {"reason": "FINISH_REASON_STOP"}}):
        print(json.dumps({"event": event}))
'''


def row(ident, days):
    return {"id": ident, "name": ident, "created": 1790000000 + days * 86400,
            "pricing": {"completion": "0.00002"},
            "architecture": {"output_modalities": ["text"]},
            "reasoning": {"supported_efforts": EFFORTS}}


CATALOG = [row("openai/" + HEADLINE, 30), row("openai/" + LISTED, 10),
           row("openai/gpt-9-sol", 5), row("anthropic/claude-opus-9.5", 20),
           row("google/gemini-9-argon", 20), row("meta/muse-wonder-9", 20)]


def route(harness, model, **extra):
    return dict({"harness": harness, "model": model, "supported": EFFORTS,
                 "effort": "high"}, **extra)


def lor(catalog_id):
    return route("lor", catalog_id, catalog_id=catalog_id, candidates=[catalog_id])


def seat(model, *routes, skipped=()):
    return {"model": model, "name": model, "status": "OK", "why": "test",
            "routes": list(routes), "skipped": list(skipped)}


def roster(schema=2, **over):
    seats = {
        "openai": seat("openai/" + LISTED, route("codex", LISTED),
                       route("pi", "openrouter/openai/%s:online" % LISTED), lor("openai/" + LISTED)),
        "google": seat("google/gemini-9-argon", route("agy", "gemini-9-argon-high"),
                       route("pi", "openrouter/google/gemini-9-argon:online"),
                       lor("google/gemini-9-argon")),
        "anthropic": seat("anthropic/claude-opus-9.5", route("claude", "claude-opus-9-5"),
                          route("opencode-direct", "anthropic/claude-opus-9-5"),
                          lor("anthropic/claude-opus-9.5")),
        "meta": seat("meta/muse-wonder-9", route("pi", "openrouter/meta/muse-wonder-9:online"),
                     lor("meta/muse-wonder-9"))}
    seats.update(over)
    return {"schema": schema, "resolved_at": C.utc_now(), "effort": "high", "seats": seats}


def run(argv):
    out, code = io.StringIO(), None
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        try:
            guarded_main(functools.partial(C.main, [str(a) for a in argv]))
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue()


class Temp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        self.state = self.root / "state" / "brood-conclave"
        self.state.mkdir(parents=True)


class Resolve(Temp):
    """resolve() picks the codex seat's model from codex's live inventory."""

    def resolve(self, listed, installed=("claude", "codex", "lor", "pi")):
        native = {"codex": {n: EFFORTS for n in listed}, "agy": [], "opencode": set(), "lor": []}
        env = {"XDG_STATE_HOME": str(self.root / "state"), "LOR_SESSION_ID": "synthetic"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(C, "fetch_catalog", return_value=CATALOG), \
                mock.patch.object(C, "native_catalogs", return_value=native), \
                mock.patch.object(C.shutil, "which",
                                  lambda n: "/x/" + n if n in installed else None):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                result = C.resolve()
            picked = {k: C.select_route(k, s, "high")[0] for k, s in result["seats"].items()}
        return result["seats"], picked, out.getvalue()

    def test_inventory_model_wins_over_the_openrouter_headline(self):
        cases = [  # codex inventory -> (seat model, codex route model or None)
            ([LISTED, "gpt-9.1-astra", "gpt-9-sol"], LISTED, LISTED),
            ([NEWER, LISTED], NEWER, NEWER),
            ([HEADLINE, LISTED], HEADLINE, HEADLINE),  # positive control: no switch
            (["gpt-9-sol"], HEADLINE, None),
            ([], HEADLINE, None)]
        for listed, model, codex in cases:
            with self.subTest(listed=listed):
                seats, picked, out = self.resolve(listed)
                openai = seats["openai"]
                self.assertEqual(openai["model"], "openai/" + model)
                routes = {r["harness"]: r for r in openai["routes"]}
                if model != NEWER:  # a native-only model has no OpenRouter pi route
                    self.assertIn("pi", routes)  # planned for explicit --route only
                self.assertEqual(routes.get("codex", {}).get("model"), codex)
                # Lor keeps the flagship it serves; only codex takes the subscription pick.
                self.assertEqual(routes["lor"]["catalog_id"],  # NEWER is a native upgrade
                                 "openai/" + (NEWER if model == NEWER else HEADLINE))
                if codex:
                    self.assertEqual((picked["openai"]["harness"], picked["openai"]["model"],
                                      picked["openai"]["effort"]), ("codex", codex, "high"))
                else:  # no qualifying CLI model: unavailable, never pi or lor
                    self.assertIsNone(picked["openai"])
                    self.assertIn("UNAVAILABLE: codex: ", out)
                # The flagship stays recorded for an off-session --lor synthesis.
                self.assertEqual(openai["headline"], "openai/" + HEADLINE if model == LISTED else None)
                if model == LISTED:
                    self.assertEqual(openai["status"], "SUBSCRIPTION")
                    self.assertIn(HEADLINE, openai["why"])
                self.assertEqual({k: picked[k]["harness"] for k in ("anthropic", "google", "meta")},
                                 {"anthropic": "claude", "google": "lor", "meta": "lor"})
                self.assertEqual(picked["anthropic"]["model"], "claude-opus-9-5")

    def test_missing_cli_is_explicit(self):
        seats, picked, out = self.resolve([LISTED], installed=("lor", "pi"))
        self.assertEqual((picked["openai"], picked["anthropic"]), (None, None))
        skipped = {s["harness"]: s["reason"] for s in seats["openai"]["skipped"]}
        self.assertEqual(skipped["codex"], "codex is not installed")
        self.assertIn("UNAVAILABLE: claude: claude is not installed", out)


class Policy(Temp):
    """select_route: one route per seat, by mode, never a paid fallback."""

    def pick(self, key, mode, prefer=None, session=True, seat_=None):
        env = {"XDG_STATE_HOME": str(self.root / "state")}
        if session:
            env["LOR_SESSION_ID"] = "synthetic"
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(C.shutil, "which", lambda n: "/x/" + n):
            if not session:
                os.environ.pop("LOR_SESSION_ID", None)
            return C.select_route(key, seat_ or roster()["seats"][key], "high", mode, prefer)

    def test_each_mode_picks_one_route(self):
        want = {R.MIXED: ["codex", "lor", "claude", "lor"], R.NO_LOR: ["codex", "agy", "claude", None],
                R.ALL_LOR: ["lor"] * 4}
        for mode, harnesses in want.items():
            self.assertEqual([(self.pick(k, mode)[0] or {}).get("harness") for k in SEATS],
                             harnesses, mode)
        self.assertEqual(self.pick("openai", R.MIXED, prefer="pi")[0]["harness"], "pi")
        self.assertEqual(self.pick("anthropic", R.ALL_LOR, prefer="claude")[0]["harness"], "claude")

    def test_subscription_seat_without_its_cli_route_is_unavailable_in_every_mode(self):
        paid_only = seat("openai/" + HEADLINE, route("pi", "p"), route("opencode", "o"),
                         lor("openai/" + HEADLINE),
                         skipped=[{"harness": "codex", "reason": "not in inventory"}])
        for mode in (R.MIXED, R.NO_LOR):
            got, why = self.pick("openai", mode, seat_=paid_only)
            self.assertIsNone(got, mode)
            self.assertIn("codex: not in inventory", why)

    def test_no_lor_never_runs_a_paid_route_implicitly(self):
        no_agy = seat("google/gemini-9-argon", route("pi", "p"), route("opencode", "o"),
                      lor("google/gemini-9-argon"),
                      skipped=[{"harness": "agy", "reason": "agy is not installed"}])
        got, why = self.pick("google", R.NO_LOR, seat_=no_agy)
        self.assertIsNone(got)
        self.assertIn("agy: agy is not installed", why)
        got, why = self.pick("meta", R.NO_LOR)
        self.assertIsNone(got)
        self.assertIn("paid API routes run only with --route", why)
        self.assertEqual(self.pick("meta", R.NO_LOR, prefer="pi")[0]["harness"], "pi")  # explicit
        # A doctor-failed agy is still the one route: attempted, never swapped for pi.
        agy = route("agy", "gemini-9-argon-high")
        (self.state / "doctor.json").write_text(json.dumps({"routes": {C.route_key(agy): {
            "ok": False, "at": C.utc_now()}}}))
        self.assertEqual(self.pick("google", R.NO_LOR)[0]["harness"], "agy")

    def test_lor_route_synthesized_off_session_uses_the_flagship(self):
        cached = dict(seat("openai/" + LISTED, route("codex", LISTED)), headline="openai/" + HEADLINE)
        with mock.patch.object(C, "lor_models", return_value=[]):
            got, _ = self.pick("openai", R.ALL_LOR, seat_=cached)
        self.assertEqual((got["harness"], got["catalog_id"]), ("lor", "openai/" + HEADLINE))

    def test_lor_families_need_a_lor_session(self):
        for mode in (R.MIXED, R.ALL_LOR):
            got, why = self.pick("google", mode, session=False)
            self.assertIsNone(got)
            self.assertIn("LOR_SESSION_ID", why)
        self.assertEqual(self.pick("anthropic", R.MIXED, session=False)[0]["harness"], "claude")

    def test_seat_unknown_to_families_json_keeps_a_non_paid_default(self):
        s1, s2 = seat("x/a", route("codex", "a")), seat("x/b", route("agy", "b"), route("pi", "b"))
        self.assertEqual(self.pick("s1", R.MIXED, seat_=s1)[0]["harness"], "codex")
        self.assertIsNone(self.pick("s2", R.MIXED, seat_=s2)[0])
        self.assertEqual(self.pick("s2", R.NO_LOR, seat_=s2)[0]["harness"], "agy")


class Cli(Temp):
    """Real offline CLI wiring: new, round, ratify and doctor."""

    def setUp(self):
        super().setUp()
        self.env(session=True)
        (self.state / "roster.json").write_text(json.dumps(roster()))
        (self.root / "brief.md").write_text("Pick A or B.")
        self.board = self.root / "board"
        for patcher in (mock.patch.object(C, "fetch_catalog", side_effect=AssertionError("net")),
                        mock.patch.object(C, "LOR_POLL_SECONDS", 0)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def env(self, session=True):
        env = fake_env(self.root, **({"LOR_SESSION_ID": "synthetic"} if session else {}))
        script = self.root / "bin" / "lor"
        script.write_text(FAKE_LOR % {"python": sys.executable, "log": str(self.root / "lor.jsonl")})
        script.chmod(0o755)
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def lor_starts(self):
        path = self.root / "lor.jsonl"
        rows = [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
        return sorted(a[a.index("--canonical-model-id") + 1] for a in rows if a[:2] == ["session", "start"])

    def metas(self, sub="r0"):
        return {s: json.loads((self.board / sub / (s + ".meta.json")).read_text()) for s in SEATS}

    def new(self, *extra):
        code, out = run(["new", self.board, "--brief", self.root / "brief.md"] + list(extra))
        self.assertIsNone(code, out)
        self.assertEqual(json.loads((self.board / "board.json").read_text())["seats"], SEATS)
        return out

    def test_mixed_round_and_ratify_record_actual_model_and_harness(self):
        self.new()
        self.assertEqual(json.loads((self.board / "board.json").read_text())["routing"], "mixed")
        code, out = run(["round", self.board, "0"])
        self.assertIsNone(code, out)
        (self.board / "statement.md").write_text("We agree on A.")
        code, out = run(["ratify", self.board])
        self.assertIsNone(code, out)
        want = {"openai": ("codex", LISTED, "openai/" + LISTED),
                "anthropic": ("claude", "claude-opus-9-5", "anthropic/claude-opus-9.5"),
                "google": ("lor", "google/gemini-9-argon", "google/gemini-9-argon"),
                "meta": ("lor", "meta/muse-wonder-9", "meta/muse-wonder-9")}
        for sub in ("r0", "votes/p1"):
            metas = self.metas(sub)
            self.assertEqual({s: (m["harness"], m["route_model"], m["model"]) for s, m in metas.items()},
                             want, sub)
            self.assertTrue(all(m["effort"] == "high" and m["routing"]["mode"] == "mixed"
                                and len(m["attempts"]) == 1 for m in metas.values()))
        argv = {c["kind"]: c["argv"] for c in calls(self.root) if c["call"] == "run"}
        self.assertEqual(argv["codex"][argv["codex"].index("-m") + 1], LISTED)
        self.assertEqual(argv["claude"][argv["claude"].index("--model") + 1], "claude-opus-9-5")
        self.assertEqual(self.lor_starts(), ["google/gemini-9-argon"] * 2 + ["meta/muse-wonder-9"] * 2)
        self.assertIn("| approve |", (self.board / "votes" / "p1" / "tally.md").read_text())

    def test_subscription_failure_never_launches_lor_or_paid(self):
        self.new()
        (self.root / "log" / "auth_rc1").write_text("")  # both logins refused
        code, out = run(["round", self.board, "0"])
        self.assertEqual(code, 1, out)
        metas = self.metas()
        for key in ("openai", "anthropic"):
            self.assertTrue(metas[key]["failed"])
            self.assertEqual([a["harness"] for a in metas[key]["attempts"]],
                             ["codex" if key == "openai" else "claude"])
            self.assertIn("subscription unavailable", metas[key]["attempts"][0]["detail"])
            # The attempted route is recorded at top level, as on a success.
            self.assertEqual((metas[key]["harness"], metas[key]["route_model"], metas[key]["effort"]),
                             ("codex", LISTED, "high") if key == "openai" else
                             ("claude", "claude-opus-9-5", "high"))
        self.assertEqual(self.lor_starts(), ["google/gemini-9-argon", "meta/muse-wonder-9"])

    def test_no_lor_session_reports_lor_seats_unavailable(self):
        self.env(session=False)
        out = self.new()
        self.assertIn("google     UNAVAILABLE: lor: not inside a Lor session", out)
        code, out = run(["round", self.board, "0"])
        self.assertEqual(code, 1, out)
        metas = self.metas()
        self.assertEqual({k: m.get("harness") for k, m in metas.items()},
                         {"openai": "codex", "anthropic": "claude", "google": None, "meta": None})
        self.assertIn("LOR_SESSION_ID", metas["meta"]["unavailable"])
        self.assertEqual(metas["meta"]["attempts"], [])
        self.assertNotIn("harness", metas["meta"])
        self.assertFalse((self.root / "lor.jsonl").exists())
        # --lor needs a Lor session only for seats that still route to Lor.
        (self.board / "statement.md").write_text("We agree on A.")
        for cmd, ran in ((["round", self.board, "0", "--force"], None),
                         (["ratify", self.board], 3)):  # 3: other seats have not voted
            code, out = run(cmd + ["--seats", "openai", "--lor", "--route", "openai=codex"])
            self.assertEqual(code, ran, out)
            self.assertEqual(run(cmd + ["--seats", "openai", "--lor"])[0], 2)
        self.assertEqual(json.loads((self.board / "votes" / "p1" / "openai.meta.json").read_text())
                         ["harness"], "codex")
        self.assertFalse((self.root / "lor.jsonl").exists())

    def test_explicit_overrides_apply_to_one_command_only(self):
        self.new("--lor")
        self.assertIsNone(run(["round", self.board, "0", "--lor"])[0])
        self.assertEqual({m["harness"] for m in self.metas().values()}, {"lor"})
        self.assertIsNone(run(["round", self.board, "0", "--force", "--seats", "anthropic"])[0])
        self.assertEqual(self.metas()["anthropic"]["harness"], "claude")
        argv = ["round", self.board, "0", "--force", "--seats", "anthropic", "--route", "anthropic=lor"]
        self.assertIsNone(run(argv)[0])
        self.assertEqual(self.metas()["anthropic"]["harness"], "lor")

    def test_cache_only_legacy_roster_never_falls_back_to_a_paid_route(self):
        legacy = roster(schema=1, openai=seat(
            "openai/" + HEADLINE, route("pi", "openrouter/openai/%s:online" % HEADLINE),
            skipped=[{"harness": "codex", "reason": "%s is not in the codex catalog" % HEADLINE}]))
        (self.state / "roster.json").write_text(json.dumps(legacy))
        out = self.new()
        self.assertIn("openai     UNAVAILABLE: codex: %s is not in the codex catalog" % HEADLINE, out)
        self.assertEqual(run(["round", self.board, "0", "--seats", "openai"])[0], 1)
        meta = json.loads((self.board / "r0" / "openai.meta.json").read_text())
        self.assertEqual((meta["failed"], meta["attempts"]), (True, []))
        self.assertEqual([c for c in calls(self.root) if c["call"] == "run"], [])

    def test_family_without_a_model_keeps_its_seat_and_exports(self):
        none = {"status": "NONE", "why": "nothing listed", "routes": [], "skipped": []}
        (self.state / "roster.json").write_text(json.dumps(roster(meta=none)))
        self.assertIn("meta       UNAVAILABLE: no model of this family is listed", self.new())
        self.assertEqual(run(["round", self.board, "0", "--seats", "meta"])[0], 1)
        meta = json.loads((self.board / "r0" / "meta.meta.json").read_text())
        self.assertIn("nothing listed", meta["unavailable"])
        self.assertIsNone(run(["export", self.board])[0])

    def test_legacy_boards_route_mixed_or_keep_their_no_lor_constraint(self):
        self.new()
        meta_path = self.board / "board.json"
        meta = json.loads(meta_path.read_text())
        meta.pop("routing")
        for legacy, lines in ((True, ["codex --search", "lor session", "claude -p", "lor session"]),
                              (False, ["codex --search", "agy --model", "claude -p",
                                       "UNAVAILABLE: no route"])):
            meta_path.write_text(json.dumps(dict(meta, lor=legacy)))
            code, out = run(["round", self.board, "0", "--dry-run"])
            self.assertIsNone(code, out)
            for key, line in zip(SEATS, lines):
                self.assertIn("  %-10s %s" % (key, line), out, legacy)

    def test_no_lor_board_never_launches_paid_pi_for_google(self):
        pi = self.root / "bin" / "pi"
        pi.write_text("#!/bin/sh\necho ran >> %s\nexit 0\n" % (self.root / "pi.log"))
        pi.chmod(0o755)
        no_agy = seat("google/gemini-9-argon", route("pi", "openrouter/google/gemini-9-argon:online"),
                      lor("google/gemini-9-argon"),
                      skipped=[{"harness": "agy", "reason": "agy is not installed"}])
        (self.state / "roster.json").write_text(json.dumps(roster(google=no_agy)))
        self.assertIn("google     UNAVAILABLE: agy: agy is not installed", self.new("--no-lor"))
        self.assertEqual(run(["round", self.board, "0", "--seats", "google,meta"])[0], 1)
        for key in ("google", "meta"):
            meta = json.loads((self.board / "r0" / (key + ".meta.json")).read_text())
            self.assertEqual((meta["failed"], meta["attempts"]), (True, []), key)
        self.assertFalse((self.root / "pi.log").exists())
        self.assertFalse((self.root / "lor.jsonl").exists())
        code, out = run(["round", self.board, "0", "--force", "--seats", "google", "--route",
                         "google=pi", "--dry-run"])  # positive control: explicit opt-in
        self.assertIn("  google     pi --print", out)

    def test_lor_flagship_and_codex_pick_stay_separate(self):
        native = {"codex": {LISTED: EFFORTS}, "agy": [], "opencode": set(),
                  "lor": ["openai/" + HEADLINE, "google/gemini-9-argon"]}
        with mock.patch.object(C, "fetch_catalog", return_value=CATALOG), \
                mock.patch.object(C, "native_catalogs", return_value=native):
            out = self.new("--lor", "--resolve")
        self.assertIn("openai=openai/" + HEADLINE, out)
        self.assertIsNone(run(["round", self.board, "0", "--lor", "--seats", "openai"])[0])
        self.assertEqual(self.lor_starts(), ["openai/" + HEADLINE])
        meta = json.loads((self.board / "r0" / "openai.meta.json").read_text())
        self.assertEqual((meta["harness"], meta["route_model"], meta["model"]),
                         ("lor", "openai/" + HEADLINE, "openai/" + HEADLINE))
        self.assertIsNone(run(["round", self.board, "0", "--force", "--seats", "openai"])[0])
        meta = json.loads((self.board / "r0" / "openai.meta.json").read_text())
        self.assertEqual((meta["harness"], meta["route_model"], meta["model"]),
                         ("codex", LISTED, "openai/" + LISTED))
        self.assertEqual(self.lor_starts(), ["openai/" + HEADLINE])

    def test_doctor_probes_the_one_route_each_seat_runs(self):
        probed = []

        def probe(route, *args, **kwargs):
            probed.append(route["harness"])
            return True, "TAG v9.9.9 URL https://example.invalid", "", 0
        for session, code, want in ((True, None, ["claude", "codex", "lor", "lor"]),
                                    (False, 3, ["claude", "codex"])):
            self.env(session=session)
            del probed[:]
            tags = io.BytesIO(json.dumps([{"tag_name": "v9.9.9"}]).encode())
            with mock.patch.object(C.urllib.request, "urlopen", return_value=tags), \
                    mock.patch.object(C, "run_route", side_effect=probe):
                got, out = run(["doctor"])
            self.assertEqual((got, sorted(probed)), (code, want), out)
        self.assertIn("meta       UNAVAILABLE: lor: not inside a Lor session", out)
        self.assertIn("NO WORKING ROUTE: google, meta", out)


if __name__ == "__main__":
    guarded_main(unittest.main)
