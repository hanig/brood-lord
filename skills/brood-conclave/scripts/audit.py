"""brood-conclave code-audit mode: a verified snapshot from git blobs, read-only
boundary checks around every phase (detection, not sandboxing), and
audit-verdict.json from board files alone. No model id is named here."""

import datetime
import hashlib
import json
import math
import os
import posixpath
import re
import shutil
import stat
import subprocess
import unicodedata
from pathlib import Path

import attempts

SCHEMA_VERSION = 1
MIN_SEATS = 4
STATUSES = ("incomplete", "critical_bugs_found", "unresolved_dispute", "clean")
SEAT_STATUSES = ("answered", "failed", "missing", "unparsed")
STANCES = ("agree", "disagree", "uncertain")
GOOD_VOTES = ("approve", "approve_with_reservations")
EXCLUDE_REASONS = ("binary_file", "outside_focus", "git_submodule", "symlink")
# Blind as invoked (agy told not to read, pi --no-tools, claude web-only);
# the read challenge checks every other route.
BLIND_HARNESSES = ("agy", "pi", "claude")
FINDING_FIELDS = ("id", "title", "location", "mechanism", "result_impact", "evidence")
OBJECT_ID = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
LOCATION = re.compile(r"^(?P<path>.+?)(?::(?P<start>\d+)(?:-(?P<end>\d+))?)?$")
BINARY_PROBE = 8192
CHALLENGE_MIN_CHARS = 12
# A stripped line longer than this is challenged on a contiguous slice of at most this many
# Unicode code points, not the whole line.
CHALLENGE_MAX_CODE_POINTS = 320
VERDICT_NAME = "audit-verdict.json"
RATIFY_TAG = "ratification: "


class AuditError(Exception):
    """A refusal or a boundary violation; the CLI exits non-zero with it."""


def _now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with open(str(path), "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def _write_json(path, data):
    tmp = Path(path).with_name(Path(path).name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


def _text(value):
    return value if isinstance(value, str) and value.strip() else ""


def _git(repo, *args, data=None):
    try:
        proc = subprocess.run(["git", "-C", str(repo)] + list(args),
                              input=data, capture_output=True, timeout=600)
    except (OSError, subprocess.SubprocessError) as exc:
        raise AuditError("git %s failed: %s" % (" ".join(args), exc))
    if proc.returncode != 0:
        raise AuditError("git %s failed in %s: %s" % (" ".join(args), repo,
            proc.stderr.decode("utf-8", "replace").strip()[-300:]))
    return proc.stdout


def _out(repo, *args):
    return _git(repo, *args, data=b"").decode("utf-8", "surrogateescape")


def _split_lines(data):
    """LF-split lines, so counts, bounds and the read challenge agree."""
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    return lines


def _on_disk(root, rel):
    return Path(root).joinpath(*rel.split("/"))


def is_audit(meta):
    return isinstance(meta, dict) and meta.get("mode") == "code-audit"


def repo_state(repo):
    return {"head": _out(repo, "--no-optional-locks", "rev-parse", "HEAD").strip(),
            "porcelain": _out(repo, "--no-optional-locks", "status", "--porcelain",
                              "--untracked-files=all")}


def _ls_tree(repo, tree):
    entries = []
    for record in _git(repo, "ls-tree", "-r", "-z", "--full-tree", tree, data=b"").split(b"\0"):
        if not record:
            continue
        head, _, name = record.partition(b"\t")
        mode, kind, oid = head.decode("ascii").split(" ")
        rel = name.decode("utf-8", "surrogateescape")
        if rel.startswith("/") or any(p in ("", ".", "..") or p.lower() == ".git"
                                      for p in rel.split("/")):
            raise AuditError("unsafe tracked path %r" % rel)
        entries.append({"path": rel, "mode": mode, "type": kind, "oid": oid})
    if not entries:
        raise AuditError("the pinned tree %s tracks no files" % tree)
    return sorted(entries, key=lambda e: e["path"])


def pin_repo(repo, ref="HEAD", focus=(), board=None):
    """Resolve --repo/--ref/--focus or raise AuditError. Touches nothing."""
    if not Path(repo).expanduser().is_dir():
        raise AuditError("--repo %s is not a directory" % repo)
    real = os.path.realpath(str(Path(repo).expanduser()))
    if _out(real, "rev-parse", "--is-inside-work-tree").strip() != "true":
        raise AuditError("--repo %s is not a git worktree" % repo)
    top = os.path.realpath(_out(real, "rev-parse", "--show-toplevel").strip())
    where = os.path.realpath(str(board)) if board is not None else ""
    if where and (where + os.sep).startswith(top.rstrip(os.sep) + os.sep):
        raise AuditError("put the board outside the audited repository %s" % top)
    state = repo_state(top)
    if state["porcelain"].strip():
        raise AuditError("%s is dirty; a dirty worktree cannot be audited:"
                         "\n%s" % (top, state["porcelain"][:2000]))
    if not ref or ref.startswith("-"):
        raise AuditError("invalid --ref %r" % ref)
    commit = _out(top, "rev-parse", "--verify", ref + "^{commit}").strip()
    tree = _out(top, "rev-parse", "--verify", commit + "^{tree}").strip()
    if not (OBJECT_ID.match(commit) and OBJECT_ID.match(tree)):
        raise AuditError("cannot pin %r to a commit and tree" % ref)
    entries = _ls_tree(top, tree)
    paths, chosen = [e["path"] for e in entries], []
    for item in focus or ():
        norm = item.rstrip("/")
        if not norm or (norm not in paths and not any(p.startswith(norm + "/") for p in paths)):
            raise AuditError("--focus %s is not a file or directory in the pinned tree" % item)
        chosen.append(norm)
    return {"repo": top, "ref": ref, "commit": commit, "tree_sha": tree,
            "head_commit": state["head"], "focus": sorted(set(chosen)), "entries": entries}


def _blobs(repo, oids):
    """Blob bytes from `git cat-file --batch`, each checked against its id."""
    raw = _git(repo, "cat-file", "--batch", data=b"".join(o.encode() + b"\n" for o in oids))
    pos, out = 0, []
    for oid in oids:
        end = raw.index(b"\n", pos)
        header = raw[pos:end].split()
        if len(header) != 3 or header[0].decode() != oid or \
                header[1] != b"blob":
            raise AuditError("git cat-file returned %r for %s" % (raw[pos:end], oid))
        data = raw[end + 1:end + 1 + int(header[2])]
        algo = "sha1" if len(oid) == 40 else "sha256"
        if hashlib.new(algo, b"blob %d\0" % len(data) + data).hexdigest() != oid:
            raise AuditError("blob %s does not hash to its id" % oid)
        out.append(data)
        pos = end + 2 + len(data)
    return out


def _materialize(pin, snap):
    files, excluded, blobs = [], [], []
    for e in pin["entries"]:
        if e["mode"] == "160000":
            excluded.append({"path": e["path"], "reason": "git_submodule"})
        elif e["type"] == "blob" and e["mode"] in ("100644", "100755", "120000"):
            blobs.append(e)
        else:
            raise AuditError("unsupported tracked entry %s (mode %s)" % (e["path"], e["mode"]))
    for entry, data in zip(blobs, _blobs(pin["repo"], [e["oid"] for e in blobs])):
        rel = entry["path"]
        if entry["mode"] == "120000":
            # Never materialized, so nothing in the snapshot can point out.
            excluded.append({"path": rel, "reason": "symlink",
                             "target": data.decode("utf-8", "replace")})
            continue
        dest = _on_disk(snap, rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(str(dest), "xb") as out:
                out.write(data)
        except OSError as exc:
            raise AuditError("cannot materialize %s: %s (case-colliding "
                             "paths on this filesystem?)" % (rel, exc))
        executable = entry["mode"] == "100755"
        os.chmod(str(dest), 0o555 if executable else 0o444)
        binary = b"\0" in data[:BINARY_PROBE]
        focused = not pin["focus"] or any(
            rel == f or rel.startswith(f + "/") for f in pin["focus"])
        files.append({"path": rel, "sha256": sha256_bytes(data),
                      "bytes": len(data), "lines": len(_split_lines(data)),
                      "binary": binary, "in_scope": focused and not binary,
                      "executable": executable})
        if binary or not focused:
            excluded.append({"path": rel, "reason": "binary_file" if binary else "outside_focus"})
    return files, sorted(excluded, key=lambda x: x["path"])


def snapshot_problems(board, audit_meta=None):
    """Differences between board/snapshot and manifest.json (empty: same)."""
    manifest_path = Path(board) / "manifest.json"
    manifest = _read_json(manifest_path)
    if not isinstance(manifest, dict) or \
            not isinstance(manifest.get("files"), list):
        return ["manifest.json is missing or unreadable"]
    problems = []
    pinned = (audit_meta or {}).get("manifest_sha256")
    if pinned and sha256_file(manifest_path) != pinned:
        problems.append("manifest.json changed since board creation")
    expected = {f.get("path"): f.get("sha256") for f in manifest["files"] if isinstance(f, dict)}
    snap = Path(board) / "snapshot"
    if snap.is_symlink() or not snap.is_dir():
        return problems + ["snapshot/ is missing"]
    seen = {}
    for root, dirs, names in os.walk(str(snap)):
        for name in dirs + names:
            full = os.path.join(root, name)
            rel = Path(os.path.relpath(full, str(snap))).as_posix()
            mode = os.lstat(full).st_mode
            if stat.S_ISLNK(mode):
                problems.append("symlink appeared: %s" % rel)
            elif name in names and stat.S_ISREG(mode):
                seen[rel] = sha256_file(full)
            elif name in names:
                problems.append("non-regular file appeared: %s" % rel)
    problems += ["deleted: %s" % r for r in sorted(set(expected) - set(seen))]
    problems += ["added: %s" % r for r in sorted(set(seen) - set(expected))]
    problems += ["modified: %s" % r for r in sorted(set(seen) & set(expected))
                 if seen[r] != expected[r]]
    return problems


def _is_mark(char):
    """A Unicode mark (Mn, Mc, Me), including marks of combining class zero such as
    U+093E, U+FE0F and U+20DD, or any code point with a nonzero combining class."""
    return unicodedata.category(char).startswith("M") or unicodedata.combining(char) != 0


def _challenge_span(line, seed, short=False):
    """Zero-based [start, end) code-point slice of a long line, or None: at most
    CHALLENGE_MAX_CODE_POINTS wide, starting and ending on a non-space code point, with no
    mark at its start or just past its end, holding CHALLENGE_MIN_CHARS non-space code
    points (for a `short` pool line, as many as any slice can hold, up to that), so a
    padded line never yields a blank range. Any start may be used. A seeded window that
    fits inside the line comes first, so a dense line gets a full-width slice; otherwise
    the earliest qualifying start in the tail, whose slice holds every later start's.
    Linear in the line's length, in two streaming passes (count, then pick the seeded
    window) whose scratch memory is constant: no per-code-point list, no list of spans."""
    need, best, tail = CHALLENGE_MIN_CHARS, 0, None
    fitting = [0] * (need + 1)  # fitting[k]: fitting windows holding min(count, need) == k
    for start, end, count, fits in _candidate_spans(line):
        best = max(best, count)
        if fits:
            fitting[min(count, need)] += 1
        elif tail is None:
            tail = (start, end, count)
    if short:
        need = min(need, best)
    total = sum(fitting[need:])
    if total:
        pick = seed % total
        for start, end, count, fits in _candidate_spans(line):
            if fits and count >= need:
                if not pick:
                    return start, end
                pick -= 1
    # Tail starts share one end, so the first holds the most and is the widest.
    return tail[:2] if tail and tail[2] >= need else None


def _candidate_spans(line):
    """Yield (start, end, non-space count, fits) for every usable start, in order: `end`
    is the largest valid exclusive end at most CHALLENGE_MAX_CODE_POINTS past `start`,
    and `fits` says that whole window lies inside the line. Two pointers over the string
    itself, each code point classified at most twice; scratch memory is constant."""
    n, width = len(line), CHALLENGE_MAX_CODE_POINTS
    lead = dense_lead = dense_start = 0
    last_end, dense_end = -1, 0  # the largest valid end <= lead, and non-spaces before it
    for start in range(n):
        target = min(start + width, n)
        while lead < target:
            blank = line[lead].isspace()
            lead += 1
            dense_lead += not blank
            if not blank and (lead == n or not _is_mark(line[lead])):
                last_end, dense_end = lead, dense_lead
        blank = line[start].isspace()
        if not blank and last_end > start and not _is_mark(line[start]):
            yield start, last_end, dense_end - dense_start, start + width <= n
        dense_start += not blank


def choose_challenge(snap, files, board_id, tree_sha):
    """In-scope line seeded by sha256(board_id:tree_sha); keeps location, digest. A line
    longer than CHALLENGE_MAX_CODE_POINTS raw code points is asked as a seeded slice with
    explicit zero-based [start, end) code-point offsets, hashed exactly as UTF-8. Lines
    with CHALLENGE_MIN_CHARS non-space code points come first; shorter lines are used only
    when none of those yields a challenge."""
    key = "%s:%s" % (board_id, tree_sha)
    seed = int(sha256_bytes(key.encode()), 16)
    span_seed = int(sha256_bytes((key + ":span").encode()), 16)
    long_lines, short_lines = [], []
    for item in files:
        try:
            raw = _on_disk(snap, item["path"]).read_bytes() if item["in_scope"] else b""
        except OSError:
            continue
        for number, line in enumerate(raw.split(b"\n"), 1):
            try:
                line = line.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if line.strip():
                (long_lines if len(line.strip()) >= CHALLENGE_MIN_CHARS
                 else short_lines).append((item["path"], number, line))
    if not long_lines and not short_lines:
        raise AuditError("no non-empty text line in scope; a code-audit "
                         "board needs one to check that seats read files")
    # The seeded line, or the next one when a long line has no usable slice.
    for pool, short in ((long_lines, False), (short_lines, True)):
        for step in range(len(pool)):
            path, number, line = pool[(seed + step) % len(pool)]
            if len(line) <= CHALLENGE_MAX_CODE_POINTS:
                return {"path": path, "line": number,
                        "expected_sha256": sha256_bytes(line.strip().encode("utf-8"))}
            span = _challenge_span(line, span_seed, short)
            if span:
                return {"path": path, "line": number, "start": span[0], "end": span[1],
                        "expected_sha256": sha256_bytes(
                            line[span[0]:span[1]].encode("utf-8"))}
    raise AuditError("no in-scope text line yields a nontrivial read challenge")


def _offset(value):
    return isinstance(value, int) and not isinstance(value, bool)


def challenge_passed(challenge, answer):
    """A slice challenge (start/end present) needs exactly those code points; malformed
    coordinates fail and never fall back to the whole-line rule older boards keep."""
    if not isinstance(answer, str) or not isinstance(challenge, dict):
        return False
    if "start" in challenge or "end" in challenge:
        start, end = challenge.get("start"), challenge.get("end")
        if not (_offset(start) and _offset(end) and
                0 <= start < end <= start + CHALLENGE_MAX_CODE_POINTS) or \
                len(answer) != end - start:
            return False
    else:
        answer = answer.strip()
    try:
        data = answer.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate from a JSON escape
        return False
    return sha256_bytes(data) == challenge.get("expected_sha256")


def challenge_request(challenge):
    """What a packet asks of a seat for one challenge (never the text or its digest)."""
    if "start" in challenge or "end" in challenge:
        return ("only Unicode code points [%s, %s) of that line (zero-based offsets, end "
                "exclusive; code points, not bytes), copied verbatim with nothing added "
                "or trimmed" % (challenge.get("start"), challenge.get("end")))
    return "that whole line"


def render_manifest_md(manifest):
    scope = manifest["scope"]
    out = ["# Repository manifest\n", "repo `%s`, commit `%s`, tree `%s`" % (
        manifest["repo"], manifest["commit"], manifest["tree_sha"]),
        "scope %s %s: %d tracked files, %d in scope" % (
            scope["kind"], ", ".join(scope["focus"]), scope["files_total"],
            scope["files_in_scope"])]
    current = None
    for item in (f for f in manifest["files"] if f["in_scope"]):
        folder = posixpath.dirname(item["path"]) or "(root)"
        if folder != current:
            out.append("\n## %s" % folder)
            current = folder
        out.append("- `%s` (%d lines)" % (item["path"], item["lines"]))
    return "\n".join(out + ["\n## Excluded"] + ["- `%s`: %s" % (x["path"], x["reason"])
        for x in scope["excluded"]]) + "\n"


def write_manifest_md(path, manifest):
    # Tracked names decode with surrogateescape; render stray bytes, never crash.
    Path(path).write_bytes(render_manifest_md(manifest).encode("utf-8", "backslashreplace"))


def init_audit_board(board, board_id, pin):
    """Write snapshot/, manifest.json and repo-manifest.md; return the
    board.json fields for a code-audit board."""
    board, created = Path(board), []
    snap = board / "snapshot"
    if snap.exists():
        raise AuditError("%s already exists" % snap)
    snap.mkdir()
    try:
        files, excluded = _materialize(pin, snap)
        files.sort(key=lambda f: f["path"])
        scope = {"kind": "focused" if pin["focus"] else "full", "focus": list(pin["focus"]),
                 "files_total": len(pin["entries"]),
                 "files_in_scope": sum(1 for f in files if f["in_scope"]), "excluded": excluded}
        manifest = {"schema_version": SCHEMA_VERSION, "repo": pin["repo"],
                    "commit": pin["commit"], "tree_sha": pin["tree_sha"],
                    "scope": scope, "files": files}
        created.append(board / "manifest.json")
        _write_json(board / "manifest.json", manifest)
        problems = snapshot_problems(board)
        if problems:
            raise AuditError("snapshot does not match the pinned tree: %s"
                             % "; ".join(problems[:10]))
        challenge = choose_challenge(snap, files, board_id, pin["tree_sha"])
        created.append(board / "repo-manifest.md")
        write_manifest_md(created[-1], manifest)
    except BaseException:
        shutil.rmtree(str(snap), ignore_errors=True)
        for path in created:
            if path.exists():
                path.unlink()
        raise
    return {"mode": "code-audit", "audit": {
        "repo": pin["repo"], "ref": pin["ref"], "commit": pin["commit"],
        "tree_sha": pin["tree_sha"], "head_commit": pin["head_commit"],
        "scope": scope, "read_challenge": challenge,
        "manifest_sha256": sha256_file(board / "manifest.json")}}


def readable_routes(routes):
    """(routes that can read the snapshot, skipped notes)."""
    routes = routes or []
    return ([r for r in routes if r.get("harness") not in BLIND_HARNESSES],
            [{"harness": r.get("harness"), "reason": "cannot read local "
              "files as invoked; refused for code-audit"}
             for r in routes if r.get("harness") in BLIND_HARNESSES])


def verify_boundaries(board, meta, phase):
    """Check snapshot and live repo against the pin; record; raise on drift."""
    board, audit = Path(board), meta["audit"]
    problems = snapshot_problems(board, audit)
    try:
        state = repo_state(audit["repo"])
    except AuditError as exc:
        state = None
        problems.append("repo unreadable: %s" % exc)
    if state and state["porcelain"].strip():
        problems.append("repo worktree is dirty:\n%s" % state["porcelain"][:2000])
    if state and state["head"] != audit.get("head_commit"):
        problems.append("repo HEAD moved from pinned head %s to %s"
                        % (audit.get("head_commit"), state["head"]))
    path = board / "boundary-state.json"
    data = _read_json(path)
    data = data if isinstance(data, dict) else {}
    checks = data.get("checks") if isinstance(data.get("checks"), list) else []
    checks.append({"phase": phase, "at": _now(), "ok": not problems,
                   "head": state and state["head"], "problems": problems})
    _write_json(path, {"snapshot_verified": data.get(
        "snapshot_verified", True) is True and not problems, "checks": checks})
    if problems:
        found = _read_json(board / "boundary-violations.json")
        found = found if isinstance(found, list) else []
        found.append({"phase": phase, "at": _now(), "repo": state, "problems": problems})
        _write_json(board / "boundary-violations.json", found)
        raise AuditError("read-only boundary violated (%s):\n  %s\nThis is detection, "
            "not sandboxing; the audit verdict is now incomplete."
            % (phase, "\n  ".join(problems)))


def packet_values(board, meta):
    audit = meta["audit"]
    return {"snapshot": str(Path(board) / "snapshot"),
            "manifest": str(Path(board) / "repo-manifest.md"),
            "challenge_path": audit["read_challenge"]["path"],
            "challenge_line": str(audit["read_challenge"]["line"]),
            "challenge_request": challenge_request(audit["read_challenge"]),
            "commit": audit["commit"], "scope_kind": audit["scope"]["kind"],
            "focus": ", ".join(audit["scope"]["focus"]) or "(whole repository)"}


def seat_attachments(board):
    return [str(Path(board) / "repo-manifest.md"), str(Path(board) / "snapshot")]


def crux_view(cruxes):
    """Cruxes as seats see them: location, mechanism and impact folded into
    the statement; origin ids (which carry seat names) left out."""
    return [dict(crux, statement="\n".join([str(crux.get("statement", ""))] +
        ["%s: %s" % (label, crux[key]) for key, label in (
            ("location", "Location"), ("mechanism", "Mechanism"),
            ("result_impact", "Claimed result impact"))
         if _text(crux.get(key))])) for crux in cruxes]


def location_problem(location, index):
    if location in index:
        return ""
    match = LOCATION.match(location)
    entry = index.get(match.group("path")) if match else None
    if entry is None:
        return "location %r is not a file in the manifest" % location
    start = int(match.group("start") or 0)
    end = int(match.group("end") or start)
    if match.group("start") and not 1 <= start <= end <= entry["lines"]:
        return "location %r is outside the file's %d lines" % (location, entry["lines"])
    return ""


def finding_problems(finding, index):
    if not isinstance(finding, dict):
        return ["finding is not an object"]
    problems = ["missing %s" % key for key in FINDING_FIELDS if not _text(finding.get(key))]
    conf = finding.get("confidence")
    if isinstance(conf, bool) or not isinstance(conf, (int, float)) or \
            not 0 <= conf <= 100:
        problems.append("confidence is not a number from 0 to 100")
    if _text(finding.get("location")):
        problems += [p for p in [location_problem(finding["location"], index)] if p]
    return problems


REQUIRED_ROUND0 = ("round 0 post is", "failed the read challenge",
                   "inspected_scope", "uninspected_note", "checklist")


def _round0(board, meta, seat, folder):
    return seat_round0(board, seat, _index(board), meta["audit"]["read_challenge"],
                       folder)


def round_gaps(board, meta, k, seat, folder=None, round0=_round0):
    """Required evidence a seat's round-k post (or an attempt in folder)
    lacks: round-0 checks, or a valid stance on every crux of round k."""
    folder = Path(folder) if folder else Path(board) / ("r%d" % k)
    if k == 0:
        return [e for e in round0(board, meta, seat, folder)["errors"]
                if e.startswith(REQUIRED_ROUND0)]
    status, data = _post_status(folder, seat, "positions")
    if status != "answered":
        return ["round %d post is %s" % (k, status)]
    cruxes = (_read_json(Path(board) / ("r%d-cruxes.json" % k)) or {})
    cruxes = cruxes.get("cruxes") if isinstance(cruxes, dict) else None
    ids = [str(c["id"]) for c in cruxes if isinstance(c, dict) and _text(c.get("id"))] \
        if isinstance(cruxes, list) else []
    took = {str(p.get("crux")) for p in data["positions"] if isinstance(p, dict) and
            str(p.get("stance", "")).strip().lower() in STANCES}
    missing = [c for c in ids if c not in took] if ids else \
        ["(r%d-cruxes.json lists none)" % k]
    return ["round %d post takes no valid stance on crux %s" % (k, ", ".join(missing))] \
        if missing else []


def evidence_gaps(board, meta, upto, ratify=False, round0=_round0):
    """Required evidence missing from rounds 0..upto."""
    return ["%s: %s" % (seat, gap) for k in range(upto + 1)
            for seat in meta.get("seats") or []
            for gap in round_gaps(board, meta, k, seat, None, round0)]


def _raised(data, k):
    raw = data.get("findings" if k == "0" else "new_findings") \
        if isinstance(data, dict) else None
    return raw if isinstance(raw, list) else []


def _same(finding):
    return json.dumps({k: v for k, v in finding.items() if k != "id"} if
                      isinstance(finding, dict) else finding, sort_keys=True)


def unexamined(board, meta):
    """Findings any attempt (even failed, unbound or competing) or replaced
    legacy post wrote that its canonical post omits (literally, "id" aside),
    and unreadable posts: no verdict may be clean over them."""
    out = []
    for seat in meta.get("seats") or []:
        try:
            past = attempts.history(board, seat, unbound=True)
        except attempts.Refused as exc:
            past, out = [], out + ["%s: %s" % (seat, exc)]
        for stage, slot, folder in past:
            kind, k = stage.split(":")
            _, cmeta, _, cdata = attempts.read(attempts.stage_dir(board, stage), seat)
            bound = (cmeta or {}).get("reservation")
            if kind != "round" or slot is not None and isinstance(bound, dict) \
                    and bound.get("slot") == slot:
                continue
            have, where = {_same(f) for f in _raised(cdata, k)}, Path(folder).relative_to(board)
            data, problem = attempts.evidence(folder, seat)
            out += ["%s: %s holds %s, so it was never examined" % (seat, where, problem)
                    ] if problem else []
            out += ["%s: %s raised finding %s, which the canonical round %s post "
                    "omits, so it was never examined" % (
                        seat, where, f.get("id") if isinstance(f, dict) else f, k)
                    for f in _raised(data, k) if _same(f) not in have]
    return out


def _post_status(folder, seat, key):
    """(status, data) of one seat's post in a round or vote folder."""
    status, meta, _, data = attempts.read(folder, seat)
    if status != "answered":
        return status, meta
    if not isinstance(data, dict) or not isinstance(data.get(key), list):
        return "unparsed", meta
    return "answered", data


def seat_round0(board, seat, index, challenge, folder=None):
    """Validation of one seat's round-0 post."""
    folder = Path(folder) if folder else Path(board) / "r0"
    status, data = _post_status(folder, seat, "findings")
    meta = _read_json(folder / (seat + ".meta.json"))
    row = {"seat": seat, "status": status, "meta": meta if isinstance(meta, dict) else {},
           "read_challenge_passed": False, "covered": set(),
           "invalid_scope_paths": [], "findings": [], "errors": []}
    if status != "answered":
        row["errors"].append("round 0 post is %s" % status)
        return row
    row["read_challenge_passed"] = challenge_passed(challenge, data.get("read_challenge_line"))
    if not row["read_challenge_passed"]:
        row["errors"].append("failed the read challenge")
    scope = data.get("inspected_scope")
    if not isinstance(scope, list) or not scope:
        row["errors"].append("inspected_scope is empty or not a list")
    for item in scope if isinstance(scope, list) else []:
        name = item.rstrip("/") if isinstance(item, str) else ""
        matched = set() if not name else {item} if item in index else set(index) \
            if name == "." else {p for p in index if p.startswith(name + "/")}
        if matched:
            row["covered"] |= matched
        else:
            row["invalid_scope_paths"].append(str(item))
    if row["invalid_scope_paths"]:
        row["errors"].append("inspected_scope paths not in the manifest: %s"
                             % ", ".join(row["invalid_scope_paths"]))
    uncovered = sorted(p for p, f in index.items() if f.get("in_scope") and p not in row["covered"])
    if uncovered:
        row["errors"].append("inspected_scope omits %d in-scope file(s): %s"
                             % (len(uncovered), ", ".join(uncovered[:5])))
    note = data.get("uninspected_note")
    if note is not None and not (isinstance(note, str) and note.strip().rstrip(".").lower()
                                 in ("", "none", "n/a", "nil")):
        row["errors"].append("uninspected_note declares an omission: %s" % str(note)[:300])
    row["findings"], errors = _findings(data["findings"], seat + ":", index, 0)
    row["errors"] += errors
    return row


def _findings(raw, prefix, index, k):
    """(items, errors) for one post's findings raised in round k."""
    items, errors, ids = [], [], set()
    for number, finding in enumerate(raw, 1):
        fid = finding.get("id") if isinstance(finding, dict) else None
        name = fid if _text(fid) else "#%d" % number
        problems = finding_problems(finding, index) + (
            ["duplicate finding id"] if name in ids else [])
        ids.add(name)
        items.append({"origin": prefix + name, "round": k,
                      "finding": finding if isinstance(finding, dict) else {}})
        errors += ["finding %s: %s" % (name, p) for p in problems]
    return items, errors


def _index(board):
    manifest = _read_json(Path(board) / "manifest.json") or {}
    return {f["path"]: f for f in manifest.get("files") or []
            if isinstance(f, dict) and isinstance(f.get("path"), str)}


def round0_report(board, meta):
    index = _index(board)
    return [seat_round0(board, seat, index, meta["audit"]["read_challenge"])
            for seat in meta.get("seats") or []]


def all_findings(board, meta, rows, rounds):
    """({origin: item}, errors): round 0 plus each round k's new_findings."""
    index, errors = _index(board), []
    found = {item["origin"]: item for row in rows for item in row["findings"]}
    for k, seat in [(k, s) for k in rounds for s in meta.get("seats") or []]:
        status, data = _post_status(Path(board) / ("r%d" % k), seat, "positions")
        raw = data.get("new_findings", []) if status == "answered" else []
        items, errs = _findings(raw if isinstance(raw, list) else [None],  # one bad entry
                                "r%d:%s:" % (k, seat), index, k)
        errors += ["%s: round %d %s" % (seat, k, e) for e in errs]
        found.update((item["origin"], item) for item in items)
    return found, errors


def _crux_files(board):
    """Round numbers m >= 1 that have an r<m>-cruxes.json."""
    return sorted(int(n) for n in (p.name[1:-12] for p in Path(board).glob("r*-cruxes.json"))
                  if n.isdigit() and int(n) >= 1)


def print_round0_digest(board, meta):
    rows, seats = round0_report(board, meta), meta.get("seats") or []
    reasons = ["%d seats; the fast path needs at least %d" % (
        len(seats), MIN_SEATS)] if len(seats) < MIN_SEATS else []
    reasons += ["%s: %s" % (r["seat"], "; ".join(r["errors"])) if r["errors"] else
                "%s reported %d findings" % (r["seat"], len(r["findings"]))
                for r in rows if r["errors"] or r["findings"]]
    print("# Round 0 code-audit digest (moderator only: real names)\n")
    for row in rows:
        print("- %s: %s, read challenge %s, %d scope files, %d invalid, %d findings" % (
            row["seat"], row["status"], "pass" if row["read_challenge_passed"] else "FAIL",
            len(row["covered"]), len(row["invalid_scope_paths"]), len(row["findings"])))
        for err in row["errors"]:
            print("  INVALID: %s" % err)
    print("\n## Candidate findings\n")
    for item in [i for row in rows for i in row["findings"]]:
        print("- **%s** %s" % (item["origin"], json.dumps(item["finding"], indent=2)))
    if not reasons:
        print("\nFAST_PATH_ELIGIBLE: all %d seats passed the read challenge, covered "
              "the scope and found nothing; skip to statement.md + ratify." % len(rows))
        return
    print("\nFAST_PATH_NOT_ELIGIBLE:\n%s\n\nnext: write %s (see SKILL.md)" % (
        "\n".join("- " + r for r in reasons), Path(board) / "r1-cruxes.json"))


def _voted_rounds(board):
    return sorted(int(p.name[1:]) for p in Path(board).glob("r*")
                  if p.is_dir() and p.name[1:].isdigit() and
                  int(p.name[1:]) >= 1 and any(p.glob("*.meta.json")))


def _crux_votes(board, k, seats, cid):
    votes, backed = {s: [] for s in STANCES}, {}
    for seat in seats:
        status, data = _post_status(Path(board) / ("r%d" % k), seat, "positions")
        mine = [p for p in data.get("positions") or []
                if isinstance(p, dict) and str(p.get("crux")) == cid] \
            if status == "answered" else []
        if mine:
            stance = str(mine[-1].get("stance", "")).strip().lower()
            votes[stance if stance in STANCES else "uncertain"].append(seat)
            backed[seat] = bool(_text(mine[-1].get("counter_evidence")))
    return votes, backed


def disposition(votes, backed, n):
    need = max(1, math.ceil(0.75 * n))
    agree, disagree = len(votes["agree"]), len(votes["disagree"])
    if agree >= need:
        return "confirmed", "panel_confirmed_%d_of_%d" % (agree, n)
    if disagree >= need and all(backed.get(s) for s in votes["disagree"]):
        return "dismissed", "panel_dismissed_%d_of_%d" % (disagree, n)
    if disagree >= need:
        return "disputed", "dismissal_without_counter_evidence_%d_of_%d" % (disagree, n)
    return "disputed", "panel_split_%d_agree_%d_disagree_%d_uncertain_of_%d" \
        % (agree, disagree, len(votes["uncertain"]), n)


def _bug(cid, origins, crux, findings, votes, why):
    first = next((findings[o]["finding"] for o in origins), {})
    field = {k: _text(crux.get(k)) or _text(first.get(k)) or "(not stated)"
             for k in ("location", "mechanism", "result_impact")}
    return dict({"crux_id": cid, "origin_finding_ids": origins}, **field,
                votes=votes, disposition_reason=why)


def _ratification(board, seats):
    folder = Path(board) / "votes"
    passes = sorted(int(p.name[1:]) for p in folder.glob("p*")
                    if p.is_dir() and p.name[1:].isdigit())
    if not passes:
        return {"pass": None, "ratified": False, "votes": {}}
    votes = {}
    for seat in seats:  # as in cmd_tally: silence is not consent
        status, _, _, data = attempts.read(folder / ("p%d" % passes[-1]), seat)
        vote = data.get("vote") if isinstance(data, dict) else None
        votes[seat] = status if status in ("missing", "failed") else (
            vote if isinstance(vote, str) else "unparsed")
    ratified = bool(seats) and all(v in GOOD_VOTES for v in votes.values())
    return {"pass": passes[-1], "votes": votes, "ratified": ratified}


def _derived_files(board, seats, rounds, ratification):
    names = ["board.json", "roster.json", "manifest.json", "boundary-state.json",
             "boundary-violations.json"] + ["r%d-cruxes.json" % m for m in _crux_files(board)]
    folders = ["r%d" % k for k in [0] + rounds]
    if ratification["pass"] is not None:
        folders.append("votes/p%d" % ratification["pass"])
    names += ["%s/%s%s" % (d, s, ext) for d in folders for s in seats
              for ext in (".json", ".meta.json")]
    return {name: sha256_file(Path(board) / name)
            for name in sorted(set(names)) if (Path(board) / name).is_file()}


def compute_verdict(board):
    """audit-verdict.json content, from board files alone."""
    board = Path(board).expanduser().resolve()
    meta = _read_json(board / "board.json")
    if not is_audit(meta):
        raise AuditError("%s is not a code-audit board" % board)
    audit, seats = meta["audit"], list(meta.get("seats") or [])
    roster = (_read_json(board / "roster.json") or {}).get("seats") or {}
    reasons = ["board has %d seats; a complete audit needs at least %d" % (
        len(seats), MIN_SEATS)] if len(seats) < MIN_SEATS else []
    rounds = _voted_rounds(board)
    ratification = _ratification(board, seats)
    problems = snapshot_problems(board, audit)
    state = _read_json(board / "boundary-state.json")
    state = state if isinstance(state, dict) else {}
    if _read_json(board / "boundary-violations.json") or \
            state.get("snapshot_verified") is False:
        problems.append("boundary violation recorded")
    # Each phase needs a passing post check; ratification must follow them all.
    passed = {c.get("phase"): i for i, c in enumerate(state.get("checks") or [])
              if isinstance(c, dict) and c.get("ok") is True}
    phases = ["round %d" % k for k in [0] + rounds]
    if ratification["pass"] is not None:
        phases.append("ratification pass %d" % ratification["pass"])
    problems += ["no passing boundary check after %s" % p for p in phases
                 if p + " post" not in passed]
    rat = passed.get("ratification pass %s post" % ratification["pass"], float("inf"))
    late = [k for k in [0] + rounds if passed.get("round %d post" % k, -1) > rat]
    ratification["ratified"] &= not late
    if problems:
        reasons.append("snapshot not verified: %s" % "; ".join(problems[:5]))
    rows = round0_report(board, meta)
    for row in rows:
        reasons += ["%s: %s" % (row["seat"], e) for e in row["errors"]]
    findings, errors = all_findings(board, meta, rows, rounds)
    reasons += errors + unexamined(board, meta)
    if findings and not rounds:
        reasons.append("round 0 reported %d findings but no "
                       "cross-examination round ran" % len(findings))
    for seat in seats if rounds else []:
        status, _ = _post_status(board / ("r%d" % rounds[-1]), seat, "positions")
        if status != "answered":
            reasons.append("%s: round %d post is %s" % (seat, rounds[-1], status))
    # crux id -> (latest voted round, crux); only a panel vote disposes of a finding.
    latest = {}
    for m in _crux_files(board):
        data = _read_json(board / ("r%d-cruxes.json" % m))
        cruxes = data.get("cruxes") if isinstance(data, dict) else None
        cruxes = cruxes if isinstance(cruxes, list) and m in rounds else []
        latest.update((c["id"], (m, c)) for c in cruxes
                      if isinstance(c, dict) and _text(c.get("id")))
    buckets = {"confirmed": [], "disputed": [], "dismissed": []}
    accounted = set()
    for cid, (k, crux) in latest.items():
        cited = crux.get("origin_finding_ids")
        cited = [str(o) for o in cited] if isinstance(cited, list) else []
        # A crux voted in round k can only weigh findings raised before k.
        origins = [o for o in cited if o in findings and findings[o]["round"] < k]
        if not cited:
            reasons.append("crux %s cites no finding" % cid)
        if len(origins) < len(cited):
            reasons.append("crux %s cites unknown findings: %s" % (
                cid, ", ".join(o for o in cited if o not in origins)))
        accounted.update(origins)
        if origins:
            votes, backed = _crux_votes(board, k, seats, cid)
            bucket, why = disposition(votes, backed, len(seats))
            buckets[bucket].append(_bug(cid, origins, crux, findings, votes, why))
    reasons += ["finding %s is in no voted crux" % origin
                for origin in sorted(set(findings) - accounted)]
    if ratification["pass"] is None:
        reasons.append(RATIFY_TAG + "no ratification pass")
    reasons += ["%spass %d: %s is %s" % (RATIFY_TAG, ratification["pass"], seat, vote)
                for seat, vote in ratification["votes"].items() if vote not in GOOD_VOTES]
    reasons += ["%spass %s predates round %d" % (RATIFY_TAG, ratification["pass"], k) for k in late]
    status = "incomplete" if reasons else "critical_bugs_found" \
        if buckets["confirmed"] else "unresolved_dispute" \
        if buckets["disputed"] else "clean"
    scope = audit["scope"]
    note = ("'clean' (%d seats, no confirmed or disputed finding) is not proof of no bugs; "
            "reproduce confirmed bugs before fixing." % len(seats))
    if scope["kind"] == "focused":
        note += " Focused on %s: not a whole-codebase audit." % ", ".join(scope["focus"])
    return {
        "schema_version": SCHEMA_VERSION, "board_id": meta.get("id"), "repo": audit["repo"],
        "commit": audit["commit"], "tree_sha": audit["tree_sha"],
        "snapshot_verified": not problems, "scope": scope,
        "roster": [{
            "seat": row["seat"],
            "model": (roster.get(row["seat"]) or {}).get("model") or
            row["meta"].get("model") or "unknown",
            "harness": row["meta"].get("harness") or "none", "status": row["status"],
            "read_challenge_passed": row["read_challenge_passed"],
            "inspected_files_count": len(row["covered"]),
            "invalid_scope_paths": row["invalid_scope_paths"]} for row in rows],
        "status": status, "incomplete_reasons": reasons,
        "confirmed_bugs": buckets["confirmed"], "disputed_bugs": buckets["disputed"],
        "dismissed_bugs": buckets["dismissed"], "ratification": ratification,
        "derived_from": _derived_files(board, seats, rounds, ratification), "scope_note": note}


def _bug_errors(where, bug):
    bug = bug if isinstance(bug, dict) else {}
    votes, origins = bug.get("votes"), bug.get("origin_finding_ids")
    return ["%s: %s is missing or empty" % (where, key) for key in (
        "crux_id", "location", "mechanism", "result_impact",
        "disposition_reason") if not _text(bug.get(key))] + [
        "%s: origin_finding_ids must be a non-empty list" % where
        for ok in [isinstance(origins, list) and origins and
                   all(_text(o) for o in origins)] if not ok] + [
        "%s: votes must list agree, disagree and uncertain" % where
        for ok in [isinstance(votes, dict) and set(votes) == set(STANCES)
                   and all(isinstance(x, list) for x in votes.values())] if not ok]


def _is_row(row):
    return isinstance(row, dict) and _text(row.get("seat")) and \
        row.get("status") in SEAT_STATUSES and all(isinstance(row.get(k), t) for k, t in (
                ("read_challenge_passed", bool), ("model", str),
                ("inspected_files_count", int), ("harness", str), ("invalid_scope_paths", list)))


def validate_verdict(verdict, board_dir=None):
    """Errors in an audit verdict (empty list: valid)."""
    v = verdict if isinstance(verdict, dict) else {}
    scope = v.get("scope") if isinstance(v.get("scope"), dict) else {}
    roster = v.get("roster") if isinstance(v.get("roster"), list) else None
    seats = [r["seat"] for r in roster or [] if _is_row(r)]
    status, reasons = v.get("status"), v.get("incomplete_reasons")
    lists = {k: v.get(k) if isinstance(v.get(k), list) else None
             for k in ("confirmed_bugs", "disputed_bugs", "dismissed_bugs")}
    rat = v.get("ratification")
    rat_ok = isinstance(rat, dict) and isinstance(rat.get("ratified"), bool) \
        and isinstance(rat.get("votes"), dict) and (
            rat.get("pass") is None or isinstance(rat.get("pass"), int))
    ratified = rat_ok and rat["ratified"]
    derived = v.get("derived_from")
    derived_ok = isinstance(derived, dict) and all(
        isinstance(h, str) and SHA256_HEX.match(h) for h in derived.values()
    ) and {"board.json", "manifest.json"} <= set(derived)
    excluded, focus = scope.get("excluded"), scope.get("focus")
    total, inside = scope.get("files_total"), scope.get("files_in_scope")
    complete = status in STATUSES[1:]
    found = lists["confirmed_bugs"] or lists["disputed_bugs"]
    checks = [(isinstance(verdict, dict), "verdict is not an object"),
        (v.get("schema_version") == SCHEMA_VERSION, "schema_version must be 1"),
        (_text(v.get("board_id")), "board_id is missing"),
        (_text(v.get("repo")) and os.path.isabs(v["repo"]), "repo must be an absolute path"),
        (all(isinstance(v.get(k), str) and OBJECT_ID.match(v[k]) for k in ("commit", "tree_sha")),
         "commit and tree_sha must be full hex object ids"),
        (isinstance(v.get("snapshot_verified"), bool), "snapshot_verified must be a boolean"),
        (scope.get("kind") in ("full", "focused") and isinstance(focus, list)
         and (scope["kind"] == "focused") == bool(focus),
         "scope.kind is full, or focused with a non-empty focus"),
        (isinstance(excluded, list) and all(isinstance(x, dict) and _text(x.get("path")) and
            x.get("reason") in EXCLUDE_REASONS for x in excluded),
         "scope.excluded entries need a path and a known reason"),
        (isinstance(total, int) and isinstance(inside, int) and
         0 <= inside <= total, "scope file counts are invalid"),
        (roster is not None and len(seats) == len(roster) ==
         len(set(seats)), "roster rows are malformed or repeat a seat"),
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
        (not complete or len(seats) >= MIN_SEATS and all(
            r["status"] == "answered" and r["read_challenge_passed"] and
            r["inspected_files_count"] and not r["invalid_scope_paths"]
            for r in roster or [] if _is_row(r)),
         "%s needs %d+ seats that all answered, passed the read challenge and covered "
         "scope" % (status, MIN_SEATS)),
        (status != "critical_bugs_found" or lists["confirmed_bugs"],
         "critical_bugs_found needs a confirmed bug"),
        (status != "unresolved_dispute" or lists["disputed_bugs"] and not lists["confirmed_bugs"],
         "unresolved_dispute needs disputed and no confirmed bugs"),
        (status != "clean" or not found, "clean cannot carry confirmed or disputed bugs"),
        (derived_ok, "derived_from must hash board.json, manifest.json and other inputs"),
        (_text(v.get("scope_note")), "scope_note is missing")]
    errors = [message for ok, message in checks if not ok]
    lists = {k: x or [] for k, x in lists.items()}
    errors += [e for k, items in lists.items() for i, bug in enumerate(items)
               for e in _bug_errors("%s[%d]" % (k, i), bug)]
    if board_dir is not None and isinstance(verdict, dict):
        errors += _board_errors(Path(board_dir), v, derived if derived_ok else {}, lists)
    return errors


def _board_errors(board, v, derived, lists):
    root = os.path.realpath(str(board))
    errors = []
    for name, digest in sorted(derived.items()):
        path = os.path.realpath(os.path.join(root, name))
        errors += ["derived_from %s %s" % (name, why) for why in [
            "escapes the board" if not path.startswith(root + os.sep) else
            "is missing" if not os.path.isfile(path) else
            "changed since the verdict" if sha256_file(path) != digest else ""] if why]
    meta = _read_json(board / "board.json")
    if not is_audit(meta):
        return errors + ["board is not a code-audit board"]
    if (meta.get("id"), meta["audit"].get("commit"), meta["audit"].get("tree_sha")) != (
                v.get("board_id"), v.get("commit"), v.get("tree_sha")):
        errors.append("board_id, commit or tree_sha differs from board.json")
    known = all_findings(board, meta, round0_report(board, meta), _voted_rounds(board))[0]
    return errors + ["%s cites %s, which no post reports" % (k, o)
                     for k, items in lists.items() for bug in items if isinstance(bug, dict)
                     for o in bug.get("origin_finding_ids") or [] if o not in known]


def verify_verdict(board, verdict):
    """validate_verdict against the board, plus an exact recomputation."""
    errors = validate_verdict(verdict, board_dir=board)
    if not errors and compute_verdict(board) != verdict:
        errors.append("verdict differs from a fresh recomputation")
    return errors


def write_verdict(board, out=None):
    verdict = compute_verdict(board)
    path = Path(out) if out else Path(board) / VERDICT_NAME
    _write_json(path, verdict)
    return verdict, validate_verdict(verdict), path


def summary(verdict):
    return "audit verdict: %s (%s)%s" % (verdict["status"], ", ".join(
        "%s %d" % (k, len(verdict[k + "_bugs"]))
        for k in ("confirmed", "disputed", "dismissed")), "".join(
        "\n  incomplete: " + r for r in verdict["incomplete_reasons"]))


def dispositions_text(board):
    """The computed dispositions, for the ratification packet."""
    verdict = compute_verdict(board)
    out = ["- %s %s at `%s`: %s (%s)" % (key, bug["crux_id"], bug["location"],
                                         bug["mechanism"], bug["disposition_reason"])
           for key in ("confirmed", "disputed", "dismissed") for bug in verdict[key + "_bugs"]]
    return "\n".join(out or ["- No candidate findings."])
