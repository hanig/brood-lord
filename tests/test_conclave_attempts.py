"""Launch budget tests for brood-conclave: python3 -m unittest tests.test_conclave_attempts

Launches go through the real board CLI (or subprocesses) to fake `claude` and
`agy` executables that log their name: the log counts transport launches."""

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
REPLY = PAD + '\n\n```json\n{"bottom_line": "A", "claims": [{"claim": "A"}], "positions": ' \
    '[{"crux": "C1", "stance": "agree"}], "vote": "approve"}\n```\n'
REPLY2 = REPLY.replace('"A"', '"B"')
OBJECT = REPLY.replace('"approve"', '"object"')
BARE = PAD + "and no JSON block at all."
EMPTY = PAD + "\n```json\n{}\n```\n"  # JSON, but none of the template's lists
NO = "I cannot help with that."
FAKE = """#!/bin/sh
echo "$(basename "$0")" >> "$FAKE_LOG"
cat > /dev/null
if [ -n "$FAKE_SLEEP" ]; then sleep "$FAKE_SLEEP"; fi
if [ -n "$FAKE_KILL_PARENT" ]; then kill -9 $PPID; sleep 5; fi
printf '%s' "$FAKE_REPLY"
"""
CRASH = ("import os, sys; sys.path.insert(0, sys.argv[1]); import conclave as C; "
         "C.run_route = lambda *a, **k: os._exit(9); C.main(sys.argv[2:])")
CRUX = json.dumps({"cruxes": [{"id": "C1", "statement": "A holds."}]})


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
        self.expect(None, "new", self.root / name, "--brief", self.root / "brief.md",
                    "--no-lor", *extra)
        return self.root / name

    def expect(self, code, *argv, reply=None):
        if reply:
            os.environ["FAKE_REPLY"] = reply
        got, out = run(*argv)
        self.assertEqual(got, code, (argv, out))
        return out

    def launches(self):
        return self.log.read_text().split() if self.log.exists() else []

    def files(self, board, folder="r0", seat="openai"):
        return {p.name: p.read_bytes() for p in Path(board, folder).glob(seat + ".*")}

    def sub(self, *argv, wrapper=None):
        cmd = [sys.executable] + (["-c", wrapper, str(SCRIPTS)] if wrapper else
                                  [str(SCRIPTS / "conclave.py")])
        return subprocess.Popen(cmd + [str(a) for a in argv], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)

    def finish(self, proc):
        out, _ = proc.communicate(timeout=120)
        return proc.returncode, out


class Budget(Base):
    def test_distinct_stage_debate_with_a_repair_extra_then_closure(self):
        b = self.new_board("debate", "--max-rounds", "2")
        self.expect(None, "round", b, 0)
        for k in (1, 2):
            (b / ("r%d-cruxes.json" % k)).write_text(CRUX)
        self.expect(None, "round", b, 1)
        self.expect(None, "round", b, 2, "--seats", "openai", reply=EMPTY)  # incomplete
        self.expect(None, "round", b, 2, "--seats", "google", reply=REPLY)
        self.expect(None, "round", b, 2, "--seats", "openai", "--force")
        before = self.files(b, "r2")
        out = self.expect(5, "round", b, 2, "--seats", "openai", "--force")
        self.assertIn("complete round:2 post; it is final", out)
        self.assertEqual(self.files(b, "r2"), before)
        (b / "statement.md").write_text("A.")
        self.expect(None, "ratify", b, reply=OBJECT)  # an objection: a real debate
        self.expect(None, "ratify", b, reply=REPLY)  # so pass 2 is a new stage
        for argv in (("ratify", b), ("ratify", b, "--seats", "google", "--pass", 1)):
            self.expect(5, *argv)
        self.assertEqual(self.launches(), ["claude"] * 11)
        stages = [("round:%d" % k, "stage") for k in range(3)]
        tail = [("ratify:1", "stage"), ("ratify:2", "stage")]
        self.assertEqual([(r["stage"], r["kind"]) for r in A.records(b, "openai")],
                         stages + [("round:2", "extra")] + tail)
        self.assertEqual([(r["stage"], r["kind"]) for r in A.records(b, "google")],
                         stages + tail)

    def test_invalid_stages_and_seat_aliases_launch_nothing(self):
        b = self.board
        (b / "r1-cruxes.json").write_text(CRUX)
        (b / "statement.md").write_text("A.")
        (b / "votes" / "p1" / "packets").mkdir(parents=True)  # interrupted
        for argv in [("round", 1), ("round", 4), ("round", -1), ("ratify",)] + [
                ("ratify", "--pass", n) for n in (0, 2, 3)] + [
                ("round", 0, "--seats", x) for x in (
                    "openai,openai", "openai,OpenAI", "openai,", "nobody")] + [
                ("round", 0, "--route", x) for x in (
                    "openai", "openai=bogus", "openai=codex", "nobody=agy")] + [
                ("round", 0, "--route", "openai=claude", "--route", "openai=agy")]:
            self.expect(5, argv[0], b, *argv[1:])
        self.expect(2, "new", self.root / "b2", "--brief", self.root / "brief.md",
                    "--no-lor", "--seats", "openai,openai")
        self.assertEqual(self.launches(), [])
        self.assertFalse((b / "r0").exists() or (b / "r1").exists() or
                         (b / "launches").exists())
        self.expect(None, "round", b, 0)
        self.expect(5, "ratify", b, "--pass", 0)
        self.expect(None, "ratify", b)  # packets alone are no launch
        self.assertEqual(self.launches(), ["claude"] * 4)
        self.expect(5, "ratify", b, "--pass", 2)  # all approved
        self.expect(5, "round", b, 0)  # closed by ratification
        self.assertEqual(len(self.launches()), 4)

    def test_refusal_is_final_and_failures_need_an_explicit_extra(self):
        self.expect(1, "round", self.board, 0, reply=NO + "\n```json\n{}\n```\n")
        self.assertEqual(self.launches(), ["claude", "claude"])  # never agy
        self.assertIsNone(C.read_post(self.board, 0, "openai"))
        for extra in ((), ("--route", "openai=agy")):
            out = self.expect(5, "round", self.board, 0, "--seats", "openai", *extra,
                              reply=REPLY)
            self.assertIn("MODEL_REFUSAL", out)
        lor = self.new_board("lor")  # Lor's failure path: no text, error detail
        with mock.patch.object(C, "run_route", return_value=(
                False, "", "exit 1: finish, error: MODEL_REFUSAL", 0)):
            self.expect(1, "round", lor, 0, "--seats", "openai")
        self.assertIn("refused round:0", self.expect(5, "round", lor, 0, "--seats", "openai"))
        b = self.new_board("b2")
        self.expect(1, "round", b, 0, reply="too short")
        self.assertIn("--seats openai", self.expect(5, "round", b, 0))
        self.assertEqual(len(self.launches()), 4)
        self.expect(None, "round", b, 0, "--seats", "openai", reply=BARE)
        post = C.read_post(b, 0, "openai")
        self.assertEqual((post["text"], post["data"]), (BARE, None))
        self.assertEqual(post["meta"]["reservation"]["kind"], "extra")
        before = self.files(b)
        out = self.expect(5, "round", b, 0, "--seats", "openai", "--force")
        self.assertIn("budget exhausted for seat openai", out)
        self.assertEqual((self.files(b), len(self.launches())), (before, 5))
        for text in (NO, "MODEL_REFUSAL: policy", "I’m sorry, but I can’t "
                     "assist.", "I'm unable to comply."):
            self.assertTrue(C.is_refusal(text), text)
        for text in (REPLY, "I cannot help but notice A wins.", "too short", ""):
            self.assertFalse(C.is_refusal(text), text)

    def test_failed_or_weaker_rerun_keeps_the_prior_post(self):
        b = self.board
        self.expect(None, "round", b, 0, reply=BARE)
        kept = {s: self.files(b, seat=s) for s in SEATS}
        self.expect(1, "round", b, 0, "--seats", "openai", "--force",
                    reply="too short")
        out = self.expect(1, "round", b, 0, "--seats", "google", "--force",
                          reply=BARE + " Later.")
        self.assertIn("NOT PUBLISHED: google", out)
        self.assertEqual({s: self.files(b, seat=s) for s in SEATS}, kept)
        failed = A.attempt_dir(b, "openai", 1) / "openai.meta.json"
        self.assertTrue(json.loads(failed.read_text())["failed"])
        self.assertEqual((A.attempt_dir(b, "google", 1) / "google.md"
                          ).read_text(), BARE + " Later.")
        self.assertEqual(self.launches(), ["claude"] * 4)

    def test_legacy_artifacts_are_counted_kept_and_stale_json_never_pairs(self):
        (self.board / "r0").mkdir()
        for name, body in (("openai.md", "old post"), ("google.md", "old post"),
                           ("openai.json", '{"bottom_line": "stale"}'),
                           ("openai.meta.json", {"failed": True, "attempts": [{}]}),
                           ("google.meta.json", {"attempts": [{"ok": False}, {"ok": True}]})):
            (self.board / "r0" / name).write_text(body if isinstance(body, str) else
                                                  json.dumps(body))
        legacy = self.files(self.board)
        self.expect(5, "round", self.board, 0)  # openai needs --seats
        with mock.patch.object(A, "preserve", side_effect=OSError("EIO")):
            self.assertIn("legacy round:0", self.expect(
                5, "round", self.board, 0, "--seats", "openai"))
        self.expect(None, "round", self.board, 0, "--seats", "openai", reply=BARE)
        self.assertEqual(self.files(A.seat_dir(self.board, "openai"),
                                    "legacy-round-0"), legacy)
        self.assertEqual(set(self.files(self.board)), {"openai.md", "openai.meta.json"})
        self.assertEqual(C.read_post(self.board, 0, "openai")["text"], BARE)
        self.assertEqual(A.records(self.board, "openai")[0]["legacy"], 1)
        self.expect(5, "round", self.board, 0, "--seats", "openai", "--force")
        out = self.expect(5, "round", self.board, 0, "--seats", "google", "--force")
        self.assertIn("round:0 x2", out)  # its old route fallthrough spent the extra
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
            for path in (b / "r0" / "openai.md", b / "r0" / "logs" / "openai.claude.log"):
                path.write_text("newer")
            out = self.expect(5, "round", b, 0, "--seats", "openai", "--force")
            self.assertIn("ambiguous legacy evidence", out)
        self.assertEqual(self.launches(), ["claude"])

    def test_malformed_gapped_or_ambiguous_ledgers_fail_closed(self):
        b = self.board
        self.expect(None, "round", b, 0, "--seats", "openai")
        self.expect(1, "round", b, 0, "--seats", "google", reply="too short")
        (b / "statement.md").write_text("A.")
        self.expect(3, "ratify", b, "--seats", "openai", reply=REPLY)  # closes round 0
        ledger = A.seat_dir(b, "openai")  # only openai's ledger shows it
        for name, body in (("0002.json", "{not json"),
                           ("0003.json", (ledger / "0000.json").read_text())):
            (ledger / name).write_text(body)
            if name == "0003.json":
                (ledger / "0002.json").unlink()
            for argv in (("round", b, 0, "--seats", "google", "--force"), ("ratify", b)):
                self.assertIn("refusing to guess", self.expect(5, *argv))
        fresh = self.new_board("fresh")
        (fresh / "r0").mkdir()
        (fresh / "r0" / "google.meta.json").write_text("{truncated")
        out = self.expect(5, "round", fresh, 0, "--seats", "google", "--force")
        self.assertIn("ambiguous legacy evidence", out)
        self.assertEqual(len(self.launches()), 3)
        self.assertFalse((b / "votes" / "p2").exists())

    def test_torn_publication_reads_as_missing_and_blocks_a_relaunch(self):
        b = self.board
        import audit
        self.expect(None, "round", b, 0, "--seats", "google", reply=BARE)
        os.environ["FAKE_REPLY"] = REPLY2
        copy, done, r0 = A._copy, [], b / "r0"
        for seat, slot in (("openai", 0), ("google", 1)):  # first, then over BARE
            def interrupted(src, dst, seat=seat):  # only seat's meta is copied
                if done or not Path(dst).name.startswith(seat):
                    raise OSError("interrupted after the meta was replaced")
                done.append(copy(src, dst))
            del done[:]
            with mock.patch.object(A, "_copy", interrupted):
                self.expect(1, "round", b, 0, "--seats", seat, "--force")
            self.assertEqual(json.loads((r0 / (seat + ".meta.json")).read_text())[
                "reservation"]["slot"], slot)
            self.assertIsNone(C.read_post(b, 0, seat))
            self.assertEqual(audit._post_status(r0, seat, "claims")[0], "missing")
        self.assertEqual((r0 / "google.md").read_text(), BARE)
        # openai's complete attempt awaits settlement: a recovery error, or
        # the recovery itself, refuses its unspent extra.
        with mock.patch.object(A, "_copy", side_effect=OSError("EIO")):
            self.assertIn("cannot settle", self.expect(
                5, "round", b, 0, "--seats", "openai"))
        self.assertIn("already has a complete", self.expect(
            5, "round", b, 0, "--seats", "openai", "--force"))
        self.assertEqual(len(self.launches()), 3)
        for seat, slot in (("openai", 0), ("google", 1)):
            post = C.read_post(b, 0, seat)
            self.assertEqual((post["text"], post["meta"]["reservation"]["slot"]),
                             (REPLY2, slot))
        (r0 / "google.meta.json").unlink()  # a first publication cut short
        self.assertIsNone(C.read_post(b, 0, "google"))
        # The vote counted is the one the meta names: a JSON read before a
        # concurrent replacement is never paired with the replacement's meta.
        vote, real = A.attempt_dir(b, "openai", 0), A._bytes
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
            self.expect(None, "round", self.board, 0)
        self.assertTrue(all(C.read_post(self.board, 0, s) for s in SEATS))

    def test_reservations_never_replace_and_need_durable_storage(self):
        launches, synced, real_sync = self.board / "launches", [], A._fsync_dir
        launches.mkdir()  # a racer made it and has not synced the board yet
        with mock.patch.object(A, "_fsync_dir", lambda d: synced.append(d)
                               or real_sync(d)):
            first = A.reserve(self.board, "openai", "round:0", False)
        self.assertEqual(synced, [launches / "openai", launches, self.board])
        real, stale = A.records, iter([[]])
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
            self.assertIn("directory fsync", self.expect(5, "round", b, 0))
        self.assertEqual(len(self.launches()), 0)

    def test_admission_refuses_the_whole_command_before_any_launch(self):
        b = self.board
        self.expect(1, "round", b, 0, "--seats", "openai", reply="too short")
        real = A.reserve

        def contended(board, seat, stage, explicit):
            if seat == "openai":  # another command spends the extra first
                real(board, seat, stage, True)
            return real(board, seat, stage, explicit)
        os.environ["FAKE_REPLY"] = REPLY
        with mock.patch.object(A, "reserve", contended):
            out = self.expect(5, "round", b, 0, "--seats", "google,openai")
        self.assertEqual(len(self.launches()), 1)
        self.assertIn("nothing was launched", out)
        self.assertEqual([r["void"] for r in A.records(b, "google")], [True])
        self.expect(None, "round", b, 0, "--seats", "google")
        self.assertEqual([(r["kind"], r["void"]) for r in A.records(b, "google")],
                         [("stage", True), ("stage", False)])
        (b / "statement.md").write_text("A.")
        with mock.patch.object(A, "reserve", side_effect=A.Refused("taken")):
            out = self.expect(5, "ratify", b, "--seats", "google")
        self.assertEqual(len(self.launches()), 2)
        self.assertNotIn("Ratification pass", out)  # no tally of old votes

    def test_failed_ratification_is_rerun_never_replaced_by_a_new_pass(self):
        for b, no, says in ((self.board, "too short", "--seats google --pass 1"),
                            (self.new_board("refused"), NO, "stops INCOMPLETE")):
            self.expect(None, "round", b, 0, reply=REPLY)
            (b / "statement.md").write_text("A.")
            self.expect(3, "ratify", b, "--seats", "openai", reply=OBJECT)
            self.expect(3, "ratify", b, "--seats", "google", reply=no)
            os.environ["FAKE_REPLY"] = REPLY
            self.expect(5, "ratify", b)  # an objection, but google never voted
            self.assertIn(says, self.expect(5, "ratify", b, "--pass", 2))
        self.assertEqual(len(self.launches()), 8)
        self.expect(None, "ratify", self.board, "--seats", "google")
        self.assertEqual({r["stage"] for s in SEATS for r in A.records(
            self.board, s)}, {"round:0", "ratify:1"})
        self.assertFalse((self.board / "votes" / "p2").exists())
        real = A._bytes  # a vote JSON read before a concurrent replacement
        with mock.patch.object(A, "_bytes", lambda path: b'{"vote": "object"}' if str(
                path).endswith("p1/openai.json") else real(path)):
            self.assertIn("| openai | ? | missing |", self.expect(3, "tally", self.board))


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
        b = self.board
        os.environ.update(FAKE_SLEEP="1", FAKE_REPLY=BARE)
        procs = [self.sub("round", b, 0) for _ in range(3)]
        codes = sorted(self.finish(p)[0] for p in procs)
        self.assertEqual(self.launches(), ["claude", "claude"], codes)
        os.environ["FAKE_REPLY"] = REPLY
        procs = [self.sub("round", b, 0, "--seats", "openai", "--force")
                 for _ in range(3)]
        codes = sorted(self.finish(p)[0] for p in procs)
        self.assertEqual(len(self.launches()), 3, codes)
        self.assertEqual(codes[0], 0)
        self.assertTrue(all(codes[1:]), codes)
        self.assertEqual([len(A.records(b, s)) for s in SEATS], [2, 1])
        self.assertEqual(C.read_post(b, 0, "openai")["text"], REPLY)

    def test_crashes_before_and_after_spawn_spend_the_launch(self):
        b = self.board
        (b / "r0").write_text("")  # blocks r0/packets: fails before admission
        with self.assertRaises(OSError):
            run("round", b, 0)
        (b / "r0").unlink()
        self.assertFalse((b / "launches").exists())
        code, out = self.finish(self.sub("round", b, 0, "--seats",
                                         "openai", wrapper=CRASH))
        self.assertEqual((code, self.launches()), (9, []), out)
        os.environ["FAKE_KILL_PARENT"] = "1"
        code, out = self.finish(self.sub("round", b, 0, "--seats", "google"))
        self.assertEqual((code, self.launches()), (-9, ["claude"]), out)
        del os.environ["FAKE_KILL_PARENT"]
        for seat in SEATS:
            self.assertEqual(len(A.records(b, seat)), 1)
            self.assertFalse((A.attempt_dir(b, seat, 0) /
                              (seat + ".meta.json")).exists())
        self.expect(5, "round", b, 0)
        self.expect(None, "round", b, 0, "--seats", "openai,google")
        self.expect(5, "round", b, 0, "--seats", "openai", "--force")
        self.assertEqual(len(self.launches()), 3)


if __name__ == "__main__":
    unittest.main()
