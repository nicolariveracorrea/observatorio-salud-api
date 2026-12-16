"""Pruebas de recuperación de papers open access, sin red real."""

from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import papers as papers_module
from app import main as main_module
from app.config import Settings
from app.db import db, init_db, now_iso, seed_admin
from app.evidence import read_document_text, EvidenceUnreadableError
from app.main import create_app
from app.papers import (
    PaperRecovery,
    PaperValidationError,
    RateLimiter,
    _extract_identifiers_from_text,
    lookup_crossref_metadata,
    lookup_openalex_metadata,
    normalize_doi,
    parse_epmc_record,
    request_with_retries,
    search_europepmc,
    validate_pdf_artifact,
    validate_xml_artifact,
)

ADMIN_EMAIL = "admin@test.local"
ADMIN_PASSWORD = "admin12345"
BODY_TEXT = (
    "Ambient fine particulate matter exposure was associated with increased mortality "
    "across Peruvian departments in this ecological analysis. We used official air "
    "quality and mortality records from 2017 to 2022 and adjusted for temperature, "
    "poverty, and access to piped water. The results are observational and require "
    "human review before any policy interpretation. "
) * 4


def make_settings(tmp_path: Path, **overrides) -> Settings:
    values = {
        "env": "test",
        "data_dir": tmp_path / "data",
        "admin_email": ADMIN_EMAIL,
        "admin_password": ADMIN_PASSWORD,
        "admin_name": "Admin de prueba",
        "bot_enabled": False,
        "bot_autorun": False,
        "model_autotrain": False,
        "model_evidence": False,
        "evidence_autorun": False,
        "papers_request_interval_ms": 0,
        "papers_max_results_per_query": 1,
        "papers_max_downloads": 2,
    }
    values.update(overrides)
    return Settings(**values)


def login(client: TestClient, email: str, password: str = ADMIN_PASSWORD):
    response = client.post("/api/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def sample_xml(
    *,
    pmcid: str = "PMC1111111",
    pmid: str = "11111111",
    doi: str = "10.1234/test.001",
    title: str = "Air pollution and mortality in Lima, Peru",
    body: str = BODY_TEXT,
    include_body: bool = True,
) -> bytes:
    body_xml = (
        f"<body><sec><title>Methods and results</title><p>{body}</p></sec></body>"
        if include_body
        else ""
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<article xmlns:xlink="http://www.w3.org/1999/xlink">'
        "<front><journal-meta><journal-title-group><journal-title>Revista de Prueba</journal-title>"
        "</journal-title-group></journal-meta><article-meta>"
        f"<title-group><article-title>{title}</article-title></title-group>"
        f'<article-id pub-id-type="pmcid">{pmcid}</article-id>'
        f'<article-id pub-id-type="pmid">{pmid}</article-id>'
        f'<article-id pub-id-type="doi">{doi}</article-id>'
        "<pub-date><year>2024</year></pub-date>"
        "<permissions><license license-type=\"CC BY\"><license-p>Creative Commons Attribution 4.0</license-p></license></permissions>"
        "<abstract><p>Abstract of the study.</p></abstract>"
        f"</article-meta></front>{body_xml}</article>"
    ).encode("utf-8")


def sample_pdf(title: str = "Air pollution and mortality in Lima, Peru", text: str = BODY_TEXT) -> bytes:
    safe = (title + " " + text).replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    lines = [safe[i : i + 90] for i in range(0, len(safe), 90)]
    stream_parts = ["BT", "/F1 10 Tf", "50 760 Td", "12 TL"]
    for index, line in enumerate(lines):
        if index:
            stream_parts.append("T*")
        stream_parts.append(f"({line}) Tj")
    stream_parts.append("ET")
    stream = "\n".join(stream_parts).encode("latin-1", errors="replace")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    ]
    output = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(output))
        output.extend(f"{number} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref_pos = len(output)
    output.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    output.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode())
    output.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode()
    )
    return bytes(output)


def epmc_result(
    *,
    pmcid: str = "PMC1111111",
    pmid: str = "11111111",
    doi: str = "10.1234/test.001",
    title: str = "Air pollution and mortality in Lima, Peru",
    is_oa: str = "Y",
    in_pmc: str = "Y",
    license: str = "cc by",
) -> dict:
    return {
        "source": "MED",
        "id": pmid,
        "pmid": pmid,
        "pmcid": pmcid,
        "doi": doi,
        "title": title,
        "authorString": "Perez A, Gomez B.",
        "pubYear": "2024",
        "journalTitle": "Revista de Prueba",
        "license": license,
        "isOpenAccess": is_oa,
        "inPMC": in_pmc,
        "hasPDF": "Y",
        "abstractText": "Abstract of the study.",
        "fullTextUrlList": {
            "fullTextUrl": [
                {
                    "availability": "Open access",
                    "availabilityCode": "OA",
                    "documentStyle": "pdf",
                    "site": "Europe_PMC",
                    "url": f"https://europepmc.org/articles/{pmcid}?pdf=render",
                }
            ]
        },
    }


def epmc_payload(results: list[dict]) -> dict:
    return {"hitCount": len(results), "resultList": {"result": results}}


def admin_headers(client: TestClient) -> dict[str, str]:
    return login(client, ADMIN_EMAIL, ADMIN_PASSWORD)


def wait_paper_job(client: TestClient, headers: dict[str, str], timeout: float = 8.0) -> dict:
    deadline = time.time() + timeout
    latest = None
    while time.time() < deadline:
        response = client.get("/api/papers/status", headers=headers)
        assert response.status_code == 200, response.text
        body = response.json()
        latest = body.get("latest")
        if not body.get("running") and latest and latest.get("status") in {"ok", "error"}:
            return body
        time.sleep(0.05)
    raise AssertionError(f"La recuperación no terminó a tiempo: {latest}")


# --------------------------------------------------------------- unitarias
def test_parse_epmc_record_metadata_and_oa_links():
    candidate = parse_epmc_record(
        {
            "source": "MED",
            "id": "99",
            "pmid": "99",
            "pmcid": "PMC1234567",
            "doi": "https://doi.org/10.1234/ABC.1",
            "title": "PM&lt;sub&gt;2.5&lt;/sub&gt; y mortalidad en Lima, Perú",
            "authorString": "Perez A.",
            "pubYear": "2025",
            "journalTitle": "Revista Peruana",
            "license": "cc by",
            "isOpenAccess": "Y",
            "inPMC": "Y",
            "fullTextUrlList": {
                "fullTextUrl": [
                    {
                        "availabilityCode": "OA",
                        "documentStyle": "pdf",
                        "site": "Europe_PMC",
                        "url": "https://europepmc.org/articles/PMC1234567?pdf=render",
                    },
                    {
                        "availabilityCode": "S",
                        "documentStyle": "doi",
                        "site": "DOI",
                        "url": "https://doi.org/10.1234/abc.1",
                    },
                ]
            },
        }
    )
    assert candidate is not None
    assert candidate["title"] == "PM 2.5 y mortalidad en Lima, Perú"
    assert candidate["doi"] == "10.1234/abc.1"
    assert candidate["pmcid"] == "PMC1234567"
    assert candidate["year"] == 2025
    assert candidate["is_oa"] is True
    assert candidate["fulltext_xml_url"].endswith("/PMC1234567/fullTextXML")
    assert candidate["pdf_url"] == "https://europepmc.org/articles/PMC1234567?pdf=render"
    assert candidate["url"] == "https://doi.org/10.1234/abc.1"


def test_request_with_retries_respects_retry_after_and_backoff():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "2"}, request=request)
        if calls["n"] == 2:
            return httpx.Response(503, request=request)
        return httpx.Response(200, json={"ok": True}, request=request)

    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(round(float(delay), 2))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            response, attempts = await request_with_retries(
                client,
                "https://example.test/search",
                max_attempts=3,
                sleep_func=fake_sleep,
            )
            assert response is not None and response.status_code == 200
            assert [item["status"] for item in attempts] == [429, 503, 200]
            assert sleeps == [2.0, 3.0]

    asyncio.run(run())


def test_search_europepmc_parses_and_reports_errors():
    def handler(request: httpx.Request) -> httpx.Response:
        if "error" in str(request.url):
            return httpx.Response(200, text="no-json", request=request)
        return httpx.Response(200, json=epmc_payload([epmc_result()]), request=request)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await search_europepmc(
                client, "Peru PM2.5", page_size=1, limiter=RateLimiter(0)
            )
            assert result["hit_count"] == 1
            assert result["returned"] == 1
            assert result["results"][0]["pmcid"] == "PMC1111111"
            with pytest.raises(papers_module.PapersSourceError):
                await search_europepmc(
                    client, "error", limiter=RateLimiter(0), sleep_func=lambda _: asyncio.sleep(0)
                )

    asyncio.run(run())


def test_validate_xml_and_pdf_artifacts():
    candidate = {
        "title": "Air pollution and mortality in Lima, Peru",
        "doi": "10.1234/test.001",
        "pmcid": "PMC1111111",
        "pmid": "11111111",
    }
    details = validate_xml_artifact(sample_xml(), candidate, max_bytes=2_000_000)
    assert details["format"] == "xml"
    assert details["doi"] == "10.1234/test.001"
    assert details["body_chars"] > 200
    assert "Creative Commons" in details["license"]

    with pytest.raises(PaperValidationError) as abstract_error:
        validate_xml_artifact(
            sample_xml(include_body=False), candidate, max_bytes=2_000_000
        )
    assert abstract_error.value.code == "abstract_only"

    with pytest.raises(PaperValidationError) as doi_error:
        validate_xml_artifact(
            sample_xml(doi="10.1234/otro.999"), candidate, max_bytes=2_000_000
        )
    assert doi_error.value.code == "doi_mismatch"

    with pytest.raises(PaperValidationError) as title_error:
        validate_xml_artifact(
            sample_xml(title="Un título completamente distinto sobre otra cosa"),
            candidate,
            max_bytes=2_000_000,
        )
    assert title_error.value.code == "title_mismatch"

    with pytest.raises(PaperValidationError) as large_error:
        validate_xml_artifact(sample_xml(), candidate, max_bytes=100)
    assert large_error.value.code == "too_large"

    pdf_details = validate_pdf_artifact(sample_pdf(), candidate, max_bytes=2_000_000)
    assert pdf_details["format"] == "pdf"
    assert pdf_details["text_chars"] > 400
    assert pdf_details["pages"] == 1

    with pytest.raises(PaperValidationError) as pdf_format_error:
        validate_pdf_artifact(b"no es pdf", candidate, max_bytes=2_000_000)
    assert pdf_format_error.value.code == "invalid_format"


def sample_bioc_xml(
    *,
    pmcid: str = "PMC1111111",
    pmid: str = "11111111",
    doi: str = "10.1234/test.001",
    title: str = "Air pollution and mortality in Lima, Peru",
    body: str = BODY_TEXT,
) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<collection><source>BioC-API</source><document><id>unknown</id>'
        '<infon key="license">CC BY</infon>'
        f'<passage><infon key="article-id_doi">{doi}</infon>'
        f'<infon key="article-id_pmc">{pmcid}</infon>'
        f'<infon key="article-id_pmid">{pmid}</infon>'
        '<infon key="section_type">TITLE</infon><infon key="type">front</infon>'
        f'<text>{title}</text></passage>'
        '<passage><infon key="section_type">ABSTRACT</infon><infon key="type">abstract</infon>'
        "<text>Abstract of the study.</text></passage>"
        '<passage><infon key="section_type">INTRO</infon><infon key="type">paragraph</infon>'
        f"<text>{body}</text></passage>"
        "</document></collection>"
    ).encode("utf-8")


def test_validate_bioc_xml_and_reader(tmp_path: Path):
    candidate = {
        "title": "Air pollution and mortality in Lima, Peru",
        "doi": "10.1234/test.001",
        "pmcid": "PMC1111111",
        "pmid": "11111111",
    }
    details = validate_xml_artifact(
        sample_bioc_xml(), candidate, max_bytes=2_000_000
    )
    assert details["format"] == "xml"
    assert details.get("bioc") is True
    assert details["doi"] == "10.1234/test.001"
    assert details["pmcid"] == "PMC1111111"
    assert details["license"] == "CC BY"
    assert details["body_chars"] > 200
    path = tmp_path / "bioc.xml"
    path.write_bytes(sample_bioc_xml())
    extracted = read_document_text(path, "bioc.xml")
    assert "Air pollution and mortality in Lima, Peru" in extracted.text
    assert "Ambient fine particulate matter" in extracted.text

    abstract_only = sample_bioc_xml().replace(BODY_TEXT.encode("utf-8"), b"")
    with pytest.raises(PaperValidationError) as error:
        validate_xml_artifact(abstract_only, candidate, max_bytes=2_000_000)
    assert error.value.code == "abstract_only"


def test_evidence_reader_supports_xml(tmp_path: Path):
    path = tmp_path / "paper.xml"
    path.write_bytes(sample_xml())
    extracted = read_document_text(path, "paper.xml")
    assert "Air pollution and mortality in Lima, Peru" in extracted.text
    assert "Ambient fine particulate matter" in extracted.text
    assert extracted.pages == 0
    bad = tmp_path / "bad.xml"
    bad.write_text("<html><body>no jats</body></html>", encoding="utf-8")
    with pytest.raises(EvidenceUnreadableError):
        read_document_text(bad, "bad.xml")


def test_extract_identifiers_and_metadata_helpers():
    text = (
        "Ver https://doi.org/10.1234/Test.ABC y PMID: 12345678 y "
        "https://pmc.ncbi.nlm.nih.gov/articles/PMC7654321/ "
        "https://pubmed.ncbi.nlm.nih.gov/87654321/ https://example.org/nota"
    )
    ids = _extract_identifiers_from_text(text)
    assert ("doi", "10.1234/test.abc") in ids
    assert ("pmid", "12345678") in ids
    assert ("pmcid", "PMC7654321") in ids
    assert ("pmid", "87654321") in ids
    assert ("url", "https://example.org/nota") in ids
    assert normalize_doi("doi:10.1234/test.ABC") == "10.1234/test.abc"

    def handler(request: httpx.Request) -> httpx.Response:
        if "crossref" in request.url.host:
            return httpx.Response(
                200,
                json={
                    "message": {
                        "DOI": "10.1234/test.abc",
                        "title": ["Crossref title"],
                        "author": [{"given": "Ana", "family": "Perez"}],
                        "issued": {"date-parts": [[2024, 1, 1]]},
                        "license": [{"URL": "https://creativecommons.org/licenses/by/4.0/"}],
                        "container-title": ["Revista"],
                        "URL": "https://doi.org/10.1234/test.abc",
                    }
                },
                request=request,
            )
        return httpx.Response(
            200,
            json={
                "title": "OpenAlex title",
                "authorships": [{"author": {"display_name": "Luis Gomez"}}],
                "publication_year": 2023,
                "primary_location": {
                    "source": {"display_name": "Revista OA"},
                    "license": "cc-by",
                },
                "doi": "https://doi.org/10.1234/test.abc",
            },
            request=request,
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            crossref = await lookup_crossref_metadata(client, "10.1234/test.abc")
            openalex = await lookup_openalex_metadata(client, "10.1234/test.abc")
            assert crossref is not None
            assert crossref["source"] == "Crossref"
            assert crossref["title"] == "Crossref title"
            assert crossref["year"] == 2024
            assert crossref["is_oa"] is False
            assert crossref["metadata_only"] is True
            assert openalex is not None
            assert openalex["source"] == "OpenAlex"
            assert openalex["authors"] == "Luis Gomez"

    asyncio.run(run())


# ------------------------------------------------------------- API / flujo
def test_papers_endpoints_require_auth_and_roles(tmp_path: Path, monkeypatch):
    settings = make_settings(tmp_path)
    app = create_app(settings)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, request=request)

    monkeypatch.setattr(
        papers_module,
        "_make_client",
        lambda _settings: httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0),
    )
    with TestClient(app) as client:
        assert client.post("/api/papers/recover").status_code == 401
        assert client.get("/api/papers/status").status_code == 401
        headers = admin_headers(client)
        created = client.post(
            "/api/users",
            headers=headers,
            json={
                "email": "lector@test.local",
                "name": "Lector",
                "password": "clave12345",
                "role": "lector",
            },
        )
        assert created.status_code == 201, created.text
        lector = login(client, "lector@test.local", "clave12345")
        assert client.get("/api/papers/status", headers=lector).status_code == 200
        assert client.get("/api/papers/statistics", headers=lector).status_code == 200
        assert client.get("/api/papers/report", headers=lector).status_code == 200
        forbidden = client.post("/api/papers/recover", headers=lector)
        assert forbidden.status_code == 403


def test_papers_recover_conflict_unavailable_and_health(tmp_path: Path, monkeypatch):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        headers = admin_headers(client)
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["papers_enabled"] is True
        assert health.json()["papers_available"] is True
        assert health.json()["papers_running"] is False
        # Un job marcado running en la base impide solaparse (409).
        with db(settings) as conn:
            conn.execute(
                """INSERT INTO paper_runs (id, trigger, status, started_at)
                   VALUES ('prun_existing', 'manual', 'running', ?)""",
                (now_iso(),),
            )
        conflict = client.post("/api/papers/recover", headers=headers)
        assert conflict.status_code == 409
        audit = client.get("/api/audit", headers=headers).json()["items"]
        assert any(
            item["action"] == "papers.recover" and "rechazado" in item["detail"]
            for item in audit
        )
        # Limpia el job simulado para probar 503 por configuración desactivada.
        with db(settings) as conn:
            conn.execute("DELETE FROM paper_runs WHERE id = 'prun_existing'")
    disabled_settings = make_settings(tmp_path / "disabled", papers_enabled=False)
    disabled_app = create_app(disabled_settings)
    with TestClient(disabled_app) as client:
        headers = admin_headers(client)
        response = client.post("/api/papers/recover", headers=headers)
        assert response.status_code == 503
        status = client.get("/api/papers/status", headers=headers)
        assert status.status_code == 200
        assert status.json()["enabled"] is False
        assert status.json()["available"] is True
    # También responde 503 si falta httpx aunque la opción esté activa.
    missing_dep_settings = make_settings(tmp_path / "sin_httpx", papers_enabled=True)
    monkeypatch.setattr(main_module, "papers_available", lambda: False)
    missing_dep_app = create_app(missing_dep_settings)
    with TestClient(missing_dep_app) as client:
        headers = admin_headers(client)
        assert client.post("/api/papers/recover", headers=headers).status_code == 503


def test_papers_recovery_persists_documents_dedupes_and_queues_evidence(tmp_path: Path, monkeypatch):
    settings = make_settings(
        tmp_path,
        papers_max_results_per_query=1,
        papers_max_downloads=2,
    )
    app = create_app(settings)
    paper = epmc_result()
    abstract_only = epmc_result(
        pmcid="",
        pmid="22222222",
        doi="10.1234/abstract.2",
        title="Dengue risk factors in Peru without open full text",
        is_oa="N",
        in_pmc="N",
    )
    abstract_only["pmcid"] = ""
    abstract_only["fullTextUrlList"] = {"fullTextUrl": []}
    xml_bytes = sample_xml()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "europepmc/webservices/rest/search" in url:
            query = request.url.params.get("query", "")
            if 'DOI:"' in query or 'TITLE:"' in query:
                return httpx.Response(200, json=epmc_payload([paper]), request=request)
            if "air pollution" in query:
                return httpx.Response(200, json=epmc_payload([paper, abstract_only]), request=request)
            # Las demás consultas devuelven el mismo paper para probar dedupe.
            return httpx.Response(200, json=epmc_payload([paper]), request=request)
        if "fullTextXML" in url:
            return httpx.Response(
                200,
                headers={"Content-Type": "application/xml"},
                content=xml_bytes,
                request=request,
            )
        if "europepmc.org/articles/" in url:
            return httpx.Response(
                200,
                headers={"Content-Type": "application/pdf"},
                content=sample_pdf(),
                request=request,
            )
        return httpx.Response(404, request=request)

    monkeypatch.setattr(
        papers_module,
        "_make_client",
        lambda _settings: httpx.AsyncClient(
            transport=httpx.MockTransport(handler), timeout=5.0
        ),
    )
    with TestClient(app) as client:
        headers = admin_headers(client)
        started = client.post("/api/papers/recover", headers=headers)
        assert started.status_code == 202, started.text
        body = started.json()
        assert body["run_id"].startswith("prun_")
        assert body["status"] == "running"
        status = wait_paper_job(client, headers)
        latest = status["latest"]
        assert latest["status"] == "ok", latest
        assert latest["found"] == 2
        assert latest["downloaded"] == 1
        assert latest["complete"] == 1
        assert latest["abstract_only"] == 1
        assert latest["duplicates"] >= 1
        assert latest["documents_created"] == 1
        assert latest["errors_count"] == 0
        assert len(latest["queries"]) == 5
        assert latest["sources"]["europe_pmc"]["searches"] == 5
        assert latest["sources"]["pmc_oa"]["fulltext_xml"] == 1
        assert all(item["name"] and item["query"] for item in latest["queries"])

        documents = client.get("/api/documents", headers=headers).json()
        assert documents["count"] == 1
        doc = documents["items"][0]
        assert doc["title"] == "Air pollution and mortality in Lima, Peru"
        assert doc["source"] == "Europe PMC"
        assert doc["source_url"].endswith("/PMC1111111/fullTextXML")
        assert doc["license"] == "Creative Commons Attribution 4.0"
        assert doc["doi"] == "10.1234/test.001"
        assert doc["pmid"] == "11111111"
        assert doc["pmcid"] == "PMC1111111"
        assert doc["content_type"] in {"application/xml", "text/xml"}
        assert doc["size"] == len(xml_bytes)
        assert doc["evidence_status"] == "pendiente"
        assert "Recuperado automáticamente" in doc["notes"]
        # El archivo real existe, su texto es legible y el documento quedó en cola.
        stored = Path(settings.storage_dir) / doc["filename"]
        assert not stored.exists()  # storage_name es aleatorio; se comprueba vía DB
        with db(settings) as conn:
            row = conn.execute(
                "SELECT storage_name FROM documents WHERE id = ?", (doc["id"],)
            ).fetchone()
            state = conn.execute(
                "SELECT * FROM evidence_document_state WHERE document_id = ?",
                (doc["id"],),
            ).fetchone()
            attempts = conn.execute(
                "SELECT action, status FROM paper_attempts ORDER BY id"
            ).fetchall()
            saved_paper = conn.execute(
                "SELECT * FROM papers WHERE document_id = ?", (doc["id"],)
            ).fetchone()
        from app.storage import path_for

        stored_path = path_for(settings, row["storage_name"])
        assert stored_path.exists() and stored_path.stat().st_size == len(xml_bytes)
        extracted = read_document_text(stored_path, doc["filename"])
        assert "Air pollution and mortality in Lima, Peru" in extracted.text
        assert state is not None
        assert state["needs_extraction"] == 1
        assert state["status"] == "pendiente"
        assert any(item["action"] == "download" and item["status"] == "ok" for item in attempts)
        assert any(item["action"] == "save" and item["status"] == "ok" for item in attempts)
        assert saved_paper is not None
        assert saved_paper["status"] == "downloaded"
        assert saved_paper["sha256"] == doc["sha256"]

        stats = client.get("/api/papers/statistics", headers=headers).json()
        assert stats["total"] == 2
        assert stats["complete"] == 1
        assert stats["by_source"]["Europe PMC"] == 2
        assert stats["by_status"]["downloaded"] == 1
        assert stats["by_status"]["abstract_only"] == 1
        assert stats["documents"] == 1
        assert stats["bytes"] == len(xml_bytes)
        evidence_status = client.get("/api/evidence/status", headers=headers).json()
        assert evidence_status["documents"]["queued_for_extraction"] == 1

        report = client.get("/api/papers/report", headers=headers)
        assert report.status_code == 200
        report_body = report.json()
        assert report_body["latest_run"]["id"] == latest["id"]
        assert len(report_body["papers"]) == 2
        csv_response = client.get(
            "/api/papers/report", headers=headers, params={"format": "csv"}
        )
        assert csv_response.status_code == 200
        assert "text/csv" in csv_response.headers["content-type"]
        assert "sha256" in csv_response.text and "PMC1111111" in csv_response.text
        assert client.get(
            "/api/papers/report", headers=headers, params={"format": "xml"}
        ).status_code == 422

        audit = client.get("/api/audit", headers=headers).json()["items"]
        assert any(item["action"] == "papers.recover" for item in audit)

        # Segunda ejecución: deduplica por DOI/PMCID/PMID/SHA y no duplica documentos.
        again = client.post("/api/papers/recover", headers=headers)
        assert again.status_code == 202
        second = wait_paper_job(client, headers)
        second_latest = second["latest"]
        assert second_latest["status"] == "ok"
        assert second_latest["documents_created"] == 0
        assert second_latest["complete"] == 0
        assert second_latest["duplicates"] >= 2
        assert client.get("/api/documents", headers=headers).json()["count"] == 1


def test_papers_existing_reference_uses_crossref_metadata(tmp_path: Path, monkeypatch):
    settings = make_settings(tmp_path, papers_max_results_per_query=1)
    app = create_app(settings)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "europepmc/webservices/rest/search" in url:
            return httpx.Response(200, json=epmc_payload([]), request=request)
        if "api.crossref.org/works/" in url:
            return httpx.Response(
                200,
                json={
                    "message": {
                        "DOI": "10.5555/ref.1",
                        "title": ["Referencia existente con metadatos"],
                        "author": [{"given": "Ana", "family": "Perez"}],
                        "issued": {"date-parts": [[2022]]},
                        "license": [{"URL": "https://creativecommons.org/licenses/by/4.0/"}],
                        "container-title": ["Revista"],
                        "URL": "https://doi.org/10.5555/ref.1",
                    }
                },
                request=request,
            )
        return httpx.Response(404, request=request)

    monkeypatch.setattr(
        papers_module,
        "_make_client",
        lambda _settings: httpx.AsyncClient(
            transport=httpx.MockTransport(handler), timeout=5.0
        ),
    )
    with TestClient(app) as client:
        headers = admin_headers(client)
        stamp = now_iso()
        with db(settings) as conn:
            conn.execute(
                """INSERT INTO bot_findings
                   (id, run_id, source, source_id, title, summary, url, doi,
                    published, topic, territory, evidence_type, relevance,
                    key_finding, caveat, status, fingerprint, raw_json,
                    created_at, updated_at)
                   VALUES ('finding_ref', 'run', 'pubmed', 'ref1',
                           'Referencia existente en hallazgo', 'Resumen', 'https://pubmed.ncbi.nlm.nih.gov/1/',
                           '10.5555/ref.1', '2022', 'aire', 'Perú', 'estudio', 80,
                           'Hallazgo', 'Cautela', 'nuevo', 'fp_ref', '{}', ?, ?)""",
                (stamp, stamp),
            )
        started = client.post("/api/papers/recover", headers=headers)
        assert started.status_code == 202
        status = wait_paper_job(client, headers)
        latest = status["latest"]
        assert latest["status"] == "ok", latest
        assert latest["found"] == 1
        assert latest["abstract_only"] == 1
        assert latest["complete"] == 0
        assert latest["documents_created"] == 0
        assert latest["sources"]["crossref"]["requests"] >= 1
        papers = client.get("/api/papers/report", headers=headers).json()["papers"]
        assert len(papers) == 1
        assert papers[0]["source"] == "Crossref"
        assert papers[0]["status"] == "abstract_only"
        assert papers[0]["doi"] == "10.5555/ref.1"
        assert "metadatos" in papers[0]["last_error"].lower()
        assert client.get("/api/documents", headers=headers).json()["count"] == 0


def test_papers_stale_recovery_and_xml_evidence_extraction_flow(tmp_path: Path):
    settings = make_settings(tmp_path)
    init_db(settings)
    seed_admin(settings)
    with db(settings) as conn:
        conn.execute(
            """INSERT INTO paper_runs (id, trigger, status, started_at)
               VALUES ('prun_stale', 'manual', 'running', ?)""",
            (now_iso(),),
        )
        conn.execute(
            """INSERT INTO papers (id, source, title, status, created_at, updated_at)
               VALUES ('pap_stale', 'Europe PMC', 'Stale paper', 'downloading', ?, ?)""",
            (now_iso(), now_iso()),
        )
    papers_module.mark_stale_paper_runs(settings)
    assert papers_module.recover_stale_papers(settings) == 1
    with db(settings) as conn:
        run = conn.execute("SELECT * FROM paper_runs WHERE id = 'prun_stale'").fetchone()
        paper = conn.execute("SELECT * FROM papers WHERE id = 'pap_stale'").fetchone()
    assert run["status"] == "error"
    assert "reinicio" in run["message"]
    assert paper["status"] == "discovered"
    assert "reinicio" in paper["last_error"]
