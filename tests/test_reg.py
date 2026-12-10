#!/usr/bin/env python3
"""Offline tests for the reg.py CLI, local KB, and registry validator.

No network access: every test either calls a pure helper, exercises the local
SQLite KB seeded from the repo, or monkeypatches the HTTP layer.

Run:
  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tools"))

# reg.py reads these at import time, so point them at a throwaway directory
# before importing it.
TMP_ROOT = Path(tempfile.mkdtemp(prefix="us-reg-tests-"))
os.environ["US_REG_CACHE"] = str(TMP_ROOT / "cache")
os.environ["US_REG_KB"] = str(TMP_ROOT / "kb.sqlite")

import mcp_server  # noqa: E402
import reg  # noqa: E402
import check_freshness  # noqa: E402
import validate_registry  # noqa: E402


def tearDownModule() -> None:
    shutil.rmtree(TMP_ROOT, ignore_errors=True)


class TestPureHelpers(unittest.TestCase):
    def test_pdf_year_and_urls(self) -> None:
        self.assertEqual(reg._pdf_year("K191716"), 2019)
        self.assertEqual(reg._pdf_year("K233577"), 2023)
        self.assertEqual(reg._pdf_year("K000001"), 2000)
        self.assertEqual(
            reg._summary_pdf_url("K191716"),
            "https://www.accessdata.fda.gov/cdrh_docs/pdf19/K191716.pdf",
        )
        self.assertEqual(
            reg._summary_pdf_url("DEN200033"),
            "https://www.accessdata.fda.gov/cdrh_docs/reviews/DEN200033.pdf",
        )
        self.assertIsNone(reg._summary_pdf_url("PMA001"))

    def test_normalize_510k_marks_de_novo(self) -> None:
        record = reg._normalize_510k(
            {
                "k_number": "DEN200033",
                "device_name": "NightWare",
                "product_code": "QVO",
                "decision_date": "2020-11-06",
                "openfda": {"regulation_number": "882.5801", "device_class": "2"},
            }
        )
        self.assertTrue(record["is_de_novo"])
        self.assertEqual(record["regulation_number"], "882.5801")
        self.assertIn("DEN200033", record["summary_pdf_url"])

    def test_md_table_escapes_pipes_and_newlines(self) -> None:
        table = reg._md_table(["A", "B"], [["x|y", "line\nbreak"]])
        self.assertIn("x\\|y", table)
        self.assertIn("line break", table)

    def test_parallel_isolates_failures(self) -> None:
        def boom() -> None:
            raise ValueError("nope")

        results, errors = reg._run_parallel({"ok": lambda: 1, "boom": boom}, jobs=2)
        self.assertEqual(results, {"ok": 1})
        self.assertIn("boom", errors)
        self.assertIn("nope", errors["boom"])

    def test_search_terms_drop_stopwords(self) -> None:
        # This query used to OR in "OR" and match every document.
        self.assertEqual(reg._search_terms('QVO" OR "*'), ["QVO"])
        self.assertEqual(reg._search_terms("predicate for the device"), ["predicate", "device"])
        # A query made only of stopwords still searches for them.
        self.assertEqual(reg._search_terms("the of and"), ["the", "of", "and"])

    def test_search_terms_support_korean(self) -> None:
        self.assertEqual(reg._search_terms("미국 규제 처음"), ["미국", "규제", "처음"])
        self.assertEqual(reg._strip_ko_particle("규제를"), "규제")
        self.assertEqual(reg._strip_ko_particle("한국어로"), "한국어")
        self.assertEqual(reg._strip_ko_particle("미국"), "미국")

    def test_search_terms_strip_trailing_punctuation(self) -> None:
        # "device." used to reach the LIKE fallback as %device.% and miss
        # documents that only say "device".
        self.assertEqual(reg._search_terms("device."), ["device"])
        self.assertEqual(reg._search_terms("predicate, device"), ["predicate", "device"])
        # Inner dots are meaningful and must survive.
        self.assertEqual(reg._search_terms("820.1"), ["820.1"])

    def test_like_pattern_escapes_wildcards(self) -> None:
        self.assertEqual(reg._like_pattern("50%_x"), "%50\\%\\_x%")
        self.assertEqual(reg._like_pattern("a\\b"), "%a\\\\b%")

    def test_registry_verification_flags_bulk_dates(self) -> None:
        entries = [{"last_verified": "2026-01-01"} for _ in range(8)]
        self.assertEqual(reg._registry_verification(entries)["mode"], "bulk")

        evidenced = [{"last_verified": "2026-01-01", "verified_via": "page opened"} for _ in range(8)]
        self.assertEqual(reg._registry_verification(evidenced)["mode"], "bulk-evidenced")

        spread = [{"last_verified": f"2026-01-0{day}"} for day in range(1, 8)]
        self.assertEqual(reg._registry_verification(spread)["mode"], "per-entry")


class TestCache(unittest.TestCase):
    def test_cache_key_is_stable(self) -> None:
        first = reg._cache_key("https://example.test/x", {"a": "1"})
        second = reg._cache_key("https://example.test/x", {"a": "1"})
        other = reg._cache_key("https://example.test/x", {"a": "2"})
        self.assertEqual(first, second)
        self.assertNotEqual(first, other)

    def test_cache_read_honours_ttl_and_bad_json(self) -> None:
        key = reg._cache_key("https://example.test/ttl", None)
        path = reg._cache_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"fetched_at": time.time() - 7200, "body": {"ok": True}}),
            encoding="utf-8",
        )
        self.assertIsNone(reg._cache_read(key, 60))
        self.assertEqual(reg._cache_read(key, 86400)["body"], {"ok": True})

        path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(reg._cache_read(key, 60))


class TestRefreshCacheWiring(unittest.TestCase):
    """`kb refresh --no-cache` must actually change the fetch mode."""

    def _cfr_doc(self) -> dict:
        return {
            "_meta": {"retrieved_at": "2026-01-01T00:00:00Z", "as_of": "2026-01-01", "url": "https://ecfr.test"},
            "heading": "Heading",
            "human_url": "https://www.ecfr.gov/current/title-21/section-820.1",
            "text": "body",
        }

    def test_fetch_cfr_forwards_cache_flags(self) -> None:
        with mock.patch.object(reg, "ecfr_get", return_value=self._cfr_doc()) as called:
            reg._kb_fetch_cfr("21", "820.1", False, use_cache=False, ttl=123)
            called.assert_called_once_with("21", section="820.1", use_cache=False, ttl=123)

    def test_fetch_cfr_defaults_to_cache(self) -> None:
        with mock.patch.object(reg, "ecfr_get", return_value=self._cfr_doc()) as called:
            reg._kb_fetch_cfr("21", "820.1", False)
            called.assert_called_once_with("21", section="820.1", use_cache=True, ttl=reg.DEFAULT_TTL)


class TestKnowledgeBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        reg.kb_init(force=True)

    def test_fts_search_finds_qvo(self) -> None:
        # "QVO" works through both FTS5 and the LIKE fallback, so this test is
        # valid on a Python build without FTS5.
        result = reg.kb_search("QVO")
        self.assertGreater(result["count"], 0)
        self.assertTrue(any("QVO" in row["id"].upper() or "QVO" in (row["title"] or "").upper()
                            for row in result["results"]))

    def test_get_by_exact_id(self) -> None:
        result = reg.kb_get("cfr-21-882.5801")
        self.assertEqual(result["document"]["id"], "cfr-21-882.5801")
        self.assertNotIn("ambiguous", result["_meta"])

    def test_get_by_shared_url_is_disambiguated(self) -> None:
        url = "https://www.ecfr.gov/current/title-21/section-882.5801"
        result = reg.kb_get(url)
        # Deterministic: the full CFR text wins over the guidance stub, and the
        # alternative is disclosed instead of silently dropped.
        self.assertEqual(result["document"]["id"], "cfr-21-882.5801")
        self.assertTrue(result["_meta"].get("ambiguous"))
        self.assertIn("guidance:21-cfr-882-5801", [alt["id"] for alt in result["_meta"]["alternatives"]])

    def test_get_with_source_type_disambiguates(self) -> None:
        url = "https://www.ecfr.gov/current/title-21/section-882.5801"
        result = reg.kb_get(url, source_type="guidance")
        self.assertEqual(result["document"]["id"], "guidance:21-cfr-882-5801")
        self.assertNotIn("ambiguous", result["_meta"])

    def test_get_unknown_key_raises(self) -> None:
        with self.assertRaises(reg.RegError):
            reg.kb_get("no-such-document-anywhere")

    def test_export_formats(self) -> None:
        as_json = reg.kb_export(fmt="json")
        payload = json.loads(as_json)
        self.assertGreaterEqual(payload["count"], 50)
        self.assertEqual(payload["count"], len(payload["documents"]))

        as_jsonl = reg.kb_export(fmt="jsonl")
        lines = [line for line in as_jsonl.splitlines() if line.strip()]
        self.assertGreaterEqual(len(lines), 50)
        json.loads(lines[0])

        as_md = reg.kb_export(fmt="md")
        self.assertTrue(as_md.startswith("# US Sleep Regulatory"))

    def test_export_rejects_unknown_format(self) -> None:
        with self.assertRaises(reg.RegError):
            reg.kb_export(fmt="xml")

    def test_korean_search_finds_beginner_mode(self) -> None:
        for query, expected in (
            ("초심자 쉬운 설명", "internal:beginner-mode"),
            ("미국 규제 처음", "internal:beginner-mode"),
            ("규제를 쉽게 설명해줘", "internal:beginner-mode"),
            ("한국어로 답해줘", "internal:output-language"),
        ):
            ids = [row["id"] for row in reg.kb_search(query, limit=5)["results"]]
            self.assertIn(expected, ids, f"{query!r} did not find {expected}: {ids}")

    def test_empty_query_applies_filters(self) -> None:
        # Regression: `kb search --source-type cfr` with no query used to
        # return every document type.
        result = reg.kb_search("", source_type="cfr", limit=50)
        self.assertGreater(result["count"], 0)
        self.assertEqual({row["source_type"] for row in result["results"]}, {"cfr"})

    def test_upsert_writes_url_only_change(self) -> None:
        conn = reg._kb_connect()
        try:
            doc = {
                "id": "test:url-change",
                "title": "T",
                "text": "same body",
                "source_type": "internal",
                "url": "https://a.example",
            }
            reg._kb_upsert(conn, doc)
            self.assertEqual(reg._kb_upsert(conn, {**doc, "url": "https://b.example"}), "updated")
            url = conn.execute("SELECT url FROM documents WHERE id = 'test:url-change'").fetchone()["url"]
            self.assertEqual(url, "https://b.example")
            conn.execute("DELETE FROM documents WHERE id = 'test:url-change'")
            conn.commit()
        finally:
            conn.close()

    def test_disabled_fts_is_retried_after_sqlite_change(self) -> None:
        conn = reg._kb_connect()
        if not reg._kb_fts_enabled(conn):
            conn.close()
            self.skipTest("FTS5 unavailable in this SQLite build")
        conn.execute("UPDATE meta SET value = '0' WHERE key = 'fts'")
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('fts_probe_sqlite', '0.0.0') "
            "ON CONFLICT(key) DO UPDATE SET value = '0.0.0'"
        )
        conn.commit()
        conn.close()
        conn = reg._kb_connect()
        try:
            self.assertTrue(reg._kb_fts_enabled(conn))
        finally:
            conn.close()

    def test_export_writes_json_to_out(self) -> None:
        out = TMP_ROOT / "nested" / "export.json"
        reg.kb_export(fmt="json", out=str(out))
        payload = json.loads(out.read_text(encoding="utf-8"))
        self.assertGreaterEqual(payload["count"], 50)

    def test_connect_while_another_writer_holds_the_lock(self) -> None:
        # Regression: PRAGMA journal_mode=WAL and CREATE TABLE on every
        # connection raised "database is locked" during concurrent kb use.
        reg.kb_init(force=False)
        writer = sqlite3.connect(str(reg.kb_path()), timeout=1)
        try:
            writer.execute("BEGIN IMMEDIATE")
            conn = reg._kb_connect()
            conn.close()
        finally:
            writer.rollback()
            writer.close()


class TestCliContract(unittest.TestCase):
    """The flags the README documents must do what the README says."""

    @classmethod
    def setUpClass(cls) -> None:
        reg.kb_init(force=True)

    def tearDown(self) -> None:
        reg.OUTPUT_LANG = "en"

    def _run(self, argv: list[str]) -> str:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = reg.main(argv)
        self.assertEqual(code, 0)
        return buffer.getvalue()

    def test_export_defaults_to_markdown(self) -> None:
        self.assertTrue(self._run(["kb", "export"]).startswith("# US Sleep Regulatory"))

    def test_export_format_json_emits_json(self) -> None:
        payload = json.loads(self._run(["kb", "export", "--format", "json"]))
        self.assertIn("documents", payload)

    def test_export_format_md_emits_markdown(self) -> None:
        self.assertTrue(self._run(["kb", "export", "--format", "md"]).startswith("# US Sleep Regulatory"))

    def test_export_jsonl_flag_emits_ndjson(self) -> None:
        text = self._run(["kb", "export", "--jsonl"])
        self.assertNotIn("documents", text.splitlines()[0])
        json.loads(text.splitlines()[0])

    def test_get_source_type_flag(self) -> None:
        url = "https://www.ecfr.gov/current/title-21/section-882.5801"
        payload = json.loads(self._run(["kb", "get", url, "--source-type", "guidance"]))
        self.assertEqual(payload["document"]["source_type"], "guidance")

    def test_lang_ko_localizes_markdown(self) -> None:
        text = self._run(["kb", "search", "QVO", "--lang", "ko", "--format", "md"])
        self.assertIn("**로컬**", text)
        self.assertIn("| ID | 유형 | 상태 |", text)

    def test_lang_en_is_default(self) -> None:
        text = self._run(["kb", "search", "QVO", "--format", "md"])
        self.assertIn("**local**", text)


class TestGuidanceRegistry(unittest.TestCase):
    def test_repo_registry_has_no_structural_errors(self) -> None:
        data = validate_registry.load_registry(ROOT / "references" / "guidance-registry.json")
        errors, warnings = validate_registry.validate(data)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_guidance_search_reports_verification_mode(self) -> None:
        result = reg.guidance_search(topic="device")
        self.assertIn("verification", result["_meta"])
        self.assertIn(result["_meta"]["verification"]["mode"], {"bulk", "bulk-evidenced", "per-entry"})
        self.assertGreater(result["count"], 0)

    def test_guidance_search_accepts_string_topics(self) -> None:
        entries = [
            {
                "id": "x",
                "title": "T",
                "topics": "device",
                "status": "Final",
                "last_verified": "2026-01-01",
            }
        ]
        with mock.patch.object(reg, "load_guidance", return_value=entries):
            self.assertEqual(reg.guidance_search(topic="device")["count"], 1)

    def test_validator_accepts_bulk_dates_with_evidence(self) -> None:
        entries = [
            {
                "id": f"entry-{index}",
                "title": "x",
                "status": "Final",
                "issued": "2024-01",
                "topics": ["device"],
                "url": f"https://example.test/{index}",
                "last_verified": "2026-01-01",
                "verified_via": "page opened 2026-01-01",
            }
            for index in range(6)
        ]
        _errors, warnings = validate_registry.validate(
            {"schema_version": "1", "last_updated": "2026-01-01", "entries": entries}
        )
        self.assertFalse(any("bulk verification" in warning for warning in warnings))

    def test_validator_catches_duplicate_ids_and_bad_status(self) -> None:
        entries = [
            {
                "id": "dup",
                "title": "x",
                "status": "Final",
                "issued": "2024-01",
                "topics": ["device"],
                "url": "https://example.test/x",
                "last_verified": "2026-01-01",
            }
            for _ in range(6)
        ]
        entries[1]["status"] = "Definitely a real status"
        errors, warnings = validate_registry.validate(
            {"schema_version": "1", "last_updated": "2026-01-01", "entries": entries}
        )
        self.assertTrue(any("duplicate id" in error for error in errors))
        self.assertTrue(any("unknown status" in error for error in errors))
        self.assertTrue(any("bulk verification" in warning for warning in warnings))


class TestMcpSurface(unittest.TestCase):
    def test_tool_count_and_dispatch(self) -> None:
        names = [tool["name"] for tool in mcp_server.TOOLS]
        self.assertEqual(len(names), 17)
        self.assertEqual(len(set(names)), len(names))

        result = mcp_server._dispatch("kb_stats", {})
        self.assertGreaterEqual(result["documents"], 50)
        self.assertIn("count", mcp_server._dispatch("kb_stale", {}))

    def test_kb_get_schema_accepts_source_type(self) -> None:
        tool = next(tool for tool in mcp_server.TOOLS if tool["name"] == "kb_get")
        self.assertIn("source_type", tool["inputSchema"]["properties"])


class TestDocsMatchCode(unittest.TestCase):
    """Documentation drift is a silent failure mode in a skill repo."""

    def test_english_readme_lists_every_mcp_tool(self) -> None:
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        block = text.split("Tools:", 1)[1].lstrip().split("\n\n", 1)[0]
        named = set(re.findall(r"`([a-z0-9_]+)`", block))
        actual = {tool["name"] for tool in mcp_server.TOOLS}
        self.assertEqual(named, actual)

    def test_korean_readme_lists_every_mcp_tool(self) -> None:
        text = (ROOT / "README.ko.md").read_text(encoding="utf-8")
        block = text.split("제공 도구:", 1)[1].lstrip().split("\n\n", 1)[0]
        named = set(re.findall(r"`([a-z0-9_]+)`", block))
        actual = {tool["name"] for tool in mcp_server.TOOLS}
        self.assertEqual(named, actual)

    def test_version_files_agree(self) -> None:
        version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        shell = re.search(r'DEFAULT_VERSION="([^"]+)"', (ROOT / "install.sh").read_text(encoding="utf-8"))
        powershell = re.search(r'\$DefaultVersion = "([^"]+)"', (ROOT / "install.ps1").read_text(encoding="utf-8"))
        self.assertIsNotNone(shell)
        self.assertIsNotNone(powershell)
        self.assertEqual(version, shell.group(1))
        self.assertEqual(version, powershell.group(1))
        self.assertEqual(version, reg.VERSION)


class TestFollowedCodes(unittest.TestCase):
    def tearDown(self) -> None:
        reg.kb_follow_remove(["QMF"])

    def test_follow_add_list_remove_and_refresh_set(self) -> None:
        reg.kb_follow_add(["qmf"])
        listed = [row["product_code"] for row in reg.kb_follow_list()["followed"]]
        self.assertIn("QMF", listed)

        conn = reg._kb_connect()
        try:
            self.assertIn("QMF", reg._refresh_product_codes(conn))
        finally:
            conn.close()

        reg.kb_follow_remove(["QMF"])
        remaining = [row["product_code"] for row in reg.kb_follow_list()["followed"]]
        self.assertNotIn("QMF", remaining)

    def test_invalid_product_code_rejected(self) -> None:
        with self.assertRaises(reg.RegError):
            reg.kb_follow_add(["TOOLONG"])


class TestReinitPreservesUserData(unittest.TestCase):
    def test_force_reinit_keeps_notes_and_ingested_files(self) -> None:
        original = os.environ["US_REG_KB"]
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["US_REG_KB"] = str(Path(tmp) / "kb.sqlite")
            try:
                reg.kb_init(force=True)
                note = reg.kb_note_add("durable note", title="Durable")
                ingest = reg.kb_ingest(str(ROOT / "examples" / "README.md"))
                self.assertGreaterEqual(ingest["count"], 1)
                reg.kb_init(force=True)
                self.assertIn(note["id"], [row["id"] for row in reg.kb_note_list()["results"]])
                conn = reg._kb_connect()
                try:
                    kept = conn.execute(
                        "SELECT count(*) AS n FROM documents WHERE id LIKE 'ingest:%'"
                    ).fetchone()["n"]
                finally:
                    conn.close()
                self.assertGreaterEqual(kept, 1)
            finally:
                os.environ["US_REG_KB"] = original


class TestNegativeCache(unittest.TestCase):
    def test_not_found_is_cached(self) -> None:
        url = "https://example.test/not-found"
        params = {"q": "x"}
        path = reg._cache_path(reg._cache_key(url, params))
        path.unlink(missing_ok=True)
        with mock.patch.object(reg, "_request", side_effect=reg.ApiNotFound("no matches")) as request:
            body, meta = reg._get_json(url, params)
            self.assertTrue(meta.get("not_found"))
            body2, meta2 = reg._get_json(url, params)
        self.assertEqual(request.call_count, 1)
        self.assertTrue(meta2.get("cached"))
        self.assertTrue(body2["meta"]["not_found"])
        path.unlink(missing_ok=True)


class TestSummaryCache(unittest.TestCase):
    def test_unextractable_pdf_is_redownloaded(self) -> None:
        pdf_path = reg.CACHE_DIR / "pdfs" / "K000001.pdf"
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(b"%PDF-stale")
        record = {"k_number": "K000001", "summary_pdf_url": "https://example.test/K000001.pdf"}
        search_out = {
            "_meta": {"source": "x", "url": "u", "retrieved_at": "2026-01-01T00:00:00Z"},
            "results": [record],
        }

        def fake_download(url: str, path: Path) -> Path:
            path.write_bytes(b"%PDF-fresh")
            return path

        with mock.patch.object(reg, "fda_510k_search", return_value=search_out), \
             mock.patch.object(reg, "_extract_pdf_text", side_effect=[(None, "none"), ("recovered", "pdftotext")]), \
             mock.patch.object(reg, "_download", side_effect=fake_download) as download:
            out = reg.fda_510k_get("K000001", fetch_summary=True)
        download.assert_called_once()
        self.assertEqual(out["results"]["summary_text"], "recovered")
        pdf_path.unlink(missing_ok=True)


class TestDownload(unittest.TestCase):
    def test_non_pdf_response_leaves_no_file(self) -> None:
        class Response:
            headers: dict = {}

            def read(self) -> bytes:
                return b"<html>blocked</html>"

            def __enter__(self) -> "Response":
                return self

            def __exit__(self, *args: object) -> None:
                return None

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "x.pdf"
            with mock.patch.object(reg.urllib.request, "urlopen", return_value=Response()):
                with self.assertRaises(reg.RegError):
                    reg._download("https://example.test/x.pdf", target)
            self.assertFalse(target.exists())
            self.assertEqual(list(Path(tmp).iterdir()), [])


class TestCachePrune(unittest.TestCase):
    def test_prune_removes_only_old_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "http"
            root.mkdir(parents=True)
            now = time.time()
            old = root / "old.json"
            fresh = root / "fresh.json"
            leftover = root / "half.tmp"
            old.write_text(json.dumps({"fetched_at": now - 10 * 86400, "body": {}}), encoding="utf-8")
            fresh.write_text(json.dumps({"fetched_at": now, "body": {}}), encoding="utf-8")
            leftover.write_text("partial", encoding="utf-8")
            os.utime(leftover, (now - 10 * 86400, now - 10 * 86400))
            with mock.patch.object(reg, "CACHE_DIR", Path(tmp)):
                out = reg.cache_prune(days=5)
            self.assertEqual(out["removed"], 2)
            self.assertFalse(old.exists())
            self.assertFalse(leftover.exists())
            self.assertTrue(fresh.exists())

    def test_dry_run_keeps_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "http"
            root.mkdir(parents=True)
            old = root / "old.json"
            old.write_text(json.dumps({"fetched_at": 0, "body": {}}), encoding="utf-8")
            with mock.patch.object(reg, "CACHE_DIR", Path(tmp)):
                out = reg.cache_prune(days=1, dry_run=True)
            self.assertEqual(out["removed"], 1)
            self.assertTrue(old.exists())


class TestPubmedAbstracts(unittest.TestCase):
    XML = """<?xml version="1.0"?>
<PubmedArticleSet>
  <PubmedArticle>
    <MedlineCitation>
      <PMID>123</PMID>
      <Article>
        <Abstract>
          <AbstractText Label="BACKGROUND">Short sleep is common.</AbstractText>
          <AbstractText>Worse outcomes followed.</AbstractText>
        </Abstract>
      </Article>
    </MedlineCitation>
  </PubmedArticle>
</PubmedArticleSet>"""

    def test_parse_labeled_abstract(self) -> None:
        abstracts = reg._parse_pubmed_abstracts(self.XML)
        self.assertEqual(abstracts["123"], "BACKGROUND: Short sleep is common.\nWorse outcomes followed.")

    def test_parse_invalid_xml_is_empty(self) -> None:
        self.assertEqual(reg._parse_pubmed_abstracts("<not-xml"), {})

    def test_pubmed_search_attaches_abstracts(self) -> None:
        search_body = {"esearchresult": {"idlist": ["123"], "count": "1"}}
        summary_body = {"result": {"uids": ["123"], "123": {"title": "T", "pubdate": "2020", "source": "J"}}}
        with mock.patch.object(reg, "_get_json", side_effect=[(search_body, {}), (summary_body, {})]), \
             mock.patch.object(reg, "_pubmed_abstracts", return_value={"123": "A"}) as abstracts:
            out = reg.pubmed_search("x", abstracts=True)
        abstracts.assert_called_once()
        self.assertEqual(out["results"][0]["abstract"], "A")

    def test_pubmed_search_without_flag_has_no_abstract_key(self) -> None:
        search_body = {"esearchresult": {"idlist": ["123"], "count": "1"}}
        summary_body = {"result": {"uids": ["123"], "123": {"title": "T"}}}
        with mock.patch.object(reg, "_get_json", side_effect=[(search_body, {}), (summary_body, {})]):
            out = reg.pubmed_search("x")
        self.assertNotIn("abstract", out["results"][0])


class TestTrialsPaging(unittest.TestCase):
    def test_page_token_is_forwarded_and_next_token_reported(self) -> None:
        body = {"studies": [], "nextPageToken": "next-token"}
        with mock.patch.object(reg, "_get_json", return_value=(body, {})) as called:
            out = reg.trials_search(condition="insomnia", page_token="token-1")
        params = called.call_args.args[1]
        self.assertEqual(params["pageToken"], "token-1")
        self.assertEqual(out["_meta"]["next_page_token"], "next-token")


class TestKbInternals(unittest.TestCase):
    def test_outdated_schema_fails_loudly(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE documents (id TEXT)")
        conn.execute("CREATE TABLE meta (key TEXT, value TEXT)")
        conn.execute("CREATE TABLE sources (name TEXT)")
        try:
            with self.assertRaises(reg.RegError):
                reg._kb_verify_schema(conn)
        finally:
            conn.close()

    def test_multiple_classification_records_get_unique_ids(self) -> None:
        data = {
            "_meta": {"retrieved_at": "2026-01-01T00:00:00Z", "openfda_last_updated": "2026-01-01"},
            "results": [{"device_name": "A"}, {"device_name": "B"}],
        }
        with mock.patch.object(reg, "fda_classification", return_value=data):
            docs = reg._kb_fetch_classification("QVO")
        self.assertEqual([doc["id"] for doc in docs], ["classification-QVO-1", "classification-QVO-2"])


class TestReferenceFreshness(unittest.TestCase):
    def test_statuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "fresh.md").write_text("---\nlast_reviewed: 2026-10-01\n---\n# fresh\n", encoding="utf-8")
            (directory / "stale.md").write_text("---\nlast_reviewed: 2025-01-01\n---\n# stale\n", encoding="utf-8")
            (directory / "missing.md").write_text("# no frontmatter\n", encoding="utf-8")

            results = {
                row["file"]: row["status"]
                for row in check_freshness.evaluate(
                    sorted(directory.glob("*.md")),
                    today=date(2026, 10, 23),
                    cadence=120,
                )
            }
            self.assertEqual(results["fresh.md"], "ok")
            self.assertEqual(results["stale.md"], "stale")
            self.assertEqual(results["missing.md"], "missing")


class TestFetchBadge(unittest.TestCase):
    def tearDown(self) -> None:
        reg.OUTPUT_LANG = "en"

    def test_badge_modes(self) -> None:
        cache_meta = {
            "source": "openFDA",
            "fetch": "cache",
            "cached": True,
            "cache_fetched_at": "2026-10-23T07:00:00Z",
            "retrieved_at": "2026-10-23T09:00:00Z",
        }
        badge = reg._fetch_badge(cache_meta)
        self.assertIn("**cache**", badge)
        self.assertIn("cached 2026-10-23T07:00:00Z", badge)
        self.assertIn("retrieved 2026-10-23T09:00:00Z", badge)

        self.assertIn("**live**", reg._fetch_badge({"source": "eCFR", "fetch": "live"}))
        self.assertIn("**local**", reg._fetch_badge({"source": "local knowledge base", "db": "/tmp/kb"}))

    def test_korean_badge_and_headers(self) -> None:
        reg.OUTPUT_LANG = "ko"
        badge = reg._fetch_badge(
            {
                "source": "eCFR",
                "fetch": "cache",
                "cache_fetched_at": "2026-10-23T07:00:00Z",
                "retrieved_at": "2026-10-23T09:00:00Z",
            }
        )
        self.assertIn("**캐시**", badge)
        self.assertIn("캐시 시각", badge)
        self.assertIn("조회", badge)

        table = reg._md_table(["ID", "Status", "Title"], [["x", "Final", "y"]])
        self.assertIn("| ID | 상태 | 제목 |", table)

    def test_meta_marks_cache_and_live(self) -> None:
        cached = reg._meta("x", "https://example.test", {}, {"cached": True, "cache_fetched_at": "2026-01-01T00:00:00Z"})
        self.assertEqual(cached["fetch"], "cache")
        live = reg._meta("x", "https://example.test", {}, {"cached": False})
        self.assertEqual(live["fetch"], "live")

    def test_markdown_output_starts_with_badge(self) -> None:
        output = io.StringIO()
        data = {
            "_meta": {"source": "openFDA", "fetch": "live", "retrieved_at": "2026-10-23T09:00:00Z"},
            "_md": "| A |\n|---|\n| 1 |",
        }
        with contextlib.redirect_stdout(output):
            reg._print_output(data, fmt="md")
        first_line = output.getvalue().splitlines()[0]
        self.assertIn("openFDA", first_line)
        self.assertIn("**live**", first_line)


class TestRetrievalEval(unittest.TestCase):
    """The retrieval suite is a quality gate, not a code unit — run it here so
    Windows CI (which skips the shell smoke test) still sees it."""

    def test_retrieval_suite_passes(self) -> None:
        import eval_retrieval

        reg.kb_init(force=False)
        cases = eval_retrieval.load_suite(ROOT / "tests" / "evals" / "retrieval.json")
        results = eval_retrieval.evaluate(cases)
        failures = [result for result in results if not result["pass"]]
        self.assertEqual(failures, [], f"retrieval misses: {failures}")


if __name__ == "__main__":
    unittest.main()
