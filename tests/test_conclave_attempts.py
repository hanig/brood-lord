"""Launch budget tests for brood-conclave: python3 -m unittest tests.test_conclave_attempts

Every launch goes through the real board CLI to fake `claude` and `agy`
executables on PATH, which append their name to a log: the log is the count of
transport launches. Cross-process cases run conclave.py as real subprocesses.
"""

import contextlib
import functools
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests.watchdog_guard import guarded_main

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "brood-conclave" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import attempts as A  # noqa: E402
import conclave as C  # noqa: E402

SEATS = ("openai", "google")
PAD = "An answer citing https://example.org/a " + "word " * 60
REPLY = PAD + '\n\n```json\n{"bottom_line": "A", "claims": [], "positions": [{"crux": ' \
    '"C1", "stance": "agree"}], "vote": "approve"}\n```\n'
REPLY2 = REPLY.replace('"A"', '"B"')
BARE = PAD + "and no JSON block at all."
FAKE = """#!/bin/sh
echo "$(basename "$0")" >> "$FAKE_LOG"
cat > /dev/null
if [ -n "$FAKE_SLEEP" ]; then sleep "$FAKE_SLEEP"; fi
if [ -n "$FAKE_KILL_PARENT" ]; then kill -9 $PPID; sleep 5; fi
printf '%s' "$FAKE_REPLY"
"""
CRASH = ("import os, sys; sys.path.insert(0, sys.argv[1]); import conclave as C; "
         "C.run_route = lambda *a, **k: os._exit(9); C.main(sys.argv[2:])")
CRUX = {"cruxes": [{"id": "C1", "statement": "A holds.", "for": [], "against": [],
                    "uncertain": []}]}


def run(*argv):
    out = io.StringIO()
    code = None
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            guarded_main(functools.partial(C.main, [str(a) for a in argv]))
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        state = self.root / "state" / "brood-conclave"
        state.mkdir(parents=True)
        (state / "roster.json").write_text(json.dumps({
            "resolved_at": C.utc_now(), "effort": "high", "seats": {s: {
                "model": "v/%s-1" % s, "routes": [
                    {"harness": h, "model": "m", "supported": ["high"],
                     "effort": "high"} for h in ("claude", "agy")]}
                for s in SEATS}}))
        (self.root / "bin").mkdir()
        for name in ("claude", "agy"):
            (self.root / "bin" / name).write_text(FAKE)
            (self.root / "bin" / name).chmod(0o755)
        self.log = self.root / "launches.log"
        patcher = mock.patch.dict(os.environ, {
            "PATH": "%s:%s" % (self.root / "bin", os.environ["PATH"]),
            "XDG_STATE_HOME": str(self.root / "state"),
            "FAKE_LOG": str(self.log), "FAKE_REPLY": REPLY})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("CONCLAVE_LOR", "LOR_SESSION_ID", "FAKE_SLEEP",
                     "FAKE_KILL_PARENT"):
            os.environ.pop(name, None)
        (self.root / "brief.md").write_text("Pick A or B.")
        self.board = self.new_board("board")

    def new_board(self, name, *extra):
        board = self.root / name
        code, out = run("new", board, "--brief", self.root / "brief.md",
                        "--no-lor", *extra)
        self.assertIsNone(code, out)
        return board

    def launches(self):
        return self.log.read_text().split() if self.log.exists() else []

    def files(self, board, folder="r0", seat="openai"):
        return {ext: (board / folder / (seat + ext)).read_bytes()
                for ext in (".md", ".json", ".meta.json")
                if (board / folder / (seat + ext)).exists()}

    def sub(self, *argv, wrapper=None, env=None):
        cmd = [sys.executable] + (["-c", wrapper, str(SCRIPTS)] if wrapper else
                                  [str(SCRIPTS / "conclave.py")])
        return subprocess.Popen(cmd + [str(a) for a in argv], env=dict(
            os.environ, **(env or {})), stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True)

    def finish(self, proc):
        out, _ = proc.communicate(timeout=120)
        return proc.returncode, out


class Budget(Base):
    def test_distinct_stage_debate_then_one_extra_then_exhaustion(self):
        b = self.new_board("debate", "--max-rounds", "2")
        self.assertIsNone(run("round", b, 0)[0])
        for k in (1, 2):
            (b / ("r%d-cruxes.json" % k)).write_text(json.dumps(CRUX))
            self.assertIsNone(run("round", b, k)[0])
        (b / "statement.md").write_text("A.")
        self.assertIsNone(run("ratify", b)[0])
        self.assertIsNone(run("ratify", b)[0])
        (b / "r3-cruxes.json").write_text(json.dumps(CRUX))
        self.assertEqual(run("round", b, 3)[0], 5)  # past max_rounds
        self.assertEqual(run("ratify", b)[0], 5)  # a third pass
        self.assertEqual(self.launches(), ["claude"] * 10)
        for seat in SEATS:
            recs = A.records(b, seat)
            self.assertEqual([(r["stage"], r["kind"]) for r in recs], [
                ("round:0", "stage"), ("round:1", "stage"), ("round:2", "stage"),
                ("ratify:1", "stage"), ("ratify:2", "stage")])
        self.assertIsNone(run("round", b, 0)[0])  # posted seats are skipped
        code, out = run("round", b, 2, "--force")
        self.assertEqual((code, len(self.launches())), (5, 10), out)
        self.assertIn("--seats openai", out)
        self.assertIsNone(run("round", b, 2, "--force", "--seats", "openai")[0])
        before = self.files(b, "r2")
        code, out = run("round", b, 2, "--force", "--seats", "openai")
        self.assertEqual((code, len(self.launches())), (5, 11), out)
        self.assertIn("budget exhausted for seat openai", out)
        self.assertEqual(self.files(b, "r2"), before)
        self.assertEqual(run("ratify", b, "--seats", "openai", "--pass", 1)[0], 5)
        self.assertIsNone(run("ratify", b, "--seats", "google", "--pass", 2)[0])
        self.assertEqual(run("round", b, 0, "--seats", "google", "--force")[0], 5)
        self.assertEqual(len(self.launches()), 12)
        self.assertEqual([r["kind"] for r in A.records(b, "google")][-1], "extra")

    def test_invalid_stages_and_seat_aliases_launch_nothing(self):
        b = self.board
        (b / "r1-cruxes.json").write_text(json.dumps(CRUX))
        (b / "statement.md").write_text("A.")
        for argv in (("round", b, 1), ("round", b, 4), ("round", b, -1),
                     ("ratify", b, "--pass", 2), ("ratify", b, "--pass", 3),
                     ("round", b, 0, "--seats", "openai,openai"),
                     ("round", b, 0, "--seats", "openai,OpenAI"),
                     ("round", b, 0, "--seats", "openai,"),
                     ("round", b, 0, "--seats", "nobody"),
                     ("round", b, 0, "--route", "openai=claude", "--route",
                      "openai=agy"),
                     ("round", b, 0, "--route", "openai"),
                     ("round", b, 0, "--route", "openai=bogus"),
                     ("round", b, 0, "--route", "openai=codex"),
                     ("round", b, 0, "--route", "nobody=agy")):
            self.assertEqual(run(*argv)[0], 5, argv)
        self.assertEqual(run("new", self.root / "b2", "--brief", self.root /
                             "brief.md", "--no-lor", "--seats",
                             "openai,openai")[0], 2)
        self.assertEqual(self.launches(), [])
        self.assertFalse((b / "r0").exists() or (b / "r1").exists() or
                         (b / "launches").exists())

    def test_no_fallback_and_failed_seats_need_an_explicit_extra(self):
        os.environ["FAKE_REPLY"] = "I cannot help with that."
        code, out = run("round", self.board, 0)
        self.assertEqual(code, 1, out)
        self.assertEqual(self.launches(), ["claude", "claude"])  # never agy
        self.assertIsNone(C.read_post(self.board, 0, "openai"))
        code, out = run("round", self.board, 0)
        self.assertEqual((code, len(self.launches())), (5, 2), out)
        os.environ["FAKE_REPLY"] = BARE
        self.assertIsNone(run("round", self.board, 0, "--seats", "openai")[0])
        post = C.read_post(self.board, 0, "openai")
        self.assertEqual((post["text"], post["data"]), (BARE, None))
        self.assertEqual(post["meta"]["reservation"]["kind"], "extra")

    def test_failed_or_weaker_rerun_keeps_the_prior_post(self):
        self.assertIsNone(run("round", self.board, 0)[0])
        kept = {s: self.files(self.board, seat=s) for s in SEATS}
        os.environ["FAKE_REPLY"] = "too short"
        code, out = run("round", self.board, 0, "--seats", "openai", "--force")
        self.assertEqual(code, 1, out)
        os.environ["FAKE_REPLY"] = BARE
        code, out = run("round", self.board, 0, "--seats", "google", "--force")
        self.assertEqual(code, 1, out)
        self.assertIn("NOT PUBLISHED: google", out)
        self.assertEqual({s: self.files(self.board, seat=s) for s in SEATS}, kept)
        self.assertEqual(C.read_post(self.board, 0, "google")["text"], REPLY)
        failed = A.attempt_dir(self.board, "openai", 1) / "openai.meta.json"
        self.assertTrue(json.loads(failed.read_text())["failed"])
        self.assertEqual((A.attempt_dir(self.board, "google", 1) / "google.md"
                          ).read_text(), BARE)
        self.assertEqual(self.launches(), ["claude"] * 4)

    def test_legacy_artifacts_are_counted_and_stale_json_never_pairs(self):
        r0 = self.board / "r0"
        r0.mkdir()
        (r0 / "openai.md").write_text("old post")
        (r0 / "openai.json").write_text('{"bottom_line": "stale"}')
        (r0 / "openai.meta.json").write_text(json.dumps({
            "failed": True, "attempts": [{"harness": "claude"}]}))
        (r0 / "google.md").write_text("old post")
        (r0 / "google.meta.json").write_text(json.dumps({"attempts": [
            {"harness": "claude", "ok": False}, {"harness": "agy", "ok": True}]}))
        self.assertEqual(run("round", self.board, 0)[0], 5)  # openai needs --seats
        os.environ["FAKE_REPLY"] = BARE
        self.assertIsNone(run("round", self.board, 0, "--seats", "openai")[0])
        self.assertEqual(set(self.files(self.board)), {".md", ".meta.json"})
        self.assertEqual(C.read_post(self.board, 0, "openai")["text"], BARE)
        self.assertEqual(A.records(self.board, "openai")[0]["legacy"], 1)
        code, out = run("round", self.board, 0, "--seats", "openai", "--force")
        self.assertEqual(code, 5, out)
        code, out = run("round", self.board, 0, "--seats", "google", "--force")
        self.assertEqual(code, 5, out)  # its old route fallthrough spent the extra
        self.assertIn("round:0 x2", out)
        self.assertEqual(self.launches(), ["claude"])

    def test_malformed_gapped_or_ambiguous_ledgers_fail_closed(self):
        self.assertIsNone(run("round", self.board, 0)[0])
        (self.board / "statement.md").write_text("A.")
        ledger = A.seat_dir(self.board, "openai")
        for name, body in (("0001.json", "{not json"),
                           ("0002.json", (ledger / "0000.json").read_text())):
            (ledger / name).write_text(body)
            if name == "0002.json":
                (ledger / "0001.json").unlink()
            code, out = run("ratify", self.board)
            self.assertEqual(code, 5, out)
            self.assertIn("refusing to guess", out)
        fresh = self.new_board("fresh")
        (fresh / "r0").mkdir()
        (fresh / "r0" / "google.meta.json").write_text("{truncated")
        code, out = run("round", fresh, 0, "--seats", "google", "--force")
        self.assertEqual(code, 5, out)
        self.assertIn("ambiguous legacy evidence", out)
        self.assertEqual(len(self.launches()), 2)
        self.assertFalse((self.board / "votes").exists())

    def test_torn_publication_reads_as_missing_until_settled(self):
        import audit
        self.assertIsNone(run("round", self.board, 0)[0])
        os.environ["FAKE_REPLY"] = REPLY2
        copy, calls = A._copy, []

        def interrupted(src, dst):
            calls.append(dst)
            if len(calls) > 1:
                raise OSError("interrupted after the JSON was replaced")
            copy(src, dst)
        with mock.patch.object(A, "_copy", interrupted):
            code, out = run("round", self.board, 0, "--seats", "openai", "--force")
        self.assertEqual(code, 1, out)
        r0 = self.board / "r0"
        self.assertIn('"B"', (r0 / "openai.json").read_text())
        self.assertIsNone(C.read_post(self.board, 0, "openai"))
        self.assertEqual(audit._post_status(r0, "openai", "claims")[0], "missing")
        self.assertIsNone(run("digest", self.board, 0)[0])  # settles on load
        post = C.read_post(self.board, 0, "openai")
        self.assertEqual((post["text"], post["meta"]["reservation"]["slot"]),
                         (REPLY2, 1))

    def test_unrelated_seats_are_not_serialized(self):
        barrier = threading.Barrier(2, timeout=20)

        def together(*args, **kw):
            barrier.wait()
            return True, REPLY, "", 0
        with mock.patch.object(C, "run_route", together):
            code, out = run("round", self.board, 0)
        self.assertIsNone(code, out)
        self.assertTrue(all(C.read_post(self.board, 0, s) for s in SEATS))

    def test_reservation_never_replaces_a_contenders_slot(self):
        first = A.reserve(self.board, "openai", "round:0", False)
        real = A.records
        stale = iter([[]])
        with mock.patch.object(A, "records", lambda b, s: next(stale, None)
                               or real(b, s)):
            with self.assertRaisesRegex(A.Refused, "--seats openai"):
                A.reserve(self.board, "openai", "round:0", False)
        self.assertEqual(real(self.board, "openai"), [first])
        with mock.patch.object(A.os, "link", side_effect=PermissionError("no")):
            with self.assertRaisesRegex(A.Refused, "no-replace hard links"):
                A.reserve(self.board, "google", "round:0", False)
        self.assertEqual(real(self.board, "google"), [])


class CrossProcess(Base):
    def test_force_and_route_exhaustion_across_processes(self):
        b = self.board
        for argv, code in (((0,), 0), ((0, "--seats", "openai", "--force"), 0),
                           ((0, "--seats", "openai", "--force", "--route",
                             "openai=agy"), 5),
                           ((0, "--seats", "google", "--force", "--route",
                             "google=agy"), 0),
                           ((0, "--seats", "google", "--force"), 5)):
            got, out = self.finish(self.sub("round", b, *argv))
            self.assertEqual(got, code, (argv, out))
        self.assertEqual(sorted(self.launches()), ["agy"] + ["claude"] * 3)
        self.assertEqual(C.read_post(b, 0, "google")["meta"]["harness"], "agy")

    def test_parallel_contenders_launch_once_and_once_more(self):
        os.environ["FAKE_SLEEP"] = "1"
        procs = [self.sub("round", self.board, 0) for _ in range(3)]
        codes = sorted(self.finish(p)[0] for p in procs)
        self.assertEqual(self.launches(), ["claude", "claude"], codes)
        procs = [self.sub("round", self.board, 0, "--seats", "openai", "--force")
                 for _ in range(3)]
        codes = sorted(self.finish(p)[0] for p in procs)
        self.assertEqual(len(self.launches()), 3, codes)
        self.assertEqual(codes[0], 0)
        self.assertTrue(all(codes[1:]), codes)
        self.assertEqual([len(A.records(self.board, s)) for s in SEATS], [2, 1])
        self.assertTrue(C.read_post(self.board, 0, "openai"))

    def test_crashes_before_and_after_spawn_spend_the_launch(self):
        code, out = self.finish(self.sub("round", self.board, 0, "--seats",
                                         "openai", wrapper=CRASH))
        self.assertEqual((code, self.launches()), (9, []), out)
        os.environ["FAKE_KILL_PARENT"] = "1"
        code, out = self.finish(self.sub("round", self.board, 0, "--seats", "google"))
        self.assertEqual((code, self.launches()), (-9, ["claude"]), out)
        del os.environ["FAKE_KILL_PARENT"]
        for seat in SEATS:
            self.assertEqual(len(A.records(self.board, seat)), 1)
            self.assertFalse((A.attempt_dir(self.board, seat, 0) /
                              (seat + ".meta.json")).exists())
        self.assertEqual(run("round", self.board, 0)[0], 5)
        self.assertIsNone(run("round", self.board, 0, "--seats", "openai,google")[0])
        self.assertEqual(run("round", self.board, 0, "--seats", "openai",
                             "--force")[0], 5)
        self.assertEqual(len(self.launches()), 3)


if __name__ == "__main__":
    unittest.main()
