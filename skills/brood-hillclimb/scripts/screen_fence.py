#!/usr/bin/env python3
"""Editable-file fence: every change since a pinned base must land in a repo-relative
allowlist that is disjoint from the frozen harness.

Entries are fnmatch patterns over POSIX repo paths (`*` crosses `/`); an entry ending
in `/` is a directory prefix. Ignore rules count only from `.gitignore` files, and
`.gitignore`, `.gitattributes` and `.gitmodules` are never editable, so a new rule
cannot hide a file. A same-UID writer can rewrite `.git` itself: this catches careless
edits outside the fence, it does not contain a hostile process.
"""
import argparse
import fnmatch
import json
import os
import shutil
import subprocess
import sys
import tempfile

NEVER_EDITABLE = (".gitignore", ".gitattributes", ".gitmodules")
GIT_FLAGS = ("-c", "core.fileMode=true", "-c", "core.symlinks=true", "-c", "core.quotePath=false")
SYMLINK_MODE = "120000"


class FenceError(Exception):
    pass


def normalize_editable(entries):
    """Sorted, de-duplicated tuple of entries; refuse absolute, `..`, `.git` and ignore files."""
    out = set()
    for raw in entries or ():
        if not isinstance(raw, str) or not raw or raw != raw.strip() or "\\" in raw or "\0" in raw:
            raise FenceError("editable entry %r is empty, padded or not a POSIX path" % (raw,))
        if raw.startswith("/") or os.path.isabs(raw):
            raise FenceError("editable entry %r is absolute" % raw)
        parts = raw[:-1].split("/") if raw.endswith("/") else raw.split("/")
        if ".." in parts:
            raise FenceError("editable entry %r uses .." % raw)
        if any(p in ("", ".") for p in parts):
            raise FenceError("editable entry %r is not a normalized repo-relative path" % raw)
        if ".git" in parts or parts[-1] in NEVER_EDITABLE:
            raise FenceError("editable entry %r names Git metadata or ignore rules" % raw)
        out.add(raw)
    if not out:
        raise FenceError("at least one editable entry is required")
    return tuple(sorted(out))


def allowed(path, entries):
    if path.rstrip("/").split("/")[-1] in NEVER_EDITABLE:
        return False
    for entry in entries:
        if entry.endswith("/"):
            if path.startswith(entry) or path + "/" == entry:
                return True
        elif fnmatch.fnmatchcase(path, entry):
            return True
    return False


def repo_root_of(path):
    for cur in (os.path.abspath(path), os.path.realpath(path)):
        while not os.path.lexists(os.path.join(cur, ".git")):
            if os.path.dirname(cur) == cur:
                break
            cur = os.path.dirname(cur)
        else:
            return cur
    return None


def _inside(path, root):
    rel = os.path.relpath(path, root)
    return None if rel == os.pardir or rel.startswith(os.pardir + os.sep) or os.path.isabs(rel) else rel


def harness_relpaths(harness, root):
    """Repo-relative POSIX paths naming each harness file under root, by abspath and realpath."""
    rels = set()
    for path in harness:
        for candidate in (os.path.abspath(path), os.path.realpath(path)):
            for base in (os.path.abspath(root), os.path.realpath(root)):
                rel = _inside(candidate, base)
                if rel:
                    rels.add(rel.replace(os.sep, "/"))
    return rels


def git(root, *args, extra_env=None, stdin=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(LC_ALL="C", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", **(extra_env or {}))
    proc = subprocess.run(["git", "-C", root] + list(GIT_FLAGS) + list(args), input=stdin,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    if proc.returncode:
        raise FenceError("git %s failed: %s" % (args[0], proc.stderr.decode("utf-8", "replace").strip()))
    return proc.stdout


def _paths(data):
    return [os.fsdecode(p) for p in data.split(b"\0") if p]


def validate(entries, harness, root=None):
    """Refuse an allowlist that covers a harness file by name, symlink or realpath."""
    entries = normalize_editable(entries)
    harness = [os.path.abspath(h) for h in harness]
    roots = {r for r in [root] + [repo_root_of(h) for h in harness] if r}
    real_harness = {os.path.realpath(h) for h in harness}
    for base in sorted(roots):
        for rel in sorted(harness_relpaths(harness, base)):
            if allowed(rel, entries):
                raise FenceError("editable allowlist covers frozen harness file %s" % rel)
    if root:
        listed = _paths(git(root, "ls-files", "-z", "--cached", "--others"))
        for rel in listed + [e for e in entries if "*" not in e and "?" not in e and "[" not in e]:
            if not allowed(rel, entries) and rel not in entries:
                continue
            real = os.path.realpath(os.path.join(root, rel))
            if real in real_harness or any(h.startswith(real.rstrip(os.sep) + os.sep) for h in real_harness):
                raise FenceError("editable path %s resolves to frozen harness %s" % (rel, real))
    return entries


def _raw(data):
    """Parse `git diff --raw -z` into (old_mode, new_mode, status, [paths])."""
    toks, i, out = data.split(b"\0"), 0, []
    while i < len(toks) and toks[i]:
        meta = toks[i].decode("ascii")[1:].split(" ")
        status = meta[4]
        width = 2 if status[0] in "RC" else 1
        out.append((meta[0], meta[1], status, [os.fsdecode(p) for p in toks[i + 1:i + 1 + width]]))
        i += 1 + width
    return out


def _kind(old_mode, new_mode, status):
    if status[0] == "M" and old_mode != new_mode:
        return "mode_changed"
    if status[0] == "T":
        return "symlink" if SYMLINK_MODE in (old_mode, new_mode) else "type_changed"
    return {"A": "added", "D": "deleted", "M": "modified", "U": "unmerged"}.get(status[0], "changed")


def inspect(repo_dir, entries, harness=(), base_commit=None):
    """Structured fence report; `clean` is False when any violation exists."""
    entries = normalize_editable(entries)
    root = os.path.realpath(os.fsdecode(git(repo_dir, "rev-parse", "--show-toplevel").strip()))
    base = git(root, "rev-parse", "--verify", "--quiet", "%s^{commit}" % (base_commit or "HEAD")).decode().strip()
    head = git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}").decode().strip()
    scratch = tempfile.mkdtemp(prefix="screen-fence-")
    try:
        return _inspect(root, entries, harness, base, head, scratch)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _worktree_index(root, base, scratch):
    """Git env for a scratch index holding the working tree over the base paths and the real index's paths.

    The index is seeded from `base` and refreshed from disk, so an index-only change (`git rm --cached`, a
    staged edit later undone on disk) is invisible while every working-tree change shows. New blobs go to a
    scratch object dir that borrows the repo's objects as an alternate; the repo's .git is not written.
    """
    objects = os.fsdecode(git(root, "rev-parse", "--git-path", "objects").strip())
    objects = objects if os.path.isabs(objects) else os.path.join(root, objects)
    env = {"GIT_INDEX_FILE": os.path.join(scratch, "index"), "GIT_OBJECT_DIRECTORY": os.path.join(scratch, "objects"),
           "GIT_ALTERNATE_OBJECT_DIRECTORIES": os.path.realpath(objects)}
    os.mkdir(env["GIT_OBJECT_DIRECTORY"])
    git(root, "read-tree", base, extra_env=env)
    paths = set(_paths(git(root, "ls-files", "-z", "--cached", extra_env=env)))
    paths |= set(_paths(git(root, "ls-files", "-z", "--cached")))  # the real index: what `git add` already named
    if paths:
        git(root, "update-index", "--add", "--remove", "-z", "--stdin", extra_env=env,
            stdin=b"".join(os.fsencode(p) + b"\0" for p in sorted(paths)))
    return env


def _inspect(root, entries, harness, base, head, scratch):
    env = _worktree_index(root, base, scratch)
    real_harness = {os.path.realpath(h) for h in harness}
    found, labels = {}, {}

    def flag(path, kind, detail=""):
        found.setdefault((path, kind), {"path": path, "kind": kind, "detail": detail})

    for old, new, status, (src, dst) in (r for r in _raw(git(
            root, "diff", "--cached", "--raw", "-z", "-M", "-C", "--find-copies-harder", "--no-ext-diff", base,
            extra_env=env)) if len(r[3]) == 2):
        labels[dst] = ("renamed" if status[0] == "R" else "copied", "from " + src)
    changed = set()
    for old, new, status, (path,) in _raw(git(root, "diff", "--cached", "--raw", "-z", "--no-renames", "--no-ext-diff",
                                              base, extra_env=env)):
        changed.add(path)
        if not allowed(path, entries):
            kind, detail = labels.get(path, (_kind(old, new, status), "%s -> %s" % (old, new)))
            flag(path, kind, detail)
    porcelain = git(root, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=no")
    for entry in _paths(porcelain):
        code, path = entry[:2], entry[3:]
        if "U" in code or code in ("AA", "DD"):  # the evaluated worktree is judged by the diff above
            flag(path, "unmerged", code)
    others = set(_paths(git(root, "ls-files", "-z", "--others", extra_env=env)))
    ignored = set(_paths(git(root, "ls-files", "-z", "--others", "--ignored", "--exclude-per-directory=.gitignore",
                             extra_env=env)))
    for path in sorted(others):
        if path.rstrip("/").split("/")[-1] in NEVER_EDITABLE:
            flag(path, "ignore_rules", "untracked ignore or attribute file")
        elif path not in ignored:
            changed.add(path)
            if not allowed(path, entries):
                flag(path, "untracked")
    tracked = _paths(git(root, "ls-files", "-z", "--cached", extra_env=env))
    for path in sorted(changed | {p for p in tracked if allowed(p, entries)}):  # unchanged symlinks count too
        full = os.path.join(root, path)
        if not allowed(path, entries) or not os.path.lexists(full):
            continue
        real = os.path.realpath(full)
        rel = _inside(real, root)
        if real in real_harness:
            flag(path, "harness_path", "resolves to frozen harness " + real)
        elif os.path.islink(full.rstrip("/")) and (rel is None or not allowed(rel.replace(os.sep, "/"), entries)):
            flag(path, "symlink_target", "points outside the editable allowlist: " + os.readlink(full.rstrip("/")))
    violations = sorted(found.values(), key=lambda v: (v["path"], v["kind"]))
    return {"repo": root, "base_commit": base, "head": head, "editable": list(entries),
            "violations": violations, "clean": not violations}


def main(argv=None):
    parser = argparse.ArgumentParser(description="editable-file fence for the rapid hill-climb loop")
    parser.add_argument("--repo-dir", required=True)
    parser.add_argument("--editable", required=True, nargs="+")
    parser.add_argument("--harness", nargs="*", default=[])
    parser.add_argument("--base-commit")
    args = parser.parse_args(argv)
    try:
        validate(args.editable, args.harness)  # by name; inspect reports live symlink tricks as violations
        report = inspect(args.repo_dir, args.editable, args.harness, args.base_commit)
    except (FenceError, OSError) as exc:
        print("refused: %s" % exc, file=sys.stderr)
        return 2
    print(json.dumps(report, indent=1, sort_keys=True))
    return 0 if report["clean"] else 2


if __name__ == "__main__":
    sys.exit(main())
