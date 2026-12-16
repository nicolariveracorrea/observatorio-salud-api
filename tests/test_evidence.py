"""Pruebas del pipeline de evidencia documental, sin red ni NVIDIA real."""

from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import evidence as evidence_module
from app.config import Settings
from app.db import db, init_db, now_iso, seed_admin
from app.evidence import (
    EvidenceManager,
    approval_counts,
    auto_approve_pending_records,
    claim_document,
    evaluate_auto_approval,
    finish_document_error,
    finish_document_success,
    normalize_record,
    parse_evidence_payload,
    pending_documents,
    queue_document,
)
from app.main import create_app
from app.storage import save_bytes
from app.training import (
    EVIDENCE_MIN_RECORDS,
    EVIDENCE_MIN_TERRITORIES,
    build_evidence_feature,
    evidence_progress,
    evidence_summary,
)

ADMIN_EMAIL = "admin@test.local"
ADMIN_PASSWORD = "admin12345"
FAKE_KEY = "sk-test-SECRETO-NO-USAR"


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
        "nvidia_api_key": FAKE_KEY,
        "nvidia_model": "test/modelo",
        "nvidia_fallback_model": "test/respaldo",
    }
    values.update(overrides)
    return Settings(**values)


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture()
def client(settings: Settings):
    app = create_app(settings)
    with TestClient(app) as test_client:
        yield test_client


def login(client: TestClient, email: str, password: str) -> dict[str, str]:
    response = client.post("/api/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def admin_headers(client: TestClient) -> dict[str, str]:
    return login(client, ADMIN_EMAIL, ADMIN_PASSWORD)


def create_user(client: TestClient, headers: dict[str, str], email: str, role: str) -> None:
    response = client.post(
        "/api/users",
        headers=headers,
        json={
            "email": email,
            "name": email.split("@")[0],
            "password": "clave12345",
            "role": role,
        },
    )
    assert response.status_code == 201, response.text


def upload_document(
    client: TestClient,
    headers: dict[str, str],
    *,
    filename: str = "evidencia.txt",
    content: bytes = b"",
    content_type: str = "text/plain",
    title: str = "Estudio de prueba",
    territory: str = "Loreto",
    year: str = "2024",
):
    return client.post(
        "/api/documents",
        headers=headers,
        data={
            "title": title,
            "authors": "Equipo de prueba",
            "year": year,
            "territory": territory,
            "topic": "Calidad del aire",
            "notes": "Documento de prueba",
        },
        files={"file": (filename, content, content_type)},
    )


def fake_payload(records: list[dict]) -> str:
    return json.dumps({"records": records}, ensure_ascii=False)


def sample_records() -> list[dict]:
    return [
        {
            "territory": "Loreto",
            "year": 2021,
            "study_type": "ecológico",
            "exposure": "PM2.5",
            "outcome": "mortalidad cardiovascular",
            "effect_direction": "aumenta",
            "effect_size": 1.25,
            "effect_unit": "RR",
            "ci_low": 1.05,
            "ci_high": 1.45,
            "population": "adultos",
            "key_finding": "Más PM2.5 se asoció con mayor mortalidad cardiovascular.",
            "quote": "Se observó un RR de 1,25 (IC95 1,05-1,45).",
            "confidence": 82,
        },
        {
            "territory": "Lima",
            "year": 2022,
            "study_type": "cohorte",
            "exposure": "temperatura",
            "outcome": "mortalidad general",
            "effect_direction": "disminuye",
            "effect_size": None,
            "effect_unit": "",
            "ci_low": None,
            "ci_high": None,
            "population": "adultos mayores",
            "key_finding": "No se encontró un aumento claro de la mortalidad.",
            "quote": "La asociación no fue estadísticamente significativa.",
            "confidence": 55,
        },
    ]


@pytest.fixture()
def fake_nvidia(monkeypatch):
    """Reemplaza la llamada a NVIDIA y permite programar respuestas."""
    queue: list[str] = []

    async def fake(settings, prompt, model):
        del settings
        assert "<documento>" in prompt
        if not queue:
            raise AssertionError("No hay respuesta falsa programada")
        return queue.pop(0), model

    monkeypatch.setattr(evidence_module, "_nvidia_evidence", fake)
    return queue


def test_extract_txt_creates_pending_and_replaces_only_pending(
    client: TestClient, fake_nvidia
):
    headers = admin_headers(client)
    text = (
        "Estudio ecológico en Loreto, 2021. La exposición a PM2.5 se asoció con "
        "mayor mortalidad cardiovascular (RR 1,25; IC95 1,05-1,45). "
        "En Lima, 2022, no se observó un efecto claro. " * 4
    )
    uploaded = upload_document(client, headers, content=text.encode("utf-8"))
    assert uploaded.status_code == 201, uploaded.text
    document_id = uploaded.json()["id"]

    fake_nvidia.append(fake_payload(sample_records()))
    response = client.post(f"/api/documents/{document_id}/extract-evidence", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["created"] == 2
    assert body["status"] == "pendiente"
    assert body["model"] == "test/modelo"
    assert body["replaced_pending"] == 0

    listed = client.get("/api/evidence", headers=headers, params={"status": "pendiente"})
    assert listed.status_code == 200, listed.text
    payload = listed.json()
    assert payload["total"] == 2
    assert payload["counts"] == {"pendiente": 2, "aprobado": 0, "rechazado": 0}
    first = payload["items"][0]
    assert first["document_title"] == "Estudio de prueba"
    assert first["territory"] in {"Loreto", "Lima"}
    assert first["effect_direction"] in {"aumenta", "disminuye"}
    assert first["quote"]
    assert first["status"] == "pendiente"

    # Una nueva extracción reemplaza solo los pendientes anteriores.
    fake_nvidia.append(fake_payload([sample_records()[0]]))
    second = client.post(f"/api/documents/{document_id}/extract-evidence", headers=headers)
    assert second.status_code == 200, second.text
    assert second.json()["created"] == 1
    assert second.json()["replaced_pending"] == 2
    assert client.get("/api/evidence", headers=headers).json()["total"] == 1

    audit = client.get("/api/audit", headers=headers)
    assert "evidence.extract" in {item["action"] for item in audit.json()["items"]}


def test_extract_docx_with_text(client: TestClient, fake_nvidia):
    from docx import Document

    buffer = io.BytesIO()
    document = Document()
    document.add_paragraph(
        "Informe de vigilancia en Piura, 2023. La temperatura alta se asoció con "
        "un aumento de consultas por golpe de calor. La población fue adulta. " * 3
    )
    document.save(buffer)
    headers = admin_headers(client)
    uploaded = upload_document(
        client,
        headers,
        filename="informe.docx",
        content=buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        title="Informe DOCX",
        territory="Piura",
        year="2023",
    )
    assert uploaded.status_code == 201, uploaded.text
    document_id = uploaded.json()["id"]
    fake_nvidia.append(
        fake_payload(
            [
                {
                    "territory": "Piura",
                    "year": 2023,
                    "exposure": "temperatura",
                    "outcome": "golpe de calor",
                    "effect_direction": "aumenta",
                    "key_finding": "Las temperaturas altas se asociaron con más consultas.",
                    "quote": "Se observó un aumento de consultas por golpe de calor.",
                    "confidence": 70,
                }
            ]
        )
    )
    response = client.post(f"/api/documents/{document_id}/extract-evidence", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["created"] == 1


def make_pdf(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    pdf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += f"{index} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(pdf)
    pdf += f"xref\n0 {len(objects) + 1}\n".encode()
    pdf += b"0000000000 65535 f \n"
    for offset in offsets:
        pdf += f"{offset:010d} 00000 n \n".encode()
    pdf += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(pdf)


def test_extract_pdf_with_text_layer(client: TestClient, fake_nvidia):
    headers = admin_headers(client)
    pdf = make_pdf(
        "Estudio ecologico en Ucayali 2020. La deforestacion aumento la malaria. "
        "Poblacion rural. El texto tiene suficiente longitud para el analisis."
    )
    uploaded = upload_document(
        client,
        headers,
        filename="estudio.pdf",
        content=pdf,
        content_type="application/pdf",
        title="PDF con texto",
        territory="Ucayali",
        year="2020",
    )
    assert uploaded.status_code == 201, uploaded.text
    document_id = uploaded.json()["id"]
    fake_nvidia.append(
        fake_payload(
            [
                {
                    "territory": "Ucayali",
                    "year": 2020,
                    "exposure": "deforestación",
                    "outcome": "malaria",
                    "effect_direction": "aumenta",
                    "key_finding": "La deforestación se asoció con más malaria.",
                    "quote": "La deforestación aumentó la malaria.",
                    "confidence": 60,
                }
            ]
        )
    )
    response = client.post(f"/api/documents/{document_id}/extract-evidence", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["created"] == 1
    assert response.json()["pages"] == 1


def test_unreadable_and_unsupported_documents_return_clear_errors(
    client: TestClient, monkeypatch
):
    async def boom(*args, **kwargs):
        raise AssertionError("No se debe llamar a NVIDIA si el archivo no se puede leer")

    monkeypatch.setattr(evidence_module, "_nvidia_evidence", boom)
    headers = admin_headers(client)

    broken = upload_document(
        client,
        headers,
        filename="roto.pdf",
        content=b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n",
        content_type="application/pdf",
        title="PDF roto",
    )
    assert broken.status_code == 201
    response = client.post(
        f"/api/documents/{broken.json()['id']}/extract-evidence", headers=headers
    )
    assert response.status_code == 422
    assert "PDF" in response.json()["detail"]
    assert client.get("/api/evidence", headers=headers).json()["total"] == 0
    audit = client.get("/api/audit", headers=headers).json()["items"]
    assert any(
        item["action"] == "evidence.extract" and "error" in item["detail"]
        for item in audit
    )

    image = upload_document(
        client,
        headers,
        filename="foto.png",
        content=b"\x89PNG\r\n\x1a\n" + b"0" * 100,
        content_type="image/png",
        title="Imagen",
    )
    assert image.status_code == 201
    unsupported = client.post(
        f"/api/documents/{image.json()['id']}/extract-evidence", headers=headers
    )
    assert unsupported.status_code == 422
    assert "Formato no soportado" in unsupported.json()["detail"]


def test_extraction_without_api_key_returns_503(client: TestClient, settings: Settings):
    headers = admin_headers(client)
    uploaded = upload_document(
        client,
        headers,
        content=("Texto suficiente para extraer evidencia en salud. " * 5).encode(),
    )
    assert uploaded.status_code == 201
    settings.nvidia_api_key = None
    response = client.post(
        f"/api/documents/{uploaded.json()['id']}/extract-evidence", headers=headers
    )
    assert response.status_code == 503
    assert "OBS_NVIDIA_API_KEY" in response.json()["detail"]


def test_parse_and_normalize_payload():
    content = """```json
    {"records": [
      {"territory": "loreto", "year": "2021", "effect_direction": "positiva",
       "effect_size": "1,25", "ci95": "1,05-1,45", "confidence": 150,
       "key_finding": "Hallazgo de prueba", "quote": "Cita textual."},
      {"territory": "Perú", "year": 1800, "effect_direction": "nulo",
       "confidence": 0, "key_finding": "Sin año válido"}
    ]}
    ```"""
    records = parse_evidence_payload(content)
    assert records is not None and len(records) == 2
    first = normalize_record(records[0])
    assert first is not None
    assert first["territory"] == "Loreto"
    assert first["year"] == 2021
    assert first["effect_direction"] == "aumenta"
    assert first["effect_size"] == 1.25
    assert first["ci_low"] == 1.05
    assert first["ci_high"] == 1.45
    assert first["confidence"] == 100
    second = normalize_record(records[1])
    assert second is not None
    assert second["territory"] == "Perú"
    assert second["year"] is None
    assert second["effect_direction"] == "sin_efecto"
    embedded = normalize_record(
        {
            "effect_size": "1,80 (IC95 1,20-2,50)",
            "key_finding": "Hallazgo con IC embebido",
        }
    )
    assert embedded is not None
    assert embedded["effect_size"] == 1.8
    assert embedded["ci_low"] == 1.2
    assert embedded["ci_high"] == 2.5
    assert normalize_record({"quote": ""}) is None
    assert parse_evidence_payload("sin json") is None
    assert parse_evidence_payload('{"records": []}') == []
    assert parse_evidence_payload('{"records": "no"}') is None


def test_permissions_review_and_audit(client: TestClient, fake_nvidia):
    admin = admin_headers(client)
    create_user(client, admin, "lector@test.local", "lector")
    create_user(client, admin, "analista@test.local", "analista")
    lector = login(client, "lector@test.local", "clave12345")
    analista = login(client, "analista@test.local", "clave12345")
    uploaded = upload_document(
        client,
        admin,
        content=("Estudio en Loreto sobre PM2.5 y mortalidad. " * 6).encode(),
    )
    document_id = uploaded.json()["id"]

    denied_extract = client.post(
        f"/api/documents/{document_id}/extract-evidence", headers=lector
    )
    assert denied_extract.status_code == 403

    fake_nvidia.append(fake_payload(sample_records()))
    extracted = client.post(
        f"/api/documents/{document_id}/extract-evidence", headers=analista
    )
    assert extracted.status_code == 200, extracted.text
    items = client.get("/api/evidence", headers=lector).json()["items"]
    evidence_id = items[0]["id"]
    other_id = items[1]["id"]

    assert (
        client.patch(f"/api/evidence/{evidence_id}", headers=lector, json={"status": "aprobado"})
        .status_code
        == 403
    )
    assert (
        client.patch(f"/api/evidence/{evidence_id}", headers=analista, json={"status": "otro"})
        .status_code
        == 422
    )
    assert (
        client.patch("/api/evidence/999999", headers=analista, json={"status": "aprobado"})
        .status_code
        == 404
    )

    approved = client.patch(
        f"/api/evidence/{evidence_id}",
        headers=analista,
        json={"status": "aprobado", "review_notes": "Revisado contra la tabla 2."},
    )
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["status"] == "aprobado"
    assert body["reviewed_by"] is not None
    assert body["reviewer_name"] == "analista"
    assert body["reviewed_at"]
    assert body["review_notes"] == "Revisado contra la tabla 2."

    # Editar un campo aprobado exige una nueva revisión.
    edited = client.patch(
        f"/api/evidence/{evidence_id}", headers=analista, json={"quote": "Cita corregida."}
    )
    assert edited.status_code == 200
    assert edited.json()["status"] == "pendiente"
    assert edited.json()["reviewed_at"] is None

    rejected = client.patch(
        f"/api/evidence/{other_id}",
        headers=analista,
        json={"status": "rechazado", "review_notes": "No sostiene la conclusión."},
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rechazado"

    audit = client.get("/api/audit", headers=admin)
    assert "evidence.review" in {item["action"] for item in audit.json()["items"]}


def test_export_csv_only_includes_requested_status(client: TestClient, fake_nvidia):
    headers = admin_headers(client)
    create_user(client, headers, "lector@test.local", "lector")
    lector = login(client, "lector@test.local", "clave12345")
    uploaded = upload_document(
        client,
        headers,
        content=("Estudio en Loreto y Lima sobre ambiente y salud. " * 6).encode(),
    )
    fake_nvidia.append(fake_payload(sample_records()))
    assert (
        client.post(
            f"/api/documents/{uploaded.json()['id']}/extract-evidence", headers=headers
        ).status_code
        == 200
    )
    items = client.get("/api/evidence", headers=headers).json()["items"]
    client.patch(
        f"/api/evidence/{items[0]['id']}",
        headers=headers,
        json={"status": "aprobado", "quote": "=HYPERLINK(\"http://ejemplo\")"},
    )
    client.patch(f"/api/evidence/{items[1]['id']}", headers=headers, json={"status": "rechazado"})

    response = client.get("/api/evidence/export", headers=lector)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "evidencia_aprobado.csv" in response.headers["content-disposition"]
    text = response.content.decode("utf-8-sig")
    lines = [line for line in text.splitlines() if line.strip()]
    assert lines[0].startswith("id,documento_id,documento,territorio,anio")
    assert len(lines) == 2
    assert "aprobado" in lines[1]
    assert "'=HYPERLINK" in text
    assert "rechazado" not in text

    rejected = client.get("/api/evidence/export", headers=headers, params={"status": "rechazado"})
    assert "rechazado" in rejected.content.decode("utf-8-sig")
    assert client.get("/api/evidence/export", headers=headers, params={"status": "otro"}).status_code == 422


def seed_evidence_rows(settings: Settings, records: list[dict]) -> None:
    init_db(settings)
    seed_admin(settings)
    stamp = now_iso()
    with db(settings) as conn:
        admin = conn.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()
        conn.execute(
            """INSERT OR IGNORE INTO documents
               (id, title, authors, year, territory, topic, filename, content_type,
                size, sha256, storage_name, notes, uploaded_by, created_at)
               VALUES ('doc_seed', 'Documento semilla', '', 2024, 'Loreto', '',
                       'semilla.txt', 'text/plain', 10, 'sha', 'semilla.txt', '', ?, ?)""",
            (admin["id"], stamp),
        )
        for record in records:
            conn.execute(
                """INSERT INTO evidence_records
                   (document_id, territory, year, study_type, exposure, outcome,
                    effect_direction, effect_size, effect_unit, ci_low, ci_high,
                    population, key_finding, quote, confidence, status, raw_json,
                    model, created_at, reviewed_by, reviewed_at, review_notes)
                   VALUES ('doc_seed', ?, ?, 'ecológico', 'exposición', 'desenlace',
                           ?, NULL, '', NULL, NULL, '', 'hallazgo', 'cita', ?,
                           ?, '{}', 'test/modelo', ?, ?, ?, 'revisión de prueba')""",
                (
                    record["territory"],
                    record.get("year", 2021),
                    record.get("effect_direction", "aumenta"),
                    record.get("confidence", 80),
                    record.get("status", "aprobado"),
                    stamp,
                    admin["id"],
                    stamp,
                ),
            )


def test_evidence_feature_disabled_and_insufficient(tmp_path: Path):
    disabled = make_settings(tmp_path / "disabled", model_evidence=False)
    feature = build_evidence_feature(disabled)
    assert feature.used is False
    assert "OBS_MODEL_EVIDENCE=0" in feature.reason
    assert evidence_summary(feature)["used"] is False

    settings = make_settings(tmp_path / "insufficient", model_evidence=True)
    records = []
    for index in range(EVIDENCE_MIN_RECORDS - 1):
        records.append(
            {
                "territory": f"{index % 10 + 1:02d}",
                "year": 2021,
                "effect_direction": "aumenta",
                "confidence": 80,
            }
        )
    # 19 aprobados y 1 rechazado: el rechazado no cuenta.
    records.append(
        {
            "territory": "10",
            "year": 2021,
            "effect_direction": "aumenta",
            "confidence": 80,
            "status": "rechazado",
        }
    )
    seed_evidence_rows(settings, records)
    feature = build_evidence_feature(settings)
    assert feature.used is False
    assert feature.approved_records == EVIDENCE_MIN_RECORDS - 1
    assert "registro(s) aprobado(s)" in feature.reason

    with db(settings) as conn:
        conn.execute("UPDATE evidence_records SET status = 'aprobado'")
    feature = build_evidence_feature(settings)
    assert feature.used is True, feature.reason
    assert feature.approved_records == EVIDENCE_MIN_RECORDS
    assert len(feature.scores) == EVIDENCE_MIN_TERRITORIES

    with db(settings) as conn:
        conn.execute("DELETE FROM evidence_records")
    for index in range(EVIDENCE_MIN_RECORDS):
        seed_evidence_rows(
            settings,
            [
                {
                    "territory": f"{index % 9 + 1:02d}",
                    "year": 2021,
                    "effect_direction": "aumenta",
                    "confidence": 80,
                }
            ],
        )
    feature = build_evidence_feature(settings)
    assert feature.used is False
    assert "Cobertura insuficiente" in feature.reason


def test_evidence_feature_formula_uses_approved_only(tmp_path: Path):
    settings = make_settings(tmp_path, model_evidence=True)
    records = [
        {"territory": "Loreto", "year": 2021, "effect_direction": "aumenta", "confidence": 80},
        {"territory": "Loreto", "year": 2021, "effect_direction": "disminuye", "confidence": 20},
        {"territory": "Loreto", "year": 2021, "effect_direction": "aumenta", "confidence": 70, "status": "rechazado"},
    ]
    for index in range(2, 11):
        records.append(
            {
                "territory": f"{index:02d}",
                "year": 2021,
                "effect_direction": "aumenta",
                "confidence": 60,
            }
        )
    # 12 registros no bastan: se completa con más territorios/años.
    for index in range(2, 11):
        records.append(
            {
                "territory": f"{index:02d}",
                "year": 2022,
                "effect_direction": "sin_efecto",
                "confidence": 50,
            }
        )
    seed_evidence_rows(settings, records)
    feature = build_evidence_feature(settings)
    assert feature.used is True, feature.reason
    assert feature.scores[(16, 2021)] == pytest.approx(0.6)
    assert (16, 2021) in feature.available
    assert (16, 2022) not in feature.available
    summary = evidence_summary(feature)
    assert summary["features"] == ["evidence_score", "evidence_available"]
    assert summary["thresholds"] == {
        "min_records": EVIDENCE_MIN_RECORDS,
        "min_territories": EVIDENCE_MIN_TERRITORIES,
    }
    # El registro rechazado no altera el puntaje de Loreto ni el conteo.
    assert feature.approved_records == 20


def run_training_and_wait(settings: Settings) -> dict:
    app = create_app(settings)
    with TestClient(app) as client:
        headers = login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
        started = client.post("/api/model/train", headers=headers)
        assert started.status_code == 202, started.text
        latest = None
        for _ in range(120):
            time.sleep(0.5)
            payload = client.get("/api/model/status", headers=headers).json()
            latest = payload["training"].get("latest")
            if latest and latest["status"] in ("ok", "error") and not payload["training"]["running"]:
                break
        assert latest is not None
        assert latest["status"] == "ok", latest.get("message")
        return latest


def test_training_uses_approved_evidence_when_enabled(tmp_path: Path):
    settings = make_settings(
        tmp_path,
        model_evidence=True,
        model_fast=True,
        model_autopromote=False,
    )
    records = []
    for index in range(20):
        records.append(
            {
                "territory": f"{index % 10 + 1:02d}",
                "year": 2021 + (index % 2),
                "effect_direction": "aumenta" if index % 3 else "disminuye",
                "confidence": 60 + index,
            }
        )
    seed_evidence_rows(settings, records)
    summary = run_training_and_wait(settings)["summary"]
    assert summary["evidence_used"] is True, summary["evidence_reason"]
    assert summary["evidence"]["features"] == ["evidence_score", "evidence_available"]
    assert summary["evidence"]["approved_records"] == 20
    assert summary["evidence"]["territories"] == EVIDENCE_MIN_TERRITORIES
    assert "aprobada" in summary["evidence"]["formula"]


def test_training_omits_evidence_outside_panel_years(tmp_path: Path):
    settings = make_settings(
        tmp_path,
        model_evidence=True,
        model_fast=True,
        model_autopromote=False,
    )
    seed_evidence_rows(
        settings,
        [
            {
                "territory": f"{index % 10 + 1:02d}",
                "year": 2030,
                "effect_direction": "aumenta",
                "confidence": 80,
            }
            for index in range(20)
        ],
    )
    summary = run_training_and_wait(settings)["summary"]
    assert summary["evidence_used"] is False
    assert "no coincide" in summary["evidence_reason"]
    assert summary["evidence"]["features"] == []


def test_init_db_migrates_existing_database_additively(tmp_path: Path):
    settings = make_settings(tmp_path)
    settings.ensure_dirs()
    with sqlite3.connect(settings.db_path) as conn:
        conn.execute("CREATE TABLE legacy_note (id INTEGER PRIMARY KEY, text TEXT)")
        conn.execute("INSERT INTO legacy_note (text) VALUES ('conservar')")
        conn.execute("PRAGMA user_version = 2")
    init_db(settings)
    with db(settings) as conn:
        assert conn.execute("SELECT text FROM legacy_note").fetchone()["text"] == "conservar"
        assert conn.execute("SELECT COUNT(*) AS n FROM evidence_records").fetchone()["n"] == 0
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 6


def test_init_db_creates_evidence_table(tmp_path: Path):
    settings = make_settings(tmp_path)
    init_db(settings)
    with db(settings) as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(evidence_records)")}
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    assert {
        "document_id",
        "territory",
        "year",
        "effect_direction",
        "effect_size",
        "ci_low",
        "ci_high",
        "confidence",
        "status",
        "raw_json",
        "reviewed_by",
        "reviewed_at",
        "review_notes",
        "auto_approved",
        "auto_rule",
    } <= columns
    assert version == 6
    with db(settings) as conn:
        state_tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    assert {"evidence_document_state", "evidence_runs"} <= state_tables


# ------------------------------------------------- batch / auto / bulk tests
def wait_evidence_idle(client: TestClient, headers: dict[str, str], timeout: float = 8.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        response = client.get("/api/evidence/status", headers=headers)
        assert response.status_code == 200, response.text
        last = response.json()
        run = last.get("run")
        if not last["running"] and (not run or run["status"] != "running"):
            return last
        time.sleep(0.05)
    raise AssertionError(f"La extracción no terminó a tiempo: {last}")


def test_extract_all_batch_background_dedup_conflict_and_audit(
    client: TestClient, settings: Settings, fake_nvidia, monkeypatch
):
    admin = admin_headers(client)
    create_user(client, admin, "lector@test.local", "lector")
    create_user(client, admin, "analista@test.local", "analista")
    lector = login(client, "lector@test.local", "clave12345")
    analista = login(client, "analista@test.local", "clave12345")
    text = ("Estudio ecológico en Loreto sobre PM2.5 y mortalidad. " * 6).encode()
    first = upload_document(client, admin, content=text, title="Paper uno")
    second = upload_document(client, admin, content=text, title="Paper dos")
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["evidence_status"] == "pendiente"
    assert first.json()["evidence_records"] == 0

    assert client.post("/api/evidence/extract-all", headers=lector).status_code == 403

    fake_nvidia.extend([fake_payload(sample_records()), fake_payload(sample_records())])
    started = client.post("/api/evidence/extract-all", headers=admin)
    assert started.status_code == 202, started.text
    run_id = started.json()["run_id"]
    assert started.json()["status"] == "running"

    status = wait_evidence_idle(client, admin)
    run = status["run"]
    assert run["id"] == run_id
    assert run["status"] == "ok"
    assert run["documents_total"] == 2
    assert run["processed"] == 2
    assert run["records_created"] == 4
    assert run["errors_count"] == 0
    assert status["records"] == {"pendiente": 4, "aprobado": 0, "rechazado": 0}
    assert status["documents"]["total"] == 2
    assert status["documents"]["pending"] == 0
    assert status["documents"]["processed"] == 2
    assert status["documents"]["queued_for_extraction"] == 0
    assert status["autorun"] is False

    # Nada se aprueba automáticamente.
    listed = client.get("/api/evidence", headers=admin).json()
    assert listed["total"] == 4
    assert all(item["status"] == "pendiente" for item in listed["items"])

    # Una segunda pasada no duplica ni reprocesa documentos ya procesados.
    again = client.post("/api/evidence/extract-all", headers=analista)
    assert again.status_code == 200, again.text
    assert again.json()["status"] == "sin_pendientes"
    assert client.get("/api/evidence", headers=admin).json()["total"] == 4

    docs = client.get("/api/documents", headers=admin).json()["items"]
    assert all(doc["evidence_status"] == "procesado" for doc in docs)
    assert all(doc["evidence_records"] == 2 for doc in docs)

    actions = {item["action"] for item in client.get("/api/audit", headers=admin).json()["items"]}
    assert "evidence.extract_all" in actions
    assert "evidence.extract" in actions

    # Mientras hay un lote en curso, el endpoint individual responde 409.
    third = upload_document(client, admin, content=text, title="Paper tres")
    assert third.status_code == 201

    async def slow_fake(settings_obj, prompt, model):
        assert "<documento>" in prompt
        await asyncio.sleep(0.4)
        return fake_payload([sample_records()[0]]), model

    monkeypatch.setattr(evidence_module, "_nvidia_evidence", slow_fake)
    running = client.post("/api/evidence/extract-all", headers=admin)
    assert running.status_code == 202, running.text
    assert client.post("/api/evidence/extract-all", headers=admin).status_code == 409
    blocked = client.post(
        f"/api/documents/{third.json()['id']}/extract-evidence", headers=admin
    )
    assert blocked.status_code == 409
    wait_evidence_idle(client, admin)
    assert client.get("/api/evidence", headers=admin).json()["total"] == 5


def test_extract_all_requires_nvidia_key_and_audits_503(
    client: TestClient, settings: Settings
):
    admin = admin_headers(client)
    uploaded = upload_document(
        client,
        admin,
        content=("Texto suficiente para extraer evidencia en salud. " * 6).encode(),
    )
    assert uploaded.status_code == 201
    settings.nvidia_api_key = None
    response = client.post("/api/evidence/extract-all", headers=admin)
    assert response.status_code == 503
    assert "OBS_NVIDIA_API_KEY" in response.json()["detail"]
    status = client.get("/api/evidence/status", headers=admin).json()
    assert status["nvidia_configured"] is False
    assert status["documents"]["pending"] == 1
    assert status["documents"]["queued_for_extraction"] == 1
    audit = client.get("/api/audit", headers=admin).json()["items"]
    assert any(
        item["action"] == "evidence.extract_all" and "OBS_NVIDIA_API_KEY" in item["detail"]
        for item in audit
    )


def test_upload_autorun_triggers_background_extraction(
    tmp_path: Path, fake_nvidia
):
    settings = make_settings(tmp_path, evidence_autorun=True)
    app = create_app(settings)
    with TestClient(app) as client:
        headers = admin_headers(client)
        fake_nvidia.append(fake_payload(sample_records()))
        uploaded = upload_document(
            client,
            headers,
            content=("Estudio en Loreto y Lima sobre ambiente y salud. " * 6).encode(),
        )
        assert uploaded.status_code == 201, uploaded.text
        assert uploaded.json()["evidence_status"] == "pendiente"
        status = wait_evidence_idle(client, headers)
        assert status["run"]["trigger"] == "upload"
        assert status["run"]["status"] == "ok"
        assert status["run"]["processed"] == 1
        assert status["run"]["records_created"] == 2
        listed = client.get("/api/evidence", headers=headers).json()
        assert listed["total"] == 2
        assert all(item["status"] == "pendiente" for item in listed["items"])
        docs = client.get("/api/documents", headers=headers).json()["items"]
        assert docs[0]["evidence_status"] == "procesado"


def test_extract_all_handles_invalid_json_422_and_does_not_loop_rejected(
    client: TestClient, settings: Settings, fake_nvidia
):
    admin = admin_headers(client)
    text = ("Estudio ecológico en Loreto sobre PM2.5 y mortalidad. " * 6).encode()
    good = upload_document(client, admin, content=text, title="Paper válido")
    bad = upload_document(
        client,
        admin,
        filename="imagen.png",
        content=b"\x89PNG\r\n\x1a\n" + b"0" * 100,
        content_type="image/png",
        title="Imagen sin texto",
    )
    assert good.status_code == 201 and bad.status_code == 201

    # 502 por JSON inválido en el endpoint individual: no guarda registros.
    broken = upload_document(client, admin, content=text, title="Paper JSON roto")
    assert broken.status_code == 201
    fake_nvidia.extend(["sin json"] * 4)
    invalid = client.post(
        f"/api/documents/{broken.json()['id']}/extract-evidence", headers=admin
    )
    assert invalid.status_code == 502
    assert "JSON válido" in invalid.json()["detail"]
    docs = {
        doc["id"]: doc for doc in client.get("/api/documents", headers=admin).json()["items"]
    }
    assert docs[broken.json()["id"]]["evidence_status"] == "error"
    assert "JSON válido" in docs[broken.json()["id"]]["evidence_error"]
    assert docs[broken.json()["id"]]["evidence_attempts"] == 1
    assert client.get("/api/evidence", headers=admin).json()["total"] == 0

    # El error transitorio (502) se puede reintentar en auto hasta el tope.
    assert any(
        doc["id"] == broken.json()["id"] for doc in pending_documents(settings, include_errors=True)
    )
    with db(settings) as conn:
        conn.execute(
            "UPDATE evidence_document_state SET attempts = ? WHERE document_id = ?",
            (evidence_module.AUTO_MAX_ATTEMPTS, broken.json()["id"]),
        )
    assert not any(
        doc["id"] == broken.json()["id"] for doc in pending_documents(settings, include_errors=False)
    )
    assert not any(
        doc["id"] == broken.json()["id"] for doc in pending_documents(settings, include_errors=True)
    )

    # Lote: procesa el texto bueno y marca la imagen como error permanente 422.
    fake_nvidia.append(fake_payload(sample_records()))
    started = client.post("/api/evidence/extract-all", headers=admin)
    assert started.status_code == 202, started.text
    status = wait_evidence_idle(client, admin)
    assert status["run"]["processed"] == 1
    assert status["run"]["records_created"] == 2
    assert status["run"]["errors_count"] == 1
    assert status["documents"]["error"] >= 1
    docs = {
        doc["id"]: doc for doc in client.get("/api/documents", headers=admin).json()["items"]
    }
    assert docs[bad.json()["id"]]["evidence_status"] == "error"
    assert "Formato no soportado" in docs[bad.json()["id"]]["evidence_error"]
    assert docs[bad.json()["id"]]["evidence_attempts"] == 1
    # Un error permanente no se reintenta automáticamente ni en el lote manual.
    assert not any(doc["id"] == bad.json()["id"] for doc in pending_documents(settings, include_errors=True))

    # Rechazar todos los registros de un documento no hace que se reprocese solo.
    items = client.get("/api/evidence", headers=admin).json()["items"]
    for item in items:
        if item["document_id"] == good.json()["id"]:
            rejected = client.patch(
                f"/api/evidence/{item['id']}", headers=admin, json={"status": "rechazado"}
            )
            assert rejected.status_code == 200
    no_pending = client.post("/api/evidence/extract-all", headers=admin)
    # El 502 ya agotó sus intentos y la imagen es error permanente: no hay cola.
    assert no_pending.status_code == 200, no_pending.text
    assert no_pending.json()["status"] == "sin_pendientes"
    assert all(
        item["status"] == "rechazado"
        for item in client.get("/api/evidence", headers=admin).json()["items"]
        if item["document_id"] == good.json()["id"]
    )
    # El documento con todos los registros rechazados no está en la cola.
    assert not any(
        doc["id"] == good.json()["id"] for doc in pending_documents(settings, include_errors=True)
    )


def test_pending_state_machine_permanent_and_empty(tmp_path: Path):
    settings = make_settings(tmp_path)
    init_db(settings)
    seed_admin(settings)
    stamp = now_iso()
    with db(settings) as conn:
        admin = conn.execute("SELECT id FROM users LIMIT 1").fetchone()
        conn.execute(
            """INSERT INTO documents
               (id, title, authors, year, territory, topic, filename, content_type,
                size, sha256, storage_name, notes, uploaded_by, created_at)
               VALUES ('doc_state', 'Estado', '', 2024, 'Loreto', '', 'x.txt',
                       'text/plain', 10, 'sha', 'x.txt', '', ?, ?)""",
            (admin["id"], stamp),
        )
    queue_document(settings, "doc_state")
    assert [doc["id"] for doc in pending_documents(settings, include_errors=True)] == ["doc_state"]
    assert claim_document(settings, "doc_state") is True
    assert claim_document(settings, "doc_state") is False
    assert pending_documents(settings, include_errors=True) == []
    finish_document_error(settings, "doc_state", "PDF sin texto", permanent=True)
    assert pending_documents(settings, include_errors=True) == []

    queue_document(settings, "doc_state")
    assert claim_document(settings, "doc_state") is True
    finish_document_error(settings, "doc_state", "Error transitorio", permanent=False)
    auto_docs = pending_documents(settings, include_errors=True)
    assert [doc["id"] for doc in auto_docs] == ["doc_state"]
    with db(settings) as conn:
        conn.execute(
            "UPDATE evidence_document_state SET attempts = ? WHERE document_id = 'doc_state'",
            (evidence_module.AUTO_MAX_ATTEMPTS,),
        )
    assert pending_documents(settings, include_errors=False) == []
    assert pending_documents(settings, include_errors=True) == []

    assert claim_document(settings, "doc_state") is True
    finish_document_success(settings, "doc_state", created=0, model="test/modelo")
    assert pending_documents(settings, include_errors=True) == []
    with db(settings) as conn:
        row = conn.execute("SELECT * FROM evidence_document_state WHERE document_id = 'doc_state'").fetchone()
    assert row["status"] == "sin_registros"
    assert row["needs_extraction"] == 0


def test_scheduler_processes_queued_documents_automatically(
    tmp_path: Path, monkeypatch
):
    settings = make_settings(tmp_path, evidence_autorun=True)
    init_db(settings)
    seed_admin(settings)
    raw = ("Estudio ecológico en Loreto sobre PM2.5 y mortalidad. " * 6).encode()
    stored = save_bytes(settings, "paper.txt", raw)
    document_id = "doc_auto_sched"
    with db(settings) as conn:
        admin = conn.execute("SELECT id FROM users LIMIT 1").fetchone()
        conn.execute(
            """INSERT INTO documents
               (id, title, authors, year, territory, topic, filename, content_type,
                size, sha256, storage_name, notes, uploaded_by, created_at)
               VALUES (?, 'Paper automático', '', 2024, 'Loreto', '', 'paper.txt',
                       ?, ?, ?, ?, '', ?, ?)""",
            (
                document_id,
                stored.content_type,
                stored.size,
                stored.sha256,
                stored.storage_name,
                admin["id"],
                now_iso(),
            ),
        )
    queue_document(settings, document_id)

    async def fake_nvidia(settings_obj, prompt, model):
        assert "<documento>" in prompt
        return fake_payload([sample_records()[0]]), model

    monkeypatch.setattr(evidence_module, "AUTORUN_INITIAL_DELAY", 0.05)
    monkeypatch.setattr(evidence_module, "AUTORUN_CHECK_SECONDS", 0.05)
    monkeypatch.setattr(evidence_module, "_nvidia_evidence", fake_nvidia)
    app = create_app(settings)
    with TestClient(app) as client:
        headers = admin_headers(client)
        deadline = time.time() + 5
        status = None
        while time.time() < deadline:
            status = client.get("/api/evidence/status", headers=headers).json()
            run = status.get("run")
            if run and run["trigger"] == "auto" and run["status"] == "ok" and not status["running"]:
                break
            time.sleep(0.05)
        assert status and status["run"], status
        assert status["run"]["trigger"] == "auto"
        assert status["run"]["status"] == "ok"
        assert status["run"]["created_by"] is None
        assert status["run"]["processed"] == 1
        assert status["run"]["records_created"] == 1
        assert status["records"]["pendiente"] == 1
        assert status["records"]["aprobado"] == 0
        with db(settings) as conn:
            audit = conn.execute(
                "SELECT * FROM audit_log WHERE action = 'evidence.extract_all' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        assert audit is not None
        assert audit["user_id"] is None
        assert "auto" in audit["detail"]


def test_evidence_manager_concurrency_guards(tmp_path: Path):
    settings = make_settings(tmp_path)
    init_db(settings)
    seed_admin(settings)
    stamp = now_iso()
    with db(settings) as conn:
        admin = conn.execute("SELECT id FROM users LIMIT 1").fetchone()
        conn.execute(
            """INSERT INTO documents
               (id, title, authors, year, territory, topic, filename, content_type,
                size, sha256, storage_name, notes, uploaded_by, created_at)
               VALUES ('doc_busy', 'Ocupado', '', 2024, 'Loreto', '', 'x.txt',
                       'text/plain', 10, 'sha', 'x.txt', '', ?, ?)""",
            (admin["id"], stamp),
        )
    queue_document(settings, "doc_busy")
    manager = EvidenceManager(settings)
    manager._running = True
    with pytest.raises(evidence_module.EvidenceBusyError):
        manager.start(trigger="manual")
    manager._running = False
    # Sin clave no corre el autorun ni vence la condición de ejecución.
    settings.nvidia_api_key = None
    assert manager._due() is False


def test_bulk_approve_requires_confirm_role_filters_and_audit(
    client: TestClient, fake_nvidia
):
    admin = admin_headers(client)
    create_user(client, admin, "lector@test.local", "lector")
    create_user(client, admin, "analista@test.local", "analista")
    lector = login(client, "lector@test.local", "clave12345")
    analista = login(client, "analista@test.local", "clave12345")
    text = ("Estudio en Loreto y Lima sobre ambiente y salud. " * 6).encode()
    first = upload_document(client, admin, content=text, title="Paper A")
    second = upload_document(client, admin, content=text, title="Paper B")
    fake_nvidia.extend([fake_payload(sample_records()), fake_payload(sample_records())])
    assert client.post("/api/evidence/extract-all", headers=admin).status_code == 202
    wait_evidence_idle(client, admin)
    items = client.get("/api/evidence", headers=admin).json()["items"]
    assert len(items) == 4
    by_doc = {}
    for item in items:
        by_doc.setdefault(item["document_id"], []).append(item)
    first_items = by_doc[first.json()["id"]]
    second_items = by_doc[second.json()["id"]]

    # Sin confirmación explícita no se aprueba nada; lector no tiene permiso.
    no_confirm = client.post(
        "/api/evidence/approve-bulk",
        headers=analista,
        json={"ids": [first_items[0]["id"]]},
    )
    assert no_confirm.status_code == 422
    assert "confirmación explícita" in no_confirm.json()["detail"]
    assert (
        client.post(
            "/api/evidence/approve-bulk",
            headers=lector,
            json={"ids": [first_items[0]["id"]], "confirm": True},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/evidence/approve-bulk",
            headers=analista,
            json={"confirm": True},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/evidence/approve-bulk",
            headers=analista,
            json={"ids": [first_items[0]["id"]], "all_visible": True, "confirm": True},
        ).status_code
        == 422
    )

    # Aprobar seleccionados: solo pendientes, con revisor y nota.
    selected = client.post(
        "/api/evidence/approve-bulk",
        headers=analista,
        json={
            "ids": [first_items[0]["id"], first_items[1]["id"]],
            "confirm": True,
            "review_notes": "Revisados contra tabla 1.",
        },
    )
    assert selected.status_code == 200, selected.text
    assert selected.json()["approved"] == 2
    assert selected.json()["skipped"] == 0
    after = {item["id"]: item for item in client.get("/api/evidence", headers=admin).json()["items"]}
    for item in first_items:
        assert after[item["id"]]["status"] == "aprobado"
        assert after[item["id"]]["reviewer_name"] == "analista"
        assert after[item["id"]]["reviewed_at"]
        assert after[item["id"]]["review_notes"] == "Revisados contra tabla 1."
    for item in second_items:
        assert after[item["id"]]["status"] == "pendiente"

    # Rechazar uno del segundo documento y aprobar todos los visibles de ese documento.
    rejected_id = second_items[0]["id"]
    assert (
        client.patch(
            f"/api/evidence/{rejected_id}",
            headers=analista,
            json={"status": "rechazado"},
        ).status_code
        == 200
    )
    bulk = client.post(
        "/api/evidence/approve-bulk",
        headers=analista,
        json={
            "all_visible": True,
            "document_id": second.json()["id"],
            "confirm": True,
            "review_notes": "Aprobación en bloque tras revisión.",
        },
    )
    assert bulk.status_code == 200, bulk.text
    assert bulk.json()["approved"] == 1
    after = {item["id"]: item for item in client.get("/api/evidence", headers=admin).json()["items"]}
    assert after[rejected_id]["status"] == "rechazado"
    assert after[second_items[1]["id"]]["status"] == "aprobado"
    assert after[second_items[1]["id"]]["reviewer_name"] == "analista"

    # Repetir sobre ids ya aprobados/rechazados no los modifica y cuenta omitidos.
    repeated = client.post(
        "/api/evidence/approve-bulk",
        headers=analista,
        json={"ids": [rejected_id, second_items[1]["id"]], "confirm": True},
    )
    assert repeated.status_code == 200
    assert repeated.json()["approved"] == 0
    assert repeated.json()["skipped"] == 2

    audit = client.get("/api/audit", headers=admin).json()["items"]
    assert any(item["action"] == "evidence.bulk_approve" for item in audit)


def test_evidence_progress_and_model_status(tmp_path: Path):
    settings = make_settings(tmp_path, model_evidence=True)
    seed_evidence_rows(
        settings,
        [
            {
                "territory": f"{index % 5 + 1:02d}",
                "year": 2021,
                "effect_direction": "aumenta",
                "confidence": 80,
            }
            for index in range(5)
        ],
    )
    progress = evidence_progress(settings)
    assert progress["enabled"] is True
    assert progress["approved_records"] == 5
    assert progress["required_records"] == EVIDENCE_MIN_RECORDS
    assert progress["records_remaining"] == EVIDENCE_MIN_RECORDS - 5
    assert progress["territories"] == 5
    assert progress["required_territories"] == EVIDENCE_MIN_TERRITORIES
    assert progress["territories_remaining"] == EVIDENCE_MIN_TERRITORIES - 5
    assert progress["meets_thresholds"] is False
    assert "faltan 15" in progress["reason"]
    assert settings.model_evidence is True

    app = create_app(settings)
    with TestClient(app) as client:
        headers = admin_headers(client)
        payload = client.get("/api/model/status", headers=headers).json()
        training = payload["training"]
        assert training["evidence_enabled"] is True
        assert training["evidence"]["approved_records"] == 5
        assert training["evidence"]["records_remaining"] == EVIDENCE_MIN_RECORDS - 5
        assert training["evidence"]["territories_remaining"] == EVIDENCE_MIN_TERRITORIES - 5
        assert training["evidence"]["meets_thresholds"] is False
        # Sin evidencia suficiente, la corrida declara evidence_used=false con motivo.
        feature = build_evidence_feature(settings)
        assert feature.used is False
        assert "registro(s) aprobado(s)" in feature.reason
        summary = evidence_summary(feature)
        assert summary["used"] is False
        assert summary["thresholds"]["min_records"] == EVIDENCE_MIN_RECORDS
        assert summary["thresholds"]["min_territories"] == EVIDENCE_MIN_TERRITORIES


# --------------------------------------------------- auto-aprobación v25
def test_auto_approve_config_defaults_and_env(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("OBS_EVIDENCE_AUTO_APPROVE", raising=False)
    monkeypatch.delenv("OBS_EVIDENCE_AUTO_APPROVE_MIN_CONFIDENCE", raising=False)
    defaults = Settings(
        env="test", data_dir=tmp_path / "d1", admin_password="clave12345",
        bot_enabled=False, bot_autorun=False, evidence_autorun=False,
        model_autotrain=False,
    )
    assert defaults.evidence_auto_approve is False
    assert defaults.evidence_auto_approve_min_confidence == 80

    monkeypatch.setenv("OBS_EVIDENCE_AUTO_APPROVE", "1")
    monkeypatch.setenv("OBS_EVIDENCE_AUTO_APPROVE_MIN_CONFIDENCE", "75")
    custom = Settings(
        env="test", data_dir=tmp_path / "d2", admin_password="clave12345",
        bot_enabled=False, bot_autorun=False, evidence_autorun=False,
        model_autotrain=False,
    )
    assert custom.evidence_auto_approve is True
    assert custom.evidence_auto_approve_min_confidence == 75


def test_auto_approve_high_confidence_audit_and_status(
    tmp_path: Path, fake_nvidia
):
    settings = make_settings(tmp_path, evidence_auto_approve=True)
    app = create_app(settings)
    with TestClient(app) as client:
        public_health = client.get("/api/health").json()
        assert public_health["evidence_auto_approve"] is True
        assert public_health["evidence_auto_approve_min_confidence"] == 80

        headers = admin_headers(client)
        uploaded = upload_document(
            client,
            headers,
            content=("Estudio ecológico en Loreto y Lima sobre ambiente y salud. " * 6).encode(),
        )
        document_id = uploaded.json()["id"]
        fake_nvidia.append(fake_payload(sample_records()))
        response = client.post(
            f"/api/documents/{document_id}/extract-evidence", headers=headers
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["created"] == 2
        assert body["auto_approved"] == 1
        assert body["auto_approve_pending"] == 1
        assert "auto-aprobado" in body["message"]

        listed = client.get("/api/evidence", headers=headers).json()
        assert listed["total"] == 2
        assert listed["counts"] == {"pendiente": 1, "aprobado": 1, "rechazado": 0}
        assert listed["approvals"] == {
            "approved_total": 1, "auto_approved": 1, "manual_approved": 0,
        }
        by_quote = {item["quote"]: item for item in listed["items"]}
        approved = by_quote[sample_records()[0]["quote"]]
        pending = by_quote[sample_records()[1]["quote"]]
        assert approved["status"] == "aprobado"
        assert approved["auto_approved"] is True
        assert "auto-v1" in approved["auto_rule"]
        assert "confidence>=80" in approved["auto_rule"]
        assert approved["reviewed_by"] is None
        assert approved["reviewer_name"] in ("", None)
        assert approved["reviewed_at"]
        assert "Auto-aprobado" in approved["review_notes"]

        assert pending["status"] == "pendiente"
        assert pending["auto_approved"] is False
        assert "confianza 55 < 80" in pending["auto_rule"]
        assert "No auto-aprobado" in pending["review_notes"]

        auto_filter = client.get(
            "/api/evidence", headers=headers, params={"auto_approved": "1"}
        ).json()
        assert auto_filter["total"] == 1
        assert auto_filter["items"][0]["id"] == approved["id"]
        manual_filter = client.get(
            "/api/evidence", headers=headers,
            params={"status": "pendiente", "auto_approved": "0"},
        ).json()
        assert manual_filter["total"] == 1
        assert (
            client.get(
                "/api/evidence", headers=headers, params={"auto_approved": "x"}
            ).status_code
            == 422
        )

        status = client.get("/api/evidence/status", headers=headers).json()
        assert status["evidence_auto_approve"] is True
        assert status["evidence_auto_approve_min_confidence"] == 80
        assert status["auto_approve"]["enabled"] is True
        assert status["auto_approve"]["min_confidence"] == 80
        assert status["auto_approve"]["rule"] == "auto-v1"
        assert status["auto_approve"]["year_min"] == 2014
        assert status["auto_approve"]["year_max"] == 2025
        assert status["approvals"] == {
            "approved_total": 1, "auto_approved": 1, "manual_approved": 0,
        }
        assert status["model"]["auto_approved_records"] == 1
        assert status["model"]["manual_approved_records"] == 0
        assert status["model"]["auto_approve_enabled"] is True

        with db(settings) as conn:
            audits = conn.execute(
                "SELECT * FROM audit_log WHERE action = 'evidence.auto_approve'"
            ).fetchall()
        assert len(audits) == 1
        assert audits[0]["user_id"] is None
        assert "1 auto-aprobado" in audits[0]["detail"]
        assert "1 pendiente" in audits[0]["detail"]
        assert audits[0]["entity_id"] == document_id


def test_auto_approve_rejects_incomplete_low_confidence_and_invalid_fields(
    tmp_path: Path, fake_nvidia
):
    settings = make_settings(tmp_path, evidence_auto_approve=True)
    app = create_app(settings)

    def record(**overrides):
        base = {
            "territory": "Piura",
            "year": 2020,
            "study_type": "ecológico",
            "exposure": "PM2.5",
            "outcome": "mortalidad",
            "effect_direction": "aumenta",
            "key_finding": "Hallazgo de prueba.",
            "quote": "Cita textual breve.",
            "confidence": 90,
        }
        base.update(overrides)
        return base

    payload = [
        record(territory="Piura", confidence=79, quote="Cita baja confianza."),
        record(territory="Global", quote="Cita territorio inválido."),
        record(territory="Cusco", year=2030, quote="Cita año inválido."),
        record(territory="Ica", effect_direction="mixto", quote="Cita dirección inválida."),
        record(territory="Pasco", quote="", key_finding="Hallazgo sin cita."),
        record(territory="Tacna", confidence=None, quote="Cita confianza ausente."),
        record(territory="Lambayeque", confidence="alta", quote="Cita confianza texto."),
        record(territory="Ancash", confidence=95, quote="Cita válida sin tilde."),
    ]
    with TestClient(app) as client:
        headers = admin_headers(client)
        uploaded = upload_document(
            client, headers,
            content=("Estudio territorial sobre ambiente y salud. " * 6).encode(),
        )
        document_id = uploaded.json()["id"]
        fake_nvidia.append(fake_payload(payload))
        response = client.post(
            f"/api/documents/{document_id}/extract-evidence", headers=headers
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["created"] == 8
        assert body["auto_approved"] == 1
        assert body["auto_approve_pending"] == 7
        items = client.get("/api/evidence", headers=headers).json()["items"]
        by_quote = {
            (item["quote"] or item["key_finding"]): item for item in items
        }
        assert len(items) == 8

        approved = by_quote["Cita válida sin tilde."]
        assert approved["status"] == "aprobado"
        assert approved["auto_approved"] is True
        assert approved["territory"] == "Áncash"

        checks = {
            "Cita baja confianza.": "confianza 79 < 80",
            "Cita territorio inválido.": "territorio no resuelto",
            "Cita año inválido.": "año fuera de 2014–2025",
            "Cita dirección inválida.": "dirección no válida",
            "Hallazgo sin cita.": "campos vacíos: quote",
            "Cita confianza ausente.": "confianza ausente",
            "Cita confianza texto.": "confianza ausente",
        }
        for quote, reason in checks.items():
            item = by_quote[quote]
            assert item["status"] == "pendiente", (quote, item)
            assert item["auto_approved"] is False
            assert reason in item["auto_rule"], (quote, item["auto_rule"])
            assert "No auto-aprobado" in item["review_notes"]

    # Con umbral 0, una confianza ausente sigue sin auto-aprobarse.
    missing = normalize_record(record(confidence=None))
    assert missing is not None and missing["_confidence_valid"] is False
    ok, reasons = evaluate_auto_approval(
        {**missing, "raw_json": json.dumps({"confidence_valid": False})}, 0
    )
    assert ok is False
    assert any("confianza ausente" in r for r in reasons)
    explicit_zero = normalize_record(record(confidence=0))
    assert explicit_zero is not None and explicit_zero["_confidence_valid"] is True
    ok_zero, _ = evaluate_auto_approval(
        {**explicit_zero, "raw_json": json.dumps({"confidence_valid": True})}, 0
    )
    assert ok_zero is True


def test_auto_approve_idempotent_and_human_review_updates_flag(
    tmp_path: Path, fake_nvidia
):
    settings = make_settings(tmp_path, evidence_auto_approve=True)
    app = create_app(settings)
    first = {
        **sample_records()[0],
        "territory": "Loreto",
        "quote": "Cita alta uno.",
        "key_finding": "Hallazgo alto uno.",
        "confidence": 90,
    }
    second = {
        **sample_records()[0],
        "territory": "Lima",
        "year": 2022,
        "quote": "Cita alta dos.",
        "key_finding": "Hallazgo alto dos.",
        "confidence": 88,
    }
    low = {
        **sample_records()[0],
        "territory": "Piura",
        "year": 2020,
        "quote": "Cita baja tres.",
        "key_finding": "Hallazgo baja tres.",
        "confidence": 40,
    }
    with TestClient(app) as client:
        headers = admin_headers(client)
        uploaded = upload_document(
            client, headers,
            content=("Estudio territorial sobre ambiente y salud. " * 6).encode(),
        )
        document_id = uploaded.json()["id"]
        fake_nvidia.append(fake_payload([first, second, low]))
        response = client.post(
            f"/api/documents/{document_id}/extract-evidence", headers=headers
        )
        assert response.status_code == 200, response.text
        assert response.json()["auto_approved"] == 2

        again = auto_approve_pending_records(settings, document_id)
        assert again["evaluated"] == 0
        assert again["approved"] == 0
        assert again["pending"] == 1
        with db(settings) as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) AS n FROM audit_log WHERE action = 'evidence.auto_approve'"
                ).fetchone()["n"]
                == 1
            )

        items = {
            item["quote"]: item
            for item in client.get("/api/evidence", headers=headers).json()["items"]
        }
        high_one = items["Cita alta uno."]
        high_two = items["Cita alta dos."]
        assert high_one["auto_approved"] is True
        assert high_two["auto_approved"] is True

        rejected = client.patch(
            f"/api/evidence/{high_one['id']}",
            headers=headers,
            json={"status": "rechazado", "review_notes": "Rechazado tras revisar el PDF."},
        )
        assert rejected.status_code == 200, rejected.text
        body = rejected.json()
        assert body["status"] == "rechazado"
        assert body["auto_approved"] is False
        assert body["auto_rule"] == ""
        assert body["reviewed_by"] is not None
        assert body["reviewer_name"] == "Admin de prueba"

        edited = client.patch(
            f"/api/evidence/{high_two['id']}",
            headers=headers,
            json={"quote": "Cita corregida por revisión humana."},
        )
        assert edited.status_code == 200, edited.text
        body = edited.json()
        assert body["status"] == "pendiente"
        assert body["auto_approved"] is False
        assert body["auto_rule"] == ""
        assert body["reviewed_by"] is None
        assert body["reviewed_at"] is None

        manual = client.patch(
            f"/api/evidence/{high_two['id']}",
            headers=headers,
            json={"status": "aprobado", "review_notes": "Aprobado manualmente."},
        )
        assert manual.status_code == 200, manual.text
        body = manual.json()
        assert body["status"] == "aprobado"
        assert body["auto_approved"] is False
        assert body["reviewer_name"] == "Admin de prueba"
        assert approval_counts(settings) == {
            "approved_total": 1, "auto_approved": 0, "manual_approved": 1,
        }
        audit = client.get("/api/audit", headers=headers).json()["items"]
        review_events = [item for item in audit if item["action"] == "evidence.review"]
        assert any("auto_aprobado 1→0" in item["detail"] for item in review_events)


def test_batch_upload_auto_approval_and_run_message(tmp_path: Path, fake_nvidia):
    settings = make_settings(tmp_path, evidence_auto_approve=True, evidence_autorun=True)
    app = create_app(settings)
    with TestClient(app) as client:
        headers = admin_headers(client)
        fake_nvidia.append(fake_payload(sample_records()))
        uploaded = upload_document(
            client, headers,
            content=("Estudio ecológico en Loreto y Lima sobre ambiente y salud. " * 6).encode(),
        )
        assert uploaded.status_code == 201, uploaded.text
        status = wait_evidence_idle(client, headers)
        run = status["run"]
        assert run["trigger"] == "upload"
        assert run["status"] == "ok"
        assert run["records_created"] == 2
        assert "auto-aprobado" in run["message"]
        assert status["records"] == {"pendiente": 1, "aprobado": 1, "rechazado": 0}
        assert status["approvals"]["auto_approved"] == 1
        listed = client.get("/api/evidence", headers=headers).json()
        statuses = sorted(item["status"] for item in listed["items"])
        assert statuses == ["aprobado", "pendiente"]


def test_evidence_feature_uses_auto_approved_records(tmp_path: Path):
    settings = make_settings(
        tmp_path, model_evidence=True, evidence_auto_approve=True
    )
    records = [
        {
            "territory": f"{index % 10 + 1:02d}",
            "year": 2021,
            "effect_direction": "aumenta",
            "confidence": 90,
            "status": "pendiente",
        }
        for index in range(EVIDENCE_MIN_RECORDS)
    ]
    seed_evidence_rows(settings, records)
    result = auto_approve_pending_records(settings, "doc_seed")
    assert result["evaluated"] == EVIDENCE_MIN_RECORDS
    assert result["approved"] == EVIDENCE_MIN_RECORDS
    assert result["pending"] == 0
    assert result["threshold_crossed"] is True
    assert approval_counts(settings) == {
        "approved_total": EVIDENCE_MIN_RECORDS,
        "auto_approved": EVIDENCE_MIN_RECORDS,
        "manual_approved": 0,
    }
    feature = build_evidence_feature(settings)
    assert feature.used is True, feature.reason
    assert feature.approved_records == EVIDENCE_MIN_RECORDS
    assert set(feature.available) == {(code, 2021) for code in range(1, 11)}
    progress = evidence_progress(settings)
    assert progress["auto_approved_records"] == EVIDENCE_MIN_RECORDS
    assert progress["manual_approved_records"] == 0
    assert progress["meets_thresholds"] is True


def test_auto_approval_threshold_crossing_schedules_training_without_blocking(
    tmp_path: Path, monkeypatch, fake_nvidia
):
    settings = make_settings(
        tmp_path,
        model_evidence=True,
        evidence_auto_approve=True,
        model_autotrain=False,
        model_autopromote=False,
    )
    seed_evidence_rows(
        settings,
        [
            {
                "territory": f"{index % 9 + 1:02d}",
                "year": 2021,
                "effect_direction": "aumenta",
                "confidence": 80,
            }
            for index in range(EVIDENCE_MIN_RECORDS - 1)
        ],
    )
    app = create_app(settings)
    with TestClient(app) as client:
        headers = admin_headers(client)
        calls: list[tuple[str, object]] = []

        def fake_start(trigger: str = "manual", user_id: int | None = None) -> str:
            calls.append((trigger, user_id))
            return "mdl_umbral_prueba"

        monkeypatch.setattr(app.state.training, "start", fake_start)
        settings.model_autotrain = True
        uploaded = upload_document(
            client, headers,
            content=("Estudio territorial sobre ambiente y salud. " * 6).encode(),
        )
        document_id = uploaded.json()["id"]
        high = {
            **sample_records()[0],
            "territory": "Huánuco",
            "year": 2021,
            "confidence": 95,
            "quote": "Cita cruce umbral.",
            "key_finding": "Hallazgo cruce umbral.",
        }
        fake_nvidia.append(fake_payload([high]))
        response = client.post(
            f"/api/documents/{document_id}/extract-evidence", headers=headers
        )
        assert response.status_code == 200, response.text
        assert response.json()["auto_approved"] == 1
        assert calls == [("evidence", None)]
        with db(settings) as conn:
            audit = conn.execute(
                "SELECT * FROM audit_log WHERE action = 'model.train' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        assert audit is not None
        assert audit["user_id"] is None
        assert audit["entity_id"] == "mdl_umbral_prueba"


def test_init_db_migrates_evidence_records_auto_columns(tmp_path: Path):
    settings = make_settings(tmp_path)
    settings.ensure_dirs()
    with sqlite3.connect(settings.db_path) as conn:
        conn.execute(
            """CREATE TABLE evidence_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                document_id TEXT NOT NULL,
                territory TEXT NOT NULL DEFAULT '',
                year INTEGER,
                study_type TEXT NOT NULL DEFAULT '',
                exposure TEXT NOT NULL DEFAULT '',
                outcome TEXT NOT NULL DEFAULT '',
                effect_direction TEXT NOT NULL DEFAULT 'no_especificado',
                effect_size REAL,
                effect_unit TEXT NOT NULL DEFAULT '',
                ci_low REAL,
                ci_high REAL,
                population TEXT NOT NULL DEFAULT '',
                key_finding TEXT NOT NULL DEFAULT '',
                quote TEXT NOT NULL DEFAULT '',
                confidence INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pendiente',
                raw_json TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                reviewed_by INTEGER,
                reviewed_at TEXT,
                review_notes TEXT NOT NULL DEFAULT ''
            )"""
        )
        conn.execute(
            """INSERT INTO evidence_records
               (document_id, territory, year, effect_direction, exposure, outcome,
                key_finding, quote, confidence, status, created_at, review_notes)
               VALUES ('doc_legacy', 'Loreto', 2021, 'aumenta', 'PM2.5', 'mortalidad',
                       'Hallazgo previo', 'Cita previa', 82, 'aprobado',
                       '2026-01-01T00:00:00+00:00', 'revisión humana previa')"""
        )
        conn.execute("PRAGMA user_version = 4")
    init_db(settings)
    with db(settings) as conn:
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(evidence_records)")
        }
        assert {"auto_approved", "auto_rule"} <= columns
        row = conn.execute(
            "SELECT * FROM evidence_records WHERE document_id = 'doc_legacy'"
        ).fetchone()
        assert row is not None
        assert row["auto_approved"] == 0
        assert row["auto_rule"] == ""
        assert row["status"] == "aprobado"
        assert row["review_notes"] == "revisión humana previa"
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 6
