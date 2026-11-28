# Literature grounding details

The generated declarations in `../SKILL.md` are the decision surface. This file
explains the optional literature grounding workflow and its verification tiers. <!-- declaration: placement.reference-elaboration -->

## Workflow

Grounding is optional. An external producer such as Robin, PaperQA2, Biomni, an
MCP server or a web search writes a JSON packet of leads; brood-lord bundles no
retrieval tool and no model call. `literature.py` is standard-library Python.

```sh
L="$P/scripts/literature.py"
python3 "$L" ingest --input packet.json --output .swarm/literature.json --allow-missing
python3 "$L" resolve --input .swarm/literature.json --output .swarm/literature.json --online
python3 "$L" validate --input .swarm/literature.json --pinned-text S1=paper-s1.txt
python3 "$L" render --input .swarm/literature.json --allow-missing \
  --pinned-text S1=paper-s1.txt >> design-input.md
```

`--pinned-text SOURCE_ID=PATH` is optional and repeatable. It names a local file
the operator vouches for as the source's text (for example the paper's abstract
or a section copied from the publisher). Pass the same pins to `validate` and
`render`: both recompute eligibility, and neither stores a pin for later.

Without a packet, `ingest --allow-missing` writes a `mode="unavailable"` artifact
and `render` prints the `not performed` block; neither opens a socket, both exit 0,
and the planning flow continues unchanged. <!-- declaration: plan.literature-grounding -->
The same rendered Markdown can be appended to a `brood-conclave` `brief.md`.

`resolve` is the one networked step and it opens no socket without `--online`. <!-- declaration: plan.literature-grounding -->
It sends only DOI, PMID and arXiv identifiers to an HTTPS allowlist (Crossref, <!-- declaration: plan.literature-grounding -->
OpenAlex, PubMed E-utilities, the arXiv API); query and project text stay local.
A timeout, HTTP error, rate limit or response that is not the expected JSON <!-- declaration: plan.literature-grounding -->
object shape is an `error` observation and `resolve` still exits 0. That
includes a PubMed HTTP 200 body carrying an `error` envelope or lacking a
`result` object with the PMID in `uids`, a PubMed per-record `error` other than
NCBI's missing-document or invalid-uid message, an arXiv Atom entry titled `Error` or with an `/api/errors` id, and a non-boolean
OpenAlex `is_retracted` or a present non-boolean `is_pulled` (including `null`).
When every registry errors the source stays
`unchecked` with `resolver_status` `UNVERIFIED_OFFLINE`; when some answer and
another errors or leaves its retraction check incomplete, `resolver_status` is
`PARTIAL`. An HTTP 429 stops further requests to that host for the run.

## Registry coverage

Crossref indexes Crossref DOIs. A DataCite DOI (datasets, Zenodo, many
preprint servers) is legitimately absent from Crossref and resolves through
OpenAlex, whose `is_retracted` and `is_pulled` flags still carry the retraction
check (OpenAlex aggregates Retraction Watch). When Crossref answers 404 and
OpenAlex matches the record, `verification.notes` records `crossref_not_indexed`
and the source can still be `matched` and `clear`. A source is `not_found` when
every queried registry answers with no record. A 404 from one registry beside an
error from another leaves the source `unchecked` and `PARTIAL`, so its claims
stay `UNVERIFIED` rather than `BLOCKED_NOT_FOUND`.

## Packet shape

```json
{"query": "kept local", "as_of": "2026-11-27T00:00:00Z", "mode": "packet",
 "producer": {"name": "paperqa2"},
 "sources": [{"source_id": "S1", "doi": "10.1234/example", "pmid": "31415926",
              "arxiv_id": "2101.01234", "title": "Cited title",
              "authors": ["Ada Example"], "year": 2020,
              "source_text": "optional producer excerpt (untrusted)"}],
 "claims": [{"claim_id": "C1", "relation": "supports",
             "exact_statement": "What the plan relies on.",
             "source_id": "S1", "exact_quote": "verbatim words"}]}
```

`relation` is `supports`, `contradicts`, `qualifies` or `context`. Ingest drops
every other field, including producer `verified`, `quote_status`, `eligibility` <!-- declaration: plan.literature-grounding -->
and `verification` claims, and lists them under `ingest.stripped_fields`;
producers are untrusted leads. It binds producer `source_text` to
`source_text_sha256` so a later edit blocks the claim (`BLOCKED_DIGEST`), but
that text is an untrusted excerpt and never verifies a quote. <!-- declaration: plan.literature-grounding -->

## Three tiers

- `identity_status` (`matched`, `mismatch`, `not_found`, `unchecked`) compares the
  cited title, first author and identifier with each registry record, and the
  cited year with the years all answering registries report. Titles and names
  compare casefolded with combining diacritics dropped (`Müller` matches
  `Muller`); titles compare as alphanumeric token sequences after HTML entities and
  tags are dropped; the registry's first-author family name has to appear as whole <!-- declaration: plan.literature-grounding -->
  tokens in the cited first author (a PubMed `CollectiveName` consortium keeps
  its author position and its whole name); a versioned arXiv id is compared with that
  version. The year matches when any registry reports it, or when it is within
  two years of a reported year and identifier, title and first author all
  matched with no registry disagreeing (online-first versus print-issue year,
  noted in `verification.notes`); a gap of three or more years, or a two-year
  gap without that corroboration, is a `mismatch`. A
  source with no title on either side stays `unchecked`, and one disagreeing
  registry makes the source `mismatch`.
- `retraction_status` (`clear`, `retracted`, `corrected`, `unknown`) is what the
  registries reported at `checked_at`. Crossref `updated-by` on the cited work
  (where Retraction Watch records appear) and `update-to` on a notice record,
  a Crossref title prefixed `RETRACTED:` or `[Retracted]`, OpenAlex `is_retracted`
  and `is_pulled`, PubMed publication types and comment links, and a withdrawal
  comment on the latest arXiv version all count. An expression of concern, a
  registry that errored, or a PubMed record whose efetch detail could not be read
  makes the source `unknown` even when another registry reports `clear`; a
  positive `retracted` or `corrected` report from another registry still stands.
- `quote_status` (`QUOTE_VERIFIED`, `QUOTE_UNVERIFIED`, `NO_QUOTE`) is <!-- declaration: plan.literature-grounding -->
  `QUOTE_VERIFIED` only for a verbatim substring of authoritative text: a PubMed <!-- declaration: plan.literature-grounding -->
  or arXiv abstract fetched by `resolve` (digest-checked), or a `--pinned-text`
  file (basis `operator-pinned`, its sha256 in the output). Metadata, producer
  flags and producer `source_text` never grant it. A quote that appears in producer <!-- declaration: plan.literature-grounding -->
  text but in no authoritative text stays `QUOTE_UNVERIFIED`, with basis
  `producer-only` and a reason saying so. <!-- declaration: plan.literature-grounding -->
  `--normalize-whitespace` collapses whitespace runs in both strings first, and
  the output says so.

## Eligibility

`validate` and `render` derive one eligibility per claim, first match wins:
`BLOCKED_DIGEST` (pinned or fetched text changed after its digest), then
`BLOCKED_RETRACTED`, `BLOCKED_MISMATCH`, `BLOCKED_NOT_FOUND`, `BLOCKED_STALE` (a
check older than `--max-age-days`, default 30), then `UNVERIFIED` (unchecked
identity, unknown or untimed retraction state, `resolver_status` other than
`RESOLVED`, or no verified quote),
else `SUPPORTED`. A `corrected` source can still be `SUPPORTED`; the table shows
the status. `validate --strict` exits 1 when any claim is `BLOCKED_*`; malformed
JSON or a schema error exits 2.

`render` recomputes eligibility from the evidence and never reads a stored <!-- declaration: plan.literature-grounding -->
verdict. It prints a table of `SUPPORTED` claims with link, the three statuses and
a capped excerpt, then a `Quarantined / Unverified Leads` table that names every
other claim and flagged source with its reason and withholds its quote, and ends
with the artifact digest and assessment time.

## Known gaps

- `QUOTE_VERIFIED` on `operator-pinned` text proves fidelity to that file only; <!-- declaration: plan.literature-grounding -->
  the operator vouches that it is the paper's text, and the table and footer name
  the basis and digest.
- Crossref and OpenAlex abstracts are not fetched. A source cited by DOI alone
  reaches `SUPPORTED` through `--pinned-text`, or through a PMID or arXiv id
  whose abstract `resolve` fetches.
- Registry observations sit in an editable file. They are attested by `resolve`
  at `checked_at`, like any receipt, and a hand edit can forge them.
- arXiv keeps no retraction registry, so `clear` from arXiv means the latest
  version carries no withdrawal comment.
- The two-year tolerance can accept a nearby wrong year for a work whose
  identifier, title and first author match; those checks still apply.
- Whether a verified quote supports its claim is never automated; the committee <!-- declaration: plan.literature-grounding -->
  or the owner judges it.
