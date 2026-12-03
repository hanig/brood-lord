#!/usr/bin/env python3
"""Group manifests for holdout sealing: read, validate and fingerprint under a campaign salt.

A manifest maps each row id to the independent scientific unit it belongs to (donor,
patient, cohort, cluster). Only salted SHA-256 digests leave this module, so the
ledger never carries a raw identifier. The salt lives in campaign.lock.json: a reader
of the lock can still test guesses, so this is pseudonymization, not anonymization.
"""
import csv
import hashlib
import json
import os
import unicodedata

FORMATS = {".tsv": "\t", ".tab": "\t", ".csv": ",", ".jsonl": None, ".ndjson": None}


class GroupError(Exception):
    pass


def normalize_id(value, what, where):
    """Strip surrounding whitespace and apply Unicode NFC: matching more, never less."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise GroupError("%s: %s must be a string or integer, got %r" % (where, what, value))
    text = unicodedata.normalize("NFC", str(value)).strip()
    if not text:
        raise GroupError("%s: blank %s" % (where, what))
    return text


def _records(path):
    ext = os.path.splitext(path)[1].lower()
    if ext not in FORMATS:
        raise GroupError("manifest %s must end in .tsv, .csv or .jsonl" % path)
    try:
        with open(path, encoding="utf-8-sig", newline="") as handle:
            if FORMATS[ext] is not None:
                return [(i, row) for i, row in enumerate(csv.DictReader(handle, delimiter=FORMATS[ext]), 2)]
            out = []
            for i, line in enumerate(handle, 1):
                if line.strip():
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise GroupError("%s line %d is not a JSON object" % (path, i))
                    out.append((i, row))
            return out
    except (OSError, UnicodeDecodeError, ValueError, csv.Error) as exc:
        raise GroupError("cannot read manifest %s: %s" % (path, exc))


def read_manifest(path, row_col="row_id", group_col="group_id"):
    """[(row_id, group_id)] from a TSV, CSV or JSONL manifest; refuses empty, blank or duplicate rows."""
    pairs, seen = [], set()
    for line, row in _records(path):
        where = "%s line %d" % (path, line)
        for col in (row_col, group_col):
            if col not in row:
                raise GroupError("%s lacks column %r" % (where, col))
        row_id = normalize_id(row[row_col], row_col, where)
        if row_id in seen:
            raise GroupError("%s repeats row id %r" % (where, row_id))
        seen.add(row_id)
        pairs.append((row_id, normalize_id(row[group_col], group_col, where)))
    if not pairs:
        raise GroupError("manifest %s has no rows" % path)
    return pairs


def salted(salt, text):
    return hashlib.sha256((salt + "\0" + text).encode("utf-8")).hexdigest()


def fingerprint(pairs, salt):
    """Order-independent salted digests: the manifest as a whole and each group."""
    members = json.dumps(sorted(pairs), separators=(",", ":"), ensure_ascii=False)
    groups = sorted({salted(salt, g) for _row, g in pairs})
    return {"canonical_manifest_sha256": salted(salt, "manifest\0" + members), "group_hashes": groups,
            "group_count": len(groups), "row_count": len(pairs)}
