"""Effective reasoning effort after the 2026-12-14 owner quota reduction.

Review-gate seats and new conclave boards default to high. A board keeps the
effort it was created with, an explicit --effort still wins, and a roster
cached under the old xhigh default never decides a new board's effort.
Everything runs offline against synthetic fixtures in temporary directories.

    python3 -m unittest tests.test_conclave_effort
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

from tests.watchdog_guard import guarded_main

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "brood-review-gate" / "scripts"))
sys.path.insert(0, str(ROOT / "skills" / "brood-conclave" / "scripts"))

import committee  # noqa: E402
import conclave as C  # noqa: E402
import review as R  # noqa: E402
import review_lor as L  # noqa: E402

# The enabled seats that ran at xhigh before 2026-12-14.
LOWERED = ("terra", "astra", "sol", "astra-tiebreak", "mythos-5.2", "kimi-k3",
           "fern-0.1")
ANTHROPIC_SEAT = "anthropic/claude-opus-5.5"


class ReviewGateEffort(unittest.TestCase):
    def setUp(self):
        self.roster = {r["name"]: r for r in R.load_reviewers()}

    def test_lowered_seats_run_high_and_keep_their_recorded_probes(self):
        self.assertEqual(sorted(n for n, r in self.roster.items()
                                if r.get("enabled", True)
                                and r.get("effort") == "xhigh"), [])
        for name in LOWERED:
            seat = self.roster[name]
            with self.subTest(seat=name):
                self.assertIs(seat["enabled"], True)
                self.assertEqual(seat["effort"], "high")
                self.assertEqual(seat["max_output_tokens"], 128000)
                # Archived evidence stays as it was run.
                self.assertEqual(seat["_max_output_tokens_accepted"]["effort"],
                                 "xhigh")
        # Disabled seats, max, null and existing high seats are untouched.
        self.assertEqual(
            {n: r["effort"] for n, r in self.roster.items()
             if n not in LOWERED},
            {"deepseek-v4-pro": None, "luna": "max", "kimi-k2.7-code": None,
             "sonnet-5.5": "high", "sol-tiebreak": "xhigh",
             "gemini-argon": "xhigh", "gemini-neon": "high",
             "haiku-5.5": "high", "muse-wonder": "high"})

    def test_tiebreak_seat_request_carries_high(self):
        seat = committee.tiebreaker()[0]
        self.assertEqual(seat["name"], "astra-tiebreak")
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}), \
                mock.patch.object(R, "_post", return_value=(
                    None, "transport stopped")) as post:
            R.call_openai(seat, "probe", 1)
        self.assertEqual(post.call_args.args[1]["reasoning"],
                         {"effort": "high"})

    def test_lor_routed_seats_start_their_subagent_at_high(self):
        stopped = (1, "", "stopped by test", None)
        for name in ("fern-0.1", "astra", "kimi-k3"):
            with self.subTest(seat=name), \
                    mock.patch.dict(os.environ, {"LOR_SESSION_ID": "parent",
                                                 "HANIG_REVIEW_NO_LOR": "",
                                                 "BROOD_REVIEW_NO_LOR": ""}), \
                    mock.patch.object(L, "_lor_bin", return_value="/x/lor"), \
                    mock.patch.object(L, "_run", return_value=stopped) as run:
                _response, error = L.lor_messages(
                    self.roster[name], [{"role": "user", "content": "ping"}],
                    "system", 5)
                self.assertIn("stopped by test", error)
                cmd = run.call_args_list[0].args[0]
                self.assertEqual(cmd[cmd.index("--effort") + 1], "high")


class ConclaveEffort(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tmp = self.root = Path(self.tmp.name)
        (tmp / "bin").mkdir()
        for tool in ("claude", "lor"):
            fake = tmp / "bin" / tool
            fake.write_text("#!/bin/sh\nexit 1\n")
            fake.chmod(0o755)
        (tmp / "brief.md").write_text("Pick A or B.")
        self.state = tmp / "state" / "brood-conclave"
        env = {"PATH": "%s:/usr/bin:/bin" % (tmp / "bin"),
               "XDG_STATE_HOME": str(tmp / "state")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("CONCLAVE_LOR", "LOR_SESSION_ID"):
            os.environ.pop(name, None)

    def main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            guarded_main(functools.partial(C.main, [str(a) for a in argv]))
        return out.getvalue()

    def stale_roster(self, effort="xhigh"):
        """A roster resolved under the old default and still fresh."""
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "roster.json").write_text(json.dumps({
            "schema": 1, "resolved_at": C.utc_now(), "effort": effort,
            "seats": {"anthropic": {
                "model": ANTHROPIC_SEAT, "name": "Claude Opus 5.5",
                "status": "OK", "routes": [{
                    "harness": "claude", "model": "claude-opus-5-5",
                    "supported": ["high", "xhigh", "max"],
                    "effort": effort}]}}}))

    def new(self, name, *flags):
        board = self.root / name
        self.main("new", board, "--brief", self.root / "brief.md", *flags)
        return board

    def board_effort(self, board):
        meta = json.loads((board / "board.json").read_text())
        roster = json.loads((board / "roster.json").read_text())
        return meta["effort"], sorted(
            r["effort"] for r in roster["seats"]["anthropic"]["routes"])

    def dry_run_effort(self, board, *flags):
        out = self.main("round", board, "0", "--dry-run", *flags)
        words = out.split()
        return words[words.index("--effort") + 1]

    def test_default_comes_from_families_json(self):
        self.assertEqual(C.DEFAULT_EFFORT, "high")
        self.assertEqual(C.default_effort(), "high")
        self.assertEqual(C.default_effort({}), "high")
        self.assertEqual(C.default_effort({"effort": "xhigh"}), "xhigh")
        with contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit):
            C.default_effort({"effort": "extreme"})

    def test_resolve_records_high(self):
        catalog = [{"id": ANTHROPIC_SEAT, "name": ANTHROPIC_SEAT,
                    "created": 1790000000,
                    "pricing": {"completion": "0.000025"},
                    "architecture": {"output_modalities": ["text"]},
                    "reasoning": {"supported_efforts": [
                        "low", "medium", "high", "xhigh", "max"]}}]
        native = {"codex": {}, "agy": [], "opencode": set(), "lor": []}
        self.stale_roster()
        with mock.patch.object(C, "fetch_catalog", return_value=catalog), \
                mock.patch.object(C, "native_catalogs", return_value=native):
            self.main("resolve", "--no-lor")
        roster = json.loads((self.state / "roster.json").read_text())
        self.assertEqual(roster["effort"], "high")
        routes = roster["seats"]["anthropic"]["routes"]
        self.assertEqual([(r["harness"], r["effort"]) for r in routes],
                         [("claude", "high")])

    def test_stale_roster_cannot_make_a_new_board_xhigh(self):
        self.stale_roster()
        board = self.new("board", "--no-lor")
        self.assertEqual(self.board_effort(board), ("high", ["high"]))
        self.assertEqual(self.dry_run_effort(board), "high")

    def test_explicit_xhigh_is_kept(self):
        self.stale_roster(effort="high")
        board = self.new("board", "--no-lor", "--effort", "xhigh")
        self.assertEqual(self.board_effort(board), ("xhigh", ["xhigh"]))
        self.assertEqual(self.dry_run_effort(board), "xhigh")

    def test_board_created_at_xhigh_stays_pinned_and_cli_high_overrides(self):
        self.stale_roster()
        board = self.new("board", "--no-lor")
        # Rewrite it as a board created before the change.
        meta = json.loads((board / "board.json").read_text())
        (board / "board.json").write_text(json.dumps(dict(meta,
                                                          effort="xhigh")))
        self.assertEqual(self.dry_run_effort(board), "xhigh")
        self.assertEqual(self.dry_run_effort(board, "--effort", "high"),
                         "high")
        self.assertEqual(json.loads((board / "board.json").read_text())
                         ["effort"], "xhigh")

    def test_lor_board_from_stale_roster_synthesizes_a_high_lor_route(self):
        os.environ["LOR_SESSION_ID"] = "parent"
        self.stale_roster()
        board = self.new("board")
        roster = json.loads((board / "roster.json").read_text())
        lor = [r for r in roster["seats"]["anthropic"]["routes"]
               if r["harness"] == "lor"]
        self.assertEqual([r["effort"] for r in lor], ["high"])
        self.assertEqual(self.dry_run_effort(board), "high")

    def test_doctor_probes_a_stale_roster_at_the_new_board_default(self):
        self.stale_roster()
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(
            [{"tag_name": "v9.9.9"}]).encode()
        probed = []

        def run_route(route, *args, **kwargs):
            probed.append((route["harness"], route["effort"]))
            return True, "TAG v9.9.9 URL https://example.org", "", 0

        with mock.patch.object(C.urllib.request, "urlopen",
                               return_value=response), \
                mock.patch.object(C, "run_route", side_effect=run_route):
            self.main("doctor", "--no-lor")
        self.assertEqual(probed, [("claude", "high")])
        doctor = json.loads((self.state / "doctor.json").read_text())
        self.assertEqual(sorted(doctor["routes"]),
                         ["claude|claude-opus-5-5|high"])


if __name__ == "__main__":
    unittest.main()
