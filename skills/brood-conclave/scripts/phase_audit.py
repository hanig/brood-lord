"""brood-conclave phase-audit mode: spec-vs-results audit of a finished phase.

snapshot/ holds the spec, the executed drivers (copied from the path that ran, not from git),
receipts, small artifacts and clean git blobs; files over the copy limit are stat-ed, never
copied, hashed only with --verify-large-digests. Hard-fails come from board files alone; seats
cannot outvote them. Relative paths resolve against the manifest's (or receipt's) directory.
Boards keep code-audit's layout (board.json "audit", manifest.json; snapshot_manifest.json is a
copy) so audit.py's boundary and finding helpers apply unchanged. No model id is named here."""

import json
import math
import os
import re
import shutil
import stat
from pathlib import Path

import audit
from audit import AuditError

MODE, MIN_SEATS, VERDICT_NAME = "phase-audit", audit.MIN_SEATS, "phase-audit-verdict.json"
MAX_COPY_BYTES, MAX_REPO_BYTES, TEMPLATE_PREFIX = 2 << 20, 64 << 20, "phase_audit_"
MAX_MANIFEST_BYTES = 16 << 20  # parsed whole, so always hashed; never copied
STATUSES = ("incomplete", "hold_rework", "unresolved_dispute", "pass")
CHECKLIST = ("driver_wiring", "no_hardcoded_outputs", "design_and_counts",
             "provenance_and_caches", "comparator_and_leakage", "result_reconciliation")
CHECK_STATUSES = ("pass", "fail", "unverifiable")
STANCE_KEYS = CHECK_STATUSES + ("missing",)
DIGEST_SOURCES = ("reverified", "receipt_attested", "declared_only")
STRATA = ("spec", "executed_scripts", "receipts", "artifacts", "repo")
# repo_commits/<commit[:12]>/ holds a run's executed commit's files that differ from repo/
CITE_STRATA, LIBRARY_STRATA = STRATA + ("repo_commits",), ("repo", "repo_commits")
SCRIPT_MODES = ("committed", "legacy_pinned", "wrapper")
MISSING, DECLARED_ONLY, ABSENT = "MISSING_PROMOTED_PROVENANCE", "DECLARED_ONLY_BINARY", \
    "MISSING_IO_FILE"
MISSING_CODES = (MISSING, DECLARED_ONLY, ABSENT)
HOLD_CODES = ("EXECUTED_SCRIPT_SHA_MISMATCH", "SCRIPT_GIT_BLOB_MISMATCH", "DIRTY_REPO_PROVENANCE",
              "INVALID_LEGACY_PIN", "UNBACKED_PROMOTED_ARTIFACT", "BROKEN_RUN_LINEAGE",
              "BINARY_INTEGRITY_MISMATCH", "COUNT_BOUND_VIOLATION", "PHASE_ID_MISMATCH")
SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
# A citation must name evidence: a file line, a snapshot stratum path, a JSON path, a digest
# or a named count; prose like "ok" or "x" names none.
CITE_DIGEST = re.compile(r"sha256:[0-9a-f]{8,64}")
CITATION = re.compile(r"\$\.\w|\bprovenance\.\w+\.\w|\b" + CITE_DIGEST.pattern +
                      r"\b|(?<![\w])[0-9a-f]{16,64}(?![\w])"
                      r"|\b[A-Za-z_][\w.]*\s*[=:]\s*-?\d+(?:\.\d+)?(?![\w.])")
# A compact integer count must look like a count key, not an extensionless filename:line.
CITE_NAMED_COUNT = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+:[0-9]+"
                              r"|[A-Za-z_][A-Za-z0-9_-]+:[0-9]+\.[0-9]+")
CITE_LINES = re.compile(r":\d+(?:-\d+)?")
CITE_REF = re.compile(r"(?P<path>.+?)(?P<lines>" + CITE_LINES.pattern + r")")
CITE_JSON_KEY = re.compile(r"[A-Za-z_$][A-Za-z0-9_.$\[\]-]*")
CITE_JSON_REF = re.compile(r"\.json[:#]", re.IGNORECASE)
CITE_LEADING, CITE_CLOSING = "([{`\"'*", ")]}`\"'*"
CITE_TRAILING = CITE_CLOSING + ",."
CITE_PATH_LEADING = CITE_LEADING + "_"
CITE_START = re.compile(r"(?:^|[\s;])(?=[^\s;])")
MANIFEST_KEYS = {"schema_version", "phase_id", "plan", "receipts", "promoted_artifacts"}
_text, _read_json, _write_json, _sha256 = audit._text, audit._read_json, audit._write_json, \
    audit.sha256_bytes
crux_view, readable_routes = audit.crux_view, audit.readable_routes
verify_boundaries, all_findings = audit.verify_boundaries, audit.all_findings


def hash_large(path):
    """The only place a file over the copy limit is ever hashed."""
    return audit.sha256_file(path)


def is_phase_audit(meta):
    return isinstance(meta, dict) and meta.get("mode") == MODE


is_audit = is_phase_audit  # conclave.py drives both audit modes through one interface


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _size(v):
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _sha(v):
    return isinstance(v, str) and bool(audit.SHA256_HEX.match(v))


def _slug(value, what):
    if not (isinstance(value, str) and SLUG.match(value)):
        raise AuditError("%s %r is not a slug ([A-Za-z0-9._-])" % (what, value))
    return value


def _name(path):
    name = os.path.basename(str(path))
    return name if name not in ("", ".", "..") else "file"


def _stratum_path(path):
    return "/" in path and path.split("/")[0] in CITE_STRATA


def _ref_resolves(path, lines, index):
    """A stratum-qualified reference names exactly that snapshot file (or, without a line,
    directory); only a bare path:line may name the tail of one (repo/<path>, ...)."""
    if _stratum_path(path):
        names = [path] if path in index else []
        if not names and not lines:  # a stratum directory
            clean = path.rstrip("/")
            return any(p.startswith(clean + "/") for p in index)
    else:
        names = [path] if path in index else [p for p in sorted(index) if p.endswith("/" + path)]
    return any(not audit.location_problem(name + lines, index) for name in names)


def _cite_token(word, trailing=CITE_TRAILING):
    """Peel closing punctuation on either side of one separator colon, not a line suffix."""
    token = word.rstrip(trailing)
    separator = token.endswith(":")
    return (token[:-1].rstrip(trailing) if separator else token), separator


def _cite_unwrap(text):
    unwrapped = text.lstrip(CITE_PATH_LEADING)
    # Treat '_' as a closing delimiter only when used to wrap the reference.
    return unwrapped, "_" if "_" in text[:len(text) - len(unwrapped)] else ""


def _spaced_json_selector(text):
    """Distinguish a JSON key assignment after ': ' from a quoted JSON value."""
    parts = text.split(maxsplit=1)
    if not parts:
        return None
    key = parts[0]
    rest = parts[1] if len(parts) == 2 else ""
    if "=" not in key and not rest.startswith("="):
        return None
    if text.startswith(("{", "[")):
        try:
            _, end = json.JSONDecoder().raw_decode(text)
        except (ValueError, RecursionError):
            pass
        else:
            if not text[end:].lstrip().startswith("="):
                return None  # '=' inside a JSON value, not a selector assignment
    return key, rest


def _indexed_ref(text, paths, index, *, trailing=CITE_TRAILING):
    """Consume an indexed path or bare path:line alias in a citation list."""
    for path in paths:
        if not text.startswith(path):
            continue
        exact = path in index
        tail = text[len(path):]
        if not tail or tail[0].isspace():
            if exact:
                return True, tail.lstrip()
            continue
        suffix, *rest = tail.split(maxsplit=1)
        remaining = rest[0] if rest else ""
        token, separator = _cite_token(suffix, trailing)
        if CITE_LINES.fullmatch(token):
            if not exact and CITE_DIGEST.fullmatch(path + token):
                continue
            return _ref_resolves(path, token, index), "" if separator else remaining
        if not exact:  # suffix aliases need an explicit line or range
            continue
        if token and token[0] not in ":#":  # repo/foo is not a reference in repo/foo+bar.py
            continue
        if not token and not separator:  # closing punctuation on a bare path
            return True, remaining
        is_json = path.lower().endswith(".json")
        if not token:  # path: <description> or JSON path: key = value
            selector = _spaced_json_selector(remaining) if is_json else None
            if selector is None:
                return True, ""
            key_token, remaining = selector
        else:
            key_token = suffix[1:]
        # Check selector syntax, not the field or value, and keep brackets in indexed keys.
        key, sep, value = key_token.partition("=")
        valid = is_json and CITE_JSON_KEY.fullmatch(
            key.lstrip(CITE_LEADING).rstrip(CITE_TRAILING.replace("]", ""))) is not None
        if valid and (sep or remaining.startswith("=")) and not value:
            # Skip a separate value token even if it looks like a path (e.g. key = tag:1).
            parts = (remaining if sep else remaining[1:]).split(maxsplit=1)
            remaining = parts[1] if len(parts) == 2 else ""
        return valid, remaining
    return None


def _snippet_ref(text, paths, directories, index, italic):
    """True/False for an explicit snippet reference; None for ordinary citation text."""
    closing = CITE_CLOSING + italic
    for path in paths:
        if not text.startswith(path):
            continue
        tail = text[len(path):]
        line = CITE_LINES.match(tail)
        if line and tail[line.end():].lstrip(closing).startswith(":"):
            lines = line[0]
            if path in index or not CITE_DIGEST.fullmatch(path + lines):
                return _ref_resolves(path, lines, index)
        tail = tail.lstrip(closing)
        if tail.startswith(":"):
            after = tail[1:].lstrip(closing)
            if after[:1].isspace():
                if path not in directories and path.lower().endswith(".json") and _spaced_json_selector(after.lstrip()):
                    return None  # still validate selector syntax and any subsequent citations
                return True
    return None


def _valid_citation(text, index):
    """Resolve references before the first explicit snippet; its quoted text is opaque."""
    if not _text(text):
        return False
    # Bare aliases may cite any path suffix except one that names a stratum.
    aliases = {path[i + 1:] for path in index for i, char in enumerate(path)
               if char == "/" and not _stratum_path(path[i + 1:])}
    path_set = set(index) | aliases
    paths = sorted(path_set, key=len, reverse=True)
    directories = {directory for path in index for i, char in enumerate(path) if char == "/"
                   for directory in (path[:i], path[:i + 1]) if _stratum_path(directory)}
    snippet_paths = sorted(path_set | directories, key=len, reverse=True)
    evidence = False
    # Find the snippet before splitting on semicolons; only its prefix is a citation list.
    for boundary in CITE_START.finditer(text):
        start = text[boundary.end():]
        ref = _snippet_ref(start, snippet_paths, directories, index, "")
        if ref is None:
            unwrapped, italic = _cite_unwrap(start)
            if unwrapped != start:
                ref = _snippet_ref(unwrapped, snippet_paths, directories, index, italic)
        if ref is not None:
            if not ref:
                return False
            text, evidence = text[:boundary.end()], True
            break
    evidence = evidence or bool(CITATION.search(text))
    for clause in text.split(";"):
        start = remaining = clause.strip()
        while remaining:
            # Match full paths and aliases before splitting on whitespace in prose.
            unwrapped, italic = _cite_unwrap(remaining)
            exact = _indexed_ref(remaining, paths, index)
            if exact is None and unwrapped != remaining:
                exact = _indexed_ref(unwrapped, paths, index, trailing=CITE_TRAILING + italic)
            if exact is not None:
                valid, remaining = exact
                if not valid:
                    return False
                evidence = True
                continue
            at_start = remaining == start
            word, *rest = remaining.split(maxsplit=1)
            remaining = rest[0] if rest else ""
            raw = word.lstrip(CITE_PATH_LEADING)
            token, separator = _cite_token(raw, CITE_TRAILING + italic)
            if not separator and CITE_NAMED_COUNT.fullmatch(token) and not CITE_DIGEST.fullmatch(token):
                if token.partition(":")[0] in paths:  # never reinterpret a real filename as a count
                    return False
                evidence = True
                continue
            match = CITE_REF.fullmatch(token)
            path, lines = (match["path"], match["lines"]) if match else (token, "")
            bare_line = match and not (path.startswith("$.") or CITE_DIGEST.fullmatch(token))
            if _stratum_path(raw) or bare_line:
                if not _ref_resolves(path, lines, index):
                    return False
                evidence = True
                if separator and at_start and not lines:
                    break  # directory: <description>
            elif CITE_JSON_REF.search(token + (":" if separator else "")):
                return False  # a selector cannot name a missing JSON file
    return evidence


def load_manifest(path, phase_id, spec, plan=None, verify_large=False):
    """The canonical phase manifest, or AuditError. Touches nothing."""
    _slug(phase_id, "--phase-id")
    source = os.path.abspath(os.path.expanduser(str(path)))
    try:
        oversized = os.stat(source).st_size > MAX_MANIFEST_BYTES
    except OSError:
        oversized = False  # unreadable: refused below
    if oversized:
        raise AuditError("--manifest %s exceeds %d bytes" % (path, MAX_MANIFEST_BYTES))
    data = _read_json(source)
    if not isinstance(data, dict) or set(data) - MANIFEST_KEYS or data.get("schema_version") != 1 \
            or data["schema_version"] is True or data.get("phase_id") not in (None, phase_id):
        raise AuditError("--manifest %s needs schema_version 1, this phase_id and only the keys %s"
                         % (path, ", ".join(sorted(MANIFEST_KEYS))))

    def where(value):
        if not _text(value):
            raise AuditError("a manifest entry has no path")
        return os.path.join(os.path.dirname(source), os.path.expanduser(value))
    plans = [os.path.abspath(os.path.expanduser(plan))] if plan else []
    plans += [where(data["plan"])] if data.get("plan") is not None else []
    receipts, promoted = data.get("receipts"), data.get("promoted_artifacts", [])
    if len({os.path.realpath(p) for p in plans}) > 1 or not receipts or not isinstance(receipts, list) or \
            not isinstance(promoted, list):
        raise AuditError("manifest needs receipts and promoted_artifacts lists and one plan")
    receipts = [{"run_id": _slug(r.get("run_id"), "run_id"), "path": where(r.get("path"))}
                for r in (r if isinstance(r, dict) else {} for r in receipts)]
    promoted = [{"role": _slug(a.get("role"), "role"), "path": where(a.get("path")),
                 "source_run_id": a.get("source_run_id") if a.get("source_run_id") is None else
                 _slug(a["source_run_id"], "source_run_id")}
                for a in (a if isinstance(a, dict) else {} for a in promoted)]
    if len({r["run_id"] for r in receipts}) < len(receipts):
        raise AuditError("a receipt run_id is listed twice")
    manifest = {"schema_version": 1, "phase_id": phase_id, "source": source,
                "spec": os.path.abspath(os.path.expanduser(str(spec))), "receipts": receipts,
                "plan": (plans + [None])[0], "promoted_artifacts": promoted,
                "verify_large_digests": bool(verify_large)}
    required, seen = [manifest["spec"]] + plans[:1] + [r["path"] for r in receipts], {}
    for item in required + [a["path"] for a in promoted]:
        real = os.path.realpath(item)  # decides only "the same file listed twice"
        if os.path.islink(item) or (item in required and not os.path.isfile(item)) or real in seen:
            raise AuditError("%s is a symlink, not a regular file, or listed twice" % item)
        seen[real] = item
    return manifest


def _observe(path, limit, verify_large):
    """(stat facts, bytes or None); reads only files within the copy limit."""
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return {"exists": False, "size_bytes": None, "sha256": None, "realpath": None}, None
    obs = {"exists": stat.S_ISREG(st.st_mode), "size_bytes": st.st_size, "sha256": None,
           "realpath": os.path.realpath(path)}
    data = None
    try:
        if obs["exists"] and st.st_size <= limit:
            with open(path, "rb") as handle:
                data = handle.read(limit + 1)
            if len(data) > limit:  # grew since stat: treat as large
                data, obs["size_bytes"] = None, os.stat(path).st_size
            else:
                obs.update(sha256=_sha256(data), size_bytes=len(data))
        if obs["exists"] and data is None and verify_large:
            obs["sha256"] = hash_large(path)
    except OSError:
        return dict(obs, readable=False, sha256=None), None
    return obs, data


def _git_blob(repo, commit, rel, limit=MAX_COPY_BYTES, verify_large=False):
    """{mode, size_bytes, sha256} of commit:rel, {missing_commit: True} when this clone lacks
    the commit (missing evidence, not a mismatch), or {error}. A blob over limit is neither
    loaded nor hashed (sha256 None) unless verify_large."""
    if not (isinstance(commit, str) and audit.OBJECT_ID.match(commit)) or rel.startswith("/") \
            or any(p in ("", ".", "..") for p in rel.split("/")):
        return {"error": "invalid git_commit or repo_relpath"}
    try:
        audit._git(repo, "cat-file", "-e", commit + "^{commit}", data=b"")
    except AuditError:
        return {"missing_commit": True}
    try:
        record = audit._git(repo, "ls-tree", "-z", "-l", commit, "--", rel,
                            data=b"").split(b"\0")[0]
        head, _, name = record.partition(b"\t")
        mode, kind, oid, size = head.decode("ascii").split() if record else ("", "", "", "")
        if name.decode("utf-8", "surrogateescape") != rel or kind != "blob":
            return {"error": "not a tracked file"}
        if int(size) > limit and not verify_large:
            return {"mode": mode, "size_bytes": int(size), "sha256": None}
        return {"mode": mode, "size_bytes": int(size),
                "sha256": _sha256(audit._blobs(repo, [oid])[0])}
    except (AuditError, ValueError) as exc:
        return {"error": str(exc)[-200:]}


def _repo_files(pin, limit, tree=None, base=None, budget=MAX_REPO_BYTES):
    """Return text blobs in focus, exclusions, and {rel: (mode, oid)} for the tree in focus.
    With base, only include blobs and exclusions for paths whose mode or OID differs.
    A too_large exclusion records its size; a small symlink blob records its target, not contents."""
    keep, excluded, out, entries = [], [], [], {}
    raw = audit._git(pin["repo"], "ls-tree", "-r", "-z", "-l", "--full-tree",
                     tree or pin["tree_sha"], data=b"")
    for record in filter(None, raw.split(b"\0")):
        head, _, name = record.partition(b"\t")
        mode, kind, oid, size = head.decode("ascii").split()
        rel = name.decode("utf-8", "surrogateescape")
        if rel.startswith("/") or any(p in ("", ".", "..") or p.lower() == ".git"
                                      for p in rel.split("/")):
            raise AuditError("unsafe tracked path %r" % rel)
        if pin["focus"] and not any(rel == f or rel.startswith(f + "/") for f in pin["focus"]):
            continue
        entries[rel] = mode, oid
        if base is not None and base.get(rel) == entries[rel]:
            continue
        why = "git_submodule" if mode == "160000" else "symlink" if mode == "120000" else \
            "unsupported" if kind != "blob" else "too_large" if int(size) > limit else ""
        if not why:
            keep.append((rel, oid, int(size)))
            continue
        entry = {"path": rel, "reason": why}
        if why == "too_large":
            entry["size_bytes"] = int(size)
        elif why == "symlink" and kind == "blob" and int(size) <= min(limit, 4096):
            try:
                entry["target"] = audit._blobs(pin["repo"], [oid])[0].decode("utf-8", "surrogateescape")
            except AuditError:
                pass  # the exclusion remains even if the target blob is missing or unreadable
        excluded.append(entry)
    if sum(k[2] for k in keep) > budget:
        raise AuditError("repo/ and repo_commits/ would exceed %d bytes; narrow them with --focus"
                         % MAX_REPO_BYTES)
    for (rel, _, _), data in zip(keep, audit._blobs(pin["repo"], [k[1] for k in keep])):
        binary = b"\0" in data[:audit.BINARY_PROBE]
        (excluded.append({"path": rel, "reason": "binary_file"}) if binary else out.append((rel, data)))
    return out, excluded, entries


def _has_commit(repo, commit):
    try:
        audit._git(repo, "cat-file", "-e", commit + "^{commit}", data=b"")
        return True
    except AuditError:
        return False


def _run_commits(pin, git, limit, put):
    """Snapshot, under repo_commits/<commit[:12]>/, the tracked text files of every receipt's
    executed commit (present in this clone, other than the pinned one) whose mode or OID differs
    from repo/; return {commit: {dir, files, excluded, not_at_commit}} for provenance_index.json."""
    files, excluded, base = _repo_files(pin, limit)
    used, out = sum(len(d) for _, d in files), {}
    commits = sorted({k.partition(":")[0] for k in git} - {pin["commit"]})
    for commit in [c for c in commits if audit.OBJECT_ID.match(c) and _has_commit(pin["repo"], c)]:
        folder = "repo_commits/" + commit[:12]
        if any(v["dir"] == folder for v in out.values()):
            raise AuditError("two run commits share the prefix %s" % commit[:12])
        got, skipped, entries = _repo_files(pin, limit, commit, base, MAX_REPO_BYTES - used)
        used += sum(len(d) for _, d in got)
        for rel, data in got:
            put("repo_commits", "%s/%s" % (commit[:12], rel), data, "git:" + commit, repo_relpath=rel)
        out[commit] = {"dir": folder, "files": [rel for rel, _ in got], "excluded": skipped,
                       "not_at_commit": sorted(set(base) - set(entries))}
    return files, excluded, out


def init_phase_board(board, board_id, pin, manifest, max_copy_bytes=None):
    """Write snapshot/ (with provenance_index.json), manifest.json and snapshot_manifest.json;
    return the board.json fields of a phase-audit board."""
    limit = MAX_COPY_BYTES if max_copy_bytes is None else max_copy_bytes
    verify = manifest["verify_large_digests"]
    board, files, observed, git = Path(board), [], {}, {}
    contents, copied = {}, {}
    seen_lower, snapshot_dirs = set(), {}
    reserved_runs = {r["run_id"].lower() for r in manifest["receipts"]}
    snap, created = board / "snapshot", [board / "manifest.json", board / "snapshot_manifest.json"]
    if snap.exists():
        raise AuditError("%s already exists" % snap)

    def reserve(parent, name, original):
        candidate = parent + name
        if candidate.casefold() in seen_lower:
            stem, ext = os.path.splitext(name)
            suffixed = "%s%s-%s" % (parent, stem, _sha256(os.fsencode(original))[:6])
            candidate, i = suffixed + ext, 1
            while candidate.casefold() in seen_lower:
                candidate = "%s-%d%s" % (suffixed, i, ext)
                i += 1
        seen_lower.add(candidate.casefold())
        return candidate

    def put(stratum, rel, data, source, *, repo_relpath=None):
        logical = "%s/%s" % (stratum, rel) if stratum else rel
        *dirs, name = logical.split("/")
        original, parent = "", ""
        for part in dirs:
            original += part + "/"
            if original not in snapshot_dirs:
                snapshot_dirs[original] = reserve(parent, part, original) + "/"
            parent = snapshot_dirs[original]
        rel = reserve(parent, name, repo_relpath or logical)
        dest = audit._on_disk(snap, rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(str(dest), "xb") as out:
            out.write(data)
        os.chmod(str(dest), 0o444)
        entry = {"path": rel, "stratum": stratum, "source": source, "sha256": _sha256(data),
                 "bytes": len(data), "lines": len(audit._split_lines(data)),
                 "binary": b"\0" in data[:audit.BINARY_PROBE]}
        if repo_relpath is not None:
            entry["repo_relpath"] = repo_relpath
        files.append(entry)
        return rel

    def look(path, stratum=None, rel=None, cap=None):
        if path not in observed:
            obs, data = _observe(path, limit if cap is None else cap, verify)
            observed[path] = obs
            if data is not None and len(data) <= limit:
                contents[path] = data
        obs = observed[path]
        # Observation is keyed by source, but each role/run needs its own snapshot entry.
        dest = stratum, rel
        if rel and path in contents and copied.get(dest) != path:
            snapshot = put(stratum, rel, contents[path], path)
            copied[dest] = path
            obs.setdefault("snapshot", snapshot)  # keep the first copy as the provenance pointer
        return obs

    snap.mkdir()
    try:
        for key, prefix in (("spec", ""), ("plan", "plan/")):
            if not manifest[key]:
                continue
            name = _name(manifest[key])
            if key == "spec" and name.casefold() in ("phase-manifest.json", "plan"):
                name = "spec-" + name  # the canonical manifest and plan directory own these names
            if not look(manifest[key], "spec", prefix + name).get("snapshot"):
                raise AuditError("--%s exceeds the %d-byte copy limit" % (key, limit))
        if not _sha(look(manifest["source"], cap=MAX_MANIFEST_BYTES)["sha256"]):
            raise AuditError("--manifest %s is unreadable or exceeds %d bytes"
                             % (manifest["source"], MAX_MANIFEST_BYTES))
        put("spec", "phase-manifest.json",
            (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode(), "canonical")
        for item in manifest["receipts"]:
            folder = run_id = item["run_id"]
            if "receipts/" + folder.lower() in seen_lower:
                stem = folder = "%s-%s" % (run_id, _sha256(run_id.encode())[:6])
                i = 1
                while "receipts/" + folder.lower() in seen_lower or folder.lower() in reserved_runs:
                    folder = "%s-%d" % (stem, i)
                    i += 1
            obs = look(item["path"], "receipts", "%s/%s" % (folder, _name(item["path"])))
            if not obs.get("snapshot"):
                raise AuditError("receipt %s is unreadable or exceeds the copy limit" % item["path"])
            _receipt_files(item, folder, _read_json(snap / obs["snapshot"]), pin, look, git,
                           (limit, verify))
        for i, item in enumerate(manifest["promoted_artifacts"], 1):
            look(item["path"], "artifacts", "promoted/%02d-%s" % (i, _name(item["path"])))
        contents.clear()  # release source buffers before loading repo blobs
        repo_files, excluded, commits = _run_commits(pin, git, limit, put)
        for rel, data in repo_files:
            put("repo", rel, data, "git:" + pin["commit"], repo_relpath=rel)
        index = {"schema_version": 1, "max_copy_bytes": limit, "verify_large_digests": verify,
                 "observed": observed, "git": git, "repo_excluded": excluded,
                 "repo_commits": commits}
        prov = evaluate(manifest, {r["run_id"]: _read_json(snap / observed[r["path"]]["snapshot"])
                                   for r in manifest["receipts"]}, index, manifest["phase_id"],
                        pin["commit"])
        index.update(binary_artifacts=prov["binaries"], provenance_hard_fails=prov["hard"],
                     missing_provenance=prov["missing"], advisory_notes=prov["notes"])
        put("", "provenance_index.json", (json.dumps(index, indent=2) + "\n").encode(), "index")
        files.sort(key=lambda f: f["path"])
        for path in created:
            _write_json(path, {"schema_version": 1, "files": files})
        if audit.snapshot_problems(board):
            raise AuditError("snapshot does not match: %s" % audit.snapshot_problems(board))
        fields = {k: pin[k] for k in ("repo", "ref", "commit", "tree_sha", "head_commit", "focus")}
        fields.update(phase_id=manifest["phase_id"], max_copy_bytes=limit, verify_large_digests=verify,
                      manifest_sha256=audit.sha256_file(created[0]))
        fields["snapshot_manifest_sha256"] = fields["manifest_sha256"]
        fields["read_challenges"] = choose_challenges(snap, files, board_id, fields["manifest_sha256"])
    except BaseException:
        shutil.rmtree(str(snap), ignore_errors=True)
        for path in created:
            if path.exists():
                path.unlink()
        raise
    return {"mode": MODE, "audit": fields}


def _receipt_files(item, folder, receipt, pin, look, git, bounds):
    """Observe what a receipt names: drivers and outputs (copied when small), inputs (hashed
    when small), and git blobs of committed drivers."""
    prov = receipt.get("provenance") if isinstance(receipt, dict) else None
    if not isinstance(prov, dict):
        return
    base = os.path.dirname(item["path"])
    ep = prov.get("entrypoint")
    ep = ep if isinstance(ep, dict) else {}  # still observe any inputs and outputs
    for kind, key in (("driver", "path"), ("wrapper", "wrapper_path")):
        if _text(ep.get(key)):
            path = os.path.join(base, ep[key])
            look(path, "executed_scripts", "%s/%s/%s" % (folder, kind, _name(path)))
    commit, rel = ep.get("git_commit"), ep.get("repo_relpath")
    if ep.get("mode") == "committed" and _text(commit) and _text(rel):
        git.setdefault("%s:%s" % (commit, rel), _git_blob(pin["repo"], commit, rel, *bounds))
    for kind in ("outputs", "inputs"):
        entries = prov.get(kind) if isinstance(prov.get(kind), list) else []
        for i, entry in enumerate(entries, 1):
            if isinstance(entry, dict) and _text(entry.get("path")):
                path = os.path.join(base, entry["path"])
                look(path, *(("artifacts", "runs/%s/%02d-%s" % (folder, i, _name(path)))
                             if kind == "outputs" else ()))


def snapshot_problems(board, fields):
    """audit.snapshot_problems, plus the spec-named copy of manifest.json."""
    copy = Path(board) / "snapshot_manifest.json"
    return audit.snapshot_problems(board, fields) + ([] if copy.is_file() and audit.sha256_file(
        copy) == fields.get("snapshot_manifest_sha256") else ["snapshot_manifest.json changed"])


def choose_challenges(snap, files, board_id, manifest_sha):
    """One hidden line per populated stratum (digest only); never the predictable generated
    phase-manifest.json. A long line is asked as a bounded code-point slice (audit.py)."""
    out = []
    for stratum in STRATA:
        pool = [dict(f, in_scope=True) for f in files if f["stratum"] == stratum
                and not f["binary"] and f["source"] != "canonical"]
        try:
            out.append(dict(audit.choose_challenge(snap, pool, board_id, manifest_sha + ":" +
                                                   stratum), stratum=stratum))
        except AuditError:
            continue
    if len(out) < 2:
        raise AuditError("the read challenge needs text lines in at least two strata")
    return out


def provenance(board, fields):
    """evaluate() over board files."""
    snap = Path(board) / "snapshot"
    manifest = _read_json(snap / "spec" / "phase-manifest.json")
    index = _read_json(snap / "provenance_index.json")
    if not isinstance(manifest, dict) or not isinstance(index, dict):
        raise AuditError("phase-manifest.json or provenance_index.json is unreadable")
    rels = {r["run_id"]: (index["observed"].get(r["path"]) or {}).get("snapshot")
            for r in manifest["receipts"]}
    receipts = {k: rel and _read_json(snap / rel) for k, rel in rels.items()}
    return dict(evaluate(manifest, receipts, index, fields["phase_id"], fields["commit"]),
                manifest=manifest,
                index=index, receipts_data=receipts)


def evaluate(manifest, receipts, index, phase_id, repo_commit):
    """Deterministic provenance from data alone (no disk access); receipts maps run_id to the
    parsed receipt, or None when unreadable; repo_commit is the commit snapshot/repo holds."""
    observed, git = index.get("observed") or {}, index.get("git") or {}
    limit = index.get("max_copy_bytes", MAX_COPY_BYTES)
    out = {k: [] for k in ("hard", "missing", "notes", "scripts", "binaries", "artifacts",
                           "legacy", "receipts")}

    def flag(bucket, code, detail, path=None):
        out[bucket].append({"code": code, "detail": detail, "path": path})
    paths = {r["run_id"]: r["path"] for r in manifest["receipts"]}
    promoted, outputs, commits = {}, {}, index.get("repo_commits") or {}
    for folder, commit, excluded in [("repo", repo_commit, index.get("repo_excluded") or [])] + [
            (v["dir"], c, v["excluded"]) for c, v in sorted(commits.items())]:
        for x in excluded:
            reason = x.get("reason")
            if reason == "outside_focus":
                continue
            if reason == "too_large":
                why = "is %s bytes, over the copy limit, and is not in the snapshot " \
                      "(narrow --focus if the runs do not use it)" % x.get("size_bytes")
            elif reason == "symlink":
                why = "is a symlink; its target contents are not in the snapshot"
            else:
                why = "is not in the snapshot (%s)" % reason
            flag("missing", MISSING, "tracked %s at %s %s" % (x["path"], commit, why),
                 "%s/%s" % (folder, x["path"]))
    for run_id, path in paths.items():
        rec = receipts.get(run_id)
        out["receipts"].append({"run_id": run_id, "path": path,
                                "sha256": (observed.get(path) or {}).get("sha256")})
        prov = rec.get("provenance") if isinstance(rec, dict) else None
        prov = prov if isinstance(prov, dict) else {}
        version, argv = prov.get("provenance_schema_version"), prov.get("argv")
        why = "no readable provenance block" if not prov else \
            "provenance_schema_version %r is not 1" % (version,) if version != 1 or version is True \
            else "result_tier is not promoted" if prov.get("result_tier") != "promoted" else \
            "state %r is not SCIENTIFIC_PASS" % rec.get("state") \
            if rec.get("state") != "SCIENTIFIC_PASS" else "argv is not a list of strings" \
            if not (isinstance(argv, list) and all(isinstance(a, str) for a in argv)) else ""
        if why:
            flag("missing", MISSING, "%s: %s" % (run_id, why), path)
            continue
        promoted[run_id], outputs[run_id], base = prov, [], os.path.dirname(path)
        if prov.get("phase_id") != phase_id:
            flag("hard", "PHASE_ID_MISMATCH", "%s: receipt phase_id %r" % (run_id, prov.get(
                "phase_id")), path)
        _entrypoint(run_id, prov.get("entrypoint"), base, (observed, git, repo_commit, commits),
                    flag, out)
        _counts(run_id, prov, flag, path)
        for kind in ("inputs", "outputs"):
            entries = prov.get(kind)
            if not isinstance(entries, list):
                flag("missing", MISSING, "%s: %s is not a list" % (run_id, kind), path)
            for entry in entries if isinstance(entries, list) else []:
                row = _io_entry(run_id, kind, entry, base, observed, limit, flag, out)
                outputs[run_id] += [row] if row and kind == "outputs" else []
    for run_id, prov in promoted.items():
        for entry in prov["inputs"] if isinstance(prov.get("inputs"), list) else []:
            src = entry.get("source_run_id") if isinstance(entry, dict) else None
            if src is None:
                continue
            if not isinstance(src, str):
                flag("missing", MISSING, "%s input %s has a non-string source_run_id"
                     % (run_id, entry.get("role")), paths[run_id])
                continue
            if not _sha(entry.get("sha256")):
                continue
            if src not in paths:
                flag("missing", MISSING, "%s input %s cites unlisted run %r"
                     % (run_id, entry.get("role"), src), paths[run_id])
            elif src in promoted:
                shas = [o["sha256"] for o in outputs[src]]
                if all(map(_sha, shas)) and entry["sha256"] not in shas:
                    flag("hard", "BROKEN_RUN_LINEAGE", "%s input %s sha256 %s matches no output of %s"
                         % (run_id, entry.get("role"), entry["sha256"], src), paths[run_id])
    for art in manifest.get("promoted_artifacts") or []:
        _artifact(art, paths, promoted, outputs, observed, limit, flag, out)
    return out


def _entrypoint(run_id, ep, base, facts, flag, out):
    observed, git, repo_commit, commits = facts
    if not isinstance(ep, dict) or ep.get("mode") not in SCRIPT_MODES[:2] or not _text(ep.get("path")):
        return flag("missing", MISSING, "%s: entrypoint lacks a known mode and path" % run_id)
    mode, want = ep["mode"], ep.get("script_sha256")
    if mode == "legacy_pinned":
        out["legacy"].append(run_id)
        if not _sha(want) or not _text(ep.get("legacy_pin_reason")):
            flag("hard", "INVALID_LEGACY_PIN", "%s: legacy_pinned needs a script_sha256 and a "
                 "legacy_pin_reason" % run_id)
    elif not _sha(want):
        flag("missing", MISSING, "%s: committed entrypoint has no script_sha256" % run_id)
    for kind, pkey, skey in (("driver", "path", "script_sha256"),
                             ("wrapper", "wrapper_path", "wrapper_sha256")):
        if kind == "wrapper" and ep.get(pkey) is None:
            continue
        path = os.path.join(base, ep[pkey]) if _text(ep.get(pkey)) else None
        obs, digest = observed.get(path) or {}, ep.get(skey)
        if not obs.get("snapshot") or not obs.get("sha256"):
            flag("missing", MISSING, "%s: executed %s is not in the snapshot or has no verified "
                 "sha256 (unreadable here or over the copy limit)" % (run_id, kind), path)
        elif kind == "wrapper" and not _sha(digest):
            flag("missing", MISSING, "%s: executed wrapper has no receipt sha256" % run_id, path)
        if _sha(digest) and obs.get("sha256") and obs["sha256"] != digest:
            flag("hard", "EXECUTED_SCRIPT_SHA_MISMATCH", "%s: executed %s on disk has sha256 %s, "
                 "receipt says %s" % (run_id, kind, obs["sha256"], digest), path)
        if kind == "driver" and _text(ep.get("realpath")) and obs.get("realpath") not in (
                None, ep["realpath"]):
            out["notes"].append("%s: driver resolves to %s here, %s in the receipt"
                                % (run_id, obs["realpath"], ep["realpath"]))
        driver = kind == "driver"
        out["scripts"].append({
            "run_id": run_id, "mode": mode if driver else "wrapper", "path": path,
            "repo_relpath": ep.get("repo_relpath") if driver else None,
            "git_commit": ep.get("git_commit") if driver else None,
            "sha256": obs.get("sha256") or (digest if _sha(digest) else None),
            "digest_source": "reverified" if obs.get("sha256") else "receipt_attested"})
    commit, rel = ep.get("git_commit"), ep.get("repo_relpath")
    blob, unpinned = git.get("%s:%s" % (commit, rel)) or {"error": "never looked up"}, not (
        _text(commit) and _text(rel))
    if mode == "committed" and unpinned:
        flag("missing", MISSING, "%s: committed entrypoint lacks git_commit or repo_relpath" % run_id)
    absent = mode == "committed" and not unpinned and blob.get("missing_commit") is True
    if absent:
        flag("missing", MISSING, "%s: git_commit %s is not in this clone; fetch it to check %s "
             "against the executed driver" % (run_id, commit, rel), rel)
    if mode == "committed" and not unpinned and not absent and commit != repo_commit and \
            commit not in commits:
        flag("missing", MISSING, "%s: the snapshot holds no library tree for the run's executed "
             "commit %s (snapshot/repo is pinned at %s and repo_commits/ lacks it)"
             % (run_id, commit, repo_commit))
    why = "" if mode != "committed" or unpinned or absent else \
        "is not a file at %s (%s)" % (commit, blob["error"]) if blob.get("error") else \
        "is a git symlink at %s" % commit if blob["mode"] == "120000" else "" \
        if not _sha(blob["sha256"]) else "git blob sha256 %s is not the executed %s" % (
            blob["sha256"], want) if _sha(want) and blob["sha256"] != want else ""
    if mode == "committed" and not unpinned and not absent and not why and \
            not blob.get("error") and not _sha(blob["sha256"]):
        flag("missing", MISSING, "%s: git blob %s:%s is over the copy limit and was not hashed "
             "(--verify-large-digests)" % (run_id, commit, rel), rel)
    if why:
        flag("hard", "SCRIPT_GIT_BLOB_MISMATCH", "%s: %s %s" % (run_id, rel, why), rel)
    if mode == "committed":
        clean = ep.get("repo_clean_tracked")
        if clean is False:
            flag("hard", "DIRTY_REPO_PROVENANCE", "%s: run recorded a dirty tracked tree" % run_id)
        elif clean is not True:
            flag("missing", MISSING, "%s: committed receipt lacks a boolean repo_clean_tracked "
                 "attestation" % run_id)


def _counts(run_id, prov, flag, path):
    counts, bounds = prov.get("observed_counts"), prov.get("expected_bounds")
    if not isinstance(counts, dict) or not counts or not all(map(_num, counts.values())):
        return flag("hard", "COUNT_BOUND_VIOLATION", "%s: observed_counts is missing, empty or "
                    "non-numeric" % run_id, path)
    for key, b in [] if bounds is None else sorted(bounds.items()) \
            if isinstance(bounds, dict) else [("?", None)]:
        v = counts.get(key)
        why = "is malformed" if not isinstance(b, dict) or not b or \
            set(b) - {"min", "max", "equals"} or not all(map(_num, b.values())) else \
            "has no observed count" if not _num(v) else \
            "= %s violates %s" % (v, json.dumps(b, sort_keys=True)) \
            if v < b.get("min", v) or v > b.get("max", v) or v != b.get("equals", v) else ""
        if why:
            flag("hard", "COUNT_BOUND_VIOLATION", "%s: expected_bounds.%s %s" % (run_id, key, why),
                 path)


def _io_entry(run_id, kind, entry, base, observed, limit, flag, out):
    """One receipt input/output against what this host observed."""
    if not isinstance(entry, dict) or not _text(entry.get("role")) or not _text(entry.get("path")):
        return flag("missing", MISSING, "%s: a %s entry has no role or path" % (run_id, kind))
    path = os.path.join(base, entry["path"])
    obs, size, digest = observed.get(path) or {}, entry.get("size_bytes"), entry.get("sha256")
    seen = obs.get("size_bytes") if obs.get("exists") else size if _size(size) else None
    what, large = "%s: %s %s" % (run_id, kind[:-1], entry["role"]), seen is None or seen > limit
    source = "declared_only" if not (_size(size) and _sha(digest)) else \
        "reverified" if obs.get("sha256") else "receipt_attested"
    if source == "declared_only":
        flag("missing", DECLARED_ONLY if large else MISSING,
             "%s has no receipt size_bytes and sha256" % what, path)
    elif not obs.get("exists"):  # its receipt size and digest cannot be checked here
        flag("missing", ABSENT, "%s is not a regular file on this host" % what, path)
    elif obs.get("readable") is False:
        flag("missing", MISSING, "%s could not be read on this host" % what, path)
    # whatever the receipt does declare is checked, even when the rest is missing
    if obs.get("exists") and (_size(size) and obs["size_bytes"] != size or _sha(digest) and
                              obs["sha256"] and obs["sha256"] != digest):
        flag("hard", "BINARY_INTEGRITY_MISMATCH", "%s on disk is %s bytes sha256 %s; receipt says "
             "%s bytes %s" % (what, obs["size_bytes"], obs["sha256"] or "(not hashed)", size,
                              digest if _sha(digest) else "(no sha256)"), path)
    row = {"role": entry["role"], "path": path, "size_bytes": seen,
           "sha256": obs.get("sha256") or (digest if _sha(digest) else None),
           "source_run_id": run_id if kind == "outputs" else entry.get("source_run_id"),
           "digest_source": source}
    out["binaries"] += [row] if large else []
    return dict(row, sha256=digest if _sha(digest) else None, size_bytes=size)


def _artifact(art, paths, promoted, outputs, observed, limit, flag, out):
    path, src, obs = art["path"], art.get("source_run_id"), observed.get(art["path"]) or {}
    row = {"role": art["role"], "path": path, "sha256": None, "source_run_id": src}
    out["artifacts"].append(row)
    if src is not None and src not in paths:
        flag("missing", MISSING, "promoted %s cites unlisted run %r" % (art["role"], src), path)
    if not obs.get("exists"):
        return flag("missing", MISSING, "promoted %s is missing on this host" % art["role"], path)
    if obs.get("readable") is False:
        return flag("missing", MISSING, "promoted %s could not be read on this host" % art["role"], path)
    candidates = [(r, o) for r in ([src] if src else sorted(promoted))
                  for o in outputs.get(r, []) if _sha(o["sha256"])]
    if obs.get("sha256"):
        row["sha256"], source = obs["sha256"], "reverified"
        match = [r for r, o in candidates if o["sha256"] == obs["sha256"]]
        row["source_run_id"] = src or (match or [None])[0]
        if not match:
            flag("hard", "UNBACKED_PROMOTED_ARTIFACT", "promoted %s (sha256 %s) matches no "
                 "promoted receipt output" % (art["role"], obs["sha256"]), path)
    else:  # over the limit and not hashed: only a same-path receipt output can attest it
        same = [(r, o) for r, o in candidates
                if (observed.get(o["path"]) or {}).get("realpath") == obs["realpath"]]
        same = sorted(same, key=lambda x: x[1]["size_bytes"] != obs["size_bytes"])
        source = "receipt_attested" if same else "declared_only"
        rec_size = same[0][1]["size_bytes"] if same else None
        if same:
            row.update(source_run_id=same[0][0], sha256=same[0][1]["sha256"])
        # an undeclared size contradicts nothing (_io_entry already reports it missing)
        if isinstance(rec_size, int) and not isinstance(rec_size, bool) and \
                rec_size != obs["size_bytes"]:
            flag("hard", "BINARY_INTEGRITY_MISMATCH", "promoted %s on disk is %s bytes; its "
                 "receipt says %s" % (art["role"], obs["size_bytes"], rec_size), path)
        elif not same:
            flag("missing", DECLARED_ONLY, "promoted %s is over the copy limit and no promoted "
                 "receipt output attests its sha256" % art["role"], path)
    if obs["size_bytes"] > limit:
        out["binaries"].append(dict(row, size_bytes=obs["size_bytes"], digest_source=source))


def packet_values(board, meta):
    fields = meta["audit"]
    return {"snapshot": str(Path(board) / "snapshot"),
            "manifest": str(Path(board) / "snapshot" / "provenance_index.json"),
            "phase_id": fields["phase_id"], "commit": fields["commit"],
            "challenges": "\n".join("- `%s`: file `%s`, line %d: %s" % (
                c["stratum"], c["path"], c["line"], audit.challenge_request(c))
                for c in fields["read_challenges"])}


def seat_attachments(board):
    return [str(Path(board) / "snapshot")]


def checklist_problems(checklist, findings, index):
    """({item: stance}, errors); an unsupported item is 'missing', never 'pass'. index is the
    board's snapshot manifest ({path: entry}) that every cited path must exist in."""
    stances, errors = {}, []
    checklist = checklist if isinstance(checklist, dict) else {}
    named = set()
    for finding in findings:
        item = finding.get("checklist_item") if isinstance(finding, dict) else None
        if isinstance(item, str):
            named.add(item)
    for item in CHECKLIST:
        entry = checklist.get(item) if isinstance(checklist.get(item), dict) else {}
        status, cites = entry.get("status"), entry.get("citations")
        why = "is missing or has no valid status" if status not in CHECK_STATUSES else \
            "is %s without evidence citations that resolve in the snapshot" % status \
            if status != "unverifiable" and not (isinstance(cites, list) and cites and all(
                _valid_citation(c, index) for c in cites)) else \
            "is fail but no finding names it in checklist_item" \
            if status == "fail" and item not in named else ""
        stances[item] = "missing" if why else status
        errors += ["checklist %s %s" % (item, why)] if why else []
    return stances, errors


def _round0(board, meta, seat, folder):
    return seat_round0(board, seat, audit._index(board), meta["audit"]["read_challenges"],
                       folder)


def round_gaps(board, meta, k, seat, folder=None):
    return audit.round_gaps(board, meta, k, seat, folder, _round0)


def evidence_gaps(board, meta, upto, ratify=False):
    """As audit.evidence_gaps; ratification also needs no unverifiable item."""
    return audit.evidence_gaps(board, meta, upto, ratify, _round0) + [
        "%s: checklist %s is unverifiable" % (r["seat"], item)
        for r in (round0_report(board, meta) if ratify else [])
        for item, stance in r["checklist"].items() if stance == "unverifiable"]


def seat_round0(board, seat, index, challenges, folder=None):
    folder = Path(folder) if folder else Path(board) / "r0"
    status, data = audit._post_status(folder, seat, "findings")
    meta = _read_json(folder / (seat + ".meta.json"))
    row = {"seat": seat, "status": status, "meta": meta if isinstance(meta, dict) else {},
           "read_challenge_passed": False, "checklist_complete": False, "covered": set(),
           "checklist": dict.fromkeys(CHECKLIST, "missing"), "invalid_scope_paths": [],
           "findings": [], "errors": []}
    if status != "answered":
        row["errors"].append("round 0 post is %s" % status)
        return row
    answers, scope = data.get("read_challenge_lines"), data.get("inspected_scope")
    row["read_challenge_passed"] = bool(challenges) and isinstance(answers, dict) and all(
        audit.challenge_passed(c, answers.get(c["stratum"])) for c in challenges)
    row["errors"] += [] if row["read_challenge_passed"] else ["failed the read challenge"]
    for item in scope if isinstance(scope, list) else []:
        name = item.rstrip("/") if isinstance(item, str) else ""
        matched = set() if not name else {item} if item in index else set(index) \
            if name == "." else {p for p in index if p.startswith(name + "/")}
        row["covered"] |= matched
        row["invalid_scope_paths"] += [] if matched else [str(item)]
    uncovered = sorted(p for p, f in index.items() if f["stratum"] not in LIBRARY_STRATA and
                       p not in row["covered"])
    row["errors"] += ["inspected_scope has paths not in the snapshot: %s" % ", ".join(
        row["invalid_scope_paths"])] if row["invalid_scope_paths"] else []
    row["errors"] += ["inspected_scope omits %d evidence file(s): %s" % (
        len(uncovered), ", ".join(uncovered[:5]))] if uncovered else []
    row["checklist"], errors = checklist_problems(data.get("checklist"), data["findings"], index)
    row["checklist_complete"] = not errors
    row["findings"], found = audit._findings(data["findings"], seat + ":", index, 0)
    row["errors"] += errors + found
    return row


def round0_report(board, meta):
    index = audit._index(board)
    return [seat_round0(board, s, index, meta["audit"]["read_challenges"])
            for s in meta.get("seats") or []]


def print_round0_digest(board, meta):
    rows, prov = round0_report(board, meta), provenance(board, meta["audit"])
    print("# Round 0 phase-audit digest (moderator only: real names)\n")
    for line in ["DETERMINISTIC %(code)s: %(detail)s" % x for x in prov["hard"] + prov["missing"]] + [
            "%s: %s %s" % (r["seat"], r["status"], json.dumps(r["checklist"])) for r in rows] + [
            "  INVALID %s: %s" % (r["seat"], e) for r in rows for e in r["errors"]] + [
            "  %s %s" % (i["origin"], json.dumps(i["finding"])) for r in rows for i in r["findings"]]:
        print(line)
    clean = len(rows) >= MIN_SEATS and not any(r["errors"] or r["findings"] for r in rows)
    print("\nFAST_PATH_ELIGIBLE: skip to statement.md + ratify." if clean else
          "\nFAST_PATH_NOT_ELIGIBLE: write %s (see SKILL.md)" % (Path(board) / "r1-cruxes.json"))


def _boundary_problems(board, fields, rounds, ratification):
    problems = snapshot_problems(board, fields)
    state = _read_json(board / "boundary-state.json")
    state = state if isinstance(state, dict) else {}
    if _read_json(board / "boundary-violations.json") or state.get("snapshot_verified") is False:
        problems.append("boundary violation recorded")
    passed = {c.get("phase"): i for i, c in enumerate(state.get("checks") or [])
              if isinstance(c, dict) and c.get("ok") is True}
    phases = ["round %d" % k for k in [0] + rounds] + (
        [] if ratification["pass"] is None else ["ratification pass %d" % ratification["pass"]])
    problems += ["no passing boundary check after %s" % p for p in phases
                 if p + " post" not in passed]
    rat = passed.get("ratification pass %s post" % ratification["pass"], float("inf"))
    return problems, [k for k in [0] + rounds if passed.get("round %d post" % k, -1) > rat]


def _dispositions(board, seats, findings, rounds, reasons):
    latest, buckets, accounted = {}, {"confirmed": [], "disputed": [], "dismissed": []}, set()
    for m in audit._crux_files(board):
        data = _read_json(board / ("r%d-cruxes.json" % m))
        cruxes = data.get("cruxes") if isinstance(data, dict) else None
        latest.update((c["id"], (m, c)) for c in (cruxes if isinstance(cruxes, list) and
                      m in rounds else []) if isinstance(c, dict) and _text(c.get("id")))
    for cid, (k, crux) in latest.items():
        cited = crux.get("origin_finding_ids")
        cited = [str(o) for o in cited] if isinstance(cited, list) else []
        origins = [o for o in cited if o in findings and findings[o]["round"] < k]
        reasons += ["crux %s cites no finding" % cid] if not cited else []
        if len(origins) < len(cited):
            reasons.append("crux %s cites unknown findings: %s" % (
                cid, ", ".join(o for o in cited if o not in origins)))
        accounted.update(origins)
        if origins:
            votes, backed = audit._crux_votes(board, k, seats, cid)
            bucket, why = audit.disposition(votes, backed, len(seats))
            buckets[bucket].append(audit._bug(cid, origins, crux, findings, votes, why))
    reasons += ["finding %s is in no voted crux" % o for o in sorted(set(findings) - accounted)]
    return buckets


def compute_verdict(board):
    """phase-audit-verdict.json content, from board files alone."""
    board = Path(board).expanduser().resolve()
    meta = _read_json(board / "board.json")
    if not is_phase_audit(meta):
        raise AuditError("%s is not a phase-audit board" % board)
    fields, seats = meta["audit"], list(meta.get("seats") or [])
    roster = (_read_json(board / "roster.json") or {}).get("seats") or {}
    prov, rounds, rat = provenance(board, fields), audit._voted_rounds(board), \
        audit._ratification(board, seats)
    reasons = ["board has %d seats; a phase audit needs %d" % (len(seats), MIN_SEATS)] \
        if len(seats) < MIN_SEATS else []
    problems, late = _boundary_problems(board, fields, rounds, rat)
    rat["ratified"] &= not late
    reasons += ["snapshot not verified: %s" % "; ".join(problems[:5])] if problems else []
    rows = round0_report(board, meta)
    reasons += ["%s: %s" % (row["seat"], e) for row in rows for e in row["errors"]]
    findings, errors = all_findings(board, meta, rows, rounds)
    reasons += errors + audit.unexamined(board, meta) + (["round 0 reported %d findings but no cross-examination ran"
                          % len(findings)] if findings and not rounds else [])
    reasons += ["%s: round %d post is %s" % (s, rounds[-1], st) for s, st in (
        (s, audit._post_status(board / ("r%d" % rounds[-1]), s, "positions")[0])
        for s in (seats if rounds else [])) if st != "answered"]
    buckets = _dispositions(board, seats, findings, rounds, reasons)
    checklist = {item: {key: sorted(r["seat"] for r in rows if r["checklist"][item] == key)
                        for key in STANCE_KEYS} for item in CHECKLIST}
    reasons += ["checklist %s is unverifiable for %s" % (item, ", ".join(s["unverifiable"]))
                for item, s in checklist.items() if s["unverifiable"]]
    reasons += ["missing provenance %(code)s: %(detail)s" % x for x in prov["missing"]]
    tag = audit.RATIFY_TAG
    reasons += [tag + "no ratification pass"] if rat["pass"] is None else []
    reasons += ["%spass %d: %s is %s" % (tag, rat["pass"], seat, vote)
                for seat, vote in rat["votes"].items() if vote not in audit.GOOD_VOTES]
    reasons += ["%spass %s predates round %d" % (tag, rat["pass"], k) for k in late]
    hold = ["provenance hard fail %(code)s: %(detail)s" % x for x in prov["hard"]] + [
        "confirmed bug %s at %s" % (b["crux_id"], b["location"]) for b in buckets["confirmed"]]
    dispute = ["disputed bug %s at %s" % (b["crux_id"], b["location"]) for b in buckets["disputed"]]
    answered = sum(r["status"] == "answered" for r in rows)
    manifest, observed = prov["manifest"], prov["index"]["observed"]
    specs = [("spec", manifest["spec"]), ("plan", manifest["plan"]),
             ("phase_manifest", manifest["source"])]
    return {
        "schema_version": 1, "mode": MODE, "phase_id": fields["phase_id"],
        "status": "incomplete" if reasons else "hold_rework" if hold else
        "unresolved_dispute" if dispute else "pass", "status_reasons": reasons or hold or dispute
        or ["%d seats ratified; no hard fail, confirmed or disputed bug" % len(seats)],
        "board_id": meta.get("id"), "generated_at": audit._now(), "repo_commit": fields["commit"],
        "spec_sha256": observed[manifest["spec"]]["sha256"],
        "plan_sha256": (observed.get(manifest["plan"]) or {}).get("sha256"),
        "snapshot_manifest_sha256": fields["snapshot_manifest_sha256"],
        "snapshot_verified": not problems,
        "pinned_specs": [{"role": role, "path": p, "sha256": observed[p]["sha256"]}
                         for role, p in specs if p],
        "pinned_scripts": prov["scripts"], "pinned_receipts": prov["receipts"],
        "pinned_artifacts": prov["artifacts"], "pinned_binary_artifacts": prov["binaries"],
        "legacy_pinned_runs": prov["legacy"], "provenance_hard_fails": prov["hard"],
        "missing_provenance": prov["missing"], "advisory_notes": prov["notes"],
        "checklist_summary": checklist,
        "seats": [{"seat": r["seat"], "model": (roster.get(r["seat"]) or {}).get("model") or
                   r["meta"].get("model") or "unknown", "harness": r["meta"].get("harness") or "none",
                   "status": r["status"], "read_challenge_passed": r["read_challenge_passed"],
                   "inspected_files_count": len(r["covered"]),
                   "invalid_scope_paths": r["invalid_scope_paths"],
                   "checklist_complete": r["checklist_complete"]} for r in rows],
        "confirmed_bugs": buckets["confirmed"], "disputed_bugs": buckets["disputed"],
        "dismissed_bugs": buckets["dismissed"],
        "ratification": {"pass_number": rat["pass"], "unanimous": rat["ratified"],
                         "votes": rat["votes"]},
        "quorum": {"required_seats": MIN_SEATS, "answered_seats": answered,
                   "met": answered >= MIN_SEATS}}


ROWS = {"pinned_specs": ("role", "path", "sha256"), "pinned_receipts": ("run_id", "path", "sha256"),
        "pinned_scripts": ("run_id", "mode", "path", "repo_relpath", "git_commit", "sha256",
                           "digest_source"),
        "pinned_artifacts": ("role", "path", "sha256", "source_run_id"),
        "pinned_binary_artifacts": ("role", "path", "size_bytes", "sha256", "source_run_id",
                                    "digest_source"),
        "provenance_hard_fails": ("code", "detail", "path"),
        "missing_provenance": ("code", "detail", "path")}
SEAT_TYPES = (("read_challenge_passed", bool), ("model", str), ("harness", str),
              ("inspected_files_count", int), ("invalid_scope_paths", list),
              ("checklist_complete", bool))


def _row_ok(key, r):
    """One row of a verdict list: required keys, a sha256 (null only where evidence may be
    missing; for binaries only when declared_only), known codes, modes and sources."""
    if not isinstance(r, dict) or not set(ROWS[key]) <= set(r):
        return False
    sha, source = r.get("sha256"), r.get("digest_source", "declared_only")
    codes = HOLD_CODES if key == "provenance_hard_fails" else MISSING_CODES
    return (_sha(sha) or sha is None and key != "pinned_specs" and (
        key != "pinned_binary_artifacts" or source == "declared_only")) and \
        source in DIGEST_SOURCES and r.get("mode", "wrapper") in SCRIPT_MODES and \
        (r.get("size_bytes") is None or _size(r["size_bytes"])) and ("code" not in r or (
            r["code"] in codes and _text(r["detail"]) and isinstance(r["path"], (str, type(None)))))


def validate_verdict(verdict):
    """Errors in a phase-audit verdict (empty: valid). Data only, no board."""
    v = verdict if isinstance(verdict, dict) else {}
    ok = {k: isinstance(v.get(k), list) and all(_row_ok(k, r) for r in v[k]) for k in ROWS}
    rows = {k: v[k] if ok[k] else [] for k in ROWS}
    seats = v.get("seats") if isinstance(v.get("seats"), list) else []
    good = [r for r in seats if isinstance(r, dict) and _text(r.get("seat")) and r.get("status")
            in audit.SEAT_STATUSES and all(isinstance(r.get(k), t) for k, t in SEAT_TYPES)]
    names = [r["seat"] for r in good]
    bugs = {k: v.get(k) for k in ("confirmed_bugs", "disputed_bugs", "dismissed_bugs")}
    rat = v.get("ratification") if isinstance(v.get("ratification"), dict) else {}
    votes = rat.get("votes")
    rat_ok = isinstance(rat.get("unanimous"), bool) and isinstance(votes, dict) and (
        rat.get("pass_number") is None or _size(rat.get("pass_number")))
    unanimous = rat_ok and rat["unanimous"]
    q = v.get("quorum") if isinstance(v.get("quorum"), dict) else {}
    q_ok = _size(q.get("required_seats")) and _size(q.get("answered_seats")) and \
        q["required_seats"] >= MIN_SEATS and q.get("met") is (q["answered_seats"] >= q["required_seats"])
    stances = v.get("checklist_summary")
    sum_ok = isinstance(stances, dict) and set(stances) == set(CHECKLIST) and all(
        isinstance(s, dict) and set(s) == set(STANCE_KEYS) and all(
            isinstance(x, list) and all(map(_text, x)) for x in s.values()) for s in stances.values())
    status, reasons = v.get("status"), v.get("status_reasons")
    declared = [b["path"] for b in rows["pinned_binary_artifacts"]
                if b["digest_source"] == "declared_only"]
    gaps = bool(v.get("missing_provenance")) or bool(declared) or not unanimous or \
        v.get("snapshot_verified") is not True or not q.get("met") or len(names) < MIN_SEATS or any(
            r["status"] != "answered" or not r["read_challenge_passed"] or not r["checklist_complete"]
            or r["invalid_scope_paths"] for r in good) or (sum_ok and any(
                s["unverifiable"] or s["missing"] for s in stances.values()))
    holds = bool(v.get("provenance_hard_fails")) or bool(bugs["confirmed_bugs"])
    checks = [(ok[k], "%s rows are malformed" % k) for k in ROWS] + [
        (isinstance(verdict, dict), "verdict is not an object"),
        (v.get("schema_version") == 1 and v.get("schema_version") is not True,
         "schema_version must be 1"),
        (v.get("mode") == MODE, "mode must be phase-audit"),
        (isinstance(v.get("phase_id"), str) and SLUG.match(v["phase_id"]), "phase_id is not a slug"),
        (status in STATUSES, "status must be one of %s" % ", ".join(STATUSES)),
        (isinstance(reasons, list) and reasons and all(map(_text, reasons)),
         "status_reasons must be a non-empty list of strings"),
        (_text(v.get("board_id")), "board_id is missing"),
        (isinstance(v.get("generated_at"), str) and STAMP.match(v["generated_at"]),
         "generated_at must be a UTC timestamp"),
        (isinstance(v.get("repo_commit"), str) and audit.OBJECT_ID.match(v["repo_commit"]),
         "repo_commit must be a full hex object id"),
        (_sha(v.get("spec_sha256")) and (v.get("plan_sha256") is None or _sha(v["plan_sha256"])) and
         _sha(v.get("snapshot_manifest_sha256")), "spec, plan or snapshot manifest sha256 invalid"),
        (isinstance(v.get("snapshot_verified"), bool), "snapshot_verified must be a boolean"),
        (rows["pinned_specs"] and rows["pinned_receipts"], "pinned specs and receipts are empty"),
        (isinstance(v.get("legacy_pinned_runs"), list) and sorted(v["legacy_pinned_runs"]) == sorted(
            s["run_id"] for s in rows["pinned_scripts"] if s["mode"] == "legacy_pinned"),
         "legacy_pinned_runs must list exactly the legacy_pinned scripts"),
        (all(any(m["code"] == DECLARED_ONLY and m["path"] == p for m in rows["missing_provenance"])
             for p in declared), "every declared_only binary needs a DECLARED_ONLY_BINARY entry"),
        (isinstance(v.get("advisory_notes"), list) and all(map(_text, v["advisory_notes"])),
         "advisory_notes must be strings"),
        (sum_ok, "checklist_summary needs each item with pass/fail/unverifiable/missing lists"),
        (len(names) == len(seats) == len(set(names)), "seat rows are malformed or repeat a seat"),
        (all(isinstance(x, list) for x in bugs.values()), "bug lists must be lists"),
        (rat_ok, "ratification needs pass_number, unanimous and votes"),
        (not unanimous or set(votes) == set(names) and all(x in audit.GOOD_VOTES for x in votes.values()),
         "unanimous needs an approving vote from every seat"),
        (q_ok, "quorum needs required_seats >= %d, answered_seats and a consistent met" % MIN_SEATS),
        (status == "incomplete" or not gaps,
         "missing evidence, seats, snapshot or ratification forces incomplete"),
        (status not in ("unresolved_dispute", "pass") or not holds,
         "%s cannot carry a hard fail or confirmed bug" % status),
        (status != "hold_rework" or holds, "hold_rework needs a hard fail or confirmed bug"),
        (status != "unresolved_dispute" or bugs["disputed_bugs"], "unresolved_dispute needs a dispute"),
        (status != "pass" or not bugs["disputed_bugs"], "pass cannot carry a disputed bug")]
    return [message for passed, message in checks if not passed] + [
        e for k, items in bugs.items() for i, bug in enumerate(items if isinstance(items, list)
                                                               else []) for e in
        audit._bug_errors("%s[%d]" % (k, i), bug)]


def verify_verdict(board, verdict):
    """validate_verdict, plus an exact recomputation (generated_at aside)."""
    errors = validate_verdict(verdict)
    fresh = compute_verdict(board) if not errors else {}
    if not errors and dict(fresh, generated_at=None) != dict(verdict, generated_at=None):
        errors.append("verdict differs from a fresh recomputation of the board")
    return errors


def write_verdict(board, out=None):
    verdict = compute_verdict(board)
    path = Path(out) if out else Path(board) / VERDICT_NAME
    _write_json(path, verdict)
    return verdict, validate_verdict(verdict), path


def summary(verdict):
    counts = ", ".join("%s %d" % (k.split("_")[0], len(verdict[k])) for k in (
        "provenance_hard_fails", "missing_provenance", "confirmed_bugs", "disputed_bugs",
        "dismissed_bugs"))
    return "phase-audit verdict: %s (%s)%s" % (verdict["status"], counts, "".join(
        "\n  " + r for r in verdict["status_reasons"]))


def dispositions_text(board):
    verdict = compute_verdict(board)
    out = ["- deterministic %(code)s: %(detail)s" % x
           for x in verdict["provenance_hard_fails"] + verdict["missing_provenance"]]
    out += ["- %s %s at `%s`: %s (%s)" % (key, b["crux_id"], b["location"], b["mechanism"],
                                          b["disposition_reason"])
            for key in ("confirmed", "disputed", "dismissed") for b in verdict[key + "_bugs"]]
    return "\n".join(out or ["- No deterministic failure and no candidate finding."])
