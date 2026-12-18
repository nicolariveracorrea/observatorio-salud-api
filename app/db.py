"""Acceso a SQLite y esquema inicial del backend."""

from __future__ import annotations

import logging
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .config import Settings
from .security import hash_password

log = logging.getLogger("observatorio.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'analista', 'lector')),
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    last_login TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    ip TEXT,
    user_agent TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_expiry ON sessions(expires_at);

CREATE TABLE IF NOT EXISTS datasets (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    year INTEGER,
    source TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('validado', 'publicado', 'vacio')),
    checksum TEXT NOT NULL,
    row_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    uploaded_by INTEGER NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL,
    published_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_datasets_created ON datasets(created_at DESC);

CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset_id TEXT NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
    ubigeo TEXT NOT NULL,
    department TEXT NOT NULL,
    year INTEGER NOT NULL,
    month INTEGER NOT NULL CHECK (month BETWEEN 1 AND 12),
    indicator TEXT NOT NULL,
    value REAL NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE (dataset_id, ubigeo, year, month, indicator)
);
CREATE INDEX IF NOT EXISTS idx_obs_dataset ON observations(dataset_id);
CREATE INDEX IF NOT EXISTS idx_obs_period ON observations(year, month, indicator);
CREATE INDEX IF NOT EXISTS idx_obs_dept ON observations(ubigeo, year, month);

CREATE TABLE IF NOT EXISTS dataset_errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset_id TEXT NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
    row_number INTEGER,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_errors_dataset ON dataset_errors(dataset_id);

CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    authors TEXT NOT NULL DEFAULT '',
    year INTEGER,
    territory TEXT NOT NULL DEFAULT 'TODOS',
    topic TEXT NOT NULL DEFAULT '',
    filename TEXT NOT NULL,
    content_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    storage_name TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    uploaded_by INTEGER NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    license TEXT NOT NULL DEFAULT '',
    doi TEXT NOT NULL DEFAULT '',
    pmid TEXT NOT NULL DEFAULT '',
    pmcid TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_docs_created ON documents(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_docs_sha ON documents(sha256);
CREATE INDEX IF NOT EXISTS idx_docs_territory ON documents(territory);

CREATE TABLE IF NOT EXISTS evidence_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    territory TEXT NOT NULL DEFAULT '',
    year INTEGER,
    study_type TEXT NOT NULL DEFAULT '',
    exposure TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT '',
    effect_direction TEXT NOT NULL DEFAULT 'no_especificado'
        CHECK (effect_direction IN ('aumenta', 'disminuye', 'sin_efecto', 'mixto', 'no_especificado')),
    effect_size REAL,
    effect_unit TEXT NOT NULL DEFAULT '',
    ci_low REAL,
    ci_high REAL,
    population TEXT NOT NULL DEFAULT '',
    key_finding TEXT NOT NULL DEFAULT '',
    quote TEXT NOT NULL DEFAULT '',
    confidence INTEGER NOT NULL DEFAULT 0 CHECK (confidence BETWEEN 0 AND 100),
    status TEXT NOT NULL DEFAULT 'pendiente'
        CHECK (status IN ('pendiente', 'aprobado', 'rechazado')),
    raw_json TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    reviewed_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    reviewed_at TEXT,
    review_notes TEXT NOT NULL DEFAULT '',
    auto_approved INTEGER NOT NULL DEFAULT 0 CHECK (auto_approved IN (0, 1)),
    auto_rule TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_evidence_document ON evidence_records(document_id);
CREATE INDEX IF NOT EXISTS idx_evidence_status ON evidence_records(status);
CREATE INDEX IF NOT EXISTS idx_evidence_territory ON evidence_records(territory, year);

CREATE TABLE IF NOT EXISTS evidence_document_state (
    document_id TEXT PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'pendiente'
        CHECK (status IN ('pendiente', 'procesando', 'procesado', 'sin_registros', 'error')),
    needs_extraction INTEGER NOT NULL DEFAULT 1,
    attempts INTEGER NOT NULL DEFAULT 0,
    records_created INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    last_model TEXT NOT NULL DEFAULT '',
    last_attempt_at TEXT,
    last_success_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_evidence_state_status ON evidence_document_state(status, needs_extraction);

CREATE TABLE IF NOT EXISTS evidence_runs (
    id TEXT PRIMARY KEY,
    trigger TEXT NOT NULL DEFAULT 'manual',
    status TEXT NOT NULL CHECK (status IN ('running', 'ok', 'error')),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    documents_total INTEGER NOT NULL DEFAULT 0,
    processed INTEGER NOT NULL DEFAULT 0,
    records_created INTEGER NOT NULL DEFAULT 0,
    errors_count INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_evidence_runs_started ON evidence_runs(started_at DESC);

CREATE TABLE IF NOT EXISTS papers (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL DEFAULT '',
    external_id TEXT NOT NULL DEFAULT '',
    doi TEXT NOT NULL DEFAULT '',
    pmid TEXT NOT NULL DEFAULT '',
    pmcid TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    authors TEXT NOT NULL DEFAULT '',
    year INTEGER,
    journal TEXT NOT NULL DEFAULT '',
    license TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    fulltext_url TEXT NOT NULL DEFAULT '',
    discovered_via TEXT NOT NULL DEFAULT '',
    query_name TEXT NOT NULL DEFAULT '',
    query_text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'discovered'
        CHECK (status IN ('discovered', 'downloading', 'downloaded', 'processing',
                          'extracted', 'abstract_only', 'duplicate', 'error')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    error_code TEXT NOT NULL DEFAULT '',
    content_type TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    filename TEXT NOT NULL DEFAULT '',
    document_id TEXT REFERENCES documents(id) ON DELETE SET NULL,
    abstract TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    downloaded_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_papers_doi ON papers(doi);
CREATE INDEX IF NOT EXISTS idx_papers_pmid ON papers(pmid);
CREATE INDEX IF NOT EXISTS idx_papers_pmcid ON papers(pmcid);
CREATE INDEX IF NOT EXISTS idx_papers_sha ON papers(sha256);
CREATE INDEX IF NOT EXISTS idx_papers_status ON papers(status);
CREATE INDEX IF NOT EXISTS idx_papers_document ON papers(document_id);

CREATE TABLE IF NOT EXISTS paper_runs (
    id TEXT PRIMARY KEY,
    trigger TEXT NOT NULL DEFAULT 'manual',
    status TEXT NOT NULL CHECK (status IN ('running', 'ok', 'error')),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    found INTEGER NOT NULL DEFAULT 0,
    downloaded INTEGER NOT NULL DEFAULT 0,
    complete INTEGER NOT NULL DEFAULT 0,
    abstract_only INTEGER NOT NULL DEFAULT 0,
    duplicates INTEGER NOT NULL DEFAULT 0,
    errors_count INTEGER NOT NULL DEFAULT 0,
    documents_created INTEGER NOT NULL DEFAULT 0,
    queries_json TEXT NOT NULL DEFAULT '',
    sources_json TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT '',
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_paper_runs_started ON paper_runs(started_at DESC);

CREATE TABLE IF NOT EXISTS paper_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id TEXT REFERENCES papers(id) ON DELETE CASCADE,
    run_id TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    http_status INTEGER,
    error TEXT NOT NULL DEFAULT '',
    bytes INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_paper_attempts_paper ON paper_attempts(paper_id);
CREATE INDEX IF NOT EXISTS idx_paper_attempts_run ON paper_attempts(run_id);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    action TEXT NOT NULL,
    entity TEXT NOT NULL DEFAULT '',
    entity_id TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log(created_at DESC);

CREATE TABLE IF NOT EXISTS bot_runs (
    id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL CHECK (status IN ('running', 'ok', 'error')),
    model TEXT NOT NULL DEFAULT '',
    sources TEXT NOT NULL DEFAULT '',
    found INTEGER NOT NULL DEFAULT 0,
    new_count INTEGER NOT NULL DEFAULT 0,
    errors_count INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_bot_runs_started ON bot_runs(started_at DESC);

CREATE TABLE IF NOT EXISTS bot_findings (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    source TEXT NOT NULL,
    source_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    doi TEXT NOT NULL DEFAULT '',
    published TEXT NOT NULL DEFAULT '',
    topic TEXT NOT NULL DEFAULT 'otros',
    territory TEXT NOT NULL DEFAULT 'Global',
    evidence_type TEXT NOT NULL DEFAULT 'estudio',
    relevance INTEGER NOT NULL DEFAULT 0,
    key_finding TEXT NOT NULL DEFAULT '',
    caveat TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'nuevo' CHECK (status IN ('nuevo', 'guardado', 'descartado')),
    fingerprint TEXT NOT NULL UNIQUE,
    raw_json TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bot_findings_created ON bot_findings(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_bot_findings_status ON bot_findings(status);
CREATE INDEX IF NOT EXISTS idx_bot_findings_fingerprint ON bot_findings(fingerprint);

CREATE TABLE IF NOT EXISTS model_runs (
    id TEXT PRIMARY KEY,
    trigger TEXT NOT NULL DEFAULT 'manual',
    status TEXT NOT NULL CHECK (status IN ('running', 'ok', 'error')),
    version TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    n_train INTEGER,
    n_test INTEGER,
    depts_train INTEGER,
    depts_test INTEGER,
    auc_persistence REAL,
    auc_environmental REAL,
    f1_persistence REAL,
    f1_environmental REAL,
    r2_persistence REAL,
    r2_environmental REAL,
    mae_persistence REAL,
    mae_environmental REAL,
    panel_sha256 TEXT NOT NULL DEFAULT '',
    summary_json TEXT NOT NULL DEFAULT '',
    artifact_path TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT '',
    promoted INTEGER NOT NULL DEFAULT 0,
    promoted_at TEXT,
    promotion_reason TEXT NOT NULL DEFAULT '',
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_model_runs_started ON model_runs(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_model_runs_status ON model_runs(status);

-- Fase 2A (v7): conector SENAMHI. Tablas nuevas y aditivas; no modifican las
-- tablas base del observatorio, datasets ni el modelo.
CREATE TABLE IF NOT EXISTS senamhi_stations (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL DEFAULT 'senamhi',
    station_code TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    department TEXT NOT NULL DEFAULT 'DESCONOCIDO',
    department_code TEXT NOT NULL DEFAULT '',
    province TEXT NOT NULL DEFAULT '',
    district TEXT NOT NULL DEFAULT '',
    latitude REAL,
    longitude REAL,
    altitude_m REAL,
    network TEXT NOT NULL DEFAULT '',
    department_source TEXT NOT NULL DEFAULT 'unknown',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    raw_json TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_senamhi_stations_dept
    ON senamhi_stations(department_code, department);
CREATE INDEX IF NOT EXISTS idx_senamhi_stations_code
    ON senamhi_stations(station_code);

CREATE TABLE IF NOT EXISTS senamhi_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id TEXT NOT NULL REFERENCES senamhi_stations(id) ON DELETE CASCADE,
    variable TEXT NOT NULL,
    unit TEXT NOT NULL DEFAULT '',
    value REAL NOT NULL,
    observed_at TEXT NOT NULL,
    observed_date TEXT NOT NULL,
    observed_hour INTEGER,
    period_type TEXT NOT NULL CHECK (period_type IN ('instant', 'hourly', 'daily')),
    quality TEXT NOT NULL DEFAULT 'reportado_senamhi',
    source_url TEXT NOT NULL DEFAULT '',
    raw_hash TEXT NOT NULL DEFAULT '',
    raw_excerpt TEXT NOT NULL DEFAULT '',
    ingested_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (station_id, variable, observed_at, period_type)
);
CREATE INDEX IF NOT EXISTS idx_senamhi_obs_station
    ON senamhi_observations(station_id, variable, observed_at);
CREATE INDEX IF NOT EXISTS idx_senamhi_obs_date
    ON senamhi_observations(observed_date, variable);
CREATE INDEX IF NOT EXISTS idx_senamhi_obs_variable
    ON senamhi_observations(variable, observed_at DESC);

CREATE TABLE IF NOT EXISTS senamhi_monthly (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    level TEXT NOT NULL CHECK (level IN ('station', 'department')),
    station_id TEXT NOT NULL DEFAULT '',
    department TEXT NOT NULL DEFAULT 'DESCONOCIDO',
    department_code TEXT NOT NULL DEFAULT '',
    variable TEXT NOT NULL,
    year INTEGER NOT NULL,
    month INTEGER NOT NULL CHECK (month BETWEEN 1 AND 12),
    aggregation TEXT NOT NULL DEFAULT 'mean',
    unit TEXT NOT NULL DEFAULT '',
    value REAL,
    observations_count INTEGER NOT NULL DEFAULT 0,
    days_covered INTEGER NOT NULL DEFAULT 0,
    days_in_month INTEGER NOT NULL DEFAULT 0,
    missing_days INTEGER NOT NULL DEFAULT 0,
    coverage_pct REAL NOT NULL DEFAULT 0,
    stations_observed INTEGER NOT NULL DEFAULT 0,
    is_complete INTEGER NOT NULL DEFAULT 0 CHECK (is_complete IN (0, 1)),
    computed_at TEXT NOT NULL,
    UNIQUE (level, station_id, department, variable, year, month)
);
CREATE INDEX IF NOT EXISTS idx_senamhi_monthly_period
    ON senamhi_monthly(year DESC, month DESC, level);
CREATE INDEX IF NOT EXISTS idx_senamhi_monthly_dept
    ON senamhi_monthly(department_code, variable, year, month);

CREATE TABLE IF NOT EXISTS senamhi_runs (
    id TEXT PRIMARY KEY,
    trigger TEXT NOT NULL DEFAULT 'manual',
    status TEXT NOT NULL CHECK (status IN ('running', 'ok', 'partial', 'error')),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    duration_ms INTEGER,
    found INTEGER NOT NULL DEFAULT 0,
    new_count INTEGER NOT NULL DEFAULT 0,
    updated INTEGER NOT NULL DEFAULT 0,
    duplicates INTEGER NOT NULL DEFAULT 0,
    errors_count INTEGER NOT NULL DEFAULT 0,
    retries INTEGER NOT NULL DEFAULT 0,
    invalid_count INTEGER NOT NULL DEFAULT 0,
    stations_count INTEGER NOT NULL DEFAULT 0,
    variables_json TEXT NOT NULL DEFAULT '',
    sources_json TEXT NOT NULL DEFAULT '',
    errors_json TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT '',
    next_run_at TEXT,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    ip TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_senamhi_runs_started ON senamhi_runs(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_senamhi_runs_status ON senamhi_runs(status);

CREATE TABLE IF NOT EXISTS senamhi_raw (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES senamhi_runs(id) ON DELETE CASCADE,
    source_kind TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    fetched_at TEXT NOT NULL,
    http_status INTEGER NOT NULL DEFAULT 0,
    bytes INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    content_encoding TEXT NOT NULL DEFAULT 'zlib',
    content BLOB
);
CREATE INDEX IF NOT EXISTS idx_senamhi_raw_run ON senamhi_raw(run_id);
"""

# Columnas agregadas después de la primera versión del esquema. Se aplican con
# ALTER TABLE para no perder corridas existentes en instalaciones ya desplegadas.
MODEL_RUN_MIGRATIONS = {
    "promoted": "INTEGER NOT NULL DEFAULT 0",
    "promoted_at": "TEXT",
    "promotion_reason": "TEXT NOT NULL DEFAULT ''",
}

# Columnas aditivas para auditar la auto-aprobación por reglas deterministas.
# auto_approved = 1 solo cuando la regla aprobó el registro; auto_rule guarda
# la regla aplicada o el motivo por el que quedó pendiente.
EVIDENCE_RECORD_MIGRATIONS = {
    "auto_approved": "INTEGER NOT NULL DEFAULT 0",
    "auto_rule": "TEXT NOT NULL DEFAULT ''",
}

# Procedencia de documentos recuperados de fuentes open access (v6). Se añaden
# de forma aditiva para no perder documentos existentes.
DOCUMENT_MIGRATIONS = {
    "source": "TEXT NOT NULL DEFAULT ''",
    "source_url": "TEXT NOT NULL DEFAULT ''",
    "license": "TEXT NOT NULL DEFAULT ''",
    "doi": "TEXT NOT NULL DEFAULT ''",
    "pmid": "TEXT NOT NULL DEFAULT ''",
    "pmcid": "TEXT NOT NULL DEFAULT ''",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@contextmanager
def db(settings: Settings) -> Iterator[sqlite3.Connection]:
    settings.ensure_dirs()
    conn = sqlite3.connect(str(settings.db_path), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(settings: Settings) -> None:
    with db(settings) as conn:
        conn.executescript(SCHEMA)
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(model_runs)")}
        for name, ddl in MODEL_RUN_MIGRATIONS.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE model_runs ADD COLUMN {name} {ddl}")
        # Migración aditiva v5: auto-aprobación trazable en evidence_records.
        # Se añaden columnas si la tabla existía de una versión anterior.
        evidence_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(evidence_records)")
        }
        for name, ddl in EVIDENCE_RECORD_MIGRATIONS.items():
            if name not in evidence_columns:
                conn.execute(f"ALTER TABLE evidence_records ADD COLUMN {name} {ddl}")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_evidence_auto "
            "ON evidence_records(auto_approved, status)"
        )
        # Migración aditiva v5→v6: procedencia OA en documents y tablas papers,
        # paper_runs y paper_attempts. No borra datos previos.
        document_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(documents)")
        }
        for name, ddl in DOCUMENT_MIGRATIONS.items():
            if name not in document_columns:
                conn.execute(f"ALTER TABLE documents ADD COLUMN {name} {ddl}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_docs_doi ON documents(doi)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_docs_pmcid ON documents(pmcid)")
        # Migración aditiva v6→v7: tablas del conector SENAMHI (se crean con
        # SCHEMA; aquí solo se marca la versión sin tocar datos previos).
        conn.execute("PRAGMA user_version = 7")


def seed_admin(settings: Settings) -> None:
    """Crea el administrador inicial si no existe ningún usuario."""
    with db(settings) as conn:
        existing = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        if existing:
            return
        password = settings.admin_password
        generated = False
        if not password:
            password = secrets.token_urlsafe(12)
            generated = True
        stamp = now_iso()
        conn.execute(
            """INSERT INTO users (email, name, password_hash, role, active, created_at)
               VALUES (?, ?, ?, 'admin', 1, ?)""",
            (
                settings.admin_email.strip().lower(),
                settings.admin_name.strip() or "Administrador",
                hash_password(password),
                stamp,
            ),
        )
        if generated:
            secret_file = Path(settings.data_dir) / "admin_inicial.txt"
            secret_file.write_text(
                "Usuario administrador inicial\n"
                f"Correo: {settings.admin_email.strip().lower()}\n"
                f"Contraseña: {password}\n"
                "Cambia esta contraseña después de entrar y elimina este archivo.\n",
                encoding="utf-8",
            )
            try:
                secret_file.chmod(0o600)
            except OSError:
                pass
            log.warning("Administrador creado. Contraseña inicial en %s", secret_file)
        else:
            log.info("Administrador creado con la contraseña definida en OBS_ADMIN_PASSWORD.")
