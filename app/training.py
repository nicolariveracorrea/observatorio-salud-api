"""Reentrenamiento automático con el panel estructurado validado.

Reglas de honestidad:
  - La base es el panel numérico (mortalidad, ambiente, pobreza y agua).
  - No usa papers crudos, noticias ni documentos sin revisar. Si
    ``OBS_MODEL_EVIDENCE=1``, solo añade ``evidence_score`` desde registros
    aprobados y con cobertura suficiente; si no, lo omite y lo declara.
  - Cada corrida es un candidato versionado. Si cumple guardrails explícitos,
    la ficha activa del backend y de la PWA se actualiza automáticamente; el
    dashboard estático y el índice público no se regeneran solos.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import Settings
from .db import db, init_db, now_iso
from .ingest import resolve_department

log = logging.getLogger("observatorio.training")

TRAINING_ROOT = Path(__file__).resolve().parent / "training"
TRAINING_DATA = TRAINING_ROOT / "data"
PANEL_PATH = TRAINING_DATA / "panel_modelo_ampliado.csv"
TRAIN_END = 2020
AUTORUN_INITIAL_DELAY = 60
AUTORUN_CHECK_SECONDS = 1800

# Guardrails de promoción automática. El candidato solo reemplaza la ficha
# activa si no degrada la persistencia y mejora el mejor AUC ambiental.
PROMOTION_AUC_TOLERANCE = 0.005
PROMOTION_R2_TOLERANCE = 0.01
PROMOTION_F1_TOLERANCE = 0.01
PROMOTION_ENV_AUC_MIN_GAIN = 0.005

# Umbrales mínimos para usar evidencia documental aprobada. No se rebajan
# automáticamente: si no se alcanzan, la corrida sigue sin ese feature.
EVIDENCE_MIN_RECORDS = 20
EVIDENCE_MIN_TERRITORIES = 10
DIRECTION_WEIGHT = {"aumenta": 1.0, "disminuye": -1.0, "sin_efecto": 0.0}

try:  # Dependencias pesadas: el backend debe seguir arrancando sin ellas.
    import joblib
    import numpy as np
    import pandas as pd
    from sklearn.ensemble import (
        GradientBoostingClassifier,
        GradientBoostingRegressor,
        RandomForestClassifier,
        RandomForestRegressor,
    )
    from sklearn.linear_model import LogisticRegression, Ridge
    from sklearn.metrics import (
        confusion_matrix,
        mean_absolute_error,
        mean_squared_error,
        r2_score,
        roc_auc_score,
    )
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    TRAINING_IMPORT_ERROR: str | None = None
except Exception as exc:  # noqa: BLE001 - se reporta en la UI, no se oculta
    joblib = np = pd = None  # type: ignore[assignment]
    GradientBoostingClassifier = GradientBoostingRegressor = None  # type: ignore[assignment]
    RandomForestClassifier = RandomForestRegressor = None  # type: ignore[assignment]
    LogisticRegression = Ridge = None  # type: ignore[assignment]
    confusion_matrix = mean_absolute_error = mean_squared_error = None  # type: ignore[assignment]
    r2_score = roc_auc_score = None  # type: ignore[assignment]
    make_pipeline = StandardScaler = None  # type: ignore[assignment]
    TRAINING_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"


def training_available() -> dict[str, Any]:
    return {
        "available": TRAINING_IMPORT_ERROR is None,
        "message": (
            "Pipeline de reentrenamiento listo."
            if TRAINING_IMPORT_ERROR is None
            else f"Faltan dependencias de entrenamiento: {TRAINING_IMPORT_ERROR}"
        ),
    }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _round(value: Any, digits: int = 3) -> Any:
    if value is None:
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return value


def _as_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fmt_metric(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{float(value):.3f}".replace(".", ",")


@dataclass(frozen=True)
class EvidenceFeature:
    """Resultado explícito de intentar construir el feature de evidencia."""

    enabled: bool
    used: bool
    reason: str
    scores: dict[tuple[int, int], float]
    available: frozenset[tuple[int, int]]
    approved_records: int = 0
    territories: int = 0
    directional_records: int = 0
    unresolved_territories: int = 0
    records_without_year: int = 0
    low_confidence_records: int = 0


def build_evidence_feature(settings: Settings) -> EvidenceFeature:
    """Construye ``evidence_score`` solo con evidencia aprobada.

    Fórmula por celda territorio-año:

        evidence_score = Σ(w_i · d_i) / Σ(w_i)

    donde ``w_i = confianza_i / 100`` (0-1) y ``d_i`` es +1 para "aumenta",
    -1 para "disminuye" y 0 para "sin_efecto". Solo cuentan registros con
    estado ``aprobado``, territorio peruano resoluble y año. Los registros
    "mixto"/"no_especificado", sin año, sin territorio resoluble o con
    confianza 0 no aportan al puntaje ni a la cobertura de territorios; se
    informan en el resumen. No se
    imputa dirección ni se inventan observaciones: las celdas sin evidencia
    quedan marcadas con ``evidence_available = 0`` y el valor neutro 0,0 de
    la escala (nunca un valor observado simulado).
    """
    if not settings.model_evidence:
        return EvidenceFeature(
            enabled=False,
            used=False,
            reason=(
                "OBS_MODEL_EVIDENCE=0: la corrida no usa evidencia documental. "
                "El panel estructurado sigue siendo la única entrada."
            ),
            scores={},
            available=frozenset(),
        )

    init_db(settings)
    with db(settings) as conn:
        rows = conn.execute(
            """SELECT territory, year, effect_direction, confidence
               FROM evidence_records WHERE status = 'aprobado'"""
        ).fetchall()

    approved = len(rows)
    # Los registros auto-aprobados tienen status='aprobado' y entran al feature
    # exactamente igual que los aprobados manualmente; no se inventa nada.
    territories: set[str] = set()
    unresolved = 0
    without_year = 0
    low_confidence = 0
    directional = 0
    weighted_sum: dict[tuple[int, int], float] = {}
    weight_total: dict[tuple[int, int], float] = {}
    for row in rows:
        code = resolve_department(row["territory"])
        if not code:
            unresolved += 1
            continue
        if row["year"] is None:
            without_year += 1
            continue
        direction = DIRECTION_WEIGHT.get(str(row["effect_direction"]))
        if direction is None:
            continue
        weight = max(0, min(100, int(row["confidence"] or 0))) / 100.0
        if weight <= 0:
            low_confidence += 1
            continue
        # Cobertura efectiva: solo territorios con un registro utilizable.
        territories.add(code)
        key = (int(code), int(row["year"]))
        weighted_sum[key] = weighted_sum.get(key, 0.0) + weight * direction
        weight_total[key] = weight_total.get(key, 0.0) + weight
        directional += 1

    if approved < EVIDENCE_MIN_RECORDS:
        return EvidenceFeature(
            enabled=True,
            used=False,
            reason=(
                f"Evidencia insuficiente: {approved} registro(s) aprobado(s); "
                f"se requieren al menos {EVIDENCE_MIN_RECORDS}."
            ),
            scores={},
            available=frozenset(),
            approved_records=approved,
            territories=len(territories),
            directional_records=directional,
            unresolved_territories=unresolved,
            records_without_year=without_year,
            low_confidence_records=low_confidence,
        )
    if len(territories) < EVIDENCE_MIN_TERRITORIES:
        return EvidenceFeature(
            enabled=True,
            used=False,
            reason=(
                f"Cobertura insuficiente: {len(territories)} territorio(s) con evidencia "
                f"aprobada; se requieren al menos {EVIDENCE_MIN_TERRITORIES}."
            ),
            scores={},
            available=frozenset(),
            approved_records=approved,
            territories=len(territories),
            directional_records=directional,
            unresolved_territories=unresolved,
            records_without_year=without_year,
            low_confidence_records=low_confidence,
        )
    if not weight_total:
        return EvidenceFeature(
            enabled=True,
            used=False,
            reason=(
                "No hay registros aprobados con territorio, año, dirección y "
                "confianza mayores que cero para calcular evidence_score."
            ),
            scores={},
            available=frozenset(),
            approved_records=approved,
            territories=len(territories),
            directional_records=directional,
            unresolved_territories=unresolved,
            records_without_year=without_year,
            low_confidence_records=low_confidence,
        )

    scores = {
        key: round(weighted_sum[key] / total, 6)
        for key, total in weight_total.items()
        if total > 0
    }
    return EvidenceFeature(
        enabled=True,
        used=True,
        reason=(
            f"Evidencia aprobada utilizada: {approved} registro(s), "
            f"{len(territories)} territorio(s), {len(scores)} celda(s) territorio-año."
        ),
        scores=scores,
        available=frozenset(scores),
        approved_records=approved,
        territories=len(territories),
        directional_records=directional,
        unresolved_territories=unresolved,
        records_without_year=without_year,
        low_confidence_records=low_confidence,
    )


def evidence_progress(settings: Settings) -> dict[str, Any]:
    """Progreso actual de evidencia aprobada frente a los umbrales del modelo.

    Usa exactamente los mismos criterios que ``build_evidence_feature`` para
    contar territorios utilizables, pero sin construir el feature ni cambiar
    la decisión de una corrida ya guardada.
    """
    init_db(settings)
    with db(settings) as conn:
        rows = conn.execute(
            """SELECT territory, year, effect_direction, confidence,
                      COALESCE(auto_approved, 0) AS auto_approved
               FROM evidence_records WHERE status = 'aprobado'"""
        ).fetchall()
    approved = len(rows)
    auto_approved = sum(1 for row in rows if int(row["auto_approved"] or 0) == 1)
    territories: set[str] = set()
    directional = 0
    for row in rows:
        code = resolve_department(row["territory"])
        if not code or row["year"] is None:
            continue
        if DIRECTION_WEIGHT.get(str(row["effect_direction"])) is None:
            continue
        weight = max(0, min(100, int(row["confidence"] or 0))) / 100.0
        if weight <= 0:
            continue
        territories.add(code)
        directional += 1
    meets = approved >= EVIDENCE_MIN_RECORDS and len(territories) >= EVIDENCE_MIN_TERRITORIES
    if not settings.model_evidence:
        reason = "OBS_MODEL_EVIDENCE=0: el feature de evidencia está deshabilitado."
    elif not meets:
        missing = []
        if approved < EVIDENCE_MIN_RECORDS:
            missing.append(
                f"faltan {EVIDENCE_MIN_RECORDS - approved} registro(s) aprobado(s)"
            )
        if len(territories) < EVIDENCE_MIN_TERRITORIES:
            missing.append(
                f"faltan {EVIDENCE_MIN_TERRITORIES - len(territories)} territorio(s) con evidencia utilizable"
            )
        reason = "Umbrales no alcanzados: " + " y ".join(missing) + "."
    else:
        reason = (
            "Umbrales alcanzados: la próxima corrida puede usar evidence_score "
            "si la evidencia cae en el panel."
        )
    return {
        "enabled": bool(settings.model_evidence),
        "approved_records": approved,
        "auto_approved_records": auto_approved,
        "manual_approved_records": max(0, approved - auto_approved),
        "auto_approve_enabled": bool(settings.evidence_auto_approve),
        "auto_approve_min_confidence": int(
            settings.evidence_auto_approve_min_confidence
        ),
        "required_records": EVIDENCE_MIN_RECORDS,
        "records_remaining": max(0, EVIDENCE_MIN_RECORDS - approved),
        "territories": len(territories),
        "required_territories": EVIDENCE_MIN_TERRITORIES,
        "territories_remaining": max(0, EVIDENCE_MIN_TERRITORIES - len(territories)),
        "directional_records": directional,
        "meets_thresholds": meets,
        "reason": reason,
    }


def evidence_summary(feature: EvidenceFeature) -> dict[str, Any]:
    """Bloque auditable que se guarda en ``summary_json`` de cada corrida."""
    return {
        "enabled": feature.enabled,
        "used": feature.used,
        "reason": feature.reason,
        "approved_records": feature.approved_records,
        "territories": feature.territories,
        "directional_records": feature.directional_records,
        "unresolved_territories": feature.unresolved_territories,
        "records_without_year": feature.records_without_year,
        "low_confidence_records": feature.low_confidence_records,
        "cells": len(feature.scores),
        "features": ["evidence_score", "evidence_available"] if feature.used else [],
        "source": "evidence_records.status='aprobado'",
        "thresholds": {
            "min_records": EVIDENCE_MIN_RECORDS,
            "min_territories": EVIDENCE_MIN_TERRITORIES,
        },
        "formula": (
            "evidence_score = Σ(confianza_i/100 × dirección_i) / Σ(confianza_i/100); "
            "aumenta=+1, disminuye=-1, sin_efecto=0. Solo evidencia aprobada con "
            "territorio peruano y año."
        ),
        "missing_policy": (
            "Las celdas territorio-año sin evidencia se codifican con 0,0 (punto neutro "
            "declarado de la escala) y evidence_available=0. No se infiere dirección ni "
            "se imputa un valor observado."
        ),
    }


def summary_metrics(summary: dict[str, Any] | None) -> dict[str, float | None]:
    """Extrae las métricas comparables de un resumen, sea el base o un candidato.

    El resumen base histórico guarda las métricas en listas
    ``regression``/``classification``; las corridas nuevas agregan los bloques
    ``persistence`` y ``best_environmental``. Aquí se aceptan ambos formatos.
    """
    metrics: dict[str, float | None] = {
        "persistence_auc": None,
        "persistence_f1": None,
        "persistence_r2": None,
        "environmental_auc": None,
        "environmental_r2": None,
    }
    if not isinstance(summary, dict):
        return metrics

    persistence = summary.get("persistence")
    if isinstance(persistence, dict):
        metrics["persistence_auc"] = _as_float(persistence.get("auc"))
        metrics["persistence_f1"] = _as_float(persistence.get("f1"))
        metrics["persistence_r2"] = _as_float(persistence.get("r2"))

    best = summary.get("best_environmental")
    if isinstance(best, dict):
        metrics["environmental_auc"] = _as_float(best.get("auc"))
        metrics["environmental_r2"] = _as_float(best.get("r2"))

    classification = summary.get("classification")
    if isinstance(classification, list):
        for row in classification:
            if not isinstance(row, dict):
                continue
            model_id = str(row.get("model_id", "")).strip().lower()
            if model_id.startswith("persistencia"):
                if metrics["persistence_auc"] is None:
                    metrics["persistence_auc"] = _as_float(row.get("auc"))
                if metrics["persistence_f1"] is None:
                    metrics["persistence_f1"] = _as_float(row.get("f1"))
                break
        if metrics["environmental_auc"] is None:
            env_auc = [
                value
                for row in classification
                if isinstance(row, dict)
                and "persistencia" not in str(row.get("model_id", "")).lower()
                for value in [_as_float(row.get("auc"))]
                if value is not None
            ]
            if env_auc:
                metrics["environmental_auc"] = max(env_auc)

    regression = summary.get("regression")
    if isinstance(regression, list):
        for row in regression:
            if not isinstance(row, dict):
                continue
            if str(row.get("model_id", "")).strip().lower().startswith("persistencia"):
                if metrics["persistence_r2"] is None:
                    metrics["persistence_r2"] = _as_float(row.get("r2"))
                break
        if metrics["environmental_r2"] is None:
            env_r2 = [
                value
                for row in regression
                if isinstance(row, dict)
                and "persistencia" not in str(row.get("model_id", "")).lower()
                for value in [_as_float(row.get("r2"))]
                if value is not None
            ]
            if env_r2:
                metrics["environmental_r2"] = max(env_r2)
    return metrics


def has_temporal_validation(summary: dict[str, Any] | None) -> bool:
    """True solo si el resumen declara periodos y tamaños de train/test."""
    if not isinstance(summary, dict):
        return False
    train_period = str(summary.get("train_period") or "").strip()
    test_period = str(summary.get("test_period") or "").strip()
    n_train = _as_float(summary.get("n_train"))
    n_test = _as_float(summary.get("n_test"))
    return bool(
        train_period
        and test_period
        and n_train is not None
        and n_train > 0
        and n_test is not None
        and n_test > 0
    )


@dataclass(frozen=True)
class PromotionDecision:
    """Resultado explícito de comparar un candidato con la ficha activa."""

    promote: bool
    reason: str
    candidate: dict[str, float | None]
    active: dict[str, float | None]
    checks: dict[str, bool]


def evaluate_promotion(
    candidate: dict[str, Any] | None,
    active: dict[str, Any] | None,
) -> PromotionDecision:
    """Aplica los guardrails sin escribir nada.

    - No promueve si falta validación temporal o alguna métrica.
    - No degrada persistencia: AUC ≥ activo − 0,005; R² ≥ activo − 0,01;
      F1 ≥ activo − 0,01.
    - Solo promueve si el mejor AUC ambiental supera al activo por más de 0,005.
    """
    candidate_metrics = summary_metrics(candidate)
    active_metrics = summary_metrics(active)
    checks = {
        "temporal_validation": False,
        "persistence_auc": False,
        "persistence_r2": False,
        "persistence_f1": False,
        "environmental_auc": False,
    }

    if not has_temporal_validation(candidate):
        return PromotionDecision(
            False,
            "No promovido: el candidato no declara validación temporal completa "
            "(periodos de train/test y tamaños de cohorte).",
            candidate_metrics,
            active_metrics,
            checks,
        )
    if not has_temporal_validation(active):
        return PromotionDecision(
            False,
            "No promovido: la ficha activa no declara validación temporal completa.",
            candidate_metrics,
            active_metrics,
            checks,
        )

    required = {
        "persistence_auc": "AUC de persistencia",
        "persistence_r2": "R² de persistencia",
        "persistence_f1": "F1 de persistencia",
        "environmental_auc": "mejor AUC ambiental",
    }
    missing = [label for key, label in required.items() if candidate_metrics[key] is None]
    missing += [
        f"{label} del activo"
        for key, label in required.items()
        if active_metrics[key] is None
    ]
    if missing:
        return PromotionDecision(
            False,
            "No promovido: faltan métricas obligatorias ("
            + ", ".join(missing)
            + ").",
            candidate_metrics,
            active_metrics,
            checks,
        )

    checks["temporal_validation"] = True
    checks["persistence_auc"] = (
        candidate_metrics["persistence_auc"]
        >= active_metrics["persistence_auc"] - PROMOTION_AUC_TOLERANCE
    )
    checks["persistence_r2"] = (
        candidate_metrics["persistence_r2"]
        >= active_metrics["persistence_r2"] - PROMOTION_R2_TOLERANCE
    )
    checks["persistence_f1"] = (
        candidate_metrics["persistence_f1"]
        >= active_metrics["persistence_f1"] - PROMOTION_F1_TOLERANCE
    )
    checks["environmental_auc"] = (
        candidate_metrics["environmental_auc"]
        > active_metrics["environmental_auc"] + PROMOTION_ENV_AUC_MIN_GAIN
    )

    failures: list[str] = []
    if not checks["persistence_auc"]:
        failures.append(
            f"AUC de persistencia {_fmt_metric(candidate_metrics['persistence_auc'])} "
            f"< {_fmt_metric(active_metrics['persistence_auc'])} − 0,005"
        )
    if not checks["persistence_r2"]:
        failures.append(
            f"R² de persistencia {_fmt_metric(candidate_metrics['persistence_r2'])} "
            f"< {_fmt_metric(active_metrics['persistence_r2'])} − 0,01"
        )
    if not checks["persistence_f1"]:
        failures.append(
            f"F1 de persistencia {_fmt_metric(candidate_metrics['persistence_f1'])} "
            f"< {_fmt_metric(active_metrics['persistence_f1'])} − 0,01"
        )
    if not checks["environmental_auc"]:
        failures.append(
            f"mejor AUC ambiental {_fmt_metric(candidate_metrics['environmental_auc'])} "
            f"no supera {_fmt_metric(active_metrics['environmental_auc'])} + 0,005"
        )
    if failures:
        return PromotionDecision(
            False,
            "No promovido: " + "; ".join(failures) + ".",
            candidate_metrics,
            active_metrics,
            checks,
        )

    reason = (
        "Promovido: persistencia sin degradación "
        f"(AUC {_fmt_metric(candidate_metrics['persistence_auc'])}, "
        f"F1 {_fmt_metric(candidate_metrics['persistence_f1'])}, "
        f"R² {_fmt_metric(candidate_metrics['persistence_r2'])}) y mejor AUC "
        f"ambiental {_fmt_metric(candidate_metrics['environmental_auc'])} > "
        f"{_fmt_metric(active_metrics['environmental_auc'])} + 0,005."
    )
    return PromotionDecision(True, reason, candidate_metrics, active_metrics, checks)


def load_active_summary(settings: Settings) -> tuple[dict[str, Any] | None, Path | None]:
    """Devuelve la ficha activa: primero la promovida, luego el resumen base."""
    paths: list[Path] = []
    if settings.model_active_summary_path:
        paths.append(Path(settings.model_active_summary_path))
    if settings.model_summary_path:
        paths.append(Path(settings.model_summary_path))
    for path in paths:
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("No se pudo leer el resumen del modelo en %s", path)
            continue
        if isinstance(data, dict):
            return data, path
    return None, None


def _write_active_summary(settings: Settings, summary: dict[str, Any]) -> Path:
    path = Path(settings.model_active_summary_path)  # type: ignore[arg-type]
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        temporary.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temporary.replace(path)
    finally:
        with suppress(OSError):
            if temporary.exists():
                temporary.unlink()
    return path


def _audit_promotion(conn: Any, run_id: str, detail: str) -> None:
    """Registra la promoción automática sin atribuirla a un usuario humano."""
    conn.execute(
        """INSERT INTO audit_log (user_id, action, entity, entity_id, detail, ip, created_at)
           VALUES (NULL, 'model.promote', 'modelo', ?, ?, '', ?)""",
        (run_id, detail[:1000], now_iso()),
    )


def promote_if_eligible(
    settings: Settings,
    summary: dict[str, Any],
) -> dict[str, Any]:
    """Evalúa y, si corresponde, escribe la ficha activa.

    No toca la base de datos: el llamador registra ``promoted``,
    ``promoted_at`` y ``promotion_reason`` en la corrida y audita el evento.
    """
    if not settings.model_autopromote:
        return {
            "promoted": False,
            "promoted_at": None,
            "promotion_reason": (
                "Promoción automática desactivada (OBS_MODEL_AUTOPROMOTE=0). "
                "Candidato para revisión."
            ),
        }

    active, _active_path = load_active_summary(settings)
    if active is None:
        return {
            "promoted": False,
            "promoted_at": None,
            "promotion_reason": "No promovido: no hay una ficha activa legible para comparar.",
        }

    decision = evaluate_promotion(summary, active)
    if not decision.promote:
        return {
            "promoted": False,
            "promoted_at": None,
            "promotion_reason": decision.reason,
        }

    stamp = now_iso()
    previous_version = active.get("version")
    active_payload = dict(summary)
    active_payload.update(
        {
            "promoted": 1,
            "promoted_at": stamp,
            "promoted_version": summary.get("version"),
            "promotion_reason": decision.reason,
            "previous_version": previous_version,
            "active_summary_written_at": stamp,
            "promotion": {
                "promoted": True,
                "promoted_at": stamp,
                "version": summary.get("version"),
                "previous_version": previous_version,
                "reason": decision.reason,
                "candidate_metrics": decision.candidate,
                "active_metrics": decision.active,
                "checks": decision.checks,
                "thresholds": {
                    "persistence_auc_tolerance": PROMOTION_AUC_TOLERANCE,
                    "persistence_r2_tolerance": PROMOTION_R2_TOLERANCE,
                    "persistence_f1_tolerance": PROMOTION_F1_TOLERANCE,
                    "environmental_auc_min_gain": PROMOTION_ENV_AUC_MIN_GAIN,
                },
            },
        }
    )
    try:
        _write_active_summary(settings, active_payload)
    except OSError as exc:
        log.exception("No se pudo escribir la ficha activa del modelo")
        return {
            "promoted": False,
            "promoted_at": None,
            "promotion_reason": (
                "No promovido: no se pudo escribir la ficha activa "
                f"({type(exc).__name__})."
            ),
        }
    log.info("Modelo promovido automáticamente: %s", summary.get("version"))
    return {
        "promoted": True,
        "promoted_at": stamp,
        "promotion_reason": decision.reason,
        "active_summary": active_payload,
    }


def _metrics_reg(y_true: Any, y_pred: Any) -> dict[str, Any]:
    if len(y_true) == 0:
        return {"n": 0, "mae": None, "rmse": None, "r2": None, "bias": None}
    return {
        "n": int(len(y_true)),
        "mae": _round(mean_absolute_error(y_true, y_pred)),
        "rmse": _round(mean_squared_error(y_true, y_pred) ** 0.5),
        "r2": _round(r2_score(y_true, y_pred)) if np.var(y_true) > 0 else None,
        "bias": _round(np.mean(np.asarray(y_pred, dtype=float) - np.asarray(y_true, dtype=float))),
    }


def _metrics_clf(y_true: Any, score: Any, threshold: float) -> dict[str, Any]:
    y = np.asarray(y_true, dtype=int)
    score = np.asarray(score, dtype=float)
    pred = (score >= threshold).astype(int)
    tn, fp, fn, tp = confusion_matrix(y, pred, labels=[0, 1]).ravel()
    n = int(len(y))
    events = int((y == 1).sum())
    sensitivity = tp / (tp + fn) if (tp + fn) else None
    ppv = tp / (tp + fp) if (tp + fp) else None
    f1 = 2 * tp / (2 * tp + fp + fn) if (2 * tp + fp + fn) else None
    auc = float(roc_auc_score(y, score)) if len(np.unique(y)) == 2 else None
    return {
        "n": n,
        "events": events,
        "alerts": int((pred == 1).sum()),
        "prevalence": _round(events / n if n else None, 4),
        "sensitivity": _round(sensitivity),
        "ppv": _round(ppv),
        "f1": _round(f1),
        "auc": _round(auc),
        "threshold": _round(threshold, 4),
    }


def _prepare_panel() -> Any:
    df = pd.read_csv(PANEL_PATH)
    df = df.sort_values(["UBIGEO", "Anio", "Mes"]).reset_index(drop=True)
    grouped = df.groupby("UBIGEO", sort=False)
    df["mort_lag1"] = grouped["Mortalidad_tasa_10000"].shift(1)
    df["pm25_lag1"] = grouped["PM25_satelite_ug_m3"].shift(1)
    df["precip_lag1"] = grouped["Precipitacion_PISCO_mm"].shift(1)
    df["temp_lag1"] = grouped["Temperatura_reanalisis_C"].shift(1)

    annual = df[df.Mes == 1][["UBIGEO", "Anio", "Pobreza_pct", "Agua_red_publica_pct"]].copy()
    poverty = {(row.UBIGEO, int(row.Anio)): row.Pobreza_pct for row in annual.itertuples()}
    water = {(row.UBIGEO, int(row.Anio)): row.Agua_red_publica_pct for row in annual.itertuples()}
    df["pov_prev_year"] = [poverty.get((row.UBIGEO, int(row.Anio) - 1)) for row in df.itertuples()]
    df["water_prev_year"] = [water.get((row.UBIGEO, int(row.Anio) - 1)) for row in df.itertuples()]
    df["mes_sin"] = np.sin(2 * np.pi * df.Mes / 12)
    df["mes_cos"] = np.cos(2 * np.pi * df.Mes / 12)
    df["period"] = df.Anio.astype(str) + "-" + df.Mes.astype(str).str.zfill(2)
    return df


def _model_specs(fast: bool) -> dict[str, Any]:
    trees = 80 if fast else 220
    boosting = 80 if fast else 160
    return {
        "Persistencia": None,
        "Ridge ambiental": make_pipeline(StandardScaler(), Ridge(alpha=1.0)),
        "Random Forest ambiental": RandomForestRegressor(
            n_estimators=trees,
            min_samples_leaf=5,
            max_features=0.8,
            random_state=42,
            n_jobs=1,
        ),
        "Gradient Boosting ambiental": GradientBoostingRegressor(
            n_estimators=boosting,
            max_depth=2,
            learning_rate=0.03,
            subsample=0.8,
            random_state=42,
        ),
        "Ridge + persistencia": make_pipeline(StandardScaler(), Ridge(alpha=1.0)),
    }


def _classification_specs(fast: bool, env_features: list[str], all_features: list[str]) -> list[tuple[str, Any, list[str]]]:
    trees = 120 if fast else 600
    boosting = 60 if fast else 300
    logistic = lambda: make_pipeline(  # noqa: E731 - constructor simple y legible
        StandardScaler(),
        LogisticRegression(C=0.5, class_weight="balanced", max_iter=2000, random_state=42),
    )
    forest = lambda: RandomForestClassifier(  # noqa: E731
        n_estimators=trees,
        min_samples_leaf=5,
        max_features=0.8,
        class_weight="balanced",
        random_state=42,
        n_jobs=1,
    )
    boost = lambda: GradientBoostingClassifier(  # noqa: E731
        n_estimators=boosting,
        max_depth=2,
        learning_rate=0.03,
        subsample=0.8,
        random_state=42,
    )
    return [
        ("Logística ambiental", logistic(), env_features),
        ("Random Forest ambiental", forest(), env_features),
        ("Gradient Boosting ambiental", boost(), env_features),
        ("Logística + persistencia", logistic(), all_features),
        ("Random Forest + persistencia", forest(), all_features),
        ("Gradient Boosting + persistencia", boost(), all_features),
    ]


def _run_training(settings: Settings, run_id: str) -> dict[str, Any]:
    if TRAINING_IMPORT_ERROR is not None:
        raise RuntimeError(f"Faltan dependencias de entrenamiento: {TRAINING_IMPORT_ERROR}")
    if not PANEL_PATH.exists():
        raise RuntimeError(f"No se encontró el panel de entrenamiento: {PANEL_PATH.name}")

    panel_sha = _sha256_file(PANEL_PATH)
    df = _prepare_panel()
    evidence = build_evidence_feature(settings)
    ubigeos = [int(value) for value in df["UBIGEO"].tolist()]
    years = [int(value) for value in df["Anio"].tolist()]
    panel_keys = set(zip(ubigeos, years))
    if evidence.used and not (evidence.available & panel_keys):
        evidence = replace(
            evidence,
            used=False,
            scores={},
            available=frozenset(),
            reason=(
                "La evidencia aprobada no coincide con ninguna celda territorio-año "
                "del panel; se omite el feature en esta corrida."
            ),
        )
    evidence_features: list[str] = []
    if evidence.used:
        df["evidence_score"] = [
            evidence.scores.get((ubigeo, year), 0.0)
            for ubigeo, year in zip(ubigeos, years)
        ]
        df["evidence_available"] = [
            1 if (ubigeo, year) in evidence.available else 0
            for ubigeo, year in zip(ubigeos, years)
        ]
        evidence_features = ["evidence_score", "evidence_available"]
    env_features = [
        "pm25_lag1",
        "precip_lag1",
        "temp_lag1",
        "pov_prev_year",
        "water_prev_year",
        "mes_sin",
        "mes_cos",
        *evidence_features,
    ]
    all_features = env_features + ["mort_lag1"]
    cohort = df.dropna(subset=["Mortalidad_tasa_10000"] + all_features).copy()
    cohort = cohort[(cohort.Anio >= 2017) & (cohort.Anio <= 2022)].copy()
    train = cohort[cohort.Anio <= TRAIN_END].copy()
    test = cohort[cohort.Anio > TRAIN_END].copy()
    if len(train) < 100 or len(test) < 50:
        raise RuntimeError(
            f"Cohorte insuficiente para entrenar: {len(train)} train y {len(test)} prueba."
        )

    y_train = train["Mortalidad_tasa_10000"].to_numpy(float)
    y_test = test["Mortalidad_tasa_10000"].to_numpy(float)
    x_train_env = train[env_features].to_numpy(float)
    x_test_env = test[env_features].to_numpy(float)
    x_train_all = train[all_features].to_numpy(float)
    x_test_all = test[all_features].to_numpy(float)

    regression_rows: list[dict[str, Any]] = []
    fitted_regression: dict[str, Any] = {}
    for name, model in _model_specs(settings.model_fast).items():
        with_persistence = "persistencia" in name.lower() and name != "Persistencia"
        x_train = x_train_all if with_persistence else x_train_env
        x_test = x_test_all if with_persistence else x_test_env
        if model is None:
            prediction = test["mort_lag1"].to_numpy(float)
        else:
            model.fit(x_train, y_train)
            prediction = model.predict(x_test)
            fitted_regression[name] = model
        regression_rows.append(
            {
                "model_id": name,
                "task": "regression",
                "n_train": int(len(train)),
                "n_test": int(len(test)),
                **_metrics_reg(y_test, prediction),
            }
        )

    event_threshold = float(np.median(y_train))
    y_train_bin = (y_train > event_threshold).astype(int)
    y_test_bin = (y_test > event_threshold).astype(int)
    prevalence = float(y_train_bin.mean())
    classification_rows: list[dict[str, Any]] = []
    fitted_classification: dict[str, Any] = {}

    persistence_score = test["mort_lag1"].to_numpy(float)
    persistence_threshold = float(np.quantile(train["mort_lag1"].to_numpy(float), 1 - prevalence))
    classification_rows.append(
        {
            "model_id": "Persistencia (mortalidad t-1)",
            "task": "classification",
            "n_train": int(len(train)),
            "n_test": int(len(test)),
            **_metrics_clf(y_test_bin, persistence_score, persistence_threshold),
        }
    )

    for name, model, features in _classification_specs(
        settings.model_fast, env_features, all_features
    ):
        model.fit(train[features].to_numpy(float), y_train_bin)
        train_score = model.predict_proba(train[features].to_numpy(float))[:, 1]
        threshold = float(np.quantile(train_score, 1 - prevalence))
        score = model.predict_proba(test[features].to_numpy(float))[:, 1]
        fitted_classification[name] = model
        classification_rows.append(
            {
                "model_id": name,
                "task": "classification",
                "n_train": int(len(train)),
                "n_test": int(len(test)),
                **_metrics_clf(y_test_bin, score, threshold),
            }
        )

    env_regression = [
        row for row in regression_rows
        if row["model_id"] != "Persistencia" and "persistencia" not in row["model_id"].lower()
    ]
    best_regression = min(env_regression, key=lambda row: row["rmse"] if row["rmse"] is not None else 1e9)
    persistence_regression = next(row for row in regression_rows if row["model_id"] == "Persistencia")
    env_classification = [
        row for row in classification_rows
        if "persistencia" not in row["model_id"].lower()
    ]
    best_classification = max(
        env_classification, key=lambda row: row["auc"] if row["auc"] is not None else -1
    )
    persistence_classification = classification_rows[0]

    version = f"auto-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"
    artifact_path = settings.model_artifact_dir / f"{run_id}.joblib"
    joblib.dump(
        {
            "version": version,
            "panel_sha256": panel_sha,
            "features_environmental": env_features,
            "features_with_persistence": all_features,
            "regression": fitted_regression,
            "classification": fitted_classification,
        },
        artifact_path,
        compress=3,
    )

    summary = {
        "version": version,
        "kind": "candidato_automatico",
        "generated_at": now_iso(),
        "trigger": "auto",
        "evaluation_id": "temporal-2021-2022",
        "training_data": PANEL_PATH.name,
        "panel_sha256": panel_sha,
        "model_fast": bool(settings.model_fast),
        "question": (
            "Con información hasta el mes t-1, ¿cómo se predice la mortalidad del mes t "
            "en los 25 departamentos?"
        ),
        "target": "Mortalidad_tasa_10000",
        "evidence_used": bool(evidence.used),
        "evidence_reason": evidence.reason,
        "evidence": evidence_summary(evidence),
        "train_period": f"2017-{TRAIN_END}",
        "test_period": "2021-01 a 2022-12",
        "n_train": int(len(train)),
        "n_test": int(len(test)),
        "depts_train": int(train.UBIGEO.nunique()),
        "depts_test": int(test.UBIGEO.nunique()),
        "event_threshold": _round(event_threshold, 4),
        "prevalence_train": _round(prevalence, 4),
        "persistence": {
            "auc": persistence_classification.get("auc"),
            "f1": persistence_classification.get("f1"),
            "r2": persistence_regression.get("r2"),
            "mae": persistence_regression.get("mae"),
        },
        "best_environmental": {
            "regression_model": best_regression.get("model_id"),
            "r2": best_regression.get("r2"),
            "mae": best_regression.get("mae"),
            "classification_model": best_classification.get("model_id"),
            "auc": best_classification.get("auc"),
            "f1": best_classification.get("f1"),
        },
        "regression": regression_rows,
        "classification": classification_rows,
        "note": (
            "Corrida automática sobre el panel estructurado versionado. "
            + (
                "Incluye evidence_score y evidence_available construidos únicamente con "
                "evidencia documental aprobada por revisión humana; no usa papers crudos "
                "ni documentos sin aprobar. "
                if evidence.used
                else f"No usa evidencia documental en esta corrida: {evidence.reason} "
            )
            + "La promoción automática solo actualiza la ficha activa del backend y la "
            "PWA si se cumplen los guardrails; el dashboard estático y el índice público "
            "no se regeneran solos."
        ),
        "artifact": artifact_path.name,
    }

    promotion = promote_if_eligible(settings, summary)
    promoted = bool(promotion["promoted"])
    promoted_at = promotion["promoted_at"]
    promotion_reason = str(promotion["promotion_reason"] or "")
    if promoted:
        message = (
            "Corrida completada. Versión promovida automáticamente: la ficha activa "
            "del backend y la PWA se actualizaron. El dashboard estático y el índice "
            "no se regeneran solos."
        )
    elif promotion_reason:
        message = f"Corrida completada. {promotion_reason}"
    else:
        message = (
            "Corrida completada. Candidato para revisión. Promoción automática "
            "desactivada (OBS_MODEL_AUTOPROMOTE=0)."
        )

    with db(settings) as conn:
        conn.execute(
            """UPDATE model_runs SET status = 'ok', finished_at = ?, version = ?,
                   n_train = ?, n_test = ?, depts_train = ?, depts_test = ?,
                   auc_persistence = ?, auc_environmental = ?, f1_persistence = ?,
                   f1_environmental = ?, r2_persistence = ?, r2_environmental = ?,
                   mae_persistence = ?, mae_environmental = ?, panel_sha256 = ?,
                   summary_json = ?, artifact_path = ?, message = ?,
                   promoted = ?, promoted_at = ?, promotion_reason = ?
               WHERE id = ?""",
            (
                now_iso(),
                version,
                summary["n_train"],
                summary["n_test"],
                summary["depts_train"],
                summary["depts_test"],
                summary["persistence"]["auc"],
                summary["best_environmental"]["auc"],
                summary["persistence"]["f1"],
                summary["best_environmental"]["f1"],
                summary["persistence"]["r2"],
                summary["best_environmental"]["r2"],
                summary["persistence"]["mae"],
                summary["best_environmental"]["mae"],
                panel_sha,
                json.dumps(summary, ensure_ascii=False),
                str(artifact_path),
                message,
                1 if promoted else 0,
                promoted_at,
                promotion_reason,
                run_id,
            ),
        )
        if promoted:
            _audit_promotion(
                conn,
                run_id,
                f"{version} · {promotion_reason}",
            )
    return summary


def run_training(settings: Settings, run_id: str) -> dict[str, Any]:
    """Ejecuta el entrenamiento y actualiza la corrida, incluso si falla."""
    try:
        return _run_training(settings, run_id)
    except Exception as exc:  # noqa: BLE001 - se registra para la UI
        log.exception("Falló el reentrenamiento %s", run_id)
        with db(settings) as conn:
            conn.execute(
                """UPDATE model_runs SET status = 'error', finished_at = ?, message = ?
                   WHERE id = ?""",
                (now_iso(), str(exc)[:1000], run_id),
            )
        raise


def create_model_run(
    settings: Settings,
    trigger: str = "manual",
    user_id: int | None = None,
) -> str:
    run_id = "mdl_" + uuid.uuid4().hex[:12]
    with db(settings) as conn:
        conn.execute(
            """INSERT INTO model_runs
               (id, trigger, status, started_at, created_by, created_at)
               VALUES (?, ?, 'running', ?, ?, ?)""",
            (run_id, trigger, now_iso(), user_id, now_iso()),
        )
    return run_id


def model_run_row(row: Any, include_summary: bool = False) -> dict[str, Any]:
    data = dict(row)
    result = {
        "id": data["id"],
        "trigger": data["trigger"],
        "status": data["status"],
        "version": data["version"],
        "started_at": data["started_at"],
        "finished_at": data.get("finished_at"),
        "n_train": data.get("n_train"),
        "n_test": data.get("n_test"),
        "depts_train": data.get("depts_train"),
        "depts_test": data.get("depts_test"),
        "auc_persistence": data.get("auc_persistence"),
        "auc_environmental": data.get("auc_environmental"),
        "f1_persistence": data.get("f1_persistence"),
        "f1_environmental": data.get("f1_environmental"),
        "r2_persistence": data.get("r2_persistence"),
        "r2_environmental": data.get("r2_environmental"),
        "mae_persistence": data.get("mae_persistence"),
        "mae_environmental": data.get("mae_environmental"),
        "panel_sha256": data.get("panel_sha256", ""),
        "message": data.get("message", ""),
        "promoted": bool(data.get("promoted", 0)),
        "promoted_at": data.get("promoted_at"),
        "promotion_reason": data.get("promotion_reason", ""),
        "created_at": data.get("created_at"),
    }
    if include_summary and data.get("summary_json"):
        try:
            result["summary"] = json.loads(data["summary_json"])
        except (TypeError, ValueError):
            result["summary"] = None
    return result


def latest_model_run(settings: Settings) -> dict[str, Any] | None:
    with db(settings) as conn:
        row = conn.execute("SELECT * FROM model_runs ORDER BY started_at DESC LIMIT 1").fetchone()
    return model_run_row(row, include_summary=True) if row else None


def list_model_runs(settings: Settings, limit: int = 20) -> list[dict[str, Any]]:
    with db(settings) as conn:
        rows = conn.execute(
            "SELECT * FROM model_runs ORDER BY started_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [model_run_row(row) for row in rows]


def mark_stale_model_runs(settings: Settings) -> None:
    with db(settings) as conn:
        conn.execute(
            """UPDATE model_runs SET status = 'error', finished_at = ?,
                   message = 'La corrida quedó interrumpida por un reinicio del servicio.'
               WHERE status = 'running'""",
            (now_iso(),),
        )


def reconcile_model_promotion(settings: Settings) -> dict[str, Any] | None:
    """Evalúa al arrancar un candidato que aún no tiene decisión registrada.

    Cubre las corridas creadas antes de existir la promoción automática
    (``promoted = 0`` y ``promotion_reason`` vacío). Si la corrida ya fue
    promovida pero la ficha activa se perdió (por ejemplo, disco efímero), la
    restaura desde ``summary_json``. No re-evalúa candidatos que ya tienen un
    motivo registrado.
    """
    with db(settings) as conn:
        row = conn.execute(
            """SELECT * FROM model_runs
               WHERE status = 'ok' AND summary_json != ''
               ORDER BY started_at DESC LIMIT 1"""
        ).fetchone()
    if row is None:
        return None

    data = dict(row)
    try:
        summary = json.loads(data.get("summary_json") or "{}")
    except (TypeError, ValueError):
        log.warning("La corrida %s tiene un summary_json ilegible", data.get("id"))
        return None
    if not isinstance(summary, dict) or not summary:
        return None

    active_path = Path(settings.model_active_summary_path)  # type: ignore[arg-type]
    if data.get("promoted"):
        if not active_path.exists():
            payload = dict(summary)
            payload.setdefault("promoted", 1)
            payload.setdefault("promoted_at", data.get("promoted_at"))
            payload.setdefault("promotion_reason", data.get("promotion_reason", ""))
            try:
                _write_active_summary(settings, payload)
                log.info("Ficha activa restaurada desde la corrida %s", data["id"])
            except OSError:
                log.exception("No se pudo restaurar la ficha activa del modelo")
        return {
            "promoted": True,
            "promoted_at": data.get("promoted_at"),
            "promotion_reason": data.get("promotion_reason", ""),
        }

    if str(data.get("promotion_reason") or "").strip():
        previous_reason = str(data.get("promotion_reason") or "").strip()
        # Un candidato dejado "para revisión" solo porque la promoción estaba
        # desactivada se puede evaluar cuando se vuelve a activar y se reinicia.
        if not previous_reason.startswith("Promoción automática desactivada"):
            return {
                "promoted": False,
                "promoted_at": None,
                "promotion_reason": previous_reason,
            }

    if not settings.model_autopromote:
        return None

    promotion = promote_if_eligible(settings, summary)
    promoted = bool(promotion["promoted"])
    promoted_at = promotion["promoted_at"]
    promotion_reason = str(promotion["promotion_reason"] or "")
    if promoted:
        message = (
            "Corrida completada. Versión promovida automáticamente al reiniciar el "
            "servicio: la ficha activa del backend y la PWA se actualizaron. El "
            "dashboard estático y el índice no se regeneran solos."
        )
    elif promotion_reason:
        message = f"Corrida completada. {promotion_reason}"
    else:
        message = "Corrida completada. Candidato para revisión."

    with db(settings) as conn:
        conn.execute(
            """UPDATE model_runs SET promoted = ?, promoted_at = ?, promotion_reason = ?,
                   message = ? WHERE id = ?""",
            (
                1 if promoted else 0,
                promoted_at,
                promotion_reason,
                message,
                data["id"],
            ),
        )
        if promoted:
            _audit_promotion(
                conn,
                data["id"],
                f"{summary.get('version', '')} · {promotion_reason}",
            )
    return promotion


class TrainingBusyError(RuntimeError):
    """Ya hay un entrenamiento en curso."""


class TrainingUnavailableError(RuntimeError):
    """Faltan dependencias o datos para entrenar."""


class TrainingManager:
    """Coordina el entrenamiento manual y el programado dentro del proceso."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._task: asyncio.Task[Any] | None = None
        self._auto_task: asyncio.Task[Any] | None = None
        self._running = False
        self._run_id: str | None = None

    @property
    def running(self) -> bool:
        return self._running

    @property
    def run_id(self) -> str | None:
        return self._run_id

    def start(self, trigger: str = "manual", user_id: int | None = None) -> str:
        if TRAINING_IMPORT_ERROR is not None:
            raise TrainingUnavailableError(
                f"Faltan dependencias de entrenamiento: {TRAINING_IMPORT_ERROR}"
            )
        if not PANEL_PATH.exists():
            raise TrainingUnavailableError("No se encontró el panel de entrenamiento versionado.")
        if self._running:
            raise TrainingBusyError("Ya hay un reentrenamiento en curso.")
        run_id = create_model_run(self.settings, trigger=trigger, user_id=user_id)
        self._running = True
        self._run_id = run_id
        self._task = asyncio.create_task(self._execute(run_id))
        return run_id

    async def _execute(self, run_id: str) -> None:
        try:
            await asyncio.to_thread(run_training, self.settings, run_id)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - ya quedó registrado en la corrida
            log.exception("La corrida de reentrenamiento terminó con error")
        finally:
            self._running = False
            self._run_id = None

    def next_run_at(self) -> str | None:
        if not self.settings.model_autotrain:
            return None
        now = datetime.now(timezone.utc)
        latest = latest_model_run(self.settings)
        candidate = now + timedelta(seconds=AUTORUN_INITIAL_DELAY)
        if latest and latest.get("started_at"):
            try:
                base = datetime.fromisoformat(str(latest["started_at"]).replace("Z", "+00:00"))
                candidate = base + timedelta(hours=self.settings.model_interval_hours)
            except ValueError:
                candidate = now
        if candidate <= now:
            candidate = now + timedelta(minutes=5)
        return candidate.replace(microsecond=0).isoformat()

    def _due(self) -> bool:
        latest = latest_model_run(self.settings)
        if not latest or not latest.get("started_at"):
            return True
        try:
            started = datetime.fromisoformat(str(latest["started_at"]).replace("Z", "+00:00"))
        except ValueError:
            return True
        return datetime.now(timezone.utc) - started >= timedelta(
            hours=self.settings.model_interval_hours
        )

    def start_autorun(self) -> None:
        if not self.settings.model_autotrain or TRAINING_IMPORT_ERROR is not None:
            return
        if self._auto_task is not None and not self._auto_task.done():
            return
        self._auto_task = asyncio.create_task(self._autorun_loop())

    async def _autorun_loop(self) -> None:
        try:
            await asyncio.sleep(AUTORUN_INITIAL_DELAY)
            while True:
                if not self._running and self._due():
                    try:
                        self.start(trigger="auto")
                    except (TrainingBusyError, TrainingUnavailableError):
                        pass
                await asyncio.sleep(AUTORUN_CHECK_SECONDS)
        except asyncio.CancelledError:
            raise

    async def shutdown(self) -> None:
        tasks = [task for task in (self._auto_task, self._task) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
