#!/usr/bin/env python3
"""Offline phase verdict and waiver gate (stdlib, Python 3.9+).

Mirrors brood-conclave's v1 schema without importing it. Live pins and
committed driver blobs decide freshness, not HEAD. Offline validation checks
schema consistency and live content pins, not cryptographic panel origin.
A waiver is never PASS.
"""
import datetime as _dt
import hashlib
import json
import os
import re
import stat
import subprocess

import completion_audit as CA

SCHEMA_VERSION = 1
WAIVER_SCHEMA_VERSION = 1
MODE = "phase-audit"
MIN_SEATS = 4
SMALL_LIMIT = 2 << 20
MANIFEST_LIMIT = 16 << 20
STATUSES = ("incomplete", "hold_rework", "unresolved_dispute", "pass")
CHECKLIST = ("driver_wiring", "no_hardcoded_outputs", "design_and_counts",
             "provenance_and_caches", "comparator_and_leakage",
             "result_reconciliation")
STANCE_KEYS = ("pass", "fail", "unverifiable", "missing")
DIGEST_SOURCES = ("reverified", "receipt_attested", "declared_only")
SCRIPT_MODES = ("committed", "legacy_pinned", "wrapper")
DECLARED_ONLY = "DECLARED_ONLY_BINARY"
MISSING_CODES = ("MISSING_PROMOTED_PROVENANCE", DECLARED_ONLY,
                 "MISSING_IO_FILE")
HOLD_CODES = ("EXECUTED_SCRIPT_SHA_MISMATCH", "SCRIPT_GIT_BLOB_MISMATCH",
              "DIRTY_REPO_PROVENANCE", "INVALID_LEGACY_PIN",
              "UNBACKED_PROMOTED_ARTIFACT", "BROKEN_RUN_LINEAGE",
              "BINARY_INTEGRITY_MISMATCH", "COUNT_BOUND_VIOLATION",
              "PHASE_ID_MISMATCH")
SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
DAY = re.compile(r"^\d{4}-\d\d-\d\d$")
ROWS = {
    "pinned_specs": ("role", "path", "sha256"),
    "pinned_receipts": ("run_id", "path", "sha256"),
    "pinned_scripts": ("run_id", "mode", "path", "repo_relpath", "git_commit",
                       "sha256", "digest_source"),
    "pinned_artifacts": ("role", "path", "sha256", "source_run_id"),
    "pinned_binary_artifacts": ("role", "path", "size_bytes", "sha256",
                                "source_run_id", "digest_source"),
    "provenance_hard_fails": ("code", "detail", "path"),
    "missing_provenance": ("code", "detail", "path"),
}
SMALL_ROWS = ("pinned_specs", "pinned_receipts", "pinned_artifacts",
              "pinned_scripts")
RESULT_ROWS = ("pinned_artifacts", "pinned_binary_artifacts")
PIN_ROWS = SMALL_ROWS + ("pinned_binary_artifacts",)
SEAT_TYPES = (("read_challenge_passed", bool), ("model", str),
              ("harness", str), ("inspected_files_count", int),
              ("invalid_scope_paths", list), ("checklist_complete", bool))
BUG_LISTS = ("confirmed_bugs", "disputed_bugs", "dismissed_bugs")
WAIVE_ALL = ("*", "all")
WAIVER_KEYS = {"schema_version", "phase_id", "approver", "reason", "date",
               "scoped_artifact_hashes"}
CHUNK = 1 << 20
RECEIPTED = "pass results need receipted source_run_id pins"
NO_EXCEPTIONS = {"drivers": {}, "inputs": frozenset(), "why": {}}
EXCEPTION_KEYS = {"pinned_scripts": "drivers", "pinned_binary_artifacts": "inputs"}
GIT_REDIRECTS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
                 "GIT_PREFIX", "GIT_SHALLOW_FILE", "GIT_GRAFT_FILE", "GIT_IMPLICIT_WORK_TREE",
                 "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
                 "GIT_REPLACE_REF_BASE", "GIT_CEILING_DIRECTORIES",
                 "GIT_DISCOVERY_ACROSS_FILESYSTEM")
GIT_CONFIG_ENV = ("GIT_CONFIG", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS")
WORKTREE_ATTR = re.compile(rb"HEAD [0-9a-f]{40}(?:[0-9a-f]{24})?|branch refs/.+|detached|bare"
                           rb"|(?:locked|prunable)(?: .*)?", re.S)
UNLISTED = "cannot enumerate the registered worktrees of the declared code repos"
_text, _count = CA._text, CA._count


def _sha(value):
    return isinstance(value, str) and bool(CA.SHA256_HEX.fullmatch(value))


def _path_text(value):
    if not _text(value) or "\0" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def _row_ok(key, row):
    """Validate a pin or provenance finding from the producer."""
    if not isinstance(row, dict) or not set(ROWS[key]) <= set(row):
        return False
    if key in ("provenance_hard_fails", "missing_provenance"):
        codes = HOLD_CODES if key == "provenance_hard_fails" else MISSING_CODES
        return (row["code"] in codes and _text(row["detail"])
                and (row["path"] is None or _text(row["path"])))
    for field in ("role", "run_id", "path", "source_run_id", "repo_relpath"):
        if field not in ROWS[key]:
            continue
        nullable = field in ("source_run_id", "repo_relpath") or (
            field == "path" and key == "pinned_scripts" and row["mode"] == "wrapper")
        if not (_path_text(row[field]) or nullable and row[field] is None):
            return False
    if key == "pinned_scripts":
        oid = row["git_commit"]
        if row["mode"] not in SCRIPT_MODES or not (
                oid is None or isinstance(oid, str) and CA.OBJECT_ID.fullmatch(oid)):
            return False
    if "digest_source" in ROWS[key] and row["digest_source"] not in DIGEST_SOURCES:
        return False
    if key == "pinned_binary_artifacts" and not (
            row["size_bytes"] is None or _count(row["size_bytes"])):
        return False
    return _sha(row["sha256"]) or row["sha256"] is None and (
        key not in ("pinned_specs", "pinned_binary_artifacts")
        or row.get("digest_source") == "declared_only")


def _reference_pin(key, row):
    """A null-source binary pin; only _exceptions() can authorize it for a pass."""
    return key == "pinned_binary_artifacts" and row["source_run_id"] is None


def validate_verdict(verdict, *, defer_reference_inputs=False):
    """Errors in a phase-audit-verdict.json object (empty list: valid).

    Report evaluation defers null-source binary pins to _exceptions(), which
    must then authorize each one; standalone validation still refuses them.
    """
    if not isinstance(verdict, dict):
        return ["verdict is not an object"]
    v = verdict
    if type(v.get("schema_version")) is not int or v["schema_version"] != SCHEMA_VERSION:
        return ["schema_version must be %d, found %r"
                % (SCHEMA_VERSION, v.get("schema_version"))]
    ok = {k: isinstance(v.get(k), list) and all(_row_ok(k, r) for r in v[k])
          for k in ROWS}
    rows = {k: v[k] if ok[k] else [] for k in ROWS}
    seats = v.get("seats") if isinstance(v.get("seats"), list) else None
    good = [r for r in seats or () if isinstance(r, dict) and _text(r.get("seat"))
            and r.get("status") in CA.SEAT_STATUSES
            and all(isinstance(r.get(k), t) and not (
                t is int and isinstance(r.get(k), bool)) for k, t in SEAT_TYPES)
            and _count(r["inspected_files_count"])
            and all(_text(p) for p in r["invalid_scope_paths"])]
    names = [r["seat"] for r in good]
    bugs = {k: v.get(k) for k in BUG_LISTS}
    rat = v.get("ratification") if isinstance(v.get("ratification"), dict) else {}
    votes = rat.get("votes")
    rat_ok = (isinstance(rat.get("unanimous"), bool) and isinstance(votes, dict)
              and "pass_number" in rat
              and (rat["pass_number"] is None or _count(rat["pass_number"]))
              and all(_text(s) and _text(vote) for s, vote in votes.items()))
    unanimous = rat_ok and rat["unanimous"]
    q = v.get("quorum") if isinstance(v.get("quorum"), dict) else {}
    answered = sum(1 for r in good if r["status"] == "answered")
    q_ok = (_count(q.get("required_seats")) and _count(q.get("answered_seats"))
            and q["required_seats"] >= MIN_SEATS
            and q["answered_seats"] == answered
            and q.get("met") is (q["answered_seats"] >= q["required_seats"]))
    stances = v.get("checklist_summary")
    sum_ok = isinstance(stances, dict) and set(stances) == set(CHECKLIST) and all(
        isinstance(s, dict) and set(s) == set(STANCE_KEYS) and all(
            isinstance(x, list) and all(_text(n) for n in x)
            for x in s.values()) for s in stances.values())
    status, reasons = v.get("status"), v.get("status_reasons")
    coverage_ok = sum_ok and all(
        sorted(n for group in s.values() for n in group) == sorted(names)
        for s in stances.values())
    declared = [b["path"] for b in rows["pinned_binary_artifacts"]
                if b["digest_source"] == "declared_only"]
    specs = {r["role"]: r["sha256"] for r in rows["pinned_specs"]}
    gaps = (bool(v.get("missing_provenance")) or bool(declared) or not unanimous
            or rat.get("pass_number") is None
            or v.get("snapshot_verified") is not True or not q.get("met")
            or len(names) < MIN_SEATS or any(
                r["status"] != "answered" or not r["read_challenge_passed"]
                or not r["checklist_complete"] or not r["inspected_files_count"]
                or r["invalid_scope_paths"]
                for r in good)
            or (sum_ok and any(s["unverifiable"] or s["missing"]
                               for s in stances.values())))
    holds = bool(v.get("provenance_hard_fails")) or bool(bugs["confirmed_bugs"])
    receipt_runs = {r["run_id"] for r in rows["pinned_receipts"]}
    script_runs = {r["run_id"] for r in rows["pinned_scripts"]}
    driver_runs = {r["run_id"] for r in rows["pinned_scripts"]
                   if r["mode"] in ("committed", "legacy_pinned")}
    receipted = [r["source_run_id"] in receipt_runs for key in RESULT_ROWS for r in rows[key]
                 if not (defer_reference_inputs and _reference_pin(key, r))]
    checks = [(ok[k], "%s rows are malformed" % k) for k in ROWS] + [
        (v.get("mode") == MODE, "mode must be %s" % MODE),
        (isinstance(v.get("phase_id"), str) and bool(SLUG.fullmatch(v["phase_id"])),
         "phase_id is not a slug"),
        (status in STATUSES, "status must be one of %s" % ", ".join(STATUSES)),
        (isinstance(reasons, list) and bool(reasons)
         and all(_text(r) for r in reasons),
         "status_reasons must be a non-empty list of strings"),
        (_text(v.get("board_id")), "board_id is missing"),
        (isinstance(v.get("generated_at"), str)
         and bool(STAMP.fullmatch(v["generated_at"])),
         "generated_at must be a UTC timestamp YYYY-MM-DDTHH:MM:SSZ"),
        (isinstance(v.get("repo_commit"), str)
         and bool(CA.OBJECT_ID.fullmatch(v["repo_commit"])),
         "repo_commit must be a full lowercase hex object id"),
        (_sha(v.get("spec_sha256")) and _sha(v.get("snapshot_manifest_sha256"))
         and (v.get("plan_sha256") is None or _sha(v["plan_sha256"])),
         "spec, plan or snapshot manifest sha256 is invalid"),
        ("plan_sha256" in v, "plan_sha256 must be present (null if not pinned)"),
        ("spec" in specs and specs["spec"] == v.get("spec_sha256")
         and specs.get("plan") == v.get("plan_sha256")
         and len(specs) == len(rows["pinned_specs"]),
         "spec_sha256 and plan_sha256 must equal their pinned_specs rows"),
        (isinstance(v.get("snapshot_verified"), bool),
         "snapshot_verified must be a boolean"),
        (bool(rows["pinned_specs"]) and bool(rows["pinned_receipts"]),
         "pinned specs and receipts are empty"),
        (status != "pass" or rows["pinned_scripts"] and any(receipted),
         "pass needs pinned scripts and receipted result artifacts"),
        (status != "pass" or script_runs <= receipt_runs <= driver_runs,
         "pass needs receipts and executed drivers for every run"),
        (status != "pass" or all(receipted), RECEIPTED),
        (status != "pass" or all(_sha(r["sha256"]) for key in PIN_ROWS for r in rows[key]),
         "pass needs a sha256 for every pin"),
        (status != "pass" or all(_count(r["size_bytes"]) for r in rows["pinned_binary_artifacts"]),
         "pass needs a size_bytes for every binary pin"),
        (status != "pass" or all(r["path"] is not None
             and r["digest_source"] != "declared_only" for r in rows["pinned_scripts"]),
         "pass needs a path and verified or attested digest for every script"),
        (status == "incomplete" or all(r["mode"] != "committed" or (
            isinstance(r["git_commit"], str)
            and CA.OBJECT_ID.fullmatch(r["git_commit"])
            and _text(r["repo_relpath"])) for r in rows["pinned_scripts"]),
         "a committed script needs a full hex git_commit and repo_relpath"),
        (isinstance(v.get("legacy_pinned_runs"), list)
         and all(isinstance(x, str) for x in v["legacy_pinned_runs"])
         and sorted(v["legacy_pinned_runs"]) == sorted(
             s["run_id"] for s in rows["pinned_scripts"]
             if s["mode"] == "legacy_pinned"),
         "legacy_pinned_runs must list exactly the legacy_pinned scripts"),
        (all(any(m["code"] == DECLARED_ONLY and m["path"] == p
                 for m in rows["missing_provenance"]) for p in declared),
         "every declared_only binary needs a %s entry" % DECLARED_ONLY),
        (isinstance(v.get("advisory_notes"), list)
         and all(_text(n) for n in v["advisory_notes"]),
         "advisory_notes must be strings"),
        (sum_ok, "checklist_summary needs each of the 6 items with "
                 "pass/fail/unverifiable/missing lists"),
        (seats is not None and len(names) == len(seats) == len(set(names)),
         "seat rows are malformed or repeat a seat"),
        (all(isinstance(x, list) for x in bugs.values()),
         "bug lists must be lists"),
        (rat_ok, "ratification needs pass_number, unanimous and votes"),
        (not unanimous or set(votes) == set(names) and all(
            x in CA.GOOD_VOTES for x in votes.values()),
         "unanimous needs an approving vote from every seat"),
        (q_ok, "quorum needs required_seats >= %d, answered_seats equal to "
               "the answered seats and a consistent met" % MIN_SEATS),
        (status == "incomplete" or not gaps,
         "missing evidence, seats, read challenge, checklist, snapshot or "
         "ratification forces incomplete"),
        (status not in ("unresolved_dispute", "pass") or not holds,
         "%s cannot carry a hard fail or confirmed bug" % status),
        (status != "hold_rework" or holds,
         "hold_rework needs a hard fail or confirmed bug"),
        (status != "unresolved_dispute" or bool(bugs["disputed_bugs"]),
         "unresolved_dispute needs a disputed bug"),
        (status != "pass" or not bugs["disputed_bugs"],
         "pass cannot carry a disputed bug"),
        (status != "pass" or coverage_ok and not any(
            s["fail"] or s["unverifiable"] or s["missing"]
            for s in stances.values()),
         "pass needs every checklist item free of fail, unverifiable and "
         "missing"),
    ]
    errors = [message for passed, message in checks if not passed]
    for key in BUG_LISTS:
        items = bugs[key] if isinstance(bugs[key], list) else []
        for i, bug in enumerate(items):
            errors += CA._bug_errors("%s[%d]" % (key, i), bug)
    return errors


def validate_waiver(obj):
    """Errors in an owner phase-audit waiver object (empty list: valid)."""
    if not isinstance(obj, dict):
        return ["waiver is not a JSON object"]
    errors = []
    if type(obj.get("schema_version")) is not int \
            or obj["schema_version"] != WAIVER_SCHEMA_VERSION:
        errors.append("waiver schema_version must be %d" % WAIVER_SCHEMA_VERSION)
    extra = sorted(set(obj) - WAIVER_KEYS)
    if extra:
        errors.append("waiver has unknown keys: %s" % ", ".join(extra))
    phase = obj.get("phase_id")
    if not (phase in WAIVE_ALL or isinstance(phase, str) and SLUG.fullmatch(phase)):
        errors.append('waiver phase_id must be a phase slug, "*" or "all"')
    for key in ("approver", "reason"):
        if not _text(obj.get(key)):
            errors.append("waiver %s is missing or empty" % key)
    day = obj.get("date")
    valid_day = isinstance(day, str) and bool(DAY.fullmatch(day))
    if valid_day:
        try:
            _dt.date(int(day[:4]), int(day[5:7]), int(day[8:]))
        except ValueError:
            valid_day = False
    if not valid_day:
        errors.append("waiver date must be YYYY-MM-DD")
    if "scoped_artifact_hashes" in obj:
        scoped = obj["scoped_artifact_hashes"]
        if not (isinstance(scoped, dict) and scoped and all(
                _path_text(p) and _sha(h) for p, h in scoped.items())):
            errors.append("waiver scoped_artifact_hashes must map file paths "
                          "to 64-hex sha256 values")
    return errors


def load_waiver(path):
    obj, error = CA._read_json(path)
    if error:
        return None, [error]
    errors = validate_waiver(obj)
    return (None if errors else obj), errors


def _waiver_covers(waiver, phase_id, wildcard_scopes, named_only):
    scope = waiver["phase_id"]
    return not named_only if scope in wildcard_scopes else scope == phase_id


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(CHUNK)
            if not block:
                return digest.hexdigest()
            digest.update(block)


def _resolve(path, base):
    # Join without collapsing symlink/.. in the workspace prefix.
    return os.path.join(base, os.path.expanduser(str(path)))


def _committed_repo_root(path, rel):
    if not rel:
        return None
    # Collapse only redundant separators and '.' before matching the Git path.
    # Resolve symlinks and '..' only in the root prefix, not the historical tree.
    path = re.sub(r"/(?:/|\./)*", "/", path)
    prefix, sep, tail = path.rpartition("/" + rel)
    return os.path.realpath(prefix or "/") if sep and not tail else None


def _real_parent_path(path):
    """Resolve aliases in the parent, but keep the historical file name."""
    parent, name = os.path.split(path)
    return os.path.join(os.path.realpath(parent), name)


def _norm_path(path, base):
    if not _path_text(path):
        return None
    try:
        return _real_parent_path(_resolve(path, base))
    except ValueError:  # Includes UnicodeError.
        return None


def _issue(code, path, detail):
    return {"code": code, "path": path, "detail": detail}


def _check_pin(path, pinned, *, limit=None, size=None, rehash=True):
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return _issue("MISSING", path, "pinned file is missing")
    if not stat.S_ISREG(st.st_mode):
        return _issue("NOT_REGULAR", path, "pinned path is not a regular file")
    if limit is not None and st.st_size > limit:
        return _issue("OVERSIZE", path, "%d bytes exceeds the %d-byte pin limit"
                      % (st.st_size, limit))
    if size is not None and st.st_size != size:
        return _issue("SIZE_MISMATCH", path, "live size %d != pinned %d bytes"
                      % (st.st_size, size))
    if not rehash:
        return None
    if pinned is None:
        return _issue("UNPINNED", path, "no sha256 was pinned for this file")
    try:
        live = sha256_file(path)
    except OSError as exc:
        return _issue("UNREADABLE", path, str(exc))
    return _check_digest(path, live, pinned)


def _check_digest(path, live, pinned):
    if live != pinned:
        return _issue("SHA_MISMATCH", path, "live sha256 %s != pinned %s"
                      % (live[:12], pinned[:12]))
    return None


def _driver_matches(entry, entry_path, driver, project_dir):
    return (entry.get("script_sha256") == driver["sha256"]
            and entry.get("mode") == driver["mode"]
            and entry_path == _norm_path(driver["path"], project_dir)
            and (driver["mode"] != "committed" or all(
                entry.get(k) == driver[k] for k in ("repo_relpath", "git_commit"))))


def _pinned_json(path, pinned, limit, label):
    """(object, issue) parsed from exactly the bounded bytes matching the pin."""
    problem = _check_pin(path, pinned, limit=limit, rehash=False)
    if problem:
        return None, problem
    if pinned is None:
        return None, _issue("UNPINNED", path, "no sha256 was pinned for this file")
    try:
        with open(path, "rb") as fh:
            raw = fh.read(limit + 1)
    except OSError as exc:
        return None, _issue("UNREADABLE", path, str(exc))
    if len(raw) > limit:
        return None, _issue("OVERSIZE", path, "%s exceeds the %d-byte pin limit" % (label, limit))
    problem = _check_digest(path, hashlib.sha256(raw).hexdigest(), pinned)
    if problem:
        return None, problem
    try:
        return json.loads(raw.decode("utf-8")), None
    except (ValueError, RecursionError):
        return None, _issue("NOT_JSON", path, "%s is not valid UTF-8 JSON" % label)


def _load_receipt(row, path, phase_id):
    """(provenance, issue) from a pinned schema-v1 promoted receipt for PHASE_ID."""
    receipt, problem = _pinned_json(path, row["sha256"], SMALL_LIMIT, "receipt")
    if problem and problem["code"] != "NOT_JSON":
        return None, problem
    prov = receipt.get("provenance") if isinstance(receipt, dict) else None
    if problem:
        why = problem["detail"]
    elif (not isinstance(prov, dict) or type(prov.get("provenance_schema_version")) is not int
            or prov["provenance_schema_version"] != 1 or prov.get("result_tier") != "promoted"
            or prov.get("phase_id") != phase_id):
        why = "expected schema-v1 promoted provenance for phase %s" % phase_id
    else:
        return prov, None
    return None, _issue("RECEIPT_LINEAGE_MISMATCH", path, "%s: %s" % (row["run_id"], why))


def _check_receipt(row, path, phase_id, drivers, results, project_dir):
    prov, problem = _load_receipt(row, path, phase_id)
    if problem:
        return problem

    def mismatch(detail):
        return _issue("RECEIPT_LINEAGE_MISMATCH", path, "%s: %s" % (row["run_id"], detail))

    # Receipt paths are relative to the receipt; verdict paths to the project.
    receipt_dir = os.path.dirname(path)
    if drivers:
        entry = prov.get("entrypoint")
        ep_path = entry.get("path") if isinstance(entry, dict) else None
        ep_path = _norm_path(ep_path, receipt_dir)
        if ep_path is None:
            return mismatch("entrypoint has no valid path")
        # A receipt attests one entrypoint. Other script pins still have their
        # own freshness checks, but need not be the receipt's entrypoint.
        if not any(_driver_matches(entry, ep_path, d, project_dir) for d in drivers):
            return mismatch("entrypoint identity does not match any pinned driver")
    outputs = prov.get("outputs", [])
    if not isinstance(outputs, list):
        return mismatch("provenance outputs are not a list")
    out_pairs = {(_norm_path(o["path"], receipt_dir), o["sha256"]) for o in outputs
                 if isinstance(o, dict) and _text(o.get("path")) and _sha(o.get("sha256"))}
    if any(p is None for p, _ in out_pairs):
        return mismatch("an output path cannot be represented on this host")
    for result in results:
        if (_norm_path(result["path"], project_dir), result["sha256"]) not in out_pairs:
            return mismatch("outputs do not attest the pinned path and digest for %s" % result["path"])
    return None


def _git(repo, *args, scrub=False):
    # Fixed argv. Only the exceptions' reads (SCRUB) drop ambient repository
    # redirection; ordinary reads keep the caller's Git environment unchanged.
    env = {k: v for k, v in os.environ.items() if not (scrub and k in GIT_REDIRECTS)}
    try:
        return subprocess.run(
            ["git", "--no-optional-locks", "--no-replace-objects", "--literal-pathspecs",
             "-c", "protocol.allow=never", "-C", repo, *args], check=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=CA.GIT_TIMEOUT, env=dict(env, GIT_NO_LAZY_FETCH="1")).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _has_commit(repo, oid, scrub=False):
    return _git(repo, "cat-file", "-t", oid, scrub=scrub) == b"commit\n"


def _rel_ok(rel):
    return _text(rel) and not any(p in ("", ".", "..") for p in rel.split("/"))


def _check_blob(row, path, verify_large, repo_roots):
    oid, rel = row["git_commit"], row["repo_relpath"]
    if not oid or not _rel_ok(rel):
        return _issue("UNPINNED", path, "missing or invalid commit or repository path")
    # The stripped prefix must be a worktree root.
    root = _committed_repo_root(path, rel)
    if root is None:
        return _issue("PROJECT_MISMATCH", path, "script path does not end in %s" % rel)
    if repo_roots:
        repo = next((r for r in repo_roots if CA._path_within(root, r) == []), None)
        if repo is None:
            return _issue("PROJECT_MISMATCH", path, "script path does not match %s in a declared code repo" % rel)
    else:
        repo = CA.git_toplevel(root)
        if repo and root != os.path.realpath(repo):
            return _issue("PROJECT_MISMATCH", path, "script path does not match %s from the repository root" % rel)
    return _blob_problem(row, path, verify_large, repo)


def _blob_problem(row, path, verify_large, repo, scrub=False):
    oid, rel = row["git_commit"], row["repo_relpath"]
    if not repo or not _has_commit(repo, oid, scrub):
        return _issue("COMMIT_MISSING", path, "commit %s not found in local repo" % oid)
    ref = "%s:%s" % (oid, rel)
    entry = _git(repo, "ls-tree", "-z", "-l", oid, "--", rel, scrub=scrub) or b""
    meta, _, name = entry.partition(b"\t")
    fields = meta.split()
    if (len(fields) != 4 or name != os.fsencode(rel) + b"\0"
            or fields[0] not in (b"100644", b"100755") or not fields[3].isdigit()):
        return _issue("MISSING", path, "no regular committed blob at " + ref)
    size = int(fields[3])
    if size > SMALL_LIMIT and not verify_large:
        return _issue("OVERSIZE", path, "use --verify-large-digests for " + ref)
    blob = _git(repo, "cat-file", "blob", ref, scrub=scrub)
    if blob is None or len(blob) != size:
        return _issue("UNREADABLE", path, "could not read committed blob " + ref)
    if hashlib.sha256(blob).hexdigest() != row["sha256"]:
        return _issue("SHA_MISMATCH", path, "commit blob digest differs at " + ref)
    return None


def _same(value, want):
    return type(value) is type(want) and value == want


def _exact_path(value):
    return _path_text(value) and os.path.isabs(value) and os.path.normpath(value) == value


def _plan_unit(units, run_id, phase_id):
    """(unit, why): the single plan unit RUN_ID, declared only in PHASE_ID."""
    found = [u for u in units if _same(u.get("id"), run_id)]
    if len(found) != 1:
        return None, "plan.json declares %d units with id %s" % (len(found), run_id)
    unit = found[0]
    phases = [unit[k] for k in ("phase", "phase_id") if k in unit]
    if not phases or not all(_same(p, phase_id) for p in phases):
        return None, "unit %s is not declared in phase %s" % (run_id, phase_id)
    if not isinstance(unit.get("inputs"), list):
        return None, "unit %s inputs is not a JSON list" % run_id
    return unit, None


def _rev(path, *args):
    """One scrubbed `git rev-parse` line from PATH, or None."""
    out = _git(path, "rev-parse", *args, scrub=True)
    return os.fsdecode(out[:-1]) if out and out.endswith(b"\n") else None


def _common(path):
    out = _rev(path, "--git-common-dir")
    return out and os.path.realpath(os.path.join(path, out))


def _config_note(why):
    """WHY, noting that the exceptions' Git reads drop process-local configuration."""
    if why and any(k in os.environ for k in GIT_CONFIG_ENV):
        return why + ("; these checks ignore process-local GIT_CONFIG* settings, so the"
                      " repository has to be readable without them")
    return why


def _worktree_records(out, sep):
    """Worktree paths from `git worktree list --porcelain` output, or None unless unambiguous.

    SEP is NUL for `-z` and newline for the legacy form, where Git prints a path
    raw: a record must be exactly one absolute `worktree` line plus distinct
    known attributes, so a path containing newlines cannot pass as records.
    """
    if not out or not out.endswith(sep * 2):
        return None
    paths = []
    for record in out[:-2].split(sep * 2):
        lines = record.split(sep)
        names = [line.split(b" ", 1)[0] for line in lines]
        path = os.fsdecode(lines[0][len(b"worktree "):])
        if (not lines[0].startswith(b"worktree ") or not os.path.isabs(path)
                or len(set(names)) != len(names)
                or not all(WORKTREE_ATTR.fullmatch(line) for line in lines[1:])):
            return None
        paths.append(path)
    return paths


def _registry(common):
    """{admin dir: worktree root} for each linked worktree Git lists from COMMON, or None."""
    base, found = os.path.join(common, "worktrees"), {}
    try:
        names = os.listdir(base) if os.path.lexists(base) else []
    except OSError:
        return None
    for name in names:
        admin = os.path.join(base, name)
        try:
            with open(os.path.join(admin, "gitdir"), "rb") as fh:
                pointer = os.fsdecode(fh.read(SMALL_LIMIT)).rstrip()
        except OSError:
            continue  # Git lists no worktree without a readable gitdir file.
        # A relative pointer is relative to the administrative directory.
        root = os.path.join(admin, pointer)
        root = root[:-len("/.git")] if root.endswith("/.git") else root
        found[os.path.realpath(admin)] = os.path.realpath(root)
    return found


def _worktree_snapshot(repos):
    """Every registered worktree of the declared REPOS, or None when enumeration fails.

    Main, linked, locked and prunable worktrees all count. Git's list
    (`--porcelain -z`, or the strictly parsed legacy form where Git predates
    -z) must equal the administrative registry it is read from. `roots` holds
    each worktree root and Git common directory, canonical.
    """
    snap = {"tops": {}, "linked": {}, "roots": set()}
    for repo in repos:
        top = _rev(repo, "--show-toplevel")
        common = top and _common(top)
        if not common:
            return None
        for sep, flags in ((b"\0", ("-z",)), (b"\n", ())):
            out = _git(top, "worktree", "list", "--porcelain", *flags, scrub=True)
            if out is not None:
                break
        paths, admin = _worktree_records(out, sep), _registry(common)
        if not paths or admin is None or sorted(
                os.path.realpath(p) for p in paths[1:]) != sorted(admin.values()):
            return None
        snap["tops"][common] = top
        snap["linked"].update((k, (v, top)) for k, v in admin.items())
        snap["roots"].update([common, os.path.realpath(top)] + [os.path.realpath(p) for p in paths])
    return snap


def _linked_worktree(w, commit, snap):
    """(repo, why): W is a clean registered detached linked worktree of a declared repo at COMMIT.

    SNAP is _worktree_snapshot() of the declared code repos; every Git read
    here goes through _git's fixed argv and scrubbed environment.
    """
    if os.path.realpath(w) != w or not os.path.isdir(w) or _rev(w, "--show-toplevel") != w:
        return None, "%s is not a canonical Git worktree root" % w
    if snap is None:
        return None, UNLISTED
    shared = _common(w)
    repo = snap["tops"].get(shared)
    if repo is None:
        return None, "%s shares no Git common directory with a declared code repo" % w
    admin = os.path.realpath(_rev(w, "--absolute-git-dir") or "/")
    if (os.path.dirname(admin) != os.path.join(shared, "worktrees")
            or snap["linked"].get(admin) != (w, repo)):
        return None, "%s is not a linked worktree registered in %s" % (w, repo)
    if _rev(w, "--symbolic-full-name", "HEAD") != "HEAD":
        return None, "%s is not detached" % w
    if _rev(w, "--verify", "-q", "HEAD^{commit}") != commit:
        return None, "%s HEAD is not %s" % (w, commit)
    if _git(w, "status", "--porcelain", "-z", "--untracked-files=no", scrub=True) != b"":
        return None, "%s has tracked changes" % w
    return repo, None


def _driver_authority(row, units, phase_id, receipt):
    """(worktree root, why) for a committed driver under a declared input root."""
    unit, why = _plan_unit(units, row["run_id"], phase_id)
    if why:
        return None, why
    path, rel = row["path"], row["repo_relpath"]
    roots = [w for w in unit["inputs"] if _rel_ok(rel) and _exact_path(w)
             and path == os.path.join(w, rel)]
    if len(roots) != 1:
        return None, "unit %s inputs name no single exact worktree root of %s" % (row["run_id"], path)
    found, why = receipt(row["run_id"])
    if why:
        return None, why
    ep = found[0].get("entrypoint")
    want = {"mode": "committed", "path": path, "realpath": path, "repo_relpath": rel,
            "git_commit": row["git_commit"], "repo_clean_tracked": True,
            "script_sha256": row["sha256"], "wrapper_path": None}
    if not isinstance(ep, dict) or not all(k in ep and _same(ep[k], v) for k, v in want.items()):
        return None, "the %s receipt entrypoint does not attest this clean committed driver" % row["run_id"]
    return roots[0], None


def _identity(path):
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return None
    return st.st_dev, st.st_ino


def _input_authority(path, rows, verdict, units, receipt, project_dir, roots, snap):
    """Why PATH's null-source pins are not same-phase declared, receipted external inputs."""
    if not _exact_path(path):
        return "a reference input needs an exact absolute path"
    others = [_resolve(r["path"], project_dir) for key in PIN_ROWS for r in verdict[key]
              if r["path"] is not None and not _reference_pin(key, r)]
    if path in others:
        return "%s is also pinned as other evidence" % path
    peers = [_resolve(r["path"], project_dir) for key in PIN_ROWS for r in verdict[key]
             if r["path"] is not None and r["path"] != path]
    if any(isinstance(u.get("outputs"), list) and path in u["outputs"] for u in units):
        return "%s is declared as an output in plan.json" % path
    if any(_inside(path, root, resolve=False) for root in roots):
        return "%s is inside the project roots, not an external reference input" % path
    consumers = []
    for run_id in sorted({r["run_id"] for r in verdict["pinned_receipts"]}):
        found, why = receipt(run_id)
        if why:
            return why
        prov, receipt_dir = found[0], os.path.dirname(found[1])
        entries = {k: prov.get(k) for k in ("inputs", "outputs")}
        if not all(isinstance(v, list) for v in entries.values()):
            return "the %s receipt inputs or outputs are not lists" % run_id
        outputs = [os.path.normpath(os.path.join(receipt_dir, o["path"])) for o in entries["outputs"]
                   if isinstance(o, dict) and _path_text(o.get("path"))]
        if path in outputs:
            return "%s is an output of %s" % (path, run_id)
        peers += outputs
        hits = [e for e in entries["inputs"] if isinstance(e, dict) and _same(e.get("path"), path)]
        if not hits:
            continue
        unit, why = _plan_unit(units, run_id, verdict["phase_id"])
        if why:
            return why
        e = hits[0]
        if (len(hits) != 1 or sum(_same(x, path) for x in unit["inputs"]) != 1
                or "source_run_id" not in e or e["source_run_id"] is not None
                or not (_text(e.get("role")) and _count(e.get("size_bytes")) and _sha(e.get("sha256")))):
            return "%s is not declared and receipted once by %s as a null-source sized input" % (
                path, run_id)
        consumers.append((e["role"], e["size_bytes"], e["sha256"]))
    pins = sorted((r["role"], r["size_bytes"], r["sha256"]) for r in rows)
    if sorted(consumers) != pins:
        return "%d pins of %s do not match its %d declared, receipted consumers" % (
            len(pins), path, len(consumers))
    if len({c[1:] for c in consumers}) != 1:
        return "consumers attest conflicting sizes or digests for %s" % path
    if os.path.realpath(path) != path:  # Touched only after authority names it.
        return "%s is an alias" % path
    if snap is None:
        return UNLISTED
    # Path components, not prefixes: a nested repository cannot hide a path.
    if any(_inside(path, root, resolve=False) for root in snap["roots"]):
        return "%s is inside a registered worktree or Git directory of a declared code repo" % path
    ident = _identity(path)
    clash = next((o for o in peers if ident and _identity(o) == ident), None)
    if clash:
        return "%s is also the pinned path or receipted output %s" % (path, clash)
    return None


def _exceptions(verdict, project_dir, roots):
    """Rows of a pass verdict authorized outside the roots, with refusal reasons.

    The single source of truth for both exceptions: a committed driver in a
    clean registered linked worktree that its run declares as an input, and
    null-source binary pins that same-phase consumers declare and receipt as
    inputs. Authority comes from the live plan bytes the verdict pins and from
    pinned promoted receipts read inside ROOTS, before any external path is
    touched. Nothing here widens ROOTS or trusts the verdict alone.
    """
    found = {"drivers": {}, "inputs": set(), "why": {}}
    if verdict["status"] != "pass":
        return found
    # Only drivers the normal roots refuse; in-root drivers keep their own checks.
    drivers = [i for _, i, _ in _foreign_rows(verdict, project_dir, roots, keys=("pinned_scripts",))
               if verdict["pinned_scripts"][i]["mode"] == "committed"]
    refs = {}
    for i, row in enumerate(verdict["pinned_binary_artifacts"]):
        if _reference_pin("pinned_binary_artifacts", row):
            refs.setdefault(row["path"], []).append(i)
    if not (drivers or refs):
        return found
    phase_id, receipts, links = verdict["phase_id"], {}, {}
    plan, problem = (None, _issue("UNPINNED", None, "the verdict pins no plan")) \
        if verdict["plan_sha256"] is None else _pinned_json(
            os.path.join(project_dir, "plan.json"), verdict["plan_sha256"], MANIFEST_LIMIT, "plan")
    units = plan.get("units") if isinstance(plan, dict) else None
    if not problem and not (isinstance(units, list) and all(isinstance(u, dict) for u in units)):
        problem = _issue("INVALID_PLAN", None, "plan.json has no units list of objects")
    plan_why = problem and "no verified live plan pin: %s" % problem["detail"]

    def in_roots(row):
        path = row["path"] is not None and _resolve(row["path"], project_dir)
        return path if path and any(_inside(path, root) for root in roots) else None

    # Each run's authority is its own receipt file: no shared path, alias or hardlink.
    files = [_identity(p) for p in map(in_roots, verdict["pinned_receipts"]) if p]

    def receipt(run_id):
        if run_id not in receipts:
            rows = [r for r in verdict["pinned_receipts"] if r["run_id"] == run_id]
            path = _resolve(rows[0]["path"], project_dir) if len(rows) == 1 else None
            if path is None:
                receipts[run_id] = None, "%s has %d pinned receipts" % (run_id, len(rows))
            elif not in_roots(rows[0]):
                receipts[run_id] = None, "the %s receipt is outside the allowed roots" % run_id
            elif files.count(_identity(path) or ()) > 1:
                receipts[run_id] = None, "the %s receipt shares its receipt file with another pinned run" % run_id
            else:
                prov, issue = _load_receipt(rows[0], path, phase_id)
                receipts[run_id] = (None, issue["detail"]) if issue else ((prov, path), None)
        return receipts[run_id]

    plan_repos = [] if plan_why else [CA._canonical(u["repo"], project_dir) for u in units
                                      if u.get("kind") == "code" and _text(u.get("repo"))]
    snap = None if plan_why else _worktree_snapshot(plan_repos)
    for i in drivers:
        row = verdict["pinned_scripts"][i]
        w, why = (None, plan_why) if plan_why else _driver_authority(row, units, phase_id, receipt)
        if not why:
            key = (w, row["git_commit"])
            links[key] = links.get(key) or _linked_worktree(w, row["git_commit"], snap)
            repo, why = links[key]
            why = _config_note(why)
            if not why and (os.path.realpath(row["path"]) != row["path"]
                            or not os.path.isfile(row["path"])):
                why = "%s is not a regular non-symlink driver" % row["path"]
        if why:
            found["why"][("pinned_scripts", i)] = why
        else:
            found["drivers"][i] = repo
    for path, rows in refs.items():
        why = plan_why or _input_authority(path, [verdict["pinned_binary_artifacts"][i] for i in rows],
                                           verdict, units, receipt, project_dir, roots, snap)
        why = _config_note(why) if why == UNLISTED else why
        for i in rows:
            if why:
                found["why"][("pinned_binary_artifacts", i)] = why
            else:
                found["inputs"].add(i)
    return found


def check_freshness(verdict, project_dir, verify_large=False, *, repo_roots=(), exceptions=None):
    """Check a validated verdict; `gaps` are provenance, not freshness."""
    project_dir = os.path.realpath(project_dir)
    exc = exceptions or NO_EXCEPTIONS
    issues, gaps = [], []
    drivers, results = {}, {}
    for row in verdict["pinned_scripts"]:
        if row["mode"] in ("committed", "legacy_pinned"):
            drivers.setdefault(row["run_id"], []).append(row)
    for key in RESULT_ROWS:
        for row in verdict[key]:
            # A digestless declaration is a provenance gap, not a receipt claim.
            if (key == "pinned_binary_artifacts" and row["sha256"] is None
                    and row["digest_source"] == "declared_only"):
                continue
            if row["path"] is not None:
                results.setdefault(row["source_run_id"], []).append(row)
    # The producer mirrors promoted binaries in pinned_artifacts. Only large
    # mirrors bypass the small-file check; the binary pin checks their size.
    large_binaries = {(canonical, r["sha256"]) for r in verdict["pinned_binary_artifacts"]
                      if r["size_bytes"] is not None and r["size_bytes"] > SMALL_LIMIT
                      and (canonical := _norm_path(r["path"], project_dir)) is not None}
    for key in SMALL_ROWS:
        for i, row in enumerate(verdict[key]):
            if row["path"] is None:
                label = row.get("run_id") or row.get("role") or key
                issues.append(_issue("UNPINNED", None, "no path for %s" % label))
                continue
            committed = key == "pinned_scripts" and row["mode"] == "committed"
            path = _resolve(row["path"], project_dir)
            if committed and i in exc["drivers"]:
                # The authorized worktree's live bytes and its declared repo's blob.
                problem = _blob_problem(row, path, verify_large, exc["drivers"][i], True) or _check_pin(
                    path, row["sha256"], limit=None if verify_large else SMALL_LIMIT)
            elif committed:
                problem = _check_blob(row, path, verify_large, repo_roots)
            elif key == "pinned_receipts":
                run_id = row["run_id"]
                problem = _check_receipt(row, path, verdict["phase_id"],
                                         drivers.get(run_id, ()), results.get(run_id, ()),
                                         project_dir)
            elif (key == "pinned_artifacts"
                  and (_norm_path(path, project_dir), row["sha256"]) in large_binaries):
                continue
            else:
                limit = MANIFEST_LIMIT if row.get("role") == "phase_manifest" else SMALL_LIMIT
                problem = _check_pin(path, row["sha256"], limit=limit)
            if problem:
                issues.append(problem)
    rehashed = set()
    for i, row in enumerate(verdict["pinned_binary_artifacts"]):
        path = _resolve(row["path"], project_dir)
        if row["digest_source"] == "declared_only":
            gaps.append("%s: digest_source declared_only" % path)
        size = row["size_bytes"]
        if i in exc["inputs"]:
            # Authorized rows share one size and digest: rehash the path once.
            if path in rehashed:
                continue
            rehashed.add(path)
            problem = _check_pin(path, row["sha256"], size=size, rehash=False) or (
                _issue("OVERSIZE", path, "use --verify-large-digests to rehash this "
                       "declared reference input") if size > SMALL_LIMIT and not verify_large
                else _check_pin(path, row["sha256"], size=size))
        else:
            problem = _check_pin(path, row["sha256"], size=size,
                                 rehash=verify_large or (size is not None and size <= SMALL_LIMIT))
        if problem:
            issues.append(problem)
        elif size is None:
            issues.append(_issue("UNPINNED", path, "no size was pinned"))
    return {"freshness": "STALE" if issues else "FRESH", "issues": issues,
            "gaps": gaps}


def plan_phases(plan):
    """Return (declared ids, applicable, plan error, phase errors)."""
    if not isinstance(plan, dict):
        return [], False, "plan.json is missing or not a JSON object", []
    units = plan.get("units")
    if not isinstance(units, list) or any(not isinstance(u, dict) for u in units):
        return [], False, ("plan.json has no units list of objects (it is "
                           "missing, unreadable or malformed)"), []
    found, bad = [], []
    raw = plan.get("phases", [])
    if not isinstance(raw, list):
        bad.append("plan.json phases is not a list")
        raw = []
    for entry in raw:
        pid = entry
        if isinstance(entry, dict):
            pid = entry.get("id", entry.get("phase_id"))
        if isinstance(pid, str) and SLUG.fullmatch(pid):
            found.append(pid)
        else:
            bad.append("plan.json phases entry %r is not a phase slug" % (entry,))
    for unit in units:
        for key in ("phase", "phase_id"):
            if key not in unit:
                continue
            pid = unit[key]
            if isinstance(pid, str) and SLUG.fullmatch(pid):
                found.append(pid)
            else:
                bad.append("unit %s %s %r is not a phase slug"
                           % (unit.get("id", "?"), key, pid))
    ordered = list(dict.fromkeys(found))
    return ordered, bool(units) or bool(ordered), None, bad


def _facts(v):
    keys = ("status_reasons", "board_id", "generated_at", "repo_commit",
            "snapshot_verified", "legacy_pinned_runs", "missing_provenance",
            "advisory_notes")
    return dict(((k, v[k]) for k in keys), verdict_status=v["status"],
                hard_fails=v["provenance_hard_fails"])


def _waiver_row(path, waiver, project_dir, verify_large):
    row = dict(waiver, file=path, stale=[])
    for raw, pinned in sorted(waiver.get("scoped_artifact_hashes", {}).items()):
        problem = _check_pin(_resolve(raw, project_dir), pinned,
                             limit=None if verify_large else SMALL_LIMIT)
        if problem:
            detail = problem["detail"]
            if problem["code"] == "OVERSIZE":
                detail += "; use --verify-large-digests to verify this waiver pin"
            row["stale"].append("%s: %s" % (raw, detail))
    return row


def _inside(path, directory, *, resolve=True):
    try:
        root = os.path.realpath(directory)
        resolved = os.path.realpath(path) if resolve else path
        return os.path.commonpath((resolved, root)) == root
    except ValueError:  # Includes UnicodeError.
        return False


def _foreign_rows(verdict, project_dir, allowed_roots, exc=None, keys=PIN_ROWS):
    # A copied spec does not authorize pins into another project, no matter how
    # the verdict spells their paths. Roots are canonical and come from the
    # current project, not the verdict. Rows _exceptions() authorized are skipped
    # before their external paths are touched.
    exc = exc or NO_EXCEPTIONS
    for key in keys:
        for i, row in enumerate(verdict[key]):
            if row["path"] is None or (key == "pinned_specs" and row["role"] == "spec"):
                continue
            if i in exc.get(EXCEPTION_KEYS.get(key), ()):
                continue
            committed = key == "pinned_scripts" and row["mode"] == "committed"
            path = _resolve(row["path"], project_dir)
            location = path
            if committed:
                rel = row["repo_relpath"]
                repo = _committed_repo_root(path, rel)
                if repo is None:
                    yield key, i, path
                    continue
                location = os.path.join(repo, rel)
            if not any(_inside(location, root, resolve=not committed) for root in allowed_roots):
                yield key, i, path


def _allowed_roots(project_dir, repos, runs_root):
    roots = [project_dir] + [r["repo"] for r in repos.get("repos", ())]
    return roots + ([runs_root] if runs_root is not None else [])


def _project_mismatch(verdict, project_dir, repos, runs_root=None, exceptions=None):
    plan = os.path.join(project_dir, "plan.json")
    spec = os.path.join(project_dir, "PLAN.md")
    pin = next((r for r in verdict["pinned_specs"] if r["role"] == "spec"), None)
    if pin is None:
        return _issue("PROJECT_MISMATCH", spec, "verdict has no spec pin")
    path = _resolve(pin["path"], project_dir)
    plan_sha = verdict.get("plan_sha256")
    in_project = _inside(path, project_dir)
    if plan_sha is not None:
        if _check_pin(plan, plan_sha):
            return _issue("PROJECT_MISMATCH", plan, "live plan does not match verdict")
    elif not in_project:
        return _issue("PROJECT_MISMATCH", path, "without a plan pin the spec must be inside this project")
    for key, i, foreign in _foreign_rows(verdict, project_dir,
                                         _allowed_roots(project_dir, repos, runs_root), exceptions):
        why = (exceptions or NO_EXCEPTIONS)["why"].get((key, i))
        return _issue("PROJECT_MISMATCH", foreign,
                      "evidence must be in the project, a declared code repo, or the run root"
                      + ("; not a declared execution worktree: %s" % why if why else ""))
    if not in_project and _check_pin(spec, pin["sha256"], limit=SMALL_LIMIT):
        return _issue("PROJECT_MISMATCH", path, "spec does not belong to this project")
    if repos["applicable"] and not any(_has_commit(r["repo"], verdict["repo_commit"])
                                       for r in repos["repos"]):
        return _issue("PROJECT_MISMATCH", plan, "verdict commit not in a declared code repo")
    return None


def evaluate_phase_audits(plan, project_dir, audit_paths=(), waiver_paths=(),
                          verify_large=False, selected=(), *, runs_root=None):
    """Judge phase-audit eligibility from files and offline git."""
    project_dir = os.path.realpath(project_dir)
    declared, applicable, plan_error, errors = plan_phases(plan)
    if plan_error:
        errors = [plan_error]

    waivers = []
    for path in waiver_paths:
        waiver, problems = load_waiver(path)
        if problems:
            errors += ["waiver %s: %s" % (path, p) for p in problems]
        else:
            waivers.append(_waiver_row(str(path), waiver, project_dir, verify_large))

    verdicts, order, dupes, verdict_errors = {}, [], {}, {}
    repos = CA.discover_plan_repos(plan, project_dir) if audit_paths else {"repos": []}
    roots = _allowed_roots(project_dir, repos, runs_root)
    for path in audit_paths:
        obj, error = CA._read_json(path)
        problems = [error] if error else validate_verdict(obj, defer_reference_inputs=True)
        exc = None
        if not problems:
            exc = _exceptions(obj, project_dir, roots)
            problems = ["%s: %s is not a declared reference input: %s" % (RECEIPTED, obj[
                "pinned_binary_artifacts"][i]["path"], why) for (key, i), why in exc["why"].items()
                if key == "pinned_binary_artifacts"][:1]
        pid = obj.get("phase_id") if isinstance(obj, dict) else None
        if not (isinstance(pid, str) and SLUG.fullmatch(pid)):
            errors += ["phase audit %s: %s" % (path, p)
                       for p in problems or ["phase_id is not a slug"]]
            continue
        if problems:
            verdict_errors.setdefault(pid, []).extend("%s: %s" % (path, p) for p in problems)
        if pid in verdicts:
            dupes.setdefault(pid, [verdicts[pid][0]]).append(str(path))
            continue
        verdicts[pid] = (str(path), None if problems else obj, exc)
        order.append(pid)
    for pid, paths in dupes.items():
        verdict_errors.setdefault(pid, []).append(
            "phase %s has %d verdict files (%s); supply exactly one"
            % (pid, len(paths), ", ".join(paths)))

    phases = []
    repo_roots = tuple(r["repo"] for r in repos["repos"])
    stale_waivers = ["WAIVER_STALE %s: %s" % (w["file"], s)
                     for w in waivers for s in w["stale"]]
    selected = list(selected)
    wildcards = ("*",) if "all" in (set(declared) | set(selected) | set(order)) else WAIVE_ALL
    ids = list(dict.fromkeys(selected or declared + order + [w["phase_id"] for w in waivers
                                                            if w["phase_id"] not in wildcards]))
    if applicable and not ids:
        ids = ["(any)"]
    # Phase selection scopes eligibility checks, not validation of supplied files.
    id_set = set(ids)
    errors.extend(p for pid, problems in verdict_errors.items() if pid not in id_set
                  for p in problems)
    for pid in ids:
        path, verdict, exc = verdicts.get(pid, (None, None, None))
        row = {"phase_id": pid, "required": pid in declared or not declared,
               "eligible": False, "audit_file": path, "waiver": None,
               "verdict_status": None, "freshness": None, "errors": verdict_errors.get(pid, []),
               "freshness_issues": [], "provenance_gaps": [], "notes": []}
        if verdict is not None:
            row.update(_facts(verdict))
            mismatch = _project_mismatch(verdict, project_dir, repos, runs_root=runs_root,
                                         exceptions=exc)
            if mismatch:
                fresh = {"freshness": "STALE", "issues": [mismatch], "gaps": []}
            else:
                fresh = check_freshness(verdict, project_dir, verify_large, repo_roots=repo_roots,
                                        exceptions=exc)
            row.update(freshness=fresh["freshness"], freshness_issues=fresh["issues"],
                       provenance_gaps=fresh["gaps"])
        project_mismatch = any(p["code"] == "PROJECT_MISMATCH" for p in row["freshness_issues"])
        legacy = bool(row.get("legacy_pinned_runs"))
        named_only = legacy or project_mismatch or verdict is None
        covering = [w for w in waivers if _waiver_covers(w, pid, wildcards, named_only)]
        if row["errors"]:
            row["display_status"] = "INVALID"
        elif (row["verdict_status"] == "pass" and row["freshness"] == "FRESH"
              and not row["provenance_gaps"] and not legacy):
            row["display_status"] = "PASS"
            row["eligible"] = True
        elif covering:
            row["waiver"] = covering[0]
            row["waivers"] = covering
            stale = [s for w in covering for s in w["stale"]]
            row["display_status"] = "WAIVER_STALE" if stale else "WAIVED"
            row["eligible"] = not stale
        elif project_mismatch:
            row["display_status"] = "STALE"
        elif verdict is None:
            row["display_status"] = "NOT RUN"
        elif row["verdict_status"] != "pass":
            row["display_status"] = row["verdict_status"].upper()
        elif row["freshness"] != "FRESH":
            row["display_status"] = "STALE"
        elif row["provenance_gaps"]:
            row["display_status"] = "INCOMPLETE"
        else:
            row["display_status"] = "LEGACY_PINNED"
        phases.append(row)

    eligible = not (errors or stale_waivers) and all(r["eligible"] for r in phases)
    blocking = []
    for r in phases:
        if not r["eligible"] and r["display_status"] not in blocking:
            blocking.append(r["display_status"])
    if errors and "INVALID" not in blocking:
        blocking.append("INVALID")
    if stale_waivers and "WAIVER_STALE" not in blocking:
        blocking.append("WAIVER_STALE")
    if plan_error:
        summary = "INVALID PLAN"
    elif not applicable and not phases and eligible:
        summary = "NOT APPLICABLE"
    elif eligible:
        summary = " + ".join(sorted({r["display_status"] for r in phases}))
    elif blocking == ["NOT RUN"]:
        summary = "NOT RUN"
    else:
        summary = "BLOCKED (%s)" % ", ".join(blocking)
    return {"applicable": applicable, "eligible": eligible,
            "summary_status": summary, "declared_phases": declared,
            "phases": phases, "errors": errors, "plan_error": plan_error,
            "stale_waivers": stale_waivers,
            "verify_large_digests": bool(verify_large),
            "audit_files": [str(p) for p in audit_paths],
            "waiver_files": [str(p) for p in waiver_paths]}


def pinned_paths(result, project_dir):
    """The supplied evidence files and their pinned live paths."""
    yield from result["audit_files"] + result["waiver_files"]
    for path in result["audit_files"]:
        obj, error = CA._read_json(path)
        if not error and isinstance(obj, dict):
            for key in PIN_ROWS:
                rows = obj.get(key)
                if isinstance(rows, list):
                    for row in rows:
                        raw = row.get("path") if isinstance(row, dict) else None
                        if _path_text(raw):
                            yield _resolve(raw, project_dir)
    for path in result["waiver_files"]:
        obj, error = CA._read_json(path)
        scoped = obj.get("scoped_artifact_hashes") if not error and isinstance(obj, dict) else None
        if isinstance(scoped, dict):
            yield from (_resolve(p, project_dir) for p in scoped if _path_text(p))


def pinned_output_error(result, project_dir, out_path):
    target = os.path.realpath(str(out_path))
    for path in pinned_paths(result, os.path.abspath(str(project_dir))):
        same = os.path.realpath(path) == target
        if not same:
            try:
                same = os.path.samefile(path, target)
            except OSError:
                same = False
        if same:
            return ("--out %s would overwrite %s, which phase-audit evidence "
                    "pins" % (out_path, path))
    return None


def refusal_reason(result):
    for r in result["phases"]:
        if r["eligible"]:
            continue
        status = r["display_status"]
        if status == "INVALID":
            why = "; ".join(r["errors"][:1])
        elif status == "STALE":
            first = r["freshness_issues"][0]
            why = "%s %s: %s" % (first["code"], first["path"], first["detail"])
        elif status == "WAIVER_STALE":
            why = "; ".join(s for w in r.get("waivers") or [] for s in w["stale"])
        elif status == "NOT RUN":
            why = "no verdict or owner waiver naming this phase"
        elif status == "LEGACY_PINNED":
            why = ("legacy-pinned runs %s need an owner waiver naming this "
                   "phase" % ", ".join(r["legacy_pinned_runs"]))
        elif status == "INCOMPLETE" and r["provenance_gaps"]:
            why = r["provenance_gaps"][0]
        else:
            why = "; ".join((r.get("status_reasons") or [])[:1]) or status
        return "phase %s: %s (%s)" % (r["phase_id"], status, why)
    problems = result["errors"] + result["stale_waivers"]
    if problems:
        return problems[0]
    return result["summary_status"]
