"""Subscription-only transport for the conclave's `claude` and `codex` CLI calls.

Every call, availability check and model discovery runs with `child_env()`:
the caller's environment minus every provider, billing and session variable
(the prefixes, suffixes and names brood-review-gate strips, and every `LOR_*`
session variable), plus only the managed non-secret CLAUDE_CONFIG_DIR /
CODEX_HOME. Before each seat call and each discovery the subscription login is
checked, exit status included: `claude auth status` must report an active
`claude.ai` login on the first-party API, and `codex login status` must say
`Logged in using ChatGPT`; anything else is refused, never billed elsewhere.
Codex also refuses a CODEX_HOME config.toml that selects a provider other than
`openai` or overrides its base URL (seats additionally pin
`model_provider="openai"`), so a ChatGPT login cannot route to a custom endpoint.

Placement (conclave_slurm.py): on a constrained host the check, the call and
discovery all run as one Slurm job each, and the compute node itself runs the
login check and the visibility check of the working directory and every read
path before the CLI starts. A submission, staging or preflight failure makes
the route unavailable with its reason; the CLI is never started on the
constrained host instead. Standard library only.
"""

import json
import os
import re
import shlex
import signal
import subprocess

import conclave_slurm as slurm

STRIPPED_NAMES = (
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT",
    "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_API_KEY", "OPENAI_BASE_URL",
    "OPENAI_ORGANIZATION", "OPENAI_PROJECT", "OPENROUTER_API_KEY", "GOOGLE_API_KEY",
    "GEMINI_API_KEY", "LINEAR_API_KEY", "GH_TOKEN", "GITHUB_TOKEN", "WANDB_API_KEY")
STRIPPED_PREFIXES = (
    "ANTHROPIC_", "AWS_", "AZURE_", "CLAUDE_", "CLAUDECODE", "CODEX_", "OPENAI_",
    "OPENROUTER_", "GEMINI_", "GOOGLE_API_", "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_GENAI_", "VERTEX_", "CLOUD_ML_", "LOR_")
STRIPPED_SUFFIXES = (
    "_API_KEY", "_AUTH_TOKEN", "_BASE_URL", "_ACCESS_KEY_ID", "_SECRET_ACCESS_KEY",
    "_SESSION_TOKEN", "_CLIENT_SECRET")
HARNESSES = ("claude", "codex")
AUTH_ARGV = {"claude": ["claude", "auth", "status"], "codex": ["codex", "login", "status"]}
AUTH_TIMEOUT = 15
CODEX_LOGGED_IN = "Logged in using ChatGPT"
# Compute-node gates over the preflight output; the *_problem functions below
# re-check the same output strictly once the job returns. Claude's reads only
# the top-level JSON keys, so a nested diagnostic cannot start a seat.
_CLAUDE_GATE = ("import json,sys; d=json.load(open(sys.argv[1])); sys.exit(not(type(d) is dict"
                " and d.get('loggedIn') is True and d.get('authMethod') == 'claude.ai'"
                " and d.get('apiProvider') in (None, 'firstParty')))")
GATES = {
    "claude": 'run python3 -I -c %s "$stage/preflight.txt"' % shlex.quote(_CLAUDE_GATE),
    "codex": "grep -qF '%s' \"$stage/preflight.txt\" \"$stage/preflight.err\""
             % CODEX_LOGGED_IN,
}


def strip_key(key):
    upper = key.upper()
    return (key in STRIPPED_NAMES or upper.startswith(STRIPPED_PREFIXES)
            or upper.endswith(STRIPPED_SUFFIXES))


def managed_env(environ=None):
    env = os.environ if environ is None else environ
    return {k: os.path.abspath(os.path.expanduser(env[k].strip()))
            for k in slurm.MANAGED_ENV if (env.get(k) or "").strip()}


def child_env(environ=None):
    """The caller's environment with every billing variable stripped."""
    env = os.environ if environ is None else environ
    out = {k: v for k, v in env.items() if not strip_key(k)}
    if "PATH" in out:
        out["PATH"] = slurm.sanitized_path(out["PATH"])
    out.update(managed_env(env))
    return out


def claude_auth_problem(stdout, stderr="", rc=0):
    try:
        data = json.loads((stdout or "").strip())
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return "claude auth status returned no JSON (exit %s): %s" % (
            rc, (stderr or stdout or "").strip()[:200])
    if (rc != 0 or data.get("loggedIn") is not True or data.get("authMethod") != "claude.ai"
            or data.get("apiProvider") not in (None, "firstParty")):
        return ("claude login is authMethod=%r apiProvider=%r loggedIn=%r, not an active "
                "claude.ai subscription; run 'claude auth login' (refusing other billing)"
                % (data.get("authMethod"), data.get("apiProvider"), data.get("loggedIn")))
    return None


def codex_login_problem(stdout, stderr="", rc=0):
    text = "%s\n%s" % (stdout or "", stderr or "")
    if rc == 0 and CODEX_LOGGED_IN in text:
        return None
    return ("codex login is not a ChatGPT subscription (%s); run 'codex login' with a "
            "ChatGPT account (refusing API-key billing)" % (text.strip()[:200] or "exit %s" % rc))


CHECKS = {"claude": claude_auth_problem, "codex": codex_login_problem}
ROUTING_KEYS = ("model_provider", "openai_base_url", "chatgpt_base_url")
_WS, _WSNL = re.compile(r"(?:[ \t]|#[^\n]*)*"), re.compile(r"(?:\s|#[^\n]*)*")
_BARE, _SCALAR = re.compile(r"[A-Za-z0-9_-]+"), re.compile(r"[^\s,\[\]{}#\"']+")
_STRING = re.compile(r'"""((?:[^"\\]|\\[\s\S]|""?(?!"))*"{0,2})"""'
                     r"|'''((?:[^']|''?(?!'))*'{0,2})'''"
                     r'|"((?:[^"\\\r\n]|\\.)*)"' r"|'([^'\r\n]*)'")
_ESCAPE = re.compile(r'\\(?:[ \t]*\r?\n\s*|u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8})|([btnfre"\\])|)')
_ESC = dict(zip('btnfre"\\', '\b\t\n\f\r\x1b"\\'))


def _unescape(raw):
    def one(m):
        if m.group(1) or m.group(2):
            return chr(int(m.group(1) or m.group(2), 16))
        if m.group(0) == "\\":
            raise ValueError("bad escape in %r" % raw[:40])
        return _ESC[m.group(3)] if m.group(3) else ""
    return _ESCAPE.sub(one, raw)


class _Toml:
    """A strict reader of TOML assignments as (key path, value): quoted and
    dotted keys, tables and every string form decode as TOML defines them;
    array elements and arrays of tables get unreachable paths. Anything else
    raises ValueError. (tomllib is 3.11+; this skill's floor is 3.9.)"""

    def __init__(self, text):
        self.s, self.i, self.pairs = text, 0, []

    def at(self, token):
        return self.s.startswith(token, self.i)

    def take(self, token):
        if not self.at(token):
            raise ValueError("expected %r at offset %d" % (token, self.i))
        self.i += len(token)

    def skip(self, newlines=False):
        self.i = (_WSNL if newlines else _WS).match(self.s, self.i).end()

    def string(self):
        m = _STRING.match(self.s, self.i)
        if not m:
            raise ValueError("expected a key or string at offset %d" % self.i)
        self.i = m.end()
        multi, literal, basic, lit = m.groups()
        if multi is not None or literal is not None:
            text = re.sub(r"^\r?\n", "", literal if multi is None else multi)
            return text if multi is None else _unescape(text)
        return lit if basic is None else _unescape(basic)

    def key(self):
        parts = []
        while True:
            self.skip()
            m = _BARE.match(self.s, self.i)
            if not m and (self.at('"""') or self.at("'''")):
                raise ValueError("multi-line key at offset %d" % self.i)
            self.i = m.end() if m else self.i
            parts.append(m.group() if m else self.string())
            self.skip()
            if not self.at("."):
                return tuple(parts)
            self.i += 1

    def value(self, path):
        opener = self.s[self.i:self.i + 1]
        if opener in ("[", "{"):
            close, self.i = "]" if opener == "[" else "}", self.i + 1
            while True:
                self.skip(opener == "[")
                if self.at(close):
                    break
                if opener == "[":
                    self.value(("[]",))
                else:
                    keys = self.key()
                    self.take("=")
                    self.skip()
                    self.value(path + keys)
                self.skip(opener == "[")
                if not self.at(","):
                    break
                self.i += 1
            return self.take(close)
        m = None if opener in ('"', "'") else _SCALAR.match(self.s, self.i)
        self.i = m.end() if m else self.i
        self.pairs.append((path, [m.group()] if m else self.string()))  # raw scalars stay listed


def toml_pairs(text):
    reader, table = _Toml(text), ()
    while True:
        reader.skip(True)
        if reader.i >= len(reader.s):
            return reader.pairs
        if reader.at("["):
            many = reader.at("[[")
            reader.i += 1 + many
            table = (("[[]]",) if many else ()) + reader.key()
            reader.take("]]" if many else "]")
        else:
            keys = reader.key()
            reader.take("=")
            reader.skip()
            reader.value(table + keys)
        reader.skip()
        if reader.i < len(reader.s) and reader.s[reader.i] not in "\r\n":
            raise ValueError("expected a newline at offset %d" % reader.i)


def codex_config_problem(environ=None):
    """Why CODEX_HOME's config.toml could route a seat off the subscription:
    a top-level or active-profile provider other than `openai`, or a base URL.
    Unused profiles are ignored; a config that does not parse is refused."""
    env = os.environ if environ is None else environ
    home = (env.get("CODEX_HOME") or "").strip() or os.path.join(
        (env.get("HOME") or "").strip() or os.path.expanduser("~"), ".codex")
    path = os.path.join(os.path.expanduser(home), "config.toml")
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            pairs = toml_pairs(handle.read())
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        return "cannot read %s as TOML: %s" % (path, exc)
    scopes = [()] + [("profiles", v) for k, v in pairs if k == ("profile",)]
    for key, value in pairs:
        if key[:-1] in scopes and key[-1] in ROUTING_KEYS and (
                key[-1] != "model_provider" or value != "openai"):
            return ("%s sets %s = %r; the conclave runs codex only on the ChatGPT "
                    "subscription's openai provider" % (path, ".".join(key), value))
    return None


def preflight_problem(harness, environ=None):
    return codex_config_problem(environ) if harness == "codex" else None


def spawn(argv, cwd, env, stdin_text, timeout):
    """(rc, stdout, stderr) of a local process group; rc None on timeout."""
    try:
        proc = subprocess.Popen(
            argv, cwd=None if cwd is None else str(cwd), env=env, text=True,
            start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL)
    except OSError as exc:
        return 127, "", str(exc)
    try:
        out, err = proc.communicate(stdin_text, timeout=timeout)
        return proc.returncode, out, err
    except subprocess.TimeoutExpired:
        _kill(proc)
        out, err = proc.communicate()
        return None, out or "", err or ""
    except BaseException:
        _kill(proc)
        proc.wait()
        raise


def _kill(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass


def placement(environ=None):
    return "cli_slurm" if slurm.use_slurm_offload(environ) else "cli_local"


def run_cli(harness, argv, stdin_text, cwd, timeout, name, read_paths=()):
    """One subscription call: (rc, stdout, stderr, info). info carries the
    placement, any Slurm job id and, when the route is unavailable, `error`."""
    if harness not in HARNESSES:
        raise ValueError("not a subscription harness: %s" % harness)
    problem = preflight_problem(harness)
    if problem:
        return None, "", "", {"placement": placement(),
                              "error": "subscription unavailable: " + problem}
    if slurm.use_slurm_offload():
        rc, out, err, error, job = slurm.run_cli_via_slurm(
            argv, stdin_text, name=name, seconds=timeout, cwd=cwd, strip_key=strip_key,
            managed=managed_env(), preflight=(AUTH_ARGV[harness], GATES[harness]),
            preflight_check=CHECKS[harness], read_paths=read_paths)
        info = {"placement": "cli_slurm", "slurm_job_id": job}
        if error:
            info["error"] = error
        return rc, out or "", err or "", info
    info = {"placement": "cli_local"}
    env = child_env()
    rc, out, err = spawn(AUTH_ARGV[harness], cwd, env, None, AUTH_TIMEOUT)
    problem = CHECKS[harness](out, err, rc) if rc is not None else \
        "%s login check timed out" % harness
    if problem:
        return None, "", "", dict(info, error="subscription unavailable: " + problem)
    rc, out, err = spawn(argv, cwd, env, stdin_text, timeout)
    return rc, out, err, info


def discover(harness, argv, timeout=60):
    """stdout of a model-listing command, '' on any failure. Login-checked and
    offloaded exactly like a seat call."""
    rc, out, _err, info = run_cli(harness, argv, None, None, timeout, "discover")
    return out if rc == 0 and not info.get("error") else ""
