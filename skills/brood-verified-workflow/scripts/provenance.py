#!/usr/bin/env python3
"""provenance.py -- opt-in promoted provenance for contract.py (schema v1).

A promoted result (a phase's findings, checkpoints, benchmark tables) needs
more than "the predicates held": it needs to name the exact code that ran, the
exact bytes it read and wrote, and the counts the job itself observed. This
module locks that at `init --promoted` and re-verifies it at `check`, so a
ghost driver in scratch space, a dirty tracked library, an edit to the driver
between declaration and verification, a missing digest, or an observed count
outside its declared bounds is CONTRACT_VIOLATED, never SCIENTIFIC_PASS.

Loaded by contract.py only for promoted contracts; a non-promoted contract
never imports it. Standard library only, no network, Python 3.7+.
"""

import hashlib
import json
import math
import os
import re
import shlex
import signal
import stat
import subprocess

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
INPUT_KEYS = ("role", "path", "size_bytes", "sha256", "source_run_id")
OUTPUT_KEYS = ("role", "path", "size_bytes", "sha256")
# Ambient git variables would point every call below at some other repository
# than the one the driver lives in.
GIT_ENV_STRIP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                 "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY")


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


def _git(top, *args):
    return _run(["git", "-C", str(top), "--no-optional-locks",
                 "--literal-pathspecs", *args])


def sha256_file(path):
    """(hexdigest, bytes read) of a regular file; OSError on anything else."""
    fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb", closefd=True) as fh:
        st = os.fstat(fh.fileno())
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
    return os.path.abspath(path if os.path.isabs(path)
                           else os.path.join(str(base), path))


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


def _tracked_clean(top):
    """True when no tracked file differs from HEAD, staged or not."""
    for extra in (("HEAD",), ("--cached",)):
        rc, _, err = _git(top, "diff", "--quiet", "--no-ext-diff",
                          "--no-textconv", *extra, "--")
        if rc == 1:
            return False
        if rc != 0:
            raise ProvenanceError("cannot diff the tracked tree in {}: "
                                  "{}".format(top, err))
    return True


def _committed_identity(label, raw, cwd):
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
    rc, out, err = _git(top, "ls-tree", "-z", "HEAD", "--", rel)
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
    if not _tracked_clean(top):
        raise ProvenanceError(
            "tracked files in {} differ from HEAD; a promoted run imports "
            "library code from this tree, so every tracked file must be "
            "committed (git diff HEAD and git diff --cached must be "
            "empty)".format(top))
    return {"path": joined, "realpath": real, "repo_root": top,
            "repo_relpath": rel, "git_commit": _head_commit(top),
            "repo_clean_tracked": True, "sha256": disk}


def _legacy_identity(label, raw, cwd, pinned):
    joined = _abs(raw, cwd)
    real = os.path.realpath(joined)
    try:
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
            ident.update(repo_root=top, repo_relpath=rel,
                         git_commit=_head_commit(top),
                         repo_clean_tracked=_tracked_clean(top))
        except ProvenanceError:
            pass
    return ident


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
    try:
        st = os.stat(path)
    except OSError:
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
    return {"role": obj["role"], "path": path, "size_bytes": size,
            "sha256": sha, "source_run_id": src, "locally_verified": local}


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
    if legacy:
        script = _legacy_identity("--script", args.script, cwd,
                                  args.script_sha256)
        wrapper = (_legacy_identity("--wrapper", args.wrapper, cwd, None)
                   if args.wrapper else None)
    else:
        script = _committed_identity("--script", args.script, cwd)
        wrapper = (_committed_identity("--wrapper", args.wrapper, cwd)
                   if args.wrapper else None)

    if args.argv_json is not None:
        try:
            argv = json.loads(args.argv_json)
        except ValueError as e:
            raise ProvenanceError("--argv-json is not valid JSON: {}".format(e))
    else:
        try:
            argv = shlex.split(args.command)
        except ValueError as e:
            raise ProvenanceError("--command cannot be split into argv ({}); "
                                  "pass --argv-json".format(e))
    if not isinstance(argv, list) or not argv \
            or not all(isinstance(a, str) for a in argv):
        raise ProvenanceError("argv must be a non-empty list of strings")
    targets = {script["realpath"]} | ({wrapper["realpath"]} if wrapper
                                      else set())
    if not any(a and os.path.realpath(_abs(a, cwd)) in targets for a in argv):
        raise ProvenanceError(
            "argv {} does not invoke the declared --script{}; the code that "
            "runs must be the code that was locked".format(
                argv, " or --wrapper" if wrapper else ""))

    specs = list(args.provenance_input)
    if args.provenance_inputs:
        val, err = read_json(_abs(args.provenance_inputs, cwd))
        if err or not isinstance(val, list):
            raise ProvenanceError("--provenance-inputs {} must be a JSON list "
                                  "({})".format(args.provenance_inputs,
                                                err or "not a list"))
        specs.extend(val)
    inputs = [_lock_input(_parse_spec(s, "--provenance-input", INPUT_KEYS),
                          cwd, args.hash_large) for s in specs]
    outputs = []
    for s in (args.provenance_output
              or ["output=" + o for o in args.output]):
        obj = _parse_spec(s, "--provenance-output", ("role", "path"))
        outputs.append({"role": obj["role"], "path": _abs(obj["path"], cwd)})
    if not outputs:
        raise ProvenanceError("a promoted run must declare at least one "
                              "output (--provenance-output ROLE=PATH or "
                              "--output)")
    seen = [o["path"] for o in outputs]
    if len(set(seen)) != len(seen):
        raise ProvenanceError("an output path is declared more than once")

    def lock(ident):
        return None if ident is None else {
            k: ident[k] for k in ("path", "realpath", "repo_root",
                                  "repo_relpath", "git_commit", "sha256")}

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
        "expected_bounds": parse_bounds(args.expected_bounds),
    }


# --- verification -----------------------------------------------------------

def verify_entrypoint(pc):
    """Breaches of the locked driver and wrapper: closes post-init edits."""
    breaches = []
    ep = pc.get("entrypoint") if isinstance(pc.get("entrypoint"), dict) else {}
    mode = ep.get("mode")
    if mode not in MODES:
        return ["entrypoint mode {!r} is not one of {}".format(mode, MODES)]
    locks = pc.get("locks") if isinstance(pc.get("locks"), dict) else {}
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
        except OSError:
            if rec.get("locally_verified"):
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
        rec["sha256"] = entry["sha256"]
    else:
        breaches.append(
            "output {} is {} bytes (> 2 MiB) and has no compute-node sha256; "
            "run `contract.py digest` in the job, or check with "
            "--hash-large".format(path, st.st_size))
    return rec


def _observed(pc, epoch, breaches):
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
        mtime = os.stat(path).st_mtime
    except OSError:
        mtime = None
    if epoch is not None and mtime is not None and mtime + 1 < epoch:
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


def check(contract, cwd, epoch, terminal, hash_large):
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
    breaches += verify_entrypoint(pc)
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
        observed = _observed(pc, epoch, breaches)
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
        "inputs": [{k: r.get(k) for k in INPUT_KEYS}
                   for r in pc.get("inputs") or [] if isinstance(r, dict)],
        "outputs": [{k: r.get(k) for k in OUTPUT_KEYS} for r in outputs],
        "observed_counts": observed,
        "expected_bounds": pc.get("expected_bounds") or {},
    }
    return block, breaches


def write_digests(contract, cwd):
    """Hash every declared output; meant to run on the compute node."""
    pc = contract.get("provenance_contract") or {}
    items = []
    for out in pc.get("outputs") or []:
        try:
            sha, size = sha256_file(out["path"])
        except (OSError, KeyError, TypeError):
            continue
        items.append({"role": out.get("role"), "path": out["path"],
                      "size_bytes": size, "sha256": sha})
    return pc.get("output_digests_file"), {"outputs": items}
