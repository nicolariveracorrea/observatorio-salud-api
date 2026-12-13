"""Reentrenamiento automático con el panel estructurado validado.

Reglas de honestidad:
  - Solo usa datos numéricos del panel (mortalidad, ambiente, pobreza y agua).
  - No usa papers, noticias ni documentos: esos son evidencia para revisión.
  - Cada corrida es un candidato versionado; no cambia el dashboard, el índice
    ni el modelo activo. La promoción es una decisión humana.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import Settings
from .db import db, now_iso

log = logging.getLogger("observatorio.training")

TRAINING_ROOT = Path(__file__).resolve().parent / "training"
TRAINING_DATA = TRAINING_ROOT / "data"
PANEL_PATH = TRAINING_DATA / "panel_modelo_ampliado.csv"
TRAIN_END = 2020
AUTORUN_INITIAL_DELAY = 60
AUTORUN_CHECK_SECONDS = 1800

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
    env_features = [
        "pm25_lag1",
        "precip_lag1",
        "temp_lag1",
        "pov_prev_year",
        "water_prev_year",
        "mes_sin",
        "mes_cos",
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
        "training_data": PANEL_PATH.name,
        "panel_sha256": panel_sha,
        "question": (
            "Con información hasta el mes t-1, ¿cómo se predice la mortalidad del mes t "
            "en los 25 departamentos?"
        ),
        "target": "Mortalidad_tasa_10000",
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
            "Corrida automática sobre el panel estructurado versionado. No usa papers ni "
            "documentos. Es un candidato: no cambia el dashboard, el índice ni el modelo activo."
        ),
        "artifact": artifact_path.name,
    }

    with db(settings) as conn:
        conn.execute(
            """UPDATE model_runs SET status = 'ok', finished_at = ?, version = ?,
                   n_train = ?, n_test = ?, depts_train = ?, depts_test = ?,
                   auc_persistence = ?, auc_environmental = ?, f1_persistence = ?,
                   f1_environmental = ?, r2_persistence = ?, r2_environmental = ?,
                   mae_persistence = ?, mae_environmental = ?, panel_sha256 = ?,
                   summary_json = ?, artifact_path = ?, message = ?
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
                "Corrida completada. Candidato para revisión humana.",
                run_id,
            ),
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
