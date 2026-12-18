"""Configuración del backend del Observatorio de Salud Territorial."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = BASE_DIR.parent

try:  # python-dotenv es opcional: si falta, se usan solo variables del entorno.
    from dotenv import load_dotenv

    load_dotenv(BASE_DIR / ".env")
except ImportError:  # pragma: no cover - depende del entorno de instalación
    pass


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "si", "sí", "on"}


def _env_optional_bool(name: str) -> bool | None:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return None
    return raw.strip().lower() in {"1", "true", "yes", "si", "sí", "on"}


def _env_optional_int(name: str) -> int | None:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_path(name: str, default: Path) -> Path:
    raw = os.getenv(name)
    return Path(raw).expanduser().resolve() if raw else default


def _origins_from_env() -> tuple[str, ...]:
    raw = os.getenv("OBS_ALLOWED_ORIGINS", "").strip()
    if raw:
        return tuple(x.strip() for x in raw.split(",") if x.strip())
    return (
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://localhost:8080",
        "http://127.0.0.1:8080",
        "https://nicolariveracorrea.github.io",
        "https://observatorio-salud.onrender.com",
    )


@dataclass
class Settings:
    """Configuración efectiva del servicio.

    Todos los valores se pueden ajustar con variables de entorno. Las rutas
    relativas se resuelven contra la carpeta del backend.
    """

    app_name: str = "Observatorio de Salud Territorial API"
    version: str = "1.0.0"
    env: str = field(default_factory=lambda: os.getenv("OBS_ENV", "development"))
    base_dir: Path = BASE_DIR
    data_dir: Path = field(default_factory=lambda: _env_path("OBS_DATA_DIR", BASE_DIR / "data"))
    db_path: Path | None = None
    storage_dir: Path | None = None
    admin_email: str = field(default_factory=lambda: os.getenv("OBS_ADMIN_EMAIL", "admin@observatorio.local"))
    admin_name: str = field(default_factory=lambda: os.getenv("OBS_ADMIN_NAME", "Administrador"))
    admin_password: str | None = field(
        default_factory=lambda: os.getenv("OBS_ADMIN_PASSWORD") or None, repr=False
    )
    session_hours: int = field(default_factory=lambda: _env_int("OBS_SESSION_HOURS", 12))
    max_dataset_mb: int = field(default_factory=lambda: _env_int("OBS_MAX_DATASET_MB", 10))
    max_doc_mb: int = field(default_factory=lambda: _env_int("OBS_MAX_DOC_MB", 25))
    allowed_origins: tuple[str, ...] = field(default_factory=_origins_from_env)
    public_dashboard_url: str = field(
        default_factory=lambda: os.getenv(
            "OBS_PUBLIC_DASHBOARD_URL",
            "https://nicolariveracorrea.github.io/observatorio-salud-pwa/",
        )
    )
    model_summary_path: Path | None = field(
        default_factory=lambda: _env_path(
            "OBS_MODEL_SUMMARY",
            PROJECT_ROOT / "13_Auditoria_Predictiva" / "resultados" / "resumen.json",
        )
    )
    nvidia_api_key: str | None = field(
        default_factory=lambda: (os.getenv("OBS_NVIDIA_API_KEY") or "").strip() or None,
        repr=False,
    )
    nvidia_model: str = field(
        default_factory=lambda: os.getenv("OBS_NVIDIA_MODEL", "minimaxai/minimax-m3.1-flash").strip()
        or "minimaxai/minimax-m3.1-flash"
    )
    nvidia_fallback_model: str = field(
        default_factory=lambda: os.getenv(
            "OBS_NVIDIA_FALLBACK_MODEL", "mistralai/mistral-large-4-1t-a52b"
        ).strip()
        or "mistralai/mistral-large-4-1t-a52b"
    )
    bot_enabled: bool | None = field(default_factory=lambda: _env_optional_bool("OBS_BOT_ENABLED"))
    # Intervalo del radar. Se prefiere OBS_BOT_INTERVAL_MINUTES; se conserva
    # OBS_BOT_INTERVAL_HOURS solo por compatibilidad con instalaciones viejas.
    bot_interval_minutes: int | None = field(
        default_factory=lambda: _env_optional_int("OBS_BOT_INTERVAL_MINUTES")
    )
    bot_interval_hours: float | None = field(
        default_factory=lambda: _env_optional_int("OBS_BOT_INTERVAL_HOURS")
    )
    bot_max_items: int = field(default_factory=lambda: _env_int("OBS_BOT_MAX_ITEMS", 8))
    bot_autorun: bool = field(default_factory=lambda: _env_bool("OBS_BOT_AUTORUN", True))
    # Extracción automática de evidencia documental (papers/hallazgos ya
    # guardados en Documentos). Con la auto-aprobación desactivada (default
    # seguro del código) solo deja registros pendientes de revisión humana.
    evidence_autorun: bool = field(default_factory=lambda: _env_bool("OBS_EVIDENCE_AUTORUN", True))
    evidence_interval_minutes: int = field(
        default_factory=lambda: _env_int("OBS_EVIDENCE_INTERVAL_MINUTES", 60)
    )
    # Auto-aprobación determinista y auditable de registros extraídos que
    # cumplen TODAS las reglas. El código conserva 0 como default seguro; en
    # render.yaml y .env.example se activa con 1. La revisión humana posterior
    # sigue permitida y quitar el flag al rechazar/editar.
    evidence_auto_approve: bool = field(
        default_factory=lambda: _env_bool("OBS_EVIDENCE_AUTO_APPROVE", False)
    )
    evidence_auto_approve_min_confidence: int = field(
        default_factory=lambda: _env_int("OBS_EVIDENCE_AUTO_APPROVE_MIN_CONFIDENCE", 80)
    )
    model_autotrain: bool = field(default_factory=lambda: _env_bool("OBS_MODEL_AUTOTRAIN", True))
    model_autopromote: bool = field(default_factory=lambda: _env_bool("OBS_MODEL_AUTOPROMOTE", True))
    model_interval_hours: int = field(default_factory=lambda: _env_int("OBS_MODEL_INTERVAL_HOURS", 24))
    model_fast: bool = field(default_factory=lambda: _env_bool("OBS_MODEL_FAST", False))
    # La evidencia documental solo entra al modelo si está aprobada por una
    # persona y cumple los umbrales de cobertura de training.py.
    model_evidence: bool = field(default_factory=lambda: _env_bool("OBS_MODEL_EVIDENCE", False))
    # Recuperación de papers open access desde fuentes oficiales (Europe PMC
    # REST / PMC OA; Crossref/OpenAlex solo metadatos). Solo texto completo OA
    # verificado se guarda en Documentos; nunca se descargan paywalls.
    papers_enabled: bool = field(default_factory=lambda: _env_bool("OBS_PAPERS_ENABLED", True))
    papers_max_results_per_query: int = field(
        default_factory=lambda: _env_int("OBS_PAPERS_MAX_RESULTS_PER_QUERY", 3)
    )
    papers_max_downloads: int = field(
        default_factory=lambda: _env_int("OBS_PAPERS_MAX_DOWNLOADS", 5)
    )
    papers_timeout_seconds: int = field(
        default_factory=lambda: _env_int("OBS_PAPERS_TIMEOUT_SECONDS", 40)
    )
    papers_request_interval_ms: int = field(
        default_factory=lambda: _env_int("OBS_PAPERS_REQUEST_INTERVAL_MS", 500)
    )
    papers_user_agent: str = field(
        default_factory=lambda: (
            os.getenv("OBS_PAPERS_USER_AGENT")
            or "ObservatorioSaludTerritorial/1.0 (open-access recovery; "
            "+https://nicolariveracorrea.github.io/observatorio-salud-pwa/)"
        ).strip()
    )
    # Conector SENAMHI (Fase 2A): datos públicos oficiales de temperatura y
    # calidad del aire, sin login ni bypass. El auto-run queda desactivado por
    # defecto solo en entorno de pruebas; en desarrollo/producción el default
    # operativo es 1 (cada 60 min).
    senamhi_enabled: bool = field(default_factory=lambda: _env_bool("OBS_SENAMHI_ENABLED", True))
    senamhi_autorun: bool | None = field(
        default_factory=lambda: _env_optional_bool("OBS_SENAMHI_AUTORUN")
    )
    senamhi_interval_minutes: int = field(
        default_factory=lambda: _env_int("OBS_SENAMHI_INTERVAL_MINUTES", 60)
    )
    senamhi_initial_delay_seconds: float = field(
        default_factory=lambda: _env_float("OBS_SENAMHI_INITIAL_DELAY", 3.0)
    )
    senamhi_timeout_seconds: int = field(
        default_factory=lambda: _env_int("OBS_SENAMHI_TIMEOUT_SECONDS", 25)
    )
    senamhi_request_interval_ms: int = field(
        default_factory=lambda: _env_int("OBS_SENAMHI_REQUEST_INTERVAL_MS", 350)
    )
    senamhi_max_retries: int = field(
        default_factory=lambda: _env_int("OBS_SENAMHI_MAX_RETRIES", 3)
    )
    senamhi_history_enabled: bool = field(
        default_factory=lambda: _env_bool("OBS_SENAMHI_HISTORY_ENABLED", True)
    )
    senamhi_met_history_enabled: bool = field(
        default_factory=lambda: _env_bool("OBS_SENAMHI_MET_HISTORY_ENABLED", True)
    )
    senamhi_user_agent: str = field(
        default_factory=lambda: (
            os.getenv("OBS_SENAMHI_USER_AGENT")
            or "ObservatorioSaludTerritorial/1.0 (SENAMHI public open-data; "
            "+https://nicolariveracorrea.github.io/observatorio-salud-pwa/)"
        ).strip()
    )
    model_artifact_dir: Path | None = None
    model_active_summary_path: Path | None = None

    def __post_init__(self) -> None:
        self.base_dir = Path(self.base_dir).expanduser().resolve()
        self.data_dir = Path(self.data_dir).expanduser().resolve()
        if self.db_path is None:
            self.db_path = self.data_dir / "observatorio.db"
        else:
            self.db_path = Path(self.db_path).expanduser().resolve()
        if self.storage_dir is None:
            self.storage_dir = self.data_dir / "documents"
        else:
            self.storage_dir = Path(self.storage_dir).expanduser().resolve()
        if self.model_summary_path is None:
            self.model_summary_path = (
                PROJECT_ROOT / "13_Auditoria_Predictiva" / "resultados" / "resumen.json"
            )
        else:
            self.model_summary_path = Path(self.model_summary_path).expanduser().resolve()
        # En un despliegue independiente (por ejemplo Render) no existe la
        # carpeta del proyecto original. Se usa la copia versionada del
        # resumen base que viaja con el backend.
        if not self.model_summary_path.exists():
            fallback = BASE_DIR / "training" / "data" / "resumen_base.json"
            if fallback.exists():
                self.model_summary_path = fallback.resolve()
        if self.model_artifact_dir is None:
            self.model_artifact_dir = self.data_dir / "models"
        else:
            self.model_artifact_dir = Path(self.model_artifact_dir).expanduser().resolve()
        if self.model_active_summary_path is None:
            # La ficha activa que escribe la promoción automática vive junto a
            # los artefactos de las corridas. El resumen base sigue siendo el
            # respaldo cuando la promoción no se ha ejecutado.
            self.model_active_summary_path = self.model_artifact_dir / "active_summary.json"
        else:
            self.model_active_summary_path = (
                Path(self.model_active_summary_path).expanduser().resolve()
            )
        self.model_interval_hours = max(1, int(self.model_interval_hours))
        if self.bot_enabled is None:
            # Por defecto el bot se activa solo si hay clave de NVIDIA. En tests
            # (env="test") queda apagado para no lanzar red sin querer.
            self.bot_enabled = self.env != "test" and bool(self.nvidia_api_key)
        else:
            self.bot_enabled = bool(self.bot_enabled)
        if self.bot_interval_minutes is None:
            if self.bot_interval_hours is not None:
                self.bot_interval_minutes = max(5, int(self.bot_interval_hours) * 60)
            else:
                # Valor por defecto del radar: cada 60 minutos.
                self.bot_interval_minutes = 60
        else:
            self.bot_interval_minutes = max(5, int(self.bot_interval_minutes))
        self.bot_interval_hours = self.bot_interval_minutes / 60
        self.bot_max_items = max(1, min(int(self.bot_max_items), 30))
        self.evidence_interval_minutes = max(1, int(self.evidence_interval_minutes))
        self.evidence_auto_approve_min_confidence = max(
            0, min(100, int(self.evidence_auto_approve_min_confidence))
        )
        self.papers_max_results_per_query = max(
            1, min(10, int(self.papers_max_results_per_query))
        )
        self.papers_max_downloads = max(1, min(20, int(self.papers_max_downloads)))
        self.papers_timeout_seconds = max(5, min(120, int(self.papers_timeout_seconds)))
        self.papers_request_interval_ms = max(
            0, min(10_000, int(self.papers_request_interval_ms))
        )
        if self.senamhi_autorun is None:
            # En pruebas el auto-run queda inactivo salvo activación explícita;
            # el default operativo (development/production) es 1.
            self.senamhi_autorun = False if self.env == "test" else True
        self.senamhi_interval_minutes = max(1, min(1440, int(self.senamhi_interval_minutes)))
        self.senamhi_initial_delay_seconds = max(
            0.0, min(300.0, float(self.senamhi_initial_delay_seconds))
        )
        self.senamhi_timeout_seconds = max(5, min(120, int(self.senamhi_timeout_seconds)))
        self.senamhi_request_interval_ms = max(
            0, min(10_000, int(self.senamhi_request_interval_ms))
        )
        self.senamhi_max_retries = max(1, min(8, int(self.senamhi_max_retries)))

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        if self.model_artifact_dir is not None:
            self.model_artifact_dir.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_env(cls) -> "Settings":
        return cls()
