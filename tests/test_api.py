"""Pruebas de integración de la API con una base temporal."""

from __future__ import annotations

import io
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

ADMIN_EMAIL = "admin@test.local"
ADMIN_PASSWORD = "admin12345"


@pytest.fixture()
def client(tmp_path: Path):
    settings = Settings(
        env="test",
        data_dir=tmp_path / "data",
        admin_email=ADMIN_EMAIL,
        admin_password=ADMIN_PASSWORD,
        admin_name="Admin de prueba",
        model_fast=True,
        model_autotrain=False,
        model_evidence=False,
        evidence_autorun=False,
        bot_autorun=False,
    )
    app = create_app(settings)
    with TestClient(app) as test_client:
        yield test_client


def login(client: TestClient, email: str, password: str = ADMIN_PASSWORD):
    response = client.post("/api/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    body = response.json()
    return {"Authorization": f"Bearer {body['token']}"}


def admin_headers(client: TestClient):
    return login(client, ADMIN_EMAIL)


def test_health_and_login(client: TestClient):
    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    bad = client.post("/api/auth/login", json={"email": ADMIN_EMAIL, "password": "incorrecta"})
    assert bad.status_code == 401

    headers = admin_headers(client)
    me = client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["role"] == "admin"

    home = client.get("/")
    assert home.status_code == 200
    assert "Observatorio" in home.text


def test_meta_stats_and_model(client: TestClient):
    headers = admin_headers(client)
    meta = client.get("/api/meta", headers=headers)
    assert meta.status_code == 200
    body = meta.json()
    assert len(body["departments"]) == 25
    assert len(body["indicators"]) == 7

    stats = client.get("/api/stats", headers=headers)
    assert stats.status_code == 200
    assert stats.json()["counts"]["users"] == 1

    model = client.get("/api/model/status", headers=headers)
    assert model.status_code == 200
    payload = model.json()
    assert payload["available"] is True
    assert payload["summary"]["n_train"] == 1175
    assert payload["summary"]["classification"][0]["auc"] == 0.915


def test_roles_and_user_management(client: TestClient):
    headers = admin_headers(client)

    created = client.post(
        "/api/users",
        headers=headers,
        json={
            "email": "lector@test.local",
            "name": "Lector",
            "password": "lector12345",
            "role": "lector",
        },
    )
    assert created.status_code == 201, created.text
    lector_id = created.json()["id"]

    lector_headers = login(client, "lector@test.local", "lector12345")
    assert client.get("/api/datasets", headers=lector_headers).status_code == 200
    assert client.get("/api/users", headers=lector_headers).status_code == 403

    csv_file = (
        "Departamento,Anio,Mes,Indicador,Valor,Fuente\n"
        "Loreto,2026,1,Mortalidad,12.3,Prueba\n"
    )
    denied = client.post(
        "/api/datasets",
        headers=lector_headers,
        data={"name": "No permitido", "year": "2026", "source": "Prueba"},
        files={"file": ("datos.csv", csv_file.encode(), "text/csv")},
    )
    assert denied.status_code == 403

    changed = client.patch(
        f"/api/users/{lector_id}",
        headers=headers,
        json={"role": "analista", "name": "Analista"},
    )
    assert changed.status_code == 200
    assert changed.json()["role"] == "analista"
    assert changed.json()["email"] == "lector@test.local"

    deactivated = client.patch(
        f"/api/users/{lector_id}",
        headers=headers,
        json={"active": False},
    )
    assert deactivated.status_code == 200
    assert deactivated.json()["active"] is False
    assert client.get("/api/auth/me", headers=lector_headers).status_code == 401


def test_dataset_upload_validation_and_publish(client: TestClient):
    headers = admin_headers(client)
    csv_file = (
        "Departamento,Anio,Mes,Indicador,Valor,Fuente\n"
        "Loreto,2026,1,Mortalidad,12.3,Prueba\n"
        "Piura,2026,1,Pobreza,34.5,INEI\n"
        "No existe,2026,1,Mortalidad,9.9,Prueba\n"
        "Loreto,2026,1,Mortalidad,no-numerico,Prueba\n"
    )
    response = client.post(
        "/api/datasets",
        headers=headers,
        data={
            "name": "Carga de prueba 2026",
            "description": "Dos filas válidas y dos errores",
            "year": "2026",
            "source": "Prueba automatizada",
        },
        files={"file": ("datos.csv", csv_file.encode(), "text/csv")},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["valid_rows"] == 2
    assert len(body["errors"]) == 2
    assert body["dataset"]["status"] == "validado"
    dataset_id = body["dataset"]["id"]

    detail = client.get(f"/api/datasets/{dataset_id}", headers=headers)
    assert detail.status_code == 200
    detail_body = detail.json()
    assert detail_body["observations_total"] == 2
    assert len(detail_body["errors"]) == 2

    published = client.post(f"/api/datasets/{dataset_id}/publish", headers=headers)
    assert published.status_code == 200
    assert published.json()["status"] == "publicado"
    assert published.json()["published_at"]

    listed = client.get("/api/datasets", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["count"] == 1

    observations = client.get(f"/api/datasets/{dataset_id}/observations", headers=headers)
    assert observations.status_code == 200
    assert observations.json()["items"][0]["department"] in {"Loreto", "Piura"}


def test_documents_and_audit(client: TestClient):
    headers = admin_headers(client)
    pdf = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
    uploaded = client.post(
        "/api/documents",
        headers=headers,
        data={
            "title": "Paper de prueba",
            "authors": "Equipo",
            "year": "2026",
            "territory": "Loreto",
            "topic": "Vigilancia epidemiológica",
            "notes": "Documento de prueba",
        },
        files={"file": ("paper.pdf", io.BytesIO(pdf), "application/pdf")},
    )
    assert uploaded.status_code == 201, uploaded.text
    doc = uploaded.json()
    assert doc["title"] == "Paper de prueba"
    assert doc["size"] == len(pdf)

    listed = client.get("/api/documents", headers=headers, params={"search": "Paper"})
    assert listed.status_code == 200
    assert listed.json()["count"] == 1

    download = client.get(f"/api/documents/{doc['id']}/download", headers=headers)
    assert download.status_code == 200
    assert download.content == pdf

    audit = client.get("/api/audit", headers=headers)
    assert audit.status_code == 200
    actions = {item["action"] for item in audit.json()["items"]}
    assert "document.upload" in actions

    deleted = client.delete(f"/api/documents/{doc['id']}", headers=headers)
    assert deleted.status_code == 200
    assert client.get("/api/documents", headers=headers).json()["count"] == 0


def test_password_change_invalidates_session(client: TestClient):
    headers = admin_headers(client)
    changed = client.post(
        "/api/auth/change-password",
        headers=headers,
        json={"current_password": ADMIN_PASSWORD, "new_password": "nuevaClave123"},
    )
    assert changed.status_code == 200
    assert client.get("/api/auth/me", headers=headers).status_code == 401
    new_headers = login(client, ADMIN_EMAIL, "nuevaClave123")
    assert client.get("/api/auth/me", headers=new_headers).status_code == 200


def test_model_status_prefers_promoted_active_summary(client: TestClient):
    settings = client.app.state.settings
    active_path = Path(settings.model_active_summary_path)
    active_path.parent.mkdir(parents=True, exist_ok=True)
    active = {
        "version": "auto-promovido-prueba",
        "train_period": "2017-2020",
        "test_period": "2021-01 a 2022-12",
        "n_train": 1175,
        "n_test": 600,
        "promoted": 1,
        "promoted_at": "2026-12-12T00:00:00+00:00",
        "promotion_reason": "Promovido: prueba de ficha activa.",
        "persistence": {"auc": 0.915, "f1": 0.942, "r2": 0.579},
        "best_environmental": {"auc": 0.633, "r2": -0.603},
    }
    active_path.write_text(json.dumps(active), encoding="utf-8")

    headers = admin_headers(client)
    payload = client.get("/api/model/status", headers=headers).json()
    assert payload["available"] is True
    assert payload["source"].endswith("data/models/active_summary.json")
    assert payload["summary"]["version"] == "auto-promovido-prueba"
    assert payload["version"] == "auto-promovido-prueba"
    assert payload["promoted"] is True
    assert payload["promoted_at"] == "2026-12-12T00:00:00+00:00"
    assert payload["promotion_reason"] == "Promovido: prueba de ficha activa."


def test_model_training_creates_candidate(client: TestClient):
    headers = admin_headers(client)
    status = client.get("/api/model/status", headers=headers)
    assert status.status_code == 200
    training = status.json()["training"]
    assert training["available"] is True
    assert training["autotrain"] is False
    assert training["autopromote"] is True

    started = client.post("/api/model/train", headers=headers)
    assert started.status_code == 202, started.text
    run_id = started.json()["run_id"]
    assert run_id.startswith("mdl_")

    latest = None
    for _ in range(90):
        time.sleep(0.5)
        payload = client.get("/api/model/status", headers=headers).json()
        latest = payload["training"].get("latest")
        if latest and latest["status"] in ("ok", "error") and not payload["training"]["running"]:
            break
    assert latest is not None
    assert latest["status"] == "ok", latest.get("message")
    assert latest["auc_persistence"] == 0.915
    assert 0.50 < latest["auc_environmental"] < 0.70
    assert latest["r2_environmental"] < 0
    assert latest["summary"]["persistence"]["auc"] == 0.915
    assert latest["summary"]["best_environmental"]["classification_model"] in {
        "Logística ambiental", "Random Forest ambiental", "Gradient Boosting ambiental"
    }
    # Por defecto la evidencia documental está apagada y la corrida lo declara.
    assert latest["summary"]["evidence_used"] is False
    assert "OBS_MODEL_EVIDENCE=0" in latest["summary"]["evidence_reason"]
    assert latest["summary"]["evidence"]["used"] is False
    assert isinstance(latest["promoted"], bool)
    assert "promoted_at" in latest
    assert latest["promotion_reason"]

    runs = client.get("/api/model/runs", headers=headers)
    assert runs.status_code == 200
    first = runs.json()["items"][0]
    assert first["id"] == run_id
    assert isinstance(first["promoted"], bool)
    assert "promoted_at" in first
    assert "promotion_reason" in first

    audit = client.get("/api/audit", headers=headers)
    assert "model.train" in {item["action"] for item in audit.json()["items"]}
