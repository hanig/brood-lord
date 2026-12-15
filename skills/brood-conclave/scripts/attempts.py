"""brood-conclave launch ledger: one durable budget per board and seat.

Each launch (a round in any mode, or a ratification pass) is reserved before
its harness starts and spent whatever happens next: one per stage, plus ONE
operator-named extra per seat per board; no retries, and an overt refusal is
never relaunched at its stage. Under BOARD/launches/<seat>/: NNNN.json is a
reservation, hard-linked (no replace) from a complete fsynced record; NNNN.void
withdraws one its command never launched; NNNN/ holds that attempt, meta last;
legacy-<kind>-<n>/ keeps a pre-ledger post before anything replaces it. A
canonical post is a copy of one attempt, meta FIRST (naming the files'
digests), so a torn copy reads as missing; a complete one is final.
Prerequisite: atomic no-replace hard links and directory fsync on coherent
POSIX storage; any error refuses. Deletion or forgery is out of scope.
"""

import datetime
import hashlib
import json
import os
import re
import secrets
from pathlib import Path

EXTRA_LAUNCHES = 1
MAX_RATIFY_PASSES = 2
SEAT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
STAGE = re.compile(r"^(round|ratify):(\d+)$")
SLOT = re.compile(r"^(\d{4})\.json$")
KINDS = ("stage", "extra")
AMBIGUOUS = 1 + EXTRA_LAUNCHES  # ambiguous legacy evidence spends the extra


class Refused(Exception):
    """A launch this ledger will not reserve; nothing was launched."""


def _bytes(path):
    try:
        return Path(path).read_bytes()
    except OSError:
        return None


def _parse(raw):
    try:
        return json.loads(raw) if raw is not None else None
    except ValueError:
        return None


def _read(path):
    return _parse(_bytes(path))


def _digest(raw):
    return hashlib.sha256(raw).hexdigest() if raw is not None else None


def _fsync_dir(folder):
    """Make a directory's entries durable; errors propagate (fail closed)."""
    fd = os.open(str(folder), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sync_up(board, folder):
    """fsync folder and every parent up to board, whoever created them: a
    racer may have made a directory and not synced its entry yet."""
    folder, board = Path(folder), Path(board)
    while True:
        _fsync_dir(folder)
        if folder == board or folder == folder.parent:
            return
        folder = folder.parent


def _write(path, data, sync=False):
    """Write bytes through a unique temp file and replace path atomically."""
    path = Path(path)
    tmp = path.parent / (".%s.%s.tmp" % (path.name, secrets.token_hex(6)))
    with open(str(tmp), "wb") as handle:
        handle.write(data)
        if sync:
            handle.flush()
            os.fsync(handle.fileno())
    os.replace(str(tmp), str(path))


def _dump(data):
    return (json.dumps(data, indent=2) + "\n").encode()


def stage_dir(board, stage):
    kind, number = STAGE.match(stage).groups()
    board = Path(board)
    return board / ("r%s" % number) if kind == "round" else \
        board / "votes" / ("p%s" % number)


def check_seats(names, board_seats=None):
    """Refuse unsafe, duplicate (case-folded too) or unknown seat names."""
    problems, seen = [], {}
    for name in names:
        if not isinstance(name, str) or not SEAT_NAME.match(name):
            problems.append("invalid seat name %r" % (name,))
            continue
        if name.casefold() in seen:
            problems.append("seat %r repeats %r" % (name, seen[name.casefold()]))
        seen.setdefault(name.casefold(), name)
        if board_seats is not None and name not in board_seats:
            problems.append("unknown seat %r" % name)
    if problems:
        raise Refused("; ".join(problems))
    return list(names)


def seat_dir(board, seat):
    return Path(board) / "launches" / seat


def attempt_dir(board, seat, slot):
    return seat_dir(board, seat) / ("%04d" % slot)


def records(board, seat):
    """The seat's reservations in slot order, each with 'void' set; a
    malformed or gapped ledger is refused rather than guessed at."""
    folder = seat_dir(board, seat)
    if not folder.is_dir():
        if os.path.lexists(str(folder)):
            raise Refused("ledger %s is not a directory" % folder)
        return []
    slots = {int(m.group(1)): p for p in folder.iterdir()
             for m in [SLOT.match(p.name)] if m}
    out = []
    for n in range(len(slots)):
        if n not in slots:
            raise Refused("ledger %s has no slot %04d below slot %04d; refusing "
                          "to guess the seat's budget" % (folder, n, max(slots)))
        rec = _read(slots[n])
        if not (isinstance(rec, dict) and rec.get("schema") == 1 and
                rec.get("seat") == seat and rec.get("slot") == n and
                isinstance(rec.get("stage"), str) and STAGE.match(rec["stage"])
                and rec.get("kind") in KINDS and
                isinstance(rec.get("legacy"), int) and rec["legacy"] >= 0 and
                isinstance(rec.get("token"), str) and rec["token"]):
            raise Refused("malformed launch record %s; refusing to guess the "
                          "seat's budget" % slots[n])
        void = _bytes(folder / ("%04d.void" % n))
        out.append(dict(rec, void=void == rec["token"].encode()))
    return out


def _legacy_stages(board):
    board = Path(board)
    found = [("round:%s" % p.name[1:], p) for p in board.glob("r*")
             if p.is_dir() and p.name[1:].isdigit()]
    found += [("ratify:%s" % p.name[1:], p) for p in board.glob("votes/p*")
              if p.is_dir() and p.name[1:].isdigit()]
    return found


def _mtime(path):
    try:
        return os.lstat(str(path)).st_mtime_ns
    except OSError:
        return -1


def legacy(board, seat):
    """{stage: (launches, why)} visible in pre-ledger artifacts; packets are
    not launches. Old metas list every route tried. The old CLI wrote log and
    post before the meta, so a post without a meta, or a post or log newer
    than it, is an interrupted retry: ambiguous, so the extra is spent."""
    out = {}
    for stage, folder in _legacy_stages(board):
        count, why = 0, ""
        path = folder / (seat + ".meta.json")
        logs = list((folder / "logs").glob(seat + ".*.log"))
        work = folder / "work" / seat
        posts = [p for p in (folder / (seat + ".md"), folder / (seat + ".json"))
                 if os.path.lexists(str(p))]
        traces = posts + logs + ([work] if os.path.lexists(str(work)) else [])
        if os.path.lexists(str(path)):
            meta = _read(path)
            if not isinstance(meta, dict):
                count, why = AMBIGUOUS, "unreadable %s" % path
            elif "reservation" not in meta:
                tried = meta.get("attempts")
                count = max(1, len([a for a in tried if isinstance(a, dict)])
                            if isinstance(tried, list) else 1)
                if any(_mtime(p) > _mtime(path) for p in traces):
                    count, why = AMBIGUOUS, "%s is older than the post or " \
                        "log beside it (an interrupted retry)" % path
        elif posts:
            count, why = AMBIGUOUS, "%s has no meta (an interrupted launch)" \
                % posts[0]
        count = max(count, len(logs), int(os.path.lexists(str(work))))
        if count:
            out[stage] = (count, why)
    return out


def usage(board, seat, recs=None):
    """{stage: (launches, why)} from the ledger plus legacy artifacts. The
    legacy count a stage had is frozen into its first reservation."""
    recs = records(board, seat) if recs is None else recs
    out, counted = legacy(board, seat), {}
    for rec in recs:
        if not rec["void"]:
            counted[rec["stage"]] = counted.get(rec["stage"], rec["legacy"]) + 1
    out.update((stage, (n, "")) for stage, n in counted.items())
    return out


def refused(board, seat, stage, recs):
    """Whether an attempt at stage recorded an overt model refusal."""
    return any(at == stage and _read(f / (seat + ".meta.json")).get("refusal")
               for at, slot, f in history(board, seat, recs) if slot is not None)


def plan(board, seat, stage, explicit, recs=None):
    """'stage' or 'extra' for one more launch of seat at stage, or Refused."""
    recs = records(board, seat) if recs is None else recs
    used = usage(board, seat, recs)
    if not used.get(stage, (0, ""))[0]:
        return "stage"
    if refused(board, seat, stage, recs):
        raise Refused("seat %s refused %s (MODEL_REFUSAL); no route relaunches "
                      "it. Nothing was launched." % (seat, stage))
    why = "; ".join("%s: %s" % (s, w) for s, (_, w) in sorted(used.items()) if w)
    if sum(n - 1 for n, _ in used.values()) >= EXTRA_LAUNCHES:
        raise Refused(
            "launch budget exhausted for seat %s: its one extra launch on this "
            "board is spent (launches: %s)%s. Nothing was launched." % (
                seat, ", ".join("%s x%d" % (s, n) for s, (n, _) in
                                sorted(used.items())),
                "; ambiguous legacy evidence counted as spent: " + why if why else ""))
    if not explicit:
        raise Refused("seat %s already launched %s; a rerun spends its one extra "
                      "launch, so name it with --seats %s" % (seat, stage, seat))
    return "extra"


def reserve(board, seat, stage, explicit):
    """Durably reserve the next launch of seat at stage before it starts.
    Any storage error refuses: a launch never runs on an undurable record."""
    folder = seat_dir(board, seat)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for _ in range(64):
            recs = records(board, seat)
            kind = plan(board, seat, stage, explicit, recs)
            old = 0 if any(r["stage"] == stage and not r["void"]
                           for r in recs) else \
                legacy(board, seat).get(stage, (0, ""))[0]
            rec = {"schema": 1, "seat": seat, "slot": len(recs),
                   "stage": stage, "kind": kind, "legacy": old,
                   "token": secrets.token_hex(8), "pid": os.getpid(),
                   "reserved_at": datetime.datetime.now(
                       datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
            staged = folder / (".%04d.%s.tmp" % (rec["slot"], rec["token"]))
            _write(staged, _dump(rec), sync=True)
            try:
                os.link(str(staged), str(folder / ("%04d.json" % rec["slot"])))
            except FileExistsError:
                continue  # a contender took this slot: re-read and re-plan
            finally:
                staged.unlink()
            _sync_up(board, folder)
            return dict(rec, void=False)
    except OSError as exc:
        raise Refused("cannot reserve durably in %s (%s): launches need "
                      "no-replace hard links and directory fsync on coherent "
                      "POSIX storage; nothing was launched" % (folder, exc))
    raise Refused("could not reserve a slot in %s under contention" % folder)


def void(board, rec):
    """Withdraw a reservation its command never launched; a lost void leaves
    the slot spent (the safe side)."""
    folder = seat_dir(board, rec["seat"])
    try:
        _write(folder / ("%04d.void" % rec["slot"]), rec["token"].encode(),
               sync=True)
        _fsync_dir(folder)
        return True
    except OSError:
        return False


def preserve(board, seat, stage):
    """Copy an unbound (pre-ledger) canonical post, synced and whole, to
    launches/<seat>/legacy-<kind>-<n>/ before anything can replace it; a
    bound post is already a copy of an attempt. Errors propagate."""
    canon, home = stage_dir(board, stage), seat_dir(board, seat)
    names = [n for n in (seat + ".md", seat + ".json", seat + ".meta.json")
             if os.path.lexists(str(canon / n))]
    meta = _read(canon / (seat + ".meta.json"))
    dest = home / ("legacy-" + stage.replace(":", "-"))
    if not names or isinstance(meta, dict) and "reservation" in meta or \
            dest.is_dir():
        return
    tmp = home / (".legacy.%s.tmp" % secrets.token_hex(6))
    tmp.mkdir(parents=True)
    for name in names:
        _write(tmp / name, (canon / name).read_bytes(), sync=True)
    _fsync_dir(tmp)
    try:
        os.rename(str(tmp), str(dest))  # whole or not at all
    except OSError:
        if not dest.is_dir():
            raise
    _sync_up(board, home)


def admit(board, stage, seats, explicit):
    """Keep legacy posts, then reserve every seat before any launches, or
    withdraw them and refuse."""
    held = {}
    try:
        for seat in seats:
            try:
                preserve(board, seat, stage)
            except OSError as exc:
                raise Refused("cannot keep %s's legacy %s post (%s)" % (
                    seat, stage, exc))
        for seat in seats:
            held[seat] = reserve(board, seat, stage, seat in explicit)
    except Refused as exc:
        kept = [s for s, rec in held.items() if not void(board, rec)]
        raise Refused("%s\nnothing was launched%s" % (
            exc, "; the reservations of %s could not be withdrawn and stay "
            "spent" % ", ".join(kept) if kept else ""))
    return held


def launched(board, seats, stage):
    """Whether any seat has launched stage (ledger or legacy evidence)."""
    for seat in seats:
        try:
            if usage(board, seat).get(stage, (0, ""))[0]:
                return True
        except Refused:
            continue
    return False


def record_attempt(board, rec, meta, text=None, data=None):
    """Write one attempt's outputs, then its meta bound to rec (last)."""
    seat, folder = rec["seat"], attempt_dir(board, rec["seat"], rec["slot"])
    meta = dict(meta, reservation={k: rec[k] for k in
                                   ("slot", "stage", "kind", "token")})
    if text is not None:
        raw = text.encode()
        _write(folder / (seat + ".md"), raw)
        meta["post_sha256"], meta["json_sha256"] = _digest(raw), None
        if data is not None:
            raw = _dump(data)
            _write(folder / (seat + ".json"), raw)
            meta["json_sha256"] = _digest(raw)
    _write(folder / (seat + ".meta.json"), _dump(meta))
    return meta


def read(folder, seat):
    """(status, meta, text, data), each file read once: the bytes returned
    are the bytes checked against the meta's digests. status: 'missing'
    (absent or torn), 'failed' or 'answered'. A legacy meta has no digests."""
    folder = Path(folder)
    meta = _read(folder / (seat + ".meta.json"))
    if not isinstance(meta, dict) or not meta:
        return "missing", None, None, None
    if meta.get("failed"):
        return "failed", meta, None, None
    text, blob = _bytes(folder / (seat + ".md")), _bytes(folder / (seat + ".json"))
    if ("reservation" in meta or "post_sha256" in meta) and (
            text is None or _digest(text) != meta.get("post_sha256") or
            _digest(blob) != meta.get("json_sha256")):
        return "missing", meta, None, None
    return "answered", meta, None if text is None else \
        text.decode("utf-8", "replace"), _parse(blob)


def _rank(folder, seat, complete):
    """(complete, answered, has JSON, -slot): the earliest attempt wins a tie,
    and a legacy post (slot -1) wins over the ledger's."""
    status, meta, _, data = read(folder, seat)
    if status == "missing":
        return None
    slot = (meta.get("reservation") or {}).get("slot", -1)
    slot = -1 if not isinstance(slot, int) or isinstance(slot, bool) else slot
    if status == "failed":
        return (False, False, False, -slot)
    return (bool(complete(folder)), True, isinstance(data, dict), -slot)


def slot_of(rank):
    return None if rank is None or rank[3] > 0 else -rank[3]


def _copy(src, dst):
    _write(dst, Path(src).read_bytes())


def publish(board, stage, src, seat):
    """Copy an attempt into the canonical post, meta first (see module doc)."""
    dst = stage_dir(board, stage)
    preserve(board, seat, stage)
    status = read(src, seat)[0]
    dst.mkdir(parents=True, exist_ok=True)
    _copy(src / (seat + ".meta.json"), dst / (seat + ".meta.json"))
    for ext in (".json", ".md"):
        if status == "answered" and (src / (seat + ext)).is_file():
            _copy(src / (seat + ext), dst / (seat + ext))
        elif os.path.lexists(str(dst / (seat + ext))):
            os.unlink(str(dst / (seat + ext)))  # never pair a stale file


def history(board, seat, recs=None):
    """[(stage, slot, folder)]: every attempt bound to its reservation, then
    each preserved legacy post (slot None)."""
    out = []
    for rec in records(board, seat) if recs is None else recs:
        folder = attempt_dir(board, seat, rec["slot"])
        meta = _read(folder / (seat + ".meta.json"))
        bound = meta.get("reservation") if isinstance(meta, dict) else None
        if not rec["void"] and isinstance(bound, dict) and \
                bound.get("token") == rec["token"]:
            out.append((rec["stage"], rec["slot"], folder))
    return out + [(p.name[7:].replace("-", ":", 1), None, p) for p in
                  sorted(seat_dir(board, seat).glob("legacy-*"))]


def settle(board, seat, stage, complete, recs=None):
    """Publish the best attempt at stage; return the canonical rank. A
    complete canonical post is final; else rank decides (_rank)."""
    def done(folder):
        return complete(stage, seat, folder)
    current = _rank(stage_dir(board, stage), seat, done)
    if current and current[0]:
        return current
    best = None
    for at, slot, folder in history(board, seat, recs):
        rank = _rank(folder, seat, done) if at == stage and slot is not None \
            else None
        if rank and slot_of(rank) == slot and (best is None or rank > best[0]):
            best = (rank, folder)
    if best and (current is None or best[0] > current):
        publish(board, stage, best[1], seat)
        return best[0]
    return current


def settle_board(board, seats, complete):
    """Finish interrupted publications; a malformed ledger is skipped."""
    for seat in seats:
        try:
            recs = records(board, seat)
        except Refused:
            continue
        for stage in sorted({r["stage"] for r in recs if not r["void"]}):
            settle(board, seat, stage, complete, recs)
