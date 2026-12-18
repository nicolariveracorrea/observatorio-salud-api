"""API del Observatorio de Salud Territorial.

FastAPI + SQLite, sin ORM. Los datos y los documentos se centralizan aquí. El
reentrenamiento automático usa el panel estructurado y produce versiones
candidatas; opcionalmente puede añadir un feature de evidencia aprobada por
revisión humana. Una promoción automática con guardrails puede actualizar la
ficha activa del backend y la PWA, pero nunca el dashboard estático ni el
índice: esos solo cambian cuando se ejecuta su generador de forma deliberada.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict

from .bot import (
    FINDING_STATUSES,
    BotBusyError,
    BotDisabledError,
    BotManager,
    _save_finding_document,
    backfill_finding_documents,
    counts as bot_counts,
    finding_row,
    latest_run,
    mark_stale_runs,
)
from .config import Settings
from .db import db, init_db, now_iso, seed_admin
from .evidence import (
    EFFECT_DIRECTIONS,
    EVIDENCE_STATUSES,
    EvidenceBusyError,
    EvidenceError,
    EvidenceModelError,
    EvidenceUnavailableError,
    EvidenceUnreadableError,
    EvidenceUnsupportedError,
    EvidenceManager,
    SUPPORTED_SUFFIXES,
    AUTO_APPROVE_RULE_VERSION,
    AUTO_APPROVE_YEAR_MAX,
    AUTO_APPROVE_YEAR_MIN,
    approval_counts as evidence_approval_counts,
    approve_pending_bulk as approve_evidence_bulk,
    auto_approve_pending_records as auto_approve_evidence_records,
    claim_document as claim_evidence_document,
    counts as evidence_counts,
    document_state_counts as evidence_document_counts,
    export_csv as evidence_csv,
    extract_document_evidence as run_evidence_extraction,
    finish_document_error as finish_evidence_document_error,
    finish_document_success as finish_evidence_document_success,
    get_record as get_evidence_record,
    latest_evidence_run,
    list_records as list_evidence_records,
    mark_stale_evidence_runs,
    normalize_territory as normalize_evidence_territory,
    queue_document_conn as queue_evidence_document_conn,
    recover_stale_evidence,
    save_extraction as save_evidence_extraction,
    update_record as update_evidence_record,
)
from .ingest import DEPARTMENTS, DEPT_BY_CODE, INDICATORS, parse_upload, resolve_department
from .papers import (
    PapersBusyError,
    PapersManager,
    PapersUnavailableError,
    build_report_payload as paper_report_payload,
    build_status_payload as paper_status_payload,
    export_report_csv as paper_report_csv,
    mark_stale_paper_runs,
    paper_statistics,
    papers_available,
    recover_stale_papers,
)
from .senamhi import (
    SenamhiBusyError,
    SenamhiManager,
    SenamhiUnavailableError,
    list_monthly as list_senamhi_monthly,
    list_observations as list_senamhi_observations,
    list_senamhi_runs,
    mark_stale_senamhi_runs,
    senamhi_available,
    senamhi_status_payload,
)
from .security import (
    ROLE_RANK,
    hash_password,
    hash_token,
    is_expired,
    new_session_token,
    session_expiry,
    verify_password,
)
from .storage import clean_filename, delete_stored, path_for, save_bytes
from .training import (
    TrainingBusyError,
    TrainingManager,
    TrainingUnavailableError,
    evidence_progress,
    latest_model_run,
    list_model_runs,
    mark_stale_model_runs,
    reconcile_model_promotion,
    training_available,
)

log = logging.getLogger("observatorio.api")
STATIC_DIR = Path(__file__).resolve().parent / "static"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
LOGIN_WINDOW_SECONDS = 300
LOGIN_MAX_FAILURES = 5
_LOGIN_FAILURES: dict[str, list[float]] = {}


class LoginIn(BaseModel):
    email: str
    password: str


class ChangePasswordIn(BaseModel):
    current_password: str
    new_password: str


class UserCreateIn(BaseModel):
    email: str
    name: str
    password: str
    role: str = "lector"


class UserPatchIn(BaseModel):
    name: str | None = None
    role: str | None = None
    active: bool | None = None
    password: str | None = None


class BotFindingPatchIn(BaseModel):
    status: str


class EvidencePatchIn(BaseModel):
    """Cambios de revisión. Solo se aplican los campos enviados."""

    model_config = ConfigDict(extra="forbid")

    status: str | None = None
    territory: str | None = None
    year: int | None = None
    study_type: str | None = None
    exposure: str | None = None
    outcome: str | None = None
    effect_direction: str | None = None
    effect_size: float | None = None
    effect_unit: str | None = None
    ci_low: float | None = None
    ci_high: float | None = None
    population: str | None = None
    key_finding: str | None = None
    quote: str | None = None
    confidence: int | None = None
    review_notes: str | None = None


class EvidenceBulkApproveIn(BaseModel):
    """Aprobación en bloque con confirmación explícita y solo de pendientes."""

    model_config = ConfigDict(extra="forbid")

    ids: list[int] = []
    all_visible: bool = False
    territory: str | None = None
    document_id: str | None = None
    review_notes: str | None = None
    confirm: bool = False


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _public_user(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    return {
        "id": data["id"],
        "email": data["email"],
        "name": data["name"],
        "role": data["role"],
        "active": bool(data["active"]),
        "created_at": data["created_at"],
        "last_login": data.get("last_login"),
    }


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()[:80]
    return (request.client.host if request.client else "")[:80]


def _login_key(request: Request, email: str) -> str:
    return f"{_client_ip(request)}|{email.lower().strip()}"


def _check_login_rate(key: str) -> None:
    now = time.monotonic()
    attempts = [t for t in _LOGIN_FAILURES.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
    _LOGIN_FAILURES[key] = attempts
    if len(attempts) >= LOGIN_MAX_FAILURES:
        raise HTTPException(
            status_code=429,
            detail="Demasiados intentos fallidos. Espera unos minutos antes de volver a intentar.",
        )


def _record_login_failure(key: str) -> None:
    _LOGIN_FAILURES.setdefault(key, []).append(time.monotonic())


def _clear_login_failures(key: str) -> None:
    _LOGIN_FAILURES.pop(key, None)


def _bearer(authorization: str | None) -> str | None:
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    token = authorization[7:].strip()
    return token or None


def _current_user(request: Request, authorization: str | None) -> dict[str, Any]:
    token = _bearer(authorization)
    if not token:
        raise HTTPException(status_code=401, detail="Inicia sesión para continuar.")
    settings: Settings = request.app.state.settings
    with db(settings) as conn:
        row = conn.execute(
            """SELECT u.*, s.expires_at AS session_expires
               FROM sessions s JOIN users u ON u.id = s.user_id
               WHERE s.token_hash = ?""",
            (hash_token(token),),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=401, detail="La sesión no es válida.")
        if not row["active"]:
            raise HTTPException(status_code=401, detail="La sesión ya no es válida.")
        if is_expired(row["session_expires"]):
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (hash_token(token),))
            raise HTTPException(status_code=401, detail="La sesión expiró. Inicia sesión de nuevo.")
        return _public_user(row)


def _require_role(user: dict[str, Any], minimum: str) -> None:
    if ROLE_RANK.get(user["role"], 0) < ROLE_RANK[minimum]:
        raise HTTPException(status_code=403, detail="No tienes permisos para esta acción.")


def _audit(
    conn: sqlite3.Connection,
    user_id: int | None,
    action: str,
    entity: str = "",
    entity_id: str = "",
    detail: str = "",
    ip: str = "",
) -> None:
    conn.execute(
        """INSERT INTO audit_log (user_id, action, entity, entity_id, detail, ip, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (user_id, action, entity, entity_id, detail[:1000], ip, now_iso()),
    )


def _dataset_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    return {
        "id": data["id"],
        "name": data["name"],
        "description": data["description"],
        "year": data["year"],
        "source": data["source"],
        "status": data["status"],
        "checksum": data["checksum"],
        "row_count": data["row_count"],
        "error_count": data["error_count"],
        "uploaded_by": data["uploaded_by"],
        "uploader_name": data.get("uploader_name", ""),
        "created_at": data["created_at"],
        "published_at": data.get("published_at"),
    }


def _document_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    return {
        "id": data["id"],
        "title": data["title"],
        "authors": data["authors"],
        "year": data["year"],
        "territory": data["territory"],
        "topic": data["topic"],
        "filename": data["filename"],
        "content_type": data["content_type"],
        "size": data["size"],
        "sha256": data["sha256"],
        "notes": data["notes"],
        "uploaded_by": data["uploaded_by"],
        "uploader_name": data.get("uploader_name", ""),
        "created_at": data["created_at"],
        "source": data.get("source", ""),
        "source_url": data.get("source_url", ""),
        "license": data.get("license", ""),
        "doi": data.get("doi", ""),
        "pmid": data.get("pmid", ""),
        "pmcid": data.get("pmcid", ""),
        "evidence_status": data.get("evidence_status"),
        "evidence_error": data.get("evidence_error", ""),
        "evidence_attempts": data.get("evidence_attempts", 0),
        "evidence_records": data.get("evidence_records", 0),
    }


def _evidence_text(value: str | None, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _summary_source(path: Path, settings: Settings) -> str:
    root = Path(settings.base_dir).parent
    return str(path.relative_to(root)) if path.is_relative_to(root) else str(path)


def _read_summary(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _model_payload(settings: Settings) -> dict[str, Any]:
    # La ficha promovida manda. El resumen base versionado sigue siendo el
    # respaldo si la promoción automática todavía no se ejecutó.
    candidates: list[Path] = []
    if settings.model_active_summary_path:
        candidates.append(Path(settings.model_active_summary_path))
    if settings.model_summary_path:
        candidates.append(Path(settings.model_summary_path))

    found_path: Path | None = None
    summary: dict[str, Any] | None = None
    for path in candidates:
        if not path.exists():
            continue
        data = _read_summary(path)
        if data is not None:
            found_path, summary = path, data
            break
    if summary is None or found_path is None:
        if any(path.exists() for path in candidates):
            return {"available": False, "message": "El resumen del modelo no se pudo leer."}
        return {
            "available": False,
            "message": "Todavía no hay un resumen de evaluación del modelo en el servidor.",
        }
    return {
        "available": True,
        "source": _summary_source(found_path, settings),
        "summary": summary,
        "version": summary.get("version"),
        "promoted": bool(summary.get("promoted")),
        "promoted_at": summary.get("promoted_at"),
        "promotion_reason": summary.get("promotion_reason", ""),
    }


def _dataset_year(records: list[dict[str, Any]], requested: int | None) -> int | None:
    if requested is not None:
        return requested
    years = {int(r["year"]) for r in records if r.get("year") is not None}
    return years.pop() if len(years) == 1 else None


def create_app(settings_override: Settings | None = None) -> FastAPI:
    settings = settings_override or Settings.from_env()
    bot_manager = BotManager(settings)
    training_manager = TrainingManager(settings)
    evidence_manager = EvidenceManager(settings)
    evidence_manager.training_manager = training_manager
    papers_manager = PapersManager(settings)
    papers_manager.evidence_manager = evidence_manager
    senamhi_manager = SenamhiManager(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings.ensure_dirs()
        init_db(settings)
        seed_admin(settings)
        mark_stale_runs(settings)
        mark_stale_model_runs(settings)
        mark_stale_evidence_runs(settings)
        recover_stale_evidence(settings)
        mark_stale_paper_runs(settings)
        recover_stale_papers(settings)
        mark_stale_senamhi_runs(settings)
        try:
            # Candidatos creados antes de la promoción automática: si cumplen
            # los guardrails, se promueven al arrancar sin intervención humana.
            reconcile_model_promotion(settings)
        except Exception:  # noqa: BLE001 - no debe impedir el arranque
            log.exception("No se pudo conciliar la promoción automática del modelo")
        try:
            backfill_finding_documents(settings)
        except Exception:  # noqa: BLE001 - el volcado no debe impedir el arranque
            log.exception("No se pudieron volcar los hallazgos del bot a Documentos")
        app.state.settings = settings
        app.state.bot = bot_manager
        app.state.training = training_manager
        app.state.evidence = evidence_manager
        app.state.papers = papers_manager
        app.state.senamhi = senamhi_manager
        bot_manager.start_autorun()
        training_manager.start_autorun()
        evidence_manager.start_autorun()
        senamhi_manager.start_autorun()
        try:
            yield
        finally:
            await senamhi_manager.shutdown()
            await bot_manager.shutdown()
            await training_manager.shutdown()
            await evidence_manager.shutdown()
            await papers_manager.shutdown()

    app = FastAPI(
        title=settings.app_name,
        version=settings.version,
        description="API para centralizar datos, documentos y trazabilidad del Observatorio de Salud Territorial.",
        lifespan=lifespan,
        docs_url="/api/docs" if settings.env != "production" else None,
        redoc_url="/api/redoc" if settings.env != "production" else None,
    )
    app.state.settings = settings
    app.state.bot = bot_manager
    app.state.training = training_manager
    app.state.evidence = evidence_manager
    app.state.papers = papers_manager
    app.state.senamhi = senamhi_manager

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.allowed_origins),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
            "object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'",
        )
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        if settings.env == "production":
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response

    @app.exception_handler(sqlite3.Error)
    async def sqlite_error_handler(request: Request, exc: sqlite3.Error):
        log.exception("Error SQLite en %s", request.url.path)
        return JSONResponse(
            status_code=500,
            content={"detail": "No se pudo completar la operación en la base de datos."},
        )

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    def index():
        target = STATIC_DIR / "index.html"
        if not target.exists():
            raise HTTPException(status_code=503, detail="La interfaz administrativa no está instalada.")
        return FileResponse(target, media_type="text/html")

    @app.get("/api/health")
    def health(request: Request):
        database = "ok"
        try:
            with db(settings) as conn:
                conn.execute("SELECT 1").fetchone()
        except sqlite3.Error:
            database = "error"
        return {
            "status": "ok" if database == "ok" else "degraded",
            "service": "observatorio-salud-api",
            "version": settings.version,
            "env": settings.env,
            "database": database,
            "radar_interval_minutes": settings.bot_interval_minutes,
            "evidence_autorun": bool(settings.evidence_autorun),
            "evidence_interval_minutes": settings.evidence_interval_minutes,
            "evidence_auto_approve": bool(settings.evidence_auto_approve),
            "evidence_auto_approve_min_confidence": int(
                settings.evidence_auto_approve_min_confidence
            ),
            "evidence_auto_approve_rule": AUTO_APPROVE_RULE_VERSION,
            "model_evidence_enabled": bool(settings.model_evidence),
            "papers_enabled": bool(settings.papers_enabled),
            "papers_available": bool(papers_available()),
            "papers_running": bool(papers_manager.running),
            "senamhi_enabled": bool(settings.senamhi_enabled),
            "senamhi_available": bool(senamhi_available()),
            "senamhi_running": bool(senamhi_manager.running),
            "senamhi_autorun": bool(settings.senamhi_autorun),
            "senamhi_interval_minutes": int(settings.senamhi_interval_minutes),
            "time": _now(),
        }

    # ------------------------------------------------------------------ auth
    @app.post("/api/auth/login")
    def login(payload: LoginIn, request: Request):
        email = payload.email.strip().lower()
        key = _login_key(request, email)
        _check_login_rate(key)
        with db(settings) as conn:
            row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
            if row is None or not verify_password(payload.password, row["password_hash"]):
                _record_login_failure(key)
                raise HTTPException(status_code=401, detail="Correo o contraseña incorrectos.")
            if not row["active"]:
                raise HTTPException(status_code=401, detail="La sesión ya no es válida.")
            token = new_session_token()
            expires = session_expiry(settings.session_hours).isoformat()
            conn.execute(
                """INSERT INTO sessions (token_hash, user_id, created_at, expires_at, ip, user_agent)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    hash_token(token),
                    row["id"],
                    now_iso(),
                    expires,
                    _client_ip(request),
                    request.headers.get("user-agent", "")[:300],
                ),
            )
            conn.execute("UPDATE users SET last_login = ? WHERE id = ?", (now_iso(), row["id"]))
            _audit(conn, row["id"], "auth.login", "usuario", str(row["id"]), "", _client_ip(request))
            _clear_login_failures(key)
            return {
                "token": token,
                "token_type": "bearer",
                "expires_at": expires,
                "user": _public_user(row),
            }

    @app.post("/api/auth/logout")
    def logout(request: Request, authorization: str | None = Header(None)):
        user = _current_user(request, authorization)
        token = _bearer(authorization) or ""
        with db(settings) as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (hash_token(token),))
            _audit(conn, user["id"], "auth.logout", "usuario", str(user["id"]), "", _client_ip(request))
        return {"message": "Sesión cerrada."}

    @app.get("/api/auth/me")
    def me(request: Request, authorization: str | None = Header(None)):
        return _current_user(request, authorization)

    @app.post("/api/auth/change-password")
    def change_password(
        payload: ChangePasswordIn,
        request: Request,
        authorization: str | None = Header(None),
    ):
        user = _current_user(request, authorization)
        with db(settings) as conn:
            row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user["id"],)).fetchone()
            if row is None or not verify_password(payload.current_password, row["password_hash"]):
                raise HTTPException(status_code=400, detail="La contraseña actual no es correcta.")
            try:
                new_hash = hash_password(payload.new_password)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (new_hash, user["id"]))
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
            _audit(conn, user["id"], "auth.change_password", "usuario", str(user["id"]), "", _client_ip(request))
        return {"message": "Contraseña actualizada. Vuelve a iniciar sesión."}

    # ------------------------------------------------------------------ meta
    @app.get("/api/meta")
    def meta(request: Request, authorization: str | None = Header(None)):
        _current_user(request, authorization)
        return {
            "indicators": [
                {
                    "key": key,
                    "label": value["label"],
                    "short": value["short"],
                    "unit": value["unit"],
                    "decimals": value["decimals"],
                    "annual": value["annual"],
                    "min": value["min"],
                    "max": value["max"],
                }
                for key, value in INDICATORS.items()
            ],
            "departments": [{"ubigeo": code, "name": name} for code, name in DEPARTMENTS],
            "territories": [{"code": "TODOS", "name": "Todo el país"}]
            + [{"code": code, "name": name} for code, name in DEPARTMENTS],
        }

    # ------------------------------------------------------------------ stats
    @app.get("/api/stats")
    def stats(request: Request, authorization: str | None = Header(None)):
        user = _current_user(request, authorization)
        with db(settings) as conn:
            counts = {
                "datasets": conn.execute("SELECT COUNT(*) AS n FROM datasets").fetchone()["n"],
                "published": conn.execute("SELECT COUNT(*) AS n FROM datasets WHERE status = 'publicado'").fetchone()["n"],
                "observations": conn.execute("SELECT COUNT(*) AS n FROM observations").fetchone()["n"],
                "documents": conn.execute("SELECT COUNT(*) AS n FROM documents").fetchone()["n"],
                "documents_bytes": conn.execute("SELECT COALESCE(SUM(size),0) AS n FROM documents").fetchone()["n"],
                "users": conn.execute("SELECT COUNT(*) AS n FROM users WHERE active = 1").fetchone()["n"],
                "errors": conn.execute("SELECT COUNT(*) AS n FROM dataset_errors").fetchone()["n"],
            }
            evidence = evidence_counts(settings)
            approvals = evidence_approval_counts(settings)
            counts["evidence_pending"] = evidence["pendiente"]
            counts["evidence_approved"] = evidence["aprobado"]
            counts["evidence_approved_auto"] = approvals["auto_approved"]
            counts["evidence_approved_manual"] = approvals["manual_approved"]
            doc_evidence = evidence_document_counts(settings)
            counts["evidence_documents_pending"] = doc_evidence["queued_for_extraction"]
            counts["evidence_documents_errors"] = doc_evidence["error"]
            last_dataset = conn.execute(
                """SELECT d.*, u.name AS uploader_name FROM datasets d
                   LEFT JOIN users u ON u.id = d.uploaded_by
                   ORDER BY d.created_at DESC LIMIT 1"""
            ).fetchone()
            last_document = conn.execute(
                """SELECT d.*, u.name AS uploader_name FROM documents d
                   LEFT JOIN users u ON u.id = d.uploaded_by
                   ORDER BY d.created_at DESC LIMIT 1"""
            ).fetchone()
        model = _model_payload(settings)
        return {
            "counts": counts,
            "last_dataset": _dataset_row(last_dataset) if last_dataset else None,
            "last_document": _document_row(last_document) if last_document else None,
            "model": {
                "available": model["available"],
                "message": model.get("message", ""),
            },
            "user": user,
            "public_dashboard_url": settings.public_dashboard_url,
        }

    # --------------------------------------------------------------- datasets
    @app.get("/api/datasets")
    def list_datasets(
        request: Request,
        authorization: str | None = Header(None),
        limit: int = Query(100, ge=1, le=200),
    ):
        _current_user(request, authorization)
        with db(settings) as conn:
            rows = conn.execute(
                """SELECT d.*, u.name AS uploader_name FROM datasets d
                   LEFT JOIN users u ON u.id = d.uploaded_by
                   ORDER BY d.created_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return {"items": [_dataset_row(row) for row in rows], "count": len(rows)}

    @app.post("/api/datasets", status_code=201)
    async def upload_dataset(
        request: Request,
        authorization: str | None = Header(None),
        name: str = Form(""),
        description: str = Form(""),
        year: str = Form(""),
        source: str = Form(""),
        file: UploadFile = File(...),
    ):
        user = _current_user(request, authorization)
        _require_role(user, "analista")
        filename = clean_filename(file.filename or "datos.csv")
        if not filename.lower().endswith((".csv", ".xlsx")):
            raise HTTPException(status_code=422, detail="Formato no soportado. Usa CSV o XLSX.")
        maximum = settings.max_dataset_mb * 1024 * 1024
        raw = await file.read(maximum + 1)
        if len(raw) > maximum:
            raise HTTPException(status_code=413, detail=f"El archivo supera {settings.max_dataset_mb} MB.")
        if not raw:
            raise HTTPException(status_code=422, detail="El archivo está vacío.")
        try:
            parsed = parse_upload(filename, raw, default_source=source.strip() or "Carga manual")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if not parsed.records:
            raise HTTPException(
                status_code=422,
                detail={"message": "No hay filas válidas para importar.", "errors": parsed.errors[:20]},
            )
        requested_year: int | None = None
        if year.strip():
            try:
                requested_year = int(year)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="El año debe ser numérico.") from exc
        dataset_year = _dataset_year(parsed.records, requested_year)
        dataset_id = "ds_" + uuid.uuid4().hex[:16]
        stamp = now_iso()
        checksum = hashlib.sha256(raw).hexdigest()
        title = (name.strip() or Path(filename).stem)[:160]
        with db(settings) as conn:
            conn.execute(
                """INSERT INTO datasets
                   (id, name, description, year, source, status, checksum, row_count,
                    error_count, uploaded_by, created_at)
                   VALUES (?, ?, ?, ?, ?, 'validado', ?, ?, ?, ?, ?)""",
                (
                    dataset_id,
                    title,
                    description.strip()[:2000],
                    dataset_year,
                    (source.strip() or "Carga manual")[:200],
                    checksum,
                    len(parsed.records),
                    len(parsed.errors),
                    user["id"],
                    stamp,
                ),
            )
            if parsed.errors:
                conn.executemany(
                    "INSERT INTO dataset_errors (dataset_id, row_number, message) VALUES (?, ?, ?)",
                    [(dataset_id, None, message[:500]) for message in parsed.errors[:500]],
                )
            conn.executemany(
                """INSERT INTO observations
                   (dataset_id, ubigeo, department, year, month, indicator, value, source, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        dataset_id,
                        record["ubigeo"],
                        DEPT_BY_CODE[record["ubigeo"]],
                        record["year"],
                        record["month"],
                        record["indicator"],
                        record["value"],
                        (record.get("source") or "Carga manual")[:200],
                        stamp,
                    )
                    for record in parsed.records
                ],
            )
            _audit(
                conn,
                user["id"],
                "dataset.upload",
                "dataset",
                dataset_id,
                f"{filename} · {len(parsed.records)} filas válidas · {len(parsed.errors)} errores",
                _client_ip(request),
            )
            row = conn.execute(
                """SELECT d.*, u.name AS uploader_name FROM datasets d
                   LEFT JOIN users u ON u.id = d.uploaded_by WHERE d.id = ?""",
                (dataset_id,),
            ).fetchone()
        return {
            "dataset": _dataset_row(row),
            "valid_rows": len(parsed.records),
            "errors": parsed.errors[:20],
            "ignored": parsed.ignored,
            "duplicates": parsed.duplicates,
        }

    @app.get("/api/datasets/{dataset_id}")
    def get_dataset(
        dataset_id: str,
        request: Request,
        authorization: str | None = Header(None),
    ):
        _current_user(request, authorization)
        with db(settings) as conn:
            row = conn.execute(
                """SELECT d.*, u.name AS uploader_name FROM datasets d
                   LEFT JOIN users u ON u.id = d.uploaded_by WHERE d.id = ?""",
                (dataset_id,),
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Dataset no encontrado.")
            errors = conn.execute(
                "SELECT row_number, message FROM dataset_errors WHERE dataset_id = ? LIMIT 200",
                (dataset_id,),
            ).fetchall()
            observations = conn.execute(
                """SELECT ubigeo, department, year, month, indicator, value, source
                   FROM observations WHERE dataset_id = ?
                   ORDER BY year, month, ubigeo LIMIT 300""",
                (dataset_id,),
            ).fetchall()
            total = conn.execute(
                "SELECT COUNT(*) AS n FROM observations WHERE dataset_id = ?", (dataset_id,)
            ).fetchone()["n"]
        return {
            "dataset": _dataset_row(row),
            "errors": [dict(item) for item in errors],
            "observations": [dict(item) for item in observations],
            "observations_total": total,
        }

    @app.post("/api/datasets/{dataset_id}/publish")
    def publish_dataset(
        dataset_id: str,
        request: Request,
        authorization: str | None = Header(None),
    ):
        user = _current_user(request, authorization)
        _require_role(user, "admin")
        with db(settings) as conn:
            row = conn.execute("SELECT * FROM datasets WHERE id = ?", (dataset_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Dataset no encontrado.")
            conn.execute(
                "UPDATE datasets SET status = 'publicado', published_at = ? WHERE id = ?",
                (now_iso(), dataset_id),
            )
            _audit(conn, user["id"], "dataset.publish", "dataset", dataset_id, row["name"], _client_ip(request))
            updated = conn.execute("SELECT * FROM datasets WHERE id = ?", (dataset_id,)).fetchone()
        return _dataset_row(updated)

    @app.delete("/api/datasets/{dataset_id}")
    def delete_dataset(
        dataset_id: str,
        request: Request,
        authorization: str | None = Header(None),
    ):
        user = _current_user(request, authorization)
        _require_role(user, "admin")
        with db(settings) as conn:
            row = conn.execute("SELECT * FROM datasets WHERE id = ?", (dataset_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Dataset no encontrado.")
            conn.execute("DELETE FROM datasets WHERE id = ?", (dataset_id,))
            _audit(conn, user["id"], "dataset.delete", "dataset", dataset_id, row["name"], _client_ip(request))
        return {"message": "Dataset eliminado."}

    @app.get("/api/datasets/{dataset_id}/observations")
    def dataset_observations(
        dataset_id: str,
        request: Request,
        authorization: str | None = Header(None),
        limit: int = Query(200, ge=1, le=1000),
        offset: int = Query(0, ge=0),
    ):
        _current_user(request, authorization)
        with db(settings) as conn:
            exists = conn.execute("SELECT 1 FROM datasets WHERE id = ?", (dataset_id,)).fetchone()
            if not exists:
                raise HTTPException(status_code=404, detail="Dataset no encontrado.")
            rows = conn.execute(
                """SELECT ubigeo, department, year, month, indicator, value, source
                   FROM observations WHERE dataset_id = ?
                   ORDER BY year, month, ubigeo LIMIT ? OFFSET ?""",
                (dataset_id, limit, offset),
            ).fetchall()
        return {"items": [dict(item) for item in rows], "limit": limit, "offset": offset}

    # -------------------------------------------------------------- documents
    @app.get("/api/documents")
    def list_documents(
        request: Request,
        authorization: str | None = Header(None),
        search: str = Query("", max_length=120),
        territory: str = Query("", max_length=80),
        limit: int = Query(100, ge=1, le=200),
    ):
        _current_user(request, authorization)
        clauses = []
        params: list[Any] = []
        if search.strip():
            clauses.append("(d.title LIKE ? OR d.authors LIKE ? OR d.topic LIKE ? OR d.notes LIKE ? OR d.filename LIKE ?)")
            like = f"%{search.strip()}%"
            params.extend([like] * 5)
        if territory.strip():
            if territory.strip().upper() == "TODOS":
                clauses.append("d.territory = 'TODOS'")
            else:
                code = resolve_department(territory)
                if not code:
                    raise HTTPException(status_code=422, detail="Territorio no reconocido.")
                clauses.append("d.territory = ?")
                params.append(DEPT_BY_CODE[code])
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        with db(settings) as conn:
            rows = conn.execute(
                f"""SELECT d.*, u.name AS uploader_name,
                           s.status AS evidence_status, s.last_error AS evidence_error,
                           s.attempts AS evidence_attempts,
                           (SELECT COUNT(*) FROM evidence_records e
                            WHERE e.document_id = d.id) AS evidence_records
                    FROM documents d
                    LEFT JOIN users u ON u.id = d.uploaded_by
                    LEFT JOIN evidence_document_state s ON s.document_id = d.id
                    {where} ORDER BY d.created_at DESC LIMIT ?""",
                params,
            ).fetchall()
        return {"items": [_document_row(row) for row in rows], "count": len(rows)}

    @app.post("/api/documents", status_code=201)
    async def upload_document(
        request: Request,
        authorization: str | None = Header(None),
        title: str = Form(""),
        authors: str = Form(""),
        year: str = Form(""),
        territory: str = Form("TODOS"),
        topic: str = Form(""),
        notes: str = Form(""),
        file: UploadFile = File(...),
    ):
        user = _current_user(request, authorization)
        _require_role(user, "analista")
        filename = clean_filename(file.filename or "documento")
        maximum = settings.max_doc_mb * 1024 * 1024
        raw = await file.read(maximum + 1)
        if len(raw) > maximum:
            raise HTTPException(status_code=413, detail=f"El archivo supera {settings.max_doc_mb} MB.")
        if not raw:
            raise HTTPException(status_code=422, detail="El archivo está vacío.")
        territory_value = "TODOS"
        if territory.strip() and territory.strip().upper() != "TODOS":
            code = resolve_department(territory)
            if not code:
                raise HTTPException(status_code=422, detail="Territorio no reconocido.")
            territory_value = DEPT_BY_CODE[code]
        year_value: int | None = None
        if year.strip():
            try:
                year_value = int(year)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="El año debe ser numérico.") from exc
            if not 1900 <= year_value <= 2035:
                raise HTTPException(status_code=422, detail="El año debe estar entre 1900 y 2035.")
        stored = save_bytes(settings, filename, raw)
        document_id = "doc_" + uuid.uuid4().hex[:16]
        try:
            with db(settings) as conn:
                conn.execute(
                    """INSERT INTO documents
                       (id, title, authors, year, territory, topic, filename, content_type,
                        size, sha256, storage_name, notes, uploaded_by, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        document_id,
                        (title.strip() or filename)[:200],
                        authors.strip()[:300],
                        year_value,
                        territory_value,
                        topic.strip()[:160],
                        filename,
                        stored.content_type,
                        stored.size,
                        stored.sha256,
                        stored.storage_name,
                        notes.strip()[:2000],
                        user["id"],
                        now_iso(),
                    ),
                )
                queue_evidence_document_conn(conn, document_id)
                _audit(
                    conn,
                    user["id"],
                    "document.upload",
                    "documento",
                    document_id,
                    f"{filename} · {stored.size} bytes · en cola de evidencia",
                    _client_ip(request),
                )
                row = conn.execute(
                    """SELECT d.*, u.name AS uploader_name,
                              s.status AS evidence_status, s.last_error AS evidence_error,
                              s.attempts AS evidence_attempts,
                              (SELECT COUNT(*) FROM evidence_records e
                               WHERE e.document_id = d.id) AS evidence_records
                       FROM documents d
                       LEFT JOIN users u ON u.id = d.uploaded_by
                       LEFT JOIN evidence_document_state s ON s.document_id = d.id
                       WHERE d.id = ?""",
                    (document_id,),
                ).fetchone()
        except Exception:
            delete_stored(settings, stored.storage_name)
            raise
        # Si es viable, la extracción arranca en segundo plano; si hay otra
        # en curso o falta la clave, el documento queda pendiente para el
        # scheduler o el botón del panel.
        suffix = Path(filename).suffix.lower()
        if (
            settings.evidence_autorun
            and settings.nvidia_api_key
            and suffix in SUPPORTED_SUFFIXES
        ):
            manager: EvidenceManager = request.app.state.evidence
            if not manager.running:
                try:
                    manager.start(
                        trigger="upload",
                        user_id=user["id"],
                        ip=_client_ip(request),
                        document_ids=[document_id],
                    )
                except EvidenceBusyError:
                    pass
                except Exception:  # noqa: BLE001 - la subida ya quedó guardada
                    log.exception("No se pudo lanzar la extracción en segundo plano")
        return _document_row(row)

    @app.get("/api/documents/{document_id}/download")
    def download_document(
        document_id: str,
        request: Request,
        authorization: str | None = Header(None),
    ):
        _current_user(request, authorization)
        with db(settings) as conn:
            row = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Documento no encontrado.")
        path = path_for(settings, row["storage_name"])
        if not path.exists():
            raise HTTPException(status_code=404, detail="El archivo ya no está en el servidor.")
        return FileResponse(
            path,
            media_type=row["content_type"] or "application/octet-stream",
            filename=row["filename"],
        )

    @app.delete("/api/documents/{document_id}")
    def delete_document(
        document_id: str,
        request: Request,
        authorization: str | None = Header(None),
    ):
        user = _current_user(request, authorization)
        _require_role(user, "admin")
        with db(settings) as conn:
            row = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Documento no encontrado.")
            conn.execute("DELETE FROM documents WHERE id = ?", (document_id,))
            _audit(
                conn, user["id"], "document.delete", "documento", document_id,
                row["filename"], _client_ip(request),
            )
        delete_stored(settings, row["storage_name"])
        return {"message": "Documento eliminado."}

    # -------------------------------------------------------------- evidencia
    @app.post("/api/documents/{document_id}/extract-evidence")
    async def extract_evidence(
        document_id: str,
        request: Request,
        authorization: str | None = Header(None),
    ):
        user = _current_user(request, authorization)
        _require_role(user, "analista")
        manager: EvidenceManager = request.app.state.evidence
        if manager.running:
            raise HTTPException(
                status_code=409,
                detail="Ya hay una extracción de evidencia en curso. Espera a que termine.",
            )
        with db(settings) as conn:
            row = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Documento no encontrado.")
        document = dict(row)
        if not claim_evidence_document(settings, document_id):
            raise HTTPException(
                status_code=409,
                detail="El documento ya se está procesando. Espera a que termine.",
            )
        try:
            result = await run_evidence_extraction(settings, document)
        except EvidenceError as exc:  # noqa: BLE001 - error controlado del pipeline
            permanent = isinstance(exc, (EvidenceUnreadableError, EvidenceUnsupportedError))
            finish_evidence_document_error(
                settings, document_id, str(exc), permanent=permanent
            )
            with db(settings) as conn:
                _audit(
                    conn,
                    user["id"],
                    "evidence.extract",
                    "documento",
                    document_id,
                    f"error: {str(exc)[:300]} · {document['filename']}",
                    _client_ip(request),
                )
            if isinstance(exc, EvidenceUnavailableError):
                status_code = 503
            elif isinstance(exc, EvidenceModelError):
                status_code = 502
            else:
                status_code = 422
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        except Exception:
            finish_evidence_document_error(
                settings, document_id, "Error inesperado al extraer evidencia.", permanent=False
            )
            raise

        created, replaced = save_evidence_extraction(settings, document_id, result)
        auto_result = auto_approve_evidence_records(settings, document_id)
        finish_evidence_document_success(
            settings, document_id, created=created, model=result.model
        )
        auto_approved = int(auto_result.get("approved", 0))
        if created and auto_approved:
            message = (
                f"{created} registro(s) creado(s): {auto_approved} auto-aprobado(s) por "
                "regla automática y el resto pendiente de revisión humana. "
                "La auto-aprobación es revisable y solo la evidencia aprobada puede usarse."
            )
        elif created:
            message = (
                f"{created} registro(s) pendiente(s) de revisión. "
                "La extracción es automática; solo la evidencia aprobada puede usarse."
            )
        else:
            message = (
                "El modelo no encontró evidencia estructurada en este documento. "
                "No se guardaron registros de relleno."
            )
        with db(settings) as conn:
            _audit(
                conn,
                user["id"],
                "evidence.extract",
                "documento",
                document_id,
                f"{created} registro(s) creado(s), {auto_approved} auto-aprobado(s), "
                f"{replaced} pendiente(s) reemplazado(s) · "
                f"modelo {result.model or '—'} · {document['filename']}",
                _client_ip(request),
            )
        manager.maybe_schedule_training(auto_result)
        if created and auto_approved:
            status_value = "aprobado" if auto_result.get("pending") == 0 else "pendiente"
        else:
            status_value = "pendiente" if created else "sin_registros"
        return {
            "document_id": document_id,
            "created": created,
            "auto_approved": auto_approved,
            "auto_approve_pending": int(auto_result.get("pending", 0)),
            "auto_approve": auto_result,
            "replaced_pending": replaced,
            "model": result.model,
            "status": status_value,
            "message": message,
            "warnings": list(result.warnings),
            "extracted_chars": result.extracted_chars,
            "pages": result.pages,
            "truncated": result.truncated,
        }

    @app.get("/api/evidence/status")
    def evidence_status(
        request: Request,
        authorization: str | None = Header(None),
    ):
        _current_user(request, authorization)
        manager: EvidenceManager = request.app.state.evidence
        return {
            "records": evidence_counts(settings),
            "approvals": evidence_approval_counts(settings),
            "documents": evidence_document_counts(settings),
            "run": latest_evidence_run(settings),
            "running": manager.running,
            "run_id": manager.run_id,
            "autorun": bool(settings.evidence_autorun),
            "interval_minutes": settings.evidence_interval_minutes,
            "next_run": manager.next_run_at(),
            "evidence_auto_approve": bool(settings.evidence_auto_approve),
            "evidence_auto_approve_min_confidence": int(
                settings.evidence_auto_approve_min_confidence
            ),
            "auto_approve": {
                "enabled": bool(settings.evidence_auto_approve),
                "min_confidence": int(settings.evidence_auto_approve_min_confidence),
                "rule": AUTO_APPROVE_RULE_VERSION,
                "year_min": AUTO_APPROVE_YEAR_MIN,
                "year_max": AUTO_APPROVE_YEAR_MAX,
            },
            "model": evidence_progress(settings),
            "nvidia_configured": bool(settings.nvidia_api_key),
        }

    @app.post("/api/evidence/extract-all", status_code=202)
    async def extract_all_evidence(
        request: Request,
        authorization: str | None = Header(None),
    ):
        user = _current_user(request, authorization)
        _require_role(user, "analista")
        manager: EvidenceManager = request.app.state.evidence
        if not settings.nvidia_api_key:
            with db(settings) as conn:
                _audit(
                    conn,
                    user["id"],
                    "evidence.extract_all",
                    "evidencia",
                    "batch",
                    "error: falta OBS_NVIDIA_API_KEY",
                    _client_ip(request),
                )
            raise HTTPException(
                status_code=503,
                detail=(
                    "La extracción no está configurada: falta OBS_NVIDIA_API_KEY en el servidor."
                ),
            )
        try:
            run_id = manager.start(
                trigger="manual", user_id=user["id"], ip=_client_ip(request)
            )
        except EvidenceBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if run_id is None:
            return JSONResponse(
                status_code=200,
                content={
                    "run_id": None,
                    "status": "sin_pendientes",
                    "pending": 0,
                    "message": "No hay documentos pendientes de extracción.",
                },
            )
        documents = evidence_document_counts(settings)
        return {
            "run_id": run_id,
            "status": "running",
            "pending": documents["queued_for_extraction"],
            "message": (
                "Extracción de evidencia iniciada en segundo plano. "
                "Si la auto-aprobación está activa, solo los registros que cumplen "
                "todas las reglas pasan a aprobados; el resto queda pendiente con motivo "
                "y es revisable por personas."
            ),
        }

    @app.post("/api/evidence/approve-bulk")
    def approve_evidence_bulk_endpoint(
        payload: EvidenceBulkApproveIn,
        request: Request,
        authorization: str | None = Header(None),
    ):
        user = _current_user(request, authorization)
        _require_role(user, "analista")
        if not payload.confirm:
            raise HTTPException(
                status_code=422,
                detail=(
                    "La aprobación en bloque requiere confirmación explícita "
                    "(confirm=true). No es automática."
                ),
            )
        if payload.ids and payload.all_visible:
            raise HTTPException(
                status_code=422,
                detail="Usa ids o all_visible, no ambos a la vez.",
            )
        if not payload.ids and not payload.all_visible:
            raise HTTPException(
                status_code=422,
                detail="Indica los registros (ids) o all_visible=true para aprobar.",
            )
        territory_value = ""
        if payload.territory and payload.territory.strip():
            territory_value = normalize_evidence_territory(payload.territory)
        document_id = (payload.document_id or "").strip()[:80]
        try:
            result = approve_evidence_bulk(
                settings,
                reviewer_id=user["id"],
                ids=payload.ids,
                all_visible=payload.all_visible,
                territory=territory_value,
                document_id=document_id,
                review_notes=payload.review_notes or "",
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        detail = f"{result['approved']} aprobado(s) en bloque"
        if payload.all_visible:
            detail += (
                f" · filtros territorio={territory_value or 'todos'} "
                f"documento={document_id or 'todos'}"
            )
        else:
            shown = ",".join(str(value) for value in result["approved_ids"][:60])
            detail += f" · ids={shown}"
        note = (payload.review_notes or "").strip()
        if note:
            detail += f" · nota={note[:200]}"
        with db(settings) as conn:
            _audit(
                conn,
                user["id"],
                "evidence.bulk_approve",
                "evidencia",
                "bulk",
                detail,
                _client_ip(request),
            )
        return result

    @app.get("/api/evidence")
    def list_evidence(
        request: Request,
        authorization: str | None = Header(None),
        status: str = Query("", max_length=20),
        territory: str = Query("", max_length=120),
        document_id: str = Query("", max_length=80),
        auto_approved: str = Query("", max_length=1),
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
    ):
        _current_user(request, authorization)
        if status and status not in EVIDENCE_STATUSES:
            raise HTTPException(status_code=422, detail="Estado de evidencia no válido.")
        if auto_approved not in {"", "0", "1"}:
            raise HTTPException(
                status_code=422,
                detail="Filtro auto_approved no válido: usa 1 (automáticos) o 0 (manuales).",
            )
        territory_value = ""
        if territory.strip():
            territory_value = normalize_evidence_territory(territory)
        return list_evidence_records(
            settings,
            status=status,
            territory=territory_value,
            document_id=document_id,
            auto_approved=auto_approved,
            limit=limit,
            offset=offset,
        )

    @app.get("/api/evidence/export")
    def export_evidence(
        request: Request,
        authorization: str | None = Header(None),
        status: str = Query("aprobado", max_length=20),
    ):
        _current_user(request, authorization)
        if status not in EVIDENCE_STATUSES:
            raise HTTPException(status_code=422, detail="Estado de evidencia no válido.")
        content = evidence_csv(settings, status)
        return Response(
            content=content,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="evidencia_{status}.csv"',
                "Cache-Control": "no-store",
            },
        )

    @app.patch("/api/evidence/{evidence_id}")
    def review_evidence(
        evidence_id: int,
        payload: EvidencePatchIn,
        request: Request,
        authorization: str | None = Header(None),
    ):
        user = _current_user(request, authorization)
        _require_role(user, "analista")
        current = get_evidence_record(settings, evidence_id)
        if current is None:
            raise HTTPException(status_code=404, detail="Registro de evidencia no encontrado.")

        fields = payload.model_fields_set
        changes: dict[str, Any] = {}
        if "status" in fields:
            if payload.status not in EVIDENCE_STATUSES:
                raise HTTPException(status_code=422, detail="Estado de evidencia no válido.")
            changes["status"] = payload.status
        if "territory" in fields:
            raw = _evidence_text(payload.territory, 120)
            changes["territory"] = normalize_evidence_territory(raw) if raw else ""
        if "year" in fields:
            if payload.year is not None and not 1900 <= payload.year <= 2035:
                raise HTTPException(status_code=422, detail="El año debe estar entre 1900 y 2035.")
            changes["year"] = payload.year
        for field, limit in {
            "study_type": 120,
            "exposure": 400,
            "outcome": 400,
            "effect_unit": 80,
            "population": 300,
            "key_finding": 700,
            "quote": 500,
            "review_notes": 2000,
        }.items():
            if field in fields:
                changes[field] = _evidence_text(getattr(payload, field), limit)
        if "effect_direction" in fields:
            direction = payload.effect_direction or "no_especificado"
            if direction not in EFFECT_DIRECTIONS:
                raise HTTPException(status_code=422, detail="Dirección del efecto no válida.")
            changes["effect_direction"] = direction
        for field in ("effect_size", "ci_low", "ci_high"):
            if field in fields:
                value = getattr(payload, field)
                if value is not None and not math.isfinite(value):
                    raise HTTPException(status_code=422, detail="El valor numérico no es válido.")
                changes[field] = value
        if "confidence" in fields:
            value = payload.confidence
            if value is None:
                value = 0
            if not 0 <= value <= 100:
                raise HTTPException(status_code=422, detail="La confianza debe estar entre 0 y 100.")
            changes["confidence"] = value

        merged_low = changes.get("ci_low", current["ci_low"])
        merged_high = changes.get("ci_high", current["ci_high"])
        if merged_low is not None and merged_high is not None and merged_low > merged_high:
            raise HTTPException(
                status_code=422,
                detail="El límite inferior del IC95 no puede superar al superior.",
            )

        updated = update_evidence_record(settings, evidence_id, changes, user["id"])
        if updated is None:
            raise HTTPException(status_code=404, detail="Registro de evidencia no encontrado.")
        detail = (
            f"{current['status']}→{updated['status']} · "
            + (
                f"auto_aprobado {int(bool(current.get('auto_approved')))}→"
                f"{int(bool(updated.get('auto_approved')))} · "
                if bool(current.get("auto_approved")) != bool(updated.get("auto_approved"))
                else ""
            )
            + (", ".join(sorted(changes)) or "sin cambios")
        )
        with db(settings) as conn:
            _audit(
                conn,
                user["id"],
                "evidence.review",
                "evidencia",
                str(evidence_id),
                detail,
                _client_ip(request),
            )
        return updated

    # ------------------------------------------------------------------ fuentes
    def _start_senamhi_sync(
        user: dict[str, Any],
        request: Request,
        *,
        via: str = "senamhi",
    ) -> dict[str, Any]:
        manager: SenamhiManager = request.app.state.senamhi
        ip = _client_ip(request)
        if not settings.senamhi_enabled or not senamhi_available():
            with db(settings) as conn:
                _audit(
                    conn,
                    user["id"],
                    "senamhi.sync",
                    "senamhi",
                    "sync",
                    f"error: conector desactivado o sin httpx (via={via})",
                    ip,
                )
            raise HTTPException(
                status_code=503,
                detail=(
                    "El conector SENAMHI está desactivado o falta la dependencia "
                    "httpx en el servidor."
                ),
            )
        try:
            run_id = manager.start(trigger="manual", user_id=user["id"], ip=ip)
        except SenamhiBusyError as exc:
            with db(settings) as conn:
                _audit(
                    conn,
                    user["id"],
                    "senamhi.sync",
                    "senamhi",
                    "sync",
                    f"rechazado 409: {str(exc)[:300]} (via={via})",
                    ip,
                )
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except SenamhiUnavailableError as exc:
            with db(settings) as conn:
                _audit(
                    conn,
                    user["id"],
                    "senamhi.sync",
                    "senamhi",
                    "sync",
                    f"error 503: {str(exc)[:300]} (via={via})",
                    ip,
                )
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        with db(settings) as conn:
            _audit(
                conn,
                user["id"],
                "senamhi.sync",
                "senamhi",
                run_id,
                (
                    "Sincronización SENAMHI iniciada en segundo plano "
                    f"(via={via}; endpoints públicos oficiales; sin login ni bypass; "
                    "no modifica datasets base, índice ni modelo)"
                ),
                ip,
            )
        return {
            "run_id": run_id,
            "status": "running",
            "message": (
                "Sincronización SENAMHI iniciada en segundo plano. Consulta "
                "/api/senamhi/status para el avance y los conteos reales."
            ),
        }

    def _sources_status_payload(request: Request) -> dict[str, Any]:
        evidence_manager: EvidenceManager = request.app.state.evidence
        papers_manager: PapersManager = request.app.state.papers
        training_manager: TrainingManager = request.app.state.training
        bot_manager: BotManager = request.app.state.bot
        senamhi_manager: SenamhiManager = request.app.state.senamhi
        with db(settings) as conn:
            datasets_count = int(
                conn.execute("SELECT COUNT(*) AS n FROM datasets").fetchone()["n"]
            )
            observations_count = int(
                conn.execute("SELECT COUNT(*) AS n FROM observations").fetchone()["n"]
            )
        return {
            "generated_at": _now(),
            "senamhi": senamhi_status_payload(settings, senamhi_manager),
            "papers": paper_status_payload(settings, papers_manager),
            "evidence": {
                "enabled": bool(settings.nvidia_api_key),
                "nvidia_configured": bool(settings.nvidia_api_key),
                "running": bool(evidence_manager.running),
                "run_id": evidence_manager.run_id,
                "autorun": bool(settings.evidence_autorun),
                "interval_minutes": int(settings.evidence_interval_minutes),
                "auto_approve": bool(settings.evidence_auto_approve),
                "auto_approve_min_confidence": int(
                    settings.evidence_auto_approve_min_confidence
                ),
                "latest": latest_evidence_run(settings),
                "counts": evidence_counts(settings),
                "approvals": evidence_approval_counts(settings),
            },
            "radar": {
                "enabled": bool(settings.bot_enabled),
                "running": bool(bot_manager.running),
                "autorun": bool(settings.bot_autorun),
                "interval_minutes": int(settings.bot_interval_minutes),
                "next_run": bot_manager.next_run_at(),
                "latest": latest_run(settings),
            },
            "model": {
                "available": bool(training_available().get("available")),
                "message": training_available().get("message", ""),
                "running": bool(training_manager.running),
                "next_run": training_manager.next_run_at(),
                "latest": latest_model_run(settings),
                "autotrain": bool(settings.model_autotrain),
                "autopromote": bool(settings.model_autopromote),
                "evidence_enabled": bool(settings.model_evidence),
            },
            "datasets": {
                "count": datasets_count,
                "observations": observations_count,
                "note": "Carga manual validada; no cambia automáticamente el dashboard estático.",
            },
        }

    @app.post("/api/senamhi/sync", status_code=202)
    async def senamhi_sync(
        request: Request,
        authorization: str | None = Header(None),
    ):
        user = _current_user(request, authorization)
        _require_role(user, "analista")
        return _start_senamhi_sync(user, request, via="senamhi")

    @app.get("/api/senamhi/status")
    def senamhi_status_endpoint(
        request: Request,
        authorization: str | None = Header(None),
    ):
        _current_user(request, authorization)
        manager: SenamhiManager = request.app.state.senamhi
        return senamhi_status_payload(settings, manager)

    @app.get("/api/senamhi/runs")
    def senamhi_runs_endpoint(
        request: Request,
        authorization: str | None = Header(None),
        limit: int = Query(20, ge=1, le=100),
        offset: int = Query(0, ge=0),
    ):
        _current_user(request, authorization)
        return list_senamhi_runs(settings, limit=limit, offset=offset)

    @app.get("/api/senamhi/observations")
    def senamhi_observations_endpoint(
        request: Request,
        authorization: str | None = Header(None),
        date_from: str = Query("", max_length=10),
        date_to: str = Query("", max_length=10),
        station_id: str = Query("", max_length=120),
        department: str = Query("", max_length=120),
        variable: str = Query("", max_length=40),
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ):
        _current_user(request, authorization)
        try:
            return list_senamhi_observations(
                settings,
                date_from=date_from,
                date_to=date_to,
                station_id=station_id,
                department=department,
                variable=variable,
                limit=limit,
                offset=offset,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/senamhi/monthly")
    def senamhi_monthly_endpoint(
        request: Request,
        authorization: str | None = Header(None),
        department: str = Query("", max_length=120),
        year: int | None = Query(None, ge=2000, le=2100),
        month: int | None = Query(None, ge=1, le=12),
        variable: str = Query("", max_length=40),
        station_id: str = Query("", max_length=120),
        level: str = Query("", max_length=20),
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ):
        _current_user(request, authorization)
        try:
            return list_senamhi_monthly(
                settings,
                department=department,
                year=year,
                month=month,
                variable=variable,
                station_id=station_id,
                level=level,
                limit=limit,
                offset=offset,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/sources/status")
    def sources_status(
        request: Request,
        authorization: str | None = Header(None),
    ):
        _current_user(request, authorization)
        return _sources_status_payload(request)

    @app.get("/api/sources/sync")
    def sources_sync_status(
        request: Request,
        authorization: str | None = Header(None),
    ):
        _current_user(request, authorization)
        return _sources_status_payload(request)

    @app.post("/api/sources/sync", status_code=202)
    async def sources_sync_trigger(
        request: Request,
        authorization: str | None = Header(None),
    ):
        user = _current_user(request, authorization)
        _require_role(user, "analista")
        return _start_senamhi_sync(user, request, via="sources")

    # ------------------------------------------------------------------ papers
    @app.post("/api/papers/recover", status_code=202)
    async def recover_open_access_papers(
        request: Request,
        authorization: str | None = Header(None),
    ):
        user = _current_user(request, authorization)
        _require_role(user, "analista")
        manager: PapersManager = request.app.state.papers
        if not settings.papers_enabled or not papers_available():
            with db(settings) as conn:
                _audit(
                    conn,
                    user["id"],
                    "papers.recover",
                    "papers",
                    "recover",
                    "error: recuperación desactivada o sin httpx",
                    _client_ip(request),
                )
            raise HTTPException(
                status_code=503,
                detail=(
                    "La recuperación de papers open access está desactivada o falta "
                    "la dependencia httpx en el servidor."
                ),
            )
        try:
            run_id = manager.start(
                trigger="manual",
                user_id=user["id"],
                ip=_client_ip(request),
            )
        except PapersBusyError as exc:
            with db(settings) as conn:
                _audit(
                    conn,
                    user["id"],
                    "papers.recover",
                    "papers",
                    "recover",
                    f"rechazado: {str(exc)[:300]}",
                    _client_ip(request),
                )
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PapersUnavailableError as exc:
            with db(settings) as conn:
                _audit(
                    conn,
                    user["id"],
                    "papers.recover",
                    "papers",
                    "recover",
                    f"error: {str(exc)[:300]}",
                    _client_ip(request),
                )
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        with db(settings) as conn:
            _audit(
                conn,
                user["id"],
                "papers.recover",
                "papers",
                run_id,
                "Recuperación de papers OA iniciada en segundo plano (solo fuentes abiertas oficiales; sin paywalls)",
                _client_ip(request),
            )
        return {
            "run_id": run_id,
            "status": "running",
            "message": (
                "Recuperación de papers open access iniciada en segundo plano. "
                "Solo los textos completos OA validados se guardarán en Documentos y "
                "quedarán en cola para la extracción de evidencia existente."
            ),
        }

    @app.get("/api/papers/status")
    def papers_status(
        request: Request,
        authorization: str | None = Header(None),
    ):
        _current_user(request, authorization)
        manager: PapersManager = request.app.state.papers
        return paper_status_payload(settings, manager)

    @app.get("/api/papers/statistics")
    def papers_statistics(
        request: Request,
        authorization: str | None = Header(None),
    ):
        _current_user(request, authorization)
        return paper_statistics(settings)

    @app.get("/api/papers/report")
    def papers_report(
        request: Request,
        authorization: str | None = Header(None),
        output: str = Query("json", alias="format", max_length=10),
    ):
        _current_user(request, authorization)
        if output == "csv":
            content = paper_report_csv(settings)
            return Response(
                content=content,
                media_type="text/csv; charset=utf-8",
                headers={
                    "Content-Disposition": 'attachment; filename="papers_oa.csv"',
                    "Cache-Control": "no-store",
                },
            )
        if output != "json":
            raise HTTPException(
                status_code=422, detail="Formato de reporte no válido: usa json o csv."
            )
        return paper_report_payload(settings)

    # ------------------------------------------------------------------ model
    @app.get("/api/model/status")
    def model_status(request: Request, authorization: str | None = Header(None)):
        _current_user(request, authorization)
        manager: TrainingManager = request.app.state.training
        payload = _model_payload(settings)
        payload["training"] = {
            **training_available(),
            "autotrain": bool(settings.model_autotrain),
            "autopromote": bool(settings.model_autopromote),
            "evidence_enabled": bool(settings.model_evidence),
            "evidence": evidence_progress(settings),
            "interval_hours": settings.model_interval_hours,
            "running": manager.running,
            "run_id": manager.run_id,
            "next_run": manager.next_run_at(),
            "latest": latest_model_run(settings),
            "runs": list_model_runs(settings, limit=8),
        }
        return payload

    @app.get("/api/model/runs")
    def model_runs(
        request: Request,
        authorization: str | None = Header(None),
        limit: int = Query(20, ge=1, le=50),
    ):
        _current_user(request, authorization)
        return {"items": list_model_runs(settings, limit=limit)}

    @app.post("/api/model/train", status_code=202)
    async def train_model(request: Request, authorization: str | None = Header(None)):
        user = _current_user(request, authorization)
        _require_role(user, "admin")
        manager: TrainingManager = request.app.state.training
        try:
            run_id = manager.start("manual", user["id"])
        except TrainingBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except TrainingUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        with db(settings) as conn:
            _audit(
                conn, user["id"], "model.train", "modelo", run_id,
                "Reentrenamiento manual solicitado", _client_ip(request),
            )
        return {
            "run_id": run_id,
            "status": "running",
            "message": (
                "Reentrenamiento iniciado. Al terminar se evalúa la promoción "
                "automática con guardrails; el dashboard estático no se regenera."
            ),
        }

    # ------------------------------------------------------------------- bot
    @app.get("/api/bot/status")
    def bot_status(request: Request, authorization: str | None = Header(None)):
        _current_user(request, authorization)
        manager: BotManager = request.app.state.bot
        return {
            "enabled": bool(settings.bot_enabled),
            "model": settings.nvidia_model,
            "interval_minutes": settings.bot_interval_minutes,
            "interval_hours": round(settings.bot_interval_minutes / 60, 3),
            "autorun": settings.bot_autorun,
            "max_items": settings.bot_max_items,
            "running": manager.running,
            "last_run": latest_run(settings),
            "next_run": manager.next_run_at(),
            "counts": bot_counts(settings),
        }

    @app.post("/api/bot/run", status_code=202)
    async def bot_run(request: Request, authorization: str | None = Header(None)):
        user = _current_user(request, authorization)
        _require_role(user, "analista")
        manager: BotManager = request.app.state.bot
        try:
            run_id = manager.start("manual", user["id"], _client_ip(request))
        except BotBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except BotDisabledError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"run_id": run_id, "status": "running"}

    @app.get("/api/bot/findings")
    def bot_findings(
        request: Request,
        authorization: str | None = Header(None),
        status: str = Query("", max_length=20),
        search: str = Query("", max_length=120),
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
    ):
        _current_user(request, authorization)
        if status and status not in FINDING_STATUSES:
            raise HTTPException(status_code=422, detail="Estado de hallazgo no válido.")
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if search.strip():
            like = f"%{search.strip()}%"
            clauses.append(
                """(title LIKE ? OR summary LIKE ? OR key_finding LIKE ? OR topic LIKE ?
                    OR territory LIKE ? OR evidence_type LIKE ? OR source LIKE ?)"""
            )
            params.extend([like] * 7)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with db(settings) as conn:
            total = conn.execute(
                f"SELECT COUNT(*) AS n FROM bot_findings {where}", params
            ).fetchone()["n"]
            rows = conn.execute(
                f"""SELECT * FROM bot_findings {where}
                    ORDER BY created_at DESC LIMIT ? OFFSET ?""",
                [*params, limit, offset],
            ).fetchall()
        return {
            "items": [finding_row(row) for row in rows],
            "count": total,
            "counts": bot_counts(settings),
            "limit": limit,
            "offset": offset,
        }

    @app.patch("/api/bot/findings/{finding_id}")
    def update_bot_finding(
        finding_id: str,
        payload: BotFindingPatchIn,
        request: Request,
        authorization: str | None = Header(None),
    ):
        user = _current_user(request, authorization)
        _require_role(user, "analista")
        if payload.status not in FINDING_STATUSES:
            raise HTTPException(status_code=422, detail="Estado de hallazgo no válido.")
        with db(settings) as conn:
            row = conn.execute(
                "SELECT * FROM bot_findings WHERE id = ?", (finding_id,)
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Hallazgo no encontrado.")
            if payload.status == "guardado":
                # Fallback manual: si el autoguardado falló, Guardar también crea el documento.
                try:
                    _save_finding_document(settings, finding_row(row))
                except Exception:  # noqa: BLE001 - no bloquea el cambio de estado
                    log.warning("No se pudo guardar el hallazgo manual en Documentos")
            conn.execute(
                "UPDATE bot_findings SET status = ?, updated_at = ? WHERE id = ?",
                (payload.status, now_iso(), finding_id),
            )
            _audit(
                conn,
                user["id"],
                "bot.finding.update",
                "bot_finding",
                finding_id,
                payload.status,
                _client_ip(request),
            )
            updated = conn.execute(
                "SELECT * FROM bot_findings WHERE id = ?", (finding_id,)
            ).fetchone()
        return finding_row(updated)

    # ------------------------------------------------------------------ users
    @app.get("/api/users")
    def list_users(request: Request, authorization: str | None = Header(None)):
        user = _current_user(request, authorization)
        _require_role(user, "admin")
        with db(settings) as conn:
            rows = conn.execute("SELECT * FROM users ORDER BY created_at").fetchall()
        return {"items": [_public_user(row) for row in rows]}

    @app.post("/api/users", status_code=201)
    def create_user(
        payload: UserCreateIn,
        request: Request,
        authorization: str | None = Header(None),
    ):
        admin = _current_user(request, authorization)
        _require_role(admin, "admin")
        email = payload.email.strip().lower()
        name = payload.name.strip()
        if not EMAIL_RE.match(email):
            raise HTTPException(status_code=422, detail="El correo no es válido.")
        if not name:
            raise HTTPException(status_code=422, detail="El nombre es obligatorio.")
        if payload.role not in ROLE_RANK:
            raise HTTPException(status_code=422, detail="Rol no válido.")
        try:
            password_hash = hash_password(payload.password)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        try:
            with db(settings) as conn:
                cursor = conn.execute(
                    """INSERT INTO users (email, name, password_hash, role, active, created_at)
                       VALUES (?, ?, ?, ?, 1, ?)""",
                    (email, name[:120], password_hash, payload.role, now_iso()),
                )
                new_id = cursor.lastrowid
                _audit(conn, admin["id"], "user.create", "usuario", str(new_id), email, _client_ip(request))
                row = conn.execute("SELECT * FROM users WHERE id = ?", (new_id,)).fetchone()
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="Ya existe un usuario con ese correo.") from exc
        return _public_user(row)

    @app.patch("/api/users/{user_id}")
    def update_user(
        user_id: int,
        payload: UserPatchIn,
        request: Request,
        authorization: str | None = Header(None),
    ):
        admin = _current_user(request, authorization)
        _require_role(admin, "admin")
        with db(settings) as conn:
            target = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if target is None:
                raise HTTPException(status_code=404, detail="Usuario no encontrado.")
            if payload.active is False and user_id == admin["id"]:
                raise HTTPException(status_code=400, detail="No puedes desactivar tu propia cuenta.")
            if payload.role is not None:
                if payload.role not in ROLE_RANK:
                    raise HTTPException(status_code=422, detail="Rol no válido.")
                if target["role"] == "admin" and payload.role != "admin":
                    admins = conn.execute(
                        "SELECT COUNT(*) AS n FROM users WHERE role = 'admin' AND active = 1"
                    ).fetchone()["n"]
                    if admins <= 1:
                        raise HTTPException(status_code=400, detail="Debe quedar al menos un administrador activo.")
            updates: list[str] = []
            params: list[Any] = []
            if payload.name is not None:
                name = payload.name.strip()
                if not name:
                    raise HTTPException(status_code=422, detail="El nombre no puede estar vacío.")
                updates.append("name = ?")
                params.append(name[:120])
            if payload.role is not None:
                updates.append("role = ?")
                params.append(payload.role)
            if payload.active is not None:
                updates.append("active = ?")
                params.append(1 if payload.active else 0)
            if payload.password is not None:
                try:
                    updates.append("password_hash = ?")
                    params.append(hash_password(payload.password))
                except ValueError as exc:
                    raise HTTPException(status_code=422, detail=str(exc)) from exc
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            if updates:
                params.append(user_id)
                conn.execute(f"UPDATE users SET {', '.join(updates)} WHERE id = ?", params)
                _audit(
                    conn, admin["id"], "user.update", "usuario", str(user_id),
                    ", ".join(updates), _client_ip(request),
                )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return _public_user(row)

    @app.delete("/api/users/{user_id}")
    def delete_user(
        user_id: int,
        request: Request,
        authorization: str | None = Header(None),
    ):
        admin = _current_user(request, authorization)
        _require_role(admin, "admin")
        if user_id == admin["id"]:
            raise HTTPException(status_code=400, detail="No puedes eliminar tu propia cuenta.")
        with db(settings) as conn:
            target = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if target is None:
                raise HTTPException(status_code=404, detail="Usuario no encontrado.")
            if target["role"] == "admin":
                admins = conn.execute(
                    "SELECT COUNT(*) AS n FROM users WHERE role = 'admin' AND active = 1"
                ).fetchone()["n"]
                if admins <= 1:
                    raise HTTPException(status_code=400, detail="Debe quedar al menos un administrador activo.")
            references = (
                conn.execute("SELECT COUNT(*) AS n FROM datasets WHERE uploaded_by = ?", (user_id,)).fetchone()["n"]
                + conn.execute("SELECT COUNT(*) AS n FROM documents WHERE uploaded_by = ?", (user_id,)).fetchone()["n"]
            )
            if references:
                conn.execute("UPDATE users SET active = 0 WHERE id = ?", (user_id,))
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
                _audit(conn, admin["id"], "user.deactivate", "usuario", str(user_id), target["email"], _client_ip(request))
                return {"message": "El usuario tiene registros asociados; se desactivó en lugar de eliminarse.", "deactivated": True}
            conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            _audit(conn, admin["id"], "user.delete", "usuario", str(user_id), target["email"], _client_ip(request))
        return {"message": "Usuario eliminado.", "deactivated": False}

    # ------------------------------------------------------------------ audit
    @app.get("/api/audit")
    def audit_log(
        request: Request,
        authorization: str | None = Header(None),
        limit: int = Query(200, ge=1, le=500),
    ):
        admin = _current_user(request, authorization)
        _require_role(admin, "admin")
        with db(settings) as conn:
            rows = conn.execute(
                """SELECT a.*, u.email AS user_email, u.name AS user_name
                   FROM audit_log a LEFT JOIN users u ON u.id = a.user_id
                   ORDER BY a.created_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return {"items": [dict(row) for row in rows]}

    return app


app = create_app()
