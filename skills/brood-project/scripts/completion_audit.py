#!/usr/bin/env python3
"""Offline judgment of a project's completion codebase audit.

A repository-bearing project is complete only when every repository its
code units changed carries a `brood-conclave --mode code-audit` verdict that
is full, ratified, `clean`, and pinned to the exact clean HEAD that repository
has now -- or an owner-authored waiver covers it. This module decides that
from files on disk and offline `git` reads. It calls no model and no network.

The verdict validator is embedded rather than imported: brood-project must
not depend on brood-conclave being installed to REFUSE completion, and the
schema is frozen by the golden fixtures under tests/fixtures/completion_audit.
It mirrors brood-conclave's `audit.validate_verdict` without the board
cross-check, which needs the board directory this report never reads.

Three facts stay separate on every repository: the verdict's status, its
scope kind, and the live worktree's freshness. Flattening them into one label
before deciding is how a focused or stale `clean` would read as a pass.

stdlib only, Python 3.9+.
"""
import datetime as _dt
import json
import os
import re
import subprocess

SCHEMA_VERSION = 1
WAIVER_SCHEMA_VERSION = 1
MIN_SEATS = 4
STATUSES = ("incomplete", "critical_bugs_found", "unresolved_dispute", "clean")
SEAT_STATUSES = ("answered", "failed", "missing", "unparsed")
STANCES = ("agree", "disagree", "uncertain")
GOOD_VOTES = ("approve", "approve_with_reservations")
EXCLUDE_REASONS = ("binary_file", "outside_focus", "git_submodule", "symlink")
OBJECT_ID = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
BUG_LISTS = ("confirmed_bugs", "disputed_bugs", "dismissed_bugs")
WAIVE_ALL = ("*", "all")
GIT_TIMEOUT = 60


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_row(row):
    return (isinstance(row, dict) and _text(row.get("seat"))
            and row.get("status") in SEAT_STATUSES
            and isinstance(row.get("model"), str)
            and isinstance(row.get("harness"), str)
            and isinstance(row.get("read_challenge_passed"), bool)
            and _count(row.get("inspected_files_count"))
            and isinstance(row.get("invalid_scope_paths"), list))


def _bug_errors(where, bug):
    if not isinstance(bug, dict):
        return ["%s: bug is not an object" % where]
    errors = ["%s: %s is missing or empty" % (where, key) for key in (
        "crux_id", "location", "mechanism", "result_impact",
        "disposition_reason") if not _text(bug.get(key))]
    origins = bug.get("origin_finding_ids")
    if not (isinstance(origins, list) and origins
            and all(_text(o) for o in origins)):
        errors.append("%s: origin_finding_ids must be a non-empty list" % where)
    votes = bug.get("votes")
    if not (isinstance(votes, dict) and set(votes) == set(STANCES)
            and all(isinstance(x, list) for x in votes.values())):
        errors.append("%s: votes must list agree, disagree and uncertain" % where)
    return errors


def validate_verdict(verdict):
    """Errors in an audit-verdict.json object (empty list: valid)."""
    if not isinstance(verdict, dict):
        return ["verdict is not an object"]
    v = verdict
    if v.get("schema_version") != SCHEMA_VERSION:
        return ["schema_version must be %d, found %r"
                % (SCHEMA_VERSION, v.get("schema_version"))]
    scope = v.get("scope") if isinstance(v.get("scope"), dict) else {}
    roster = v.get("roster") if isinstance(v.get("roster"), list) else None
    rows = [r for r in roster or [] if _is_row(r)]
    seats = [r["seat"] for r in rows]
    status, reasons = v.get("status"), v.get("incomplete_reasons")
    lists = {k: v.get(k) if isinstance(v.get(k), list) else None
             for k in BUG_LISTS}
    rat = v.get("ratification")
    rat_ok = (isinstance(rat, dict) and isinstance(rat.get("ratified"), bool)
              and isinstance(rat.get("votes"), dict)
              and (rat.get("pass") is None or _count(rat.get("pass"))))
    ratified = rat_ok and rat["ratified"]
    derived = v.get("derived_from")
    derived_ok = (isinstance(derived, dict)
                  and all(isinstance(k, str) and isinstance(h, str)
                          and SHA256_HEX.match(h) for k, h in derived.items())
                  and {"board.json", "manifest.json"} <= set(derived))
    focus, excluded = scope.get("focus"), scope.get("excluded")
    total, inside = scope.get("files_total"), scope.get("files_in_scope")
    complete = status in STATUSES[1:]
    found = lists["confirmed_bugs"] or lists["disputed_bugs"]
    checks = (
        (_text(v.get("board_id")), "board_id is missing"),
        (_text(v.get("repo")) and os.path.isabs(v["repo"]),
         "repo must be an absolute path"),
        (all(isinstance(v.get(k), str) and OBJECT_ID.match(v[k])
             for k in ("commit", "tree_sha")),
         "commit and tree_sha must be full lowercase hex object ids"),
        (isinstance(v.get("snapshot_verified"), bool),
         "snapshot_verified must be a boolean"),
        (scope.get("kind") in ("full", "focused") and isinstance(focus, list)
         and all(_text(f) for f in focus)
         and (scope.get("kind") == "focused") == bool(focus),
         "scope.kind is full, or focused with a non-empty focus"),
        (scope.get("kind") != "full" or focus == [] and not (
            isinstance(excluded, list) and any(
                isinstance(x, dict) and x.get("reason") == "outside_focus"
                for x in excluded)),
         "a full scope cannot carry a focus or an outside_focus exclusion"),
        (isinstance(excluded, list) and all(
            isinstance(x, dict) and _text(x.get("path"))
            and x.get("reason") in EXCLUDE_REASONS for x in excluded),
         "scope.excluded entries need a path and a known reason"),
        (_count(total) and _count(inside) and inside <= total,
         "scope file counts are invalid"),
        (roster is not None and len(rows) == len(roster) == len(set(seats)),
         "roster rows are malformed or repeat a seat"),
        (status in STATUSES, "status must be one of %s" % ", ".join(STATUSES)),
        (isinstance(reasons, list) and all(_text(r) for r in reasons),
         "incomplete_reasons must be a list of strings"),
        (all(x is not None for x in lists.values()), "bug lists must be lists"),
        (rat_ok, "ratification needs pass, ratified and votes"),
        (not ratified or set(rat["votes"]) == set(seats) and all(
            x in GOOD_VOTES for x in rat["votes"].values()),
         "ratified needs an approving vote from every seat"),
        ((status == "incomplete") == bool(reasons),
         "status is incomplete exactly when incomplete_reasons is non-empty"),
        (not complete or v.get("snapshot_verified") is True and ratified,
         "%s needs a verified snapshot and ratification" % status),
        (not complete or roster is not None and len(rows) >= MIN_SEATS and all(
            r["status"] == "answered" and r["read_challenge_passed"] is True
            and r["inspected_files_count"] > 0 and not r["invalid_scope_paths"]
            for r in rows),
         "%s needs %d+ seats that all answered, passed the read challenge and "
         "covered scope" % (status, MIN_SEATS)),
        (status != "critical_bugs_found" or lists["confirmed_bugs"],
         "critical_bugs_found needs a confirmed bug"),
        (status != "unresolved_dispute"
         or lists["disputed_bugs"] and not lists["confirmed_bugs"],
         "unresolved_dispute needs disputed and no confirmed bugs"),
        (status != "clean" or not found,
         "clean cannot carry confirmed or disputed bugs"),
        (derived_ok, "derived_from must hash board.json, manifest.json and "
                     "other inputs with sha256"),
        (_text(v.get("scope_note")), "scope_note is missing"),
    )
    errors = [message for ok, message in checks if not ok]
    for key in BUG_LISTS:
        for i, bug in enumerate(lists[key] or []):
            errors += _bug_errors("%s[%d]" % (key, i), bug)
    return errors


# --------------------------------------------------------------------------
# owner waivers


def _iso_date(value):
    if not _text(value):
        return False
    text = value.strip()
    try:
        if len(text) == 10:
            _dt.date.fromisoformat(text)
        else:
            _dt.datetime.fromisoformat(
                text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError:
        return False
    return True


def validate_waiver(obj):
    """Errors in an owner waiver object (empty list: valid)."""
    if not isinstance(obj, dict):
        return ["waiver is not a JSON object"]
    errors = []
    if obj.get("schema_version") != WAIVER_SCHEMA_VERSION:
        errors.append("waiver schema_version must be %d" % WAIVER_SCHEMA_VERSION)
    for key in ("approver", "reason"):
        if not _text(obj.get(key)):
            errors.append("waiver %s is missing or empty" % key)
    if not _iso_date(obj.get("date")):
        errors.append("waiver date must be an ISO date or timestamp")
    scope = obj.get("scope")
    if not (scope in WAIVE_ALL or isinstance(scope, list) and scope
            and all(_text(s) for s in scope)):
        errors.append('waiver scope must be "*", "all" or a non-empty list '
                      "of repository paths")
    if "project" in obj and not _text(obj.get("project")):
        errors.append("waiver project, when present, must be a non-empty string")
    return errors


def _read_json(path):
    """(object, error): the error is a sentence, never an exception."""
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh), None
    except (OSError, UnicodeError) as exc:
        return None, "%s is unreadable: %s" % (path, exc)
    except ValueError as exc:
        return None, "%s is not valid JSON: %s" % (path, exc)


def load_waiver(path):
    """(waiver, errors) for an owner-authored waiver file."""
    obj, error = _read_json(path)
    if error:
        return None, [error]
    errors = validate_waiver(obj)
    return (None if errors else obj), errors


def _canonical(path, base):
    path = os.path.expanduser(path)
    if not os.path.isabs(path):
        path = os.path.join(base, path)
    return os.path.realpath(path)


def waiver_covers(waiver, repo_path, project_dir):
    scope = waiver.get("scope")
    if scope in WAIVE_ALL:
        return True
    target = os.path.realpath(repo_path)
    return any(_canonical(entry, project_dir) == target for entry in scope)


# --------------------------------------------------------------------------
# repositories


def _git(path, *args):
    """(stdout, error) from an offline git read that takes no optional lock."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(path), "--no-optional-locks"] + list(args),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, "git %s failed: %s" % (args[0], exc)
    if proc.returncode != 0:
        return None, "git %s failed: %s" % (
            args[0], proc.stderr.decode("utf-8", "replace").strip()[-300:])
    return proc.stdout.decode("utf-8", "surrogateescape"), None


def git_toplevel(path):
    """Realpath of the worktree containing PATH, or None."""
    if not os.path.isdir(path):
        return None
    out, error = _git(path, "rev-parse", "--show-toplevel")
    # Only the line terminator is git's: a directory name may end in a space.
    if error or not out.rstrip("\r\n"):
        return None
    return os.path.realpath(out.rstrip("\r\n"))


def _path_within(path, top):
    """PATH's components below TOP, or None when PATH is not inside TOP.

    Ancestors are matched by file identity (`os.path.samefile`), never by a
    case-folded or normalised string, so a case-insensitive filesystem or a
    differently spelled route to the same directory still matches.
    """
    tail = []
    current = path
    while True:
        try:
            if os.path.samefile(current, top):
                return tail
        except OSError:
            pass
        parent, name = os.path.split(current)
        if parent == current:
            return None
        tail.insert(0, name)
        current = parent


def _tracked_identity(repo, ident):
    """Whether a file tracked in REPO is the inode IDENT=(st_dev, st_ino)."""
    out, error = _git(repo, "ls-files", "-z")
    if error:
        return False
    for name in out.split("\0"):
        if not name:
            continue
        try:
            # lstat: a tracked symlink is the link itself, not its target.
            st = os.lstat(os.path.join(repo, name))
        except OSError:
            continue
        if (st.st_dev, st.st_ino) == ident:
            return True
    return False


def tracked_output_error(repos, out_path):
    """An error line when writing OUT_PATH would overwrite a tracked file.

    REPOS are the plan's repository paths; an entry that is not a readable
    directory (including an unresolvable repo's None) is skipped, as is a
    repository git cannot read: its own freshness check already refuses it.
    OUT_PATH is resolved through symlinks first (opening it for writing
    follows them), then refused when either
      - it lies inside a repository at a path that is exactly tracked there
        (a literal pathspec, never case-folded: on a case-sensitive
        filesystem an absent `src/A.py` is a distinct new file), or
      - it already exists and is, by (st_dev, st_ino), the same file as one
        tracked in a repository. File identity catches a case-insensitive
        alias such as `SRC/A.PY` and a hard link from outside the checkout,
        neither of which a path comparison can see.
    """
    target = os.path.realpath(str(out_path))
    try:
        st = os.stat(target)
    except OSError:
        st = None
    for repo in repos:
        if not _text(repo) or not os.path.isdir(repo):
            continue
        tail = _path_within(target, repo)
        clobbers = False
        if tail:
            _, error = _git(repo, "ls-files", "-z", "--error-unmatch", "--",
                            ":(literal)" + "/".join(tail))
            clobbers = error is None
        if not clobbers and st is not None and (tail or st.st_nlink > 1):
            clobbers = _tracked_identity(repo, (st.st_dev, st.st_ino))
        if clobbers:
            return ("--out %s would overwrite a tracked file in audited "
                    "repository %s" % (out_path, repo))
    return None


def discover_plan_repos(plan, project_dir):
    """The repositories plan.json's code units change, read mechanically.

    Returns {"applicable", "repos": [{"repo", "unit_ids"}], "unresolvable":
    [{"unit_id", "repo", "detail"}], "plan_error"}. A well-formed plan with no
    code unit means not applicable; a code unit whose repository cannot be
    read is never dropped silently. A plan that is not an object, has no
    `units` list, or carries a unit that is not an object is a `plan_error`,
    never "no code units": an unreadable plan cannot prove it changed no code.
    """
    plan_error = None
    if not isinstance(plan, dict):
        plan_error = "plan.json is missing or not a JSON object"
    elif "units" not in plan:
        plan_error = ("plan.json has no units (it is missing, unreadable "
                      "or declares none)")
    elif not isinstance(plan["units"], list):
        plan_error = "plan.json units is not a list"
    elif any(not isinstance(u, dict) for u in plan["units"]):
        plan_error = "plan.json units contains an entry that is not an object"
    if plan_error is not None:
        return {"applicable": False, "repos": [], "unresolvable": [],
                "plan_error": plan_error}
    code = [u for u in plan["units"] if u.get("kind") == "code"]
    repos, order, unresolvable = {}, [], []
    for unit in code:
        uid = str(unit.get("id") or "?")
        raw = unit.get("repo")
        if not _text(raw):
            unresolvable.append({"unit_id": uid, "repo": raw,
                                 "detail": "code unit declares no repo"})
            continue
        top = git_toplevel(_canonical(raw, project_dir))
        if top is None:
            unresolvable.append({"unit_id": uid, "repo": raw, "detail":
                                 "repo path is not a readable git repository"})
            continue
        if top not in repos:
            repos[top] = []
            order.append(top)
        repos[top].append(uid)
    return {"applicable": bool(code),
            "repos": [{"repo": r, "unit_ids": repos[r]} for r in order],
            "unresolvable": unresolvable, "plan_error": None}


def _porcelain_paths(raw):
    """[(status, path)] from `status --porcelain -z`; renames keep both."""
    fields = raw.split("\0")
    entries, i = [], 0
    while i < len(fields):
        item = fields[i]
        i += 1
        if len(item) < 4:
            continue
        code, path = item[:2], item[3:]
        if code[0] in "RC":
            entries.append((code, path + "\0" + (fields[i] if i < len(fields) else "")))
            i += 1
        else:
            entries.append((code, path))
    return entries


def check_repo_freshness(repo_path, audited_commit, own_outputs=()):
    """Whether the live worktree is exactly the audited commit, clean.

    Clean means `git status --porcelain --untracked-files=all` lists nothing:
    no uncommitted change to a tracked file and no untracked file that is not
    ignored. `.gitignore` is respected (matching brood-conclave's snapshot
    check), so ignored build residue such as `__pycache__`, `.venv` or
    `wandb` does not make an honest repository dirty.

    OWN_OUTPUTS are absolute paths of files report.py itself is writing in
    this run. Only an *untracked* (`??`) entry at exactly one of those paths
    (resolved, or as given with only its parent resolved, so an untracked
    symlink named as the output counts) is ignored, so a report written
    into an audited checkout does not fail its own next run; a tracked file
    at that path that has been modified still makes the tree dirty.
    """
    head, error = _git(repo_path, "rev-parse", "--verify", "HEAD^{commit}")
    if not error:
        porcelain, error = _git(repo_path, "status", "--porcelain", "-z",
                                "--untracked-files=all")
    if error:
        return {"freshness": "REPO_UNREADABLE", "head": None, "dirty": None,
                "detail": error}
    head = head.strip()
    top = os.path.realpath(repo_path)
    ignored = set()
    for path in own_outputs:
        given = os.path.abspath(path)
        # The resolved file, and the path itself with only its parent
        # resolved: an untracked symlink passed as --out is this run's own
        # output path even when it points outside the repository.
        for candidate in (os.path.realpath(given), os.path.join(
                os.path.realpath(os.path.dirname(given)),
                os.path.basename(given))):
            rel = os.path.relpath(candidate, top)
            if rel != os.pardir and not rel.startswith(os.pardir + os.sep):
                ignored.add(rel.replace(os.sep, "/"))
    changes = [p for code, p in _porcelain_paths(porcelain)
               if not (code == "??" and p in ignored)]
    if head != audited_commit:
        return {"freshness": "STALE", "head": head, "dirty": bool(changes),
                "detail": "HEAD %s != audited commit %s" % (head, audited_commit)}
    if changes:
        return {"freshness": "DIRTY", "head": head, "dirty": True,
                "detail": "live worktree has uncommitted or untracked changes "
                          "(%d path(s), first: %s)" % (len(changes), changes[0])}
    return {"freshness": "FRESH", "head": head, "dirty": False,
            "detail": "exact clean HEAD match"}


# --------------------------------------------------------------------------
# evaluation


def _bug_summary(bug):
    return {k: bug.get(k) for k in ("crux_id", "location", "mechanism",
                                    "result_impact", "disposition_reason")}


def _verdict_facts(verdict):
    roster = verdict["roster"]
    rat = verdict["ratification"]
    tally = {}
    for vote in rat["votes"].values():
        tally[str(vote)] = tally.get(str(vote), 0) + 1
    return {
        "verdict_status": verdict["status"],
        "scope_kind": verdict["scope"]["kind"],
        "scope_focus": list(verdict["scope"]["focus"]),
        "files_in_scope": verdict["scope"]["files_in_scope"],
        "files_total": verdict["scope"]["files_total"],
        "audited_commit": verdict["commit"],
        "board_id": verdict["board_id"],
        "snapshot_verified": verdict["snapshot_verified"],
        "ratified": rat["ratified"],
        "ratification_tally": tally,
        "seats_total": len(roster),
        "seats_answered": sum(1 for r in roster if r["status"] == "answered"),
        "incomplete_reasons": list(verdict["incomplete_reasons"]),
        "counts": {k.split("_")[0]: len(verdict[k]) for k in BUG_LISTS},
        "confirmed_bugs": [_bug_summary(b) for b in verdict["confirmed_bugs"]],
        "disputed_bugs": [_bug_summary(b) for b in verdict["disputed_bugs"]],
        "scope_note": verdict["scope_note"],
    }


def _display(facts):
    status, kind, fresh = (facts["verdict_status"], facts["scope_kind"],
                           facts["freshness"])
    if status == "clean":
        if kind != "full":
            return "FOCUSED"
        return "CLEAN" if fresh == "FRESH" else fresh
    return status.upper()


def _project_names(plan):
    if not isinstance(plan, dict):
        return set()
    return {str(plan[k]) for k in ("project", "name") if _text(plan.get(k))}


def evaluate_completion_audit(plan, project_dir, audit_paths=(),
                              waiver_paths=(), own_outputs=()):
    """Judge completion-audit eligibility from files and offline git.

    Never raises on bad input: every unreadable, malformed or mismatched file
    becomes an entry in `errors`, and any error makes the result ineligible.
    """
    project_dir = os.path.abspath(str(project_dir))
    found = discover_plan_repos(plan, project_dir)
    errors, unmatched = [], []
    if found["plan_error"] is not None:
        errors.append(found["plan_error"])
    required = {r["repo"]: r for r in found["repos"]}

    waivers = []
    names = _project_names(plan)
    for path in waiver_paths:
        waiver, problems = load_waiver(path)
        if problems:
            errors += ["waiver %s: %s" % (path, p) for p in problems]
        elif "project" in waiver and waiver["project"] not in names:
            errors.append("waiver %s names project %r, not this plan's"
                          % (path, waiver["project"]))
        else:
            waivers.append((str(path), waiver))

    verdicts = {}
    for path in audit_paths:
        obj, error = _read_json(path)
        problems = [error] if error else validate_verdict(obj)
        raw = obj.get("repo") if isinstance(obj, dict) else None
        key = None
        if _text(raw):
            key = git_toplevel(raw) or os.path.realpath(raw)
        if problems:
            errors += ["audit %s: %s" % (path, p) for p in problems]
        if key is None:
            continue
        if key in verdicts:
            errors.append("audit %s: a second verdict for %s (first: %s)"
                          % (path, key, verdicts[key][0]))
            continue
        verdicts[key] = (str(path), None if problems else obj, problems)
        if key not in required:
            unmatched.append({"audit_file": str(path), "repo": raw,
                              "resolved": key})

    repos = []
    for entry in found["repos"]:
        top = entry["repo"]
        row = {"repo": top, "unit_ids": entry["unit_ids"], "eligible": False,
               "waiver": None, "audit_file": None, "verdict_status": None,
               "scope_kind": None, "freshness": None, "head": None,
               "errors": []}
        covering = [(p, w) for p, w in waivers if waiver_covers(w, top, project_dir)]
        if covering:
            path, waiver = covering[0]
            row["waiver"] = dict({k: waiver[k] for k in (
                "approver", "reason", "date", "scope")}, file=path)
        if top in verdicts:
            path, verdict, problems = verdicts[top]
            row["audit_file"] = path
            row["errors"] = list(problems)
            if verdict is not None:
                row.update(_verdict_facts(verdict))
                fresh = check_repo_freshness(top, verdict["commit"], own_outputs)
                row.update(freshness=fresh["freshness"], head=fresh["head"],
                           dirty=fresh["dirty"], freshness_detail=fresh["detail"])
        if row["waiver"] is not None:
            row["display_status"] = "WAIVED"
            row["eligible"] = True
        elif top not in verdicts:
            row["display_status"] = "NOT RUN"
        elif row["errors"]:
            row["display_status"] = "INVALID"
        else:
            row["eligible"] = (row["verdict_status"] == "clean"
                               and row["scope_kind"] == "full"
                               and row["freshness"] == "FRESH")
            row["display_status"] = _display(row)
        repos.append(row)
    for bad in found["unresolvable"]:
        repos.append({"repo": bad["repo"], "unit_ids": [bad["unit_id"]],
                      "eligible": False, "display_status": "UNRESOLVABLE_REPO",
                      "waiver": None, "errors": [bad["detail"]]})

    eligible = (not found["unresolvable"] and not errors
                and all(r["eligible"] for r in repos))
    blocking = []
    for r in repos:
        if not r["eligible"] and r["display_status"] not in blocking:
            blocking.append(r["display_status"])
    if errors and "INVALID" not in blocking:
        blocking.append("INVALID")
    if found["plan_error"] is not None:
        summary = "INVALID PLAN"
    elif not found["applicable"]:
        summary = "NOT APPLICABLE" if eligible else "BLOCKED (INVALID)"
    elif eligible:
        summary = ("WAIVED" if all(r["display_status"] == "WAIVED" for r in repos)
                   else "CLEAN")
    elif blocking == ["NOT RUN"]:
        summary = "NOT RUN"
    else:
        summary = "BLOCKED (%s)" % ", ".join(blocking)
    return {"applicable": found["applicable"], "eligible": eligible,
            "summary_status": summary, "repos": repos,
            "unresolvable": found["unresolvable"], "errors": errors,
            "plan_error": found["plan_error"],
            "unmatched_audits": unmatched,
            "audit_files": [str(p) for p in audit_paths],
            "waiver_files": [str(p) for p in waiver_paths]}


def refusal_reason(result):
    """One line naming why `--require-audit` refuses RESULT."""
    for r in result["repos"]:
        if not r["eligible"]:
            why = (r.get("freshness_detail") if r["display_status"] in (
                "STALE", "DIRTY", "REPO_UNREADABLE") else
                "; ".join(r["errors"][:1]) or {
                    "NOT RUN": "no audit-verdict.json supplied",
                    "FOCUSED": "a focused audit is diagnostic, not whole-codebase",
                }.get(r["display_status"], "verdict is %s" % r.get("verdict_status")))
            return "%s: %s (%s)" % (r["repo"], r["display_status"], why)
    if result["errors"]:
        return result["errors"][0]
    return result["summary_status"]
