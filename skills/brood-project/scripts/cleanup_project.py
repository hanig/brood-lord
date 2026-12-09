#!/usr/bin/env python3
"""Reclaim a finished project's external coordinator scratch, safely.

Usage: cleanup_project.py [PROJECT] [--state-dir DIR] [--root RUNS]
                          [--apply] [--full] [--prune-worktrees]
                          [--force-terminal] [--json]

Dry run by default: nothing is deleted without --apply. Every refusal fails
closed, before any deletion:

  exit 2  a path resolves inside an operated Git worktree or a promote_to
          destination, the state and run roots overlap, --state-dir, --root,
          a default project/state/run directory or lease.lock is a symlink
          (CLEANUP_REFUSED_PATH_POLICY); a cleanup root or target is, or
          contains, a forbidden container (/, /Users, /tmp, /private, home
          and its ancestors, the shared state bases and their family and
          projects directories, the temporary directory or the project
          itself; a project directory below one stays valid), or is,
          contains or lies inside a forbidden subtree (/Applications,
          /System, /Library, /usr, /etc, /opt, /bin, /sbin, /lib, /dev,
          /proc, /sys, /boot, /Users/Shared)
          (CLEANUP_REFUSED_FORBIDDEN_ROOT); or plan.json /
          swarm-state.json exists but cannot be read. Unreadable state is
          never deleted.
  exit 1  a state dir or run root has files but no swarm-state.json with a
          units object (CLEANUP_REFUSED_NO_COORDINATOR_STATE; always required
          for --full with explicit paths), a unit is not terminal (any LIVE
          state, NOT STARTED, an unknown
          state, or INCOMPLETE / NEEDS_HUMAN without --force-terminal), the
          coordinator lease is held, --full would remove a retained code
          worktree, a promote_to destination, an unrecorded unit's runs or
          an undrained tracker outbox, or an applied deletion failed
          part-way.
  exit 0  dry run reported, or every target was removed.

Scopes:
  default  keep_receipts: inside each runs/<unit>/<attempt> delete every entry
           except receipt.json (and evidence.md / test-output.txt up to 1 MiB),
           and delete STATE/cli-runs and STATE/codex-homes. swarm-state.json,
           the outbox, recovery snapshots, verifier output and retained code
           worktrees are kept, so report.py can still regenerate the report.
  --full   remove the whole state dir and run root, then the shared
           <slug>-<digest> parent if it is left empty. The state dir is
           emptied except lease.lock under the held flock; the lock is then
           released, lease.lock unlinked and the dir removed (an open,
           unlinked lease leaves an NFS .nfs* file that blocks rmdir). Use
           only after the final report is published outside both.

Without --state-dir/--root the per-project default is resolved through the
shared coordinator path policy, and the same <slug>-<digest> directory under
both brood-swarm/projects and legacy hanig-swarm/projects is cleaned if it
exists. No other project directory is ever considered.

Deletion never follows a symlink: links are unlinked, never traversed, and
every entry deleted, recursively, must have a real parent inside the real
state dir or run root it was chosen from, must be reached from that root
through no symlinked directory, and must not be a forbidden container or lie
in a forbidden subtree. --prune-worktrees runs `git worktree prune` (with
--dry-run unless
--apply) in each plan repository and the project checkout; it removes only
administrative entries whose worktree directory is already gone.

stdlib only, like the rest of the repo.
"""
import argparse
import errno
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from skill_paths import sibling_skill_root

_SWARM_SCRIPTS = sibling_skill_root(Path(__file__).parent.parent,
                                    "brood-project", "brood-swarm") / "scripts"
sys.path.insert(0, str(_SWARM_SCRIPTS))
import child_environment as CE  # noqa: E402
import coordinator_paths as CP  # noqa: E402

SCHEMA = 1
LIVE = ("RUNNING", "SUBMITTED", "PENDING", "PREEMPTED", "READY_FOR_PR",
        "NOT STARTED", "PREFLIGHT_REFUSED", "ALLOCATED")
TERMINAL = ("DONE", "FAILED", "ABANDONED", "SUPERSEDED", "HELD",
            "FAILED_EVIDENCE", "USAGE_ERROR")
# Terminal, but may still hold work nobody has recovered.
FORCE_TERMINAL = ("INCOMPLETE", "NEEDS_HUMAN")
FAMILIES = ("brood-swarm", "hanig-swarm")
KEEP_ALWAYS = ("receipt.json",)
KEEP_IF_SMALL = ("evidence.md", "test-output.txt")
SMALL = 1 << 20
STATE_SCRATCH = ("cli-runs", "codex-homes")
PROJECT_DIR_NAME = re.compile(r"^.+-[0-9a-f]{12}$")
# A cleanup root may lie below one, never be or contain one.
FORBIDDEN_CONTAINERS = ("/", "/Users", "/home", "/tmp", "/var", "/private",
                        "/private/tmp", "/private/var")
# A cleanup root may not be, contain or lie inside one.
FORBIDDEN_SUBTREES = ("/Applications", "/System", "/Library", "/usr", "/etc",
                      "/opt", "/bin", "/sbin", "/lib", "/dev", "/proc",
                      "/sys", "/boot", "/Users/Shared")
LEASE = "lease.lock"


class Refusal(Exception):
    def __init__(self, status, detail, code):
        Exception.__init__(self, detail)
        self.status, self.detail, self.code = status, detail, code


def _real(path):
    return os.path.realpath(os.path.expanduser(str(path)))


def _within(path, root):
    """Both already real. True when path is root or below it."""
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _read_json(path, label):
    """(object, present). A present file that does not parse refuses."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return None, False
    except OSError as exc:
        raise Refusal("CLEANUP_REFUSED_UNREADABLE_STATE",
                      "cannot read %s %s: %s" % (label, path, exc), 2)
    try:
        return json.loads(raw), True
    except ValueError as exc:
        raise Refusal("CLEANUP_REFUSED_UNREADABLE_STATE",
                      "%s %s is not valid JSON (%s); nothing was deleted"
                      % (label, path, exc), 2)


def _load_plan(project):
    plan, present = _read_json(os.path.join(project, "plan.json"), "plan")
    if not present:
        return {}
    if not isinstance(plan, dict) or not isinstance(
            plan.get("units", []), list):
        raise Refusal("CLEANUP_REFUSED_UNREADABLE_STATE",
                      "plan.json is not an object with a units list", 2)
    return plan


def _load_state(state_dir):
    state, present = _read_json(os.path.join(state_dir, "swarm-state.json"),
                                "coordinator state")
    if not present:
        return None
    if not isinstance(state, dict) or not isinstance(
            state.get("units", {}), dict):
        raise Refusal("CLEANUP_REFUSED_UNREADABLE_STATE",
                      "%s/swarm-state.json has no units object; nothing was "
                      "deleted" % state_dir, 2)
    return state


def _refuse_link(path):
    """Refuse before any resolution when path itself is a symlink."""
    text = os.path.expanduser(str(path))
    if os.path.islink(text):
        raise Refusal("CLEANUP_REFUSED_PATH_POLICY",
                      "refusing symlinked root %s" % text, 2)


def _locations(state, runs, explicit):
    """The resolved location, plus its legacy/new family twin if present.

    No location is resolved here: a symlinked state dir, run root or default
    project directory refuses instead of being followed.
    """
    locs = [(state, runs)]
    project = state.parent
    if (explicit or runs.parent != project
            or project.parent.name != "projects"
            or project.parent.parent.name not in FAMILIES):
        for path in (state, runs):
            _refuse_link(path)
        return locs
    base = project.parent.parent.parent
    for family in FAMILIES:
        twin = base / family / "projects" / project.name
        if twin != project and os.path.lexists(str(twin)):
            _refuse_link(twin)
            if twin.is_dir():
                locs.append((twin / "state", twin / "runs"))
    for sd, rr in locs:
        for path in (sd.parent, sd, rr):
            _refuse_link(path)
    return locs


def _unit_states(plan, primary_state, states):
    """[(location index, unit id, state)] for every recorded or planned unit."""
    rows = []
    for index, state in enumerate(states):
        for uid, rec in sorted(((state or {}).get("units") or {}).items()):
            value = rec.get("state") if isinstance(rec, dict) else None
            rows.append((index, uid, value if isinstance(value, str)
                         else "UNKNOWN"))
    recorded = set(((primary_state or {}).get("units") or {}))
    for unit in plan.get("units") or []:
        uid = unit.get("id") if isinstance(unit, dict) else None
        if not isinstance(uid, str):
            raise Refusal("CLEANUP_REFUSED_UNREADABLE_STATE",
                          "plan.json has a unit without a string id", 2)
        if uid not in recorded:
            rows.append((0, uid, "NOT STARTED"))
    return rows


def _lease_free(state_dir):
    """Hold the coordinator's own flock while cleaning, or refuse.

    Never creates lease.lock: a project that never ran has nothing to lock.
    """
    path = os.path.join(state_dir, LEASE)
    if os.path.islink(path):
        raise Refusal("CLEANUP_REFUSED_PATH_POLICY",
                      "refusing symlinked lease %s" % path, 2)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
                     | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise Refusal("CLEANUP_REFUSED_COORDINATOR_ACTIVE",
                      "cannot open %s: %s" % (path, exc), 1)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
            raise Refusal("CLEANUP_REFUSED_COORDINATOR_ACTIVE",
                          "a coordinator holds %s; stop it first" % path, 1)
        raise Refusal("CLEANUP_REFUSED_COORDINATOR_ACTIVE",
                      "cannot lock %s: %s" % (path, exc), 1)
    return fd


def _measure(path):
    """(files, bytes) without following any symlink."""
    try:
        st = os.lstat(path)
    except OSError:
        return 0, 0
    if not stat.S_ISDIR(st.st_mode):
        return 1, (st.st_size if stat.S_ISREG(st.st_mode) else 0)
    files = size = 0
    try:
        names = os.listdir(path)
    except OSError:
        return 0, 0
    for name in names:
        f, b = _measure(os.path.join(path, name))
        files, size = files + f, size + b
    return files, size


class Forbidden(object):
    """Real (and literal) forbidden containers and subtrees."""

    def __init__(self, containers=(), subtrees=()):
        self.containers = frozenset(containers)
        self.subtrees = frozenset(subtrees)

    def subtree(self, path):
        """The forbidden subtree path is, contains or lies inside, or None."""
        for root in sorted(self.subtrees):
            if _within(path, root) or _within(root, path):
                return root
        return None

    def hit(self, path):
        """The forbidden root path is or contains, or the subtree it is in.

        path is real. A path strictly below a container is permitted.
        """
        for root in sorted(self.containers):
            if _within(root, path):
                return root
        return self.subtree(path)


def _absolute_variants(raw):
    out = set()
    for path in raw:
        text = os.path.expanduser(str(path))
        if not os.path.isabs(text):
            continue
        out.add(os.path.normpath(text))
        out.add(_real(text))
    return out


def _forbidden_roots(project=None):
    """The roots cleanup never deletes and never cleans from.

    Containers: system containers, home and every ancestor of it, the shared
    state bases with their family/projects directories, the temporary
    directory and the project checkout. Subtrees: FORBIDDEN_SUBTREES.
    """
    raw = list(FORBIDDEN_CONTAINERS)
    home = Path.home()
    raw.append(str(home))
    raw.extend(str(a) for a in home.parents)
    real_home = Path(_real(home))
    raw.extend(str(a) for a in real_home.parents)
    temporary = tempfile.gettempdir()
    bases = [str(home / ".local" / "state"), temporary]
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        bases.append(xdg)
    for base in bases:
        raw.append(base)
        for family in FAMILIES:
            for sub in (family, family + "-state"):
                raw.append(os.path.join(base, sub))
                raw.append(os.path.join(base, sub, "projects"))
    if project is not None:
        raw.append(str(project))
    return Forbidden(_absolute_variants(raw),
                     _absolute_variants(FORBIDDEN_SUBTREES))


def _linked_parent(path, boundary):
    """Why path's unresolved parents below boundary are unsafe, or None.

    path must be spelled as boundary plus plain components; every directory
    between boundary and path's parent must not be a symlink.
    """
    prefix = boundary.rstrip(os.sep) + os.sep
    if not path.startswith(prefix):
        return "is not spelled below %s" % boundary
    parts = path[len(prefix):].split(os.sep)
    if any(part in ("", ".", "..") for part in parts):
        return "has an empty, . or .. component"
    current = boundary
    for part in parts[:-1]:
        current = os.path.join(current, part)
        if os.path.islink(current):
            return "is reached through symlinked directory %s" % current
    return None


def _remove(path, boundary_root, errors, skip_names=(), forbidden=None):
    """Delete path bottom-up inside boundary_root; never follow a symlink.

    Every step, recursive children included, re-checks that the entry's real
    parent lies inside the real boundary_root (or that the entry is that root
    itself and not a link), that no directory between boundary_root and the
    entry is a symlink, that the entry is not a forbidden container and that
    it is not in a forbidden subtree. A symlink is unlinked, never listed.
    Direct children named in skip_names are left in place, and then the
    directory itself is kept.
    """
    if forbidden is None:
        forbidden = _forbidden_roots()
    path = str(path)
    boundary = str(boundary_root)
    if _real(boundary) != boundary or boundary in forbidden.containers \
            or forbidden.subtree(boundary):
        errors.append("%s: boundary %s is not a real, permitted cleanup "
                      "root; refusing to delete" % (path, boundary))
        return 0
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return 0
    except OSError as exc:
        errors.append("%s: %s" % (path, exc))
        return 0
    is_link = stat.S_ISLNK(st.st_mode)
    if os.path.abspath(path) == boundary:
        if is_link or _real(path) != boundary:
            errors.append("%s: cleanup root is a link; refusing to delete"
                          % path)
            return 0
    else:
        name = os.path.basename(path)
        parent_real = _real(os.path.dirname(os.path.abspath(path)))
        if name in ("", ".", "..") or not _within(parent_real, boundary):
            errors.append("%s: real parent %s is outside %s; refusing to "
                          "delete" % (path, parent_real, boundary))
            return 0
        linked = _linked_parent(path, boundary)
        if linked:
            errors.append("%s: %s; refusing to delete" % (path, linked))
            return 0
    if not is_link:
        real = _real(path)
        if real in forbidden.containers or forbidden.subtree(real):
            errors.append("%s: forbidden root; refusing to delete" % path)
            return 0
    if is_link:
        try:
            os.unlink(path)
        except OSError as exc:
            errors.append("%s: %s" % (path, exc))
        return 0
    if stat.S_ISDIR(st.st_mode):
        freed = 0
        try:
            names = sorted(os.listdir(path))
        except OSError as exc:
            errors.append("%s: %s" % (path, exc))
            return 0
        kept = False
        for name in names:
            if name in skip_names:
                kept = True
                continue
            freed += _remove(os.path.join(path, name), boundary, errors,
                             forbidden=forbidden)
        if kept:
            return freed
        try:
            os.rmdir(path)
        except OSError as exc:
            errors.append("%s: %s" % (path, exc))
        return freed
    try:
        os.unlink(path)
    except OSError as exc:
        errors.append("%s: %s" % (path, exc))
        return 0
    return st.st_size if stat.S_ISREG(st.st_mode) else 0


def _protected_paths(plan, project):
    """(operated worktrees, promote_to destinations), as real paths."""
    worktrees = {_real(wt) for wt in CP.operated_worktrees(plan, cwd=project)}
    promoted = set()
    for unit in plan.get("units") or []:
        raw = unit.get("promote_to") if isinstance(unit, dict) else None
        if isinstance(raw, str) and raw.strip():
            text = os.path.expanduser(raw.strip())
            if not os.path.isabs(text):
                text = os.path.join(project, text)
            promoted.add(_real(text))
    return sorted(worktrees), sorted(promoted)


def _undrained(project, state_dir):
    """Tracker intents --full would lose: unacknowledged, conflicting, or
    unknowable because the receipt journal cannot be read."""
    import report as R  # the report's own reading, not a second one
    data = {"project": project, "state_dir": state_dir,
            "outbox": R._load_lines(os.path.join(state_dir, "outbox.jsonl"))}
    unack, _attested, conflicts, fatal = R.outbox_summary(data)
    problems = list(fatal)
    if unack:
        problems.append("%d unacknowledged tracker intent(s) in %s"
                        % (len(unack), state_dir))
    if conflicts:
        problems.append("%d conflicting tracker receipt(s) in %s"
                        % (len(conflicts), state_dir))
    return problems


def _guarded(target, roots):
    """The target's real parent must be inside one of the cleanup roots."""
    parent = _real(os.path.dirname(target))
    name = os.path.basename(target)
    return name not in ("", ".", "..") and any(
        _within(parent, r) for r in roots)


def _keep(name, path):
    if name in KEEP_ALWAYS:
        return True
    if name in KEEP_IF_SMALL:
        try:
            st = os.lstat(path)
        except OSError:
            return False
        return stat.S_ISREG(st.st_mode) and st.st_size <= SMALL
    return False


def _real_dirs(path, skipped, reason):
    """Sorted child directories that are real directories, not symlinks."""
    out = []
    try:
        names = sorted(os.listdir(path))
    except FileNotFoundError:
        return out
    except OSError as exc:
        skipped.append({"path": path, "reason": "unreadable: %s" % exc})
        return out
    for name in names:
        child = os.path.join(path, name)
        if os.path.isdir(child) and not os.path.islink(child):
            out.append((name, child))
        else:
            skipped.append({"path": child, "reason": reason})
    return out


def _default_targets(state_dir, runs_root, recorded, skipped):
    targets = []
    for name in STATE_SCRATCH:
        path = os.path.join(state_dir, name)
        if os.path.lexists(path):
            targets.append(path)
    for uid, unit_dir in _real_dirs(runs_root, skipped,
                                    "not a unit directory"):
        if uid not in recorded:
            skipped.append({"path": unit_dir, "reason":
                            "unit not recorded in coordinator state"})
            continue
        for _attempt, attempt_dir in _real_dirs(unit_dir, skipped,
                                                "not an attempt directory"):
            try:
                names = sorted(os.listdir(attempt_dir))
            except OSError as exc:
                skipped.append({"path": attempt_dir,
                                "reason": "unreadable: %s" % exc})
                continue
            for name in names:
                path = os.path.join(attempt_dir, name)
                if not _keep(name, path):
                    targets.append(path)
    return targets


def _full_refusals(state_dir, runs_root, recorded):
    for path in (state_dir, runs_root):
        _refuse_link(path)
    problems = []
    worktrees = os.path.join(state_dir, "code-worktrees")
    if os.path.isdir(worktrees) and not os.path.islink(worktrees):
        for name in sorted(os.listdir(worktrees)):
            problems.append("retained code worktree %s"
                            % os.path.join(worktrees, name))
    if os.path.isdir(runs_root):
        for uid in sorted(os.listdir(runs_root)):
            if uid not in recorded:
                problems.append("unrecorded unit directory %s"
                                % os.path.join(runs_root, uid))
    return problems


def _prune(plan, project, apply, errors):
    repos = []
    for unit in plan.get("units") or []:
        repo = unit.get("repo") if isinstance(unit, dict) else None
        if isinstance(repo, str) and repo:
            repos.append(os.path.join(project, os.path.expanduser(repo)))
    repos.append(project)
    tops = sorted({str(t) for t in (CP.git_top(r) for r in repos
                                    if os.path.isdir(r)) if t})
    out = []
    for top in tops:
        argv = ["git", "-C", top, "worktree", "prune", "--verbose"]
        if not apply:
            argv.insert(5, "--dry-run")
        try:
            p = subprocess.run(argv, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                               env=CE.child_env(), close_fds=True,
                               encoding="utf-8", errors="replace", timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append("git worktree prune in %s: %s" % (top, exc))
            continue
        if p.returncode != 0:
            errors.append("git worktree prune in %s exited %d: %s"
                          % (top, p.returncode, p.stderr.strip()[:300]))
            continue
        lines = [ln.strip() for ln in (p.stdout + p.stderr).splitlines()
                 if ln.strip()]
        out.append({"repo": top, "entries": lines})
    return out


def run(project, state_dir=None, root=None, apply=False, full=False,
        prune_worktrees=False, force_terminal=False):
    """Return (report dict, exit code). Deletes only when apply is True."""
    project = _real(project)
    report = {
        "schema_version": SCHEMA,
        "mode": "applied" if apply else "dry_run",
        "scope": "full" if full else "keep_receipts",
        "project": project, "state_dir": None, "runs_root": None,
        "locations": [], "live_units": [], "targets": [], "skipped": [],
        "bytes_reclaimable": 0, "bytes_reclaimed": 0,
        "pruned_worktrees": [], "errors": [], "status": None,
    }
    locks = {}
    try:
        return _run(report, locks, project, state_dir, root, apply, full,
                    prune_worktrees, force_terminal)
    except Refusal as refusal:
        report["status"] = refusal.status
        report["errors"].append(refusal.detail)
        return report, refusal.code
    finally:
        for fd in locks.values():
            os.close(fd)


def _owned_state(state):
    """Positive coordinator ownership: a state object with a units dict."""
    return isinstance(state, dict) and isinstance(state.get("units"), dict)


def _release(locks, sd):
    fd = locks.pop(sd, None)
    if fd is not None:
        os.close(fd)


def _remove_state_dir(sd, locks, errors, forbidden):
    """--full on a state dir: everything but the lease under the held flock,
    then release, unlink the lease and rmdir. Unlinking an open lease first
    leaves an NFS/WekaFS .nfs* silly-rename that makes rmdir fail."""
    freed = _remove(sd, sd, errors, skip_names=(LEASE,), forbidden=forbidden)
    _release(locks, sd)
    lease = os.path.join(sd, LEASE)
    if os.path.lexists(lease):
        if os.path.islink(lease) or _real(os.path.dirname(lease)) != sd:
            errors.append("%s: not a lease file inside %s; refusing to "
                          "delete" % (lease, sd))
            return freed
        try:
            os.unlink(lease)
        except OSError as exc:
            errors.append("%s: %s" % (lease, exc))
            return freed
    if os.path.lexists(sd):
        try:
            os.rmdir(sd)
        except OSError as exc:
            errors.append("%s: %s" % (sd, exc))
    return freed


def _run(report, locks, project, state_dir, root, apply, full,
         prune_worktrees, force_terminal):
    for raw in (state_dir, root):
        if raw is not None:
            _refuse_link(raw)
    plan = _load_plan(project)
    try:
        state, runs, _wts = CP.resolve_paths(
            state_dir=state_dir, root=root, plan=plan, cwd=project,
            need_root=True)
    except CP.PathPolicyError as exc:
        raise Refusal("CLEANUP_REFUSED_PATH_POLICY", str(exc), 2)
    report["state_dir"], report["runs_root"] = str(state), str(runs)
    explicit = state_dir is not None or root is not None
    forbidden = _forbidden_roots(project)
    locations = []
    for sd, rr in _locations(state, runs, explicit):
        sd, rr = _real(sd), _real(rr)
        for path in (sd, rr):
            hit = forbidden.hit(path)
            if hit:
                raise Refusal("CLEANUP_REFUSED_FORBIDDEN_ROOT",
                              "%s is, contains or lies in forbidden root "
                              "%s; nothing "
                              "was deleted" % (path, hit), 2)
        if _within(sd, rr) or _within(rr, sd):
            raise Refusal("CLEANUP_REFUSED_PATH_POLICY",
                          "state dir %s and run root %s overlap" % (sd, rr), 2)
        locations.append((sd, rr))
    report["locations"] = [{"state_dir": sd, "runs_root": rr}
                           for sd, rr in locations]
    worktrees, promoted = _protected_paths(plan, project)
    protected = sorted(set(worktrees) | set(promoted))
    for sd, rr in locations:
        for path in (sd, rr):
            # A cleanup root inside a protected path refuses outright; a
            # protected path inside a cleanup root is kept (default) or
            # refuses (--full) below.
            hit = [p for p in protected if _within(path, p)]
            if hit:
                raise Refusal("CLEANUP_REFUSED_PATH_POLICY",
                              "%s is inside protected path %s" % (path, hit[0]),
                              2)

    states = [_load_state(sd) for sd, _rr in locations]
    for (sd, rr), st in zip(locations, states):
        needed = (os.path.lexists(sd) or os.path.lexists(rr)
                  or (full and explicit))
        if needed and not _owned_state(st):
            raise Refusal("CLEANUP_REFUSED_NO_COORDINATOR_STATE",
                          "no swarm-state.json in %s; refusing to delete a "
                          "directory without coordinator state" % sd, 1)
    rows = _unit_states(plan, states[0], states)
    allowed = TERMINAL + (FORCE_TERMINAL if force_terminal else ())
    live = [{"unit": uid, "state": value,
             "state_dir": locations[index][0]}
            for index, uid, value in rows if value not in allowed]
    report["live_units"] = live
    if live:
        raise Refusal("CLEANUP_REFUSED_LIVE_UNITS",
                      "%d unit(s) are not terminal: %s" % (len(live), ", ".join(
                          "%s=%s" % (r["unit"], r["state"]) for r in live)), 1)
    for sd, _rr in locations:
        fd = _lease_free(sd)
        if fd is not None:
            locks[sd] = fd

    # (path, boundary root, whole cleanup root?)
    targets = []
    for (sd, rr), st in zip(locations, states):
        recorded = set(((st or {}).get("units") or {}))
        if full:
            problems = _full_refusals(sd, rr, recorded) + [
                "protected path %s" % p for p in protected
                if _within(p, sd) or _within(p, rr)] + _undrained(project, sd)
            if problems:
                raise Refusal("CLEANUP_REFUSED_PROTECTED_PATH",
                              "--full would remove: " + "; ".join(problems), 1)
            for path in (sd, rr):
                if os.path.isdir(path):
                    targets.append((path, path, True))
        else:
            for path in _default_targets(sd, rr, recorded, report["skipped"]):
                boundary = sd if _within(_real(os.path.dirname(path)), sd) \
                    else rr
                targets.append((path, boundary, False))

    # Every target is vetted before the first deletion.
    chosen = []
    for path, boundary, whole_root in sorted(targets):
        here = os.path.join(_real(os.path.dirname(path)),
                            os.path.basename(path))
        if not os.path.islink(path) and forbidden.hit(_real(path)):
            raise Refusal("CLEANUP_REFUSED_FORBIDDEN_ROOT",
                          "target %s is or contains a forbidden root; "
                          "nothing was deleted" % path, 2)
        clash = [p for p in protected
                 if _within(p, here) or _within(here, p)]
        if clash:
            report["skipped"].append({"path": path, "reason":
                                      "protected path %s" % clash[0]})
            continue
        if not whole_root and not _guarded(path, [boundary]):
            report["skipped"].append({"path": path, "reason":
                                      "real parent is outside the cleanup roots"})
            continue
        chosen.append((path, boundary, whole_root))

    state_dirs = {sd for sd, _rr in locations}
    for path, boundary, whole_root in chosen:
        files, size = _measure(path)
        entry = {"path": path, "files": files, "bytes": size,
                 "type": "link" if os.path.islink(path) else
                 "dir" if os.path.isdir(path) else "file"}
        report["targets"].append(entry)
        report["bytes_reclaimable"] += size
        if not apply:
            continue
        if whole_root and path in state_dirs:
            freed = _remove_state_dir(path, locks, report["errors"],
                                      forbidden)
        else:
            freed = _remove(path, boundary, report["errors"],
                            forbidden=forbidden)
        report["bytes_reclaimed"] += freed

    if apply and full:
        for parent in sorted({os.path.dirname(sd) for sd, rr in locations
                              if os.path.dirname(sd) == os.path.dirname(rr)}):
            if (PROJECT_DIR_NAME.match(os.path.basename(parent))
                    and os.path.basename(os.path.dirname(parent)) == "projects"
                    and forbidden.hit(parent) is None):
                try:
                    os.rmdir(parent)
                except OSError:
                    pass  # not empty: something we did not create is there
    if prune_worktrees:
        report["pruned_worktrees"] = _prune(plan, project, apply,
                                            report["errors"])
    report["skipped"].sort(key=lambda s: s["path"])
    if not apply:
        report["status"] = "DRY_RUN"
        return report, 0
    if report["errors"]:
        report["status"] = "PARTIAL"
        return report, 1
    report["status"] = "CLEANED"
    return report, 0


def _human(report):
    lines = ["cleanup %s (%s): %s" % (report["mode"], report["scope"],
                                      report["status"])]
    for loc in report["locations"]:
        lines.append("  state %s" % loc["state_dir"])
        lines.append("  runs  %s" % loc["runs_root"])
    for row in report["live_units"]:
        lines.append("  live: %s %s" % (row["unit"], row["state"]))
    for t in report["targets"]:
        lines.append("  %s %s (%d files, %d bytes)" % (
            "removed" if report["mode"] == "applied" else "would remove",
            t["path"], t["files"], t["bytes"]))
    for s in report["skipped"]:
        lines.append("  kept %s: %s" % (s["path"], s["reason"]))
    for p in report["pruned_worktrees"]:
        for entry in p["entries"]:
            lines.append("  worktree prune %s: %s" % (p["repo"], entry))
    lines.append("  bytes reclaimable %d, reclaimed %d" % (
        report["bytes_reclaimable"], report["bytes_reclaimed"]))
    for e in report["errors"]:
        lines.append("  error: %s" % e)
    if report["mode"] == "dry_run" and report["status"] == "DRY_RUN":
        lines.append("  nothing was deleted; re-run with --apply")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("project", nargs="?", default=".")
    ap.add_argument("--state-dir")
    ap.add_argument("--root")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--prune-worktrees", action="store_true")
    ap.add_argument("--force-terminal", action="store_true",
                    help="also clean INCOMPLETE and NEEDS_HUMAN units")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    report, code = run(args.project, args.state_dir, args.root, args.apply,
                       args.full, args.prune_worktrees, args.force_terminal)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(_human(report), file=sys.stdout if code == 0 else sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
