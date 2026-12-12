#!/usr/bin/env python3
"""provenance.py -- opt-in promoted provenance for contract.py (schema v1).

A promoted result (a phase's findings, checkpoints, benchmark tables) needs
more than "the predicates held": it needs a locked driver declaration, input
and output digests, and the counts the job observed. `init --promoted` locks
inputs and the driver; `check` verifies the locks and checks the job's evidence.
Large-file digests remain compute-node attestations unless rehashed locally.
A provenance breach is CONTRACT_VIOLATED, never SCIENTIFIC_PASS.

Loaded by contract.py only for promoted contracts; a non-promoted contract
never imports it. Standard library only, no network, Python 3.7+.
"""

import hashlib
import json
import math
import os
import re
import signal
import stat
import subprocess
import sys

PROVENANCE_SCHEMA_VERSION = 1
RESULT_TIER = "promoted"
# Files at or below this size are hashed wherever contract.py runs. Above it,
# a login node must not silently read multi-GB data: the digest comes from the
# compute node, or the caller opts in with --hash-large.
SMALL_FILE_BYTES = 2 * 1024 * 1024
MAX_JSON_BYTES = 16 * 1024 * 1024
HEX64 = re.compile(r"[0-9a-f]{64}\Z")
COMMIT_HEX = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
BOUND_KEYS = ("min", "max", "equals")
OBSERVED_COUNTS_DEFAULT = "observed_counts.json"
OUTPUT_DIGESTS_DEFAULT = "output_digests.json"
MODES = ("committed", "legacy_pinned")
ENTRYPOINT_KEYS = ("mode", "path", "realpath", "repo_relpath", "git_commit",
                   "repo_clean_tracked", "script_sha256", "wrapper_path",
                   "wrapper_sha256", "legacy_pin_reason")
INPUT_RECEIPT_KEYS = ("role", "path", "size_bytes", "sha256", "source_run_id")
# Device numbers depend on the mount; dev is diagnostic, not cross-node identity.
DIGEST_STAT_KEYS = (("mtime_ns", "st_mtime_ns"), ("ino", "st_ino"))
INPUT_STAT_KEYS = tuple(key for key, _ in DIGEST_STAT_KEYS) + ("dev",)
INPUT_KEYS = INPUT_RECEIPT_KEYS + INPUT_STAT_KEYS
OUTPUT_KEYS = ("role", "path", "size_bytes", "sha256")
# Ambient git variables would point every call below at some other repository
# than the one the driver lives in.
GIT_ENV_STRIP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                 "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
                 "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS",
                 "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS")


class ProvenanceError(Exception):
    """A promoted declaration that cannot be locked; contract.py exits 4."""


# --- io ---------------------------------------------------------------------

def _run(argv, cwd=None, timeout=60):
    """(rc, stdout bytes, stderr text). Never raises, never hangs."""
    env = {k: v for k, v in os.environ.items() if k not in GIT_ENV_STRIP}
    pr = None
    try:
        pr = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              start_new_session=True)
        out, err = pr.communicate(timeout=timeout)
        return pr.returncode, out or b"", (err or b"").decode(
            "utf-8", "replace").strip()
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(pr.pid), signal.SIGKILL)
        except (OSError, AttributeError):
            pass
        try:
            pr.communicate(timeout=10)
        except Exception:
            pass
        return 127, b"", "timed out after {}s".format(timeout)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as e:
        return 127, b"", str(e)


def _git(top, *args, literal_pathspecs=True):
    flags = ["--literal-pathspecs"] if literal_pathspecs else []
    return _run(["git", "-C", str(top), "--no-optional-locks", *flags, *args])


def sha256_file(path, stat_out=None):
    """(hexdigest, bytes read) of a regular file; OSError on anything else.

    `stat_out`, a list, receives the fstat taken BEFORE reading so a later
    stat check can detect writes that change the file's identity."""
    fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb", closefd=True) as fh:
        st = os.fstat(fh.fileno())
        if stat_out is not None:
            stat_out.append(st)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file ({})".format(
                stat.filemode(st.st_mode)))
        h = hashlib.sha256()
        n = 0
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
            n += len(chunk)
    return h.hexdigest(), n


def read_json(path):
    """(value, error). Regular files only, size-capped, non-blocking open."""
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb", closefd=True) as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                return None, "not a regular file"
            if st.st_size > MAX_JSON_BYTES:
                return None, "{} bytes, above the {}-byte limit".format(
                    st.st_size, MAX_JSON_BYTES)
            raw = fh.read(MAX_JSON_BYTES + 1)
        return json.loads(raw.decode("utf-8")), None
    except FileNotFoundError:
        return None, "missing"
    except (OSError, ValueError, RecursionError, MemoryError) as e:
        return None, "{}: {}".format(type(e).__name__, e)


def _abs(path, base):
    # Do not collapse '..' before realpath/open: the preceding component
    # could be a symlink, and the kernel follows it before processing '..'.
    return path if os.path.isabs(path) else os.path.join(str(base), path)


def _is_count(v):
    return (isinstance(v, (int, float)) and not isinstance(v, bool)
            and not (isinstance(v, float) and (math.isnan(v) or math.isinf(v))))


def _is_size(v):
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


# --- entrypoint identity ----------------------------------------------------

def _toplevel(directory):
    rc, out, _ = _git(directory, "rev-parse", "--show-toplevel")
    top = out.decode("utf-8", "replace").strip() if rc == 0 else ""
    return os.path.realpath(top) if top else None


def _inside(real, top):
    rel = os.path.relpath(real, top)
    if rel in (os.curdir, os.pardir) or rel.startswith(os.pardir + os.sep) \
            or os.path.isabs(rel):
        return None
    return rel.replace(os.sep, "/")


def _head_commit(top):
    rc, out, err = _git(top, "rev-parse", "--verify", "HEAD^{commit}")
    commit = out.decode("utf-8", "replace").strip()
    if rc != 0 or not COMMIT_HEX.match(commit):
        raise ProvenanceError("cannot read HEAD in {}: {}".format(
            top, err or commit or "no commit"))
    return commit


def _symlink_component(path):
    """Find a symlink in the original spelling, without collapsing '..'."""
    path = path.rstrip(os.sep) or os.sep
    while True:
        if os.path.islink(path):
            return path
        parent = os.path.dirname(path)
        if parent == path or not parent:
            return None
        path = parent


def declared_data_paths(pc):
    """(path, is_input) pairs eligible for the large-data work-tree exception."""
    inputs = [(rec["path"], True) for rec in pc.get("inputs") or ()
              if isinstance(rec, dict) and isinstance(rec.get("path"), str)
              and _is_size(rec.get("size_bytes"))
              and rec["size_bytes"] > SMALL_FILE_BYTES]
    outputs = [(rec["path"], False) for rec in pc.get("outputs") or ()
               if isinstance(rec, dict) and isinstance(rec.get("path"), str)]
    return tuple(dict.fromkeys(inputs + outputs))


def _large_file_exclusions(top, commit, paths):
    """Exclude only same-sized large regular blobs from the work-tree diff."""
    excluded = set()
    for path, is_input in paths:
        try:
            # Input identity follows symlinks. Stat the original spelling:
            # realpath alone can normalize an unreachable path to a file.
            st = os.stat(path) if is_input else os.lstat(path)
        except (OSError, ValueError):
            continue
        if (not stat.S_ISREG(st.st_mode) or st.st_size <= SMALL_FILE_BYTES
                or (not is_input and _symlink_component(path))):
            continue
        # Exclude the tracked target, not the input symlink itself.
        rel = _inside(os.path.realpath(path), top)
        if rel is None:
            continue
        rc, out, _ = _git(top, "ls-tree", "-l", "-z", commit, "--", rel)
        meta, _, name = out.partition(b"\t")
        fields = meta.split()
        if (rc == 0 and name == os.fsencode(rel) + b"\0" and len(fields) == 4
                and fields[0] in (b"100644", b"100755") and fields[1] == b"blob"
                and fields[3] == str(st.st_size).encode("ascii")):
            excluded.add(rel)
    return tuple(sorted(excluded))


def _diff(top, *args, exclude=()):
    return _git(top, "diff", "--no-ext-diff", "--no-textconv", *args, "--",
                *(":(top,literal,exclude)" + path for path in exclude),
                literal_pathspecs=not exclude)


def diff_without_large_data(cwd, paths):
    """Informational work-tree diff; None when no exclusion is needed."""
    top = _toplevel(cwd)
    if not top:
        return None
    try:
        commit = _head_commit(top)
    except ProvenanceError:
        return None
    exclude = _large_file_exclusions(top, commit, paths)
    if not exclude:
        return None
    rc, out, _ = _diff(top, commit, exclude=exclude)
    return out.decode("utf-8", "replace").strip() if rc == 0 else ""


def _tracked_clean(top, commit, exclude=()):
    """Check the entire index and the work tree apart from excluded data."""
    # Git can hide work-tree edits from both diffs with these index bits.
    # -v lowercases assume-unchanged tags; S (or s) is skip-worktree.
    rc, out, err = _git(top, "ls-files", "-v", "-z")
    if rc != 0:
        raise ProvenanceError("cannot read tracked index flags in {}: {}"
                              .format(top, err))
    for entry in out.split(b"\0"):
        tag = entry[:1]
        if tag == b"S" or tag.islower():
            path = entry[2:].decode("utf-8", "backslashreplace")
            raise ProvenanceError(
                "tracked file {!r} in {} has assume-unchanged or "
                "skip-worktree set; clear the index flags before verifying "
                "the tracked tree".format(path, top))
    # Git can compare the full staged index without reading the work tree.
    for extra, excluded in (((), exclude), (("--cached",), ())):
        rc, _, err = _diff(top, "--quiet", *extra, commit, exclude=excluded)
        if rc == 1:
            return False
        if rc != 0:
            raise ProvenanceError("cannot diff the tracked tree in {}: "
                                  "{}".format(top, err))
    return True


def _size_guard(label, path, size, hash_large):
    """Refuse to bulk-read a >2 MiB driver here unless --hash-large."""
    if size > SMALL_FILE_BYTES and not hash_large:
        raise ProvenanceError(
            "{} {} is {} bytes (> 2 MiB); a driver that large is not hashed "
            "on this node without --hash-large".format(label, path, size))


def _committed_identity(label, raw, cwd, hash_large=False, *, data_paths=()):
    joined = _abs(raw, cwd)
    try:
        lst = os.lstat(joined)
    except OSError as e:
        raise ProvenanceError("{} {!r} does not exist: {}".format(label, raw, e))
    if stat.S_ISLNK(lst.st_mode):
        raise ProvenanceError(
            "{} {!r} is a symlink; a committed driver is named by its own "
            "regular-file path in the repository (a tracked symlink, mode "
            "120000, or a link out of the repository is not a committed "
            "driver)".format(label, raw))
    real = os.path.realpath(joined)
    top = _toplevel(os.path.dirname(joined))
    rel = _inside(real, top) if top else None
    if rel is None:
        raise ProvenanceError(
            "{} {} is not inside a git repository work tree; a driver outside "
            "the repository (scratch space, a copied script) cannot be shown "
            "to be committed code. Commit it, or use --legacy-pinned with "
            "--script-sha256 and --legacy-pin-reason".format(label, real))
    commit = _head_commit(top)
    rc, out, err = _git(top, "ls-tree", "-z", commit, "--", rel)
    if rc != 0:
        raise ProvenanceError("cannot read HEAD's tree in {}: {}".format(
            top, err or "no commit"))
    entries = [e for e in out.split(b"\0") if e]
    meta, _, name = (entries[0].partition(b"\t") if len(entries) == 1
                     else (b"", b"", b""))
    if name.decode("utf-8", "replace") != rel:
        raise ProvenanceError("{} {} is not tracked at HEAD; commit it before "
                              "a promoted run".format(label, rel))
    fields = meta.decode("utf-8", "replace").split()
    mode, kind, oid = (fields + ["", "", ""])[:3]
    if mode == "120000" or kind != "blob" or mode not in ("100644", "100755"):
        raise ProvenanceError("{} {} is tracked as mode {} {}, not a regular "
                              "file blob".format(label, rel, mode, kind))
    # Size before any bulk read: the work-tree file, then the blob, so a
    # >2 MiB driver is neither hashed nor loaded from git here by default.
    _size_guard(label, real, lst.st_size, hash_large)
    rc, out, err = _git(top, "cat-file", "-s", oid)
    try:
        blob_size = int(out.decode("ascii", "replace").strip())
    except ValueError:
        blob_size = None
    if rc != 0 or blob_size is None:
        raise ProvenanceError("cannot read the size of {} at HEAD: {}".format(
            rel, err or "unreadable"))
    if blob_size != lst.st_size:
        raise ProvenanceError("{} {} differs from HEAD:{} ({} bytes on disk, "
                              "{} committed; an uncommitted edit); commit it "
                              "first".format(label, real, rel, lst.st_size,
                                             blob_size))
    rc, blob, err = _git(top, "cat-file", "blob", oid)
    if rc != 0:
        raise ProvenanceError("cannot read {} at HEAD: {}".format(rel, err))
    try:
        disk, _ = sha256_file(real)
    except OSError as e:
        raise ProvenanceError("{} {} is unreadable: {}".format(label, real, e))
    if disk != hashlib.sha256(blob).hexdigest():
        raise ProvenanceError("{} {} differs from HEAD:{} (an uncommitted "
                              "edit); commit it first".format(label, real, rel))
    if not _tracked_clean(top, commit, _large_file_exclusions(top, commit, data_paths)):
        raise ProvenanceError(
            "tracked files in {} differ from HEAD; commit changes to the "
            "tracked tree before a promoted run".format(top))
    if _head_commit(top) != commit:
        raise ProvenanceError("HEAD changed during init in {}".format(top))
    return {"path": joined, "realpath": real, "repo_root": top,
            "repo_relpath": rel, "git_commit": commit,
            "repo_clean_tracked": True, "sha256": disk}


def _legacy_identity(label, raw, cwd, pinned, hash_large=False, *, data_paths=()):
    joined = _abs(raw, cwd)
    real = os.path.realpath(joined)
    try:
        _size_guard(label, real, os.stat(real).st_size, hash_large)
        disk, _ = sha256_file(real)
    except OSError as e:
        raise ProvenanceError("{} {!r} is unreadable: {}".format(label, raw, e))
    if pinned is not None and disk != pinned:
        raise ProvenanceError("{} {} has sha256 {}, not the pinned {}".format(
            label, real, disk, pinned))
    ident = {"path": joined, "realpath": real, "repo_root": None,
             "repo_relpath": None, "git_commit": None,
             "repo_clean_tracked": False, "sha256": disk}
    top = _toplevel(os.path.dirname(real))
    rel = _inside(real, top) if top else None
    if rel is not None:
        try:
            commit = _head_commit(top)
            exclude = _large_file_exclusions(top, commit, data_paths)
            ident.update(repo_root=top, repo_relpath=rel, git_commit=commit,
                         repo_clean_tracked=_tracked_clean(top, commit, exclude))
        except ProvenanceError:
            pass
    return ident


# --- argv entrypoint --------------------------------------------------------
#
# The locked driver must be the program the command EXECUTES, not merely a
# word somewhere in argv: `python3 /tmp/ghost.py scripts/train.py` names the
# driver and runs the ghost. The walk below skips env assignments and known
# launcher/interpreter prefixes with their own options, then takes the FIRST
# program operand. It fails closed: an option it cannot classify, inline code
# (-c), stdin (-, -s) or a working-directory change is refused, so a
# misread can only cost a false refusal, never skip past the real program.

class _Refuse(Exception):
    pass


_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ENV_ASSIGN = re.compile("(" + _ENV_NAME.pattern + ")=")
_STARTUP_ENV = {"PATH", "HOME", "BASH_ENV", "ENV", "ZDOTDIR", "LD_PRELOAD",
                "LD_LIBRARY_PATH", "LD_AUDIT", "DYLD_INSERT_LIBRARIES",
                "DYLD_LIBRARY_PATH"}
_STARTUP_ENV_PREFIXES = ("SLURM_", "OMPI_MCA_", "PRTE_MCA_", "PMIX_MCA_",
                         "HYDRA_", "BASH_FUNC_", "PYTHON")
_SAFE_PYTHON_ENV = {"PYTHONUNBUFFERED", "PYTHONHASHSEED"}
_PWD = re.compile(r"\$(?:\{PWD\}|PWD(?![A-Za-z0-9_]))")
_PYTHON = re.compile(r"python(?:[0-9]+(?:\.[0-9]+)*)?\Z")
_SHELLS = ("bash", "sh", "zsh")
_LAUNCHERS = ("env", "srun", "mpirun", "mpiexec", "torchrun", "accelerate")
_SYSTEM_PREFIXES = ("/usr", "/bin", "/opt", "/Library")

# Python's own options (getopt-like clusters). Do not allow interactive
# mode, implementation-specific -X options, or bytecode validation overrides.
_MODULE_REFUSAL = ("promoted runs must invoke the locked script path directly, "
                   "e.g. 'python3 scripts/train.py', not '-m' or '--module'")
_PY_NOARG = set("bBdEIOPqsSuvx")
_PY_WARN_ACTIONS = {"default", "error", "ignore", "always", "module", "once"}

_SH_LONG_NOARG = {"--noprofile", "--norc", "--posix",
                  "--restricted", "--verbose", "--noediting",
                  "--no-rcs", "--no-globalrcs"}
_SH_STARTUP = {"--login", "--interactive", "--rcfile", "--init-file"}
_SH_NAMED_OPTIONS = {"errexit", "nounset", "pipefail", "xtrace", "noclobber"}

# srun: getopt_long. Short options with a required argument; optional-argument
# letters (I, K, k) only ever take an attached value. -D/--chdir is refused.
_SRUN_SHORT_ARG = set("AbCcdeGiJLMmNnopqrSTtWwx")
_SRUN_SHORT_OPT = set("IKk")
_SRUN_SHORT_NOARG = set("EHhlOQsuVvXZ")
_SRUN_LONG_NOARG = {"overcommit", "oversubscribe", "label", "unbuffered",
                    "quiet", "verbose", "hold", "exact", "disable-status",
                    "no-allocate", "preserve-env", "test-only", "contiguous",
                    "spread-job", "use-min-nodes", "whole", "x11"}
_SRUN_LONG_ARG = {"account", "begin", "constraint", "cpus-per-task",
                  "dependency", "error", "gpus", "input", "job-name",
                  "licenses", "clusters", "distribution", "nodes", "ntasks",
                  "output", "partition", "qos", "relative", "core-spec",
                  "threads", "time", "wait", "nodelist", "exclude", "mem",
                  "mem-per-cpu", "mem-per-gpu", "gres", "gpus-per-node",
                  "gpus-per-task", "gpus-per-socket", "cpus-per-gpu",
                  "ntasks-per-node", "ntasks-per-socket", "ntasks-per-core",
                  "ntasks-per-gpu", "cpu-bind", "mem-bind", "gpu-bind",
                  "mpi", "export", "jobid", "reservation", "comment",
                  "signal", "het-group", "priority", "sockets-per-node",
                  "cores-per-socket", "threads-per-core", "hint", "network",
                  "time-min", "tmp", "wckey", "open-mode", "mail-type",
                  "mail-user", "uid", "gid", "cpu-freq",
                  "deadline", "delay-boot", "gpu-freq", "switches",
                  "thread-spec", "acctg-freq"}
# Slurm's slurm_opt.c marks these optional_argument; a value must be attached
# with `=` and never consume the next word (which may be the program).
_SRUN_LONG_OPT = {"nice", "propagate", "bcast", "compress", "kill-command",
                 "resv-ports", "exclusive", "immediate", "kill-on-bad-exit",
                 "no-kill", "overlap", "pty"}

# torchrun / accelerate launch: accept only known options with known arity.
# An argparse abbreviation can be ambiguous or change across versions.
_TORCHRUN_BOOL = {"standalone", "module", "no_python", "run_path",
                  "use_env", "m"}
_TORCHRUN_ARG = {"nnodes", "nproc_per_node", "rdzv_backend", "rdzv_endpoint",
                 "rdzv_id", "rdzv_conf", "max_restarts", "monitor_interval",
                 "start_method", "role", "log_dir", "redirects", "r", "tee",
                 "t", "node_rank", "master_addr", "master_port",
                 "local_addr", "logs_specs", "local_ranks_filter",
                 "event_log_handler"}
_ACCEL_BOOL = {"cpu", "multi_gpu", "tpu", "ipex", "use_xpu",
               "use_mps_device", "use_deepspeed", "use_fsdp",
               "use_megatron_lm", "enable_cpu_affinity", "same_network",
               "tpu_use_cluster", "tpu_use_sudo", "debug", "quiet", "q",
               "module", "m", "no_python", "downcast_bf16",
               "dynamo_use_fullgraph", "dynamo_use_dynamic",
               "dynamo_use_regional_compilation"}
_ACCEL_ARG = {"config_file", "num_processes", "num_machines", "machine_rank",
              "main_process_ip", "main_process_port", "mixed_precision",
              "dynamo_backend", "dynamo_mode", "num_cpu_threads_per_process",
              "gpu_ids", "gradient_accumulation_steps",
              "deepspeed_config_file", "zero_stage",
              "offload_optimizer_device", "offload_param_device",
              "deepspeed_hostfile", "deepspeed_multinode_launcher",
              "rdzv_backend", "rdzv_conf", "max_restarts",
              "monitor_interval", "main_training_function"}

# mpirun (Open MPI / MPICH / Hydra): single- or double-dash long options.
_MPI_NOARG = {"allow-run-as-root", "oversubscribe", "v", "verbose", "q",
              "quiet", "tag-output", "timestamp-output", "report-bindings",
              "display-map", "use-hwthread-cpus", "noprefix", "l",
              "prepend-rank"}
_MPI_ARG = {"np": 1, "n": 1, "c": 1, "H": 1, "host": 1, "hosts": 1,
            "hostfile": 1, "machinefile": 1, "f": 1, "x": 1, "N": 1,
            "npernode": 1, "ppn": 1, "map-by": 1, "bind-to": 1,
            "rank-by": 1, "genv": 2, "env": 2,
            "output-filename": 1, "launcher": 1, "bootstrap": 1}


def expand_pwd(token, cwd):
    """`$PWD` / `${PWD}` as the shell expands them in the contract's cwd."""
    return _PWD.sub(lambda _m: str(cwd), token) if "$" in token else token


def _argparse_option(tok, bools, args):
    """(option name, number of following words it consumes)."""
    name, eq, _ = tok.lstrip("-").partition("=")
    name = name.replace("-", "_")
    if name in bools and not eq:
        return name, 0
    if name in args:
        return name, 0 if eq else 1
    raise _Refuse("cannot classify launcher option {!r}".format(tok))


def _guard_startup_env(name):
    if not _ENV_NAME.fullmatch(name):
        raise _Refuse("environment name {!r} must be a shell identifier"
                      .format(name))
    if name in _SAFE_PYTHON_ENV:
        return
    if name in _STARTUP_ENV or name.startswith(_STARTUP_ENV_PREFIXES):
        raise _Refuse("{} changes startup or import behavior; use a "
                      "locked wrapper for explicit setup".format(name))


def _skip_assignments(argv, i, *, env=False, shell_assignments=()):
    while i < len(argv):
        # `env` receives decoded argv; the shell instead recognizes assignment
        # words before quote removal and expansion.
        if not env and i not in shell_assignments:
            break
        assignment = _ENV_ASSIGN.match(argv[i])
        if assignment is None:
            if env and "=" in argv[i]:
                # env treats this as an assignment, not as a program path.
                raise _Refuse("env assignment name must be a shell identifier")
            break
        _guard_startup_env(assignment[1])
        i += 1
    return i


def _skip_env(argv, i):
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            return i + 1
        if tok in ("-i", "-", "--ignore-environment", "-0", "--null", "-v",
                   "--debug"):
            i += 1
        elif tok in ("-u", "--unset"):
            i += 2
        elif tok.startswith("--unset="):
            i += 1
        elif tok.startswith("-"):
            raise _Refuse("env option {!r} (split strings, chdir, or an "
                          "unknown flag) is not accepted in a promoted "
                          "command".format(tok))
        else:
            return i
    return i


def _python(argv, i):
    """Return the index of Python's explicit script operand."""
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            i += 1
            break
        if tok.startswith("--"):
            raise _Refuse("unknown python option {!r}".format(tok))
        if not tok.startswith("-") or tok == "-":
            break
        j = 1
        while j < len(tok):
            ch = tok[j]
            if ch == "c":
                raise _Refuse("python -c runs inline code, not the locked "
                              "script")
            if ch == "m":
                # Resolving a module can execute package initializers. No
                # filesystem lookup can prove which code Python will run.
                raise _Refuse(_MODULE_REFUSAL)
            if ch == "W":
                action = tok[j + 1:]
                if not action:
                    i += 1
                    action = argv[i] if i < len(argv) else ""
                # A colon-delimited warning filter can import a category
                # from an arbitrary module during Python startup.
                if action not in _PY_WARN_ACTIONS:
                    raise _Refuse("python -W requires a built-in warning action "
                                  "without filter fields")
                break
            if ch not in _PY_NOARG:
                raise _Refuse("unknown python option -{} in {!r}".format(
                    ch, tok))
            j += 1
        i += 1
    if i >= len(argv):
        raise _Refuse("python reads its program from stdin here")
    if argv[i] == "-":
        raise _Refuse("python - reads its program from stdin")
    return i


def _shell(argv, i, shell):
    while i < len(argv):
        tok = argv[i]
        if tok in ("--", "-") or (shell == "zsh" and tok == "-b"):
            i += 1
            break
        if tok.startswith("--"):
            if tok.split("=", 1)[0] in _SH_STARTUP:
                raise _Refuse("shell option {!r} permits startup files".format(tok))
            if tok in _SH_LONG_NOARG:
                i += 1
                continue
            raise _Refuse("cannot classify shell option {!r}".format(tok))
        if not (tok.startswith("-") or tok.startswith("+")) or len(tok) < 2:
            break
        letters = tok[1:]
        if "c" in letters or (tok[0] == "-" and "s" in letters):
            raise _Refuse("shell -c/-s runs inline or stdin code, not the "
                          "locked script")
        if "i" in letters or (tok[0] == "-" and "l" in letters):
            raise _Refuse("shell option {!r} permits startup files".format(tok))
        arg_flags = "oO" if shell == "bash" else "o"
        if (not letters.isascii() or not letters.isalpha()
                or (shell != "bash" and "O" in letters)
                or (shell == "zsh" and tok[0] == "-" and "b" in letters)
                or any(ch in arg_flags for ch in letters[:-1])):
            raise _Refuse("cannot classify shell option {!r}".format(tok))
        # Bash's -O/+O take a shopt name; zsh uses -o/+o, not -O/+O.
        if letters[-1] == "o":
            option = argv[i + 1] if i + 1 < len(argv) else ""
            if option not in _SH_NAMED_OPTIONS:
                raise _Refuse("shell option {!r} is not allowed in a promoted "
                              "command".format((tok + " " + option).rstrip()))
        i += 2 if letters[-1] in arg_flags else 1
    if i >= len(argv):
        raise _Refuse("the shell reads its program from stdin here")
    return i


def _srun(argv, i):
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            return i + 1
        if tok.startswith("--"):
            name, eq, value = tok[2:].partition("=")
            if name == "chdir":
                raise _Refuse("srun --chdir moves the working directory away "
                              "from the contract's cwd")
            if name in ("prolog", "epilog", "task-prolog", "task-epilog"):
                raise _Refuse("srun --{} runs an additional executable".format(name))
            if name == "container":
                raise _Refuse("srun --container changes the execution environment")
            if name == "export":
                if not eq:
                    if i + 1 >= len(argv):
                        raise _Refuse("srun --export needs an argument")
                    value = argv[i + 1]
                for entry in value.split(","):
                    _guard_startup_env(entry.partition("=")[0])
            if name in _SRUN_LONG_OPT or name in _SRUN_LONG_NOARG:
                i += 1
            elif name in _SRUN_LONG_ARG:
                i += 1 if eq else 2
            else:
                raise _Refuse("cannot classify srun option {!r}".format(tok))
            continue
        if not tok.startswith("-") or tok == "-":
            return i
        j, consumed = 1, 1
        while j < len(tok):
            ch = tok[j]
            if ch == "D":
                raise _Refuse("srun -D moves the working directory away from "
                              "the contract's cwd")
            if ch in _SRUN_SHORT_ARG:
                consumed = 1 if tok[j + 1:] else 2
                break
            if ch in _SRUN_SHORT_OPT:
                break
            if ch not in _SRUN_SHORT_NOARG:
                raise _Refuse("unknown srun option -{} in {!r}".format(
                    ch, tok))
            j += 1
        i += consumed
    return i


def _argparse_launcher(argv, i, bools, args):
    """(index of the script operand, no_python?)."""
    no_python = False
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            i += 1
            break
        if not tok.startswith("-") or tok == "-":
            break
        name, n = _argparse_option(tok, bools, args)
        if name in ("m", "module"):
            raise _Refuse(_MODULE_REFUSAL)
        no_python = no_python or name == "no_python"
        i += 1 + n
    return i, no_python


def _mpirun(argv, i):
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            return i + 1
        if not tok.startswith("-") or tok == "-":
            return i
        name, eq, value = tok.lstrip("-").partition("=")
        if name in ("wdir", "wd", "cwd", "chdir"):
            raise _Refuse("mpirun -{} moves the working directory away from "
                          "the contract's cwd".format(name))
        if name in ("mca", "gmca"):
            raise _Refuse("promoted commands cannot pass mpirun MCA overrides")
        if name in _MPI_NOARG and not eq:
            i += 1
        elif name in _MPI_ARG and (not eq or _MPI_ARG[name] == 1):
            arity = _MPI_ARG[name]
            if not eq and i + arity >= len(argv):
                raise _Refuse("mpirun -{} needs {} argument(s)".format(name, arity))
            if name in ("x", "genv", "env"):
                if not eq:
                    value = argv[i + 1]
                _guard_startup_env(value.partition("=")[0] if name == "x"
                                   else value)
            i += 1 if eq else 1 + arity
        else:
            raise _Refuse("cannot classify mpirun option {!r}".format(tok))
    return i


def _active_environment_prefixes():
    prefixes = (sys.prefix, os.environ.get("VIRTUAL_ENV"),
                os.environ.get("CONDA_PREFIX"))
    return {root for p in prefixes if p and os.path.isabs(p)
            for root in (os.path.normpath(p), os.path.realpath(p))}


def _trusted_program_path(tok, cwd, repo_roots, trusted_prefixes, matched_prefixes):
    """Can we interpret an explicit path as a standard launcher?"""
    path = _abs(tok, cwd)
    spelling, target = os.path.normpath(path), os.path.realpath(path)

    def under(p, root):
        return root != os.sep and os.path.commonpath((p, root)) == root

    excluded = {"/tmp", os.path.realpath("/tmp")}
    excluded.update(os.path.realpath(p) for p in repo_roots if p)
    if any(under(p, root) for p in (spelling, target) for root in excluded):
        return False
    matched = {root for root in trusted_prefixes
               if any(under(p, root) for p in (spelling, target))}
    trusted = matched.union(_SYSTEM_PREFIXES, map(os.path.realpath, _SYSTEM_PREFIXES))
    executable = os.path.realpath(sys.executable) if sys.executable else None
    # Validate both the spelling and the symlink target. A trusted spelling
    # must not turn a repository-local executable into a standard launcher.
    if not all(p == executable or any(under(p, root) for root in trusted)
               for p in (spelling, target)):
        return False
    if matched_prefixes is not None:
        matched_prefixes.update(matched)
    return True


def _script_operand(path, cwd):
    absolute = _abs(path, cwd)
    link = _symlink_component(absolute)
    if link is not None:
        raise _Refuse("script operand {!r} uses symlink {!r}; use the locked "
                      "file's own path".format(path, link))
    return os.path.realpath(absolute)


def executed_entrypoint(argv, cwd, repo_roots=(), *, shell_assignments,
                        trusted_prefixes=None, matched_prefixes=None):
    """The absolute path of the program `argv` executes, or raise _Refuse.

    `argv` is already $PWD-expanded. Launchers chain (`srun torchrun ...`,
    `env X=1 python3 ...`); interpreters end the walk at their first operand.
    Only the shell command prefix (using lexical assignment positions) or
    `env` (using decoded argv) can consume assignments.
    """
    if trusted_prefixes is None:
        trusted_prefixes = _active_environment_prefixes()
    i = _skip_assignments(argv, 0, shell_assignments=shell_assignments)
    while True:
        if i >= len(argv):
            raise _Refuse("no program to execute")
        tok = argv[i]
        base = os.path.basename(tok)
        if ("/" in tok and (base in _LAUNCHERS or base in _SHELLS
                            or _PYTHON.fullmatch(base))
                and not _trusted_program_path(tok, cwd, repo_roots,
                                              trusted_prefixes, matched_prefixes)):
            # This can still be a locked driver named e.g. `scripts/python3`;
            # it cannot vouch for some other driver in its argument list.
            return _script_operand(tok, cwd)
        if base == "env":
            i = _skip_assignments(argv, _skip_env(argv, i + 1), env=True)
        elif _PYTHON.match(base):
            i = _python(argv, i + 1)
            return _script_operand(argv[i], cwd)
        elif base in _SHELLS:
            i = _shell(argv, i + 1, base)
            return _script_operand(argv[i], cwd)
        elif base in ("srun", "mpirun", "mpiexec"):
            if ":" in argv[i + 1:]:
                raise _Refuse("{} standalone ':' can launch another program"
                              .format(base))
            parser = _srun if base == "srun" else _mpirun
            i = parser(argv, i + 1)
        elif base == "torchrun":
            i, no_python = _argparse_launcher(
                argv, i + 1, _TORCHRUN_BOOL, _TORCHRUN_ARG)
            if not no_python:
                return _launcher_script(argv, i, cwd)
        elif base == "accelerate":
            if i + 1 >= len(argv) or argv[i + 1] != "launch":
                raise _Refuse("only `accelerate launch` runs a script")
            i, no_python = _argparse_launcher(
                argv, i + 2, _ACCEL_BOOL, _ACCEL_ARG)
            if not no_python:
                return _launcher_script(argv, i, cwd)
        else:
            if "/" not in tok:
                # Executed directly, a bare name is searched on PATH, not in
                # the contract's cwd, so it cannot be tied to the lock.
                raise _Refuse("program {!r} is looked up on PATH; name the "
                              "locked script by path (./{} or "
                              "scripts/...)".format(tok, tok))
            return _script_operand(tok, cwd)


def _launcher_script(argv, i, cwd):
    if i >= len(argv):
        raise _Refuse("the launcher names no script")
    return _script_operand(argv[i], cwd)


def _split_command(command, cwd):
    """Return decoded argv and the positions of lexical assignment words.

    Only PWD expansion is determined by the contract. Single quotes and
    escaping protect literals; other shell syntax is not a static argv.
    """
    argv, word = [], []
    shell_assignments = set()
    bare_prefix = True
    quote = None
    i = 0
    while i < len(command):
        ch = command[i]
        i += 1
        if quote == "'":
            if ch == quote:
                quote = None
            else:
                word.append(ch)
        elif ch == "\\":
            following = command[i:i + 1]
            if not following:
                raise ProvenanceError("--command has a trailing backslash")
            if quote is None or following in '\\"$`\n':
                i += 1
                if following != "\n":
                    bare_prefix = False
                    word.append(following)
            else:
                word.append(ch)
        elif ch == quote:
            quote = None
        elif quote is None and ch in "'\"":
            quote = ch
            bare_prefix = False
            word.append("")  # preserve an explicitly empty argument
        elif ch == "$":
            bare_prefix = False
            pwd = _PWD.match(command, i - 1)
            if not pwd:
                raise ProvenanceError("--command supports only $PWD and "
                                      "${PWD} shell expansions")
            if quote is None and any(c in str(cwd) for c in " \t\n*?["):
                raise ProvenanceError("quote $PWD in --command to preserve "
                                      "the contract cwd as one word")
            word.append(str(cwd))
            i = pwd.end()
        elif ch in "`\x00" or (quote is None and (
                ch in "\n;&|<>()*?[]{}" or (not word and ch in "#~"))):
            raise ProvenanceError("--command must be a single simple shell "
                                  "command; unsupported syntax {!r}".format(ch))
        elif quote is None and ch in " \t":
            if word:
                argv.append("".join(word))
                word = []
                bare_prefix = True
        else:
            if ch == "=" and bare_prefix:
                # Shell assignment requires a literal identifier and '='.
                # Quoting/escaping/expanding the value is still allowed.
                if _ENV_ASSIGN.fullmatch("".join(word) + ch):
                    shell_assignments.add(len(argv))
                bare_prefix = False
            word.append(ch)
    if quote is not None:
        raise ProvenanceError("--command has an unterminated quote")
    if word:
        argv.append("".join(word))
    return argv, shell_assignments


def resolve_argv(command, argv_json, cwd):
    """Parse --command; --argv-json must match and cannot supply shell syntax."""
    argv, shell_assignments = _split_command(command, cwd)
    if argv_json is not None:
        try:
            declared = json.loads(argv_json)
        except ValueError as e:
            raise ProvenanceError("--argv-json is not valid JSON: {}".format(e))
        if not isinstance(declared, list) \
                or not all(isinstance(a, str) for a in declared):
            raise ProvenanceError("--argv-json must be a list of strings")
        if [a if a == token else expand_pwd(a, cwd)
                for a, token in zip(declared, argv)] != argv \
                or len(declared) != len(argv):
            raise ProvenanceError(
                "--argv-json {} does not match --command split into {}; the "
                "recorded argv must be the command that runs".format(
                    declared, argv))
    if not argv or not argv[0]:
        raise ProvenanceError("argv must be a non-empty list of strings with "
                              "a non-empty first element")
    return argv, shell_assignments


def _verify_command(command, cwd, script, wrapper, argv_json=None, *,
                    trusted_prefixes=None):
    argv, shell_assignments = resolve_argv(command, argv_json, cwd)
    # The executed entrypoint is the wrapper when one is declared (it then
    # runs the script), otherwise the script itself.
    target, what = ((wrapper["realpath"], "--wrapper") if wrapper
                    else (script["realpath"], "--script"))
    matched = set()
    try:
        roots = [ident.get("repo_root") for ident in (script, wrapper) if ident]
        ran = executed_entrypoint(argv, cwd, roots,
                                  shell_assignments=shell_assignments,
                                  trusted_prefixes=trusted_prefixes,
                                  matched_prefixes=matched)
    except _Refuse as e:
        raise ProvenanceError(
            "argv {} does not invoke the declared {}: {}; the code that runs "
            "must be the code that was locked".format(argv, what, e))
    if ran != target:
        raise ProvenanceError(
            "argv {} does not invoke the declared {}: it executes {}, not {}; "
            "the code that runs must be the code that was locked".format(
                argv, what, ran, target))
    return argv, sorted(matched)


# --- declarations -----------------------------------------------------------

def _parse_spec(spec, what, allowed):
    """A JSON object or ROLE=PATH, as a dict of allowed keys."""
    if isinstance(spec, dict):
        obj = spec
    elif isinstance(spec, str) and spec.strip().startswith("{"):
        try:
            obj = json.loads(spec)
        except ValueError as e:
            raise ProvenanceError("{} is not valid JSON: {}".format(what, e))
    elif isinstance(spec, str) and "=" in spec:
        role, _, path = spec.partition("=")
        obj = {"role": role, "path": path}
    else:
        raise ProvenanceError("{} {!r} must be ROLE=PATH or a JSON object"
                              .format(what, spec))
    if not isinstance(obj, dict):
        raise ProvenanceError("{} must be an object".format(what))
    unknown = sorted(set(obj) - set(allowed))
    if unknown:
        raise ProvenanceError("{} has unknown key(s) {}; allowed: {}".format(
            what, unknown, ", ".join(allowed)))
    for key in ("role", "path"):
        if not isinstance(obj.get(key), str) or not obj[key].strip():
            raise ProvenanceError("{} needs a non-empty {!r}".format(what, key))
    return obj


def _lock_input(obj, cwd, hash_large):
    path = _abs(obj["path"], cwd)
    pre_sha, pre_size = obj.get("sha256"), obj.get("size_bytes")
    if (pre_sha is None) != (pre_size is None):
        raise ProvenanceError("input {} must supply both sha256 and "
                              "size_bytes, or neither".format(path))
    if pre_sha is not None and (not isinstance(pre_sha, str)
                                or not HEX64.match(pre_sha)):
        raise ProvenanceError("input {} sha256 must be 64 lowercase hex "
                              "characters".format(path))
    if pre_size is not None and not _is_size(pre_size):
        raise ProvenanceError("input {} size_bytes must be a positive "
                              "integer".format(path))
    src = obj.get("source_run_id")
    if src is not None and not isinstance(src, str):
        raise ProvenanceError("input {} source_run_id must be a string or "
                              "null".format(path))
    identity = {key: obj[key] for key in INPUT_STAT_KEYS if key in obj}
    for key, value in identity.items():
        if not isinstance(value, int) or isinstance(value, bool):
            raise ProvenanceError("input {} {} is not an integer".format(path, key))
    try:
        st = os.stat(path)
    except OSError as e:
        if hash_large:
            raise ProvenanceError("input {} cannot be read with --hash-large: {}"
                                  .format(path, e))
        st = None
    if st is None:
        if pre_sha is None:
            raise ProvenanceError(
                "input {} is not readable here and carries no compute-node "
                "sha256/size_bytes".format(path))
        sha, size, local = pre_sha, pre_size, False
    else:
        if not stat.S_ISREG(st.st_mode):
            raise ProvenanceError("input {} is not a regular file; declare a "
                                  "manifest or archive file".format(path))
        size, local = st.st_size, True
        if size <= 0:
            raise ProvenanceError("input {} is empty".format(path))
        if pre_size is not None and pre_size != size:
            raise ProvenanceError("input {} is {} bytes, not the declared "
                                  "{}".format(path, size, pre_size))
        stale = _stale_digest(identity, st, require_all=False)
        if stale:
            raise ProvenanceError("input {} differs from its compute-node "
                                  "stat identity ({})".format(path, stale))
        if size <= SMALL_FILE_BYTES or hash_large:
            try:
                sha, _ = sha256_file(path)
            except OSError as e:
                raise ProvenanceError("input {} is unreadable: {}".format(
                    path, e))
            if pre_sha is not None and pre_sha != sha:
                raise ProvenanceError("input {} has sha256 {}, not the "
                                      "declared {}".format(path, sha, pre_sha))
        elif pre_sha is not None:
            sha = pre_sha
        else:
            raise ProvenanceError(
                "input {} is {} bytes (> 2 MiB); supply its compute-node "
                "sha256 and size_bytes, or pass --hash-large to read it "
                "here".format(path, size))
    rec = {"role": obj["role"], "path": path, "size_bytes": size,
           "sha256": sha, "source_run_id": src, "locally_verified": local}
    if local and size > SMALL_FILE_BYTES:
        rec.update(_stat_identity(st))
    rec.update(identity)
    return rec


def parse_bounds(raw):
    """Expected bounds from a JSON string or a path to a JSON file."""
    if raw is None:
        return {}
    if raw.strip().startswith("{"):
        try:
            val = json.loads(raw)
        except ValueError as e:
            raise ProvenanceError("--expected-bounds is not valid JSON: "
                                  "{}".format(e))
    else:
        val, err = read_json(raw)
        if err:
            raise ProvenanceError("--expected-bounds {}: {}".format(raw, err))
    if not isinstance(val, dict) or not val:
        raise ProvenanceError("--expected-bounds must be a non-empty object")
    for name, b in val.items():
        if not name or not isinstance(b, dict) or not b \
                or set(b) - set(BOUND_KEYS):
            raise ProvenanceError(
                "bound {!r} must be an object using only {}".format(
                    name, "/".join(BOUND_KEYS)))
        if not all(_is_count(v) for v in b.values()):
            raise ProvenanceError("bound {!r} values must be finite "
                                  "numbers".format(name))
        if "min" in b and "max" in b and b["min"] > b["max"]:
            raise ProvenanceError("bound {!r} has min > max".format(name))
    return val


def build(args, cwd, run_dir):
    """The locked provenance_contract for `init --promoted`, or raise."""
    phase = args.phase_id
    if not isinstance(phase, str) or not phase.strip():
        raise ProvenanceError("--promoted requires a non-empty --phase-id")
    legacy = bool(args.legacy_pinned)
    if not legacy and (args.script_sha256 or args.legacy_pin_reason):
        raise ProvenanceError("--script-sha256 and --legacy-pin-reason apply "
                              "only with --legacy-pinned")
    if legacy:
        if not args.script_sha256 or not HEX64.match(args.script_sha256):
            raise ProvenanceError("--legacy-pinned requires --script-sha256 "
                                  "<64 lowercase hex>")
        if not args.legacy_pin_reason or not args.legacy_pin_reason.strip():
            raise ProvenanceError("--legacy-pinned requires a non-empty "
                                  "--legacy-pin-reason")
    if not args.script:
        raise ProvenanceError("--promoted requires --script PATH, the driver "
                              "the job executes")
    hash_large = bool(args.hash_large)
    specs = list(args.provenance_input)
    if args.provenance_inputs:
        val, err = read_json(_abs(args.provenance_inputs, cwd))
        if err or not isinstance(val, list):
            raise ProvenanceError("--provenance-inputs {} must be a JSON list "
                                  "({})".format(args.provenance_inputs,
                                                err or "not a list"))
        specs.extend(val)
    inputs = [_lock_input(_parse_spec(s, "--provenance-input", INPUT_KEYS),
                          cwd, hash_large) for s in specs]
    # Every --output is a promoted output. --provenance-output names roles
    # (matched by resolved path) and may add outputs; it never drops one.
    declared = {}
    for path in dict.fromkeys(_abs(o, cwd) for o in (args.output or [])):
        declared.setdefault(os.path.realpath(path), []).append(path)
    outputs, seen = [], set()
    for s in args.provenance_output:
        obj = _parse_spec(s, "--provenance-output", ("role", "path"))
        path = _abs(obj["path"], cwd)
        key = os.path.realpath(path)
        if key in seen:
            raise ProvenanceError("an output path is declared more than once")
        seen.add(key)
        # Use the same spelling(s) as the predicates: an explicit alias can
        # later point elsewhere, or two declared paths can stop being aliases.
        outputs.extend({"role": obj["role"], "path": p}
                       for p in declared.pop(key, [path]))
    outputs.extend({"role": "output", "path": p}
                   for paths in declared.values() for p in paths)
    if not outputs:
        raise ProvenanceError("a promoted run must declare at least one "
                              "output (--provenance-output ROLE=PATH or "
                              "--output)")

    data_paths = () if hash_large else declared_data_paths(
        {"inputs": inputs, "outputs": outputs})
    if legacy:
        script = _legacy_identity("--script", args.script, cwd,
                                  args.script_sha256, hash_large,
                                  data_paths=data_paths)
        wrapper = (_legacy_identity("--wrapper", args.wrapper, cwd, None,
                                    hash_large, data_paths=data_paths)
                   if args.wrapper else None)
    else:
        script = _committed_identity("--script", args.script, cwd, hash_large,
                                      data_paths=data_paths)
        wrapper = (_committed_identity("--wrapper", args.wrapper, cwd,
                                       hash_large, data_paths=data_paths)
                   if args.wrapper else None)

    argv, trusted_prefixes = _verify_command(
        args.command, cwd, script, wrapper, args.argv_json)

    def lock(ident):
        return None if ident is None else {
            k: ident[k] for k in ("path", "realpath", "repo_root",
                                  "repo_relpath", "git_commit", "sha256")}

    bounds = args.expected_bounds
    if bounds is not None and not bounds.strip().startswith("{"):
        bounds = _abs(bounds, cwd)
    return {
        "provenance_schema_version": PROVENANCE_SCHEMA_VERSION,
        "result_tier": RESULT_TIER,
        "phase_id": phase,
        "entrypoint": {
            "mode": "legacy_pinned" if legacy else "committed",
            "path": script["path"], "realpath": script["realpath"],
            "repo_relpath": script["repo_relpath"],
            "git_commit": script["git_commit"],
            "repo_clean_tracked": script["repo_clean_tracked"],
            "script_sha256": script["sha256"],
            "wrapper_path": wrapper["path"] if wrapper else None,
            "wrapper_sha256": wrapper["sha256"] if wrapper else None,
            "legacy_pin_reason": args.legacy_pin_reason if legacy else None,
        },
        "locks": {"script": lock(script), "wrapper": lock(wrapper)},
        "argv": argv,
        "trusted_prefixes": trusted_prefixes,
        "inputs": inputs,
        "outputs": outputs,
        "observed_counts_file": _abs(args.observed_counts_file
                                     or os.path.join(str(run_dir),
                                                     OBSERVED_COUNTS_DEFAULT),
                                     cwd),
        "output_digests_file": _abs(args.output_digests_file
                                    or os.path.join(str(run_dir),
                                                    OUTPUT_DIGESTS_DEFAULT),
                                    cwd),
        "expected_bounds": parse_bounds(bounds),
    }


# --- verification -----------------------------------------------------------

def _verify_tree(repo_root, commit, data_paths):
    """Breaches of the commit, index or work tree (except declared large data)."""
    if not isinstance(repo_root, str) or not isinstance(commit, str) \
            or not COMMIT_HEX.match(commit):
        return ["locked repo_root/git_commit is missing or malformed"]
    breaches = []
    exclude = _large_file_exclusions(repo_root, commit, data_paths)
    try:
        head = _head_commit(repo_root)
        if head != commit:
            breaches.append("HEAD in {} moved from the locked commit {} to {}"
                            .format(repo_root, commit, head))
        if not _tracked_clean(repo_root, commit, exclude):
            breaches.append("tracked files in {} differ from HEAD since init "
                            "(repo_clean_tracked no longer holds)".format(
                                repo_root))
    except ProvenanceError as e:
        breaches.append(str(e))
    for extra, excluded in (((), exclude), (("--cached",), ())):
        rc, _, err = _diff(repo_root, "--quiet", *extra, commit,
                           exclude=excluded)
        if rc == 1:
            breaches.append(
                "tracked {} in {} differ from the locked commit {}; library "
                "code the driver imports changed after init".format(
                    "staged files" if extra else "files", repo_root, commit))
        elif rc != 0:
            breaches.append("cannot diff {} against the locked commit {}: "
                            "{}".format(repo_root, commit, err))
    return breaches


def verify_entrypoint(pc, command, cwd, hash_large=False):
    """Breaches of the locked driver, wrapper and tracked tree."""
    breaches = []
    data_paths = () if hash_large else declared_data_paths(pc)
    ep = pc.get("entrypoint") if isinstance(pc.get("entrypoint"), dict) else {}
    mode = ep.get("mode")
    if mode not in MODES:
        return ["entrypoint mode {!r} is not one of {}".format(mode, MODES)]
    locks = pc.get("locks") if isinstance(pc.get("locks"), dict) else {}
    trees = []
    for label in ("script", "wrapper"):
        lk = locks.get(label)
        if lk is None and label == "wrapper":
            continue
        if not isinstance(lk, dict) or not isinstance(lk.get("sha256"), str) \
                or not HEX64.match(lk["sha256"]):
            breaches.append("{} lock is missing or malformed".format(label))
            continue
        try:
            now_real = os.path.realpath(lk["path"])
            disk, _ = sha256_file(lk["realpath"])
        except (OSError, TypeError) as e:
            breaches.append("{} {} is unreadable: {}".format(
                label, lk.get("realpath"), e))
            continue
        if now_real != lk["realpath"]:
            breaches.append("{} {} now resolves to {}, not the locked "
                            "{}".format(label, lk["path"], now_real,
                                        lk["realpath"]))
        if disk != lk["sha256"]:
            breaches.append("{} {} was edited after init (sha256 {} != locked "
                            "{})".format(label, lk["realpath"], disk,
                                         lk["sha256"]))
        if mode == "committed":
            rc, blob, err = _git(lk.get("repo_root") or ".", "cat-file",
                                 "blob", "{}:{}".format(lk.get("git_commit"),
                                                        lk.get("repo_relpath")))
            if rc != 0:
                breaches.append("{} {}:{} is no longer readable: {}".format(
                    label, lk.get("git_commit"), lk.get("repo_relpath"), err))
            elif hashlib.sha256(blob).hexdigest() != lk["sha256"]:
                breaches.append("{} at {}:{} does not match the locked "
                                "sha256".format(label, lk.get("git_commit"),
                                                lk.get("repo_relpath")))
            tree = (lk.get("repo_root"), lk.get("git_commit"))
            if tree not in trees:
                trees.append(tree)
                breaches += _verify_tree(*tree, data_paths)
    if not breaches:
        try:
            # Older schema-v1 declarations used the verifier's current
            # environment. New ones use only the roots matched at init.
            prefixes = pc.get("trusted_prefixes")
            if "trusted_prefixes" in pc and (
                    not isinstance(prefixes, list) or not all(
                        isinstance(p, str) and os.path.isabs(p) and "\0" not in p
                        for p in prefixes)):
                raise ProvenanceError("trusted_prefixes must be a list of absolute paths")
            argv, _ = _verify_command(command, cwd, locks["script"],
                                      locks.get("wrapper"), trusted_prefixes=prefixes)
            if argv != pc.get("argv"):
                breaches.append("command argv no longer matches the locked argv")
        except (ProvenanceError, OSError, TypeError, ValueError) as e:
            breaches.append(str(e))
    return breaches


def verify_inputs(pc, hash_large):
    breaches = []
    for rec in pc.get("inputs") or []:
        if not isinstance(rec, dict) or not isinstance(rec.get("path"), str) \
                or not isinstance(rec.get("sha256"), str) \
                or not HEX64.match(rec["sha256"]) \
                or not _is_size(rec.get("size_bytes")):
            breaches.append("input record lacks a valid path, 64-hex sha256 "
                            "and positive size_bytes: {!r}".format(rec))
            continue
        path = rec["path"]
        try:
            st = os.stat(path)
        except OSError as e:
            if hash_large:
                breaches.append("input {} unreadable with --hash-large: {}"
                                .format(path, e))
            elif rec.get("locally_verified"):
                breaches.append("input {} disappeared since init".format(path))
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_size != rec["size_bytes"]:
            breaches.append("input {} is now {} bytes, not the locked "
                            "{}".format(path, st.st_size, rec["size_bytes"]))
        elif st.st_size <= SMALL_FILE_BYTES or hash_large:
            try:
                sha, _ = sha256_file(path)
            except OSError as e:
                breaches.append("input {} unreadable: {}".format(path, e))
                continue
            if sha != rec["sha256"]:
                breaches.append("input {} content changed since "
                                "init".format(path))
        else:
            # Off-node declarations can lack either identity field. Size was
            # already checked; compare only what was recorded in that case.
            stale = _stale_digest(rec, st, require_all=rec.get("locally_verified"))
            if stale:
                breaches.append("input {} does not match its locked file "
                                "identity ({}); re-declare against the intended "
                                "input, or check with --hash-large".format(
                                    path, stale))
    return breaches


def _load_digests(path, cwd):
    val, err = read_json(path)
    if err == "missing":
        return {}, None
    items = val.get("outputs") if isinstance(val, dict) else val
    if err or not isinstance(items, list):
        return {}, "output digests file {} is unusable: {}".format(
            path, err or "expected a list or {\"outputs\": [...]}")
    found = {}
    for it in items:
        if isinstance(it, dict) and isinstance(it.get("path"), str):
            found[_abs(it["path"], cwd)] = it
    return found, None


def _stat_identity(st):
    return dict(((key, getattr(st, attr)) for key, attr in DIGEST_STAT_KEYS),
                dev=st.st_dev)


def _stale_digest(entry, st, *, require_all=True):
    """Compare recorded stat identity; a match does not re-verify bytes."""
    for key, attr in DIGEST_STAT_KEYS:
        if key not in entry:
            if require_all:
                return "missing {}".format(key)
            continue
        v = entry[key]
        if not isinstance(v, int) or isinstance(v, bool):
            return "{} is not an integer".format(key)
        if v != getattr(st, attr):
            return "{} {} != recorded {}".format(key, getattr(st, attr), v)
    return None


def _verify_output(out, digests, hash_large, breaches):
    path = out["path"]
    rec = {"role": out["role"], "path": path, "size_bytes": None,
           "sha256": None}
    try:
        st = os.stat(path)
    except OSError:
        breaches.append("output {} does not exist".format(path))
        return rec
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
        breaches.append("output {} is not a non-empty regular file".format(
            path))
        return rec
    rec["size_bytes"] = st.st_size
    entry = digests.get(path)
    if entry is not None and (
            not isinstance(entry.get("sha256"), str)
            or not HEX64.match(entry["sha256"])
            or not _is_size(entry.get("size_bytes"))
            or entry["size_bytes"] != st.st_size):
        breaches.append("output {}: compute-node digest needs a 64-hex sha256 "
                        "and size_bytes equal to the file's {} "
                        "bytes".format(path, st.st_size))
        entry = None
    if st.st_size <= SMALL_FILE_BYTES or hash_large:
        try:
            rec["sha256"], _ = sha256_file(path)
        except OSError as e:
            breaches.append("output {} unreadable: {}".format(path, e))
            return rec
        if entry is not None and entry["sha256"] != rec["sha256"]:
            breaches.append("output {} does not match its compute-node "
                            "sha256".format(path))
    elif entry is not None:
        stale = _stale_digest(entry, st)
        if stale:
            breaches.append("output {}: stale compute-node digest ({}); "
                            "run `contract.py digest` on the current output "
                            "or check with --hash-large".format(path, stale))
            return rec
        rec["sha256"] = entry["sha256"]
    else:
        breaches.append(
            "output {} is {} bytes (> 2 MiB) and has no compute-node sha256; "
            "run `contract.py digest` in the job, or check with "
            "--hash-large".format(path, st.st_size))
    return rec


def _observed(pc, contract_path, breaches):
    path = pc.get("observed_counts_file")
    val, err = read_json(path) if isinstance(path, str) else (None, "unset")
    if err:
        breaches.append("observed counts {} {}; the job must write the counts "
                        "it observed (declared counts are never "
                        "substituted)".format(path, err))
        return None
    if not isinstance(val, dict) or not val:
        breaches.append("observed counts {} must be a non-empty JSON "
                        "object".format(path))
        return None
    bad = sorted(str(k) for k, v in val.items()
                 if not k or not _is_count(v) or v < 0)
    if bad:
        breaches.append("observed counts must be non-negative finite numbers; "
                        "bad: {}".format(", ".join(bad)))
    try:
        mtime_ns = os.stat(path).st_mtime_ns
        contract_ns = os.stat(contract_path).st_mtime_ns
    except OSError as e:
        breaches.append("cannot compare observed counts and contract "
                        "timestamps: {}".format(e))
    else:
        # Compare filesystem stamps, not time.time_ns(): a filesystem can
        # stamp both writes in one coarse tick behind the wall clock.
        if mtime_ns < contract_ns:
            breaches.append("observed counts {} predate this contract".format(path))
    return val


def _check_bounds(bounds, observed, breaches):
    if not isinstance(bounds, dict):
        breaches.append("expected_bounds is not an object")
        return
    for name, b in sorted(bounds.items()):
        if not isinstance(b, dict):
            breaches.append("bound {!r} is malformed".format(name))
            continue
        v = (observed or {}).get(name)
        if not _is_count(v):
            breaches.append("bound declared for {!r} but the observed counts "
                            "do not report it".format(name))
            continue
        if "min" in b and v < b["min"]:
            breaches.append("{} = {} is below min {}".format(name, v, b["min"]))
        if "max" in b and v > b["max"]:
            breaches.append("{} = {} is above max {}".format(name, v, b["max"]))
        if "equals" in b and v != b["equals"]:
            breaches.append("{} = {} does not equal {}".format(
                name, v, b["equals"]))


def check(contract, cwd, contract_path, terminal, hash_large):
    """(frozen provenance block, breaches) for `check`.

    The driver and inputs are always re-verified; outputs and observed counts
    only once the job is terminal, because a running job has not written them.
    """
    pc = contract.get("provenance_contract")
    breaches = []
    eb = pc.get("expected_bounds")
    if eb is not None and not isinstance(eb, dict):
        pc = dict(pc, expected_bounds={})
        breaches.append("expected_bounds is not an object")
    if pc.get("provenance_schema_version") != PROVENANCE_SCHEMA_VERSION \
            or pc.get("result_tier") != RESULT_TIER \
            or not isinstance(pc.get("phase_id"), str) \
            or not pc["phase_id"].strip():
        breaches.append("provenance_contract is not a promoted schema-v1 "
                        "declaration with a phase_id")
    breaches += verify_entrypoint(pc, contract.get("command"), cwd, hash_large)
    breaches += verify_inputs(pc, hash_large)
    outputs = [o for o in pc.get("outputs") or [] if isinstance(o, dict)
               and isinstance(o.get("path"), str)]
    if not outputs:
        breaches.append("no promoted outputs are declared")
    observed = None
    if terminal:
        digests, derr = _load_digests(pc.get("output_digests_file") or "",
                                      cwd)
        if derr:
            breaches.append(derr)
        outputs = [_verify_output(o, digests, hash_large, breaches)
                   for o in outputs]
        observed = _observed(pc, contract_path, breaches)
        _check_bounds(pc.get("expected_bounds") or {}, observed, breaches)
    else:
        outputs = [{"role": o.get("role"), "path": o["path"],
                    "size_bytes": None, "sha256": None} for o in outputs]
    ep = pc.get("entrypoint") if isinstance(pc.get("entrypoint"), dict) else {}
    block = {
        "provenance_schema_version": pc.get("provenance_schema_version"),
        "result_tier": pc.get("result_tier"),
        "phase_id": pc.get("phase_id"),
        "entrypoint": {k: ep.get(k) for k in ENTRYPOINT_KEYS},
        "argv": pc.get("argv"),
        "inputs": [{k: r.get(k) for k in INPUT_RECEIPT_KEYS}
                   for r in pc.get("inputs") or [] if isinstance(r, dict)],
        "outputs": [{k: r.get(k) for k in OUTPUT_KEYS} for r in outputs],
        "observed_counts": observed,
        "expected_bounds": pc.get("expected_bounds") or {},
    }
    return block, breaches


def write_digests(contract):
    """Hash every declared output or refuse the entire digest payload."""
    pc = contract.get("provenance_contract") or {}
    items = []
    for out in pc.get("outputs") or []:
        path = out.get("path") if isinstance(out, dict) else None
        if not isinstance(path, str) or not path:
            raise ProvenanceError("declared output is missing a valid path")
        st = []
        try:
            sha, size = sha256_file(path, st)
        except OSError as e:
            raise ProvenanceError("cannot digest output {}: {}".format(path, e))
        # Default check compares pre-read stat identity; same-stat rewrites
        # can only be detected by hashing again.
        items.append({"role": out.get("role"), "path": path,
                      "size_bytes": size, "sha256": sha,
                      **_stat_identity(st[0])})
    return pc.get("output_digests_file"), {"outputs": items}
