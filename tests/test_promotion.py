"""Pruebas de la promoción automática con guardrails, sin entrenar modelos."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from app.config import Settings
from app.db import db, init_db, now_iso
from app.training import (
    PROMOTION_AUC_TOLERANCE,
    PROMOTION_ENV_AUC_MIN_GAIN,
    PROMOTION_F1_TOLERANCE,
    PROMOTION_R2_TOLERANCE,
    evaluate_promotion,
    promote_if_eligible,
    reconcile_model_promotion,
)

BASE_SUMMARY_PATH = (
    Path(__file__).resolve().parents[1] / "app" / "training" / "data" / "resumen_base.json"
)
ACTIVE_SUMMARY = json.loads(BASE_SUMMARY_PATH.read_text(encoding="utf-8"))


def candidate_summary() -> dict:
    return {
        "version": "auto-prueba-20261212-000000",
        "kind": "candidato_automatico",
        "generated_at": now_iso(),
        "trigger": "auto",
        "train_period": "2017-2020",
        "test_period": "2021-01 a 2022-12",
        "n_train": 1175,
        "n_test": 600,
        "depts_train": 25,
        "depts_test": 25,
        "persistence": {"auc": 0.915, "f1": 0.942, "r2": 0.579, "mae": 0.961},
        "best_environmental": {
            "regression_model": "Random Forest ambiental",
            "r2": -0.603,
            "mae": 1.879,
            "classification_model": "Random Forest ambiental",
            "auc": 0.633,
            "f1": 0.645,
        },
    }


def make_settings(tmp_path: Path, autopromote: bool = True) -> Settings:
    return Settings(
        env="test",
        data_dir=tmp_path / "data",
        model_summary_path=BASE_SUMMARY_PATH,
        model_autopromote=autopromote,
        model_autotrain=False,
        evidence_autorun=False,
        model_fast=True,
    )


def test_promotes_environmental_improvement_without_degrading_persistence(tmp_path: Path):
    settings = make_settings(tmp_path)
    candidate = candidate_summary()

    decision = evaluate_promotion(candidate, ACTIVE_SUMMARY)
    assert decision.promote is True, decision.reason
    assert all(decision.checks.values()), decision.checks
    assert "AUC ambiental 0,633" in decision.reason

    result = promote_if_eligible(settings, candidate)
    assert result["promoted"] is True
    assert result["promoted_at"]

    active_path = Path(settings.model_active_summary_path)
    assert active_path == settings.model_artifact_dir / "active_summary.json"
    saved = json.loads(active_path.read_text(encoding="utf-8"))
    assert saved["version"] == candidate["version"]
    assert saved["promoted"] == 1
    assert saved["promoted_at"] == result["promoted_at"]
    assert saved["previous_version"] == ACTIVE_SUMMARY["version"]
    assert saved["promotion_reason"] == decision.reason
    assert saved["promotion"]["checks"]["environmental_auc"] is True
    assert saved["promotion"]["thresholds"] == {
        "persistence_auc_tolerance": PROMOTION_AUC_TOLERANCE,
        "persistence_r2_tolerance": PROMOTION_R2_TOLERANCE,
        "persistence_f1_tolerance": PROMOTION_F1_TOLERANCE,
        "environmental_auc_min_gain": PROMOTION_ENV_AUC_MIN_GAIN,
    }


def test_does_not_promote_candidate_that_degrades_persistence(tmp_path: Path):
    settings = make_settings(tmp_path)
    candidate = candidate_summary()
    candidate["persistence"] = {"auc": 0.890, "f1": 0.900, "r2": 0.540, "mae": 1.2}
    candidate["best_environmental"]["auc"] = 0.700

    decision = evaluate_promotion(candidate, ACTIVE_SUMMARY)
    assert decision.promote is False
    assert "AUC de persistencia" in decision.reason
    assert "R² de persistencia" in decision.reason
    assert "F1 de persistencia" in decision.reason

    result = promote_if_eligible(settings, candidate)
    assert result["promoted"] is False
    assert result["promoted_at"] is None
    assert result["promotion_reason"].startswith("No promovido")
    assert not Path(settings.model_active_summary_path).exists()


def test_does_not_promote_without_environmental_improvement(tmp_path: Path):
    settings = make_settings(tmp_path)
    candidate = candidate_summary()
    candidate["best_environmental"]["auc"] = 0.630  # no supera 0,627 + 0,005

    decision = evaluate_promotion(candidate, ACTIVE_SUMMARY)
    assert decision.promote is False
    assert decision.checks["persistence_auc"] is True
    assert decision.checks["environmental_auc"] is False
    assert "mejor AUC ambiental" in decision.reason

    result = promote_if_eligible(settings, candidate)
    assert result["promoted"] is False
    assert not Path(settings.model_active_summary_path).exists()


def test_does_not_promote_without_temporal_validation(tmp_path: Path):
    settings = make_settings(tmp_path)
    candidate = candidate_summary()
    candidate.pop("test_period")

    decision = evaluate_promotion(candidate, ACTIVE_SUMMARY)
    assert decision.promote is False
    assert "validación temporal" in decision.reason

    result = promote_if_eligible(settings, candidate)
    assert result["promoted"] is False
    assert not Path(settings.model_active_summary_path).exists()


def test_autopromote_disabled_leaves_candidate_for_review(tmp_path: Path):
    settings = make_settings(tmp_path, autopromote=False)
    candidate = candidate_summary()

    result = promote_if_eligible(settings, candidate)
    assert result["promoted"] is False
    assert result["promoted_at"] is None
    assert "Promoción automática desactivada" in result["promotion_reason"]
    assert not Path(settings.model_active_summary_path).exists()


def test_init_db_adds_promotion_columns_to_existing_database(tmp_path: Path):
    settings = make_settings(tmp_path)
    settings.ensure_dirs()
    with sqlite3.connect(settings.db_path) as conn:
        conn.execute(
            "CREATE TABLE model_runs (id TEXT PRIMARY KEY, started_at TEXT, status TEXT)"
        )

    init_db(settings)
    with db(settings) as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(model_runs)")}
    assert {"promoted", "promoted_at", "promotion_reason"} <= columns


def test_reconcile_promotes_legacy_candidate_on_startup(tmp_path: Path):
    settings = make_settings(tmp_path)
    init_db(settings)
    candidate = candidate_summary()
    run_id = "mdl_promocion_prueba"
    stamp = now_iso()
    with db(settings) as conn:
        conn.execute(
            """INSERT INTO model_runs
               (id, trigger, status, started_at, finished_at, summary_json, created_at)
               VALUES (?, 'auto', 'ok', ?, ?, ?, ?)""",
            (run_id, stamp, stamp, json.dumps(candidate), stamp),
        )

    active_path = Path(settings.model_active_summary_path)
    assert not active_path.exists()

    result = reconcile_model_promotion(settings)
    assert result is not None
    assert result["promoted"] is True
    assert active_path.exists()

    with db(settings) as conn:
        row = conn.execute("SELECT * FROM model_runs WHERE id = ?", (run_id,)).fetchone()
        assert row["promoted"] == 1
        assert row["promoted_at"]
        assert row["promotion_reason"].startswith("Promovido")
        audit = conn.execute(
            "SELECT * FROM audit_log WHERE action = 'model.promote'"
        ).fetchone()
        assert audit is not None
        assert audit["user_id"] is None
        assert run_id == audit["entity_id"]

    # Un segundo arranque no re-evalúa ni reescribe la ficha activa.
    again = reconcile_model_promotion(settings)
    assert again is not None
    assert again["promoted"] is True


def test_reconcile_promotes_after_enabling_autopromote(tmp_path: Path):
    disabled = make_settings(tmp_path, autopromote=False)
    init_db(disabled)
    candidate = candidate_summary()
    stamp = now_iso()
    disabled_reason = (
        "Promoción automática desactivada (OBS_MODEL_AUTOPROMOTE=0). "
        "Candidato para revisión."
    )
    with db(disabled) as conn:
        conn.execute(
            """INSERT INTO model_runs
               (id, trigger, status, started_at, finished_at, summary_json,
                promotion_reason, created_at)
               VALUES ('mdl_legacy_sin_promover', 'auto', 'ok', ?, ?, ?, ?, ?)""",
            (stamp, stamp, json.dumps(candidate), disabled_reason, stamp),
        )

    assert reconcile_model_promotion(disabled) is None
    assert not Path(disabled.model_active_summary_path).exists()

    enabled = make_settings(tmp_path, autopromote=True)
    result = reconcile_model_promotion(enabled)
    assert result is not None
    assert result["promoted"] is True
    assert Path(enabled.model_active_summary_path).exists()
