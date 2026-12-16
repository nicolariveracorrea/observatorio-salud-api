"""Pruebas del bot de evidencia, sin red ni llamadas reales a NVIDIA."""

from __future__ import annotations

import asyncio
import hashlib
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import bot as bot_module
from app.bot import backfill_finding_documents, fingerprint, run_bot
from app.config import Settings
from app.db import db
from app.main import create_app

ADMIN_EMAIL = "admin@test.local"
ADMIN_PASSWORD = "admin12345"
FAKE_KEY = "sk-test-SECRETO-NO-USAR"


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        data_dir=tmp_path / "data",
        admin_email=ADMIN_EMAIL,
        admin_password=ADMIN_PASSWORD,
        admin_name="Admin de prueba",
        bot_enabled=True,
        bot_autorun=False,
        evidence_autorun=False,
        nvidia_api_key=FAKE_KEY,
        nvidia_model="test/modelo",
        nvidia_fallback_model="test/respaldo",
        bot_max_items=8,
        bot_interval_minutes=5,
    )


@pytest.fixture()
def client(settings: Settings):
    app = create_app(settings)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def fake_sources(monkeypatch):
    def fake_pubmed(query: str, limit: int = 4, timeout: float = 20.0):
        del limit, timeout
        if "PM2.5" not in query and "machine learning" not in query:
            return []
        return [
            {
                "source": "pubmed",
                "source_id": "PMID-1",
                "title": "PM2.5 y mortalidad cardiovascular en Perú",
                "abstract": "Estudio ecológico en Lima. Se observó una asociación positiva.",
                "url": "https://pubmed.ncbi.nlm.nih.gov/1/",
                "doi": "10.1000/ABC",
                "published": "2026-01-02",
                "journal": "Revista de prueba",
            }
        ]

    def fake_news(query: str, limit: int = 3, timeout: float = 20.0):
        del query, limit, timeout
        return [
            {
                "source": "news",
                "source_id": "news-1",
                "title": "Nota sobre calidad del aire en Perú",
                "abstract": "Resumen periodístico de prueba.",
                "url": "https://example.com/nota-aire",
                "doi": "",
                "published": "2026-01-03",
                "journal": "Medio de prueba",
            }
        ]

    async def fake_summary(item, settings):
        del settings
        return {
            "title_es": item["title"],
            "summary": "Resumen automático de prueba para revisión humana.",
            "topic": "aire",
            "territory": "Perú",
            "evidence_type": "estudio" if item["source"] == "pubmed" else "noticia",
            "relevance": 81,
            "key_finding": "Hallazgo de prueba.",
            "caveat": "Caveat de prueba.",
            "model": "test/modelo",
            "generated_by": "nvidia",
            "raw_json": '{"test": true}',
        }

    monkeypatch.setattr(bot_module, "fetch_pubmed", fake_pubmed)
    monkeypatch.setattr(bot_module, "fetch_news", fake_news)
    monkeypatch.setattr(bot_module, "summarize_item", fake_summary)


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
        json={"email": email, "name": email.split("@")[0], "password": "clave12345", "role": role},
    )
    assert response.status_code == 201, response.text


def test_fingerprint_normalizes_doi_url_and_title():
    assert fingerprint(doi="10.1000/ABC") == fingerprint(doi="doi:10.1000/abc")
    assert fingerprint(url="HTTPS://Example.com/Nota/") == fingerprint(url="https://example.com/nota")
    assert fingerprint(title="PM2.5 y Salud  en Perú") == fingerprint(
        title=" pm2.5 y salud en peru "
    )
    assert fingerprint(doi="10.1/a") != fingerprint(title="PM2.5")


def test_bot_run_inserts_and_deduplicates(client: TestClient, settings: Settings, fake_sources):
    first = asyncio.run(run_bot(settings))
    assert first["status"] == "ok"
    assert first["found"] == 2
    assert first["new_count"] == 2

    headers = admin_headers(client)
    listed = client.get("/api/bot/findings", headers=headers)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["count"] == 2
    assert body["counts"] == {"nuevo": 0, "guardado": 2, "descartado": 0}
    assert all(item["summary_generated"] is True for item in body["items"])
    assert {item["source"] for item in body["items"]} == {"pubmed", "news"}

    second = asyncio.run(run_bot(settings))
    assert second["status"] == "ok"
    assert second["found"] == 2
    assert second["new_count"] == 0
    assert second["documents_saved"] == 0
    assert client.get("/api/bot/findings", headers=headers).json()["count"] == 2


def test_bot_status_list_patch_and_permissions(
    client: TestClient, settings: Settings, fake_sources
):
    asyncio.run(run_bot(settings))
    admin = admin_headers(client)
    create_user(client, admin, "lector@test.local", "lector")
    create_user(client, admin, "analista@test.local", "analista")
    lector = login(client, "lector@test.local", "clave12345")
    analista = login(client, "analista@test.local", "clave12345")

    status = client.get("/api/bot/status", headers=lector)
    assert status.status_code == 200, status.text
    status_body = status.json()
    assert status_body["enabled"] is True
    assert status_body["model"] == "test/modelo"
    assert status_body["running"] is False
    assert status_body["interval_minutes"] == 5
    assert status_body["interval_hours"] == pytest.approx(5 / 60, abs=0.001)
    assert status_body["counts"]["guardado"] == 2
    assert status_body["last_run"]["status"] == "ok"

    filtered = client.get(
        "/api/bot/findings", headers=lector, params={"status": "guardado", "search": "PM2.5"}
    )
    assert filtered.status_code == 200
    assert filtered.json()["count"] == 1

    denied_patch = client.patch(
        "/api/bot/findings/find_x", headers=lector, json={"status": "guardado"}
    )
    assert denied_patch.status_code == 403
    denied_run = client.post("/api/bot/run", headers=lector)
    assert denied_run.status_code == 403

    finding_id = client.get("/api/bot/findings", headers=admin).json()["items"][0]["id"]
    invalid = client.patch(
        f"/api/bot/findings/{finding_id}", headers=analista, json={"status": "otro"}
    )
    assert invalid.status_code == 422
    missing = client.patch(
        "/api/bot/findings/find_no_existe",
        headers=analista,
        json={"status": "guardado"},
    )
    assert missing.status_code == 404

    changed = client.patch(
        f"/api/bot/findings/{finding_id}", headers=analista, json={"status": "descartado"}
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["status"] == "descartado"
    assert changed.json()["updated_at"]
    assert client.get("/api/bot/status", headers=lector).json()["counts"]["guardado"] == 1

    audit = client.get("/api/audit", headers=admin)
    actions = {item["action"] for item in audit.json()["items"]}
    assert "bot.run" in actions
    assert "bot.finding.update" in actions


def test_run_endpoint_returns_202_and_conflicts(
    client: TestClient, monkeypatch
):
    async def slow_run(settings, run_id=None):
        del settings, run_id
        await asyncio.sleep(0.8)
        return {"status": "ok"}

    monkeypatch.setattr(bot_module, "run_bot", slow_run)
    headers = admin_headers(client)

    first = client.post("/api/bot/run", headers=headers)
    assert first.status_code == 202, first.text
    assert first.json()["status"] == "running"
    second = client.post("/api/bot/run", headers=headers)
    assert second.status_code == 409
    deadline = time.time() + 3
    while time.time() < deadline:
        if client.get("/api/bot/status", headers=headers).json()["running"] is False:
            break
        time.sleep(0.05)
    assert client.get("/api/bot/status", headers=headers).json()["running"] is False


def test_disabled_bot_does_not_touch_network(client: TestClient, settings: Settings, monkeypatch):
    disabled = Settings(
        env="test",
        data_dir=settings.data_dir.parent / "disabled",
        admin_email=ADMIN_EMAIL,
        admin_password=ADMIN_PASSWORD,
        bot_enabled=False,
        bot_autorun=False,
        nvidia_api_key=FAKE_KEY,
    )

    def boom(*args, **kwargs):
        raise AssertionError("No se debe llamar a la red con el bot desactivado")

    monkeypatch.setattr(bot_module, "fetch_pubmed", boom)
    monkeypatch.setattr(bot_module, "fetch_news", boom)
    result = asyncio.run(run_bot(disabled))
    assert result["status"] == "ok"
    assert result["found"] == 0
    assert result["new_count"] == 0


def test_bot_autosaves_documents_and_is_idempotent(
    client: TestClient, settings: Settings, fake_sources
):
    first = asyncio.run(run_bot(settings))
    assert first["status"] == "ok"
    assert first["new_count"] == 2
    assert first["documents_saved"] == 2

    with db(settings) as conn:
        docs = conn.execute("SELECT * FROM documents ORDER BY title").fetchall()
        statuses = {
            row["status"] for row in conn.execute("SELECT status FROM bot_findings").fetchall()
        }
        queued = conn.execute(
            """SELECT COUNT(*) AS n FROM evidence_document_state
               WHERE status = 'pendiente' AND needs_extraction = 1"""
        ).fetchone()["n"]
    assert len(docs) == 2
    assert statuses == {"guardado"}
    # Cada hallazgo guardado por el bot queda marcado para extracción automática.
    assert queued == 2
    for doc in docs:
        assert doc["title"].startswith("Radar: ")
        assert doc["authors"] == "Radar del bot · PubMed/Google News"
        assert "revisión humana" in doc["notes"]
        assert "no entrena el modelo" in doc["notes"]
        assert doc["filename"].startswith("radar-bot-")
        assert doc["filename"].endswith(".md")
        raw = (settings.storage_dir / doc["storage_name"]).read_bytes()
        assert raw.startswith(b"# Radar:")
        assert hashlib.sha256(raw).hexdigest() == doc["sha256"]
        assert doc["size"] == len(raw)

    second = asyncio.run(run_bot(settings))
    assert second["status"] == "ok"
    assert second["new_count"] == 0
    assert second["documents_saved"] == 0
    with db(settings) as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM documents").fetchone()["n"] == 2

    # El volcado de arranque también es idempotente por SHA-256.
    with db(settings) as conn:
        conn.execute(
            "UPDATE bot_findings SET status = 'nuevo' WHERE id = (SELECT id FROM bot_findings LIMIT 1)"
        )
    assert backfill_finding_documents(settings) == 1
    with db(settings) as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM documents").fetchone()["n"] == 2
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM bot_findings WHERE status = 'nuevo'"
            ).fetchone()["n"]
            == 0
        )


def test_settings_repr_hides_secrets(settings: Settings):
    text = repr(settings)
    assert FAKE_KEY not in text
    assert "OBS_NVIDIA_API_KEY" not in text


def test_meta_and_status_do_not_leak_the_api_key(client: TestClient):
    headers = admin_headers(client)
    for path in ("/api/meta", "/api/stats", "/api/bot/status", "/api/bot/findings"):
        response = client.get(path, headers=headers)
        assert response.status_code == 200, response.text
        assert FAKE_KEY not in response.text
