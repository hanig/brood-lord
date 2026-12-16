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
# re-check the same output strictly once the job returns.
GATES = {
    "claude": ('p="$stage/preflight.txt"; '
               'grep -Eq \'"loggedIn"[[:space:]]*:[[:space:]]*true\' "$p" && '
               'grep -Eq \'"authMethod"[[:space:]]*:[[:space:]]*"claude\\.ai"\' "$p" && '
               '! grep -Eo \'"apiProvider"[[:space:]]*:[[:space:]]*"[^"]*"\' "$p" '
               '| grep -Evq \':[[:space:]]*"firstParty"$\''),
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
# Any assignment, at top level or in a profile, that can move a ChatGPT-logged-in
# codex off the built-in openai provider. Line-based: no TOML parser below 3.11.
_CODEX_ROUTING = re.compile(
    r"^\s*(?:[\w.\"'-]+\.)?(model_provider|openai_base_url|chatgpt_base_url)\s*=\s*(.*?)"
    r"\s*(?:#.*)?$", re.M)


def codex_config_problem(environ=None):
    """Why CODEX_HOME's config.toml could route a seat off the subscription."""
    env = os.environ if environ is None else environ
    home = (env.get("CODEX_HOME") or "").strip() or os.path.join(
        (env.get("HOME") or "").strip() or os.path.expanduser("~"), ".codex")
    path = os.path.join(os.path.expanduser(home), "config.toml")
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            text = handle.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return "cannot read %s: %s" % (path, exc)
    for key, value in _CODEX_ROUTING.findall(text):
        if key != "model_provider" or value.strip("\"' ") != "openai":
            return ("%s sets %s = %s; the conclave runs codex only on the ChatGPT "
                    "subscription's openai provider" % (path, key, value[:80]))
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
