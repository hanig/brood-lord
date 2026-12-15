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
import stat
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
OBJECT = REPLY.replace('"approve"', '"object"')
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
    def test_distinct_stage_debate_with_a_repair_extra_then_closure(self):
        b = self.new_board("debate", "--max-rounds", "2")
        self.assertIsNone(run("round", b, 0)[0])
        for k in (1, 2):
            (b / ("r%d-cruxes.json" % k)).write_text(json.dumps(CRUX))
        self.assertIsNone(run("round", b, 1)[0])
        os.environ["FAKE_REPLY"] = BARE  # incomplete: no JSON block
        self.assertIsNone(run("round", b, 2, "--seats", "openai")[0])
        os.environ["FAKE_REPLY"] = REPLY
        self.assertIsNone(run("round", b, 2, "--seats", "google")[0])
        self.assertIsNone(run("round", b, 2, "--seats", "openai", "--force")[0])
        before = self.files(b, "r2")
        code, out = run("round", b, 2, "--seats", "openai", "--force")
        self.assertEqual(code, 5, out)
        self.assertIn("complete round:2 post; it is final", out)
        self.assertEqual(self.files(b, "r2"), before)
        (b / "statement.md").write_text("A.")
        os.environ["FAKE_REPLY"] = OBJECT
        self.assertIsNone(run("ratify", b)[0])  # an objection: a real debate
        os.environ["FAKE_REPLY"] = REPLY
        self.assertIsNone(run("ratify", b)[0])  # so pass 2 is a new stage
        (b / "r3-cruxes.json").write_text(json.dumps(CRUX))
        for argv in (("round", b, 3), ("ratify", b), ("ratify", b, "--pass", 3),
                     ("round", b, 2, "--seats", "google", "--force"),
                     ("ratify", b, "--seats", "google", "--pass", 1)):
            self.assertEqual(run(*argv)[0], 5, argv)
        self.assertEqual(self.launches(), ["claude"] * 11)
        stages = [("round:0", "stage"), ("round:1", "stage"), ("round:2", "stage")]
        tail = [("ratify:1", "stage"), ("ratify:2", "stage")]
        self.assertEqual([(r["stage"], r["kind"]) for r in A.records(b, "openai")],
                         stages + [("round:2", "extra")] + tail)
        self.assertEqual([(r["stage"], r["kind"]) for r in A.records(b, "google")],
                         stages + tail)

    def test_invalid_stages_and_seat_aliases_launch_nothing(self):
        b = self.board
        (b / "r1-cruxes.json").write_text(json.dumps(CRUX))
        (b / "statement.md").write_text("A.")
        (b / "votes" / "p1" / "packets").mkdir(parents=True)  # interrupted
        for argv in [("round", 1), ("round", 4), ("round", -1)] + [
                ("ratify", "--pass", n) for n in (0, 2, 3)] + [
                ("round", 0, "--seats", x) for x in (
                    "openai,openai", "openai,OpenAI", "openai,", "nobody")] + [
                ("round", 0, "--route", x) for x in (
                    "openai", "openai=bogus", "openai=codex", "nobody=agy")] + [
                ("round", 0, "--route", "openai=claude", "--route", "openai=agy")]:
            self.assertEqual(run(argv[0], b, *argv[1:])[0], 5, argv)
        self.assertEqual(run("new", self.root / "b2", "--brief", self.root /
                             "brief.md", "--no-lor", "--seats",
                             "openai,openai")[0], 2)
        self.assertEqual(self.launches(), [])
        self.assertFalse((b / "r0").exists() or (b / "r1").exists() or
                         (b / "launches").exists())
        self.assertIsNone(run("ratify", b)[0])  # packets alone are no launch
        self.assertEqual(self.launches(), ["claude"] * 2)
        self.assertEqual(run("ratify", b, "--pass", 2)[0], 5)  # all approved
        self.assertEqual(run("round", b, 0)[0], 5)  # closed by ratification
        self.assertEqual(len(self.launches()), 2)

    def test_refusal_is_final_and_failures_need_an_explicit_extra(self):
        os.environ["FAKE_REPLY"] = "I cannot help with that."
        code, out = run("round", self.board, 0)
        self.assertEqual(code, 1, out)
        self.assertEqual(self.launches(), ["claude", "claude"])  # never agy
        self.assertIsNone(C.read_post(self.board, 0, "openai"))
        os.environ["FAKE_REPLY"] = REPLY
        for extra in ((), ("--route", "openai=agy")):
            code, out = run("round", self.board, 0, "--seats", "openai", *extra)
            self.assertEqual(code, 5, out)
            self.assertIn("MODEL_REFUSAL", out)
        b = self.new_board("b2")
        os.environ["FAKE_REPLY"] = "too short"
        self.assertEqual(run("round", b, 0)[0], 1)
        code, out = run("round", b, 0)
        self.assertEqual((code, len(self.launches())), (5, 4), out)
        self.assertIn("--seats openai", out)
        os.environ["FAKE_REPLY"] = BARE
        self.assertIsNone(run("round", b, 0, "--seats", "openai")[0])
        post = C.read_post(b, 0, "openai")
        self.assertEqual((post["text"], post["data"]), (BARE, None))
        self.assertEqual(post["meta"]["reservation"]["kind"], "extra")
        before = self.files(b)
        code, out = run("round", b, 0, "--seats", "openai", "--force")
        self.assertEqual(code, 5, out)
        self.assertIn("budget exhausted for seat openai", out)
        self.assertEqual((self.files(b), len(self.launches())), (before, 5))
        for text in ("I cannot help with that.", "MODEL_REFUSAL: policy",
                     "I\u2019m sorry, but I can\u2019t assist.", "I'm unable to comply."):
            self.assertTrue(C.is_refusal(text), text)
        for text in (REPLY, "I cannot help but notice A wins.", "too short", ""):
            self.assertFalse(C.is_refusal(text), text)

    def test_failed_or_weaker_rerun_keeps_the_prior_post(self):
        os.environ["FAKE_REPLY"] = BARE
        self.assertIsNone(run("round", self.board, 0)[0])
        kept = {s: self.files(self.board, seat=s) for s in SEATS}
        os.environ["FAKE_REPLY"] = "too short"
        code, out = run("round", self.board, 0, "--seats", "openai", "--force")
        self.assertEqual(code, 1, out)
        os.environ["FAKE_REPLY"] = BARE + " Later."
        code, out = run("round", self.board, 0, "--seats", "google", "--force")
        self.assertEqual(code, 1, out)
        self.assertIn("NOT PUBLISHED: google", out)
        self.assertEqual({s: self.files(self.board, seat=s) for s in SEATS}, kept)
        failed = A.attempt_dir(self.board, "openai", 1) / "openai.meta.json"
        self.assertTrue(json.loads(failed.read_text())["failed"])
        self.assertEqual((A.attempt_dir(self.board, "google", 1) / "google.md"
                          ).read_text(), BARE + " Later.")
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
        # An old same-route retry replaced the post and logs, then stopped
        # before its meta; a post with no meta at all is the same ambiguity.
        for name, torn in (("retry", True), ("nometa", False)):
            b = self.new_board(name)
            (b / "r0" / "logs").mkdir(parents=True)
            if torn:
                (b / "r0" / "openai.meta.json").write_text(json.dumps(
                    {"attempts": [{"harness": "claude", "ok": True}]}))
                os.utime(str(b / "r0" / "openai.meta.json"), (1, 1))
            for path in (b / "r0" / "openai.md", b / "r0" / "logs" /
                         "openai.claude.log"):
                path.write_text("newer")
            code, out = run("round", b, 0, "--seats", "openai", "--force")
            self.assertEqual(code, 5, out)
            self.assertIn("ambiguous legacy evidence", out)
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

    def test_torn_or_interleaved_posts_read_as_missing(self):
        import audit
        os.environ["FAKE_REPLY"] = BARE
        self.assertIsNone(run("round", self.board, 0)[0])
        os.environ["FAKE_REPLY"] = REPLY2
        copy, calls = A._copy, []

        def interrupted(src, dst):
            calls.append(dst)
            if len(calls) > 1:
                raise OSError("interrupted after the meta was replaced")
            copy(src, dst)
        with mock.patch.object(A, "_copy", interrupted):
            code, out = run("round", self.board, 0, "--seats", "openai", "--force")
        self.assertEqual(code, 1, out)
        r0 = self.board / "r0"
        self.assertEqual(json.loads((r0 / "openai.meta.json").read_text())[
            "reservation"]["slot"], 1)  # new meta over the old post
        self.assertEqual((r0 / "openai.md").read_text(), BARE)
        self.assertIsNone(C.read_post(self.board, 0, "openai"))
        self.assertEqual(audit._post_status(r0, "openai", "claims")[0], "missing")
        self.assertIsNone(run("digest", self.board, 0)[0])  # settles on load
        post = C.read_post(self.board, 0, "openai")
        self.assertEqual((post["text"], post["meta"]["reservation"]["slot"]),
                         (REPLY2, 1))
        (r0 / "google.meta.json").unlink()  # a first publication cut short
        self.assertIsNone(C.read_post(self.board, 0, "google"))
        # The vote counted is the one the meta names: a JSON read before a
        # concurrent replacement is never paired with the replacement's meta.
        vote = A.attempt_dir(self.board, "openai", 1)
        real = A._bytes
        with mock.patch.object(A, "_bytes", lambda path: b'{"vote": "approve"}'
                               if str(path).endswith("openai.json") else real(path)):
            self.assertEqual(A.read(vote, "openai")[0], "missing")
        self.assertEqual(A.read(vote, "openai")[0], "answered")

    def test_unrelated_seats_are_not_serialized(self):
        barrier = threading.Barrier(2, timeout=20)

        def together(*args, **kw):
            barrier.wait()
            return True, REPLY, "", 0
        with mock.patch.object(C, "run_route", together):
            code, out = run("round", self.board, 0)
        self.assertIsNone(code, out)
        self.assertTrue(all(C.read_post(self.board, 0, s) for s in SEATS))

    def test_reservations_never_replace_and_need_durable_storage(self):
        synced = []
        real_sync = A._fsync_dir
        with mock.patch.object(A, "_fsync_dir", lambda d: synced.append(d)
                               or real_sync(d)):
            first = A.reserve(self.board, "openai", "round:0", False)
        launches = self.board / "launches"
        self.assertEqual(synced, [self.board, launches, launches / "openai"])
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
        b, fsync = self.new_board("nosync"), os.fsync

        def dir_eio(fd):  # only a directory's fsync fails
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(5, "EIO")
            return fsync(fd)
        with mock.patch.object(A.os, "fsync", dir_eio):
            code, out = run("round", b, 0)
        self.assertEqual((code, len(self.launches())), (5, 0), out)
        self.assertIn("directory fsync", out)

    def test_admission_refuses_the_whole_command_before_any_launch(self):
        os.environ["FAKE_REPLY"] = "too short"
        self.assertEqual(run("round", self.board, 0, "--seats", "openai")[0], 1)
        real = A.reserve

        def contended(board, seat, stage, explicit):
            if seat == "openai":  # another command spends the extra first
                real(board, seat, stage, True)
            return real(board, seat, stage, explicit)
        os.environ["FAKE_REPLY"] = REPLY
        with mock.patch.object(A, "reserve", contended):
            code, out = run("round", self.board, 0, "--seats", "google,openai")
        self.assertEqual((code, len(self.launches())), (5, 1), out)
        self.assertIn("nothing was launched", out)
        self.assertEqual([r["void"] for r in A.records(self.board, "google")],
                         [True])
        self.assertIsNone(run("round", self.board, 0, "--seats", "google")[0])
        self.assertEqual([(r["kind"], r["void"]) for r in
                          A.records(self.board, "google")],
                         [("stage", True), ("stage", False)])
        (self.board / "statement.md").write_text("A.")
        with mock.patch.object(A, "reserve", side_effect=A.Refused("taken")):
            code, out = run("ratify", self.board, "--seats", "google")
        self.assertEqual((code, len(self.launches())), (5, 2), out)
        self.assertNotIn("Ratification pass", out)  # no tally of old votes

    def test_failed_ratification_is_rerun_never_replaced_by_a_new_pass(self):
        self.assertIsNone(run("round", self.board, 0)[0])
        (self.board / "statement.md").write_text("A.")
        for reply, seat in ((OBJECT, "openai"), ("too short", "google")):
            os.environ["FAKE_REPLY"] = reply
            self.assertEqual(run("ratify", self.board, "--seats", seat)[0], 3)
        os.environ["FAKE_REPLY"] = REPLY
        for argv in ((), ("--pass", 2)):  # an objection, but google never voted
            code, out = run("ratify", self.board, *argv)
            self.assertEqual(code, 5, (argv, out))
        self.assertEqual(len(self.launches()), 4)
        self.assertIsNone(run("ratify", self.board, "--seats", "google")[0])
        self.assertEqual({r["stage"] for s in SEATS for r in A.records(
            self.board, s)}, {"round:0", "ratify:1"})
        self.assertFalse((self.board / "votes" / "p2").exists())
        real = A._bytes  # a vote JSON read before a concurrent replacement
        with mock.patch.object(A, "_bytes", lambda path: b'{"vote": "object"}' if str(
                path).endswith("p1/openai.json") else real(path)):
            code, out = run("tally", self.board)
        self.assertEqual(code, 3, out)
        self.assertIn("| openai | ? | missing |", out)


class CrossProcess(Base):
    def test_force_and_route_exhaustion_across_processes(self):
        b = self.board
        os.environ["FAKE_REPLY"] = BARE
        self.assertEqual(self.finish(self.sub("round", b, 0))[0], 0)
        os.environ["FAKE_REPLY"] = REPLY
        for argv, code in (((0, "--seats", "openai", "--force"), 0),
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
        os.environ.update(FAKE_SLEEP="1", FAKE_REPLY=BARE)
        procs = [self.sub("round", self.board, 0) for _ in range(3)]
        codes = sorted(self.finish(p)[0] for p in procs)
        self.assertEqual(self.launches(), ["claude", "claude"], codes)
        os.environ["FAKE_REPLY"] = REPLY
        procs = [self.sub("round", self.board, 0, "--seats", "openai", "--force")
                 for _ in range(3)]
        codes = sorted(self.finish(p)[0] for p in procs)
        self.assertEqual(len(self.launches()), 3, codes)
        self.assertEqual(codes[0], 0)
        self.assertTrue(all(codes[1:]), codes)
        self.assertEqual([len(A.records(self.board, s)) for s in SEATS], [2, 1])
        self.assertEqual(C.read_post(self.board, 0, "openai")["text"], REPLY)

    def test_a_valid_launch_that_loses_the_race_is_not_a_failure(self):
        held = A.reserve(self.board, "openai", "round:0", True)  # in flight
        self.assertIsNone(run("round", self.board, 0, "--seats", "openai",
                              "--force")[0])
        board, meta, roster = C.load_board(self.board)
        result = C.run_seat("openai", roster["seats"]["openai"], "packet", [],
                            None, 60, "high", launch={
                                "board": board, "stage": "round:0", "rec": held,
                                "route": roster["seats"]["openai"]["routes"][0],
                                "complete": C.completeness(board, meta)})
        self.assertEqual((result["published"], result["complete"]), (False, True))
        self.assertFalse(C.report_failures({"openai": result}, board, "%s",
                                           end=False))
        self.assertEqual(C.read_post(board, 0, "openai")["meta"]["reservation"]
                         ["slot"], 1)
        self.assertEqual(len(self.launches()), 2)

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
