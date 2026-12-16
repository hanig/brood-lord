"""Execution-class placement for the conclave's `claude` and `codex` CLI calls.

On a constrained host (a Slurm login node, or an interactive `sh_agent`
agent-host allocation) the heavy Node CLIs must not run locally. When
`use_slurm_offload()` holds, subscriptions.py hands the exact argv to
`run_cli_via_slurm()`, which follows brood-review-gate's review_slurm.py
(reimplemented here: a skill never imports another skill):

- staging is a fresh private 0700 directory under SHARED state
  (`$XDG_STATE_HOME` or `~/.local/state`, never /tmp, which is node-local);
  override with BROOD_CONCLAVE_SLURM_STAGE_DIR;
- `sbatch --parsable --export=NONE --no-requeue` from an environment without
  any `LOR_*` or billing variable; the job runs every command under `env -i`
  with HOME, USER, a sanitized PATH, LANG, LC_ALL, a node-local TMPDIR and the
  managed non-secret overrides only; staged files hold argv and prompt, never
  a secret;
- the job first runs the caller's preflight (the subscription login check and
  that the working directory and every read path are visible on the compute
  node); a refusal ends the job before the CLI starts;
- the job is cancelled and its staging removed on every exit path, including
  timeout, interruption and SIGTERM (`cancel_active_jobs`).

Placement: off/force/auto from BROOD_CONCLAVE_SLURM. auto offloads when
sbatch, squeue and scancel are on PATH and this process is outside any Slurm
job, or inside an agent-host job (`SLURM_JOB_NAME=sh_agent`, or a pty plus
`LOR_SESSION_ID`). Any other Slurm job (batch work, an interactive compute
allocation, or a conclave job, marked by its job-name prefix and
BROOD_CONCLAVE_SLURM_JOB) runs locally and never submits again.

Declared limits: the board, the stage root and the CLIs with their
subscription logins must be visible from compute nodes; SIGKILL skips
`scancel`, so `--time` bounds an orphan. Standard library only.
"""

import math
import os
import re
import secrets
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path

PREFIX = "BROOD_CONCLAVE_SLURM"
MARKER_ENV = "BROOD_CONCLAVE_SLURM_JOB"
JOB_PREFIX = "brood-conclave-"
AGENT_HOST_JOB = "sh_agent"
TOOLS = ("sbatch", "squeue", "scancel")
OPTIONAL_TOOLS = ("sacct", "sinfo", "scontrol")
OFF = ("0", "off", "false", "no")
FORCE = ("1", "on", "true", "yes", "force")
DEFAULTS = {"CPUS": "2", "MEM": "8G"}
OPTIONS = (("PARTITION", "--partition"), ("ACCOUNT", "--account"), ("QOS", "--qos"))
MANAGED_ENV = ("CLAUDE_CONFIG_DIR", "CODEX_HOME")
PREFLIGHT_REFUSED_RC = 86
UNSEEN_RC = 87
POLL_SECONDS = 1.0
SQUEUE_SECONDS = 10.0
GRACE_SECONDS = 15.0
COMMAND_TIMEOUT = 30.0
PROBE_SECONDS = 5.0
TIME_MARGIN_MINUTES = 5
_JOB_ID = re.compile(r"^([0-9]+)(?:;[A-Za-z0-9_.-]+)?$")
_QOS = re.compile(r"(?:^|\s)QoS=(\S+)")
_ACTIVE, _STAGES = {}, set()
_LOCK = threading.RLock()  # reentrant: the SIGTERM handler may interrupt a holder


def _env(environ):
    return os.environ if environ is None else environ


def setting(env, name, default=None):
    value = (env.get("%s_%s" % (PREFIX, name)) or "").strip()
    return value or default


def mode(environ=None):
    value = (_env(environ).get(PREFIX) or "").strip().lower()
    return "off" if value in OFF else "force" if value in FORCE else "auto"


def sanitized_path(raw):
    return os.pathsep.join(os.path.abspath(os.path.expanduser(p))
                           for p in (raw or "").split(os.pathsep) if p)


def tools(environ=None):
    path = sanitized_path(_env(environ).get("PATH", ""))
    found = {}
    for name in TOOLS + OPTIONAL_TOOLS:
        hit = path and shutil.which(name, path=path)
        found[name] = os.path.abspath(hit) if hit else None
    return found


def in_slurm_job(environ=None):
    return bool((_env(environ).get("SLURM_JOB_ID") or "").strip())


def own_job(environ=None):
    env = _env(environ)
    name = (env.get("SLURM_JOB_NAME") or "").strip().lower()
    return bool((env.get(MARKER_ENV) or "").strip()) or name.startswith(JOB_PREFIX)


def is_agent_host_job(environ=None):
    """An interactive agent-host allocation: a constrained, login-like host."""
    env = _env(environ)
    if not in_slurm_job(env) or own_job(env):
        return False
    name = (env.get("SLURM_JOB_NAME") or "").strip().lower()
    if name == AGENT_HOST_JOB or name.startswith((AGENT_HOST_JOB + "-", AGENT_HOST_JOB + "_")):
        return True
    return bool((env.get("SLURM_PTY_PORT") or "").strip()
                and (env.get("LOR_SESSION_ID") or "").strip())


def use_slurm_offload(environ=None):
    """Whether claude/codex calls run as Slurm jobs. A conclave job never submits."""
    env = _env(environ)
    if own_job(env) or mode(env) == "off":
        return False
    if mode(env) == "force":
        return True
    if in_slurm_job(env) and not is_agent_host_job(env):
        return False
    found = tools(env)
    return all(found[name] for name in TOOLS)


def tools_problem(environ=None):
    missing = [name for name in TOOLS if not tools(environ)[name]]
    if missing:
        return ("Slurm offload required (%s=%s) but %s not found on PATH; the CLI is "
                "not run on this host" % (PREFIX, mode(environ), ", ".join(missing)))
    return None


def stage_root(environ=None):
    """Shared-state staging root; never derived from TMPDIR or /tmp."""
    env = _env(environ)
    explicit = setting(env, "STAGE_DIR")
    if explicit:
        return Path(os.path.abspath(os.path.expanduser(explicit)))
    state = (env.get("XDG_STATE_HOME") or "").strip()
    if not (state and os.path.isabs(state)):
        home = (env.get("HOME") or "").strip() or os.path.expanduser("~")
        state = os.path.join(home, ".local", "state")
    return Path(state) / "brood-conclave" / "slurm-seats"


def _private_dir(root):
    os.makedirs(str(root), mode=0o700, exist_ok=True)
    stage = root / secrets.token_hex(16)
    os.mkdir(str(stage), 0o700)
    with _LOCK:
        _STAGES.add(stage)
    try:
        os.chmod(str(stage), 0o700)
        st = os.lstat(str(stage))
        if os.path.islink(str(stage)) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise OSError("staging directory %s is not a private 0700 directory" % stage)
    except OSError:
        _release(stage)
        raise
    return stage


def submission_env(strip_key, environ=None):
    """Environment for sbatch/squeue/scancel: no LOR_* and no billing variable."""
    env = {k: v for k, v in _env(environ).items()
           if not k.upper().startswith("LOR_") and not strip_key(k)}
    if "PATH" in env:
        env["PATH"] = sanitized_path(env["PATH"])
    return env


def runtime_env(managed=None, environ=None):
    """The only variables a staged command sees, besides TMPDIR and the marker."""
    env = _env(environ)
    out = {"HOME": env.get("HOME") or os.path.expanduser("~"),
           "USER": env.get("USER") or env.get("LOGNAME") or "",
           "PATH": sanitized_path(env.get("PATH", "")),
           "LANG": env.get("LANG") or "C.UTF-8",
           "LC_ALL": env.get("LC_ALL") or env.get("LANG") or "C.UTF-8"}
    for key, value in (managed or {}).items():
        if key not in MANAGED_ENV:
            raise ValueError("managed CLI override %r is not allowed" % key)
        out[key] = str(value)
    return out


def visibility_gate(cwd, read_paths):
    """Shell test that cwd and every read path are visible on this node."""
    q = shlex.quote
    tests = ["test -d %s" % q(str(cwd))] + ["test -r %s" % q(str(p)) for p in read_paths]
    return " && ".join(tests)


def batch_script(cmd, stage, runtime, cwd, preflight=None, visible=None):
    """Bash batch script for one call. Holds argv and safe env only, no secret.
    cwd None runs in the node-local temp directory; preflight is (argv,
    gate_shell); visible is a shell test from visibility_gate."""
    q = shlex.quote
    words = " ".join("%s=%s" % (k, q(v)) for k, v in runtime.items())
    lines = [
        "#!/bin/bash",
        "# brood-conclave Slurm CLI call (generated; holds no secret)",
        "set -u", "umask 077",
        "stage=%s" % q(str(stage)),
        'finish() { printf \'%s\\n\' "$1" > "$stage/rc.tmp" && mv -f "$stage/rc.tmp" "$stage/rc.txt"; }',
        'tmp=$(mktemp -d "${SLURM_TMPDIR:-${TMPDIR:-/tmp}}/brood-conclave.XXXXXXXX") || '
        '{ echo "brood-conclave: mktemp failed" > "$stage/stderr.txt"; finish 125; exit 125; }',
        "trap 'rm -rf \"$tmp\"' EXIT",
        "trap 'exit 143' TERM INT HUP",
        'run() { env -i %s %s=1 TMPDIR="$tmp" "$@"; }' % (words, MARKER_ENV),
    ]
    if visible:
        lines += [
            "if ! ( %s ); then" % visible,
            '  echo "brood-conclave: the working directory or a read path is not visible '
            'on the compute node; CLI not started" > "$stage/stderr.txt"',
            '  : > "$stage/stdout.txt"; finish %d; exit %d' % (UNSEEN_RC, UNSEEN_RC),
            "fi"]
    lines.append('cd %s || { echo "brood-conclave: cannot enter the working directory" '
                 '> "$stage/stderr.txt"; finish %d; exit %d; }'
                 % (q(str(cwd)) if cwd else '"$tmp"', UNSEEN_RC, UNSEEN_RC))
    if preflight:
        pre_argv, gate = preflight
        lines += [
            'run %s < /dev/null > "$stage/preflight.txt" 2> "$stage/preflight.err"'
            % " ".join(q(str(a)) for a in pre_argv),
            "if ! ( %s ); then" % gate,
            '  echo "brood-conclave: compute-node preflight refused the subscription '
            'login; CLI not started" > "$stage/stderr.txt"',
            '  : > "$stage/stdout.txt"; finish %d; exit %d'
            % (PREFLIGHT_REFUSED_RC, PREFLIGHT_REFUSED_RC),
            "fi"]
    lines += ['run %s < "$stage/stdin.txt" > "$stage/stdout.txt" 2> "$stage/stderr.txt"'
              % " ".join(q(str(a)) for a in cmd), 'finish "$?"', ""]
    return "\n".join(lines)


def explicit_partition(environ=None):
    env = _env(environ)
    if setting(env, "PARTITION"):
        return True
    try:
        words = shlex.split(setting(env, "EXTRA_ARGS", ""))
    except ValueError:
        return True
    return any(w in ("-p", "--partition") or w.startswith("--partition=")
               or (w.startswith("-p") and not w.startswith("--")) for w in words)


def auto_batch_partition(found, env, cwd, run_env):
    """`<default>_batch` when the default partition is interactive, else None.
    Read-only, bounded by PROBE_SECONDS; any error leaves the site default."""
    if not found.get("sinfo"):
        return None
    end = time.monotonic() + PROBE_SECONDS
    rc, out, _ = _call([found["sinfo"], "-h", "-o", "%P %a"], run_env, cwd, PROBE_SECONDS)
    if rc != 0:
        return None
    default, states = None, {}
    for line in out.splitlines():
        words = line.split()
        if len(words) >= 2:
            name = words[0].rstrip("*")
            default = default or (name if words[0].endswith("*") else None)
            states[name] = words[1].lower()
    batch = "%s_batch" % default
    if not default or states.get(batch) != "up":
        return None
    if is_agent_host_job(env) and (env.get("SLURM_JOB_PARTITION") or "").strip() in ("", default):
        return batch
    left = end - time.monotonic()
    if not found.get("scontrol") or left <= 0:
        return None
    rc, out, _ = _call([found["scontrol"], "show", "partition", default], run_env, cwd, left)
    return batch if rc == 0 and any("interact" in qos.lower()
                                    for qos in _QOS.findall(out)) else None


def sbatch_argv(sbatch, name, stage, seconds, environ=None, partition=None):
    env = _env(environ)
    name = re.sub(r"[^A-Za-z0-9._-]", "-", str(name or "call"))[:40] or "call"
    minutes = int(math.ceil(float(seconds) / 60.0)) + TIME_MARGIN_MINUTES
    argv = [sbatch, "--parsable", "--export=NONE", "--no-requeue",
            "--job-name=%s%s" % (JOB_PREFIX, name),
            "--cpus-per-task=%s" % setting(env, "CPUS", DEFAULTS["CPUS"]),
            "--mem=%s" % setting(env, "MEM", DEFAULTS["MEM"]),
            "--time=%s" % setting(env, "TIME", str(minutes)),
            "--chdir=%s" % stage, "--output=%s/slurm.out" % stage,
            "--error=%s/slurm.out" % stage]
    argv += ["%s=%s" % (flag, setting(env, key)) for key, flag in OPTIONS if setting(env, key)]
    if partition and not explicit_partition(env):
        argv.append("--partition=%s" % partition)
    return argv + shlex.split(setting(env, "EXTRA_ARGS", "")) + [str(stage / "job.sh")]


def _call(argv, env, cwd, seconds=COMMAND_TIMEOUT):
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env, cwd=cwd,
                              timeout=max(1.0, seconds))
    except (OSError, subprocess.SubprocessError) as exc:
        return None, "", "%s: %s" % (type(exc).__name__, exc)
    return (proc.returncode, proc.stdout.decode("utf-8", "replace"),
            proc.stderr.decode("utf-8", "replace"))


def parse_job_id(stdout):
    first = (stdout or "").strip().splitlines()[:1]
    match = _JOB_ID.match(first[0].strip()) if first else None
    return match.group(1) if match else None


def _read(path):
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _job_gone(found, job_id, env, cwd):
    """Only an answered query reads as gone; a failed squeue never ends a call."""
    rc, out, err = _call([found["squeue"], "-h", "-j", job_id, "-o", "%T"], env, cwd)
    return (rc == 0 and not out.strip()) or (
        rc is not None and rc != 0 and "invalid job id" in err.lower())


def _sacct_state(found, job_id, env, cwd):
    if not found.get("sacct"):
        return "unknown"
    _, out, _ = _call([found["sacct"], "-n", "-X", "-P", "-j", job_id, "-o", "State"], env, cwd)
    return out.strip().splitlines()[0].strip() if out.strip() else "unknown"


def _remove(stage):
    for _ in range(3):
        shutil.rmtree(str(stage), ignore_errors=True)
        if not os.path.lexists(str(stage)):
            return True
        time.sleep(0.2)
    return False


def _release(stage):
    try:
        return _remove(stage)
    finally:
        with _LOCK:
            _STAGES.discard(stage)


def _cancel(found, job_id, env, cwd):
    _call([found["scancel"], job_id], env, cwd, seconds=10.0)


def cancel_active_jobs():
    """scancel every unfinished job and remove every tracked staging directory,
    including one whose sbatch has not returned. Idempotent; never raises."""
    with _LOCK:
        active, stages = list(_ACTIVE.items()), set(_STAGES)
        _ACTIVE.clear()
        _STAGES.clear()
    for job_id, (found, env, stage) in active:
        stages.add(stage)
        try:
            _cancel(found, job_id, env, str(stage.parent))
        except Exception:
            pass
    for stage in stages:
        try:
            _remove(stage)
        except Exception:
            pass


def run_cli_via_slurm(cmd, stdin_text, *, name, seconds, cwd, strip_key, managed=None,
                      preflight=None, preflight_check=None, read_paths=(), environ=None):
    """Run one argv as a Slurm job: (rc, stdout, stderr, error, job_id). rc and
    output come from the compute node unchanged; any error returns rc None and
    never runs the command locally."""
    env = _env(environ)
    problem = tools_problem(env)
    if problem:
        return None, None, None, problem, None
    found = tools(env)
    sub_env = submission_env(strip_key, env)
    end = time.monotonic() + float(seconds)
    stage = job_id = None
    try:
        try:
            stage = _private_dir(stage_root(env))
            script = batch_script(cmd, stage, runtime_env(managed, env), cwd, preflight,
                                  visibility_gate(cwd, read_paths) if cwd else None)
            for fname, text, perm in (("stdin.txt", stdin_text or "", 0o600),
                                      ("job.sh", script, 0o700)):
                fd = os.open(str(stage / fname), os.O_WRONLY | os.O_CREAT | os.O_EXCL, perm)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(text)
        except (OSError, ValueError) as exc:
            return None, None, None, "Slurm staging failed: %s: %s" % (
                type(exc).__name__, exc), None
        partition = None if explicit_partition(env) else auto_batch_partition(
            found, env, str(stage), sub_env)
        rc, out, err = _call(sbatch_argv(found["sbatch"], name, stage, seconds, env, partition),
                             sub_env, str(stage),
                             min(COMMAND_TIMEOUT, max(1.0, end - time.monotonic())))
        job_id = parse_job_id(out) if rc == 0 else None
        if not job_id:
            return None, None, None, "sbatch submission failed: %s" % (
                (err or out or "exit %s" % rc).strip()[:300]), None
        with _LOCK:
            shutting_down = stage not in _STAGES
            if not shutting_down:
                _ACTIVE[job_id] = (found, sub_env, stage)
        if shutting_down:
            return None, None, None, "slurm job %s cancelled: shutdown during submission" \
                % job_id, job_id
        next_squeue, gone_at = 0.0, None
        while True:
            raw = _read(stage / "rc.txt")
            if raw is not None:
                break
            now = time.monotonic()
            if now >= end:
                return None, None, None, "slurm job %s timed out after %.1fs" % (
                    job_id, float(seconds)), job_id
            if gone_at is None and now >= next_squeue:
                next_squeue = now + SQUEUE_SECONDS
                if _job_gone(found, job_id, sub_env, str(stage)):
                    gone_at = now
            if gone_at is not None and now - gone_at >= GRACE_SECONDS:
                return None, None, None, "slurm job %s ended (%s) without writing rc.txt" % (
                    job_id, _sacct_state(found, job_id, sub_env, str(stage))), job_id
            time.sleep(POLL_SECONDS)
        try:
            cli_rc = int(raw.strip())
        except ValueError:
            return None, None, None, "slurm job %s wrote unreadable rc.txt" % job_id, job_id
        stdout, stderr = _read(stage / "stdout.txt") or "", _read(stage / "stderr.txt") or ""
        if cli_rc in (UNSEEN_RC, PREFLIGHT_REFUSED_RC) and stderr.startswith("brood-conclave:"):
            return None, None, None, "slurm job %s: %s" % (job_id, stderr.strip()[:300]), job_id
        if preflight is not None and preflight_check is not None:
            why = preflight_check(_read(stage / "preflight.txt") or "",
                                  _read(stage / "preflight.err") or "")
            if why:
                return None, None, None, "slurm job %s: %s" % (job_id, why), job_id
        return cli_rc, stdout, stderr, None, job_id
    finally:
        if job_id:
            with _LOCK:
                _ACTIVE.pop(job_id, None)
            _cancel(found, job_id, sub_env, str(stage.parent))
        if stage is not None:
            _release(stage)
