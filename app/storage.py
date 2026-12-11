"""Almacenamiento local de documentos con nombres seguros."""

from __future__ import annotations

import hashlib
import mimetypes
import re
import secrets
from dataclasses import dataclass
from pathlib import Path

from .config import Settings


@dataclass(frozen=True)
class StoredFile:
    storage_name: str
    size: int
    sha256: str
    content_type: str


def clean_filename(name: str) -> str:
    """Devuelve un nombre visible, sin rutas ni caracteres de control."""
    base = Path(name or "documento").name
    base = re.sub(r"[\x00-\x1f\x7f]+", "", base).strip()
    return base[:180] or "documento"


def safe_extension(name: str) -> str:
    suffix = Path(name or "").suffix.lower()
    if re.fullmatch(r"\.[a-z0-9]{1,10}", suffix or ""):
        return suffix
    return ".bin"


def save_bytes(settings: Settings, filename: str, data: bytes) -> StoredFile:
    settings.ensure_dirs()
    extension = safe_extension(filename)
    storage_name = f"{secrets.token_hex(16)}{extension}"
    destination = Path(settings.storage_dir) / storage_name
    destination.write_bytes(data)
    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    return StoredFile(
        storage_name=storage_name,
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        content_type=content_type,
    )


def path_for(settings: Settings, storage_name: str) -> Path:
    root = Path(settings.storage_dir).resolve()
    candidate = (root / Path(storage_name).name).resolve()
    if root not in candidate.parents:
        raise ValueError("Ruta de almacenamiento inválida.")
    return candidate


def delete_stored(settings: Settings, storage_name: str) -> None:
    try:
        path_for(settings, storage_name).unlink(missing_ok=True)
    except (OSError, ValueError):
        pass
