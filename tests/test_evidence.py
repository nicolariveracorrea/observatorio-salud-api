"""Pruebas del pipeline de evidencia documental, sin red ni NVIDIA real."""

from __future__ import annotations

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
    normalize_record,
    parse_evidence_payload,
)
from app.main import create_app
from app.training import (
    EVIDENCE_MIN_RECORDS,
    EVIDENCE_MIN_TERRITORIES,
    build_evidence_feature,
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
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3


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
    } <= columns
    assert version == 3
