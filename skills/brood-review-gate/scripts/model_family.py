"""Model families and the per-project resolution snapshot. No network.

A seat in reviewers.json or agents.json may declare a `family`: a literal
vendor, prefix and suffix around a version `N` or `N<sep>M`, plus `major`, the
owner's ceiling. `resolve_models.py` lists a provider's catalog, picks the
greatest same-major point release above the shipped pin, probes it, and writes
one snapshot per project under the state home. Readers (review.py, and
swarm.py by file; committee.py keeps the pins) apply a snapshot only when it matches the
project and the exact bytes of the installed routing config, and only after
re-checking each entry. See docs/plan-model-resolution.md.

This module is imported by swarm.py, so it must stay free of network code and
must never import review.py or committee.py.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

SCHEMA = 1
STATE_SUBDIR = "routing"
LISTINGS = ("openai", "openrouter", "anthropic")
PASEO_PREFIX = "paseo:"
FAMILY_FIELDS = ("listing", "vendor", "prefix", "separator", "suffix", "major",
                 "named_version", "any_major")


class FamilyError(ValueError):
    """A family declaration that cannot be used."""


def split_id(model_id):
    """(vendor path, name): split once at the last "/"; no "/" means no vendor."""
    vendor, slash, name = model_id.rpartition("/")
    return (vendor if slash else ""), name


def check_family(family):
    """Validate a family declaration; return it, or raise FamilyError."""
    if not isinstance(family, dict):
        raise FamilyError("family must be an object")
    for field in family:
        if field not in FAMILY_FIELDS:
            raise FamilyError("unknown family field %r" % (field,))
    listing = family.get("listing")
    if not (listing in LISTINGS or (isinstance(listing, str)
                                    and listing.startswith(PASEO_PREFIX)
                                    and len(listing) > len(PASEO_PREFIX))):
        raise FamilyError("family.listing must be openai, openrouter, anthropic or "
                          "paseo:<provider>, got %r" % (listing,))
    for field in ("vendor", "prefix", "suffix"):
        if not isinstance(family.get(field, ""), str):
            raise FamilyError("family.%s must be a string" % field)
    if not family.get("prefix"):
        raise FamilyError("family.prefix must be a non-empty string")
    if family.get("separator", ".") not in (".", "-"):
        raise FamilyError("family.separator must be \".\" or \"-\"")
    major = family.get("major")
    if not (isinstance(major, int) and not isinstance(major, bool) and major >= 0):
        raise FamilyError("family.major must be a non-negative integer")
    if "named_version" in family:
        named = family["named_version"]
        if (not isinstance(named, str)
                or re.fullmatch(r"[a-z][a-z0-9-]*", named) is None or major != 0):
            raise FamilyError("family.named_version must be a lowercase name "
                              "with family.major 0 (exact pin only)")
    if "any_major" in family:
        if not isinstance(family["any_major"], bool):
            raise FamilyError("family.any_major must be a boolean")
        if "named_version" in family:
            raise FamilyError("family.any_major cannot be combined with "
                              "family.named_version")
    return family


def version_of(model_id, family):
    """(major, minor) when model_id is in the family, else None.

    In the family means: vendor path equals family.vendor exactly, and the
    name is exactly prefix + digits [+ separator + digits] + suffix. Nothing
    else is accepted. A hyphen separator and empty suffix can read a four-digit
    date after a major as a minor version; the grammar does not distinguish
    dates. An optional named_version admits only that exact core at the
    sentinel version (0, 0); it never selects numeric or named upgrades.
    """
    # A leading or trailing "/" would leave an empty vendor or name; any other
    # malformed path leaves a vendor that equals no family's.
    if not isinstance(model_id, str) or model_id != model_id.strip("/"):
        return None
    vendor, name = split_id(model_id)
    if vendor != family.get("vendor", ""):
        return None
    prefix, suffix = family["prefix"], family.get("suffix", "")
    if not (name.startswith(prefix) and name.endswith(suffix)
            and len(name) > len(prefix) + len(suffix)):
        return None
    core = name[len(prefix):len(name) - len(suffix)]
    if "named_version" in family:
        return (0, 0) if core == family["named_version"] else None
    sep = re.escape(family.get("separator", "."))
    # Bounded digit runs: an unbounded run from an external id would reach
    # int()'s digit limit on newer Pythons.
    match = re.fullmatch(r"([0-9]{1,6})(?:%s([0-9]{1,6}))?" % sep, core)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2) or 0)


def select(listed_ids, family, pinned):
    """Choose from a catalog. Returns (chosen or None, newer-generation ids).

    Candidates are listed ids in the family whose version is above the pin's
    and whose major equals family.major (or is at least family.major when
    family.any_major is true). The greatest is chosen. When any_major is false
    (the default), an id with a greater major is reported, never chosen:
    raising the ceiling is a reviewed config change.
    """
    check_family(family)
    floor = version_of(pinned, family)
    if floor is None:
        raise FamilyError("pinned model %r is not in its own family" % pinned)
    major = family["major"]
    any_major = bool(family.get("any_major", False))
    same, newer = [], []
    for model_id in listed_ids:
        version = version_of(model_id, family)
        if version is None:
            continue
        if any_major:
            if version[0] >= major and version > floor:
                same.append((version, model_id))
        elif version[0] == major and version > floor:
            same.append((version, model_id))
        elif version[0] > major:
            newer.append(model_id)
    same.sort()
    return (same[-1][1] if same else None), sorted(set(newer))


def candidates(listed_ids, family, pinned):
    """Return (snapshots, cross_variant) catalog ids for operator review only.

    Four digits carry no year: sorting is lexical, never a recency ranking.
    Only nonmembers of the family are reported, so selection cannot adopt them.
    """
    if "named_version" in family:
        return [], []
    dated = re.compile(re.escape(pinned) + r"-[0-9]{4}")
    sep = re.escape(family.get("separator", "."))
    # Keep the longest numeric parse; a separator-led variant is still valid.
    numeric = re.compile(r"([0-9]{1,6})(?:%s([0-9]{1,6}))?"
                         r"(?![0-9]|%s[0-9])(.*)" % (sep, sep))
    snapshots, cross_variant = set(), set()
    for model_id in listed_ids:
        if not isinstance(model_id, str) or model_id == pinned or ":" in model_id:
            continue
        if version_of(model_id, family) is not None:
            continue
        if dated.fullmatch(model_id):
            snapshots.add(model_id)
        vendor, name = split_id(model_id)
        if (vendor != family.get("vendor", "")
                or model_id != model_id.strip("/")
                or not name.startswith(family["prefix"])):
            continue
        match = numeric.fullmatch(name[len(family["prefix"]):])
        if (match and int(match.group(1)) > family["major"]
                and match.group(3) != family.get("suffix", "")):
            cross_variant.add(model_id)
    return sorted(snapshots), sorted(cross_variant)


def file_sha256(path):
    """Digest of a file's exact bytes, or None when it does not exist."""
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def config_digests(reviewers_path, agents_path):
    return {"reviewers.json": file_sha256(reviewers_path),
            "agents.json": file_sha256(agents_path)}


def project_key(project_dir):
    resolved = os.path.realpath(str(project_dir))
    return hashlib.sha256(resolved.encode("utf-8", "surrogateescape")).hexdigest()


def git_toplevel(start):
    """The Git work tree containing start, or None.

    Git answers first, so a work tree configured through GIT_DIR and
    GIT_WORK_TREE, or any other layout git itself recognises, counts. Only
    when git cannot answer does the nearest ancestor holding .git decide.
    """
    here = Path(os.path.realpath(str(start)))
    try:
        done = subprocess.run(["git", "-C", str(here), "rev-parse",
                               "--show-toplevel"], capture_output=True,
                              timeout=15)
        # Bytes, decoded the way the OS decodes paths, with exactly git's one
        # trailing newline removed: no text-mode translation and no
        # stripping, so any valid POSIX path survives unchanged (never
        # normalise a value about to be decided with).
        out = done.stdout
        top = os.fsdecode(out[:-1] if out.endswith(b"\n") else out)
        if done.returncode == 0 and top:
            return Path(os.path.realpath(top))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    for candidate in (here,) + tuple(here.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def state_home():
    """The review gate's state home: absolute XDG_STATE_HOME or ~/.local/state."""
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg and os.path.isabs(os.path.expanduser(xdg)):
        return Path(os.path.abspath(os.path.expanduser(xdg)))
    return Path.home() / ".local" / "state"


def gate_state_dir(base):
    """review_ledger.gate_state_dir's selection (tests/test_brood_state_dirs.py)."""
    new, legacy = Path(base) / "brood-review-gate", Path(base) / "hanig-review-gate"
    if not os.path.lexists(str(new)) and os.path.lexists(str(legacy)):
        return legacy
    return new


def snapshot_dir():
    return gate_state_dir(state_home()) / STATE_SUBDIR


def ensure_snapshot_dir():
    """Create the routing state directory, owner-only, and return it."""
    target = snapshot_dir()
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(str(target), 0o700)
    return target


def snapshot_path(project_dir):
    return snapshot_dir() / (project_key(project_dir) + ".json")


def _inside(path, root):
    try:
        Path(os.path.realpath(str(path))).relative_to(os.path.realpath(str(root)))
        return True
    except ValueError:
        return False


def check_state_location(project_dir):
    """Raise unless the routing state dir lies outside the project and its worktree.

    Called before anything is created there, canary directory included.
    """
    project = Path(os.path.realpath(str(project_dir)))
    top = git_toplevel(project) or project
    target = snapshot_dir()
    if _inside(target, top) or _inside(target, project):
        raise OSError("routing state %s would sit inside project %s; set "
                      "XDG_STATE_HOME outside it" % (target, top))
    return target


def write_snapshot(project_dir, snapshot):
    """Write atomically under the state home; refuse a path inside the project."""
    check_state_location(project_dir)
    target = snapshot_path(project_dir)
    ensure_snapshot_dir()
    handle, tmp = tempfile.mkstemp(prefix=".snapshot-", dir=str(target.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(snapshot, out, indent=1, sort_keys=True)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, str(target))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target


def _setting(legacy_name, default=None):
    """BROOD_<X> when set non-blank, else the legacy HANIG_<X> (rename shim)."""
    primary = os.environ.get("BROOD_" + legacy_name[len("HANIG_"):])
    return primary if (primary or "").strip() else os.environ.get(legacy_name, default)


def find_snapshot(start=None):
    """Nearest snapshot for start or a parent, up to the Git top-level.

    Returns (path, parsed snapshot, project dir) or (None, None, None). An
    unreadable or malformed file is treated as absent: readers fall back to
    the pins.
    """
    if _setting("HANIG_ROUTING_SNAPSHOTS") == "off":
        return None, None, None
    here = Path(os.path.realpath(str(start or os.getcwd())))
    top = git_toplevel(here)
    chain = [here]
    for parent in here.parents:
        if top is not None and not _inside(parent, top):
            break
        chain.append(parent)
    for candidate in chain:
        path = snapshot_path(candidate)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            # The nearest snapshot decides. An unreadable one means the pins,
            # never an ancestor project's snapshot.
            print("routing: snapshot %s is unreadable, using the pins: %s: %s"
                  % (path, type(exc).__name__, exc), file=sys.stderr)
            return None, None, None
        if isinstance(data, dict):
            return path, data, candidate
        print("routing: snapshot %s is not an object, using the pins" % path,
              file=sys.stderr)
        return None, None, None
    return None, None, None


def _snapshot_matches(data, project_dir, digests):
    return (isinstance(data, dict) and data.get("schema") == SCHEMA
            and data.get("project_key") == project_key(project_dir)
            and data.get("config_sha256") == digests)


def reviewer_override(seat, entry):
    """The (model, record) a snapshot entry may set on a reviewer seat, or None.

    Every check is against the LIVE seat, so an entry cannot raise the major,
    go below the pin, leave the family, or carry a record that names another
    model, provider, cap or effort.
    """
    family = seat.get("family")
    if not isinstance(entry, dict) or not isinstance(family, dict):
        return None
    try:
        check_family(family)
    except FamilyError:
        return None
    model, record = entry.get("model"), entry.get("record")
    version = version_of(model, family)
    floor = version_of(seat.get("model"), family)
    if version is None or floor is None or floor[0] != family["major"]:
        return None
    any_major = bool(family.get("any_major", False))
    if (version[0] < family["major"] if any_major else version[0] != family["major"]) or version <= floor:
        return None
    if not isinstance(record, dict):
        return None
    expected = {"model": model, "provider": seat.get("provider"),
                "max_output_tokens": seat.get("max_output_tokens"),
                "outcome": "completed"}
    if any(record.get(key) != value for key, value in expected.items()):
        return None
    if record.get("effort") != seat.get("effort"):
        return None
    tokens = record.get("output_tokens")
    if not (isinstance(tokens, int) and not isinstance(tokens, bool) and tokens > 0):
        return None
    return model, record


def apply_to_reviewers(reviewers, digests, start=None):
    """Return (reviewers with valid snapshot entries applied, notes).

    Seats keep their pins unless a matching snapshot holds a valid entry for
    them. Each applied seat gains `_resolved_from` naming its pin.
    """
    path, data, project = find_snapshot(start)
    if data is None:
        return reviewers, []
    if not _snapshot_matches(data, project, digests):
        return reviewers, ["routing snapshot %s ignored: it does not match this "
                           "project and the installed routing config" % path]
    entries = data.get("reviewers") if isinstance(data.get("reviewers"), dict) else {}
    out, notes = [], []
    for seat in reviewers:
        override = reviewer_override(seat, entries.get(seat.get("name")))
        if override is None:
            if seat.get("name") in entries:
                notes.append("routing snapshot entry for %s ignored: it fails "
                             "the family, major, pin or probe checks"
                             % seat.get("name"))
            out.append(seat)
            continue
        model, record = override
        out.append(dict(seat, model=model, _max_output_tokens_accepted=record,
                        _resolved_from=seat["model"],
                        _pinned_accepted=seat.get("_max_output_tokens_accepted")))
    return out, notes


def agent_thinking(default, thinking_table, provider):
    """Thinking id a code-agent provider runs at: its own table entry, else the
    pinned provider's, else default.thinking. Resolver, reader and swarm.py
    all use this one rule, so the probe runs at the effective setting."""
    for key in (provider, default.get("provider")):
        if key in thinking_table:
            return thinking_table[key]
    return default.get("thinking")


def agent_default_override(default, thinking_table, entry):
    """The provider string a snapshot may set as the code-agent default, or None."""
    family = default.get("family") if isinstance(default, dict) else None
    if not isinstance(entry, dict) or not isinstance(family, dict):
        return None
    try:
        check_family(family)
    except FamilyError:
        return None
    pinned = default.get("provider", "")
    route, slash, pinned_model = pinned.partition("/")
    provider = entry.get("provider")
    if not (isinstance(provider, str) and provider.startswith(route + "/")):
        return None
    model = provider[len(route) + 1:]
    version = version_of(model, family)
    floor = version_of(pinned_model, family)
    if version is None or floor is None or floor[0] != family["major"]:
        return None
    any_major = bool(family.get("any_major", False))
    if (version[0] < family["major"] if any_major else version[0] != family["major"]) or version <= floor:
        return None
    probe = entry.get("probe")
    thinking = agent_thinking(default, thinking_table, provider)
    if not (isinstance(probe, dict) and probe.get("Provider") == route
            and probe.get("Model") == model and probe.get("Thinking") == thinking):
        return None
    return provider


def resolved_agent_default(default, thinking_table, digests, start=None):
    """(provider string, note) for the code-agent default; the pin when absent."""
    pinned = default.get("provider")
    path, data, project = find_snapshot(start)
    if data is None or not _snapshot_matches(data, project, digests):
        return pinned, None
    provider = agent_default_override(default, thinking_table, data.get("agent_default"))
    if provider is None:
        return pinned, None
    return provider, "code-agent default resolved %s -> %s" % (pinned, provider)


def _provider_forbidden_for_rule(provider, rule):
    if not isinstance(provider, str) or not isinstance(rule, dict):
        return False
    route, _slash, model = provider.partition("/")
    routes = {r.casefold() for r in rule.get("routes", ()) if isinstance(r, str)}
    if route.casefold() in routes and not model:
        return True
    for sub in rule.get("model_substrings", ()):
        if isinstance(sub, str) and sub and re.search(
                r"(?:^|[^a-z])" + re.escape(sub) + r"(?:$|[^a-z])", model, re.I):
            return True
    return False


def resolved_orchestrator_agent(orchestrator, routing, digests, start=None):
    """(provider string, note) for this orchestrator's code-agent seat.

    When orchestrator names an entry in routing['default_by_orchestrator'],
    reads snapshot['agent_defaults_by_orchestrator'][orchestrator] against
    that seat's family and pin; otherwise falls back to resolved_agent_default.
    Refuses any snapshot candidate disallowed by forbid_when_orchestrator.
    """
    table = routing.get("thinking_by_model") or {}
    forbid = routing.get("forbid_when_orchestrator")
    rule = (forbid.get(orchestrator)
            if isinstance(orchestrator, str) and isinstance(forbid, dict)
            else None)
    by_orch = routing.get("default_by_orchestrator")
    seat = (by_orch.get(orchestrator)
            if isinstance(orchestrator, str) and isinstance(by_orch, dict)
            else None)
    if not isinstance(seat, dict):
        provider, note = resolved_agent_default(
            routing.get("default") or {}, table, digests, start=start)
        if note and _provider_forbidden_for_rule(provider, rule):
            return (routing.get("default") or {}).get("provider"), None
        return provider, note
    pinned = seat.get("provider")
    path, data, project = find_snapshot(start)
    if data is None or not _snapshot_matches(data, project, digests):
        return pinned, None
    overrides = data.get("agent_defaults_by_orchestrator")
    entry = overrides.get(orchestrator) if isinstance(overrides, dict) else None
    provider = agent_default_override(seat, table, entry)
    if provider is None or _provider_forbidden_for_rule(provider, rule):
        return pinned, None
    return provider, ("code-agent default for orchestrator %s resolved %s -> %s"
                      % (orchestrator, pinned, provider))
