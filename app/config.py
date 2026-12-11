"""Configuración del backend del Observatorio de Salud Territorial."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = BASE_DIR.parent


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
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
    admin_password: str | None = field(default_factory=lambda: os.getenv("OBS_ADMIN_PASSWORD") or None)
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

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_env(cls) -> "Settings":
        return cls()
