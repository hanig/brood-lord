"""Direct checks of bounded read-challenge slices in brood-conclave audit.py.

    python3 -m unittest tests.test_conclave_slices

Answers and digests are recomputed here from raw bytes (LF split, UTF-8 decode, code-point
slice, hashlib), independently of audit.py. Property checks use random.Random(SEED) with
SEED = 20261214 over 200 seeds per line and a fixed list of line shapes. Mark checks use
unicodedata.category, so marks of combining class zero (Mc U+093E, Mn U+FE0F, Me U+20DD)
count as well as ordinary combining marks. No grapheme-cluster claim is made or tested.
Selection is compared with a slow reference: exhaustively over " a\u0301" up to length 6
with patched bounds (width 1-4, minimum 1-3), and on 12 random.Random(SEED) lines at the
real bounds. Scratch memory is measured with tracemalloc on one 56,000-code-point line.
"""

import hashlib
import itertools
import json
import os
import random
import sys
import tempfile
import tracemalloc
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "brood-conclave" / "scripts"))

import audit  # noqa: E402

SEED, WIDTH, MIN = 20261214, 320, 12
OLD_KEYS = {"path", "line", "expected_sha256"}
NEW_KEYS = OLD_KEYS | {"start", "end"}


def compact_json(size, rng):
    """One compact JSON line of exactly `size` code points, mixed ASCII and non-ASCII."""
    alphabet = "abcdefghij0123456789 ,:\u00e9\U0001f600"
    base = json.dumps({"rows": [], "note": ""}, separators=(",", ":"))
    filler = "".join(rng.choice(alphabet) for _ in range(size - len(base)))
    line = json.dumps({"rows": [], "note": filler}, separators=(",", ":"), ensure_ascii=False)
    assert len(line) == size, len(line)
    return line


def is_mark(char):
    return unicodedata.category(char).startswith("M")


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def reference_span(line, seed, short, width, need):
    """A slow independent statement of the selection rule: for each usable start, scan ends
    downward from the window edge; then the seeded fitting window, else the first tail."""
    def usable_end(e):
        return not line[e - 1].isspace() and (e == len(line) or not any_mark(line[e]))
    spans = []
    for s in range(len(line)):
        if line[s].isspace() or any_mark(line[s]):
            continue
        e = next((e for e in range(min(s + width, len(line)), s, -1) if usable_end(e)), None)
        if e is not None:
            spans.append((s, e, sum(not c.isspace() for c in line[s:e]), s + width <= len(line)))
    if short and spans:
        need = min(need, max(span[2] for span in spans))
    kept = [span for span in spans if span[2] >= need]
    full = [span[:2] for span in kept if span[3]]
    return full[seed % len(full)] if full else (kept[0][:2] if kept else None)


def any_mark(char):
    return is_mark(char) or unicodedata.combining(char) != 0


class Slices(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))

    def choose(self, data, board="b", tree="t"):
        (self.root / "f.txt").write_bytes(data)
        return audit.choose_challenge(self.root, [{"path": "f.txt", "in_scope": True}], board, tree)

    def line_of(self, data, challenge):
        """The raw LF-split line (one based), decoded independently of audit.py."""
        return data.split(b"\n")[challenge["line"] - 1].decode("utf-8")

    def check_slice(self, data, challenge):
        """Bounds, nontrivial ends, independent digest; return the expected answer."""
        line = self.line_of(data, challenge)
        self.assertEqual(set(challenge), NEW_KEYS)
        start, end = challenge["start"], challenge["end"]
        self.assertTrue(0 <= start < end <= len(line) and end - start <= WIDTH, challenge)
        text = line[start:end]
        self.assertEqual(challenge["expected_sha256"], sha(text))
        self.assertFalse(text[0].isspace() or text[-1].isspace(), repr(text[:20]))
        self.assertFalse(is_mark(text[0]) or (end < len(line) and is_mark(line[end])), challenge)
        self.assertGreaterEqual(sum(not c.isspace() for c in text), MIN)
        self.assertTrue(audit.challenge_passed(challenge, text))
        for wrong in (line, line.strip(), " " + text, text + " ", text + "\n",
                      text[:-1], text[1:], text[:-1] + ("x" if text[-1] != "x" else "y")):
            if wrong != text:  # a padded line's slice can be its whole stripped content
                self.assertFalse(audit.challenge_passed(challenge, wrong), repr(wrong[:40]))
        return text

    def test_observed_compact_line_sizes_get_bounded_slices(self):
        rng = random.Random(SEED)
        for size in (24808, 16591):
            line = compact_json(size, rng)
            data = ("short\n" + line + "\n").encode("utf-8")
            challenge = self.choose(data)
            self.assertEqual(challenge["line"], 2)
            self.check_slice(data, challenge)
            self.assertEqual(challenge, self.choose(data))  # deterministic
            self.assertNotIn(self.line_of(data, challenge)[challenge["start"]:challenge["end"]],
                             audit.challenge_request(challenge))

    def test_boundaries_keep_whole_line_rule_up_to_the_limit(self):
        # The limit is on the raw line: indentation and trailing spaces count toward it.
        for size, kind in ((319, OLD_KEYS), (320, OLD_KEYS), (321, NEW_KEYS)):
            for pad in ("", "    "):
                body = "".join(chr(ord("a") + i % 26) for i in range(size - 2 * len(pad)))
                data = (pad + body + pad + "\n").encode("utf-8")
                challenge = self.choose(data)
                self.assertEqual(set(challenge), kind, (size, pad))
                if kind is OLD_KEYS:  # the unchanged whole-line rule strips
                    self.assertEqual(challenge["expected_sha256"], sha(body))
                    self.assertTrue(audit.challenge_passed(challenge, pad + body + " "))
                    self.assertFalse(audit.challenge_passed(challenge, body[:-1]))
                else:
                    self.check_slice(data, challenge)

    def test_unicode_crlf_and_invalid_bytes(self):
        long_ascii = "".join("tok%03d " % i for i in range(60))
        cases = {
            "astral": ("\U0001f600a" * 300).encode("utf-8"),
            "combining": ("e\u0301x" * 200).encode("utf-8"),
            "u2028": ("abc\u2028" + long_ascii + "\nend\n").encode("utf-8"),
            "crlf": (long_ascii + "\r\n" + long_ascii + "\r\n").encode("utf-8"),
            "invalid": b"\xff" + b"bad" * 200 + b"\n" + long_ascii.encode() + b"\n",
        }
        for name, data in cases.items():
            challenge = self.choose(data)
            text = self.check_slice(data, challenge)
            line = self.line_of(data, challenge)
            self.assertFalse(unicodedata.combining(text[0]), name)
            end = challenge["end"]
            self.assertFalse(end < len(line) and unicodedata.combining(line[end]), name)
            if name == "astral":
                self.assertEqual(len(text.encode("utf-8")), 4 * text.count("\U0001f600") + text.count("a"))
            if name == "u2028":  # LF-only numbering: U+2028 does not start a line
                self.assertEqual(challenge["line"], 1)
            if name == "crlf":
                self.assertNotIn("\r", text)
            if name == "invalid":  # the undecodable line is skipped yet still numbered
                self.assertEqual(challenge["line"], 2)
        short = self.choose(b"x = compute(1)\r\n")  # short CRLF line: old whole-line rule
        self.assertEqual(set(short), OLD_KEYS)
        self.assertTrue(audit.challenge_passed(short, "x = compute(1)"))

    def test_padded_lines_never_yield_blank_ranges(self):
        rng = random.Random(SEED)
        shapes = [" " * 3000 + "q" * 400 + " " * 3000,
                  "\t" * 50 + "ab " * 150 + "\u3000" * 500,
                  "a" * 20 + " " * 1000 + "b" * 400,
                  "x " * 400, " " * 1000 + "z\u093e" * 30,
                  "".join(rng.choice(" \t\u00a0ab\U0001f600\u0301\u093e\ufe0f\u20dd")
                          for _ in range(2000))]
        for shape in shapes:
            for seed in range(200):
                span = audit._challenge_span(shape, seed)
                if span is None:
                    continue
                start, end = span
                text = shape[start:end]
                self.assertTrue(0 <= start < end <= len(shape) and end - start <= WIDTH)
                self.assertFalse(text[0].isspace() or text[-1].isspace())
                self.assertFalse(is_mark(text[0]))
                self.assertFalse(end < len(shape) and is_mark(shape[end]))
                self.assertGreaterEqual(sum(not c.isspace() for c in text), MIN)
        self.assertIsNone(audit._challenge_span("a" + " " * 5000 + "b", 0))
        # A long line with no usable slice moves to the next pool line, not a blank one.
        data = ("abcdef" + " " * 5000 + "ghijkl\n" + "y" * 400 + "\n").encode("utf-8")
        for board in ("b1", "b2", "b3"):
            challenge = self.choose(data, board=board)
            self.assertEqual(challenge["line"], 2)
            self.check_slice(data, challenge)

    def test_zero_class_marks_are_never_split(self):
        for mark in ("\u093e", "\ufe0f", "\u20dd"):  # Mc, Mn, Me, all combining class 0
            self.assertEqual(unicodedata.combining(mark), 0)
            self.assertTrue(is_mark(mark))
        line = "\u0915\u093e" + "a" * 319  # the reviewed revision answered (1, 321) here
        self.assertEqual(audit._challenge_span(line, 1), (0, 320))
        for mark in ("\u093e", "\ufe0f", "\u20dd", "\u0301"):
            shape = "x" + (mark + "y") * 300
            for seed in range(200):
                start, end = audit._challenge_span(shape, seed)
                self.assertFalse(is_mark(shape[start]), (hex(ord(mark)), seed))
                self.assertFalse(end < len(shape) and is_mark(shape[end]), (hex(ord(mark)), seed))
            data = ("k" + "\u0915\u093e" * 300 + "\n").encode("utf-8")
            for board in ("b1", "b2", "b3", "b4"):
                self.check_slice(data, self.choose(data, board=board))

    def test_tail_slices_and_padded_long_lines(self):
        cases = (("a" + " " * 400 + "b" * 12, (401, 413)),  # only the tail is usable
                 ("b" * 12 + " " * 400 + "a", (0, 12)),  # only the head is usable
                 (" " * 24600 + "ok-used-value", (24600, 24613)),
                 (" " * 8 + "c" * 315, (8, 323)))  # whole content, not a short tail
        for line, span in cases:
            data = (line + "\n").encode("utf-8")
            for board in ("b1", "b2", "b3"):
                challenge = self.choose(data, board=board)
                self.assertEqual((challenge["start"], challenge["end"]), span, line[:20])
                self.check_slice(data, challenge)
        dense = ("q" * 400 + "\n").encode("utf-8")  # a dense line gets the full width
        for board in ("b%d" % i for i in range(20)):
            challenge = self.choose(dense, board=board)
            self.assertEqual(challenge["end"] - challenge["start"], WIDTH)

    def test_sparse_long_lines_fall_back_to_short_lines(self):
        sparse = "abcdef" + " " * 5000 + "ghijkl"
        data = (sparse + "\nx = 1\n").encode("utf-8")
        for board in ("b1", "b2", "b3"):
            challenge = self.choose(data, board=board)
            self.assertEqual(challenge, {"path": "f.txt", "line": 2, "expected_sha256": sha("x = 1")})
            self.assertTrue(audit.challenge_passed(challenge, " x = 1 "))
        # A padded short line is still bounded, and asks for all of its content.
        data = (" " * 500 + "ok" + " " * 500 + "\n").encode("utf-8")
        challenge = self.choose(data)
        self.assertEqual((challenge["start"], challenge["end"]), (500, 502))
        self.assertTrue(audit.challenge_passed(challenge, "ok"))
        self.assertFalse(audit.challenge_passed(challenge, " ok"))
        self.assertIsNone(audit._challenge_span("a" + " " * 400 + "b", 0))
        self.assertEqual(audit._challenge_span("a" + " " * 400 + "b", 0, short=True), (0, 1))

    def test_corrupt_coordinates_never_fall_back_to_whole_line(self):
        line = "w" * 400
        whole = {"path": "f.txt", "line": 1, "expected_sha256": sha(line)}
        self.assertTrue(audit.challenge_passed(whole, line))  # positive control
        for bad in ({"start": 0}, {"end": 320}, {"start": "0", "end": 320},
                    {"start": True, "end": 320}, {"start": 0, "end": 320.0},
                    {"start": -1, "end": 300}, {"start": 5, "end": 5}, {"start": 9, "end": 4},
                    {"start": 0, "end": 321}, {"start": 0, "end": 400},
                    {"start": None, "end": None}):
            self.assertFalse(audit.challenge_passed(dict(whole, **bad), line), bad)
            self.assertFalse(audit.challenge_passed(dict(whole, **bad), line[:320]), bad)

    def test_old_long_whole_line_challenge_still_verifies(self):
        line = "  " + "z" * 900 + "  "
        old = {"path": "f.txt", "line": 1, "expected_sha256": sha(line.strip())}
        self.assertTrue(audit.challenge_passed(old, line))
        self.assertTrue(audit.challenge_passed(old, line.strip()))
        self.assertFalse(audit.challenge_passed(old, line.strip()[:WIDTH]))
        self.assertEqual(audit.challenge_request(old), "that whole line")

    def test_lone_surrogate_answer_fails_without_crashing(self):
        line = "s" * 400
        whole = {"path": "f.txt", "line": 1, "expected_sha256": sha(line)}
        part = dict(whole, start=0, end=320, expected_sha256=sha(line[:320]))
        for challenge, answer in ((whole, "\ud800"), (part, "\ud800" * 320)):
            self.assertFalse(audit.challenge_passed(challenge, answer))

    def test_selection_matches_independent_reference(self):
        # Exhaustive over a three-letter alphabet up to length 6 with small patched bounds,
        # then random.Random(SEED) lines at the real bounds.
        cases = [("".join(t), w, m) for k in range(7) for t in itertools.product(" a\u0301", repeat=k)
                 for w in (1, 2, 3, 4) for m in (1, 2, 3)]
        rng = random.Random(SEED)
        alphabet = "  \tab\u00e9\U0001f600\u0301\u093e\ufe0f"
        cases += [("".join(rng.choice(alphabet) for _ in range(rng.randrange(321, 700))), WIDTH, MIN)
                  for _ in range(12)]
        cases += [(" " * 400 + "ab" * 6 + " " * 9, WIDTH, MIN), ("a" + " " * 330 + "b" * 11, WIDTH, MIN)]
        for line, width, need in cases:
            with mock.patch.object(audit, "CHALLENGE_MAX_CODE_POINTS", width), \
                    mock.patch.object(audit, "CHALLENGE_MIN_CHARS", need):
                for short in (False, True):
                    for seed in (0, 1, 7, 2 ** 255 + 3):
                        self.assertEqual(audit._challenge_span(line, seed, short),
                                         reference_span(line, seed, short, width, need),
                                         (line[:40], width, need, short, seed))

    def test_selection_scratch_memory_does_not_grow_with_the_line(self):
        # The reviewed revision kept per-code-point lists and every span: about 237 MiB
        # traced for one 1,000,000-code-point line, and several MiB for this one.
        line = "".join("k%05d:" % i for i in range(8000))  # 56,000 code points, dense
        span = audit._challenge_span(line, 3)  # warm caches outside the trace
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        self.assertEqual(audit._challenge_span(line, 3), span)
        self.assertEqual(audit._challenge_span(line, 3, short=True), span)
        self.assertLess(tracemalloc.get_traced_memory()[1], 16 * WIDTH)

    def test_request_names_offsets_but_never_text_or_digest(self):
        data = ("k" * 50 + "".join("v%04d" % i for i in range(200)) + "\n").encode("utf-8")
        challenge = self.choose(data)
        request = audit.challenge_request(challenge)
        self.assertIn("[%d, %d)" % (challenge["start"], challenge["end"]), request)
        self.assertIn("zero-based", request)
        self.assertNotIn(challenge["expected_sha256"], request)
        self.assertNotIn(self.line_of(data, challenge)[challenge["start"]:challenge["end"]][:20],
                         request)


if __name__ == "__main__":
    unittest.main()
