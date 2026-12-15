"""brood-conclave launch ledger: one durable budget per board and seat.

Every seat launch on a board (a round in any mode, or a ratification pass) is
reserved here before its harness starts, and a reservation is spent whether
the launch answers, fails, crashes or never reports back. Each stage a seat
legitimately takes part in gets one launch; beyond those, a seat has ONE
operator-triggered extra launch across the whole board. Nothing retries.

Layout under BOARD/launches/<seat>/:
  NNNN.json   reservation NNNN, published by a no-replace hard link of a
              complete staged record, so contenders for one seat serialize on
              the slot number and different seats never share a directory;
  NNNN/       that attempt: packet, work directory, log and outputs. Its
              <seat>.meta.json is written last and marks it complete.
The canonical post in r<k>/ or votes/p<n>/ is a copy of one complete attempt,
bound to its reservation by slot, token and digests; its meta is copied last.

Prerequisite: atomic no-replace hard links on coherent POSIX storage. Any
link() error other than "exists" refuses the launch. Deleting or forging
ledger files is outside what this protects against.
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
AMBIGUOUS = 1 + EXTRA_LAUNCHES  # an unreadable legacy record spends the extra


class Refused(Exception):
    """A launch this ledger will not reserve; nothing was launched or written."""


def _read(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def _sha(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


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


def _fsync_dir(folder):
    try:
        fd = os.open(str(folder), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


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
    """The seat's reservations in slot order; a malformed or gapped ledger is
    refused rather than guessed at."""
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
        out.append(rec)
    return out


def _legacy_stages(board):
    board = Path(board)
    found = [("round:%s" % p.name[1:], p) for p in board.glob("r*")
             if p.is_dir() and p.name[1:].isdigit()]
    found += [("ratify:%s" % p.name[1:], p) for p in board.glob("votes/p*")
              if p.is_dir() and p.name[1:].isdigit()]
    return found


def legacy(board, seat):
    """{stage: (launches, why)} visible in pre-ledger artifacts. A meta bound
    to a reservation belongs to the ledger; packets alone (dry runs) are not
    launches. Old metas list every route tried, each a launch."""
    out = {}
    for stage, folder in _legacy_stages(board):
        count, why = 0, ""
        path = folder / (seat + ".meta.json")
        if os.path.lexists(str(path)):
            meta = _read(path)
            if not isinstance(meta, dict):
                count, why = AMBIGUOUS, "unreadable %s" % path
            elif "reservation" not in meta:
                tried = meta.get("attempts")
                count = max(1, len([a for a in tried if isinstance(a, dict)])
                            if isinstance(tried, list) else 1)
        logs = list((folder / "logs").glob(seat + ".*.log"))
        count = max(count, len(logs), int((folder / "work" / seat).exists()))
        if count:
            out[stage] = (count, why)
    return out


def usage(board, seat, recs=None):
    """{stage: (launches, why)} from the ledger plus legacy artifacts. The
    legacy count a stage had is frozen into its first reservation."""
    recs = records(board, seat) if recs is None else recs
    out, counted = legacy(board, seat), {}
    for rec in recs:
        counted[rec["stage"]] = counted.get(rec["stage"], rec["legacy"]) + 1
    out.update((stage, (n, "")) for stage, n in counted.items())
    return out


def plan(board, seat, stage, explicit, recs=None):
    """'stage' or 'extra' for one more launch of seat at stage, or Refused."""
    used = usage(board, seat, recs)
    launched = used.get(stage, (0, ""))[0]
    if not launched:
        return "stage"
    extras = sum(max(0, n - 1) for n, _ in used.values())
    why = "; ".join("%s: %s" % (s, w) for s, (_, w) in sorted(used.items())
                    if w)
    if extras >= EXTRA_LAUNCHES:
        raise Refused(
            "launch budget exhausted for seat %s: %s already launched and the "
            "seat's one extra launch on this board is spent (launches: %s)%s. "
            "Nothing was launched and no prior evidence was touched." % (
                seat, stage, ", ".join("%s x%d" % (s, n) for s, (n, _) in
                                       sorted(used.items())),
                "; ambiguous legacy evidence counted as spent: " + why
                if why else ""))
    if not explicit:
        raise Refused(
            "seat %s already launched %s; a rerun spends its one extra launch "
            "on this board, so name it explicitly with --seats %s" % (
                seat, stage, seat))
    return "extra"


def reserve(board, seat, stage, explicit):
    """Durably reserve the next launch of seat at stage before it starts."""
    folder = seat_dir(board, seat)
    folder.mkdir(parents=True, exist_ok=True)
    for _ in range(64):
        recs = records(board, seat)
        kind = plan(board, seat, stage, explicit, recs)
        old = 0 if any(r["stage"] == stage for r in recs) else \
            legacy(board, seat).get(stage, (0, ""))[0]
        rec = {"schema": 1, "seat": seat, "slot": len(recs), "stage": stage,
               "kind": kind, "legacy": old, "token": secrets.token_hex(8),
               "pid": os.getpid(), "reserved_at": datetime.datetime.now(
                   datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        staged = folder / (".%04d.%s.tmp" % (rec["slot"], rec["token"]))
        _write(staged, _dump(rec), sync=True)
        try:
            os.link(str(staged), str(folder / ("%04d.json" % rec["slot"])))
        except FileExistsError:
            continue  # a contender took this slot: re-read and re-plan
        except OSError as exc:
            raise Refused("cannot reserve atomically in %s (%s): launches need "
                          "no-replace hard links on coherent POSIX storage"
                          % (folder, exc))
        finally:
            try:
                staged.unlink()
            except OSError:
                pass
        _fsync_dir(folder)
        return rec
    raise Refused("could not reserve a slot in %s under contention" % folder)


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
        _write(folder / (seat + ".md"), text.encode())
        meta["post_sha256"] = _sha(folder / (seat + ".md"))
        meta["json_sha256"] = None
        if data is not None:
            _write(folder / (seat + ".json"), _dump(data))
            meta["json_sha256"] = _sha(folder / (seat + ".json"))
    _write(folder / (seat + ".meta.json"), _dump(meta))
    return meta


def intact(folder, seat, meta):
    """False when a bound post's files are not the ones its meta names: an
    interrupted or interleaved publication never reads as a success."""
    if not isinstance(meta, dict) or meta.get("failed") or \
            "post_sha256" not in meta:
        return True
    return _sha(Path(folder) / (seat + ".md")) == meta["post_sha256"] and \
        _sha(Path(folder) / (seat + ".json")) == meta.get("json_sha256")


def _rank(folder, seat):
    """(answered, has JSON, slot) of a post, or None if absent or torn."""
    meta = _read(Path(folder) / (seat + ".meta.json"))
    if not isinstance(meta, dict):
        return None
    slot = (meta.get("reservation") or {}).get("slot", -1)
    slot = slot if isinstance(slot, int) else -1
    if meta.get("failed"):
        return (False, False, slot)
    if not intact(folder, seat, meta) or \
            not (Path(folder) / (seat + ".md")).is_file():
        return None
    return (True, isinstance(_read(Path(folder) / (seat + ".json")), dict),
            slot)


def _copy(src, dst):
    _write(dst, Path(src).read_bytes())


def publish(src, dst, seat):
    """Copy an attempt into the canonical post: JSON, post, then meta last."""
    dst.mkdir(parents=True, exist_ok=True)
    if not (_read(src / (seat + ".meta.json")) or {}).get("failed"):
        if (src / (seat + ".json")).is_file():
            _copy(src / (seat + ".json"), dst / (seat + ".json"))
        elif os.path.lexists(str(dst / (seat + ".json"))):
            os.unlink(str(dst / (seat + ".json")))  # never pair a stale JSON
        _copy(src / (seat + ".md"), dst / (seat + ".md"))
    _copy(src / (seat + ".meta.json"), dst / (seat + ".meta.json"))


def settle(board, seat, stage, recs=None):
    """Make the canonical post the best complete attempt at stage: answered
    over failed, with JSON over without, then the later slot. A prior post
    that ranks higher stays, so a worse rerun loses no findings. Returns the
    slot now canonical, or None."""
    recs = records(board, seat) if recs is None else recs
    best = None
    for rec in recs:
        folder = attempt_dir(board, seat, rec["slot"])
        bound = (_read(folder / (seat + ".meta.json")) or {}).get("reservation")
        if rec["stage"] != stage or not isinstance(bound, dict) or \
                bound.get("token") != rec["token"]:
            continue
        rank = _rank(folder, seat)
        if rank and rank[2] == rec["slot"] and (best is None or rank > best[0]):
            best = (rank, folder)
    canon = stage_dir(board, stage)
    current = _rank(canon, seat)
    if best and (current is None or best[0] > current):
        publish(best[1], canon, seat)
        return best[0][2]
    return current[2] if current and current[2] >= 0 else None


def settle_board(board, seats):
    """Finish any interrupted publication; malformed ledgers are left for the
    next launch to refuse."""
    for seat in seats:
        try:
            recs = records(board, seat)
        except Refused:
            continue
        for stage in sorted({r["stage"] for r in recs}):
            settle(board, seat, stage, recs)
