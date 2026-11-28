#!/usr/bin/env python3
"""brood-project literature grounding: offline degradation and three-tier checks.

No test reaches the internet. Registry responses are synthetic fixtures served
through `literature.transport`, the script's single network seam, and every
offline path runs with both that seam and `socket.socket` patched to explode.
"""
import contextlib
import importlib.util
import io
import json
import socket
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from watchdog_guard import guarded_main  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills" / "brood-project" / "scripts" / "literature.py"
SPEC = importlib.util.spec_from_file_location("brood_project_literature", SCRIPT)
LIT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LIT)

NOW = "2026-11-28T12:00:00Z"
DOI = "10.1234/fixture.2020.001"
PMID = "31415926"
ARXIV = "2101.01234"
TITLE = "Synthetic regulators of a fixture pathway"
ABSTRACT = ("We measured the fixture pathway in synthetic cells. Knockdown of "
            "FIXA reduced reporter output by 40 percent across three replicates.")
QUOTE = "Knockdown of FIXA reduced reporter output by 40 percent"
SECRET = "PRIVATE-PROJECT-QUERY-TEXT"


def explode(*_args, **_kwargs):
    raise AssertionError("network touched")


def crossref_body(doi=DOI, title=TITLE, year=2020, updated_by=(), update_to=(),
                  family="Fixture", authors=None):
    message = {"DOI": doi.upper(), "title": [title],
               "issued": {"date-parts": [[year, 3, 1]]},
               "author": authors or [{"given": "Ada", "family": family}]}
    if updated_by:
        message["updated-by"] = list(updated_by)
    if update_to:
        message["update-to"] = list(update_to)
    return json.dumps({"status": "ok", "message": message}).encode()


def openalex_body(doi=DOI, title=TITLE, year=2020, is_retracted=False,
                  is_pulled=None):
    work = {"doi": "https://doi.org/" + doi, "title": title,
            "display_name": title, "publication_year": year,
            "is_retracted": is_retracted,
            "authorships": [{"author": {"display_name": "Ada Fixture"}}]}
    if is_pulled is not None:
        work["is_pulled"] = is_pulled
    return json.dumps(work).encode()


def esummary_body(pmid=PMID, title=TITLE, pubtype=("Journal Article",), doi=DOI):
    return json.dumps({"result": {"uids": [pmid], pmid: {
        "uid": pmid, "title": title + ".", "pubdate": "2020 Mar 1",
        "authors": [{"name": "Fixture A"}], "pubtype": list(pubtype),
        "articleids": [{"idtype": "doi", "value": doi}]}}}).encode()


def efetch_body(abstract=ABSTRACT, comments="", pmid=PMID):
    return ("""<?xml version="1.0" ?>
<!DOCTYPE PubmedArticleSet PUBLIC "-//NLM//DTD PubMedArticle, 1st January 2025//EN" "https://dtd.nlm.nih.gov/ncbi/pubmed/out/pubmed_250101.dtd">
<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>%s</PMID><Article>
<ArticleTitle>%s.</ArticleTitle>
<Abstract><AbstractText Label="RESULTS">%s</AbstractText></Abstract>
<AuthorList><Author><LastName>Fixture</LastName><ForeName>Ada</ForeName></Author></AuthorList>
<PublicationTypeList><PublicationType>Journal Article</PublicationType></PublicationTypeList>
</Article>%s</MedlineCitation></PubmedArticle></PubmedArticleSet>"""
            % (pmid, TITLE, abstract, comments)).encode()


def arxiv_entry(title=TITLE, comment="12 pages", version=2, abstract=ABSTRACT):
    wrapped = abstract.replace(" Knockdown", "\n  Knockdown")
    return """<entry><id>http://arxiv.org/abs/%sv%d</id>
<published>2021-01-05T00:00:00Z</published>
<title>%s</title>
<summary>  %s
</summary>
<author><name>Ada Fixture</name></author>
<arxiv:comment>%s</arxiv:comment>
</entry>""" % (ARXIV, version, title.replace(" of ", "\n  of "), wrapped, comment)


def arxiv_body(title=TITLE, comment="12 pages", version=2, entries=None):
    body = entries if entries is not None else [arxiv_entry(title, comment, version)]
    return ("""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
%s</feed>""" % "\n".join(body)).encode()


class Registry:
    """A stub registry keyed by URL prefix; records every requested URL."""

    def __init__(self, routes):
        self.routes = routes
        self.urls = []

    def __call__(self, url, timeout=None):
        self.urls.append(url)
        for prefix, answer in self.routes.items():
            if url.startswith(prefix):
                if isinstance(answer, BaseException):
                    raise answer
                return answer
        return 404, b""


CROSSREF = "https://api.crossref.org/works/"
OPENALEX = "https://api.openalex.org/works/"
ESUMMARY = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
EFETCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
ARXIV_API = "https://export.arxiv.org/api/query"


def clean_doi_routes(**overrides):
    routes = {CROSSREF: (200, crossref_body()), OPENALEX: (200, openalex_body())}
    routes.update(overrides)
    return routes


class LiteratureCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = guarded_main(lambda: LIT.main(list(argv)))
            except SystemExit as stop:
                code = stop.code
        return code, out.getvalue(), err.getvalue()

    @contextlib.contextmanager
    def no_network(self):
        with mock.patch.object(LIT, "transport", side_effect=explode) as seam, \
                mock.patch.object(socket, "socket", side_effect=explode), \
                mock.patch.object(socket, "create_connection", side_effect=explode):
            yield seam
        seam.assert_not_called()

    def packet(self, sources, claims, **extra):
        packet = {"query": SECRET, "as_of": "2026-11-27T00:00:00Z",
                  "mode": "packet", "producer": {"name": "fixture-producer"},
                  "sources": sources, "claims": claims}
        packet.update(extra)
        path = self.dir / "packet.json"
        path.write_text(json.dumps(packet))
        return path

    def source(self, **fields):
        base = {"source_id": "S1", "doi": DOI, "title": TITLE, "year": 2020,
                "authors": ["Ada Fixture"]}
        base.update(fields)
        return {k: v for k, v in base.items() if v is not None}

    def claim(self, **fields):
        base = {"claim_id": "C1", "relation": "supports",
                "exact_statement": "FIXA knockdown lowers reporter output.",
                "source_id": "S1", "exact_quote": QUOTE}
        base.update(fields)
        return {k: v for k, v in base.items() if v is not None}

    def ingest(self, sources, claims, **extra):
        packet = self.packet(sources, claims, **extra)
        artifact = self.dir / "literature.json"
        with self.no_network():
            code, out, err = self.run_cli("ingest", "--input", str(packet),
                                          "--output", str(artifact))
        self.assertEqual(code, 0, err)
        return artifact

    def resolve(self, artifact, routes, now=NOW):
        registry = Registry(routes)
        resolved = self.dir / "resolved.json"
        with mock.patch.object(LIT, "transport", side_effect=registry), \
                mock.patch.object(socket, "socket", side_effect=explode):
            code, out, err = self.run_cli("resolve", "--input", str(artifact),
                                          "--output", str(resolved), "--online",
                                          "--delay", "0", "--now", now)
        self.assertEqual(code, 0, err)
        return resolved, registry

    def validate(self, artifact, *flags):
        with self.no_network():
            code, out, err = self.run_cli("validate", "--input", str(artifact),
                                          "--now", NOW, *flags)
        self.assertIn(code, (0, 1), err)
        return code, json.loads(out)

    def render(self, artifact, *flags):
        with self.no_network():
            code, out, err = self.run_cli("render", "--input", str(artifact),
                                          "--now", NOW, *flags)
        self.assertEqual(code, 0, err)
        return out

    def eligibility(self, artifact, *flags):
        _code, report = self.validate(artifact, *flags)
        return {c["claim_id"]: c for c in report["claims"]}

    def pin(self, source_id="S1", text=ABSTRACT):
        """Operator-pinned authoritative text: `--pinned-text SOURCE_ID=PATH`."""
        path = self.dir / ("pinned-%s.txt" % source_id)
        path.write_text(text, encoding="utf-8")
        return ("--pinned-text", "%s=%s" % (source_id, path))


class TestUnavailable(LiteratureCase):
    def test_absent_packet_writes_unavailable_with_zero_network(self):
        artifact = self.dir / "literature.json"
        with self.no_network():
            code, out, err = self.run_cli(
                "ingest", "--allow-missing", "--input", str(self.dir / "absent.json"),
                "--output", str(artifact))
        self.assertEqual(code, 0, err)
        document = json.loads(artifact.read_text())
        self.assertEqual((document["mode"], document["sources"], document["claims"]),
                         ("unavailable", [], []))
        markdown = self.render(artifact)
        self.assertTrue(markdown.startswith(LIT.NOT_PERFORMED))
        self.assertIn("Literature grounding: not performed", markdown)
        self.assertNotIn("Quarantined", markdown)

    def test_unavailable_flag_and_missing_render_need_no_input(self):
        artifact = self.dir / "literature.json"
        with self.no_network():
            code, _out, err = self.run_cli("ingest", "--unavailable",
                                           "--output", str(artifact))
            self.assertEqual(code, 0, err)
            code, out, err = self.run_cli("render", "--allow-missing", "--input",
                                          str(self.dir / "never-written.json"))
        self.assertEqual(code, 0, err)
        self.assertEqual(out, LIT.NOT_PERFORMED)
        self.assertEqual(json.loads(artifact.read_text())["mode"], "unavailable")

    def test_ingest_without_any_input_choice_is_refused(self):
        with self.no_network():
            code, _out, err = self.run_cli("ingest", "--output",
                                           str(self.dir / "x.json"))
        self.assertEqual(code, 2)
        self.assertIn("--allow-missing", err)

    def test_unavailable_artifact_with_sources_is_a_schema_error(self):
        path = self.dir / "bad.json"
        path.write_text(json.dumps({"query": "", "as_of": NOW, "mode": "unavailable",
                                    "sources": [self.source()], "claims": []}))
        with self.no_network():
            code, _out, err = self.run_cli("ingest", "--input", str(path),
                                           "--output", str(self.dir / "o.json"))
        self.assertEqual(code, 2, err)


class TestOfflineCommands(LiteratureCase):
    def test_resolve_without_online_opens_no_socket(self):
        artifact = self.ingest([self.source()], [self.claim()])
        output = self.dir / "out.json"
        with self.no_network():
            code, out, err = self.run_cli("resolve", "--input", str(artifact),
                                          "--output", str(output))
        self.assertEqual(code, 0, err)
        self.assertIn("no network contacted", err)
        self.assertEqual(json.loads(out)["requests"], 0)
        verification = json.loads(output.read_text())["sources"][0]["verification"]
        self.assertEqual((verification["identity_status"],
                          verification["retraction_status"],
                          verification["resolver_status"]),
                         ("unchecked", "unknown", "NOT_ATTEMPTED"))

    def test_validate_and_render_never_call_transport_even_on_resolved_input(self):
        artifact = self.ingest([self.source(source_text=ABSTRACT)], [self.claim()])
        resolved, registry = self.resolve(artifact, clean_doi_routes())
        self.assertTrue(registry.urls)
        with self.no_network():
            code, out, err = self.run_cli("validate", "--input", str(resolved),
                                          "--now", NOW, "--strict", *self.pin())
            self.assertEqual(code, 0, err)
            code, out, err = self.run_cli("render", "--input", str(resolved),
                                          "--now", NOW, *self.pin())
            self.assertEqual(code, 0, err)
        self.assertIn("| C1 | supports |", out)

    def test_malformed_json_exits_2(self):
        bad = self.dir / "bad.json"
        bad.write_text("{not json")
        for command in (("ingest", "--input", str(bad), "--output",
                         str(self.dir / "o.json")),
                        ("validate", "--input", str(bad)),
                        ("render", "--input", str(bad)),
                        ("resolve", "--input", str(bad), "--output",
                         str(self.dir / "o.json"))):
            with self.subTest(command=command[0]), self.no_network():
                code, _out, err = self.run_cli(*command)
                self.assertEqual(code, 2)
                self.assertIn("not valid JSON", err)

    def test_schema_corruption_exits_2(self):
        cases = {
            "unknown source": ([self.source()], [self.claim(source_id="S9")]),
            "duplicate source": ([self.source(), self.source()], []),
            "string authors": ([self.source(authors="Ada Fixture")], []),
            "bad relation": ([self.source()], [self.claim(relation="proves")]),
            "bad doi": ([self.source(doi="not-a-doi")], []),
        }
        for name, (sources, claims) in cases.items():
            with self.subTest(case=name), self.no_network():
                path = self.packet(sources, claims)
                code, _out, err = self.run_cli("ingest", "--input", str(path),
                                               "--output", str(self.dir / "o.json"))
                self.assertEqual(code, 2, err)

    def test_validate_refuses_a_raw_producer_packet(self):
        path = self.packet([self.source()], [self.claim()])
        with self.no_network():
            code, _out, err = self.run_cli("validate", "--input", str(path))
        self.assertEqual(code, 2)
        self.assertIn("run ingest first", err)


class TestProducerFlagsAndQuotes(LiteratureCase):
    def test_producer_verification_claims_are_stripped_at_ingest(self):
        packet = self.packet(
            [dict(self.source(), verified=True,
                  verification={"identity_status": "matched",
                                "retraction_status": "clear",
                                "checked_at": NOW})],
            [dict(self.claim(), quote_status="QUOTE_VERIFIED",
                  eligibility="SUPPORTED", verified=True)])
        artifact = self.dir / "literature.json"
        with self.no_network():
            code, out, err = self.run_cli("ingest", "--input", str(packet),
                                          "--output", str(artifact))
        self.assertEqual(code, 0, err)
        stripped = json.loads(out)["stripped_fields"]
        for field in ("sources[0].verified", "sources[0].verification",
                      "claims[0].quote_status", "claims[0].eligibility",
                      "claims[0].verified"):
            self.assertIn(field, stripped)
        document = json.loads(artifact.read_text())
        self.assertEqual(document["claims"][0]["quote_status"], "QUOTE_UNVERIFIED")
        self.assertEqual(document["sources"][0]["verification"]["identity_status"],
                         "unchecked")
        claim = self.eligibility(artifact)["C1"]
        self.assertEqual(claim["eligibility"], "UNVERIFIED")
        self.assertEqual(claim["quote_status"], "QUOTE_UNVERIFIED")

    def test_quote_tiers_against_operator_pinned_text(self):
        artifact = self.ingest(
            [self.source()],
            [self.claim(claim_id="EXACT"),
             self.claim(claim_id="HALLUCINATED",
                        exact_quote="Knockdown of FIXA abolished reporter output"),
             self.claim(claim_id="NONE", exact_quote=None)])
        resolved, _ = self.resolve(artifact, clean_doi_routes())
        claims = self.eligibility(resolved, *self.pin())
        self.assertEqual(claims["EXACT"]["quote_status"], "QUOTE_VERIFIED")
        self.assertEqual(claims["EXACT"]["quote_basis"], "operator-pinned")
        self.assertEqual(claims["EXACT"]["eligibility"], "SUPPORTED")
        self.assertEqual(claims["HALLUCINATED"]["quote_status"], "QUOTE_UNVERIFIED")
        self.assertEqual(claims["HALLUCINATED"]["eligibility"], "UNVERIFIED")
        self.assertEqual(claims["NONE"]["quote_status"], "NO_QUOTE")
        self.assertEqual(claims["NONE"]["eligibility"], "UNVERIFIED")
        markdown = self.render(resolved, *self.pin())
        self.assertIn("| EXACT | supports |", markdown)
        self.assertIn("### Quarantined / Unverified Leads", markdown)
        self.assertIn("| HALLUCINATED | UNVERIFIED |", markdown)
        self.assertNotIn("abolished", markdown, "quarantined quotes are withheld")

    def test_metadata_match_alone_never_verifies_a_quote(self):
        artifact = self.ingest([self.source()], [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes())
        claim = self.eligibility(resolved)["C1"]
        self.assertEqual(claim["quote_status"], "QUOTE_UNVERIFIED")
        self.assertEqual(claim["eligibility"], "UNVERIFIED")
        self.assertTrue(self.render(resolved).startswith(LIT.NOT_PERFORMED))

    def test_tampered_pinned_text_blocks_and_fails_strict(self):
        artifact = self.ingest([self.source(source_text=ABSTRACT)], [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes())
        document = json.loads(resolved.read_text())
        document["sources"][0]["source_text"] += " Added later."
        resolved.write_text(json.dumps(document))
        code, report = self.validate(resolved, "--strict")
        self.assertEqual(code, 1)
        self.assertEqual(report["claims"][0]["eligibility"], "BLOCKED_DIGEST")

    def test_ingest_refuses_a_declared_digest_that_disagrees(self):
        path = self.packet([self.source(source_text=ABSTRACT,
                                        source_text_sha256="0" * 64)], [])
        with self.no_network():
            code, _out, err = self.run_cli("ingest", "--input", str(path),
                                           "--output", str(self.dir / "o.json"))
        self.assertEqual(code, 2)
        self.assertIn("does not match", err)


class TestCrossrefAndOpenAlex(LiteratureCase):
    def test_crossref_updated_by_retraction_watch_blocks_supported(self):
        notice = {"DOI": "10.1234/retraction.notice", "type": "retraction",
                  "source": "retraction-watch", "label": "Retraction",
                  "updated": {"date-parts": [[2023, 5, 1]]}}
        artifact = self.ingest([self.source(source_text=ABSTRACT)], [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes(**{
            CROSSREF: (200, crossref_body(updated_by=[notice]))}))
        verification = json.loads(resolved.read_text())["sources"][0]["verification"]
        self.assertEqual(verification["retraction_status"], "retracted")
        self.assertTrue(any("retraction-watch" in r for r in verification["reasons"]))
        claim = self.eligibility(resolved, *self.pin())["C1"]
        self.assertEqual(claim["quote_status"], "QUOTE_VERIFIED")
        self.assertEqual(claim["eligibility"], "BLOCKED_RETRACTED")
        markdown = self.render(resolved, *self.pin())
        self.assertTrue(markdown.startswith(LIT.NOT_PERFORMED))
        self.assertIn("| C1 | BLOCKED_RETRACTED |", markdown)

    def test_crossref_update_to_marks_a_cited_notice(self):
        target = {"DOI": "10.1234/original", "type": "retraction"}
        artifact = self.ingest([self.source(source_text=ABSTRACT)], [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes(**{
            CROSSREF: (200, crossref_body(update_to=[target]))}))
        self.assertEqual(self.eligibility(resolved)["C1"]["eligibility"],
                         "BLOCKED_RETRACTED")

    def test_crossref_correction_is_reported_but_not_blocking(self):
        notice = {"DOI": "10.1234/erratum", "type": "correction"}
        artifact = self.ingest([self.source(source_text=ABSTRACT)], [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes(**{
            CROSSREF: (200, crossref_body(updated_by=[notice]))}))
        claim = self.eligibility(resolved, *self.pin())["C1"]
        self.assertEqual(claim["eligibility"], "SUPPORTED")
        self.assertIn("| corrected |", self.render(resolved, *self.pin()))

    def test_expression_of_concern_is_not_clear(self):
        notice = {"DOI": "10.1234/eoc", "type": "expression_of_concern"}
        artifact = self.ingest([self.source(source_text=ABSTRACT)], [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes(**{
            CROSSREF: (200, crossref_body(updated_by=[notice]))}))
        claim = self.eligibility(resolved)["C1"]
        self.assertEqual(claim["eligibility"], "UNVERIFIED")
        self.assertIn("retraction status unknown", claim["eligibility_reasons"])

    def test_openalex_retracted_and_pulled_each_block(self):
        for name, body in (("is_retracted", openalex_body(is_retracted=True)),
                           ("is_pulled", openalex_body(is_pulled=True))):
            with self.subTest(flag=name):
                artifact = self.ingest([self.source(source_text=ABSTRACT)],
                                       [self.claim()])
                resolved, _ = self.resolve(artifact, clean_doi_routes(**{
                    OPENALEX: (200, body)}))
                verification = json.loads(
                    resolved.read_text())["sources"][0]["verification"]
                self.assertEqual(verification["retraction_status"], "retracted")
                self.assertIn("OpenAlex: %s=true" % name, verification["reasons"])
                self.assertEqual(self.eligibility(resolved)["C1"]["eligibility"],
                                 "BLOCKED_RETRACTED")

    def test_title_year_or_author_disagreement_is_a_mismatch(self):
        cases = {"title": {CROSSREF: (200, crossref_body(
                     title="An unrelated paper on soil"))},
                 # The year is judged across registries, so both disagree.
                 "year": {CROSSREF: (200, crossref_body(year=1999)),
                          OPENALEX: (200, openalex_body(year=1999))},
                 "author": {CROSSREF: (200, crossref_body(family="Someoneelse"))}}
        for name, routes in cases.items():
            with self.subTest(field=name):
                artifact = self.ingest([self.source()], [self.claim()])
                resolved, _ = self.resolve(artifact, clean_doi_routes(**routes))
                self.assertEqual(
                    self.eligibility(resolved, *self.pin())["C1"]["eligibility"],
                    "BLOCKED_MISMATCH")

    def test_unknown_doi_is_not_found(self):
        artifact = self.ingest([self.source(source_text=ABSTRACT)], [self.claim()])
        resolved, _ = self.resolve(artifact, {})
        self.assertEqual(self.eligibility(resolved)["C1"]["eligibility"],
                         "BLOCKED_NOT_FOUND")

    def test_only_public_identifiers_reach_allowlisted_https_hosts(self):
        artifact = self.ingest(
            [self.source(pmid=PMID, arxiv_id=ARXIV, source_text=ABSTRACT)],
            [self.claim()])
        _resolved, registry = self.resolve(artifact, clean_doi_routes(**{
            ESUMMARY: (200, esummary_body()), EFETCH: (200, efetch_body()),
            ARXIV_API: (200, arxiv_body())}))
        self.assertEqual(len(registry.urls), 5)
        for url in registry.urls:
            self.assertTrue(url.startswith("https://"), url)
            self.assertIn(url.split("/")[2], LIT.ALLOWED_HOSTS)
            for private in (SECRET, "FIXA", TITLE.split()[0], "fixture-producer"):
                self.assertNotIn(private, url)

    def test_fetcher_refuses_hosts_outside_the_allowlist(self):
        fetcher = LIT.Fetcher(delay=0)
        with mock.patch.object(LIT, "transport", side_effect=explode):
            for url in ("http://api.crossref.org/works/x",
                        "https://example.org/works/x"):
                with self.subTest(url=url):
                    with self.assertRaises(LIT.FetchError):
                        fetcher.get(url)


class TestPubMed(LiteratureCase):
    def pubmed_source(self, **fields):
        return self.source(doi=None, pmid=PMID, **fields)

    def test_retracted_publication_blocks(self):
        artifact = self.ingest([self.pubmed_source()], [self.claim()])
        resolved, _ = self.resolve(artifact, {
            ESUMMARY: (200, esummary_body(pubtype=("Journal Article",
                                                   "Retracted Publication"))),
            EFETCH: (200, efetch_body())})
        verification = json.loads(resolved.read_text())["sources"][0]["verification"]
        self.assertEqual(verification["retraction_status"], "retracted")
        self.assertEqual(self.eligibility(resolved)["C1"]["eligibility"],
                         "BLOCKED_RETRACTED")

    def test_retraction_comment_in_efetch_blocks(self):
        comment = ('<CommentsCorrectionsList><CommentsCorrections RefType='
                   '"RetractionIn"><PMID>99999999</PMID></CommentsCorrections>'
                   '</CommentsCorrectionsList>')
        artifact = self.ingest([self.pubmed_source()], [self.claim()])
        resolved, _ = self.resolve(artifact, {
            ESUMMARY: (200, esummary_body()),
            EFETCH: (200, efetch_body(comments=comment))})
        self.assertEqual(self.eligibility(resolved)["C1"]["eligibility"],
                         "BLOCKED_RETRACTED")

    def test_clean_abstract_verifies_a_verbatim_quote(self):
        artifact = self.ingest([self.pubmed_source()], [self.claim()])
        resolved, _ = self.resolve(artifact, {
            ESUMMARY: (200, esummary_body()), EFETCH: (200, efetch_body())})
        fetched = json.loads(resolved.read_text())["sources"][0]["fetched_text"]
        self.assertEqual(fetched["origin"], "pubmed")
        self.assertEqual(fetched["text"], ABSTRACT)
        self.assertEqual(fetched["sha256"], LIT.sha256_text(ABSTRACT))
        claim = self.eligibility(resolved)["C1"]
        self.assertEqual((claim["quote_status"], claim["quote_basis"],
                          claim["eligibility"]),
                         ("QUOTE_VERIFIED", "resolver:pubmed", "SUPPORTED"))
        markdown = self.render(resolved)
        self.assertIn("https://pubmed.ncbi.nlm.nih.gov/%s/" % PMID, markdown)
        self.assertIn(QUOTE, markdown)

    def test_pubmed_doi_that_disagrees_with_the_cited_doi_is_a_mismatch(self):
        artifact = self.ingest([self.source(pmid=PMID, source_text=ABSTRACT)],
                               [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes(**{
            ESUMMARY: (200, esummary_body(doi="10.9999/other")),
            EFETCH: (200, efetch_body())}))
        self.assertEqual(self.eligibility(resolved)["C1"]["eligibility"],
                         "BLOCKED_MISMATCH")

    def test_doctype_xml_is_refused_without_failing_the_run(self):
        evil = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><x>&a;</x>'
        artifact = self.ingest([self.pubmed_source()], [self.claim()])
        resolved, _ = self.resolve(artifact, {
            ESUMMARY: (200, esummary_body()), EFETCH: (200, evil)})
        verification = json.loads(resolved.read_text())["sources"][0]["verification"]
        self.assertTrue(any("DOCTYPE" in r for r in verification["reasons"]))
        self.assertEqual(self.eligibility(resolved)["C1"]["quote_status"],
                         "QUOTE_UNVERIFIED")


class TestArxiv(LiteratureCase):
    def arxiv_source(self, **fields):
        return self.source(doi=None, arxiv_id=ARXIV, year=2021, **fields)

    def test_atom_is_parsed_and_wrapped_abstract_needs_normalization(self):
        spanning = "in synthetic cells. Knockdown of FIXA"  # crosses a line wrap
        artifact = self.ingest([self.arxiv_source()],
                               [self.claim(exact_quote=spanning)])
        resolved, registry = self.resolve(artifact, {ARXIV_API: (200, arxiv_body())})
        self.assertIn("id_list=" + ARXIV, registry.urls[0])
        source = json.loads(resolved.read_text())["sources"][0]
        self.assertEqual(source["verification"]["identity_status"], "matched")
        self.assertEqual(source["verification"]["retraction_status"], "clear")
        self.assertEqual(source["fetched_text"]["version"], "v2")
        self.assertEqual(source["fetched_text"]["origin"], "arxiv")
        exact = self.eligibility(resolved)["C1"]
        self.assertEqual(exact["quote_status"], "QUOTE_UNVERIFIED")
        normalized = self.eligibility(resolved, "--normalize-whitespace")["C1"]
        self.assertEqual((normalized["quote_status"], normalized["eligibility"]),
                         ("QUOTE_VERIFIED", "SUPPORTED"))
        markdown = self.render(resolved, "--normalize-whitespace")
        self.assertIn("whitespace-normalized", markdown)
        self.assertIn("https://arxiv.org/abs/%s" % ARXIV, markdown)

    def test_wrong_title_is_a_mismatch_that_blocks(self):
        artifact = self.ingest([self.arxiv_source()], [self.claim()])
        resolved, _ = self.resolve(artifact, {
            ARXIV_API: (200, arxiv_body(title="A different preprint entirely"))})
        source = json.loads(resolved.read_text())["sources"][0]
        self.assertEqual(source["verification"]["identity_status"], "mismatch")
        self.assertNotIn("fetched_text", source, "mismatched text is not pinned")
        self.assertEqual(
            self.eligibility(resolved, "--normalize-whitespace")["C1"]["eligibility"],
            "BLOCKED_MISMATCH")

    def test_withdrawn_preprint_blocks(self):
        artifact = self.ingest([self.arxiv_source()], [self.claim()])
        resolved, _ = self.resolve(artifact, {ARXIV_API: (200, arxiv_body(
            comment="This paper has been withdrawn by the author"))})
        self.assertEqual(
            self.eligibility(resolved, "--normalize-whitespace")["C1"]["eligibility"],
            "BLOCKED_RETRACTED")

    def test_error_feed_is_an_error_and_empty_feed_is_not_found(self):
        feed = (b'<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
                b'<id>http://arxiv.org/api/errors#incorrect_id</id>'
                b'<title>Error</title></entry></feed>')
        artifact = self.ingest([self.arxiv_source()], [self.claim()])
        resolved, _ = self.resolve(artifact, {ARXIV_API: (200, feed)})
        self.assertEqual(self.eligibility(resolved)["C1"]["eligibility"],
                         "UNVERIFIED")
        resolved, _ = self.resolve(artifact, {ARXIV_API: (200, arxiv_body(
            entries=[]))})
        self.assertEqual(self.eligibility(resolved)["C1"]["eligibility"],
                         "BLOCKED_NOT_FOUND")


class TestStalenessAndDegradation(LiteratureCase):
    def test_retraction_check_older_than_max_age_is_stale(self):
        artifact = self.ingest([self.source(source_text=ABSTRACT)], [self.claim()])
        for checked, flags, expected in (
                ("2026-10-28T11:00:00Z", (), "BLOCKED_STALE"),
                ("2026-10-30T12:00:00Z", (), "SUPPORTED"),
                ("2026-10-28T11:00:00Z", ("--max-age-days", "60"), "SUPPORTED"),
                ("2026-12-28T12:00:00Z", (), "BLOCKED_STALE")):
            with self.subTest(checked=checked, flags=flags):
                resolved, _ = self.resolve(artifact, clean_doi_routes(), now=checked)
                claim = self.eligibility(resolved, *flags, *self.pin())["C1"]
                self.assertEqual(claim["eligibility"], expected)

    def test_stale_render_quarantines_the_source(self):
        artifact = self.ingest([self.source(source_text=ABSTRACT)], [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes(),
                                   now="2026-09-01T00:00:00Z")
        markdown = self.render(resolved)
        self.assertTrue(markdown.startswith(LIT.NOT_PERFORMED))
        self.assertIn("| C1 | BLOCKED_STALE |", markdown)
        self.assertIn("older than 30 days", markdown)

    def test_untimed_clear_observation_is_never_supported(self):
        artifact = self.ingest([self.source(source_text=ABSTRACT)], [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes())
        document = json.loads(resolved.read_text())
        document["sources"][0]["verification"]["checked_at"] = None
        resolved.write_text(json.dumps(document))
        self.assertEqual(self.eligibility(resolved)["C1"]["eligibility"],
                         "UNVERIFIED")

    def test_timeout_and_network_errors_degrade_to_unverified_offline(self):
        for error in (socket.timeout("timed out"),
                      urllib.error.URLError("unreachable"),
                      ConnectionResetError("reset")):
            with self.subTest(error=type(error).__name__):
                artifact = self.ingest([self.source(source_text=ABSTRACT)],
                                       [self.claim()])
                resolved, _ = self.resolve(artifact, {CROSSREF: error,
                                                      OPENALEX: error})
                verification = json.loads(
                    resolved.read_text())["sources"][0]["verification"]
                self.assertEqual(verification["resolver_status"], "UNVERIFIED_OFFLINE")
                self.assertEqual(verification["identity_status"], "unchecked")
                self.assertIsNone(verification["checked_at"])
                claim = self.eligibility(resolved)["C1"]
                self.assertEqual(claim["eligibility"], "UNVERIFIED")
                self.assertIn("UNVERIFIED_OFFLINE", claim["eligibility_reasons"][0])

    def test_http_errors_and_rate_limit_degrade_and_stop_that_host(self):
        artifact = self.ingest(
            [self.source(source_text=ABSTRACT),
             self.source(source_id="S2", doi="10.1234/fixture.2020.002")],
            [self.claim()])
        resolved, registry = self.resolve(artifact, {
            CROSSREF: (429, b""), OPENALEX: (503, b"")})
        crossref_calls = [u for u in registry.urls if u.startswith(CROSSREF)]
        self.assertEqual(len(crossref_calls), 1, "no request after a 429")
        for source in json.loads(resolved.read_text())["sources"]:
            self.assertEqual(source["verification"]["resolver_status"],
                             "UNVERIFIED_OFFLINE")

    def test_resolve_sleeps_between_requests_by_default(self):
        fetcher = LIT.Fetcher(sleep=mock.Mock())
        with mock.patch.object(LIT, "transport", return_value=(200, b"{}")):
            fetcher.get(CROSSREF + "a")
            fetcher.get(CROSSREF + "b")
        fetcher.sleep.assert_called_once_with(LIT.DEFAULT_DELAY)


class TestRenderContract(LiteratureCase):
    def test_render_is_deterministic_digest_bound_and_sanitized(self):
        artifact = self.ingest(
            [self.source(source_text=ABSTRACT)],
            [self.claim(exact_statement="pipes | and\nnewlines <b>bold</b>")])
        resolved, _ = self.resolve(artifact, clean_doi_routes())
        first = self.render(resolved, *self.pin())
        second = self.render(resolved, *self.pin())
        self.assertEqual(first, second)
        digest = LIT.canonical_digest(json.loads(resolved.read_text()))
        self.assertIn(digest, first)
        row = next(line for line in first.splitlines() if line.startswith("| C1 |"))
        self.assertIn("pipes \\| and newlines &lt;b&gt;bold&lt;/b&gt;", row)
        self.assertIn("https://doi.org/%s" % DOI, row)
        self.assertEqual(row.count(" | "), 8)

    def test_validate_output_round_trips_without_trusting_stored_verdicts(self):
        artifact = self.ingest([self.source(source_text=ABSTRACT)], [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes())
        annotated = self.dir / "annotated.json"
        with self.no_network():
            code, _out, err = self.run_cli("validate", "--input", str(resolved),
                                           "--now", NOW, "--output", str(annotated),
                                           *self.pin())
        self.assertEqual(code, 0, err)
        document = json.loads(annotated.read_text())
        self.assertEqual(document["claims"][0]["eligibility"], "SUPPORTED")
        # A stored verdict is display data; render recomputes from evidence.
        document["claims"][0]["exact_quote"] = "words that are not in the text"
        annotated.write_text(json.dumps(document))
        markdown = self.render(annotated, *self.pin())
        self.assertTrue(markdown.startswith(LIT.NOT_PERFORMED))
        self.assertIn("| C1 | UNVERIFIED |", markdown)


class TestReviewRound2Findings(LiteratureCase):
    """Each case reproduces a confirmed round-2 review finding."""

    def test_versioned_arxiv_citation_is_judged_against_that_version(self):
        cited = arxiv_entry(title=TITLE, version=1)
        latest = arxiv_entry(title="A revised title for the same preprint", version=3)
        artifact = self.ingest([self.source(doi=None, arxiv_id=ARXIV + "v1",
                                            year=2021)], [self.claim()])
        resolved, registry = self.resolve(artifact, {
            ARXIV_API: (200, arxiv_body(entries=[cited, latest]))})
        self.assertIn("id_list=%sv1,%s" % (ARXIV, ARXIV), registry.urls[0])
        source = json.loads(resolved.read_text())["sources"][0]
        self.assertEqual(source["verification"]["identity_status"], "matched")
        self.assertEqual(source["fetched_text"]["version"], "v1")
        claim = self.eligibility(resolved, "--normalize-whitespace")["C1"]
        self.assertEqual(claim["eligibility"], "SUPPORTED")

    def test_withdrawn_latest_version_blocks_a_versioned_citation(self):
        cited = arxiv_entry(version=1)
        latest = arxiv_entry(version=2, comment="This paper has been withdrawn")
        artifact = self.ingest([self.source(doi=None, arxiv_id=ARXIV + "v1",
                                            year=2021)], [self.claim()])
        resolved, _ = self.resolve(artifact, {
            ARXIV_API: (200, arxiv_body(entries=[cited, latest]))})
        self.assertEqual(
            self.eligibility(resolved, "--normalize-whitespace")["C1"]["eligibility"],
            "BLOCKED_RETRACTED")

    def test_cited_first_author_must_be_the_registry_first_author(self):
        authors = [{"given": "Alice", "family": "First"},
                   {"given": "Ada", "family": "Fixture"}]
        artifact = self.ingest([self.source(source_text=ABSTRACT)], [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes(**{
            CROSSREF: (200, crossref_body(authors=authors))}))
        self.assertEqual(self.eligibility(resolved)["C1"]["eligibility"],
                         "BLOCKED_MISMATCH")

    def test_failed_efetch_leaves_retraction_unknown(self):
        artifact = self.ingest([self.source(doi=None, pmid=PMID,
                                            source_text=ABSTRACT)], [self.claim()])
        resolved, _ = self.resolve(artifact, {
            ESUMMARY: (200, esummary_body()), EFETCH: (503, b"")})
        verification = json.loads(resolved.read_text())["sources"][0]["verification"]
        self.assertEqual(verification["retraction_status"], "unknown")
        self.assertEqual(self.eligibility(resolved)["C1"]["eligibility"], "UNVERIFIED")

    def test_real_efetch_doctype_is_parsed(self):
        artifact = self.ingest([self.source(doi=None, pmid=PMID)], [self.claim()])
        resolved, _ = self.resolve(artifact, {
            ESUMMARY: (200, esummary_body()), EFETCH: (200, efetch_body())})
        self.assertIn("<!DOCTYPE PubmedArticleSet", efetch_body().decode())
        source = json.loads(resolved.read_text())["sources"][0]
        self.assertEqual(source["fetched_text"]["origin"], "pubmed")

    def test_entity_escaped_registry_title_matches(self):
        title = "Cats & dogs share a fixture pathway"
        artifact = self.ingest([self.source(title=title, source_text=ABSTRACT)],
                               [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes(**{
            CROSSREF: (200, crossref_body(title="Cats &amp; dogs share a "
                                                "<i>fixture</i> pathway")),
            OPENALEX: (200, openalex_body(title=title))}))
        self.assertEqual(self.eligibility(resolved, *self.pin())["C1"]["eligibility"], "SUPPORTED")

    def test_whitespace_only_quote_is_no_quote(self):
        artifact = self.ingest([self.source(source_text=ABSTRACT)],
                               [self.claim(exact_quote="   ")])
        resolved, _ = self.resolve(artifact, clean_doi_routes())
        claim = self.eligibility(resolved)["C1"]
        self.assertEqual((claim["quote_status"], claim["eligibility"]),
                         ("NO_QUOTE", "UNVERIFIED"))

    def test_redirect_outside_the_allowlist_is_refused(self):
        handler = LIT.AllowlistRedirect()
        request = urllib.request.Request("https://api.crossref.org/works/x")
        for target in ("https://evil.invalid/x", "http://api.crossref.org/x"):
            with self.subTest(target=target), \
                    self.assertRaises(urllib.error.HTTPError):
                handler.redirect_request(request, None, 302, "Found", {}, target)
        allowed = handler.redirect_request(request, None, 302, "Found", {},
                                           "https://api.openalex.org/works/W1")
        self.assertEqual(allowed.full_url, "https://api.openalex.org/works/W1")

    def test_transport_does_not_follow_a_redirect_off_the_allowlist(self):
        """Through the real transport: a local server redirects off-list."""
        import http.server
        import threading

        class Redirect(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", "https://evil.invalid/steal")
                self.end_headers()

            def log_message(self, *_args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Redirect)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        resolved = []
        real = socket.getaddrinfo

        def guard(host, *args, **kwargs):
            resolved.append(host)
            if host != "127.0.0.1":
                raise AssertionError("redirect followed to %s" % host)
            return real(host, *args, **kwargs)

        with mock.patch.object(socket, "getaddrinfo", side_effect=guard):
            status, body = LIT.transport("http://127.0.0.1:%d/works/x"
                                         % server.server_address[1])
        self.assertEqual((status, body), (302, b""))
        self.assertNotIn("evil.invalid", resolved)


class TestReviewRound3Findings(LiteratureCase):
    """Each case reproduces a confirmed round-3 review finding."""

    def test_uppercase_surname_is_not_mistaken_for_initials(self):
        artifact = self.ingest([self.source(authors=["Ada LEE"], source_text=ABSTRACT)],
                               [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes(**{
            CROSSREF: (200, crossref_body(family="Lee")),
            OPENALEX: (200, openalex_body().replace(b"Ada Fixture", b"Ada Lee"))}))
        self.assertEqual(self.eligibility(resolved, *self.pin())["C1"]["eligibility"], "SUPPORTED")

    def test_pubmed_style_author_still_matches(self):
        artifact = self.ingest([self.source(authors=["Fixture A"], source_text=ABSTRACT)],
                               [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes())
        self.assertEqual(self.eligibility(resolved, *self.pin())["C1"]["eligibility"], "SUPPORTED")

    def test_incomplete_pubmed_check_is_not_overridden_by_clear(self):
        artifact = self.ingest([self.source(pmid=PMID, source_text=ABSTRACT)],
                               [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes(**{
            ESUMMARY: (200, esummary_body()), EFETCH: (503, b"")}))
        verification = json.loads(resolved.read_text())["sources"][0]["verification"]
        self.assertEqual(verification["retraction_status"], "unknown")
        self.assertEqual(self.eligibility(resolved)["C1"]["eligibility"], "UNVERIFIED")

    def test_registry_record_without_title_is_not_a_match(self):
        message = {"message": {"DOI": DOI}}
        artifact = self.ingest([self.source(source_text=ABSTRACT)], [self.claim()])
        resolved, _ = self.resolve(artifact, {
            CROSSREF: (200, json.dumps(message).encode())})
        verification = json.loads(resolved.read_text())["sources"][0]["verification"]
        self.assertEqual(verification["identity_status"], "unchecked")
        self.assertEqual(self.eligibility(resolved)["C1"]["eligibility"], "UNVERIFIED")

    def test_title_beginning_with_the_word_retracted_is_not_a_notice(self):
        title = "Retracted science and the retraction index"
        artifact = self.ingest([self.source(title=title, source_text=ABSTRACT)],
                               [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes(**{
            CROSSREF: (200, crossref_body(title=title)),
            OPENALEX: (200, openalex_body(title=title))}))
        self.assertEqual(self.eligibility(resolved, *self.pin())["C1"]["eligibility"], "SUPPORTED")

    def test_publisher_retracted_prefix_still_blocks(self):
        artifact = self.ingest([self.source(source_text=ABSTRACT)], [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes(**{
            CROSSREF: (200, crossref_body(title="RETRACTED: " + TITLE))}))
        self.assertEqual(self.eligibility(resolved)["C1"]["eligibility"],
                         "BLOCKED_RETRACTED")

    def test_inline_markup_inside_a_word_is_joined(self):
        title = "Effect of CO2 enrichment on a fixture pathway"
        artifact = self.ingest([self.source(title=title, source_text=ABSTRACT)],
                               [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes(**{
            CROSSREF: (200, crossref_body(
                title="Effect of CO<sub>2</sub> enrichment on a fixture pathway")),
            OPENALEX: (200, openalex_body(title=title))}))
        self.assertEqual(self.eligibility(resolved, *self.pin())["C1"]["eligibility"], "SUPPORTED")



class TestReviewRound4Findings(LiteratureCase):
    """Each case reproduces a confirmed round-4 review finding."""

    INVENTED_QUOTE = "FIXA is essential for viability in every tested line"
    INVENTED_TEXT = "A fabricated excerpt. " + INVENTED_QUOTE + "."

    def verification(self, resolved):
        return json.loads(resolved.read_text())["sources"][0]["verification"]

    def observation(self, resolved, resolver):
        return next(o for o in self.verification(resolved)["observations"]
                    if o["resolver"] == resolver)

    # Finding 1: producer source_text never grants QUOTE_VERIFIED.

    def test_producer_text_with_real_doi_never_verifies_an_invented_quote(self):
        artifact = self.ingest([self.source(source_text=self.INVENTED_TEXT)],
                               [self.claim(exact_quote=self.INVENTED_QUOTE)])
        resolved, _ = self.resolve(artifact, clean_doi_routes())
        self.assertEqual(self.verification(resolved)["identity_status"], "matched")
        self.assertNotIn("fetched_text", json.loads(resolved.read_text())["sources"][0])
        claim = self.eligibility(resolved)["C1"]
        self.assertEqual((claim["quote_status"], claim["quote_basis"],
                          claim["eligibility"]),
                         ("QUOTE_UNVERIFIED", "producer-only", "UNVERIFIED"))
        self.assertTrue(any("producer-supplied source_text" in r
                            for r in claim["eligibility_reasons"]))
        markdown = self.render(resolved)
        self.assertTrue(markdown.startswith(LIT.NOT_PERFORMED))
        self.assertNotIn(self.INVENTED_QUOTE, markdown)
        self.assertIn("| C1 | UNVERIFIED |", markdown)

    def test_producer_text_cannot_override_registry_text_that_lacks_the_quote(self):
        producer = ABSTRACT + " " + self.INVENTED_QUOTE + "."
        artifact = self.ingest(
            [self.source(doi=None, pmid=PMID, source_text=producer)],
            [self.claim(exact_quote=self.INVENTED_QUOTE)])
        resolved, _ = self.resolve(artifact, {
            ESUMMARY: (200, esummary_body()), EFETCH: (200, efetch_body())})
        source = json.loads(resolved.read_text())["sources"][0]
        self.assertEqual(source["fetched_text"]["text"], ABSTRACT)
        for flags in ((), ("--normalize-whitespace",)):
            with self.subTest(flags=flags):
                claim = self.eligibility(resolved, *flags)["C1"]
                self.assertEqual((claim["quote_status"], claim["quote_basis"],
                                  claim["eligibility"]),
                                 ("QUOTE_UNVERIFIED", "producer-only", "UNVERIFIED"))
                self.assertTrue(any("absent from the registry text" in r
                                    for r in claim["eligibility_reasons"]))

    def test_operator_pinned_text_verifies_at_validate_and_render(self):
        artifact = self.ingest([self.source()], [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes())
        pin = self.pin()
        digest = LIT.sha256_text(ABSTRACT)
        _code, report = self.validate(resolved, *pin)
        claim = report["claims"][0]
        self.assertEqual((claim["quote_status"], claim["quote_basis"],
                          claim["eligibility"]),
                         ("QUOTE_VERIFIED", "operator-pinned", "SUPPORTED"))
        self.assertEqual(report["sources"][0]["operator_pinned"]["sha256"], digest)
        markdown = self.render(resolved, *pin)
        self.assertIn("| C1 | supports |", markdown)
        self.assertIn("QUOTE_VERIFIED (operator-pinned, exact)", markdown)
        self.assertIn("Operator-pinned text: S1 sha256 `%s`" % digest, markdown)
        # render recomputes: without the pin the same artifact is not SUPPORTED.
        self.assertTrue(self.render(resolved).startswith(LIT.NOT_PERFORMED))

    def test_operator_pin_does_not_rescue_a_quote_it_lacks(self):
        artifact = self.ingest([self.source()],
                               [self.claim(exact_quote=self.INVENTED_QUOTE)])
        resolved, _ = self.resolve(artifact, clean_doi_routes())
        claim = self.eligibility(resolved, *self.pin())["C1"]
        self.assertEqual((claim["quote_status"], claim["eligibility"]),
                         ("QUOTE_UNVERIFIED", "UNVERIFIED"))

    def test_bad_pinned_text_arguments_exit_2(self):
        artifact = self.ingest([self.source()], [self.claim()])
        good = self.pin()[1]
        for name, value in (("no separator", "S1"),
                            ("unknown source", "S9=%s" % good.split("=", 1)[1]),
                            ("missing file", "S1=%s" % (self.dir / "absent.txt"))):
            for command in ("validate", "render"):
                with self.subTest(case=name, command=command), self.no_network():
                    code, _out, _err = self.run_cli(command, "--input", str(artifact),
                                                    "--now", NOW,
                                                    "--pinned-text", value)
                    self.assertEqual(code, 2)
        with self.no_network():
            code, _out, err = self.run_cli("validate", "--input", str(artifact),
                                           "--pinned-text", good,
                                           "--pinned-text", good)
        self.assertEqual(code, 2)
        self.assertIn("twice", err)

    # Finding 2: an errored registry never lets another registry's clear stand.

    def test_crossref_error_with_openalex_clear_stays_unknown_and_partial(self):
        for status in (503, 429):
            with self.subTest(crossref=status):
                artifact = self.ingest([self.source()], [self.claim()])
                resolved, _ = self.resolve(artifact, clean_doi_routes(**{
                    CROSSREF: (status, b"")}))
                verification = self.verification(resolved)
                self.assertEqual(verification["retraction_status"], "unknown")
                self.assertEqual(verification["resolver_status"], "PARTIAL")
                self.assertEqual(self.observation(resolved, "crossref")["outcome"],
                                 "error")
                claim = self.eligibility(resolved, *self.pin())["C1"]
                self.assertEqual(claim["eligibility"], "UNVERIFIED")
                self.assertTrue(self.render(resolved, *self.pin())
                                .startswith(LIT.NOT_PERFORMED))

    def test_crossref_error_with_openalex_retracted_blocks(self):
        artifact = self.ingest([self.source()], [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes(**{
            CROSSREF: (503, b""), OPENALEX: (200, openalex_body(is_retracted=True))}))
        self.assertEqual(self.verification(resolved)["retraction_status"], "retracted")
        self.assertEqual(self.eligibility(resolved, *self.pin())["C1"]["eligibility"],
                         "BLOCKED_RETRACTED")

    def test_openalex_error_with_crossref_correction_is_corrected_not_supported(self):
        notice = {"DOI": "10.1234/erratum", "type": "correction"}
        artifact = self.ingest([self.source()], [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes(**{
            CROSSREF: (200, crossref_body(updated_by=[notice])),
            OPENALEX: (503, b"")}))
        verification = self.verification(resolved)
        self.assertEqual((verification["retraction_status"],
                          verification["resolver_status"]), ("corrected", "PARTIAL"))
        claim = self.eligibility(resolved, *self.pin())["C1"]
        self.assertEqual(claim["eligibility"], "UNVERIFIED")
        self.assertIn("registry resolution PARTIAL", claim["eligibility_reasons"])

    def test_hand_edited_resolver_status_is_a_schema_error(self):
        artifact = self.ingest([self.source()], [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes())
        document = json.loads(resolved.read_text())
        document["sources"][0]["verification"]["resolver_status"] = "TRUST_ME"
        resolved.write_text(json.dumps(document))
        with self.no_network():
            code, _out, err = self.run_cli("validate", "--input", str(resolved))
        self.assertEqual(code, 2)
        self.assertIn("resolver_status", err)

    # Finding 3: years are judged across registries; diacritics fold.

    def test_online_first_and_issue_years_across_registries_match(self):
        for cited in (2020, 2021):
            with self.subTest(cited=cited):
                artifact = self.ingest([self.source(year=cited)], [self.claim()])
                resolved, _ = self.resolve(artifact, clean_doi_routes(**{
                    CROSSREF: (200, crossref_body(year=2020)),
                    OPENALEX: (200, openalex_body(year=2021))}))
                self.assertEqual(self.verification(resolved)["identity_status"],
                                 "matched")
                self.assertEqual(
                    self.eligibility(resolved, *self.pin())["C1"]["eligibility"],
                    "SUPPORTED")

    def test_year_reported_by_any_registry_matches_without_tolerance(self):
        # No cited author, so the one-year tolerance cannot apply: only the
        # union of registry years lets cited 2021 match OpenAlex's 2021.
        artifact = self.ingest([self.source(year=2021, authors=None)], [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes(**{
            CROSSREF: (200, crossref_body(year=2019)),
            OPENALEX: (200, openalex_body(year=2021))}))
        self.assertEqual(self.verification(resolved)["identity_status"], "matched")

    def test_genuine_year_mismatch_still_blocks(self):
        cases = {"both registries": {CROSSREF: (200, crossref_body(year=2021)),
                                     OPENALEX: (200, openalex_body(year=2021))},
                 "single registry": {CROSSREF: (200, crossref_body(year=2021)),
                                     OPENALEX: (404, b"")}}
        for name, routes in cases.items():
            with self.subTest(case=name):
                artifact = self.ingest([self.source(year=2015)], [self.claim()])
                resolved, _ = self.resolve(artifact, routes)
                verification = self.verification(resolved)
                self.assertEqual(verification["identity_status"], "mismatch")
                self.assertTrue(any("year differs: cited 2015" in r
                                    for r in verification["reasons"]))
                self.assertEqual(
                    self.eligibility(resolved, *self.pin())["C1"]["eligibility"],
                    "BLOCKED_MISMATCH")

    def test_one_year_drift_needs_title_and_author_corroboration(self):
        cases = {"corroborated": (self.source(year=2019), "matched"),
                 "no cited title": (self.source(year=2019, title=None), "mismatch"),
                 "no cited author": (self.source(year=2019, authors=None),
                                     "mismatch")}
        for name, (source, expected) in cases.items():
            with self.subTest(case=name):
                artifact = self.ingest([source], [self.claim()])
                resolved, _ = self.resolve(artifact, clean_doi_routes())
                self.assertEqual(self.verification(resolved)["identity_status"],
                                 expected)

    def test_author_diacritics_fold_in_both_directions(self):
        cases = (("Hans Muller", "Müller", "Hans Müller"),
                 ("Hans Müller", "Muller", "Hans Muller"),
                 ("Ana García", "Garcia", "Ana Garcia"),
                 ("Ana Garcia", "García", "Ana García"))
        for cited, family, display in cases:
            with self.subTest(cited=cited, registry=family):
                artifact = self.ingest([self.source(authors=[cited])], [self.claim()])
                resolved, _ = self.resolve(artifact, clean_doi_routes(**{
                    CROSSREF: (200, crossref_body(family=family)),
                    OPENALEX: (200, openalex_body().replace(
                        b"Ada Fixture", json.dumps(display)[1:-1].encode()))}))
                self.assertEqual(self.verification(resolved)["identity_status"],
                                 "matched")
                self.assertEqual(
                    self.eligibility(resolved, *self.pin())["C1"]["eligibility"],
                    "SUPPORTED")
        self.assertFalse(LIT.author_matches("Hans Miller", "Müller"))

    # Finding 4: non-object JSON degrades to an error observation, exit 0.

    def test_non_object_json_degrades_without_crashing(self):
        bodies = (b"[1]", b'"str"', b"null", b"42", b"true")
        for resolver, prefix in (("crossref", CROSSREF), ("openalex", OPENALEX)):
            for body in bodies:
                with self.subTest(resolver=resolver, body=body):
                    artifact = self.ingest([self.source()], [self.claim()])
                    resolved, _ = self.resolve(artifact, clean_doi_routes(**{
                        prefix: (200, body)}))
                    observation = self.observation(resolved, resolver)
                    self.assertEqual(observation["outcome"], "error")
                    self.assertIn("unexpected JSON shape", observation["reason"])
                    verification = self.verification(resolved)
                    self.assertEqual(verification["resolver_status"], "PARTIAL")
                    self.assertEqual(verification["retraction_status"], "unknown")
                    self.assertEqual(
                        self.eligibility(resolved, *self.pin())["C1"]["eligibility"],
                        "UNVERIFIED")

    def test_non_object_pubmed_json_degrades_without_crashing(self):
        for body in (b"[1]", b'"str"', b"null", b'{"result": [1]}',
                     ('{"result": {"%s": [1]}}' % PMID).encode()):
            with self.subTest(body=body):
                artifact = self.ingest([self.source(doi=None, pmid=PMID)],
                                       [self.claim()])
                resolved, _ = self.resolve(artifact, {ESUMMARY: (200, body),
                                                      EFETCH: (200, efetch_body())})
                observation = self.observation(resolved, "pubmed")
                self.assertEqual(observation["outcome"], "error")
                self.assertIn("unexpected JSON shape", observation["reason"])
                self.assertEqual(self.verification(resolved)["resolver_status"],
                                 "UNVERIFIED_OFFLINE")
                self.assertEqual(self.eligibility(resolved)["C1"]["eligibility"],
                                 "UNVERIFIED")

    def test_malformed_nested_fields_degrade_without_crashing(self):
        def crossref_with(**fields):
            message = json.loads(crossref_body())["message"]
            message.update(fields)
            return json.dumps({"message": message}).encode()

        def openalex_with(**fields):
            work = json.loads(openalex_body())
            work.update(fields)
            return json.dumps(work).encode()

        cases = {
            "crossref title string": (CROSSREF, "crossref",
                                      crossref_with(title=TITLE)),
            "crossref title number": (CROSSREF, "crossref", crossref_with(title=[7])),
            "crossref author item": (CROSSREF, "crossref", crossref_with(author=["x"])),
            "crossref family number": (CROSSREF, "crossref",
                                       crossref_with(author=[{"family": 7}])),
            "crossref issued list": (CROSSREF, "crossref", crossref_with(issued=[2020])),
            "crossref date-parts dict": (CROSSREF, "crossref", crossref_with(
                issued={"date-parts": {"0": 2020}})),
            "crossref updated-by dict": (CROSSREF, "crossref", crossref_with(
                **{"updated-by": {"type": "retraction"}})),
            "openalex title number": (OPENALEX, "openalex", openalex_with(title=7)),
            "openalex author string": (OPENALEX, "openalex", openalex_with(
                authorships=[{"author": "Ada Fixture"}])),
            "openalex display_name number": (OPENALEX, "openalex", openalex_with(
                authorships=[{"author": {"display_name": 7}}])),
        }
        for name, (prefix, resolver, body) in cases.items():
            with self.subTest(case=name):
                artifact = self.ingest([self.source()], [self.claim()])
                resolved, _ = self.resolve(artifact, clean_doi_routes(**{
                    prefix: (200, body)}))
                observation = self.observation(resolved, resolver)
                self.assertEqual(observation["outcome"], "error")
                self.assertIn("unexpected JSON shape", observation["reason"])
                self.assertEqual(
                    self.eligibility(resolved, *self.pin())["C1"]["eligibility"],
                    "UNVERIFIED")


class TestReviewRound5Findings(LiteratureCase):
    """Each case reproduces a confirmed round-5 review finding."""

    def verification(self, resolved):
        return json.loads(resolved.read_text())["sources"][0]["verification"]

    def observation(self, resolved, resolver):
        return next(o for o in self.verification(resolved)["observations"]
                    if o["resolver"] == resolver)

    def strict_report(self, resolved, *flags):
        code, report = self.validate(resolved, "--strict", *flags)
        return code, {c["claim_id"]: c for c in report["claims"]}

    # Finding 1: one registry's 404 beside another's error is not not_found.

    def test_crossref_404_with_openalex_error_is_unchecked_not_not_found(self):
        for failure in ((503, b""), (429, b""), urllib.error.URLError("timeout")):
            with self.subTest(openalex=failure):
                artifact = self.ingest([self.source()], [self.claim()])
                resolved, _ = self.resolve(artifact, {
                    CROSSREF: (404, b""), OPENALEX: failure})
                verification = self.verification(resolved)
                self.assertEqual(verification["identity_status"], "unchecked")
                self.assertEqual(verification["resolver_status"], "PARTIAL")
                self.assertEqual(self.observation(resolved, "crossref")
                                 ["identity_status"], "not_found")
                self.assertEqual(self.observation(resolved, "openalex")["outcome"],
                                 "error")
                code, claims = self.strict_report(resolved, *self.pin())
                self.assertEqual(claims["C1"]["eligibility"], "UNVERIFIED")
                self.assertEqual(code, 0)

    def test_every_registry_404_is_still_not_found(self):
        artifact = self.ingest([self.source()], [self.claim()])
        resolved, _ = self.resolve(artifact, {CROSSREF: (404, b""),
                                              OPENALEX: (404, b"")})
        verification = self.verification(resolved)
        self.assertEqual((verification["identity_status"],
                          verification["resolver_status"]),
                         ("not_found", "RESOLVED"))
        code, claims = self.strict_report(resolved)
        self.assertEqual(claims["C1"]["eligibility"], "BLOCKED_NOT_FOUND")
        self.assertEqual(code, 1)

    # Finding 2: a PubMed HTTP 200 error envelope is no answer.

    def test_pubmed_error_envelopes_are_errors_not_not_found(self):
        bodies = (b'{"error": "API rate limit exceeded"}', b"{}",
                  b'{"header": {}, "result": {}}',
                  b'{"result": {"error": "backend down"}}',
                  b'{"result": {"uids": []}}',
                  ('{"result": {"uids": "%s"}}' % PMID).encode(),
                  ('{"result": {"uids": ["%s"]}}' % PMID).encode(),
                  ('{"result": {"uids": ["%s"], "%s": {"uid": "1"}}}'
                   % (PMID, PMID)).encode(),
                  # Each guard alone: a top-level error beside a not-found
                  # record, and non-string uids beside one.
                  json.dumps({"error": "API rate limit exceeded",
                              "result": {"uids": [PMID], PMID: {
                                  "uid": PMID, "error": "cannot get summary"}}}
                             ).encode(),
                  json.dumps({"result": {"error": "backend down", "uids": [PMID],
                                         PMID: {"uid": PMID,
                                                "error": "cannot get summary"}}}
                             ).encode(),
                  json.dumps({"result": {"uids": [PMID, 7], PMID: {
                      "uid": PMID, "error": "cannot get summary"}}}).encode())
        for body in bodies:
            with self.subTest(body=body):
                artifact = self.ingest([self.source(doi=None, pmid=PMID)],
                                       [self.claim()])
                resolved, _ = self.resolve(artifact, {ESUMMARY: (200, body),
                                                      EFETCH: (200, efetch_body())})
                self.assertEqual(self.observation(resolved, "pubmed")["outcome"],
                                 "error")
                verification = self.verification(resolved)
                self.assertEqual((verification["identity_status"],
                                  verification["resolver_status"]),
                                 ("unchecked", "UNVERIFIED_OFFLINE"))
                code, claims = self.strict_report(resolved)
                self.assertEqual(claims["C1"]["eligibility"], "UNVERIFIED")
                self.assertEqual(code, 0)

    def test_pubmed_per_record_error_is_still_not_found(self):
        body = json.dumps({"result": {"uids": [PMID], PMID: {
            "uid": PMID, "error": "cannot get document summary"}}}).encode()
        artifact = self.ingest([self.source(doi=None, pmid=PMID)], [self.claim()])
        resolved, _ = self.resolve(artifact, {ESUMMARY: (200, body)})
        self.assertEqual(self.verification(resolved)["identity_status"], "not_found")
        self.assertEqual(self.eligibility(resolved)["C1"]["eligibility"],
                         "BLOCKED_NOT_FOUND")

    # Finding 3: a non-boolean OpenAlex retraction flag is malformed.

    def test_non_boolean_openalex_retraction_flags_are_errors(self):
        cases = {"is_retracted string": openalex_body(is_retracted="true"),
                 "is_retracted int": openalex_body(is_retracted=1),
                 "is_pulled int": openalex_body(is_pulled=1),
                 "is_pulled string": openalex_body(is_pulled="false")}
        for name, body in cases.items():
            for crossref in ((200, crossref_body()), (404, b"")):
                with self.subTest(case=name, crossref=crossref[0]):
                    artifact = self.ingest([self.source()], [self.claim()])
                    resolved, _ = self.resolve(artifact, {
                        CROSSREF: crossref, OPENALEX: (200, body)})
                    observation = self.observation(resolved, "openalex")
                    self.assertEqual(observation["outcome"], "error")
                    self.assertIn("expected bool", observation["reason"])
                    verification = self.verification(resolved)
                    self.assertNotEqual(verification["retraction_status"], "clear")
                    claim = self.eligibility(resolved, *self.pin())["C1"]
                    self.assertNotEqual(claim["eligibility"], "SUPPORTED")

    def test_boolean_and_absent_openalex_flags_still_answer(self):
        work = json.loads(openalex_body())
        work.pop("is_pulled", None)
        artifact = self.ingest([self.source()], [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes(**{
            OPENALEX: (200, json.dumps(work).encode())}))
        self.assertEqual(self.verification(resolved)["retraction_status"], "clear")
        self.assertEqual(self.eligibility(resolved, *self.pin())["C1"]["eligibility"],
                         "SUPPORTED")

    # Finding 4: online-first versus print-issue years; DataCite coverage.

    def test_two_year_online_first_print_lag_matches_when_corroborated(self):
        for cited, registry in ((2020, 2022), (2022, 2020)):
            with self.subTest(cited=cited, registry=registry):
                artifact = self.ingest([self.source(year=cited)], [self.claim()])
                resolved, _ = self.resolve(artifact, clean_doi_routes(**{
                    CROSSREF: (200, crossref_body(year=registry)),
                    OPENALEX: (200, openalex_body(year=registry))}))
                verification = self.verification(resolved)
                self.assertEqual(verification["identity_status"], "matched")
                self.assertTrue(any("within 2 years" in n
                                    for n in verification["notes"]))
                self.assertEqual(
                    self.eligibility(resolved, *self.pin())["C1"]["eligibility"],
                    "SUPPORTED")

    def test_two_year_lag_without_corroboration_is_a_mismatch(self):
        cases = {"no cited author": self.source(year=2020, authors=None),
                 "wrong author": self.source(year=2020, authors=["Ada Other"]),
                 "wrong title": self.source(year=2020, title="Another paper")}
        for name, source in cases.items():
            with self.subTest(case=name):
                artifact = self.ingest([source], [self.claim()])
                resolved, _ = self.resolve(artifact, clean_doi_routes(**{
                    CROSSREF: (200, crossref_body(year=2022)),
                    OPENALEX: (200, openalex_body(year=2022))}))
                self.assertEqual(self.verification(resolved)["identity_status"],
                                 "mismatch")

    def test_three_or_more_year_gap_still_blocks(self):
        for cited, registry in ((2018, 2022), (2015, 2021), (1999, 2020)):
            with self.subTest(cited=cited, registry=registry):
                artifact = self.ingest([self.source(year=cited)], [self.claim()])
                resolved, _ = self.resolve(artifact, clean_doi_routes(**{
                    CROSSREF: (200, crossref_body(year=registry)),
                    OPENALEX: (200, openalex_body(year=registry))}))
                verification = self.verification(resolved)
                self.assertEqual(verification["identity_status"], "mismatch")
                self.assertTrue(any("year differs: cited %d" % cited in r
                                    for r in verification["reasons"]))
                code, claims = self.strict_report(resolved, *self.pin())
                self.assertEqual(claims["C1"]["eligibility"], "BLOCKED_MISMATCH")
                self.assertEqual(code, 1)

    def test_crossref_404_with_openalex_match_notes_crossref_not_indexed(self):
        artifact = self.ingest([self.source()], [self.claim()])
        resolved, _ = self.resolve(artifact, {CROSSREF: (404, b""),
                                              OPENALEX: (200, openalex_body())})
        verification = self.verification(resolved)
        self.assertEqual((verification["identity_status"],
                          verification["retraction_status"],
                          verification["resolver_status"]),
                         ("matched", "clear", "RESOLVED"))
        self.assertTrue(any(n.startswith("crossref_not_indexed")
                            for n in verification["notes"]))
        self.assertEqual(self.eligibility(resolved, *self.pin())["C1"]["eligibility"],
                         "SUPPORTED")
        # A clean Crossref answer carries no coverage note.
        resolved, _ = self.resolve(artifact, clean_doi_routes())
        self.assertFalse(any(n.startswith("crossref_not_indexed")
                             for n in self.verification(resolved)["notes"]))

    def test_malformed_verification_notes_is_a_schema_error(self):
        artifact = self.ingest([self.source()], [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes())
        document = json.loads(resolved.read_text())
        document["sources"][0]["verification"]["notes"] = "crossref_not_indexed"
        resolved.write_text(json.dumps(document))
        with self.no_network():
            code, _out, err = self.run_cli("validate", "--input", str(resolved))
        self.assertEqual(code, 2)
        self.assertIn("notes", err)


class TestParserHardening(LiteratureCase):
    """Registry responses that parse but do not answer must never clear a source."""

    def verification(self, resolved):
        return json.loads(resolved.read_text())["sources"][0]["verification"]

    def observation(self, resolved, resolver):
        return next(o for o in self.verification(resolved)["observations"]
                    if o["resolver"] == resolver)

    # 1. A non-Atom arXiv body is an error, never not_found.

    def test_non_atom_arxiv_response_is_an_error_not_not_found(self):
        bodies = (b"<html>service unavailable</html>", b"<error>rate limit</error>",
                  b"<feed><entry/></feed>")
        for body in bodies:
            with self.subTest(body=body):
                artifact = self.ingest(
                    [self.source(doi=None, arxiv_id=ARXIV, year=2021)],
                    [self.claim()])
                resolved, _ = self.resolve(artifact, {ARXIV_API: (200, body)})
                observation = self.observation(resolved, "arxiv")
                self.assertEqual(observation["outcome"], "error")
                self.assertIn("not an Atom feed", observation["reason"])
                verification = self.verification(resolved)
                self.assertEqual((verification["identity_status"],
                                  verification["resolver_status"]),
                                 ("unchecked", "UNVERIFIED_OFFLINE"))
                claim = self.eligibility(resolved, "--normalize-whitespace")["C1"]
                self.assertNotEqual(claim["eligibility"], "BLOCKED_NOT_FOUND")
                self.assertEqual(claim["eligibility"], "UNVERIFIED")

    # 2. An efetch record must carry the requested PMID.

    def test_efetch_for_another_pmid_attaches_nothing(self):
        bodies = {"different PMID": efetch_body(pmid="27182818"),
                  "missing PMID": efetch_body().replace(
                      ("<PMID>%s</PMID>" % PMID).encode(), b""),
                  "empty PMID": efetch_body(pmid="")}
        for name, body in bodies.items():
            with self.subTest(case=name):
                artifact = self.ingest([self.source(doi=None, pmid=PMID)],
                                       [self.claim()])
                resolved, _ = self.resolve(artifact, {
                    ESUMMARY: (200, esummary_body()), EFETCH: (200, body)})
                source = json.loads(resolved.read_text())["sources"][0]
                self.assertNotIn("fetched_text", source)
                observation = self.observation(resolved, "pubmed")
                self.assertTrue(observation["incomplete"])
                self.assertTrue(any("no PubmedArticle with MedlineCitation/PMID"
                                    in r for r in observation["reasons"]))
                verification = self.verification(resolved)
                self.assertEqual(verification["retraction_status"], "unknown")
                self.assertEqual(verification["resolver_status"], "PARTIAL")
                claim = self.eligibility(resolved)["C1"]
                self.assertNotEqual(claim["quote_status"], "QUOTE_VERIFIED")
                self.assertNotEqual(claim["eligibility"], "SUPPORTED")

    def test_efetch_set_selects_the_requested_pmid(self):
        other = efetch_body(abstract="Unrelated abstract.", pmid="27182818")
        mine = efetch_body()
        start = b"<PubmedArticle>"
        body = mine.replace(start, other[other.index(start):other.index(
            b"</PubmedArticleSet>")] + start, 1)
        self.assertEqual(body.count(start), 2)
        artifact = self.ingest([self.source(doi=None, pmid=PMID)], [self.claim()])
        resolved, _ = self.resolve(artifact, {
            ESUMMARY: (200, esummary_body()), EFETCH: (200, body)})
        source = json.loads(resolved.read_text())["sources"][0]
        self.assertEqual(source["fetched_text"]["text"], ABSTRACT)
        self.assertEqual(self.verification(resolved)["retraction_status"], "clear")
        self.assertEqual(self.eligibility(resolved)["C1"]["eligibility"], "SUPPORTED")

    # 3. A Crossref notice entry that cannot be read is no clear answer.

    def test_malformed_crossref_notices_never_clear(self):
        def crossref_with(field, value):
            message = json.loads(crossref_body())["message"]
            message[field] = value
            return json.dumps({"message": message}).encode()

        values = {"string": "none", "object": {}, "string item": ["retraction"],
                  "int type": [{"type": 42}],
                  "list type": [{"type": ["retraction"]}],
                  "missing type": [{"DOI": "10.1234/notice"}],
                  "null type": [{"type": None, "DOI": "10.1234/notice"}],
                  "empty type": [{"type": " "}],
                  "int DOI": [{"type": "correction", "DOI": 7}]}
        for field in ("updated-by", "update-to"):
            for name, value in values.items():
                with self.subTest(field=field, case=name):
                    artifact = self.ingest([self.source()], [self.claim()])
                    resolved, _ = self.resolve(artifact, clean_doi_routes(**{
                        CROSSREF: (200, crossref_with(field, value))}))
                    observation = self.observation(resolved, "crossref")
                    self.assertEqual(observation["outcome"], "error")
                    self.assertIn("unexpected JSON shape", observation["reason"])
                    verification = self.verification(resolved)
                    self.assertNotEqual(verification["retraction_status"], "clear")
                    self.assertNotEqual(verification["resolver_status"], "RESOLVED")
                    claim = self.eligibility(resolved, *self.pin())["C1"]
                    self.assertNotEqual(claim["eligibility"], "SUPPORTED")

    def test_readable_unknown_crossref_notice_type_still_answers(self):
        notice = {"type": "new_version", "DOI": "10.1234/v2", "source": "publisher"}
        artifact = self.ingest([self.source()], [self.claim()])
        resolved, _ = self.resolve(artifact, clean_doi_routes(**{
            CROSSREF: (200, crossref_body(updated_by=[notice]))}))
        self.assertEqual(self.verification(resolved)["retraction_status"], "clear")
        self.assertEqual(self.eligibility(resolved, *self.pin())["C1"]["eligibility"],
                         "SUPPORTED")

    # 4. An OpenAlex body without a work and a boolean is_retracted is no answer.

    def test_openalex_empty_error_or_flagless_body_never_clears(self):
        work = json.loads(openalex_body())
        bodies = {"empty": b"{}",
                  "error": b'{"error": "quota exceeded"}',
                  "error beside work": json.dumps(dict(work, error="quota")).encode(),
                  "no is_retracted": json.dumps(
                      {"id": "https://openalex.org/W1", "title": "Paper"}).encode(),
                  "null is_retracted": json.dumps(
                      dict(work, is_retracted=None)).encode(),
                  "no id or title": json.dumps(
                      {k: v for k, v in work.items()
                       if k not in ("title", "display_name")}).encode()}
        for name, body in bodies.items():
            for crossref in ((200, crossref_body()), (404, b"")):
                with self.subTest(case=name, crossref=crossref[0]):
                    artifact = self.ingest([self.source()], [self.claim()])
                    resolved, _ = self.resolve(artifact, {
                        CROSSREF: crossref, OPENALEX: (200, body)})
                    self.assertEqual(self.observation(resolved, "openalex")
                                     ["outcome"], "error")
                    verification = self.verification(resolved)
                    self.assertNotEqual(verification["retraction_status"], "clear")
                    self.assertNotEqual(verification["resolver_status"], "RESOLVED")
                    claim = self.eligibility(resolved, *self.pin())["C1"]
                    self.assertNotEqual(claim["eligibility"], "SUPPORTED")

    # 5. Generational and degree suffixes are not the family name.

    def test_display_family_drops_trailing_suffixes(self):
        cases = {"Ada Fixture Jr.": "Fixture", "Ada Fixture Jr., Ph.D.": "Fixture",
                 "Ada Fixture, Jr.": "Fixture", "Jane Doe III, PhD": "Doe",
                 "John Smith M.D.": "Smith", "Carl Gauss SR": "Gauss",
                 "Ada Fixture": "Fixture", "Jr.": "Jr.", "": ""}
        for name, family in cases.items():
            with self.subTest(name=name):
                self.assertEqual(LIT._display_family(name), family)
        for display, cited in (("Ada Fixture Jr.", "Ada Fixture"),
                               ("Ada Fixture Jr.", "Fixture, A."),
                               ("Jane Doe III, PhD", "Jane Doe"),
                               ("John Smith M.D.", "John Smith")):
            with self.subTest(display=display, cited=cited):
                self.assertTrue(LIT.author_matches(cited,
                                                   LIT._display_family(display)))

    def test_suffixed_display_names_match_end_to_end(self):
        for cited in ("Ada Fixture", "Fixture, A."):
            with self.subTest(registry="openalex", cited=cited):
                artifact = self.ingest([self.source(authors=[cited])],
                                       [self.claim()])
                resolved, _ = self.resolve(artifact, clean_doi_routes(**{
                    OPENALEX: (200, openalex_body().replace(
                        b"Ada Fixture", b"Ada Fixture Jr."))}))
                self.assertEqual(self.observation(resolved, "openalex")
                                 ["author_match"], True)
                self.assertEqual(self.verification(resolved)["identity_status"],
                                 "matched")
            with self.subTest(registry="arxiv", cited=cited):
                artifact = self.ingest(
                    [self.source(doi=None, arxiv_id=ARXIV, year=2021,
                                 authors=[cited])], [self.claim()])
                resolved, _ = self.resolve(artifact, {ARXIV_API: (200, arxiv_body(
                    ).replace(b"Ada Fixture", b"Ada Fixture Jr., Ph.D."))})
                self.assertEqual(self.verification(resolved)["identity_status"],
                                 "matched")


class TestReviewRound6Findings(LiteratureCase):
    """Registry error answers are never not_found; consortium authors keep position."""

    def verification(self, resolved):
        return json.loads(resolved.read_text())["sources"][0]["verification"]

    def observation(self, resolved, resolver):
        return next(o for o in self.verification(resolved)["observations"]
                    if o["resolver"] == resolver)

    def assert_errored(self, resolved, resolver, *flags):
        self.assertEqual(self.observation(resolved, resolver)["outcome"], "error")
        verification = self.verification(resolved)
        self.assertEqual((verification["identity_status"],
                          verification["resolver_status"]),
                         ("unchecked", "UNVERIFIED_OFFLINE"))
        claim = self.eligibility(resolved, *flags)["C1"]
        self.assertNotEqual(claim["eligibility"], "BLOCKED_NOT_FOUND")
        self.assertEqual(claim["eligibility"], "UNVERIFIED")

    # 1. Only a missing-document per-record PubMed error is not_found.

    def esummary_record_error(self, error):
        return json.dumps({"result": {"uids": [PMID], PMID: {
            "uid": PMID, "error": error}}}).encode()

    def test_pubmed_missing_document_record_error_is_not_found(self):
        for error in ("cannot get document summary", "Cannot Get Document Summary",
                      "Invalid uid 0 at position=0"):
            with self.subTest(error=error):
                artifact = self.ingest([self.source(doi=None, pmid=PMID)],
                                       [self.claim()])
                resolved, _ = self.resolve(artifact, {
                    ESUMMARY: (200, self.esummary_record_error(error))})
                self.assertEqual(self.observation(resolved, "pubmed")["outcome"],
                                 "answered")
                self.assertEqual(self.verification(resolved)["identity_status"],
                                 "not_found")
                self.assertEqual(self.eligibility(resolved)["C1"]["eligibility"],
                                 "BLOCKED_NOT_FOUND")

    def test_pubmed_transient_record_error_is_an_error_not_not_found(self):
        for error in ("temporary backend timeout", "temporary server error",
                      "API rate limit exceeded", "", "   ", None, 42,
                      {"message": "cannot get document summary"}):
            with self.subTest(error=error):
                artifact = self.ingest([self.source(doi=None, pmid=PMID)],
                                       [self.claim()])
                resolved, _ = self.resolve(artifact, {
                    ESUMMARY: (200, self.esummary_record_error(error)),
                    EFETCH: (200, efetch_body())})
                self.assertIn("record error",
                              self.observation(resolved, "pubmed")["reason"])
                self.assert_errored(resolved, "pubmed")

    # 2. An arXiv Atom error entry is an error; an empty feed is not_found.

    def test_arxiv_error_entry_is_an_error_not_not_found(self):
        entries = {
            "http errors id": "<entry><id>http://arxiv.org/api/errors#"
                              "incorrect_id_format_for_2101.01234</id>"
                              "<title>Error</title><summary>incorrect id format "
                              "for 2101.01234</summary></entry>",
            "https errors id": "<entry><id>https://arxiv.org/API/Errors#x</id>"
                               "<title>Something</title></entry>",
            "error title only": "<entry><id>http://arxiv.org/abs/x</id>"
                                "<title>  error </title></entry>",
            "error beside a real entry": "<entry><id>http://arxiv.org/api/"
                                         "errors#x</id><title>Error</title>"
                                         "</entry>" + arxiv_entry()}
        for name, entry in entries.items():
            with self.subTest(case=name):
                artifact = self.ingest(
                    [self.source(doi=None, arxiv_id=ARXIV, year=2021)],
                    [self.claim()])
                resolved, _ = self.resolve(artifact, {ARXIV_API: (200, arxiv_body(
                    entries=[entry]))})
                self.assertIn("API error entry",
                              self.observation(resolved, "arxiv")["reason"])
                self.assert_errored(resolved, "arxiv", "--normalize-whitespace")

    def test_arxiv_feed_without_entries_is_still_not_found(self):
        artifact = self.ingest([self.source(doi=None, arxiv_id=ARXIV, year=2021)],
                               [self.claim()])
        resolved, _ = self.resolve(artifact, {ARXIV_API: (200, arxiv_body(
            entries=[]))})
        self.assertEqual(self.verification(resolved)["identity_status"],
                         "not_found")
        self.assertEqual(self.eligibility(resolved)["C1"]["eligibility"],
                         "BLOCKED_NOT_FOUND")

    # 3. A present OpenAlex is_pulled must be a boolean; null is malformed.

    def test_openalex_null_is_pulled_is_an_error_not_clear(self):
        work = json.loads(openalex_body())
        work["is_pulled"] = None
        for crossref in ((200, crossref_body()), (404, b"")):
            with self.subTest(crossref=crossref[0]):
                artifact = self.ingest([self.source()], [self.claim()])
                resolved, _ = self.resolve(artifact, {
                    CROSSREF: crossref, OPENALEX: (200, json.dumps(work).encode())})
                observation = self.observation(resolved, "openalex")
                self.assertEqual(observation["outcome"], "error")
                self.assertIn("is_pulled", observation["reason"])
                self.assertNotEqual(self.verification(resolved)
                                    ["retraction_status"], "clear")
                claim = self.eligibility(resolved, *self.pin())["C1"]
                self.assertNotEqual(claim["eligibility"], "SUPPORTED")

    def test_openalex_without_is_pulled_still_clears(self):
        work = json.loads(openalex_body())
        self.assertNotIn("is_pulled", work)
        artifact = self.ingest([self.source()], [self.claim()])
        resolved, _ = self.resolve(artifact, {
            CROSSREF: (404, b""), OPENALEX: (200, json.dumps(work).encode())})
        self.assertEqual(self.observation(resolved, "openalex")["outcome"],
                         "answered")
        self.assertEqual(self.verification(resolved)["retraction_status"], "clear")
        self.assertEqual(self.eligibility(resolved, *self.pin())["C1"]["eligibility"],
                         "SUPPORTED")

    # 4. A PubMed consortium first author keeps its position and whole name.

    CONSORTIUM = "ENCODE Project Consortium"

    def consortium_esummary(self):
        record = json.loads(esummary_body())
        record["result"][PMID]["authors"] = [
            {"name": self.CONSORTIUM, "authtype": "CollectiveName",
             "clusterid": ""},
            {"name": "Smith J", "authtype": "Author", "clusterid": ""}]
        return json.dumps(record).encode()

    def consortium_efetch(self):
        return efetch_body().replace(
            b"<AuthorList><Author><LastName>Fixture</LastName><ForeName>Ada"
            b"</ForeName></Author></AuthorList>",
            b"<AuthorList><Author><CollectiveName>ENCODE Project Consortium"
            b"</CollectiveName></Author><Author><LastName>Smith</LastName>"
            b"<ForeName>Jane</ForeName></Author></AuthorList>")

    def test_consortium_first_pubmed_paper_matches_and_verifies(self):
        self.assertIn(b"CollectiveName", self.consortium_efetch())
        for cited in (self.CONSORTIUM, "encode project consortium.",
                      "The ENCODE Project Consortium"):
            with self.subTest(cited=cited):
                artifact = self.ingest(
                    [self.source(doi=None, pmid=PMID, authors=[cited, "Jane Smith"])],
                    [self.claim()])
                resolved, _ = self.resolve(artifact, {
                    ESUMMARY: (200, self.consortium_esummary()),
                    EFETCH: (200, self.consortium_efetch())})
                observation = self.observation(resolved, "pubmed")
                self.assertEqual(observation["author_match"], True)
                self.assertEqual(self.verification(resolved)["identity_status"],
                                 "matched")
                claim = self.eligibility(resolved)["C1"]
                self.assertEqual((claim["quote_status"], claim["eligibility"]),
                                 ("QUOTE_VERIFIED", "SUPPORTED"))

    def test_consortium_first_pubmed_paper_cited_with_wrong_author_blocks(self):
        for cited in ("Jane Smith", "Ada Fixture"):
            with self.subTest(cited=cited):
                artifact = self.ingest(
                    [self.source(doi=None, pmid=PMID, authors=[cited])],
                    [self.claim()])
                resolved, _ = self.resolve(artifact, {
                    ESUMMARY: (200, self.consortium_esummary()),
                    EFETCH: (200, self.consortium_efetch())})
                self.assertEqual(self.verification(resolved)["identity_status"],
                                 "mismatch")
                self.assertEqual(self.eligibility(resolved)["C1"]["eligibility"],
                                 "BLOCKED_MISMATCH")

    def test_esummary_consortium_author_keeps_its_whole_name(self):
        # efetch unavailable: identity rests on the esummary author list.
        for cited, identity in ((self.CONSORTIUM, "matched"),
                                ("Ada Encode", "mismatch"),
                                ("Jane Smith", "mismatch")):
            with self.subTest(cited=cited):
                artifact = self.ingest(
                    [self.source(doi=None, pmid=PMID, authors=[cited])],
                    [self.claim()])
                resolved, _ = self.resolve(artifact, {
                    ESUMMARY: (200, self.consortium_esummary()),
                    EFETCH: (503, b"")})
                self.assertEqual(self.observation(resolved, "pubmed")
                                 ["identity_status"], identity)


if __name__ == "__main__":
    unittest.main()
