#!/usr/bin/env python3
"""Optional, citation-verified literature grounding for project planning.

External producers (Robin, PaperQA2, Biomni, an MCP server, a web search) are
untrusted lead generators. This script turns their packet into a
`brood_literature.v1` artifact, optionally checks public identifiers against
public registries, and renders digest-bound Markdown for a planning committee
`--problem-file` or a conclave brief. Nothing here calls a model.

Subcommands:

  ingest    normalize a producer packet and strip every producer-claimed
            verification field; `--unavailable` (or `--allow-missing` with an
            absent input) writes a `mode="unavailable"` artifact. Offline.
  resolve   the ONLY networked step, and only with `--online`. It sends DOI,
            PMID and arXiv identifiers, never query or project text, to an
            allowlist of public registries. Errors degrade to
            `UNVERIFIED_OFFLINE`; exit 0.
  validate  offline. Checks schema, text digests, staleness and verbatim
            quotes, and derives each claim's eligibility.
  render    offline. Re-derives eligibility (never trusting stored verdicts)
            and prints Markdown.

Three verification tiers stay separate. `identity_status` compares title,
authors, year and identifier with a registry record. `retraction_status` is
what a registry reported at `checked_at`. `quote_status` is
`QUOTE_VERIFIED` only when `exact_quote` is a verbatim substring of
authoritative text: an abstract `resolve` fetched from a registry, or a file
the operator pins with `validate`/`render --pinned-text SOURCE_ID=PATH`.
Producer `source_text` is kept and digest-checked as an untrusted excerpt but
never grants it, and no metadata or producer flag can either. Whether a
verified quote supports a claim is left to the committee or owner.

Every request leaves through `transport()`, the one network seam; tests
replace that single function.

Exit codes: 0 success (including degraded and unavailable results), 1
`validate --strict` found blocking claims, 2 malformed input, schema error or
unusable arguments.
"""

import argparse
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

SCHEMA = "brood_literature.v1"
MODES = ("packet", "unavailable")
RELATIONS = ("supports", "contradicts", "qualifies", "context")
IDENTITY = ("matched", "mismatch", "not_found", "unchecked")
RETRACTION = ("clear", "retracted", "corrected", "unknown")
QUOTE = ("QUOTE_VERIFIED", "QUOTE_UNVERIFIED", "NO_QUOTE")
# RESOLVED: every queried registry answered with a complete check. PARTIAL:
# at least one answered but another errored or left its retraction check
# incomplete, so no claim on the source can be SUPPORTED.
RESOLVER = ("RESOLVED", "PARTIAL", "UNVERIFIED_OFFLINE", "NOT_ATTEMPTED")
PRODUCER_ONLY = "producer-only"
OPERATOR_PINNED = "operator-pinned"
ELIGIBILITY = ("SUPPORTED", "BLOCKED_RETRACTED", "BLOCKED_MISMATCH",
               "BLOCKED_NOT_FOUND", "BLOCKED_STALE", "BLOCKED_DIGEST",
               "UNVERIFIED")
BLOCKING = frozenset(e for e in ELIGIBILITY if e.startswith("BLOCKED_"))
DEFAULT_MAX_AGE_DAYS = 30
TIMEOUT = 20
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
DEFAULT_DELAY = 0.4  # NCBI asks unkeyed clients for at most three requests/s.
USER_AGENT = "brood-literature/1 (python-stdlib)"
ALLOWED_HOSTS = frozenset({
    "api.crossref.org", "api.openalex.org", "eutils.ncbi.nlm.nih.gov",
    "export.arxiv.org",
})
NOT_PERFORMED = (
    "## Literature Grounding\n\n"
    "Literature grounding: not performed (no retrieval tool or verified "
    "packet configured). Premises below are unverified against external "
    "literature.\n"
)
EXCERPT_CAP = 280

SOURCE_FIELDS = ("source_id", "doi", "pmid", "arxiv_id", "title", "authors",
                 "year", "source_text", "source_text_sha256")
CLAIM_FIELDS = ("claim_id", "relation", "exact_statement", "source_id",
                "exact_quote")
# Written by resolve or validate; a producer packet may never carry them.
SOURCE_DERIVED = ("verification", "fetched_text", "assessment")
CLAIM_DERIVED = ("quote_status", "quote_basis", "eligibility",
                 "eligibility_reasons")
TOP_FIELDS = ("schema", "query", "as_of", "mode", "producer", "sources",
              "claims", "ingest", "reason")

DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$")
PMID_RE = re.compile(r"^[1-9][0-9]{0,9}$")
ARXIV_RE = re.compile(
    r"^(?:\d{4}\.\d{4,5}|[a-z][a-z.-]*(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?$")
ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
ATOM = "{http://www.w3.org/2005/Atom}"
ARXIV_NS = "{http://arxiv.org/schemas/atom}"


class SchemaError(ValueError):
    """The artifact or packet is malformed; exit 2."""


class FetchError(RuntimeError):
    """A registry request failed in a way that leaves the source unchecked."""

    def __init__(self, reason, rate_limited=False):
        super().__init__(reason)
        self.rate_limited = rate_limited


# --------------------------------------------------------------------------
# Time, digests and IO
# --------------------------------------------------------------------------

def utcnow():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def iso(moment):
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(text, field):
    if not isinstance(text, str) or not text.strip():
        raise SchemaError("%s must be an ISO 8601 timestamp" % field)
    raw = text.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        moment = dt.datetime.fromisoformat(raw)
    except ValueError:
        try:
            moment = dt.datetime.strptime(raw, "%Y-%m-%d")
        except ValueError:
            raise SchemaError("%s is not ISO 8601: %r" % (field, text))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return moment


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_digest(document):
    blob = json.dumps(document, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except json.JSONDecodeError as exc:
        raise SchemaError("%s is not valid JSON: %s" % (path, exc))
    except UnicodeDecodeError as exc:
        raise SchemaError("%s is not UTF-8: %s" % (path, exc))


def write_json(path, document):
    text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    write_text(path, text)


def write_text(path, text):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".literature-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise


# --------------------------------------------------------------------------
# Identifiers
# --------------------------------------------------------------------------

def canonical_doi(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise SchemaError("doi must be a string")
    doi = value.strip()
    for prefix in ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/",
                   "http://dx.doi.org/", "doi:"):
        if doi.lower().startswith(prefix):
            doi = doi[len(prefix):]
            break
    if not doi:
        return None
    if not DOI_RE.match(doi):
        raise SchemaError("doi is not a DOI: %r" % value)
    # DOIs are case-insensitive by definition (DOI Handbook 3.4).
    return doi.lower()


def canonical_pmid(value):
    if value is None:
        return None
    text = str(value).strip() if isinstance(value, (str, int)) else None
    if text is None or isinstance(value, bool):
        raise SchemaError("pmid must be a string or integer")
    if not text:
        return None
    if not PMID_RE.match(text):
        raise SchemaError("pmid is not a PubMed id: %r" % value)
    return text


def canonical_arxiv(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise SchemaError("arxiv_id must be a string")
    text = value.strip()
    for prefix in ("arXiv:", "arxiv:", "https://arxiv.org/abs/",
                   "http://arxiv.org/abs/"):
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    if not text:
        return None
    if not ARXIV_RE.match(text):
        raise SchemaError("arxiv_id is not an arXiv identifier: %r" % value)
    return text


def link_for(source):
    if source.get("doi"):
        return "https://doi.org/%s" % source["doi"]
    if source.get("pmid"):
        return "https://pubmed.ncbi.nlm.nih.gov/%s/" % source["pmid"]
    if source.get("arxiv_id"):
        return "https://arxiv.org/abs/%s" % source["arxiv_id"]
    return None


# --------------------------------------------------------------------------
# Schema
# --------------------------------------------------------------------------

def _string(value, field, required=False):
    if value is None:
        if required:
            raise SchemaError("%s is required" % field)
        return None
    if not isinstance(value, str):
        raise SchemaError("%s must be a string" % field)
    if required and not value.strip():
        raise SchemaError("%s must not be empty" % field)
    return value


def _source(raw, index, stripped):
    where = "sources[%d]" % index
    if not isinstance(raw, dict):
        raise SchemaError("%s must be an object" % where)
    source_id = _string(raw.get("source_id"), where + ".source_id", True)
    if not ID_RE.match(source_id):
        raise SchemaError("%s.source_id must match %s" % (where, ID_RE.pattern))
    out = {"source_id": source_id,
           "doi": canonical_doi(raw.get("doi")),
           "pmid": canonical_pmid(raw.get("pmid")),
           "arxiv_id": canonical_arxiv(raw.get("arxiv_id")),
           "title": _string(raw.get("title"), where + ".title")}
    authors = raw.get("authors")
    if authors is not None:
        if (not isinstance(authors, list)
                or not all(isinstance(a, str) and a.strip() for a in authors)):
            raise SchemaError("%s.authors must be a JSON list of names" % where)
    out["authors"] = authors
    year = raw.get("year")
    if year is not None and (isinstance(year, bool) or not isinstance(year, int)):
        raise SchemaError("%s.year must be an integer" % where)
    out["year"] = year
    text = _string(raw.get("source_text"), where + ".source_text")
    pinned = _string(raw.get("source_text_sha256"), where + ".source_text_sha256")
    if pinned is not None and not HEX64.match(pinned):
        raise SchemaError("%s.source_text_sha256 must be lowercase hex" % where)
    if pinned is not None and text is None:
        raise SchemaError("%s.source_text_sha256 without source_text" % where)
    out["source_text"] = text or None
    out["source_text_sha256"] = pinned
    for key in sorted(raw):
        if key not in SOURCE_FIELDS:
            stripped.append("%s.%s" % (where, key))
    return out


def _claim(raw, index, stripped):
    where = "claims[%d]" % index
    if not isinstance(raw, dict):
        raise SchemaError("%s must be an object" % where)
    claim_id = _string(raw.get("claim_id"), where + ".claim_id", True)
    if not ID_RE.match(claim_id):
        raise SchemaError("%s.claim_id must match %s" % (where, ID_RE.pattern))
    relation = _string(raw.get("relation"), where + ".relation", True)
    if relation not in RELATIONS:
        raise SchemaError("%s.relation must be one of %s" % (where, RELATIONS))
    out = {"claim_id": claim_id, "relation": relation,
           "exact_statement": _string(raw.get("exact_statement"),
                                      where + ".exact_statement", True),
           "source_id": _string(raw.get("source_id"), where + ".source_id", True),
           "exact_quote": _string(raw.get("exact_quote"),
                                  where + ".exact_quote") or None}
    if out["exact_quote"] is not None and not out["exact_quote"].strip():
        out["exact_quote"] = None
    for key in sorted(raw):
        if key not in CLAIM_FIELDS:
            stripped.append("%s.%s" % (where, key))
    return out


def _top(packet):
    if not isinstance(packet, dict):
        raise SchemaError("top level must be a JSON object")
    mode = packet.get("mode")
    if mode not in MODES:
        raise SchemaError("mode must be one of %s" % (MODES,))
    for name in ("sources", "claims"):
        if not isinstance(packet.get(name), list):
            raise SchemaError("%s must be a JSON list" % name)
    _string(packet.get("query"), "query", required=False)
    if "query" not in packet:
        raise SchemaError("query is required")
    parse_time(packet.get("as_of"), "as_of")
    if mode == "unavailable" and (packet["sources"] or packet["claims"]):
        raise SchemaError("an unavailable artifact carries no sources or claims")
    return mode


def _cross_check(sources, claims):
    seen = set()
    for source in sources:
        if source["source_id"] in seen:
            raise SchemaError("duplicate source_id %r" % source["source_id"])
        seen.add(source["source_id"])
    claim_ids = set()
    for claim in claims:
        if claim["claim_id"] in claim_ids:
            raise SchemaError("duplicate claim_id %r" % claim["claim_id"])
        claim_ids.add(claim["claim_id"])
        if claim["source_id"] not in seen:
            raise SchemaError("claim %r names unknown source %r"
                              % (claim["claim_id"], claim["source_id"]))


def normalize_packet(packet, input_digest):
    """Producer packet -> artifact. Producer verification claims never survive."""
    mode = _top(packet)
    stripped = []
    sources = [_source(s, i, stripped) for i, s in enumerate(packet["sources"])]
    claims = [_claim(c, i, stripped) for i, c in enumerate(packet["claims"])]
    _cross_check(sources, claims)
    for source in sources:
        if source["source_text"] is not None:
            digest = sha256_text(source["source_text"])
            if source["source_text_sha256"] not in (None, digest):
                raise SchemaError("source %r: source_text_sha256 does not match "
                                  "its source_text" % source["source_id"])
            source["source_text_sha256"] = digest
        source["verification"] = unchecked_verification("NOT_ATTEMPTED")
    for claim in claims:
        claim["quote_status"] = "NO_QUOTE" if claim["exact_quote"] is None \
            else "QUOTE_UNVERIFIED"
    for key in sorted(packet):
        if key not in TOP_FIELDS or key in ("ingest", "schema"):
            stripped.append(key)
    producer = packet.get("producer")
    if producer is not None and not isinstance(producer, (str, dict)):
        raise SchemaError("producer must be a string or object")
    return {"schema": SCHEMA, "query": packet.get("query") or "",
            "as_of": packet["as_of"], "mode": mode, "producer": producer,
            "sources": sources, "claims": claims,
            "ingest": {"input_sha256": input_digest,
                       "stripped_fields": stripped}}


def unavailable_artifact(query, now, reason):
    return {"schema": SCHEMA, "query": query or "", "as_of": iso(now),
            "mode": "unavailable", "producer": None, "sources": [],
            "claims": [], "reason": reason}


def unchecked_verification(resolver_status, reason=None):
    return {"identity_status": "unchecked", "retraction_status": "unknown",
            "checked_at": None, "resolver_status": resolver_status,
            "reasons": [reason] if reason else [], "notes": [],
            "observations": []}


def check_artifact(document):
    """Validate a normalized artifact in place; raise SchemaError."""
    if not isinstance(document, dict) or document.get("schema") != SCHEMA:
        raise SchemaError("not a %s artifact (run ingest first)" % SCHEMA)
    _top(document)
    ignored = []
    sources = []
    for index, raw in enumerate(document["sources"]):
        clean = _source({k: v for k, v in raw.items() if k not in SOURCE_DERIVED}
                        if isinstance(raw, dict) else raw, index, ignored)
        verification = raw.get("verification")
        if verification is not None:
            _check_verification(verification, "sources[%d]" % index)
        fetched = raw.get("fetched_text")
        if fetched is not None:
            if (not isinstance(fetched, dict)
                    or not isinstance(fetched.get("text"), str)
                    or not isinstance(fetched.get("sha256"), str)
                    or not isinstance(fetched.get("origin"), str)):
                raise SchemaError("sources[%d].fetched_text is malformed" % index)
        sources.append(clean)
    claims = []
    for index, raw in enumerate(document["claims"]):
        clean = _claim({k: v for k, v in raw.items() if k not in CLAIM_DERIVED}
                       if isinstance(raw, dict) else raw, index, ignored)
        claims.append(clean)
    if ignored:
        raise SchemaError("unknown fields in artifact: %s" % ", ".join(ignored))
    _cross_check(sources, claims)
    return document


def _check_verification(value, where):
    if not isinstance(value, dict):
        raise SchemaError("%s.verification must be an object" % where)
    if value.get("identity_status") not in IDENTITY:
        raise SchemaError("%s.verification.identity_status invalid" % where)
    if value.get("retraction_status") not in RETRACTION:
        raise SchemaError("%s.verification.retraction_status invalid" % where)
    if value.get("resolver_status") not in RESOLVER:
        raise SchemaError("%s.verification.resolver_status invalid" % where)
    if value.get("checked_at") is not None:
        parse_time(value["checked_at"], where + ".verification.checked_at")
    notes = value.get("notes")
    if notes is not None and (not isinstance(notes, list)
                              or not all(isinstance(n, str) for n in notes)):
        raise SchemaError("%s.verification.notes must be a list of strings" % where)


# --------------------------------------------------------------------------
# Network seam and registry adapters
# --------------------------------------------------------------------------

class AllowlistRedirect(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to another allowlisted HTTPS registry URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urlsplit(newurl)
        if target.scheme != "https" or target.hostname not in ALLOWED_HOSTS:
            raise urllib.error.HTTPError(req.full_url, code,
                                         "redirect off the allowlist refused",
                                         headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(AllowlistRedirect)


def transport(url, timeout=TIMEOUT):
    """The one network call. Returns (http_status, body_bytes)."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                                   "Accept": "*/*"})
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            return response.status, response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        return exc.code, b""


class Fetcher:
    """Allowlisted GETs through `transport`, with per-registry 429 stop."""

    def __init__(self, delay=DEFAULT_DELAY, sleep=time.sleep):
        self.delay = delay
        self.sleep = sleep
        self.requests = 0
        self.stopped = {}

    def get(self, url):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
            raise FetchError("refused non-allowlisted URL host %r" % parsed.hostname)
        host = parsed.hostname
        if host in self.stopped:
            raise FetchError("skipped: %s rate-limited this run" % host, True)
        if self.requests and self.delay > 0:
            self.sleep(self.delay)
        self.requests += 1
        try:
            result = transport(url)
            status, body = result[0], result[1]
        except Exception as exc:  # noqa: BLE001  any transport failure degrades
            raise FetchError("%s: %s" % (host, type(exc).__name__ + ": " + str(exc)))
        if status == 429:
            self.stopped[host] = True
            raise FetchError("%s: HTTP 429 rate limited" % host, True)
        if status == 404:
            return 404, b""
        if status != 200:
            raise FetchError("%s: HTTP %s" % (host, status))
        if body is None or len(body) > MAX_RESPONSE_BYTES:
            raise FetchError("%s: response missing or too large" % host)
        return 200, body


def _json_body(body, host):
    """A registry JSON response that must be an object; anything else degrades."""
    try:
        document = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FetchError("%s: unparseable JSON (%s)" % (host, exc))
    if not isinstance(document, dict):  # null included: no record is no answer
        raise FetchError("%s response: unexpected JSON shape (%s, expected dict)"
                         % (host, type(document).__name__))
    return document


def _expect(value, kind, what):
    """Registry JSON shape check: absent is empty, a wrong type is a FetchError."""
    if value is None:
        return kind()
    if not isinstance(value, kind) or isinstance(value, bool):
        raise FetchError("%s: unexpected JSON shape (%s, expected %s)"
                         % (what, type(value).__name__, kind.__name__))
    return value


def _optional_text(value, what):
    if value is None:
        return None
    return _expect(value, str, what)


def _texts(value, what):
    """A JSON list of strings (Crossref title/subtitle)."""
    items = _expect(value, list, what)
    for item in items:
        _expect(item, str, what + " item")
    return items


def _xml_body(body, host):
    # expat never fetches an external DTD; an internal subset can declare
    # entities, so refuse those outright.
    if b"<!entity" in body.lower():
        raise FetchError("%s: refused XML declaring entities (DOCTYPE subset)" % host)
    try:
        return ET.fromstring(body)
    except ET.ParseError as exc:
        raise FetchError("%s: unparseable XML (%s)" % (host, exc))


TAG = re.compile(r"<[^>]+>")


def fold(text):
    """Casefold with combining diacritics dropped: "Müller" -> "muller"."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed
                   if unicodedata.category(ch) != "Mn").casefold()
# Publisher notices rename the work "RETRACTED: ..." or "[Retracted] ...";
# a title that merely starts with the word is not a notice.
NOTICE_PREFIX = re.compile(
    r"^\s*(?:\[\s*(?:retracted|withdrawn)\b[^\]]*\]"
    r"|(?:retracted|withdrawn)(?:\s+(?:article|paper))?\s*:)", re.IGNORECASE)


def title_key(text):
    """Bibliographic title comparison key: tags, case and punctuation dropped.

    Titles legitimately differ in markup and punctuation across registries,
    so the match is on the casefolded alphanumeric token sequence.
    """
    if not text:
        return ""
    plain = fold(TAG.sub("", html.unescape(text)))
    return " ".join(re.findall(r"[^\W_]+", plain))


def _name_tokens(name):
    return re.findall(r"[^\W\d_]+", fold(html.unescape(name or "")))


NAME_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v", "phd", "md"}


def _display_family(name):
    """Family name of a "Given Family" display name (OpenAlex, arXiv).

    Trailing generational and degree suffixes ("Jr.", "III,", "Ph.D.") are
    dropped first, but never the last remaining token.
    """
    tokens = (name or "").split()
    while (len(tokens) > 1 and
           tokens[-1].strip(".,").replace(".", "").lower() in NAME_SUFFIXES):
        tokens.pop()
    return tokens[-1].strip(",") if tokens else ""


def author_matches(cited, registry_family):
    """The registry's family name appears as whole tokens in the cited name.

    Cited names come in any order ("Ada Lee", "Lee, Ada", "Lee A", "Ada LEE"),
    so the family is located rather than guessed from position.
    """
    want, have = _name_tokens(registry_family), _name_tokens(cited)
    if not want:
        return True
    return any(have[i:i + len(want)] == want
               for i in range(len(have) - len(want) + 1))


def compare_identity(source, title_options, years, families, ids_ok=True):
    """Compare one registry record's identifier, title and first author.

    Returns (identity_status, reasons, extra). The year is not judged here:
    registries legitimately disagree on it (online-first versus issue year),
    so `combine` judges the cited year against every answering registry.
    `extra` carries the per-field results it needs.
    """
    reasons = []
    if not ids_ok:
        reasons.append("registry identifier differs from the cited identifier")
    wanted = title_key(source.get("title"))
    keys = {title_key(t) for t in title_options if t}
    title_match = None
    if wanted and keys:
        title_match = wanted in keys
        if not title_match:
            reasons.append("title differs: cited %r, registry %r"
                           % (source.get("title"),
                              sorted(t for t in title_options if t)[0]))
    author_match = None
    if source.get("authors") and families:
        author_match = author_matches(source["authors"][0], families[0])
        if not author_match:
            reasons.append("first author differs: cited %r, registry family %r"
                           % (source["authors"][0], families[0]))
    extra = {"years": sorted(years), "ids_match": bool(ids_ok),
             "title_match": title_match, "author_match": author_match}
    if title_match is None:
        if reasons:
            return "mismatch", reasons, extra
        return "unchecked", ["no cited title to compare" if not wanted
                             else "registry record has no title to compare"], extra
    return ("mismatch" if reasons else "matched"), reasons, extra


RETRACT_TYPES = {"retraction", "partial_retraction", "withdrawal", "removal"}
CORRECT_TYPES = {"correction", "erratum", "corrigendum", "addendum",
                 "clarification"}
CONCERN_TYPES = {"expression_of_concern", "expression-of-concern"}


def _notice(kind):
    kind = (kind if isinstance(kind, str) else "").strip().lower().replace(" ", "_")
    if kind in RETRACT_TYPES:
        return "retracted"
    if kind in CORRECT_TYPES:
        return "corrected"
    if kind in CONCERN_TYPES:
        return "concern"
    return None


def _date_years(message, *fields):
    years = set()
    for field in fields:
        date = _expect(message.get(field), dict, "crossref %s" % field)
        parts = _expect(date.get("date-parts"), list, "crossref %s date-parts" % field)
        first = _expect(parts[0], list, "crossref %s date-parts" % field) \
            if parts else []
        if first and isinstance(first[0], int) and not isinstance(first[0], bool):
            years.add(first[0])
    return years


def crossref(fetcher, source):
    doi = source["doi"]
    status, body = fetcher.get("https://api.crossref.org/works/"
                               + urllib.parse.quote(doi, safe="/"))
    if status == 404:
        return {"resolver": "crossref", "identity_status": "not_found",
                "retraction_status": "unknown", "reasons": ["Crossref: DOI not found"]}
    message = _json_body(body, "crossref").get("message")
    if not isinstance(message, dict):
        raise FetchError("crossref: response has no message object")
    titles = list(_texts(message.get("title"), "crossref title"))
    subtitles = _texts(message.get("subtitle"), "crossref subtitle")
    if titles and subtitles:
        titles.append("%s %s" % (titles[0], subtitles[0]))
    years = _date_years(message, "issued", "published", "published-print",
                        "published-online")
    # Keep list order: identity compares first authors. Organizations
    # carry "name" rather than "family".
    families = []
    for author in _expect(message.get("author"), list, "crossref author"):
        author = _expect(author, dict, "crossref author item")
        family = (_optional_text(author.get("family"), "crossref author family")
                  or _optional_text(author.get("name"), "crossref author name"))
        if family:
            families.append(family)
    ids_ok = str(message.get("DOI", doi)).lower() == doi
    identity, reasons, extra = compare_identity(source, titles, years, families,
                                                ids_ok)
    notices = []
    # updated-by sits on the cited work: Retraction Watch records land here.
    # update-to sits on a notice record: the cited DOI is itself a notice.
    for where in ("updated-by", "update-to"):
        what = "crossref %s" % where
        for update in _expect(message.get(where), list, what):
            update = _expect(update, dict, what + " item")
            kind = update.get("type")
            # A notice whose type cannot be read might be the retraction.
            if not isinstance(kind, str) or not kind.strip():
                raise FetchError("%s item type: unexpected JSON shape (%s, expected "
                                 "non-empty str)" % (what, type(kind).__name__))
            notices.append((where, kind,
                            _optional_text(update.get("DOI"), what + " item DOI"),
                            _optional_text(update.get("source"),
                                           what + " item source")
                            or _optional_text(update.get("label"),
                                              what + " item label")))
    retraction, notes = _fold_notices("Crossref", notices)
    if any(NOTICE_PREFIX.match(TAG.sub("", html.unescape(t))) for t in titles if t):
        retraction = "retracted"
        notes.append("Crossref: title carries a retraction or withdrawal notice")
    return dict(extra, resolver="crossref", identity_status=identity,
                retraction_status=retraction, reasons=reasons + notes,
                registry_title=titles[0] if titles else None)


def _fold_notices(name, notices):
    states, notes = set(), []
    for where, kind, target, origin in notices:
        state = _notice(kind)
        if state is None:
            notes.append("%s: %s notice of type %r ignored" % (name, where, kind))
            continue
        if where == "update-to":
            # A notice record is never the work: citing it as support is wrong.
            state = "retracted" if state in ("retracted", "concern") else "corrected"
            notes.append("%s: cited DOI is a %s notice for %s" % (name, kind, target))
        else:
            notes.append("%s: %s %s notice %s%s" % (
                name, where, kind, target or "",
                " (%s)" % origin if origin else ""))
        states.add(state)
    for state in ("retracted", "concern", "corrected"):
        if state in states:
            return state, notes
    return "clear", notes


def openalex(fetcher, source):
    doi = source["doi"]
    status, body = fetcher.get("https://api.openalex.org/works/https://doi.org/"
                               + urllib.parse.quote(doi, safe="/"))
    if status == 404:
        return {"resolver": "openalex", "identity_status": "not_found",
                "retraction_status": "unknown", "reasons": ["OpenAlex: DOI not found"]}
    work = _json_body(body, "openalex")
    # An HTTP 200 error envelope or empty object is no answer about the work.
    if "error" in work:
        raise FetchError("openalex: error envelope (%s)" % str(work["error"])[:200])
    titles = [_optional_text(work.get("title"), "openalex title"),
              _optional_text(work.get("display_name"), "openalex display_name")]
    work_id = _optional_text(work.get("id"), "openalex id")
    if not ((work_id or "").strip() or any((t or "").strip() for t in titles)):
        raise FetchError("openalex work: unexpected JSON shape (no id or title)")
    year = work.get("publication_year")
    years = {year} if isinstance(year, int) and not isinstance(year, bool) else set()
    families = []
    for authorship in _expect(work.get("authorships"), list, "openalex authorships"):
        authorship = _expect(authorship, dict, "openalex authorship")
        author = _expect(authorship.get("author"), dict, "openalex author")
        families.append(_display_family(_optional_text(
            author.get("display_name"), "openalex author display_name")))
    returned = str(work.get("doi") or "").lower()
    ids_ok = not returned or returned.endswith("doi.org/" + doi)
    identity, reasons, extra = compare_identity(source, titles, years,
                                                [f for f in families if f], ids_ok)
    for flag in ("is_retracted", "is_pulled"):
        # Only a JSON boolean is a retraction answer; "true", 1 or null is not.
        # A work without is_retracted has given no retraction answer at all;
        # is_pulled may be absent, but a present is_pulled must be a boolean.
        if (flag in work or flag == "is_retracted") \
                and not isinstance(work.get(flag), bool):
            raise FetchError("openalex %s: unexpected JSON shape (%s, expected bool)"
                             % (flag, type(work.get(flag)).__name__))
    retraction = "clear"
    if work.get("is_retracted") is True:
        retraction = "retracted"
        reasons.append("OpenAlex: is_retracted=true")
    if work.get("is_pulled") is True:
        retraction = "retracted"
        reasons.append("OpenAlex: is_pulled=true")
    return dict(extra, resolver="openalex", identity_status=identity,
                retraction_status=retraction, reasons=reasons,
                registry_title=titles[0] or titles[1])


PUBTYPE_STATES = {"retracted publication": "retracted",
                  "retraction of publication": "retracted",
                  "published erratum": "corrected",
                  "expression of concern": "concern"}
# Per-record esummary error text that means the PMID has no document.
PUBMED_MISSING_ERRORS = ("cannot get document summary", "invalid uid")
COMMENT_STATES = {"RetractionIn": "retracted", "RetractionOf": "retracted",
                  "ErratumIn": "corrected", "ExpressionOfConcernIn": "concern",
                  "CorrectedandRepublishedIn": "corrected"}


def pubmed(fetcher, source):
    pmid = source["pmid"]
    base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
    status, body = fetcher.get(base + "esummary.fcgi?db=pubmed&retmode=json&id="
                               + pmid)
    if status == 404:
        return {"resolver": "pubmed", "identity_status": "not_found",
                "retraction_status": "unknown", "reasons": ["PubMed: PMID not found"]}
    payload = _json_body(body, "pubmed")
    # E-utilities answers HTTP 200 with {"error": ...} for rate limits and
    # other failures: that is no answer about the PMID.
    if "error" in payload:
        raise FetchError("pubmed: esummary error envelope (%s)"
                         % str(payload["error"])[:200])
    result = payload.get("result")
    if not isinstance(result, dict):
        raise FetchError("pubmed result: unexpected JSON shape (%s, expected dict)"
                         % type(result).__name__)
    if "error" in result:
        raise FetchError("pubmed: esummary error envelope (%s)"
                         % str(result["error"])[:200])
    uids = result.get("uids")
    if not isinstance(uids, list) or not all(isinstance(u, str) for u in uids):
        raise FetchError("pubmed uids: unexpected JSON shape (%s, expected list "
                         "of strings)" % type(uids).__name__)
    record = result.get(pmid)
    if pmid not in uids or not isinstance(record, dict):
        raise FetchError("pubmed record: unexpected JSON shape (PMID %s %s, "
                         "record %s)" % (pmid, "listed" if pmid in uids
                                         else "not listed in uids",
                                         type(record).__name__))
    if "error" in record:
        # Only the documented missing-document answers mean no record; any
        # other per-record error (backend timeout, throttling) is no answer.
        error = record["error"]
        if not (isinstance(error, str)
                and any(marker in error.casefold()
                        for marker in PUBMED_MISSING_ERRORS)):
            raise FetchError("pubmed: esummary record error (%s)" % str(error)[:200])
        return {"resolver": "pubmed", "identity_status": "not_found",
                "retraction_status": "unknown", "reasons": ["PubMed: PMID not found"]}
    if record.get("uid") != pmid:
        raise FetchError("pubmed record: unexpected JSON shape (uid %r for PMID %s)"
                         % (record.get("uid"), pmid))
    titles = [_optional_text(record.get("title"), "pubmed title")]
    years = set(int(y) for y in re.findall(r"\b(1[89]\d\d|2\d\d\d)\b",
                                           str(record.get("pubdate") or ""))[:1])
    states, notes = set(), []
    for kind in _expect(record.get("pubtype"), list, "pubmed pubtype"):
        state = PUBTYPE_STATES.get(str(kind).strip().lower())
        if state:
            states.add(state)
            notes.append("PubMed: publication type %r" % kind)
    pubmed_doi = None
    for article_id in _expect(record.get("articleids"), list, "pubmed articleids"):
        if isinstance(article_id, dict) and article_id.get("idtype") == "doi":
            pubmed_doi = str(article_id.get("value") or "").lower() or None
    ids_ok = not (pubmed_doi and source.get("doi") and pubmed_doi != source["doi"])
    families = []
    for author in _expect(record.get("authors"), list, "pubmed authors"):
        author = _expect(author, dict, "pubmed author")
        name = _optional_text(author.get("name"), "pubmed author name")
        if name:
            # "Smith J" carries the family first; a consortium is one name.
            collective = author.get("authtype") == "CollectiveName"
            families.append(name.strip() if collective else name.split(" ")[0])
    abstract = None
    detail_checked = False
    try:
        status, body = fetcher.get(base + "efetch.fcgi?db=pubmed&retmode=xml&id="
                                   + pmid)
        if status == 200:
            article = _pubmed_record(_xml_body(body, "pubmed"), pmid)
            detail_checked = True
            abstract, fetched_families, more = _pubmed_article(article)
            families = fetched_families or families
            for state, note in more:
                states.add(state)
                notes.append(note)
    except FetchError as exc:
        notes.append("PubMed efetch unavailable: %s" % exc)
    identity, reasons, extra = compare_identity(source, titles, years, families,
                                                ids_ok)
    retraction = "clear" if detail_checked else "unknown"
    if not detail_checked:
        notes.append("PubMed: retraction links unchecked (no efetch record)")
    for state in ("retracted", "concern", "corrected"):
        if state in states:
            retraction = state
            break
    out = dict(extra, resolver="pubmed", identity_status=identity,
               retraction_status=retraction, reasons=reasons + notes,
               registry_title=titles[0], incomplete=not detail_checked)
    if abstract:
        out["text"] = abstract
    return out


def _pubmed_record(root, pmid):
    """The efetch PubmedArticle whose own MedlineCitation/PMID is `pmid`.

    Another article's abstract and correction links say nothing about this
    PMID, so a set without the requested record is a FetchError.
    """
    for article in root.iter("PubmedArticle"):
        if (article.findtext("MedlineCitation/PMID") or "").strip() == pmid:
            return article
    raise FetchError("pubmed efetch: no PubmedArticle with MedlineCitation/PMID %s"
                     % pmid)


def _pubmed_article(article):
    sections = []
    for node in article.findall(".//Abstract/AbstractText"):
        text = "".join(node.itertext()).strip()
        if text:
            sections.append(text)
    families = []
    for author in article.findall(".//AuthorList/Author"):
        # A consortium author has CollectiveName instead of LastName; dropping
        # it would promote the second author to first.
        node = author.find("LastName")
        if node is None:
            node = author.find("CollectiveName")
        name = " ".join("".join(node.itertext()).split()) if node is not None else ""
        if name:
            families.append(name)
    found = []
    for node in article.findall(".//CommentsCorrectionsList/CommentsCorrections"):
        state = COMMENT_STATES.get(node.get("RefType", ""))
        if state:
            found.append((state, "PubMed: %s %s" % (
                node.get("RefType"), (node.findtext("PMID") or "").strip())))
    for node in article.findall(".//PublicationTypeList/PublicationType"):
        state = PUBTYPE_STATES.get((node.text or "").strip().lower())
        if state:
            found.append((state, "PubMed: publication type %r" % node.text))
    return ("\n".join(sections) or None), families, found


def _arxiv_version(entry):
    match = re.search(r"v(\d+)$", (entry.findtext(ATOM + "id") or "").strip())
    return int(match.group(1)) if match else 0


def arxiv(fetcher, source):
    wanted = source["arxiv_id"]
    bare = re.sub(r"v\d+$", "", wanted)
    ids = bare if wanted == bare else "%s,%s" % (wanted, bare)
    status, body = fetcher.get("https://export.arxiv.org/api/query?id_list="
                               + urllib.parse.quote(ids, safe="/.,"))
    if status == 404:
        return {"resolver": "arxiv", "identity_status": "not_found",
                "retraction_status": "unknown", "reasons": ["arXiv: id not found"]}
    feed = _xml_body(body, "arxiv")
    # Only an Atom feed can say an id is absent; an HTML or other error page
    # with no entries is no answer.
    if feed.tag != ATOM + "feed":
        raise FetchError("arxiv: response is not an Atom feed (root %r)"
                         % feed.tag[:80])
    entries = feed.findall(ATOM + "entry")
    for candidate in entries:
        # arXiv reports a bad query as HTTP 200 with an "Error" entry whose id
        # is under /api/errors: no answer about the id. An absent id is a feed
        # with no entries.
        entry_id = (candidate.findtext(ATOM + "id") or "").strip()
        title = (candidate.findtext(ATOM + "title") or "").strip()
        if title.casefold() == "error" or "/api/errors" in entry_id.casefold():
            raise FetchError("arxiv: API error entry (%s: %s)" % (
                entry_id[:120],
                " ".join((candidate.findtext(ATOM + "summary") or "").split())[:200]))
    entry = latest = None
    for candidate in entries:
        entry_id = (candidate.findtext(ATOM + "id") or "").strip()
        found = entry_id.rsplit("/abs/", 1)[-1]
        if re.sub(r"v\d+$", "", found) != bare:
            continue
        if found == wanted or (wanted == bare and entry is None):
            entry = candidate
        if latest is None or _arxiv_version(candidate) > _arxiv_version(latest):
            latest = candidate
    if entry is None:
        return {"resolver": "arxiv", "identity_status": "not_found",
                "retraction_status": "unknown", "reasons": ["arXiv: id not found"]}
    entry_id = (entry.findtext(ATOM + "id") or "").strip()
    version = re.search(r"v(\d+)$", entry_id)
    title = " ".join((entry.findtext(ATOM + "title") or "").split())
    published = (entry.findtext(ATOM + "published") or "")[:4]
    years = {int(published)} if published.isdigit() else set()
    families = [_display_family(a.findtext(ATOM + "name"))
                for a in entry.findall(ATOM + "author")]
    identity, reasons, extra = compare_identity(source, [title], years,
                                                [f for f in families if f])
    comment = latest.findtext(ARXIV_NS + "comment") or ""
    retraction = "clear"
    if re.search(r"\bwithdrawn\b", comment, re.IGNORECASE):
        retraction = "retracted"
        reasons.append("arXiv: latest version comment says withdrawn")
    else:
        reasons.append("arXiv: latest version not withdrawn (arXiv keeps no "
                       "retraction registry)")
    out = dict(extra, resolver="arxiv", identity_status=identity,
               retraction_status=retraction, reasons=reasons,
               registry_title=title,
               version="v%s" % version.group(1) if version else None)
    summary = (entry.findtext(ATOM + "summary") or "").strip()
    if summary:
        out["text"] = summary
    return out


# Online-first and print-issue years can differ by up to two years.
YEAR_TOLERANCE = 2


def judge_year(cited, found):
    """Judge the cited year against every answering registry together.

    Returns (status or None, reason or None). The year matches when any
    registry reports it, or when it is within YEAR_TOLERANCE years of a
    reported year and title and first author were compared and matched with
    no registry disagreeing on identifier, title or author (online-first
    versus print-issue year). Anything further is a mismatch.
    """
    years = sorted({y for o in found for y in (o.get("years") or [])})
    if cited is None or not years:
        return None, None
    if cited in years:
        return "matched", None
    corroborated = (
        any(o.get("title_match") is True for o in found)
        and any(o.get("author_match") is True for o in found)
        and not any(o.get("title_match") is False or o.get("author_match") is False
                    or o.get("ids_match") is False for o in found))
    if corroborated and min(abs(cited - y) for y in years) <= YEAR_TOLERANCE:
        return "matched", ("year %s is within %d years of registry years %s "
                           "(online-first versus print issue); identifier, title "
                           "and first author match" % (cited, YEAR_TOLERANCE, years))
    return "mismatch", "year differs: cited %s, registries %s" % (cited, years)


def combine(observations, cited_year=None):
    """Fold per-registry observations into the two metadata tiers.

    Returns (identity_status, retraction_status, notes). An errored or
    incomplete registry is never outvoted by another registry's clear: the
    notice it could not report might be the retraction. A positive
    retracted or corrected report still stands.
    """
    answered = [o for o in observations if o.get("outcome") == "answered"]
    found = [o for o in answered if o["identity_status"] != "not_found"]
    identities = {o["identity_status"] for o in answered}
    errored = any(o.get("outcome") != "answered" for o in observations)
    year, note = judge_year(cited_year, found)
    notes = [note] if note else []
    if "mismatch" in identities or year == "mismatch":
        identity = "mismatch"
    elif "matched" in identities:
        identity = "matched"
    elif identities == {"not_found"} and not errored:
        identity = "not_found"  # every queried registry answered: no record
    else:
        identity = "unchecked"
        if identities == {"not_found"}:
            notes.append("not found by the registries that answered, but another "
                         "registry errored: identity left unchecked")
    by_name = {o.get("resolver"): o for o in answered}
    if (by_name.get("crossref", {}).get("identity_status") == "not_found"
            and by_name.get("openalex", {}).get("identity_status") == "matched"):
        # DataCite and other non-Crossref DOIs are absent from Crossref;
        # OpenAlex is_retracted/is_pulled still carries the retraction check.
        notes.append("crossref_not_indexed: Crossref has no record of this DOI "
                     "(e.g. a DataCite DOI); OpenAlex matched it and its "
                     "is_retracted/is_pulled flags carry the retraction check")
    states = {o["retraction_status"] for o in found}
    concern = any(o.get("concern") for o in found)
    failed = errored or any(o.get("incomplete") for o in found)
    if "retracted" in states:
        retraction = "retracted"
    elif concern:
        retraction = "unknown"  # an expression of concern is never clear
    elif "corrected" in states:
        retraction = "corrected"
    elif failed:
        retraction = "unknown"
    elif "clear" in states:
        retraction = "clear"
    else:
        retraction = "unknown"
    return identity, retraction, notes


def resolve_source(fetcher, source, now):
    plan = []
    if source.get("doi"):
        plan += [crossref, openalex]
    if source.get("pmid"):
        plan.append(pubmed)
    if source.get("arxiv_id"):
        plan.append(arxiv)
    if not plan:
        source["verification"] = unchecked_verification(
            "NOT_ATTEMPTED", "no DOI, PMID or arXiv identifier to resolve")
        return
    observations, texts = [], []
    for adapter in plan:
        name = adapter.__name__
        try:
            result = adapter(fetcher, source)
        except FetchError as exc:
            observations.append({"resolver": name, "outcome": "error",
                                 "reason": str(exc)})
            continue
        except (AttributeError, TypeError, KeyError, IndexError) as exc:
            # Backstop for a response shape no check above anticipated: the
            # registry left this source unchecked, which fails closed.
            observations.append({"resolver": name, "outcome": "error",
                                 "reason": "%s: unexpected response (%s: %s)"
                                 % (name, type(exc).__name__, exc)})
            continue
        text = result.pop("text", None)
        if text and result["identity_status"] == "matched":
            texts.append((name, text, result.get("version")))
        result["outcome"] = "answered"
        # An expression of concern is neither clear nor retracted.
        result["concern"] = result["retraction_status"] == "concern"
        if result["concern"]:
            result["retraction_status"] = "unknown"
        observations.append(result)
    identity, retraction, notes = combine(observations, source.get("year"))
    answered = any(o["outcome"] == "answered" for o in observations)
    complete = all(o["outcome"] == "answered" and not o.get("incomplete")
                   for o in observations)
    if not answered:
        resolver_status = "UNVERIFIED_OFFLINE"
    elif complete:
        resolver_status = "RESOLVED"
    else:
        resolver_status = "PARTIAL"
        notes.append("resolution partial: a registry errored or left its "
                     "retraction check incomplete")
    reasons = [r for o in observations for r in
               (o.get("reasons") or ([o["reason"]] if o.get("reason") else []))]
    source["verification"] = {
        "identity_status": identity, "retraction_status": retraction,
        "checked_at": iso(now) if answered else None,
        "resolver_status": resolver_status,
        "reasons": reasons + notes, "notes": notes,
        "observations": observations}
    source.pop("fetched_text", None)
    if texts:
        origin, text, version = texts[0]
        source["fetched_text"] = {"origin": origin, "text": text,
                                  "sha256": sha256_text(text),
                                  "fetched_at": iso(now), "version": version}


# --------------------------------------------------------------------------
# Offline assessment
# --------------------------------------------------------------------------

def normalize_whitespace(text):
    return " ".join(text.split())


def load_pins(values):
    """Parse repeatable `--pinned-text SOURCE_ID=PATH` into operator pins.

    The file is read here, outside the producer packet, and hashed; only
    text the operator names this way (or a registry abstract) can verify a
    quote.
    """
    pins = {}
    for value in values or []:
        source_id, sep, path = value.partition("=")
        if not sep or not ID_RE.match(source_id) or not path:
            raise SchemaError("--pinned-text must be SOURCE_ID=PATH, got %r" % value)
        if source_id in pins:
            raise SchemaError("--pinned-text names source %r twice" % source_id)
        with open(path, "rb") as handle:
            raw = handle.read()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SchemaError("--pinned-text %s is not UTF-8: %s" % (path, exc))
        pins[source_id] = {"basis": OPERATOR_PINNED, "path": path, "text": text,
                           "sha256": sha256_text(text)}
    return pins


def assess(document, now, max_age_days, normalize=False, pins=None):
    """Derive per-source and per-claim verdicts. Pure; never touches network."""
    check_artifact(document)
    pins = pins or {}
    unknown = sorted(set(pins) - {s["source_id"] for s in document["sources"]})
    if unknown:
        raise SchemaError("--pinned-text names unknown source(s): %s"
                          % ", ".join(unknown))
    window = dt.timedelta(days=max_age_days)
    sources = {}
    for source in document["sources"]:
        verification = source.get("verification") or unchecked_verification(
            "NOT_ATTEMPTED")
        identity = verification["identity_status"]
        retraction = verification["retraction_status"]
        reasons = list(verification.get("reasons") or [])
        freshness = "unchecked"
        if verification.get("checked_at"):
            checked = parse_time(verification["checked_at"], "checked_at")
            if checked > now + dt.timedelta(minutes=5):
                freshness = "stale"
                reasons.append("checked_at %s is in the future" % verification["checked_at"])
            elif now - checked > window:
                freshness = "stale"
                reasons.append("checked_at %s is older than %d days"
                               % (verification["checked_at"], max_age_days))
            else:
                freshness = "fresh"
        effective = retraction
        if freshness == "stale" and retraction != "retracted":
            effective = "stale"
        elif freshness == "unchecked" and retraction != "retracted":
            effective = "unknown"  # an untimed observation clears nothing
        # `texts` holds only authoritative text. Producer source_text is an
        # untrusted excerpt: digest-checked, used to explain a miss, never
        # able to grant QUOTE_VERIFIED.
        texts, digest_problems, producer_text = [], [], None
        excerpt = source.get("source_text")
        if excerpt is not None:
            if sha256_text(excerpt) != source.get("source_text_sha256"):
                digest_problems.append("source_text does not match source_text_sha256")
            else:
                producer_text = excerpt
        fetched = source.get("fetched_text")
        if fetched is not None:
            if sha256_text(fetched["text"]) != fetched["sha256"]:
                digest_problems.append("fetched_text does not match its sha256")
            else:
                texts.append(("resolver:" + fetched["origin"], fetched["text"]))
        pin = pins.get(source["source_id"])
        if pin is not None:
            texts.append((pin["basis"], pin["text"]))
        sources[source["source_id"]] = {
            "source_id": source["source_id"], "identity_status": identity,
            "retraction_status": effective, "retraction_observed": retraction,
            "freshness": freshness, "checked_at": verification.get("checked_at"),
            "resolver_status": verification.get("resolver_status"),
            "digest_problems": digest_problems, "reasons": reasons,
            "operator_pinned": ({k: pin[k] for k in ("basis", "path", "sha256")}
                                if pin else None),
            "texts": texts, "producer_text": producer_text}
    claims = []
    for claim in document["claims"]:
        source = sources[claim["source_id"]]
        quote_status, basis, match = quote_check(
            claim.get("exact_quote"), source["texts"], normalize,
            source["producer_text"])
        reasons = []
        if source["digest_problems"]:
            eligibility = "BLOCKED_DIGEST"
            reasons += source["digest_problems"]
        elif source["retraction_status"] == "retracted":
            eligibility = "BLOCKED_RETRACTED"
        elif source["identity_status"] == "mismatch":
            eligibility = "BLOCKED_MISMATCH"
        elif source["identity_status"] == "not_found":
            eligibility = "BLOCKED_NOT_FOUND"
        elif source["retraction_status"] == "stale":
            eligibility = "BLOCKED_STALE"
        elif source["identity_status"] != "matched":
            eligibility = "UNVERIFIED"
            reasons.append("identity unchecked (%s)" % source["resolver_status"])
        elif source["retraction_status"] not in ("clear", "corrected"):
            eligibility = "UNVERIFIED"
            reasons.append("retraction status %s" % source["retraction_status"])
        elif source["resolver_status"] != "RESOLVED":
            eligibility = "UNVERIFIED"
            reasons.append("registry resolution %s" % source["resolver_status"])
        elif quote_status != "QUOTE_VERIFIED":
            eligibility = "UNVERIFIED"
            reasons.append(quote_status)
            if basis == PRODUCER_ONLY:
                reasons.append(
                    "quote appears only in producer-supplied source_text, which "
                    "never verifies a quote%s; pin authoritative text with "
                    "--pinned-text" % (" and is absent from the registry text"
                                       if source["texts"] else ""))
        else:
            eligibility = "SUPPORTED"
        if eligibility.startswith("BLOCKED_") and eligibility != "BLOCKED_DIGEST":
            reasons += source["reasons"]
        claims.append({"claim_id": claim["claim_id"], "source_id": claim["source_id"],
                       "relation": claim["relation"],
                       "exact_statement": claim["exact_statement"],
                       "exact_quote": claim.get("exact_quote"),
                       "quote_status": quote_status, "quote_basis": basis,
                       "quote_match": match, "eligibility": eligibility,
                       "eligibility_reasons": reasons})
    return sources, claims


def _find(quote, texts, normalize):
    for basis, text in texts:
        if quote in text:
            return basis, "exact"
    if normalize:
        wanted = normalize_whitespace(quote)
        for basis, text in texts:
            if wanted and wanted in normalize_whitespace(text):
                return basis, "whitespace-normalized"
    return None, None


def quote_check(quote, texts, normalize, producer_text=None):
    """QUOTE_VERIFIED only for a verbatim substring of authoritative text.

    `texts` is registry-fetched or operator-pinned text. A quote found only
    in the producer's own source_text stays QUOTE_UNVERIFIED with basis
    `producer-only`, so the record says why it was not verified.
    """
    if not quote:
        return "NO_QUOTE", None, None
    basis, match = _find(quote, texts, normalize)
    if basis is not None:
        return "QUOTE_VERIFIED", basis, match
    if producer_text is not None:
        basis, match = _find(quote, [(PRODUCER_ONLY, producer_text)], normalize)
        if basis is not None:
            return "QUOTE_UNVERIFIED", basis, match
    return "QUOTE_UNVERIFIED", None, None


def summary(document, sources, claims, now, max_age_days, normalize):
    counts = {}
    for claim in claims:
        counts[claim["eligibility"]] = counts.get(claim["eligibility"], 0) + 1
    return {
        "schema": SCHEMA, "mode": document["mode"],
        "assessed_at": iso(now), "max_age_days": max_age_days,
        "quote_match": "whitespace-normalized" if normalize else "exact",
        "artifact_sha256": canonical_digest(document),
        "sources": [{k: v for k, v in s.items()
                     if k not in ("texts", "producer_text")}
                    for s in sources.values()],
        "claims": [{k: c[k] for k in ("claim_id", "source_id", "eligibility",
                                      "quote_status", "quote_basis",
                                      "eligibility_reasons")} for c in claims],
        "counts": counts,
        "blocking": sum(1 for c in claims if c["eligibility"] in BLOCKING),
    }


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

def cell(text, cap=None):
    """One safe Markdown table cell: single line, no pipes, no raw HTML."""
    if text is None:
        return "-"
    flat = " ".join(str(text).split())
    if cap is not None and len(flat) > cap:
        flat = flat[:cap - 1].rstrip() + "…"
    flat = flat.replace("\\", "\\\\").replace("|", "\\|").replace("`", "'")
    return flat.replace("<", "&lt;").replace(">", "&gt;") or "-"


def render(document, now, max_age_days, normalize, pins=None):
    sources, claims = assess(document, now, max_age_days, normalize, pins)
    by_id = {s["source_id"]: s for s in document["sources"]}
    supported = [c for c in claims if c["eligibility"] == "SUPPORTED"]
    quarantined = [c for c in claims if c["eligibility"] != "SUPPORTED"]
    lines = []
    if document["mode"] == "unavailable" or not supported:
        lines.append(NOT_PERFORMED.rstrip("\n"))
    else:
        lines += ["## Literature Grounding", "",
                  "Verified claims below passed identity, retraction and "
                  "verbatim-quote checks. Whether each quote supports its claim "
                  "is the committee's or owner's judgment, not this tool's.", "",
                  "| claim_id | relation | exact_statement | source_id | link | "
                  "identity_status | retraction_status | quote_status | excerpt |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for claim in supported:
            source = sources[claim["source_id"]]
            lines.append("| %s |" % " | ".join((
                cell(claim["claim_id"]), cell(claim["relation"]),
                cell(claim["exact_statement"]), cell(claim["source_id"]),
                cell(link_for(by_id[claim["source_id"]])),
                cell(source["identity_status"]), cell(source["retraction_status"]),
                cell("%s (%s, %s)" % (claim["quote_status"], claim["quote_basis"],
                                      claim["quote_match"])),
                cell(claim["exact_quote"], EXCERPT_CAP))))
    flagged_sources = [s for s in sources.values()
                       if s["digest_problems"] or s["retraction_status"] in
                       ("retracted", "stale") or s["identity_status"] in
                       ("mismatch", "not_found")]
    if quarantined or flagged_sources:
        lines += ["", "### Quarantined / Unverified Leads", "",
                  "Not evidence. Listed so the committee sees what was "
                  "rejected and why; quotes are withheld.", "",
                  "| claim_id | eligibility | source_id | identity_status | "
                  "retraction_status | quote_status | reason |",
                  "|---|---|---|---|---|---|---|"]
        for claim in quarantined:
            source = sources[claim["source_id"]]
            lines.append("| %s |" % " | ".join((
                cell(claim["claim_id"]), cell(claim["eligibility"]),
                cell(claim["source_id"]), cell(source["identity_status"]),
                cell(source["retraction_status"]), cell(claim["quote_status"]),
                cell("; ".join(claim["eligibility_reasons"]) or None, EXCERPT_CAP))))
        for source in flagged_sources:
            lines.append("| %s |" % " | ".join((
                "-", "source", cell(source["source_id"]),
                cell(source["identity_status"]), cell(source["retraction_status"]),
                "-", cell("; ".join(source["digest_problems"] + source["reasons"])
                          or None, EXCERPT_CAP))))
    lines += ["", "Artifact `%s` sha256 `%s`; mode `%s`; assessed %s; retraction "
              "checks expire after %d days; quote match %s." % (
                  SCHEMA, canonical_digest(document), document["mode"], iso(now),
                  max_age_days, "whitespace-normalized" if normalize else "exact")]
    pinned = [s for s in sources.values() if s["operator_pinned"]]
    if pinned:
        lines[-1] += " Operator-pinned text: %s." % ", ".join(
            "%s sha256 `%s`" % (cell(s["source_id"]), s["operator_pinned"]["sha256"])
            for s in pinned)
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _now(args):
    return parse_time(args.now, "--now") if getattr(args, "now", None) else utcnow()


def cmd_ingest(args):
    now = _now(args)
    missing = not args.input or not os.path.exists(args.input)
    if args.unavailable or (missing and args.allow_missing):
        reason = ("--unavailable requested" if args.unavailable
                  else "no literature packet configured")
        write_json(args.output, unavailable_artifact(args.query, now, reason))
        print("Literature grounding: not performed (%s)" % reason)
        return 0
    if not args.input:
        raise SchemaError("ingest needs --input, --unavailable or --allow-missing")
    with open(args.input, "rb") as handle:
        raw = handle.read()
    packet = load_json(args.input)
    artifact = normalize_packet(packet, hashlib.sha256(raw).hexdigest())
    write_json(args.output, artifact)
    print(json.dumps({"schema": SCHEMA, "mode": artifact["mode"],
                      "sources": len(artifact["sources"]),
                      "claims": len(artifact["claims"]),
                      "stripped_fields": artifact["ingest"]["stripped_fields"]},
                     sort_keys=True))
    return 0


def cmd_resolve(args):
    now = _now(args)
    document = check_artifact(load_json(args.input))
    fetcher = Fetcher(delay=args.delay)
    if not args.online:
        for source in document["sources"]:
            if (source.get("verification") or {}).get("resolver_status") is None:
                source["verification"] = unchecked_verification("NOT_ATTEMPTED")
        sys.stderr.write("resolve: --online not given; no network contacted, "
                         "sources stay unchecked\n")
    else:
        for source in document["sources"]:
            resolve_source(fetcher, source, now)
    write_json(args.output, document)
    print(json.dumps({"schema": SCHEMA, "online": bool(args.online),
                      "requests": fetcher.requests,
                      "sources": {s["source_id"]: {
                          k: s["verification"][k] for k in (
                              "identity_status", "retraction_status",
                              "resolver_status")} for s in document["sources"]}},
                     sort_keys=True))
    return 0


def cmd_validate(args):
    now = _now(args)
    document = load_json(args.input)
    sources, claims = assess(document, now, args.max_age_days,
                             args.normalize_whitespace, load_pins(args.pinned_text))
    report = summary(document, sources, claims, now, args.max_age_days,
                     args.normalize_whitespace)
    if args.output:
        derived = {c["claim_id"]: c for c in claims}
        for claim in document["claims"]:
            for key in CLAIM_DERIVED:
                claim[key] = derived[claim["claim_id"]][key]
        for source in document["sources"]:
            assessed = sources[source["source_id"]]
            source["assessment"] = {k: assessed[k] for k in (
                "retraction_status", "freshness", "digest_problems",
                "operator_pinned")}
            source["assessment"]["assessed_at"] = iso(now)
        write_json(args.output, document)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 1 if args.strict and report["blocking"] else 0


def cmd_render(args):
    now = _now(args)
    if args.allow_missing and not os.path.exists(args.input):
        text = NOT_PERFORMED
    else:
        text = render(load_json(args.input), now, args.max_age_days,
                      args.normalize_whitespace, load_pins(args.pinned_text))
    if args.output:
        write_text(args.output, text)
    else:
        sys.stdout.write(text)
    return 0


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    ingest = sub.add_parser("ingest", help="normalize a producer packet (offline)")
    ingest.add_argument("--input")
    ingest.add_argument("--output", required=True)
    ingest.add_argument("--unavailable", action="store_true")
    ingest.add_argument("--allow-missing", action="store_true")
    ingest.add_argument("--query", help="kept locally; never sent anywhere")
    ingest.set_defaults(func=cmd_ingest)

    resolve = sub.add_parser("resolve", help="check identifiers against public "
                             "registries (network only with --online)")
    resolve.add_argument("--input", required=True)
    resolve.add_argument("--output", required=True)
    resolve.add_argument("--online", action="store_true")
    resolve.add_argument("--delay", type=float, default=DEFAULT_DELAY,
                         help="seconds between requests")
    resolve.set_defaults(func=cmd_resolve)

    for name, func, text in (("validate", cmd_validate, "offline checks"),
                             ("render", cmd_render, "offline Markdown")):
        command = sub.add_parser(name, help=text)
        command.add_argument("--input", required=True)
        command.add_argument("--output")
        command.add_argument("--max-age-days", type=int,
                             default=DEFAULT_MAX_AGE_DAYS)
        command.add_argument("--normalize-whitespace", action="store_true",
                             help="match quotes after collapsing whitespace runs")
        command.add_argument("--pinned-text", action="append", default=[],
                             metavar="SOURCE_ID=PATH",
                             help="operator-pinned authoritative text for a "
                             "source; repeatable. The only way besides a "
                             "registry abstract to verify a quote")
        command.set_defaults(func=func)
        if name == "validate":
            command.add_argument("--strict", action="store_true")
        else:
            command.add_argument("--allow-missing", action="store_true")
    for command in (ingest, resolve, sub.choices["validate"], sub.choices["render"]):
        command.add_argument("--now", help="assessment time (ISO 8601) for replay")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if getattr(args, "max_age_days", 1) < 1:
        sys.stderr.write("literature: --max-age-days must be at least 1\n")
        return 2
    try:
        return args.func(args)
    except SchemaError as exc:
        sys.stderr.write("literature: %s\n" % exc)
        return 2
    except OSError as exc:
        sys.stderr.write("literature: %s\n" % exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
