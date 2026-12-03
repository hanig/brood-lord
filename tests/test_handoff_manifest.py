#!/usr/bin/env python3
"""Tests for content-hashed artifact manifests in handoff.py.

The blind spot these close: a 100-byte artifact overwritten with 100 different
bytes kept its size, so `resume` reported HANDOFF_CLEAN about bytes nobody had
looked at. Two rules hold it shut without making pointer-only handoff read
payloads: a recorded digest is reported as recorded, never as verified, until
`--verify-hashes` re-reads the bytes; and a manifest's own body digest is
checked, so an edited manifest cannot vouch for anything.

    python3 tests/test_handoff_manifest.py
"""

import hashlib
import importlib.util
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
from unittest.mock import patch

from tests.watchdog_guard import guarded_main

REPO = Path(__file__).resolve().parent.parent
HANDOFF = REPO / "skills" / "brood-portable-handoff" / "scripts" / "handoff.py"
CONTRACT = REPO / "skills" / "brood-verified-workflow" / "scripts" / "contract.py"
SPEC = importlib.util.spec_from_file_location("handoff_manifest", HANDOFF)
H = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(H)

CLEAN, DRIFTED, ELSEWHERE, MALFORMED = 0, 1, 2, 3
USAGE = 64


def handoff(*argv):
    out, err = io.StringIO(), io.StringIO()
    code = 0
    with patch.object(sys, "argv", ["handoff.py", *map(str, argv)]), \
            redirect_stdout(out), redirect_stderr(err):
        try:
            guarded_main(H.main)
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
    return code, out.getvalue(), err.getvalue()


def payload_reads_forbidden():
    """Fail loudly if anything hashes a payload."""
    return patch.object(H, "sha256_file",
                        side_effect=AssertionError("payload bytes were read"))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.run_dir = self.tmp / "run"
        self.out = self.work / "out.bin"
        self.out.write_bytes(bytes(range(100)))
        self.ckpt = self.work / "ckpt"
        self.ckpt.mkdir()
        for i in range(3):
            (self.ckpt / f"shard{i}.bin").write_bytes(bytes([i]) * 50)
        r = subprocess.run(
            [sys.executable, str(CONTRACT), "init", str(self.run_dir),
             "--command", "true", "--cwd", str(self.work),
             "--output", "out.bin", "--output", "ckpt"],
            capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.hf = self.tmp / "handoff.json"
        self.manifest = self.tmp / "manifest.json"

    def hash_manifest(self, *paths):
        code, out, err = handoff("hash-manifest", "--out", self.manifest,
                                 "--root", self.work,
                                 *(paths or (self.out, self.ckpt)))
        self.assertEqual(code, 0, out + err)
        return json.loads(self.manifest.read_text())

    def capture(self, *extra, expect=0):
        code, out, err = handoff("capture", self.run_dir, "--out", self.hf,
                                 "--cwd", self.tmp, *extra)
        self.assertEqual(code, expect, out + err)
        return code, out, err

    def resume(self, *extra):
        code, out, err = handoff("resume", self.hf, "--cwd", self.tmp,
                                 "--json", *extra)
        report = json.loads(out)
        self.assertEqual(report["exit_code"], code)
        return code, report

    def status(self, report, path):
        return next(a["status"] for a in report["artifacts"]
                    if a["path"] == str(Path(path).resolve()))

    def pointers(self):
        h = json.loads(self.hf.read_text())
        return {Path(p["path"]).name: p for p in h["runs"][0]["pointers"]}

    def overwrite_same_length(self, path):
        old = path.read_bytes()
        new = bytes((b + 1) % 256 for b in old)
        self.assertEqual(len(old), len(new))
        self.assertNotEqual(old, new)
        path.write_bytes(new)


class TestHashManifest(Base):
    def test_manifest_records_digest_size_and_paths(self):
        m = self.hash_manifest()
        self.assertEqual(m["schema"], "brood_artifact_manifest.v1")
        self.assertEqual(len(m["files"]), 4)
        entry = next(f for f in m["files"] if f["relpath"] == "out.bin")
        self.assertEqual(entry["path"], str(self.out.resolve()))
        self.assertEqual(entry["size"], 100)
        self.assertEqual(entry["sha256"],
                         hashlib.sha256(self.out.read_bytes()).hexdigest())
        self.assertIn(os.path.join("ckpt", "shard2.bin"),
                      [f["relpath"] for f in m["files"]])
        body = json.dumps(sorted(m["files"], key=lambda f: f["path"]),
                          sort_keys=True, separators=(",", ":"))
        self.assertEqual(m["manifest_body_sha256"],
                         hashlib.sha256(body.encode()).hexdigest())
        loaded, err = H.load_manifest(str(self.manifest))
        self.assertIsNone(err)
        self.assertEqual(loaded["files"], m["files"])

    def test_missing_path_is_refused(self):
        code, _, err = handoff("hash-manifest", "--out", self.manifest,
                               self.work / "absent")
        self.assertEqual(code, USAGE)
        self.assertIn("does not exist", err)
        self.assertFalse(self.manifest.exists())

    def test_tampered_manifest_is_rejected_at_capture(self):
        m = self.hash_manifest()
        m["files"][0]["sha256"] = "0" * 64
        self.manifest.write_text(json.dumps(m))
        _, _, err = self.capture("--manifest", self.manifest, expect=USAGE)
        self.assertIn("MANIFEST_INVALID", err)
        self.assertIn("manifest_body_sha256", err)
        self.assertFalse(self.hf.exists())

    def test_other_corruptions_are_rejected(self):
        good = self.hash_manifest()
        cases = {
            "not valid JSON": "{",
            "not a brood_artifact_manifest.v1": dict(good, schema="v0"),
            "exactly": dict(good, files=[dict(good["files"][0], extra=1)]),
            "listed twice": dict(good, files=good["files"][:1] * 2),
        }
        for needle, body in cases.items():
            with self.subTest(case=needle):
                self.manifest.write_text(
                    body if isinstance(body, str) else json.dumps(body))
                _, err = H.load_manifest(str(self.manifest))
                self.assertIn(needle, err or "")

    def test_manifest_edited_after_capture_downgrades_resume(self):
        self.hash_manifest()
        self.capture("--manifest", self.manifest)
        m = json.loads(self.manifest.read_text())
        m["files"][0]["size"] += 1
        self.manifest.write_text(json.dumps(m))
        code, report = self.resume()
        self.assertEqual(code, DRIFTED)
        self.assertTrue(any("MANIFEST_INVALID" in x
                            for x in report["mismatches"]))

    def test_manifest_disagreeing_with_disk_is_refused_at_capture(self):
        self.hash_manifest()
        self.out.write_bytes(b"x" * 101)
        _, _, err = self.capture("--manifest", self.manifest, expect=USAGE)
        self.assertIn("MANIFEST_STALE", err)


class TestPointerOnlyStaysPayloadFree(Base):
    def test_default_capture_and_resume_read_no_payload(self):
        with payload_reads_forbidden():
            self.capture()
            code, report = self.resume()
        self.assertEqual(code, CLEAN)
        self.assertEqual(report["artifacts"], [])
        h = json.loads(self.hf.read_text())
        self.assertNotIn("manifests", h)
        self.assertTrue(all("digests" not in p for p in self.pointers().values()))

    def test_capture_with_manifest_records_digests_without_reading_bytes(self):
        m = self.hash_manifest()
        if os.geteuid() != 0:
            self.out.chmod(0)
            self.addCleanup(self.out.chmod, 0o644)
        with payload_reads_forbidden():
            self.capture("--manifest", self.manifest)
            code, report = self.resume()
        ptr = self.pointers()
        self.assertEqual(ptr["out.bin"]["digest_source"], "manifest")
        self.assertEqual(ptr["out.bin"]["digests"][0]["sha256"],
                         next(f["sha256"] for f in m["files"]
                              if f["relpath"] == "out.bin"))
        self.assertEqual(ptr["ckpt"]["digest_coverage"], "3/3")
        h = json.loads(self.hf.read_text())
        self.assertEqual(h["manifests"][0]["manifest_body_sha256"],
                         m["manifest_body_sha256"])
        self.assertEqual(h["manifests"][0]["matched"], 4)
        self.assertEqual(code, CLEAN)
        for path in (self.out, self.ckpt):
            self.assertEqual(self.status(report, path),
                             "digest_recorded_unverified")
        self.assertNotIn("bytes_verified", json.dumps(report))

    def test_pointer_with_no_digest_is_only_a_size_path_match(self):
        self.hash_manifest(self.out)
        self.capture("--manifest", self.manifest)
        code, report = self.resume("--verify-hashes")
        self.assertEqual(code, CLEAN)
        self.assertEqual(self.status(report, self.out), "bytes_verified")
        self.assertEqual(self.status(report, self.ckpt), "size_path_match")
        self.assertTrue(any("size_path_match" in n for n in report["notes"]))


class TestEqualLengthOverwrite(Base):
    def test_hundred_byte_overwrite_is_content_drift(self):
        self.capture("--hash-artifacts")
        self.assertEqual(self.pointers()["out.bin"]["digest_source"], "capture")
        self.overwrite_same_length(self.out)

        code, report = self.resume()
        self.assertEqual(code, CLEAN, "size-only resume cannot see this")
        self.assertEqual(self.status(report, self.out),
                         "digest_recorded_unverified")

        code, report = self.resume("--verify-hashes")
        self.assertEqual(code, DRIFTED)
        self.assertNotEqual(report["state"], "HANDOFF_CLEAN")
        self.assertEqual(self.status(report, self.out), "CONTENT_DRIFT")
        self.assertTrue(any("CONTENT_DRIFT" in m for m in report["mismatches"]))
        self.assertEqual(self.status(report, self.ckpt), "bytes_verified")

    def test_unmodified_bytes_verify_clean(self):
        self.capture("--hash-artifacts")
        code, report = self.resume("--verify-hashes")
        self.assertEqual(code, CLEAN)
        self.assertEqual(report["state"], "HANDOFF_CLEAN")
        for path in (self.out, self.ckpt):
            self.assertEqual(self.status(report, path), "bytes_verified")

    def test_overwrite_inside_a_manifested_directory_is_content_drift(self):
        self.hash_manifest()
        self.capture("--manifest", self.manifest)
        self.overwrite_same_length(self.ckpt / "shard1.bin")
        code, report = self.resume("--verify-hashes")
        self.assertEqual(code, DRIFTED)
        self.assertEqual(self.status(report, self.ckpt), "CONTENT_DRIFT")
        self.assertEqual(self.status(report, self.out), "bytes_verified")

    def test_text_output_names_the_status(self):
        self.capture("--hash-artifacts")
        self.overwrite_same_length(self.out)
        code, out, _ = handoff("resume", self.hf, "--cwd", self.tmp,
                               "--verify-hashes")
        self.assertEqual(code, DRIFTED)
        self.assertTrue(out.startswith("HANDOFF_DRIFTED"))
        self.assertIn(f"artifact CONTENT_DRIFT: {self.out.resolve()}", out)

    def test_unreadable_bytes_are_never_verified(self):
        if os.geteuid() == 0:
            self.skipTest("root can read a mode-000 file")
        self.capture("--hash-artifacts")
        self.out.chmod(0)
        self.addCleanup(self.out.chmod, 0o644)
        code, report = self.resume("--verify-hashes")
        self.assertEqual(code, ELSEWHERE)
        self.assertEqual(self.status(report, self.out),
                         "digest_recorded_unverified")

    def test_each_file_is_read_once_though_several_pointers_name_it(self):
        # init --output yields a declared output plus exists and min_size
        # predicates on it: three pointers, one set of bytes.
        self.capture()
        pointers = json.loads(self.hf.read_text())["runs"][0]["pointers"]
        self.assertEqual(sum(p["declared"] == "out.bin" for p in pointers), 3)
        with patch.object(H, "sha256_file", wraps=H.sha256_file) as spy:
            self.capture("--hash-artifacts")
            self.assertEqual(spy.call_count, 4)
            spy.reset_mock()
            self.resume("--verify-hashes")
            self.assertEqual(spy.call_count, 4)

    def test_oversized_artifacts_are_not_hashed_at_capture(self):
        _, _, err = self.capture("--hash-artifacts", "--hash-limit-mb", "0")
        self.assertIn("above --hash-limit-mb", err)
        self.assertTrue(all("digests" not in p for p in self.pointers().values()))

    def test_a_malformed_recorded_digest_is_malformed(self):
        self.capture("--hash-artifacts")
        h = json.loads(self.hf.read_text())
        h["runs"][0]["pointers"][0]["digests"][0]["sha256"] = "zz"
        self.hf.write_text(json.dumps(h))
        code, report = self.resume("--verify-hashes")
        self.assertEqual(code, MALFORMED)


class TestPartialDirectoryManifest(Base):
    """A manifest naming A says nothing about B. A directory holding A and B
    must never verify on A's digest alone."""

    def setUp(self):
        super().setUp()
        (self.ckpt / "shard2.bin").unlink()
        self.a, self.b = self.ckpt / "shard0.bin", self.ckpt / "shard1.bin"

    def test_capture_refuses_a_manifest_missing_a_directory_file(self):
        self.hash_manifest(self.out, self.a)
        with payload_reads_forbidden():
            _, _, err = self.capture("--manifest", self.manifest, expect=USAGE)
        self.assertIn("MANIFEST_INCOMPLETE", err)
        self.assertIn(str(self.b.resolve()), err)
        self.assertFalse(self.hf.exists())

    def test_uncovered_equal_length_overwrite_is_never_verified(self):
        # A handoff carrying A's digest only, as the previous capture wrote
        # one: resume must not let it vouch for B.
        self.hash_manifest()
        self.capture("--manifest", self.manifest)
        h = json.loads(self.hf.read_text())
        for ptr in h["runs"][0]["pointers"]:
            if ptr.get("is_dir"):
                ptr["digests"] = [d for d in ptr["digests"]
                                  if d["path"] == str(self.a.resolve())]
                ptr["digest_coverage"] = "1/2"
        self.hf.write_text(json.dumps(h))
        self.overwrite_same_length(self.b)

        code, report = self.resume("--verify-hashes")
        self.assertEqual(code, DRIFTED)
        self.assertNotEqual(report["state"], "HANDOFF_CLEAN")
        self.assertEqual(self.status(report, self.ckpt), "CONTENT_DRIFT")
        self.assertTrue(any(str(self.b.resolve()) in m and "no recorded digest"
                            in m for m in report["mismatches"]))
        self.assertEqual(self.status(report, self.out), "bytes_verified")

    def test_a_file_added_after_capture_is_content_drift(self):
        self.capture("--hash-artifacts")
        (self.ckpt / "extra.bin").write_bytes(b"")   # size unchanged
        code, report = self.resume()
        self.assertEqual(code, CLEAN, "size-only resume cannot see this")
        code, report = self.resume("--verify-hashes")
        self.assertEqual(code, DRIFTED)
        self.assertEqual(self.status(report, self.ckpt), "CONTENT_DRIFT")

    def test_directory_check_survives_base_rebasing(self):
        self.capture("--hash-artifacts")
        moved = self.tmp / "moved"
        shutil.move(str(self.work), str(moved / "work"))
        shutil.move(str(self.run_dir), str(moved / "run"))
        code, report = self.resume("--verify-hashes", "--base", moved)
        self.assertEqual(code, CLEAN, json.dumps(report, indent=1))
        self.assertEqual(
            {a["status"] for a in report["artifacts"]}, {"bytes_verified"})


if __name__ == "__main__":
    unittest.main()
