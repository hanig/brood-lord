"""Offline tests for brood-conclave's subscription CLI transport and Slurm offload.

Fake `claude`, `codex`, `sbatch`, `squeue` and `scancel` executables run as real
processes; the fake CLIs open audit files only where the real CLI could (Claude:
its cwd and --add-dir directories with the Read tool; Codex: read-only sandbox).

    python3 -m unittest tests.test_conclave_subscriptions
"""

import functools
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.watchdog_guard import guarded_main

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "brood-conclave" / "scripts"))

import conclave as C  # noqa: E402
import conclave_slurm as SL  # noqa: E402
import subscriptions as S  # noqa: E402

SECRETS = {"ANTHROPIC_API_KEY": "synthetic-anthropic-value", "OPENAI_API_KEY": "synthetic-openai-value",
           "CLAUDE_CODE_USE_BEDROCK": "1", "AWS_SECRET_ACCESS_KEY": "synthetic-aws-value",
           "CODEX_API_KEY": "synthetic-codex-value", "SOME_VENDOR_AUTH_TOKEN": "synthetic-token-value"}
LOR = {"LOR_SESSION_ID": "synthetic-session", "LOR_TOKEN": "synthetic-lor-value"}
VALUES = [v for v in list(SECRETS.values()) + list(LOR.values()) if v.startswith("synthetic")]

FAKE_CLI = r'''#!%(python)s
import json, os, re, sys
from pathlib import Path
KIND, LOG = %(kind)r, Path(%(log)r)
args = sys.argv[1:]


def record(**entry):
    entry.update(kind=KIND, env=sorted(os.environ), cwd=os.getcwd())
    with open(str(LOG / "calls.jsonl"), "a") as handle:
        handle.write(json.dumps(entry) + "\n")


if args[:2] in (["auth", "status"], ["login", "status"]):
    record(call="auth")
    api = (LOG / "api_login").exists()
    if KIND == "claude":
        print(json.dumps({"loggedIn": True, "authMethod": "console" if api else "claude.ai",
                          "apiProvider": "firstParty"}))
    else:
        sys.stderr.write("Logged in using an API key\n" if api else "Logged in using ChatGPT\n")
    sys.exit(0)
if args[:2] == ["debug", "models"]:
    record(call="discover")
    print(json.dumps([{"slug": "m-codex", "supported_reasoning_levels": [{"effort": "high"}]}]))
    sys.exit(0)
packet = sys.stdin.read()
listed = re.findall(r"^- (/.+?)(?: \(a copy of .*\))?$", packet.split("Read-only audit files")[-1], re.M) \
    if "Read-only audit files" in packet else []
if KIND == "claude":  # Read reaches only cwd and --add-dir directories
    tools = args[args.index("--allowedTools") + 1].split(",")
    roots = [os.getcwd()] + [args[i + 1] for i, a in enumerate(args) if a == "--add-dir"]
    roots = [os.path.realpath(r) for r in roots] if "Read" in tools else []
    allowed = lambda p: any(os.path.realpath(p) == r or os.path.realpath(p).startswith(r + os.sep)
                            for r in roots)
else:  # codex: read-only sandbox, refuses anything else
    if args[args.index("-s") + 1] != "read-only" or 'forced_login_method="chatgpt"' not in args:
        sys.exit(3)
    allowed = lambda p: True
opened, denied, answers = [], [], {}
for stratum, rel, number, rest in re.findall(
        r"(?:- `([^`]+)`: )?[Ff]ile `([^`]+)`(?:,| at) line (\d+)([^\n]*)", packet):
    for root in [p for p in listed if os.path.isdir(p)]:
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            continue
        if not allowed(path):
            denied.append(path)
            continue
        line = open(path, encoding="utf-8").read().split("\n")[int(number) - 1]
        span = re.search(r"code points \[(\d+), (\d+)\)", rest)
        answers[stratum] = line[int(span.group(1)):int(span.group(2))] if span else line.strip()
        opened.append(path)
for path in listed:
    target = path if os.path.isfile(path) else next(
        (os.path.join(d, f) for d, _, fs in os.walk(path) for f in sorted(fs)), None)
    if target and allowed(target):
        open(target, "rb").read()
        opened.append(target)
    elif target:
        denied.append(target)
record(call="run", argv=args, opened=opened, denied=denied)
body = {"bottom_line": "fake", "inspected_scope": ["."], "uninspected_note": "",
        "findings": [], "checklist": {}, "vote": "approve"}
if any(answers):
    body["read_challenge_lines"] = answers
elif answers:
    body["read_challenge_line"] = answers[""]
text = "TAG v9.9.9 URL https://example.invalid/r" if "TAG <tag>" in packet else \
    "A fake seat answer. " * 12 + "\n\n```json\n" + json.dumps(body) + "\n```\n"
if KIND == "codex":
    Path(args[args.index("-o") + 1]).write_text(text)
else:
    print(text)
'''

FAKE_SLURM = r'''#!%(python)s
import json, os, subprocess, sys
from pathlib import Path
TOOL, LOG = %(kind)r, Path(%(log)r)
args = sys.argv[1:]
mode = (LOG / "sbatch_mode").read_text().strip() if (LOG / "sbatch_mode").exists() else "run"
entry = {"tool": TOOL, "argv": args, "env": sorted(os.environ)}
if TOOL == "sbatch":
    entry["script"] = open(args[-1]).read()
with open(str(LOG / "slurm.jsonl"), "a") as handle:
    handle.write(json.dumps(entry) + "\n")
if TOOL == "sbatch":
    if mode == "fail":
        sys.stderr.write("sbatch: error: Batch job submission failed\n")
        sys.exit(1)
    if mode == "run":  # the job runs before sbatch returns, with --export=NONE's bare env
        opts = dict(a[2:].split("=", 1) for a in args if a.startswith("--") and "=" in a)
        (LOG / "node-tmp").mkdir(exist_ok=True)
        subprocess.run(["/bin/bash", args[-1]], cwd=opts["chdir"], env={
            "PATH": "/usr/bin:/bin", "SLURM_JOB_ID": "4242", "SLURM_JOB_NAME": opts["job-name"],
            "TMPDIR": str(LOG / "node-tmp")})
    print("4242;fake")
elif TOOL == "squeue":
    print("PENDING" if mode == "pending" else "")
elif TOOL == "sinfo":
    print("short* up\nshort_batch up")
'''


def install(folder, template, kinds, log):
    folder.mkdir(parents=True, exist_ok=True)
    for kind in kinds:
        path = folder / kind
        path.write_text(template % {"python": sys.executable, "kind": kind, "log": str(log)})
        path.chmod(0o755)


def fake_env(root, slurm=False, **extra):
    """A minimal environment with fake CLIs (and optionally Slurm tools) on PATH."""
    log = root / "log"
    log.mkdir(exist_ok=True)
    install(root / "bin", FAKE_CLI, ("claude", "codex"), log)
    install(root / "slurm", FAKE_SLURM, ("sbatch", "squeue", "scancel", "sinfo"), log)
    path = [str(root / "bin")] + ([str(root / "slurm")] if slurm else []) + ["/usr/bin", "/bin"]
    (root / "home").mkdir(exist_ok=True)
    env = dict(SECRETS, PATH=os.pathsep.join(path), HOME=str(root / "home"),
               XDG_STATE_HOME=str(root / "state"), LANG="C.UTF-8", TMPDIR=str(root))
    env.update(extra)
    return env


def calls(root, name="calls.jsonl"):
    path = root / "log" / name
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class Policy(unittest.TestCase):
    def test_child_env_strips_billing_and_keeps_managed_overrides(self):
        env = dict(SECRETS, HOME="/h", LANG="C.UTF-8", PATH="bin::/usr/bin",
                   CLAUDE_CONFIG_DIR="/x/cfg/../cfg", CODEX_HOME="/x/codex", OPENAI_ORGANIZATION="o")
        with mock.patch.dict(os.environ, env, clear=True):
            out = S.child_env()
        self.assertFalse(set(SECRETS) & set(out) or "OPENAI_ORGANIZATION" in out)
        self.assertEqual((out["HOME"], out["LANG"]), ("/h", "C.UTF-8"))  # positive control
        self.assertEqual(out["CLAUDE_CONFIG_DIR"], "/x/cfg")
        self.assertEqual(out["CODEX_HOME"], "/x/codex")
        self.assertEqual(out["PATH"], os.pathsep.join([os.path.abspath("bin"), "/usr/bin"]))

    def test_login_checks_accept_only_subscriptions(self):
        good = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"})
        self.assertIsNone(S.claude_auth_problem(good))
        for bad in (json.dumps({"loggedIn": True, "authMethod": "console"}),
                    json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "bedrock"}),
                    json.dumps({"loggedIn": False, "authMethod": "claude.ai"}), "not json"):
            self.assertIn("claude", S.claude_auth_problem(bad), bad)
        self.assertIsNotNone(S.claude_auth_problem(good, rc=1))
        self.assertIsNone(S.codex_login_problem("", "Logged in using ChatGPT\n"))
        self.assertIsNotNone(S.codex_login_problem("Logged in using an API key"))

    def test_placement_matrix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            base = fake_env(root, slurm=True)
            nojob = {"PATH": os.pathsep.join([str(root / "bin"), "/usr/bin", "/bin"])}
            cases = (({}, True, "login node"), (nojob, False, "normal host"),
                     ({"SLURM_JOB_ID": "7", "SLURM_JOB_NAME": "train"}, False, "batch job"),
                     ({"SLURM_JOB_ID": "7", "SLURM_JOB_NAME": "sh_agent"}, True, "sh_agent"),
                     ({"SLURM_JOB_ID": "7", "SLURM_JOB_NAME": "sh_agent-2"}, True, "sh_agent-*"),
                     ({"SLURM_JOB_ID": "7", "SLURM_PTY_PORT": "1"}, False, "interactive allocation"),
                     ({"SLURM_JOB_ID": "7", "SLURM_PTY_PORT": "1", "LOR_SESSION_ID": "s"}, True,
                      "interactive agent host"),
                     ({"SLURM_JOB_ID": "7", "SLURM_JOB_NAME": "brood-conclave-x"}, False, "own job"),
                     ({SL.MARKER_ENV: "1"}, False, "job marker, no recursion"),
                     ({"BROOD_CONCLAVE_SLURM": "off"}, False, "off"),
                     (dict(nojob, BROOD_CONCLAVE_SLURM="force"), True, "force"))
            for extra, expected, label in cases:
                self.assertEqual(SL.use_slurm_offload(dict(base, **extra)), expected, label)
            self.assertIn("sbatch", SL.tools_problem(dict(base, **nojob)))

    def test_sbatch_argv_and_script_carry_no_secret(self):
        env = dict(SECRETS, PATH="/usr/bin", HOME="/h", BROOD_CONCLAVE_SLURM_ACCOUNT="acct")
        argv = SL.sbatch_argv("/s/sbatch", "seat x", Path("/st"), 61, env)
        for flag in ("--parsable", "--export=NONE", "--no-requeue", "--job-name=brood-conclave-seat-x",
                     "--time=7", "--mem=8G", "--account=acct"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[-1], "/st/job.sh")
        sub = SL.submission_env(S.strip_key, dict(env, **LOR))
        self.assertFalse(set(sub) & (set(SECRETS) | set(LOR)))
        script = SL.batch_script(["claude", "-p"], Path("/st"), SL.runtime_env(
            S.managed_env(env), env), "/w d", ("a", "true"), SL.visibility_gate("/w d", ["/s p"]))
        self.assertFalse(any(v in script for v in VALUES))
        self.assertIn("env -i", script)
        self.assertIn("test -r '/s p'", script)
        with self.assertRaises(ValueError):
            SL.runtime_env({"ANTHROPIC_API_KEY": "x"}, env)


class Transport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.snap = self.root / "board dir" / "snapshot"
        (self.snap / "src").mkdir(parents=True)
        (self.snap / "src" / "a.py").write_text("x = 1\nhidden_value = 41\n")
        self.manifest = self.root / "board dir" / "repo-manifest.md"
        self.manifest.write_text("# manifest\n- `src/a.py`\n")
        self.packet = "Read file `src/a.py` at line 2 inside the snapshot directory.\n"

    def env(self, slurm=False, **extra):
        patcher = mock.patch.dict(os.environ, fake_env(self.root, slurm, **extra), clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def route(self, harness, reads=True, timeout=60):
        route = {"harness": harness, "model": "m", "effort": "high", "supported": ["high"]}
        work = self.root / "board dir" / "r0" / "work" / harness
        ok, text, detail, _ = C.run_route(
            route, self.packet, [], work, timeout, self.root / "logs" / harness,
            read_paths=[str(self.manifest), str(self.snap)] if reads else [])
        return ok, text, detail, route

    def stage_empty(self):
        root = self.root / "state" / "brood-conclave" / "slurm-seats"
        return not root.exists() or not list(root.iterdir())

    def assert_clean(self, entries):
        for entry in entries:
            self.assertFalse(set(entry["env"]) & (set(SECRETS) | set(LOR)), entry.get("call"))

    def test_local_host_runs_subscription_cli_with_clean_env(self):
        self.env()
        for harness in ("claude", "codex"):
            ok, text, detail, route = self.route(harness)
            self.assertTrue(ok, detail)
            self.assertEqual(route["placement"], "cli_local")
            self.assertEqual(C.extract_json(text)["read_challenge_line"], "hidden_value = 41")
        runs = [c for c in calls(self.root) if c["call"] == "run"]
        self.assertEqual([c["call"] for c in calls(self.root)], ["auth", "run"] * 2)
        self.assert_clean(calls(self.root))
        claude = runs[0]["argv"]
        self.assertEqual(claude[claude.index("--allowedTools") + 1], "WebSearch,WebFetch,Read")
        self.assertIn(str(self.snap), claude)
        self.assertNotIn(str(self.manifest.parent), claude)  # the board stays unexposed
        self.assertIn(str(self.root / "board dir" / "r0" / "work" / "claude" / "attachments" /
                          "repo-manifest.md"), runs[0]["opened"])
        self.assertFalse(runs[0]["denied"])
        self.assertIn(str(self.snap / "src" / "a.py"), runs[1]["opened"])

    def test_claude_without_read_paths_cannot_open_the_snapshot(self):
        self.env()
        self.packet += "Read-only audit files\n- %s\n" % self.snap
        ok, text, detail, _ = self.route("claude", reads=False)
        self.assertTrue(ok, detail)
        self.assertNotIn("read_challenge_line", C.extract_json(text))
        self.assertEqual(calls(self.root)[-1]["opened"], [])

    def test_api_key_login_is_refused_before_any_call(self):
        self.env()
        (self.root / "log" / "api_login").write_text("")
        for harness in ("claude", "codex"):
            ok, _, detail, _ = self.route(harness)
            self.assertFalse(ok)
            self.assertIn("unavailable (cli_local): subscription unavailable", detail)
        self.assertEqual([c["call"] for c in calls(self.root)], ["auth", "auth"])

    def test_constrained_hosts_offload_with_export_none(self):
        for label, extra in (("login", LOR), ("sh_agent", {"SLURM_JOB_ID": "77",
                                                           "SLURM_JOB_NAME": "sh_agent"})):
            for name in ("calls.jsonl", "slurm.jsonl"):
                (self.root / "log" / name).unlink() if (self.root / "log" / name).exists() else None
            self.env(slurm=True, **extra)
            for harness in ("claude", "codex"):
                ok, text, detail, route = self.route(harness)
                self.assertTrue(ok, (label, detail))
                self.assertEqual((route["placement"], route["slurm_job_id"]), ("cli_slurm", "4242"))
                self.assertEqual(C.extract_json(text)["read_challenge_line"], "hidden_value = 41")
            subs = [e for e in calls(self.root, "slurm.jsonl") if e["tool"] == "sbatch"]
            self.assertEqual(len(subs), 2, label)
            for sub in subs:  # an agent host on the default partition gets its _batch sibling
                self.assertEqual("--partition=short_batch" in sub["argv"], label == "sh_agent")
                self.assertIn("--export=NONE", sub["argv"])
                self.assertIn("--no-requeue", sub["argv"])
                self.assertFalse(any(v in sub["script"] for v in VALUES))
            self.assert_clean(calls(self.root, "slurm.jsonl") + calls(self.root))
            self.assertTrue(all(SL.MARKER_ENV in c["env"] for c in calls(self.root)), label)
            self.assertEqual([c["call"] for c in calls(self.root)], ["auth", "run"] * 2)
            self.assertIn(["4242"], [e["argv"] for e in calls(self.root, "slurm.jsonl")
                                     if e["tool"] == "scancel"])
            self.assertTrue(self.stage_empty(), label)

    def test_batch_and_interactive_allocations_stay_local(self):
        for extra in ({"SLURM_JOB_ID": "5", "SLURM_JOB_NAME": "train"},
                      {"SLURM_JOB_ID": "5", "SLURM_PTY_PORT": "9"}):
            self.env(slurm=True, **extra)
            ok, _, detail, route = self.route("claude")
            self.assertTrue(ok, detail)
            self.assertEqual(route["placement"], "cli_local")
        self.assertEqual(calls(self.root, "slurm.jsonl"), [])

    def test_submission_failure_is_unavailable_with_no_local_fallback(self):
        self.env(slurm=True)
        (self.root / "log" / "sbatch_mode").write_text("fail")
        seat = {"model": "x/m", "routes": [{"harness": "claude", "model": "m", "effort": "high",
                                            "supported": ["high"]}]}
        out = self.root / "board dir" / "r0"
        meta = C.run_seat("anthropic", seat, self.packet, [], out, 60, "high",
                          read_paths=[str(self.snap)])
        self.assertTrue(meta["failed"])
        self.assertIn("sbatch submission failed", meta["attempts"][0]["detail"])
        self.assertEqual(meta["attempts"][0]["placement"], "cli_slurm")
        self.assertEqual(calls(self.root), [])  # the CLI never started anywhere
        self.assertTrue(self.stage_empty())

    def test_compute_preflight_refuses_login_and_unseen_paths(self):
        self.env(slurm=True)
        (self.root / "log" / "api_login").write_text("")
        ok, _, detail, _ = self.route("claude")
        self.assertFalse(ok)
        self.assertIn("preflight refused the subscription login", detail)
        (self.root / "log" / "api_login").unlink()
        self.manifest.unlink()  # a read path the compute node cannot see
        ok, _, detail, _ = self.route("codex")
        self.assertFalse(ok)
        self.assertIn("not visible on the compute node", detail)
        self.assertEqual([c["call"] for c in calls(self.root)], ["auth"])
        self.assertTrue(self.stage_empty())

    def test_timeout_cancels_job_and_removes_stage(self):
        self.env(slurm=True)
        (self.root / "log" / "sbatch_mode").write_text("pending")
        with mock.patch.object(SL, "POLL_SECONDS", 0.05):
            rc, _, _, info = S.run_cli("codex", ["codex", "exec"], "p", str(self.root), 1.5, "t")
        self.assertIsNone(rc)
        self.assertIn("timed out", info["error"])
        self.assertIn(["4242"], [e["argv"] for e in calls(self.root, "slurm.jsonl")
                                 if e["tool"] == "scancel"])
        self.assertTrue(self.stage_empty())

    def test_interrupted_polling_cancels_and_cleans(self):
        self.env(slurm=True)
        (self.root / "log" / "sbatch_mode").write_text("pending")
        real = time.sleep

        def sleep(seconds):
            if seconds == 0.0123:
                raise KeyboardInterrupt
            real(seconds)
        with mock.patch.object(SL, "POLL_SECONDS", 0.0123), \
                mock.patch.object(SL.time, "sleep", sleep), self.assertRaises(KeyboardInterrupt):
            S.run_cli("claude", ["claude", "-p"], "p", str(self.root), 30, "t")
        self.assertIn(["4242"], [e["argv"] for e in calls(self.root, "slurm.jsonl")
                                 if e["tool"] == "scancel"])
        self.assertTrue(self.stage_empty())
        self.assertEqual((SL._ACTIVE, SL._STAGES), ({}, set()))

    def test_sigterm_cleanup_cancels_tracked_jobs(self):
        self.env(slurm=True)
        stage = SL._private_dir(SL.stage_root())
        with SL._LOCK:
            SL._ACTIVE["99"] = (SL.tools(), S.child_env(), stage)
        with mock.patch.object(C.os, "_exit", side_effect=SystemExit), \
                self.assertRaises(SystemExit):
            C._on_sigterm(15, None)  # the handler conclave.py installs
        self.assertEqual([e["argv"] for e in calls(self.root, "slurm.jsonl")
                          if e["tool"] == "scancel"], [["99"]])
        self.assertTrue(self.stage_empty())

    def test_doctor_probe_and_model_discovery_offload(self):
        self.env(slurm=True)
        state = self.root / "state" / "brood-conclave"
        state.mkdir(parents=True)
        (state / "roster.json").write_text(json.dumps({"resolved_at": C.utc_now(), "seats": {
            "anthropic": {"model": "x/m", "routes": [{"harness": "claude", "model": "m",
                                                      "supported": ["high"], "effort": "high"}]}}}))
        tags = io.BytesIO(json.dumps([{"tag_name": "v9.9.9"}]).encode())
        with mock.patch.object(C.urllib.request, "urlopen", return_value=tags), \
                mock.patch("sys.stdout", io.StringIO()):
            guarded_main(functools.partial(C.main, ["doctor", "--no-lor", "--harness", "claude"]))
        doctor = json.loads((state / "doctor.json").read_text())["routes"]
        self.assertTrue(doctor["claude|m|high"]["ok"], doctor)
        self.assertEqual(C.native_catalogs()["codex"], {"m-codex": ["high"]})
        self.assertEqual([c["call"] for c in calls(self.root)], ["auth", "run", "discover"])
        self.assertTrue(all(SL.MARKER_ENV in c["env"] for c in calls(self.root)))
        self.assertEqual([e["tool"] for e in calls(self.root, "slurm.jsonl")],
                         ["sinfo", "sbatch", "scancel"] * 2)
        self.assert_clean(calls(self.root))
        self.assertTrue(self.stage_empty())

    def test_local_discovery_uses_clean_env(self):
        self.env()
        self.assertEqual(C.native_catalogs()["codex"], {"m-codex": ["high"]})
        self.assertEqual([c["call"] for c in calls(self.root)], ["discover"])
        self.assert_clean(calls(self.root))
        self.assertNotIn(SL.MARKER_ENV, calls(self.root)[0]["env"])


if __name__ == "__main__":
    guarded_main(unittest.main)
