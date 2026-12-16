"""Execution-class placement for the conclave's `claude` and `codex` CLI calls.

On a constrained host the heavy Node CLIs must not run locally:
subscriptions.py hands the exact argv to `run_cli_via_slurm()`, which follows
brood-review-gate's review_slurm.py (reimplemented; a skill never imports
another skill). Staging is a fresh private 0700 directory under shared state;
`sbatch --parsable --export=NONE --no-requeue` runs from an environment without
`LOR_*` or billing variables; the job runs commands under `env -i` with a
minimal non-secret environment, runs the caller's login preflight (exit status
included) and visibility check first, and is cancelled with its staging
removed on every exit path, including SIGTERM (`cancel_active_jobs`). A unique
job name is registered before sbatch starts, so a job accepted before its ID
is known is cancelled by name; a `<id>;<cluster>` ID is polled and cancelled on
that cluster. Queue wait does not count against the call timeout, which runs
from the job's `cli_started` marker; the preflight is bounded from `started`
and a job that never starts by BROOD_CONCLAVE_SLURM_QUEUE_SECONDS.

Placement (BROOD_CONCLAVE_SLURM=off|force|auto): auto offloads on a constrained
host, i.e. outside any Slurm job with any of sbatch, squeue or scancel on PATH
(a login node), or inside an agent-host job (`SLURM_JOB_NAME=sh_agent`, or a
pty plus `LOR_SESSION_ID`). A constrained host missing a tool reports offload
unavailable and never runs the CLI locally. Other Slurm jobs, including a
conclave job (job-name prefix, BROOD_CONCLAVE_SLURM_JOB), run locally and never
submit again. Declared limits: the board, the stage root and the CLIs with
their logins must be visible from compute nodes; SIGKILL skips `scancel`, so
`--time` bounds an orphan. Standard library only.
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
RESERVED = ("--job-name", "--export", "--requeue", "--parsable", "--chdir")  # and -J, -D
PREFLIGHT_REFUSED_RC = 86
UNSEEN_RC = 87
POLL_SECONDS = 1.0
SQUEUE_SECONDS = 10.0
GRACE_SECONDS = 15.0
COMMAND_TIMEOUT = 30.0
PROBE_SECONDS = 5.0
PREFLIGHT_SECONDS = 60.0
QUEUE_FACTOR, QUEUE_FLOOR = 3, 600.0  # default queue-wait cap: max(3 x timeout, 10 min)
TIME_MARGIN_MINUTES = 5
_JOB_ID = re.compile(r"^([0-9]+)(?:;([A-Za-z0-9_.-]+))?$")
_QOS = re.compile(r"(?:^|\s)QoS=(\S+)")
_ACTIVE, _STAGES = {}, set()  # stage -> job record (registered before sbatch); stages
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
    """Whether claude/codex calls run as Slurm jobs. A conclave job never submits.
    True on a constrained host even when a tool is missing: run_cli_via_slurm
    then reports offload unavailable instead of the CLI running here."""
    env = _env(environ)
    if own_job(env) or mode(env) == "off":
        return False
    if mode(env) == "force" or is_agent_host_job(env):
        return True
    if in_slurm_job(env):
        return False
    found = tools(env)
    return any(found[name] for name in TOOLS)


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
        ': > "$stage/started"',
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
            'pre_rc=$?; printf \'%s\\n\' "$pre_rc" > "$stage/preflight.rc"',
            'if [ "$pre_rc" -ne 0 ] || ! ( %s ); then' % gate,
            '  echo "brood-conclave: compute-node preflight refused the subscription '
            'login; CLI not started" > "$stage/stderr.txt"',
            '  : > "$stage/stdout.txt"; finish %d; exit %d'
            % (PREFLIGHT_REFUSED_RC, PREFLIGHT_REFUSED_RC),
            "fi"]
    lines += [': > "$stage/cli_started"',
              'run %s < "$stage/stdin.txt" > "$stage/stdout.txt" 2> "$stage/stderr.txt"'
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


def extra_clusters(environ=None):
    """The --clusters/-M value in BROOD_CONCLAVE_SLURM_EXTRA_ARGS, else None."""
    try:
        words = shlex.split(setting(_env(environ), "EXTRA_ARGS", ""))
    except ValueError:
        return None
    for i, word in enumerate(words):
        if word.startswith("--clusters="):
            return word.split("=", 1)[1] or None
        if word in ("-M", "--clusters"):
            return words[i + 1] if i + 1 < len(words) else None
        if word.startswith("-M"):
            return word[2:]
    return None


def extra_args_problem(environ=None):
    """Why EXTRA_ARGS cannot be used: it does not parse, or it would override
    an option cancellation and isolation rely on (long-option prefixes count)."""
    try:
        words = shlex.split(setting(_env(environ), "EXTRA_ARGS", ""))
    except ValueError as exc:
        return "%s_EXTRA_ARGS does not parse: %s" % (PREFIX, exc)
    bad = [w for w in words if w[:2] in ("-J", "-D") or len(w.split("=")[0]) > 2
           and any(r.startswith(w.split("=")[0]) for r in RESERVED)]
    return bad and "%s_EXTRA_ARGS may not set %s; the CLI is not run" % (
        PREFIX, " ".join(bad)) or None


def job_name(name):
    """A unique job name: cancellable before sbatch prints the job ID."""
    name = re.sub(r"[^A-Za-z0-9._-]", "-", str(name or "call"))[:40] or "call"
    return "%s%s-%s" % (JOB_PREFIX, name, secrets.token_hex(6))


def sbatch_argv(sbatch, name, stage, seconds, environ=None, partition=None):
    """name is the full job name from job_name()."""
    env = _env(environ)
    minutes = int(math.ceil((float(seconds) + PREFLIGHT_SECONDS) / 60.0)) + TIME_MARGIN_MINUTES
    argv = [sbatch, "--parsable", "--export=NONE", "--no-requeue",
            "--job-name=%s" % name,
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
    """(job_id, cluster or None) from `sbatch --parsable`; (None, None) if unreadable."""
    first = (stdout or "").strip().splitlines()[:1]
    match = _JOB_ID.match(first[0].strip()) if first else None
    return (match.group(1), match.group(2)) if match else (None, None)


def _on(cluster):
    return ["--clusters=%s" % cluster] if cluster else []


def _read(path):
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _job_gone(found, job_id, cluster, env, cwd, seconds=COMMAND_TIMEOUT):
    """Only an answered query reads as gone; a failed squeue never ends a call."""
    rc, out, err = _call([found["squeue"]] + _on(cluster) + ["-h", "-j", job_id, "-o", "%T"],
                         env, cwd, min(COMMAND_TIMEOUT, seconds))
    return (rc == 0 and not out.strip()) or (
        rc is not None and rc != 0 and "invalid job id" in err.lower())


def _sacct_state(found, job_id, cluster, env, cwd):
    if not found.get("sacct"):
        return "unknown"
    _, out, _ = _call([found["sacct"]] + _on(cluster) + ["-n", "-X", "-P", "-j", job_id,
                                                         "-o", "State"], env, cwd)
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


def _cancel(job, cwd):
    """scancel by job ID, or by the unique job name while the ID is unknown;
    a still-running sbatch is killed first so it cannot submit afterwards."""
    proc = job.get("proc")
    if job.get("job_id") is None and proc is not None and proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    target = [job["job_id"]] if job.get("job_id") else ["--name=%s" % job["name"]]
    _call([job["found"]["scancel"]] + _on(job.get("cluster")) + target, job["env"], cwd,
          seconds=10.0)


def cancel_active_jobs():
    """scancel every registered job (by name if sbatch has not printed its ID)
    and remove every tracked staging directory. Idempotent; never raises."""
    with _LOCK:
        active, stages = list(_ACTIVE.items()), set(_STAGES)
        _ACTIVE.clear()
        _STAGES.clear()
    for stage, job in active:
        stages.add(stage)
        try:
            _cancel(job, str(stage.parent))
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
    problem = tools_problem(env) or extra_args_problem(env)
    if problem:
        return None, None, None, problem, None
    found = tools(env)
    sub_env = submission_env(strip_key, env)
    seconds = float(seconds)
    queue = float(setting(env, "QUEUE_SECONDS", max(QUEUE_FACTOR * seconds, QUEUE_FLOOR)))
    stage = job = None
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
        name = job_name(name)
        job = {"found": found, "env": sub_env, "name": name, "job_id": None,
               "cluster": extra_clusters(env), "proc": None}
        with _LOCK:  # registered before sbatch starts, so SIGTERM can cancel by name
            if stage not in _STAGES:
                job = None
                return None, None, None, "slurm call cancelled: shutdown before submission", None
            _ACTIVE[stage] = job
        rc, out, err = _submit(job, sbatch_argv(found["sbatch"], name, stage, seconds, env,
                                                partition), str(stage))
        job_id, cluster = parse_job_id(out) if rc == 0 else (None, None)
        with _LOCK:
            shutting_down = _ACTIVE.get(stage) is not job
            if job_id:
                job.update(job_id=job_id, cluster=cluster or job["cluster"])
        if not job_id:
            return None, None, None, "sbatch submission failed: %s" % (
                (err or out or "exit %s" % rc).strip()[:300]), None
        if shutting_down:
            return None, None, None, "slurm job %s cancelled: shutdown during submission" \
                % job_id, job_id
        cluster = job["cluster"]
        next_squeue, gone_at, started, cli_at = 0.0, None, None, None
        limit, why = time.monotonic() + queue, "did not start within %.1fs" % queue
        while True:
            raw = _read(stage / "rc.txt")
            if raw is not None:
                break
            now = time.monotonic()
            if started is None and os.path.exists(str(stage / "started")):
                started = now
                limit, why = now + PREFLIGHT_SECONDS, "preflight exceeded %.1fs" \
                    % PREFLIGHT_SECONDS
            if cli_at is None and os.path.exists(str(stage / "cli_started")):
                cli_at = now
                limit, why = now + seconds, "timed out after %.1fs" % seconds
            if now >= limit:
                return None, None, None, "slurm job %s %s" % (job_id, why), job_id
            if gone_at is None and now >= next_squeue:
                next_squeue = now + SQUEUE_SECONDS
                if _job_gone(found, job_id, cluster, sub_env, str(stage), limit - now):
                    gone_at = now
            if gone_at is not None and now - gone_at >= GRACE_SECONDS:
                return None, None, None, "slurm job %s ended (%s) without writing rc.txt" % (
                    job_id, _sacct_state(found, job_id, cluster, sub_env, str(stage))), job_id
            time.sleep(POLL_SECONDS)
        try:
            cli_rc = int(raw.strip())
        except ValueError:
            return None, None, None, "slurm job %s wrote unreadable rc.txt" % job_id, job_id
        stdout, stderr = _read(stage / "stdout.txt") or "", _read(stage / "stderr.txt") or ""
        if cli_rc in (UNSEEN_RC, PREFLIGHT_REFUSED_RC) and stderr.startswith("brood-conclave:"):
            return None, None, None, "slurm job %s: %s" % (job_id, stderr.strip()[:300]), job_id
        try:  # the node's own clock: a late poll (a slow squeue) cannot accept a late answer
            ran = os.stat(str(stage / "rc.txt")).st_mtime - os.stat(
                str(stage / "cli_started")).st_mtime
        except OSError:
            ran = None
        if ran is not None and ran > seconds + 1.0:  # 1 s: coarse shared-storage mtimes
            return None, None, None, "slurm job %s timed out after %.1fs" % (job_id, seconds), \
                job_id
        if preflight is not None and preflight_check is not None:
            try:
                pre_rc = int((_read(stage / "preflight.rc") or "").strip())
            except ValueError:
                pre_rc = None
            why = "login check exit status missing" if pre_rc is None else preflight_check(
                _read(stage / "preflight.txt") or "", _read(stage / "preflight.err") or "",
                pre_rc)
            if why:
                return None, None, None, "slurm job %s: %s" % (job_id, why), job_id
        return cli_rc, stdout, stderr, None, job_id
    finally:
        if job is not None:  # still registered while cancelling, so SIGTERM finds it
            _cancel(job, str(stage.parent))
            with _LOCK:
                _ACTIVE.pop(stage, None)
        if stage is not None:
            _release(stage)


def _submit(job, argv, cwd):
    """sbatch as a tracked process: (rc, stdout, stderr); rc None on failure."""
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=job["env"], cwd=cwd)
    except OSError as exc:
        return None, "", "%s: %s" % (type(exc).__name__, exc)
    with _LOCK:
        job["proc"] = proc
    try:
        out, err = proc.communicate(timeout=COMMAND_TIMEOUT)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        return None, "", "sbatch timed out after %.0fs" % COMMAND_TIMEOUT
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
