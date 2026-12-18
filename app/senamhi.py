"""Conector real y autónomo de SENAMHI (Fase 2A).

Fuentes oficiales públicas del SENAMHI (sin login, sin paywalls, sin captchas
ni scraping de imágenes). El conector usa únicamente endpoints públicos del
sitio oficial ``www.senamhi.gob.pe``:

  - Temperatura actual: iframe público ``mapas/mapa-monitoreo-temp/index-ms.php``
    y su endpoint JSON ``include/puntos-temperatura-actual-ms.php`` (235
    estaciones en la verificación real).
  - Calidad del aire (Lima Metropolitana): mapa público
    ``mapas/mapa-ca-monitoreo/map_data_ca.php`` con tablas horarias embebidas
    de PM2.5, PM10, SO2, NO2, O3 y CO por estación (datos "no validados" según
    el propio SENAMHI), y su serie diaria pública
    ``site/sea/www/site/sea/graficas/dato_dia.php``.
  - Serie meteorológica histórica de la red SEA (Lima):
    ``site/sea/www/site/sea/graficas/dato_hora_met.php`` para temperatura y
    precipitación horaria de las estaciones que publican datos.

Reglas de honestidad:
  - Solo se piden URLs construidas con las constantes oficiales; no se siguen
    redirecciones fuera del dominio oficial ni se descargan imágenes de mapas.
  - Cada respuesta cruda se conserva comprimida (zlib) con URL, estado HTTP,
    bytes, SHA-256 y timestamp de ingesta. Cada observación normalizada guarda
    el hash y un extracto crudo relevante.
  - El crudo no se publica ni se mezcla con los datasets base, el índice ni el
    modelo. Las tablas son nuevas y aditivas (migración v7).
  - Los valores faltantes o inválidos (p. ej. centinelas negativos como -999)
    se descartan y se cuentan; nunca se convierten en 0. La cobertura mensual
    se calcula sobre días del mes calendario y se marca incompleta cuando falta
    algún día. Si no se puede mapear una estación a departamento con rigor, se
    conserva con departamento ``DESCONOCIDO``.
"""

from __future__ import annotations

import asyncio
import calendar
import hashlib
import html
import json
import logging
import math
import re
import time
import unicodedata
import uuid
import zlib
from contextlib import suppress
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any, Iterable
from urllib.parse import urlencode, urlsplit

try:  # httpx está en requirements; si falta, la API responde 503.
    import httpx
except ImportError:  # pragma: no cover - depende del entorno
    httpx = None  # type: ignore[assignment]

from .config import Settings
from .db import db, now_iso
from .ingest import DEPARTMENTS, DEPT_BY_CODE, normalize, resolve_department

log = logging.getLogger("observatorio.senamhi")

# ------------------------------------------------------------------ fuentes
SENAMHI_HOST = "www.senamhi.gob.pe"
SENAMHI_BASE_URL = f"https://{SENAMHI_HOST}"
TEMP_PAGE_URL = f"{SENAMHI_BASE_URL}/mapas/mapa-monitoreo-temp/index-ms.php"
TEMP_POINTS_URL = (
    f"{SENAMHI_BASE_URL}/mapas/mapa-monitoreo-temp/include/"
    "puntos-temperatura-actual-ms.php"
)
AIR_MAP_URL = f"{SENAMHI_BASE_URL}/mapas/mapa-ca-monitoreo/map_data_ca.php"
AIR_DAILY_URL = (
    f"{SENAMHI_BASE_URL}/site/sea/www/site/sea/graficas/dato_dia.php"
)
MET_HOURLY_URL = (
    f"{SENAMHI_BASE_URL}/site/sea/www/site/sea/graficas/dato_hora_met.php"
)
SOURCE_PAGES = {
    "temperatura": "https://www.senamhi.gob.pe/?p=monitoreo-de-temperatura",
    "calidad_aire": "https://www.senamhi.gob.pe/?p=calidad-del-aire",
    "calidad_aire_estadistica": (
        "https://www.senamhi.gob.pe/?p=calidad_del_aire-estadistica"
    ),
}
ALLOWED_PATH_PREFIXES = (
    "/mapas/mapa-monitoreo-temp/",
    "/mapas/mapa-ca-monitoreo/",
    "/site/sea/www/site/sea/graficas/",
)
RETRYABLE_STATUSES = {429, 500, 502, 503, 504}
DEFAULT_MAX_ATTEMPTS = 3
MAX_RESPONSE_BYTES = 6_000_000
MAX_RAW_EXCERPT = 1200
AUTORUN_CHECK_SECONDS = 15
CIRCUIT_FAILURE_THRESHOLD = 2
LIMA_TZ = timezone(timedelta(hours=-5))

VARIABLES: dict[str, dict[str, Any]] = {
    "temperature": {
        "label": "Temperatura",
        "unit": "°C",
        "aggregation": "mean",
        "min": -40.0,
        "max": 60.0,
    },
    "precipitation": {
        "label": "Precipitación",
        "unit": "mm",
        "aggregation": "cumulative",
        "min": 0.0,
        "max": 1000.0,
    },
    "pm25": {
        "label": "PM2.5",
        "unit": "µg/m³",
        "aggregation": "mean",
        "min": 0.0,
        "max": 2000.0,
    },
    "pm10": {
        "label": "PM10",
        "unit": "µg/m³",
        "aggregation": "mean",
        "min": 0.0,
        "max": 5000.0,
    },
    "so2": {
        "label": "SO2",
        "unit": "µg/m³",
        "aggregation": "mean",
        "min": 0.0,
        "max": 5000.0,
    },
    "no2": {
        "label": "NO2",
        "unit": "µg/m³",
        "aggregation": "mean",
        "min": 0.0,
        "max": 5000.0,
    },
    "o3": {
        "label": "O3",
        "unit": "µg/m³",
        "aggregation": "mean",
        "min": 0.0,
        "max": 5000.0,
    },
    "co": {
        "label": "CO",
        "unit": "µg/m³",
        "aggregation": "mean",
        "min": 0.0,
        "max": 50000.0,
    },
}
AIR_HISTORY_CONTS = {"N_PM25": "pm25", "N_PM10": "pm10", "N_SO2": "so2"}
MET_STATION_CODES = (
    "111286",
    "111287",
    "112192",
    "112193",
    "112194",
    "112208",
    "112233",
    "112265",
    "112266",
    "112267",
)
MONTHS_ES = {
    "enero": 1,
    "febrero": 2,
    "marzo": 3,
    "abril": 4,
    "mayo": 5,
    "junio": 6,
    "julio": 7,
    "agosto": 8,
    "septiembre": 9,
    "setiembre": 9,
    "octubre": 10,
    "noviembre": 11,
    "diciembre": 12,
}
METHODOLOGY = {
    "timezone": "America/Lima (UTC-05:00 fijo; el Perú no aplica horario de verano)",
    "temperature_current": (
        "Valor instantáneo publicado entre las horas indicadas por la etiqueta "
        "ddmmaaaahh del iframe oficial; se asigna la hora inicial del intervalo "
        "en -05:00 y se conserva la etiqueta cruda."
    ),
    "air_quality": (
        "Mapa público de Lima Metropolitana: concentraciones horarias de la "
        "tabla embebida (PM2.5, PM10, SO2, NO2, O3, CO en µg/m³) y medias "
        "diarias públicas de PM2.5, PM10 y SO2. SENAMHI advierte que son datos "
        "no validados; se etiquetan como tales."
    ),
    "precipitation": (
        "El endpoint de temperatura actual expone lluv_esta (nulo en la "
        "red nacional). La precipitación horaria solo está disponible en la "
        "red SEA de Lima vía dato_hora_met.php, cuya etiqueta de eje es "
        "'Milimetros/minuto'; se normaliza a mm por hora (×60) y se conserva "
        "el valor crudo y la unidad original. Si la etiqueta difiere, se "
        "registra el estado real."
    ),
    "monthly": (
        "Se construye primero un valor diario por estación y variable: se "
        "prefiere la media diaria pública (dato_dia) si existe; si no, se "
        "promedian las observaciones intradía (temperatura/poluyentes) o se "
        "suman las acumulaciones horarias de precipitación. El agregado "
        "mensual por estación es el promedio de los valores diarios para "
        "variables de concentración/temperatura y la suma para precipitación. "
        "El agregado departamental es el promedio simple de los totales/medias "
        "mensuales de las estaciones con dato. La cobertura es días con dato / "
        "días del mes calendario; missing_days no se rellena con 0 y "
        "is_complete=0 marca meses incompletos."
    ),
    "territorial_mapping": (
        "Temperatura: se valida coddpto oficial SENAMHI contra los 25 "
        "departamentos (respaldo por nombre). Aire: provincia LIMA del mapa "
        "público -> departamento Lima. Red meteorológica SEA: zona 'Lima ...' "
        "del título oficial -> departamento Lima; sin provincia/distrito. Si "
        "no hay correspondencia rigurosa se conserva la estación con "
        "departamento DESCONOCIDO."
    ),
    "dedupe": (
        "Clave única (estación, variable, observed_at, period_type). Si el "
        "mismo registro llega igual se cuenta duplicado; si cambia el valor o "
        "metadato se actualiza y se cuenta actualizado."
    ),
}


class SenamhiError(RuntimeError):
    """Error base del conector SENAMHI."""


class SenamhiBusyError(SenamhiError):
    """Ya hay una sincronización SENAMHI en curso."""


class SenamhiUnavailableError(SenamhiError):
    """Conector desactivado o falta httpx."""


class SenamhiSourceError(SenamhiError):
    """Fallo de red/HTTP o formato de una fuente oficial."""


class SenamhiParseError(SenamhiSourceError):
    """El HTML/JS/JSON oficial no tiene la estructura esperada."""


def senamhi_available() -> bool:
    return httpx is not None


# ------------------------------------------------------------------ utilidades
def _hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _clean(value: Any, limit: int = 400) -> str:
    text = "" if value is None else str(value)
    text = html.unescape(text).replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _strip_accents(text: str) -> str:
    return "".join(
        ch
        for ch in unicodedata.normalize("NFKD", text)
        if not unicodedata.combining(ch)
    )


def _slug(text: str, limit: int = 42) -> str:
    base = normalize(_strip_accents(_clean(text, 200)))
    return (base[:limit].strip("_") or "estacion").replace("_", "-")


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    text = str(value).strip()
    if not text:
        return None
    text = text.replace(" ", "")
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        number = float(text)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _value_is_valid(variable: str, value: float) -> bool:
    meta = VARIABLES.get(variable)
    if meta is None or not math.isfinite(value):
        return False
    return float(meta["min"]) <= value <= float(meta["max"])


def _parse_dmy(value: Any) -> str | None:
    match = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", _clean(value, 40))
    if not match:
        return None
    day, month, year = (int(part) for part in match.groups())
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _parse_hour(value: Any) -> int | None:
    match = re.search(r"(\d{1,2}):(\d{2})", _clean(value, 30))
    if not match:
        return None
    hour = int(match.group(1))
    if 0 <= hour <= 23:
        return hour
    return None


def _observed_at(day: str, hour: int | None) -> str:
    if hour is None:
        return f"{day}T00:00:00-05:00"
    return f"{day}T{hour:02d}:00:00-05:00"


def _lima_today() -> date:
    return datetime.now(LIMA_TZ).date()


def _lima_now_label() -> datetime:
    return datetime.now(LIMA_TZ).replace(microsecond=0)


def _json_default(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _dumps_limited(value: Any, limit: int = MAX_RAW_EXCERPT) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, default=_json_default)
    except (TypeError, ValueError):
        text = str(value)
    return text[:limit]


def _json_load(value: Any, default: Any) -> Any:
    if value in (None, ""):
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value))
    except (TypeError, ValueError):
        return default


def _official_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme != "https" or (parts.hostname or "").lower() != SENAMHI_HOST:
        raise SenamhiSourceError("URL fuera del dominio oficial de SENAMHI.")
    if not any(parts.path.startswith(prefix) for prefix in ALLOWED_PATH_PREFIXES):
        raise SenamhiSourceError("Ruta fuera de los endpoints públicos oficiales permitidos.")
    return url


def _decode_response(content: bytes) -> str:
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return content.decode("latin-1", errors="replace")


def _retry_after_seconds(response: Any, default: float) -> float:
    raw = ""
    try:
        raw = str(response.headers.get("retry-after") or "").strip()
    except Exception:  # noqa: BLE001 - cabeceras simuladas o incompletas
        raw = ""
    if not raw:
        return default
    try:
        return max(0.0, min(120.0, float(raw)))
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime

        target = parsedate_to_datetime(raw)
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        delta = (target - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, min(120.0, delta))
    except (TypeError, ValueError, OverflowError):
        return default


async def request_with_retries(
    client: Any,
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    timeout: float | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    limiter: "RateLimiter | None" = None,
    sleep_func: Any = asyncio.sleep,
) -> tuple[Any | None, list[dict[str, Any]]]:
    """Petición HTTP con rate limit, timeouts, reintentos y Retry-After."""
    _official_url(url)
    attempts: list[dict[str, Any]] = []
    response: Any | None = None
    for index in range(max(1, max_attempts)):
        if limiter is not None:
            await limiter.wait()
        try:
            if timeout is not None:
                response = await client.request(
                    method,
                    url,
                    params=params,
                    data=data,
                    timeout=timeout,
                )
            else:
                response = await client.request(method, url, params=params, data=data)
        except Exception as exc:  # noqa: BLE001 - httpx y errores de transporte
            attempts.append(
                {
                    "attempt": index + 1,
                    "status": None,
                    "error": type(exc).__name__,
                    "retry_after": None,
                }
            )
            response = None
            if index + 1 < max_attempts:
                await sleep_func(min(8.0, 1.5 * (2**index)))
            continue
        status = int(getattr(response, "status_code", 0) or 0)
        if status in RETRYABLE_STATUSES and index + 1 < max_attempts:
            delay = _retry_after_seconds(response, min(8.0, 1.5 * (2**index)))
            attempts.append(
                {
                    "attempt": index + 1,
                    "status": status,
                    "error": f"HTTP {status}",
                    "retry_after": delay,
                }
            )
            await sleep_func(delay)
            continue
        attempts.append(
            {
                "attempt": index + 1,
                "status": status,
                "error": "" if 200 <= status < 400 else f"HTTP {status}",
                "retry_after": None,
            }
        )
        return response, attempts
    return response, attempts


class RateLimiter:
    """Pausa entre peticiones a la misma fuente oficial."""

    def __init__(
        self,
        interval_seconds: float,
        *,
        sleep_func: Any = asyncio.sleep,
        clock_func: Any = time.monotonic,
    ) -> None:
        self.interval_seconds = max(0.0, float(interval_seconds))
        self._sleep = sleep_func
        self._clock = clock_func
        self._last = 0.0

    async def wait(self) -> None:
        if self.interval_seconds <= 0:
            return
        now = self._clock()
        remaining = self.interval_seconds - (now - self._last)
        if remaining > 0:
            await self._sleep(remaining)
        self._last = self._clock()


# --------------------------------------------------------------- parser JS/HTML
def _strip_js_comments(text: str) -> str:
    out: list[str] = []
    i = 0
    quote: str | None = None
    while i < len(text):
        ch = text[i]
        if quote:
            out.append(ch)
            if ch == "\\" and i + 1 < len(text):
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in {"'", '"', "`"}:
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt == "*":
                end = text.find("*/", i + 2)
                if end == -1:
                    break
                out.append(" ")
                i = end + 2
                continue
            if nxt == "/":
                end = text.find("\n", i + 2)
                if end == -1:
                    break
                i = end
                continue
        out.append(ch)
        i += 1
    return "".join(out)


class _JSLiteralParser:
    """Parser determinista de literales JS (arrays, objetos, strings, números).

    No ejecuta JavaScript ni evalúa código: solo acepta literales simples que
    aparecen en los iframes públicos de SENAMHI.
    """

    def __init__(self, text: str, pos: int = 0) -> None:
        self.text = text
        self.pos = pos
        self.length = len(text)

    def skip_ws(self) -> None:
        while self.pos < self.length and self.text[self.pos] in " \t\r\n":
            self.pos += 1

    def parse(self) -> Any:
        self.skip_ws()
        if self.pos >= self.length:
            raise SenamhiParseError("Literal JS vacío.")
        ch = self.text[self.pos]
        if ch == "[":
            return self.parse_array()
        if ch == "{":
            return self.parse_object()
        if ch in {"'", '"', "`"}:
            return self.parse_string()
        if ch == "-" or ch.isdigit():
            return self.parse_number()
        if self.text.startswith("true", self.pos):
            self.pos += 4
            return True
        if self.text.startswith("false", self.pos):
            self.pos += 5
            return False
        if self.text.startswith("null", self.pos):
            self.pos += 4
            return None
        if self.text.startswith("undefined", self.pos):
            self.pos += 9
            return None
        raise SenamhiParseError("Literal JS no soportado.")

    def parse_array(self) -> list[Any]:
        self.pos += 1  # [
        values: list[Any] = []
        while True:
            self.skip_ws()
            if self.pos >= self.length:
                raise SenamhiParseError("Array JS sin cierre.")
            if self.text[self.pos] == "]":
                self.pos += 1
                return values
            values.append(self.parse())
            self.skip_ws()
            if self.pos < self.length and self.text[self.pos] == ",":
                self.pos += 1
                continue
            if self.pos < self.length and self.text[self.pos] == "]":
                self.pos += 1
                return values
            raise SenamhiParseError("Separador de array JS inválido.")

    def parse_object(self) -> dict[str, Any]:
        self.pos += 1  # {
        result: dict[str, Any] = {}
        while True:
            self.skip_ws()
            if self.pos >= self.length:
                raise SenamhiParseError("Objeto JS sin cierre.")
            if self.text[self.pos] == "}":
                self.pos += 1
                return result
            ch = self.text[self.pos]
            if ch in {"'", '"'}:
                key = str(self.parse_string())
            else:
                match = re.match(r"[A-Za-z_$][\w$]*", self.text[self.pos :])
                if not match:
                    raise SenamhiParseError("Clave de objeto JS inválida.")
                key = match.group(0)
                self.pos += len(key)
            self.skip_ws()
            if self.pos >= self.length or self.text[self.pos] != ":":
                raise SenamhiParseError("Falta ':' en objeto JS.")
            self.pos += 1
            result[key] = self.parse()
            self.skip_ws()
            if self.pos < self.length and self.text[self.pos] == ",":
                self.pos += 1
                continue
            if self.pos < self.length and self.text[self.pos] == "}":
                self.pos += 1
                return result
            raise SenamhiParseError("Separador de objeto JS inválido.")

    def parse_string(self) -> str:
        quote = self.text[self.pos]
        self.pos += 1
        chars: list[str] = []
        while self.pos < self.length:
            ch = self.text[self.pos]
            if ch == quote:
                self.pos += 1
                return "".join(chars)
            if ch == "\\" and self.pos + 1 < self.length:
                nxt = self.text[self.pos + 1]
                self.pos += 2
                escapes = {
                    "n": "\n",
                    "r": "\r",
                    "t": "\t",
                    "b": "\b",
                    "f": "\f",
                    "v": "\v",
                    "0": "\0",
                    "'": "'",
                    '"': '"',
                    "`": "`",
                    "\\": "\\",
                    "/": "/",
                }
                if nxt in escapes:
                    chars.append(escapes[nxt])
                    continue
                if nxt == "u" and self.pos + 4 <= self.length:
                    hex_value = self.text[self.pos : self.pos + 4]
                    try:
                        chars.append(chr(int(hex_value, 16)))
                        self.pos += 4
                        continue
                    except ValueError:
                        pass
                if nxt == "x" and self.pos + 2 <= self.length:
                    hex_value = self.text[self.pos : self.pos + 2]
                    try:
                        chars.append(chr(int(hex_value, 16)))
                        self.pos += 2
                        continue
                    except ValueError:
                        pass
                chars.append(nxt)
                continue
            if ch == "\n":
                # Las cadenas JS de estos iframes pueden venir con saltos
                # escapados; un salto directo se normaliza a espacio.
                chars.append(" ")
                self.pos += 1
                continue
            chars.append(ch)
            self.pos += 1
        raise SenamhiParseError("String JS sin cierre.")

    def parse_number(self) -> float:
        match = re.match(r"-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?", self.text[self.pos :])
        if not match:
            raise SenamhiParseError("Número JS inválido.")
        token = match.group(0)
        self.pos += len(token)
        try:
            return float(token)
        except ValueError as exc:  # pragma: no cover - defensivo
            raise SenamhiParseError("Número JS inválido.") from exc


def parse_js_literal_at(text: str, pos: int) -> tuple[Any, int]:
    parser = _JSLiteralParser(text, pos)
    value = parser.parse()
    return value, parser.pos


def extract_js_var(text: str, name: str) -> Any:
    match = re.search(rf"(?:var|let|const)\s+{re.escape(name)}\s*=\s*", text)
    if not match:
        raise SenamhiParseError(f"No se encontró la variable JS '{name}'.")
    value, _ = parse_js_literal_at(text, match.end())
    return value


class _TableExtractor(HTMLParser):
    """Extrae tablas HTML de forma determinista usando solo la stdlib."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._frames: list[dict[str, Any]] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in {"script", "style"}:
            self._skip += 1
            return
        if self._skip:
            return
        if tag == "table":
            self._frames.append({"rows": [], "row": None, "cell": None})
            return
        if not self._frames:
            return
        frame = self._frames[-1]
        if tag == "tr":
            frame["row"] = []
        elif tag in {"td", "th"}:
            frame["cell"] = []
        elif tag == "br" and frame.get("cell") is not None:
            frame["cell"].append(" ")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "style"}:
            self._skip = max(0, self._skip - 1)
            return
        if self._skip or not self._frames:
            return
        frame = self._frames[-1]
        if tag in {"td", "th"}:
            cell = frame.get("cell")
            if cell is not None:
                if frame.get("row") is None:
                    frame["row"] = []
                frame["row"].append(_clean("".join(cell), 400))
                frame["cell"] = None
        elif tag == "tr":
            row = frame.get("row")
            if row is not None:
                frame["rows"].append(row)
                frame["row"] = None
        elif tag == "table":
            done = self._frames.pop()
            if done["rows"]:
                self.tables.append(done["rows"])

    def handle_data(self, data: str) -> None:
        if self._skip or not self._frames:
            return
        frame = self._frames[-1]
        if frame.get("cell") is not None:
            frame["cell"].append(data)


def extract_html_tables(text: str) -> list[list[list[str]]]:
    parser = _TableExtractor()
    parser.feed(text)
    parser.close()
    return parser.tables


def _cell_pair(tables: list[list[list[str]]], label: str) -> str:
    wanted = _strip_accents(label).lower()
    for table in tables:
        for row in table:
            for index, cell in enumerate(row):
                normalized = _strip_accents(cell).lower().strip(" :")
                if normalized.startswith(wanted):
                    for nxt in row[index + 1 :]:
                        if nxt.strip():
                            return nxt.strip()
    return ""


def _map_pollutant_header(cell: str) -> str | None:
    key = normalize(cell)
    if key.startswith("fecha"):
        return "date"
    if key.startswith("hora"):
        return "hour"
    if "pm_2_5" in key or "pm25" in key:
        return "pm25"
    if "pm_10" in key or "pm10" in key:
        return "pm10"
    if key.startswith("so_2") or key.startswith("so2"):
        return "so2"
    if key.startswith("no_2") or key.startswith("no2"):
        return "no2"
    if key.startswith("o_3") or key.startswith("o3"):
        return "o3"
    if key == "co" or key.startswith("co_"):
        return "co"
    return None


# ------------------------------------------------------------- parser fuentes
def parse_temperature_label(text: str, *, reference_date: date | None = None) -> dict[str, Any]:
    match = re.search(r"var\s+ddmmaaaahh\s*=\s*['\"]([^'\"]+)['\"]", text)
    if not match:
        raise SenamhiParseError(
            "No se encontró la etiqueta ddmmaaaahh en el iframe de temperatura."
        )
    label = _clean(html.unescape(match.group(1)), 200)
    date_match = re.search(
        r"(\d{1,2})\s+de\s+([A-Za-zÁÉÍÓÚÜáéíóúü]+)(?:\s+de|\s+del)?(?:\s+(\d{4}))?",
        label,
        re.IGNORECASE,
    )
    if not date_match:
        raise SenamhiParseError("La etiqueta de temperatura no contiene una fecha legible.")
    day = int(date_match.group(1))
    month_name = _strip_accents(date_match.group(2)).lower()
    month = MONTHS_ES.get(month_name)
    if not month:
        raise SenamhiParseError("Mes no reconocido en la etiqueta de temperatura.")
    if date_match.group(3):
        year = int(date_match.group(3))
    else:
        # La página oficial publica "Viernes 18 de Diciembre (Entre las 10 y
        # 11 h.)" sin año. Se infiere del día de ingesta en America/Lima; si la
        # fecha quedaría en el futuro (>1 día) se asume el año anterior.
        reference = reference_date or _lima_today()
        year = reference.year
        try:
            candidate = date(year, month, day)
            if candidate > reference + timedelta(days=1):
                year -= 1
        except ValueError:
            pass
    try:
        observed_date = date(year, month, day).isoformat()
    except ValueError as exc:
        raise SenamhiParseError("Fecha inválida en la etiqueta de temperatura.") from exc
    hour_match = re.search(
        r"Entre\s+las\s+(\d{1,2})\s+y\s+(\d{1,2})\s*h", label, re.IGNORECASE
    ) or re.search(r"a\s+las\s+(\d{1,2})\s*h", label, re.IGNORECASE)
    if hour_match:
        hour = int(hour_match.group(1)) % 24
        hour_end = int(hour_match.group(2)) % 24 if hour_match.lastindex and hour_match.lastindex >= 2 else hour
        precision = "hour_interval"
    else:
        hour = _lima_now_label().hour
        hour_end = hour
        precision = "hora_ingesta"
    return {
        "label": label,
        "date": observed_date,
        "hour": hour,
        "hour_end": hour_end,
        "observed_at": _observed_at(observed_date, hour),
        "precision": precision,
    }


def _resolve_coddpto(coddpto: Any, dept_name: Any) -> tuple[str, str, str]:
    raw = "" if coddpto is None else str(coddpto).strip()
    if raw.endswith(".0"):
        raw = raw[:-2]
    code = raw.zfill(2) if raw.isdigit() else ""
    by_name = resolve_department(dept_name)
    if code in DEPT_BY_CODE:
        if by_name == code or by_name is None:
            return DEPT_BY_CODE[code], code, "senamhi_coddpto"
        return "DESCONOCIDO", "", "codigo_nombre_discrepante"
    if by_name:
        return DEPT_BY_CODE[by_name], by_name, "senamhi_nombre"
    return "DESCONOCIDO", "", "unknown"


def _station_base(
    *,
    station_id: str,
    name: str,
    department: str = "DESCONOCIDO",
    department_code: str = "",
    province: str = "",
    district: str = "",
    latitude: float | None = None,
    longitude: float | None = None,
    altitude_m: float | None = None,
    station_code: str = "",
    network: str = "",
    department_source: str = "unknown",
    raw: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": station_id,
        "source": "senamhi",
        "station_code": _clean(station_code, 40),
        "name": _clean(name, 180) or station_id,
        "department": department or "DESCONOCIDO",
        "department_code": department_code or "",
        "province": _clean(province, 120),
        "district": _clean(district, 120),
        "latitude": latitude,
        "longitude": longitude,
        "altitude_m": altitude_m,
        "network": network,
        "department_source": department_source,
        "raw_json": _dumps_limited(raw or {}, 1800),
    }


def parse_temperature_points(
    payload: Any,
    *,
    label_info: dict[str, Any],
    raw_hash: str,
    source_url: str,
) -> dict[str, Any]:
    if not isinstance(payload, list):
        raise SenamhiParseError("El endpoint de temperatura no devolvió una lista JSON.")
    stations: dict[str, dict[str, Any]] = {}
    observations: list[dict[str, Any]] = []
    invalid = 0
    missing = 0
    precipitation_found = 0
    quality = (
        "reportado_senamhi"
        if label_info.get("precision") == "hour_interval"
        else "hora_ingesta"
    )
    for row in payload:
        if not isinstance(row, dict):
            invalid += 1
            continue
        name = _clean(row.get("nomb_esta"), 180)
        if not name:
            invalid += 1
            continue
        lat = _as_float(row.get("dlat_esta"))
        lon = _as_float(row.get("dlon_esta"))
        alt = _as_float(row.get("alti_esta"))
        dep_name = _clean(row.get("dep"), 100)
        prov = _clean(row.get("prov"), 100)
        district = _clean(row.get("dis"), 100)
        cod = "" if row.get("coddpto") is None else str(row.get("coddpto")).strip()
        department, dept_code, dept_source = _resolve_coddpto(cod, dep_name)
        if lat is not None and lon is not None:
            station_id = f"temp:{_slug(name)}:{lat:.5f}:{lon:.5f}"
        else:
            station_id = f"temp:{_slug(name)}:{_slug(dep_name, 20)}:{_slug(district, 20)}"
        temp = _as_float(row.get("temp_esta"))
        lluv = _as_float(row.get("lluv_esta"))
        excerpt = _dumps_limited(
            {
                "source_kind": "puntos_temperatura_actual",
                "nomb_esta": name,
                "temp_esta": row.get("temp_esta"),
                "lluv_esta": row.get("lluv_esta"),
                "dep": dep_name,
                "prov": prov,
                "dis": district,
                "coddpto": cod,
                "alti_esta": row.get("alti_esta"),
                "etiqueta_temporal": label_info.get("label", ""),
            }
        )
        made = False
        if temp is not None:
            if _value_is_valid("temperature", temp):
                observations.append(
                    {
                        "station_id": station_id,
                        "variable": "temperature",
                        "unit": VARIABLES["temperature"]["unit"],
                        "value": float(temp),
                        "observed_at": label_info["observed_at"],
                        "observed_date": label_info["date"],
                        "observed_hour": label_info["hour"],
                        "period_type": "instant",
                        "quality": quality,
                        "source_url": source_url,
                        "raw_hash": raw_hash,
                        "raw_excerpt": excerpt,
                    }
                )
                made = True
            else:
                invalid += 1
        else:
            missing += 1
        if lluv is not None:
            if _value_is_valid("precipitation", lluv):
                observations.append(
                    {
                        "station_id": station_id,
                        "variable": "precipitation",
                        "unit": VARIABLES["precipitation"]["unit"],
                        "value": float(lluv),
                        "observed_at": label_info["observed_at"],
                        "observed_date": label_info["date"],
                        "observed_hour": label_info["hour"],
                        "period_type": "instant",
                        "quality": quality,
                        "source_url": source_url,
                        "raw_hash": raw_hash,
                        "raw_excerpt": excerpt,
                    }
                )
                precipitation_found += 1
                made = True
            else:
                invalid += 1
        if made or row.get("temp_esta") is None:
            stations[station_id] = _station_base(
                station_id=station_id,
                name=name,
                department=department,
                department_code=dept_code,
                province=prov,
                district=district,
                latitude=lat,
                longitude=lon,
                altitude_m=alt,
                network="temperatura_actual",
                department_source=dept_source,
                raw=row,
            )
    return {
        "stations": list(stations.values()),
        "observations": observations,
        "invalid": invalid,
        "missing": missing,
        "precipitation_found": precipitation_found,
        "stations_detected": len(payload),
        "stations_parsed": len(stations),
    }


def parse_air_map(
    text: str,
    *,
    raw_hash: str,
    source_url: str,
) -> dict[str, Any]:
    locations = extract_js_var(text, "locations")
    if not isinstance(locations, list):
        raise SenamhiParseError("El mapa de calidad del aire no contiene 'locations'.")
    no_validated = "datos no validados" in _strip_accents(text).lower()
    quality = "no_validado_senamhi" if no_validated else "reportado_senamhi"
    stations: dict[str, dict[str, Any]] = {}
    observations: list[dict[str, Any]] = []
    invalid = 0
    missing = 0
    station_errors: list[str] = []
    for item in locations:
        if not isinstance(item, list) or len(item) < 5:
            invalid += 1
            continue
        popup = str(item[4] or "")
        label = _clean(item[0], 180)
        lat = _as_float(item[1]) if len(item) > 1 else None
        lon = _as_float(item[2]) if len(item) > 2 else None
        code_match = re.search(r"map_esta\.php\?estacion=(\d+)", popup)
        code = code_match.group(1) if code_match else ""
        tables = extract_html_tables(popup)
        name = _cell_pair(tables, "Estación") or re.sub(
            r"\s*\[.*$", "", html.unescape(label)
        ).strip()
        if not name:
            station_errors.append("Estación sin nombre en el mapa de calidad del aire.")
            continue
        province = _cell_pair(tables, "PROVINCIA")
        district = _cell_pair(tables, "DISTRITO")
        address = _cell_pair(tables, "Dirección")
        alt_match = re.search(
            r"Alt\.?\s*:\s*([\d.,]+)\s*msnm", html.unescape(popup), re.IGNORECASE
        )
        altitude = _as_float(alt_match.group(1)) if alt_match else None
        if normalize(_strip_accents(province)) == "lima":
            department, dept_code, dept_source = "Lima", "15", "province_lima"
        else:
            department, dept_code, dept_source = "DESCONOCIDO", "", "unknown"
        station_id = (
            f"air:{code}"
            if code
            else f"air:{_slug(name)}:{lat:.5f}:{lon:.5f}"
            if lat is not None and lon is not None
            else f"air:{_slug(name)}"
        )
        station = _station_base(
            station_id=station_id,
            name=name,
            department=department,
            department_code=dept_code,
            province=province,
            district=district,
            latitude=lat,
            longitude=lon,
            altitude_m=altitude,
            station_code=code,
            network="calidad_aire_lima",
            department_source=dept_source,
            raw={
                "label": label,
                "province": province,
                "district": district,
                "address": address,
                "code": code,
                "lat": lat,
                "lon": lon,
            },
        )
        # Tabla horaria de concentraciones (Fecha | Hora | PM2.5 | ... | CO).
        made_any = False
        for table in tables:
            if not table:
                continue
            header_map: dict[str, int] = {}
            for index, cell in enumerate(table[0]):
                key = _map_pollutant_header(cell)
                if key and key not in header_map:
                    header_map[key] = index
            if "date" not in header_map or "hour" not in header_map:
                continue
            if not any(key in header_map for key in ("pm25", "pm10", "so2", "no2", "o3", "co")):
                continue
            for row in table[1:]:
                if len(row) < 2:
                    continue
                day = _parse_dmy(row[header_map["date"]] if header_map["date"] < len(row) else "")
                hour = _parse_hour(row[header_map["hour"]] if header_map["hour"] < len(row) else "")
                if not day or hour is None:
                    continue
                for variable in ("pm25", "pm10", "so2", "no2", "o3", "co"):
                    col = header_map.get(variable)
                    if col is None or col >= len(row):
                        continue
                    cell = row[col]
                    if cell in ("", "-", "—"):
                        missing += 1
                        continue
                    value = _as_float(cell)
                    if value is None or not _value_is_valid(variable, value):
                        invalid += 1
                        continue
                    observations.append(
                        {
                            "station_id": station_id,
                            "variable": variable,
                            "unit": VARIABLES[variable]["unit"],
                            "value": float(value),
                            "observed_at": _observed_at(day, hour),
                            "observed_date": day,
                            "observed_hour": hour,
                            "period_type": "hourly",
                            "quality": quality,
                            "source_url": source_url,
                            "raw_hash": raw_hash,
                            "raw_excerpt": _dumps_limited(
                                {
                                    "source_kind": "mapa_calidad_aire",
                                    "estacion": name,
                                    "codigo": code,
                                    "fecha": row[header_map["date"]],
                                    "hora": row[header_map["hour"]],
                                    "variable": variable,
                                    "valor": value,
                                    "unidad": VARIABLES[variable]["unit"],
                                    "fila_cruda": row,
                                }
                            ),
                        }
                    )
                    made_any = True
        stations[station_id] = station
        if not made_any:
            station_errors.append(f"{name}: sin filas horarias válidas en el popup.")
    return {
        "stations": list(stations.values()),
        "observations": observations,
        "invalid": invalid,
        "missing": missing,
        "stations_detected": len(locations),
        "stations_parsed": len(stations),
        "quality": quality,
        "errors": station_errors,
    }


def _decode_js_text(value: str) -> str:
    """Decodifica escapes JS simples en textos de títulos/ejes."""

    def replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if token.startswith("\\u"):
            try:
                return chr(int(token[2:], 16))
            except ValueError:
                return token
        if token.startswith("\\x"):
            try:
                return chr(int(token[2:], 16))
            except ValueError:
                return token
        table = {
            "\\n": "\n",
            "\\r": "\r",
            "\\t": "\t",
            "\\b": "\b",
            "\\f": "\f",
            "\\v": "\v",
            "\\0": "\0",
            "\\'": "'",
            '\\"': '"',
            "\\\\": "\\",
            "\\/": "/",
        }
        return table.get(token, match.group(0))

    return re.sub(r"\\u[0-9a-fA-F]{4}|\\x[0-9a-fA-F]{2}|\\.", replace, value)


def parse_highcharts_chart(text: str) -> dict[str, Any]:
    """Extrae título, categorías y series del HTML Highcharts público."""
    stripped = _strip_js_comments(text)
    quoted = r"'((?:\\.|[^'])*)'|\"((?:\\.|[^\"])*)\""
    chart_match = re.search(
        r"title\s*:\s*\{\s*text\s*:\s*(?:" + quoted + ")", stripped, re.DOTALL
    )
    chart_title = ""
    if chart_match:
        chart_title = html.unescape(
            _decode_js_text(chart_match.group(1) or chart_match.group(2) or "")
        )
    yaxis_match = re.search(
        r"yAxis\s*:\s*\{.*?title\s*:\s*\{\s*text\s*:\s*(?:" + quoted + ")",
        stripped,
        re.DOTALL,
    )
    yaxis_title = ""
    if yaxis_match:
        yaxis_title = html.unescape(
            _decode_js_text(yaxis_match.group(1) or yaxis_match.group(2) or "")
        )
    categories: list[Any] = []
    cat_match = re.search(r"categories\s*:\s*", stripped)
    if cat_match:
        try:
            parsed, _ = parse_js_literal_at(stripped, cat_match.end())
            if isinstance(parsed, list):
                categories = parsed
        except SenamhiParseError:
            categories = []
    series_raw: list[Any] = []
    series_match = re.search(r"series\s*:\s*", stripped)
    if series_match:
        parsed_series, _ = parse_js_literal_at(stripped, series_match.end())
        if isinstance(parsed_series, list):
            series_raw = parsed_series
        elif isinstance(parsed_series, dict):
            series_raw = [parsed_series]
    series: list[dict[str, Any]] = []
    for item in series_raw:
        if not isinstance(item, dict):
            continue
        data = item.get("data")
        if not isinstance(data, list):
            continue
        values: list[float | None] = []
        for value in data:
            number = _as_float(value)
            values.append(number)
        series.append({"name": _clean(item.get("name"), 180), "data": values})
    return {
        "title": chart_title.strip(),
        "yaxis_title": yaxis_title.strip(),
        "categories": categories,
        "series": series,
    }


def _pick_concentration_series(
    series: list[dict[str, Any]], variable: str
) -> dict[str, Any] | None:
    label = VARIABLES[variable]["label"].lower().replace(".", "")
    candidates = [
        item
        for item in series
        if not item.get("name", "").strip().upper().startswith("ECA")
        and item.get("data")
    ]
    for item in candidates:
        name = item.get("name", "").lower().replace(".", "")
        if label in name or variable in name:
            return item
    return candidates[-1] if candidates else None


def parse_air_daily_chart(
    text: str,
    *,
    station: dict[str, Any],
    variable: str,
    raw_hash: str,
    source_url: str,
) -> dict[str, Any]:
    chart = parse_highcharts_chart(text)
    categories = chart["categories"]
    chosen = _pick_concentration_series(chart["series"], variable)
    observations: list[dict[str, Any]] = []
    invalid = 0
    missing = 0
    if not categories or chosen is None:
        return {
            "observations": observations,
            "invalid": invalid,
            "missing": missing,
            "title": chart["title"],
            "yaxis_title": chart["yaxis_title"],
            "series_name": chosen["name"] if chosen else "",
            "category_count": len(categories),
        }
    yaxis = chart["yaxis_title"].lower()
    unit = "µg/m³" if ("g/m" in yaxis or "µg" in yaxis or "ug" in yaxis) else VARIABLES[variable]["unit"]
    values = chosen["data"]
    for index, category in enumerate(categories):
        day = _parse_dmy(category)
        if not day:
            invalid += 1
            continue
        raw_value = values[index] if index < len(values) else None
        if raw_value is None:
            missing += 1
            continue
        if not _value_is_valid(variable, raw_value):
            invalid += 1
            continue
        observations.append(
            {
                "station_id": station["id"],
                "variable": variable,
                "unit": unit,
                "value": float(raw_value),
                "observed_at": _observed_at(day, None),
                "observed_date": day,
                "observed_hour": None,
                "period_type": "daily",
                "quality": "reportado_senamhi",
                "source_url": source_url,
                "raw_hash": raw_hash,
                "raw_excerpt": _dumps_limited(
                    {
                        "source_kind": "dato_dia",
                        "estacion": station.get("name", ""),
                        "codigo": station.get("station_code", ""),
                        "variable": variable,
                        "fecha": category,
                        "valor_crudo": raw_value,
                        "serie": chosen["name"],
                        "eje_y": chart["yaxis_title"],
                    }
                ),
            }
        )
    return {
        "observations": observations,
        "invalid": invalid,
        "missing": missing,
        "title": chart["title"],
        "yaxis_title": chart["yaxis_title"],
        "series_name": chosen["name"],
        "category_count": len(categories),
    }


def _parse_met_title(title: str) -> tuple[str, str, str]:
    clean = _clean(title, 200)
    match = re.match(r"ESTACI[OÓ]N:\s*(.+?)\s*-\s*(.+)$", clean, re.IGNORECASE)
    if not match:
        return clean or "ESTACIÓN SEA", "", ""
    return match.group(1).strip(), "", match.group(2).strip()


def parse_met_hourly_chart(
    text: str,
    *,
    station_code: str,
    variable: str,
    raw_hash: str,
    source_url: str,
) -> dict[str, Any]:
    chart = parse_highcharts_chart(text)
    categories = chart["categories"]
    name_full, _, zone = _parse_met_title(chart["title"])
    station_name = name_full or f"ESTACIÓN {station_code}"
    if normalize(_strip_accents(zone)).startswith("lima"):
        department, dept_code, dept_source = "Lima", "15", "chart_zone_lima"
    else:
        department, dept_code, dept_source = "DESCONOCIDO", "", "unknown"
    station = _station_base(
        station_id=f"met:{station_code}",
        name=station_name,
        department=department,
        department_code=dept_code,
        province="",
        district="",
        latitude=None,
        longitude=None,
        altitude_m=None,
        station_code=station_code,
        network="red_met_historica_lima",
        department_source=dept_source,
        raw={
            "title": chart["title"],
            "zone": zone,
            "station_code": station_code,
            "source": "dato_hora_met",
        },
    )
    chosen = _pick_concentration_series(chart["series"], "temperature" if variable == "temperature" else "precipitation")
    observations: list[dict[str, Any]] = []
    invalid = 0
    missing = 0
    if not categories or chosen is None:
        return {
            "station": station,
            "observations": [],
            "invalid": 0,
            "missing": 0,
            "title": chart["title"],
            "yaxis_title": chart["yaxis_title"],
            "series_name": chosen["name"] if chosen else "",
            "category_count": len(categories),
        }
    yaxis_label = chart["yaxis_title"]
    yaxis_norm = _strip_accents(yaxis_label).lower()
    factor = 1.0
    raw_unit = yaxis_label
    quality = "reportado_senamhi"
    if variable == "precipitation":
        if "minuto" in yaxis_norm:
            factor = 60.0
            raw_unit = "mm/min"
            quality = "reportado_senamhi_normalizado"
        elif "hora" in yaxis_norm:
            factor = 1.0
            raw_unit = "mm/h"
            quality = "reportado_senamhi_normalizado"
        else:
            factor = 1.0
            raw_unit = yaxis_label or "mm"
            quality = "reportado_senamhi_unidad_inferida"
    values = chosen["data"]
    for index, category in enumerate(categories):
        cat_text = _clean(category, 40)
        match = re.match(r"(\d{1,2}/\d{1,2}/\d{4})\s*(\d{1,2}):(\d{2})", cat_text)
        if not match:
            invalid += 1
            continue
        day = _parse_dmy(match.group(1))
        hour = int(match.group(2))
        if not day or not 0 <= hour <= 23:
            invalid += 1
            continue
        raw_value = values[index] if index < len(values) else None
        if raw_value is None:
            missing += 1
            continue
        if not _value_is_valid(variable, raw_value):
            invalid += 1
            continue
        normalized_value = float(raw_value) * factor
        if not _value_is_valid(variable, normalized_value):
            invalid += 1
            continue
        observations.append(
            {
                "station_id": station["id"],
                "variable": variable,
                "unit": VARIABLES[variable]["unit"],
                "value": normalized_value,
                "observed_at": _observed_at(day, hour),
                "observed_date": day,
                "observed_hour": hour,
                "period_type": "hourly",
                "quality": quality,
                "source_url": source_url,
                "raw_hash": raw_hash,
                "raw_excerpt": _dumps_limited(
                    {
                        "source_kind": "dato_hora_met",
                        "estacion": station_name,
                        "codigo": station_code,
                        "variable": variable,
                        "categoria": cat_text,
                        "valor_crudo": raw_value,
                        "unidad_origen": raw_unit,
                        "factor_a_mm": factor if variable == "precipitation" else None,
                        "valor_normalizado": normalized_value,
                        "serie": chosen["name"],
                    }
                ),
            }
        )
    return {
        "station": station,
        "observations": observations,
        "invalid": invalid,
        "missing": missing,
        "title": chart["title"],
        "yaxis_title": yaxis_label,
        "series_name": chosen["name"],
        "category_count": len(categories),
    }


# --------------------------------------------------------------- persistencia
def create_senamhi_run(
    settings: Settings,
    *,
    trigger: str = "manual",
    created_by: int | None = None,
    ip: str = "",
) -> str:
    run_id = f"srun_{uuid.uuid4().hex[:16]}"
    stamp = now_iso()
    with db(settings) as conn:
        conn.execute(
            """INSERT INTO senamhi_runs
               (id, trigger, status, started_at, created_by, ip, message)
               VALUES (?, ?, 'running', ?, ?, ?, 'Sincronización SENAMHI en curso.')""",
            (run_id, trigger, stamp, created_by, ip[:80]),
        )
    return run_id


def mark_stale_senamhi_runs(settings: Settings) -> int:
    stamp = now_iso()
    with db(settings) as conn:
        cursor = conn.execute(
            """UPDATE senamhi_runs
               SET status = 'error',
                   finished_at = COALESCE(finished_at, ?),
                   message = CASE
                       WHEN message = '' OR message LIKE '%en curso%'
                       THEN 'Interrumpida por reinicio o apagado del servicio.'
                       ELSE message END
               WHERE status = 'running'""",
            (stamp,),
        )
        return int(cursor.rowcount or 0)


def _estimated_next_run_at(settings: Settings) -> str | None:
    if not settings.senamhi_enabled or not settings.senamhi_autorun:
        return None
    candidate = datetime.now(timezone.utc) + timedelta(
        minutes=settings.senamhi_interval_minutes
    )
    return candidate.replace(microsecond=0).isoformat()


def finish_senamhi_run(
    settings: Settings,
    run_id: str,
    status: str,
    *,
    counts: dict[str, int],
    variables: dict[str, int],
    sources: dict[str, Any],
    errors: list[dict[str, Any]],
    stations_count: int,
    message: str,
    duration_ms: int,
    next_run_at: str | None = None,
) -> None:
    stamp = now_iso()
    with db(settings) as conn:
        conn.execute(
            """UPDATE senamhi_runs
               SET status = ?, finished_at = ?, duration_ms = ?,
                   found = ?, new_count = ?, updated = ?, duplicates = ?,
                   errors_count = ?, retries = ?, invalid_count = ?,
                   stations_count = ?, variables_json = ?, sources_json = ?,
                   errors_json = ?, message = ?, next_run_at = ?
               WHERE id = ?""",
            (
                status,
                stamp,
                int(duration_ms),
                int(counts.get("found", 0)),
                int(counts.get("new", 0)),
                int(counts.get("updated", 0)),
                int(counts.get("duplicates", 0)),
                int(counts.get("errors_count", 0)),
                int(counts.get("retries", 0)),
                int(counts.get("invalid", 0)),
                int(stations_count),
                _dumps_limited(variables, 4000),
                _dumps_limited(sources, 20000),
                _dumps_limited(errors, 8000),
                _clean(message, 1500),
                next_run_at
                if next_run_at is not None
                else _estimated_next_run_at(settings),
                run_id,
            ),
        )


def _run_row(row: Any) -> dict[str, Any]:
    data = dict(row)
    return {
        "id": data["id"],
        "run_id": data["id"],
        "trigger": data.get("trigger", "manual"),
        "status": data.get("status", "running"),
        "started_at": data.get("started_at"),
        "finished_at": data.get("finished_at"),
        "duration_ms": data.get("duration_ms"),
        "found": int(data.get("found") or 0),
        "new": int(data.get("new_count") or 0),
        "new_count": int(data.get("new_count") or 0),
        "updated": int(data.get("updated") or 0),
        "duplicates": int(data.get("duplicates") or 0),
        "errors_count": int(data.get("errors_count") or 0),
        "retries": int(data.get("retries") or 0),
        "invalid_count": int(data.get("invalid_count") or 0),
        "stations_count": int(data.get("stations_count") or 0),
        "variables": _json_load(data.get("variables_json"), {}),
        "sources": _json_load(data.get("sources_json"), {}),
        "errors": _json_load(data.get("errors_json"), []),
        "message": data.get("message") or "",
        "next_run_at": data.get("next_run_at"),
        "created_by": data.get("created_by"),
        "ip": data.get("ip") or "",
    }


def latest_senamhi_run(settings: Settings) -> dict[str, Any] | None:
    with db(settings) as conn:
        row = conn.execute(
            "SELECT * FROM senamhi_runs ORDER BY started_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
    return _run_row(row) if row is not None else None


def get_senamhi_run(settings: Settings, run_id: str) -> dict[str, Any] | None:
    with db(settings) as conn:
        row = conn.execute("SELECT * FROM senamhi_runs WHERE id = ?", (run_id,)).fetchone()
    return _run_row(row) if row is not None else None


def list_senamhi_runs(settings: Settings, *, limit: int = 20, offset: int = 0) -> dict[str, Any]:
    with db(settings) as conn:
        total = int(
            conn.execute("SELECT COUNT(*) AS n FROM senamhi_runs").fetchone()["n"]
        )
        rows = conn.execute(
            """SELECT * FROM senamhi_runs
               ORDER BY started_at DESC, rowid DESC LIMIT ? OFFSET ?""",
            (int(limit), int(offset)),
        ).fetchall()
    return {
        "items": [_run_row(row) for row in rows],
        "total": total,
        "limit": int(limit),
        "offset": int(offset),
    }


def _save_raw(
    settings: Settings,
    run_id: str,
    *,
    source_kind: str,
    url: str,
    http_status: int,
    content: bytes,
) -> dict[str, Any]:
    fetched_at = now_iso()
    sha = _hash_bytes(content)
    compressed = zlib.compress(content, level=6)
    with db(settings) as conn:
        cursor = conn.execute(
            """INSERT INTO senamhi_raw
               (run_id, source_kind, url, fetched_at, http_status, bytes,
                sha256, content_encoding, content)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'zlib', ?)""",
            (
                run_id,
                source_kind[:80],
                url[:600],
                fetched_at,
                int(http_status),
                len(content),
                sha,
                compressed,
            ),
        )
        raw_id = int(cursor.lastrowid)
    return {
        "raw_id": raw_id,
        "source_kind": source_kind,
        "url": url,
        "fetched_at": fetched_at,
        "http_status": int(http_status),
        "bytes": len(content),
        "sha256": sha,
        "content_encoding": "zlib",
    }


def _upsert_station(conn: Any, station: dict[str, Any], stamp: str) -> bool:
    existing = conn.execute(
        "SELECT * FROM senamhi_stations WHERE id = ?", (station["id"],)
    ).fetchone()
    if existing is None:
        conn.execute(
            """INSERT INTO senamhi_stations
               (id, source, station_code, name, department, department_code,
                province, district, latitude, longitude, altitude_m, network,
                department_source, first_seen_at, last_seen_at, raw_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                station["id"],
                station.get("source", "senamhi"),
                station.get("station_code", ""),
                station["name"],
                station.get("department") or "DESCONOCIDO",
                station.get("department_code") or "",
                station.get("province") or "",
                station.get("district") or "",
                station.get("latitude"),
                station.get("longitude"),
                station.get("altitude_m"),
                station.get("network") or "",
                station.get("department_source") or "unknown",
                stamp,
                stamp,
                station.get("raw_json") or "",
            ),
        )
        return True
    old = dict(existing)
    new_dept = station.get("department") or ""
    old_dept = old.get("department") or "DESCONOCIDO"
    if new_dept and new_dept != "DESCONOCIDO":
        department, dept_code, dept_source = (
            new_dept,
            station.get("department_code") or "",
            station.get("department_source") or old.get("department_source") or "unknown",
        )
    else:
        department = old_dept
        dept_code = old.get("department_code") or ""
        dept_source = old.get("department_source") or "unknown"
    conn.execute(
        """UPDATE senamhi_stations
           SET station_code = ?, name = ?, department = ?, department_code = ?,
               province = ?, district = ?, latitude = ?, longitude = ?,
               altitude_m = ?, network = ?, department_source = ?,
               last_seen_at = ?, raw_json = ?
           WHERE id = ?""",
        (
            station.get("station_code") or old.get("station_code") or "",
            station.get("name") or old.get("name"),
            department,
            dept_code,
            station.get("province") or old.get("province") or "",
            station.get("district") or old.get("district") or "",
            station.get("latitude")
            if station.get("latitude") is not None
            else old.get("latitude"),
            station.get("longitude")
            if station.get("longitude") is not None
            else old.get("longitude"),
            station.get("altitude_m")
            if station.get("altitude_m") is not None
            else old.get("altitude_m"),
            station.get("network") or old.get("network") or "",
            dept_source,
            stamp,
            station.get("raw_json") or old.get("raw_json") or "",
            station["id"],
        ),
    )
    return False


def _apply_payload(
    conn: Any,
    *,
    stations: Iterable[dict[str, Any]],
    observations: Iterable[dict[str, Any]],
    stamp: str,
) -> dict[str, int]:
    stations_new = 0
    seen_stations: set[str] = set()
    for station in stations:
        if station["id"] in seen_stations:
            continue
        seen_stations.add(station["id"])
        if _upsert_station(conn, station, stamp):
            stations_new += 1
    counts = {"new": 0, "updated": 0, "duplicates": 0, "applied": 0}
    for obs in observations:
        key = (
            obs["station_id"],
            obs["variable"],
            obs["observed_at"],
            obs["period_type"],
        )
        existing = conn.execute(
            """SELECT id, value, unit, quality, source_url, raw_hash
               FROM senamhi_observations
               WHERE station_id = ? AND variable = ? AND observed_at = ?
                 AND period_type = ?""",
            key,
        ).fetchone()
        if existing is None:
            conn.execute(
                """INSERT INTO senamhi_observations
                   (station_id, variable, unit, value, observed_at, observed_date,
                    observed_hour, period_type, quality, source_url, raw_hash,
                    raw_excerpt, ingested_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    obs["station_id"],
                    obs["variable"],
                    obs["unit"],
                    float(obs["value"]),
                    obs["observed_at"],
                    obs["observed_date"],
                    obs.get("observed_hour"),
                    obs["period_type"],
                    obs.get("quality") or "reportado_senamhi",
                    obs.get("source_url") or "",
                    obs.get("raw_hash") or "",
                    (obs.get("raw_excerpt") or "")[:MAX_RAW_EXCERPT],
                    stamp,
                    stamp,
                ),
            )
            counts["new"] += 1
            counts["applied"] += 1
            continue
        changed = (
            abs(float(existing["value"]) - float(obs["value"])) > 1e-9
            or existing["unit"] != obs["unit"]
            or existing["quality"] != (obs.get("quality") or "reportado_senamhi")
            or existing["source_url"] != (obs.get("source_url") or "")
        )
        if changed:
            conn.execute(
                """UPDATE senamhi_observations
                   SET value = ?, unit = ?, quality = ?, source_url = ?,
                       raw_hash = ?, raw_excerpt = ?, updated_at = ?
                   WHERE id = ?""",
                (
                    float(obs["value"]),
                    obs["unit"],
                    obs.get("quality") or "reportado_senamhi",
                    obs.get("source_url") or "",
                    obs.get("raw_hash") or "",
                    (obs.get("raw_excerpt") or "")[:MAX_RAW_EXCERPT],
                    stamp,
                    existing["id"],
                ),
            )
            counts["updated"] += 1
            counts["applied"] += 1
        else:
            counts["duplicates"] += 1
    return counts


def recompute_monthly_conn(
    conn: Any,
    months: Iterable[tuple[int, int]],
    *,
    stamp: str | None = None,
) -> dict[str, int]:
    """Recalcula agregados mensuales por estación y departamento."""
    computed_at = stamp or now_iso()
    station_rows = 0
    department_rows = 0
    for year, month in sorted(set(months)):
        if not 1 <= int(month) <= 12:
            continue
        year = int(year)
        month = int(month)
        conn.execute(
            "DELETE FROM senamhi_monthly WHERE year = ? AND month = ?",
            (year, month),
        )
        prefix = f"{year:04d}-{month:02d}-%"
        rows = conn.execute(
            """SELECT o.station_id, o.variable, o.unit, o.observed_date,
                      o.period_type, o.value, s.department, s.department_code
               FROM senamhi_observations o
               JOIN senamhi_stations s ON s.id = o.station_id
               WHERE o.observed_date LIKE ?
               ORDER BY o.station_id, o.variable, o.observed_date, o.period_type""",
            (prefix,),
        ).fetchall()
        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            key = (row["station_id"], row["variable"])
            entry = grouped.setdefault(
                key,
                {
                    "department": row["department"] or "DESCONOCIDO",
                    "department_code": row["department_code"] or "",
                    "unit": row["unit"] or VARIABLES.get(row["variable"], {}).get("unit", ""),
                    "daily": {},
                    "intraday": {},
                    "count": 0,
                },
            )
            entry["count"] += 1
            day = row["observed_date"]
            if row["period_type"] == "daily":
                entry["daily"][day] = float(row["value"])
            else:
                entry["intraday"].setdefault(day, []).append(float(row["value"]))
        days_in_month = calendar.monthrange(year, month)[1]
        station_monthly: list[dict[str, Any]] = []
        station_days: dict[tuple[str, str], set[str]] = {}
        for (station_id, variable), entry in grouped.items():
            meta = VARIABLES.get(variable, {"aggregation": "mean", "unit": entry["unit"]})
            aggregation = meta["aggregation"]
            daily_values: dict[str, float] = dict(entry["daily"])
            for day, values in entry["intraday"].items():
                if day in daily_values or not values:
                    continue
                if aggregation == "cumulative":
                    daily_values[day] = sum(values)
                else:
                    daily_values[day] = sum(values) / len(values)
            if not daily_values:
                continue
            ordered = [daily_values[day] for day in sorted(daily_values)]
            if aggregation == "cumulative":
                value = sum(ordered)
            else:
                value = sum(ordered) / len(ordered)
            days_covered = len(ordered)
            missing_days = max(0, days_in_month - days_covered)
            coverage_pct = round(days_covered / days_in_month * 100.0, 2)
            is_complete = 1 if days_covered >= days_in_month else 0
            record = {
                "level": "station",
                "station_id": station_id,
                "department": entry["department"],
                "department_code": entry["department_code"],
                "variable": variable,
                "year": year,
                "month": month,
                "aggregation": aggregation,
                "unit": meta.get("unit") or entry["unit"],
                "value": round(float(value), 6),
                "observations_count": int(entry["count"]),
                "days_covered": int(days_covered),
                "days_in_month": int(days_in_month),
                "missing_days": int(missing_days),
                "coverage_pct": coverage_pct,
                "stations_observed": 1,
                "is_complete": is_complete,
                "computed_at": computed_at,
            }
            station_monthly.append(record)
            station_days[(station_id, variable)] = set(daily_values)
            conn.execute(
                """INSERT INTO senamhi_monthly
                   (level, station_id, department, department_code, variable,
                    year, month, aggregation, unit, value, observations_count,
                    days_covered, days_in_month, missing_days, coverage_pct,
                    stations_observed, is_complete, computed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "station",
                    station_id,
                    entry["department"],
                    entry["department_code"],
                    variable,
                    year,
                    month,
                    aggregation,
                    meta.get("unit") or entry["unit"],
                    record["value"],
                    record["observations_count"],
                    record["days_covered"],
                    record["days_in_month"],
                    record["missing_days"],
                    record["coverage_pct"],
                    1,
                    record["is_complete"],
                    computed_at,
                ),
            )
            station_rows += 1
        # Agregado departamental: promedio simple de estaciones con dato.
        dept_groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for record in station_monthly:
            key = (record["department"], record["department_code"], record["variable"])
            dept_groups.setdefault(key, []).append(record)
        for (department, dept_code, variable), records in dept_groups.items():
            meta = VARIABLES.get(variable, {"aggregation": "mean", "unit": records[0]["unit"]})
            values = [item["value"] for item in records if item["value"] is not None]
            if not values:
                continue
            union_days: set[str] = set()
            for item in records:
                union_days |= station_days.get((item["station_id"], variable), set())
            days_covered = len(union_days)
            days_in_month = records[0]["days_in_month"]
            missing_days = max(0, days_in_month - days_covered)
            coverage_pct = round(days_covered / days_in_month * 100.0, 2) if days_in_month else 0.0
            is_complete = 1 if days_covered >= days_in_month else 0
            aggregation = (
                "mean_station_cumulative"
                if meta["aggregation"] == "cumulative"
                else "mean"
            )
            conn.execute(
                """INSERT INTO senamhi_monthly
                   (level, station_id, department, department_code, variable,
                    year, month, aggregation, unit, value, observations_count,
                    days_covered, days_in_month, missing_days, coverage_pct,
                    stations_observed, is_complete, computed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "department",
                    "",
                    department,
                    dept_code,
                    variable,
                    year,
                    month,
                    aggregation,
                    meta.get("unit") or records[0]["unit"],
                    round(sum(values) / len(values), 6),
                    int(sum(item["observations_count"] for item in records)),
                    days_covered,
                    days_in_month,
                    missing_days,
                    coverage_pct,
                    len(records),
                    is_complete,
                    computed_at,
                ),
            )
            department_rows += 1
    return {"station_rows": station_rows, "department_rows": department_rows}


def recompute_monthly(
    settings: Settings,
    months: Iterable[tuple[int, int]],
    *,
    stamp: str | None = None,
) -> dict[str, int]:
    with db(settings) as conn:
        return recompute_monthly_conn(conn, months, stamp=stamp)


# -------------------------------------------------------------- sincronización
def _make_client(settings: Settings) -> Any:
    if httpx is None:  # pragma: no cover - depende del entorno
        raise SenamhiUnavailableError("Falta la dependencia httpx para el conector SENAMHI.")
    return httpx.AsyncClient(
        timeout=httpx.Timeout(
            float(settings.senamhi_timeout_seconds),
            connect=min(8.0, max(3.0, float(settings.senamhi_timeout_seconds) / 3.0)),
        ),
        follow_redirects=False,
        headers={
            "User-Agent": settings.senamhi_user_agent,
            "Accept": "text/html,application/json;q=0.9,*/*;q=0.5",
            "Accept-Language": "es-PE,es;q=0.9,en;q=0.5",
        },
    )


class SenamhiSync:
    """Ejecuta una sincronización completa contra los endpoints oficiales."""

    def __init__(
        self,
        settings: Settings,
        client: Any,
        *,
        sleep_func: Any = asyncio.sleep,
        clock_func: Any = time.monotonic,
        today_func: Any | None = None,
    ) -> None:
        self.settings = settings
        self.client = client
        self.sleep = sleep_func
        self.limiter = RateLimiter(
            settings.senamhi_request_interval_ms / 1000.0,
            sleep_func=sleep_func,
            clock_func=clock_func,
        )
        self.today_func = today_func or _lima_today
        self.retries = 0
        self.raw_written = 0
        self.raw_bytes = 0
        self.consecutive_failures = 0
        self.circuit_open = False

    def _note_fetch_failure(self) -> None:
        self.consecutive_failures += 1
        if self.consecutive_failures >= CIRCUIT_FAILURE_THRESHOLD:
            self.circuit_open = True

    def _note_fetch_success(self) -> None:
        self.consecutive_failures = 0

    async def _fetch(
        self,
        run_id: str,
        source_kind: str,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        _official_url(url)
        if self.circuit_open:
            raise SenamhiSourceError(
                f"{source_kind}: circuito abierto tras fallos consecutivos de red; "
                "se omite para no insistir contra la fuente."
            )
        full_url = f"{url}?{urlencode(params)}" if params else url
        response, attempts = await request_with_retries(
            self.client,
            method,
            url,
            params=params,
            data=data,
            timeout=float(self.settings.senamhi_timeout_seconds),
            max_attempts=self.settings.senamhi_max_retries,
            limiter=self.limiter,
            sleep_func=self.sleep,
        )
        self.retries += max(0, len(attempts) - 1)
        if response is None:
            self._note_fetch_failure()
            detail = attempts[-1]["error"] if attempts else "sin respuesta"
            raise SenamhiSourceError(f"{source_kind}: fallo de red ({detail}).")
        status = int(getattr(response, "status_code", 0) or 0)
        if status != 200:
            if status in RETRYABLE_STATUSES:
                self._note_fetch_failure()
            raise SenamhiSourceError(f"{source_kind}: HTTP {status} (no se siguen redirecciones).")
        self._note_fetch_success()
        content = bytes(response.content or b"")
        if len(content) > MAX_RESPONSE_BYTES:
            raise SenamhiSourceError(
                f"{source_kind}: respuesta demasiado grande ({len(content)} bytes)."
            )
        raw_info = _save_raw(
            self.settings,
            run_id,
            source_kind=source_kind,
            url=full_url,
            http_status=status,
            content=content,
        )
        raw_info["attempts"] = len(attempts)
        raw_info["retries"] = max(0, len(attempts) - 1)
        self.raw_written += 1
        self.raw_bytes += len(content)
        return _decode_response(content), raw_info

    def _persist(
        self,
        stations: list[dict[str, Any]],
        observations: list[dict[str, Any]],
    ) -> dict[str, int]:
        if not stations and not observations:
            return {"new": 0, "updated": 0, "duplicates": 0, "applied": 0}
        stamp = now_iso()
        with db(self.settings) as conn:
            return _apply_payload(
                conn, stations=stations, observations=observations, stamp=stamp
            )

    async def run(self, run_id: str, *, trigger: str = "manual", user_id: int | None = None, ip: str = "") -> dict[str, Any]:
        started_monotonic = time.monotonic()
        counts = {
            "found": 0,
            "new": 0,
            "updated": 0,
            "duplicates": 0,
            "errors_count": 0,
            "retries": 0,
            "invalid": 0,
        }
        variables_found: dict[str, int] = {}
        sources: dict[str, Any] = {
            "temperatura_actual": {
                "label": "Temperatura actual (red nacional)",
                "status": "pending",
                "urls": [TEMP_PAGE_URL, TEMP_POINTS_URL],
                "requests": 0,
                "ok_requests": 0,
                "bytes": 0,
                "raw_hashes": [],
                "found": 0,
                "new": 0,
                "updated": 0,
                "duplicates": 0,
                "invalid": 0,
                "stations_detected": 0,
                "errors": [],
                "retries": 0,
            },
            "calidad_aire_mapa": {
                "label": "Calidad del aire (mapa público Lima)",
                "status": "pending",
                "urls": [AIR_MAP_URL],
                "requests": 0,
                "ok_requests": 0,
                "bytes": 0,
                "raw_hashes": [],
                "found": 0,
                "new": 0,
                "updated": 0,
                "duplicates": 0,
                "invalid": 0,
                "stations_detected": 0,
                "quality": "",
                "errors": [],
                "retries": 0,
            },
            "calidad_aire_diario": {
                "label": "Calidad del aire (medias diarias públicas)",
                "status": "pending",
                "url": AIR_DAILY_URL,
                "requests": 0,
                "ok_requests": 0,
                "bytes": 0,
                "raw_hashes": [],
                "found": 0,
                "new": 0,
                "updated": 0,
                "duplicates": 0,
                "invalid": 0,
                "stations": 0,
                "variables": sorted(AIR_HISTORY_CONTS.values()),
                "errors": [],
                "retries": 0,
                "empty_responses": 0,
            },
            "met_historico": {
                "label": "Red meteorológica SEA Lima (temperatura/precipitación horaria)",
                "status": "pending",
                "url": MET_HOURLY_URL,
                "requests": 0,
                "ok_requests": 0,
                "bytes": 0,
                "raw_hashes": [],
                "found": 0,
                "new": 0,
                "updated": 0,
                "duplicates": 0,
                "invalid": 0,
                "stations": 0,
                "variables": ["temperature", "precipitation"],
                "errors": [],
                "retries": 0,
                "empty_responses": 0,
            },
            "precipitacion_actual": {
                "label": "Precipitación actual (red nacional)",
                "status": "unavailable",
                "note": "Pendiente de consultar el endpoint de temperatura actual.",
                "non_null_rows": 0,
                "found": 0,
            },
        }
        errors: list[dict[str, Any]] = []
        affected_months: set[tuple[int, int]] = set()
        stations_touched: set[str] = set()
        all_sources_ok = 0
        source_failures = 0
        air_station_payloads: list[dict[str, Any]] = []
        met_station_payloads: dict[str, dict[str, Any]] = {}

        def register_source(
            name: str,
            *,
            ok: bool,
            parsed: dict[str, Any] | None = None,
            applied: dict[str, int] | None = None,
        ) -> None:
            nonlocal all_sources_ok, source_failures
            entry = sources[name]
            entry["status"] = "ok" if ok else "error"
            if ok:
                all_sources_ok += 1
            else:
                source_failures += 1
            if parsed is not None:
                obs_list = parsed.get("observations") or []
                entry["found"] = len(obs_list)
                invalid_count = int(parsed.get("invalid") or 0)
                entry["invalid"] += invalid_count
                counts["invalid"] += invalid_count
                entry["stations_detected"] = int(
                    parsed.get("stations_detected")
                    or len(parsed.get("stations") or [])
                    or entry.get("stations_detected")
                    or 0
                )
                for station in parsed.get("stations") or []:
                    stations_touched.add(station["id"])
            if applied is not None:
                entry["new"] += int(applied.get("new", 0))
                entry["updated"] += int(applied.get("updated", 0))
                entry["duplicates"] += int(applied.get("duplicates", 0))
                counts["new"] += int(applied.get("new", 0))
                counts["updated"] += int(applied.get("updated", 0))
                counts["duplicates"] += int(applied.get("duplicates", 0))

        def record_error(source: str, message: str, **extra: Any) -> None:
            entry = sources.setdefault(
                source, {"label": source, "status": "error", "errors": []}
            )
            entry.setdefault("errors", [])
            if len(entry["errors"]) < 12:
                entry["errors"].append(message[:500])
            if len(errors) < 80:
                errors.append({"source": source, "error": message[:500], **extra})
            counts["errors_count"] += 1

        def count_variables(observations: Iterable[dict[str, Any]]) -> None:
            for obs in observations:
                counts["found"] += 1
                variables_found[obs["variable"]] = variables_found.get(obs["variable"], 0) + 1
                observed_date = obs.get("observed_date") or ""
                if len(observed_date) >= 7:
                    try:
                        affected_months.add(
                            (int(observed_date[0:4]), int(observed_date[5:7]))
                        )
                    except ValueError:
                        pass

        try:
            # 1) Temperatura actual (red nacional) + sondeo de lluvia actual.
            try:
                label_text, raw_label = await self._fetch(
                    run_id,
                    "temperatura_etiqueta",
                    "GET",
                    TEMP_PAGE_URL,
                )
                sources["temperatura_actual"]["requests"] += 1
                sources["temperatura_actual"]["ok_requests"] += 1
                sources["temperatura_actual"]["bytes"] += raw_label["bytes"]
                sources["temperatura_actual"]["retries"] += raw_label["retries"]
                sources["temperatura_actual"]["raw_hashes"].append(raw_label["sha256"])
                label_info = parse_temperature_label(label_text)
                payload_text, raw_points = await self._fetch(
                    run_id,
                    "temperatura_puntos",
                    "POST",
                    TEMP_POINTS_URL,
                    data={"dpto": ""},
                )
                sources["temperatura_actual"]["requests"] += 1
                sources["temperatura_actual"]["ok_requests"] += 1
                sources["temperatura_actual"]["bytes"] += raw_points["bytes"]
                sources["temperatura_actual"]["retries"] += raw_points["retries"]
                sources["temperatura_actual"]["raw_hashes"].append(raw_points["sha256"])
                try:
                    payload = json.loads(payload_text)
                except ValueError as exc:
                    raise SenamhiParseError(
                        "El endpoint de temperatura no devolvió JSON válido."
                    ) from exc
                parsed = parse_temperature_points(
                    payload,
                    label_info=label_info,
                    raw_hash=raw_points["sha256"],
                    source_url=TEMP_POINTS_URL,
                )
                sources["temperatura_actual"]["label_time"] = label_info
                sources["temperatura_actual"]["stations_detected"] = parsed["stations_detected"]
                sources["temperatura_actual"]["missing_values"] = parsed["missing"]
                count_variables(parsed["observations"])
                applied = self._persist(parsed["stations"], parsed["observations"])
                register_source("temperatura_actual", ok=True, parsed=parsed, applied=applied)
                non_null_rain = int(parsed.get("precipitation_found") or 0)
                if non_null_rain > 0:
                    sources["precipitacion_actual"] = {
                        "label": "Precipitación actual (red nacional)",
                        "status": "ok",
                        "note": (
                            f"lluv_esta con {non_null_rain} valor(es) no nulo(s) en el "
                            "endpoint oficial de temperatura actual."
                        ),
                        "non_null_rows": non_null_rain,
                        "found": non_null_rain,
                    }
                else:
                    sources["precipitacion_actual"] = {
                        "label": "Precipitación actual (red nacional)",
                        "status": "unavailable",
                        "note": (
                            "El endpoint oficial de temperatura actual devolvió "
                            f"lluv_esta=null en las {parsed['stations_detected']} filas "
                            "consultadas; no hay iframe público de precipitación actual "
                            "en las páginas inspeccionadas. La precipitación horaria "
                            "disponible se toma de la red SEA Lima (dato_hora_met)."
                        ),
                        "non_null_rows": 0,
                        "found": 0,
                    }
            except (SenamhiSourceError, SenamhiParseError) as exc:
                record_error("temperatura_actual", str(exc))
                register_source("temperatura_actual", ok=False)
            except Exception as exc:  # noqa: BLE001
                log.exception("Fallo inesperado en temperatura SENAMHI")
                record_error("temperatura_actual", f"Error inesperado: {type(exc).__name__}")
                register_source("temperatura_actual", ok=False)

            # 2) Calidad del aire: mapa con tablas horarias embebidas.
            try:
                map_text, raw_map = await self._fetch(
                    run_id,
                    "calidad_aire_mapa",
                    "GET",
                    AIR_MAP_URL,
                )
                sources["calidad_aire_mapa"]["requests"] += 1
                sources["calidad_aire_mapa"]["ok_requests"] += 1
                sources["calidad_aire_mapa"]["bytes"] += raw_map["bytes"]
                sources["calidad_aire_mapa"]["retries"] += raw_map["retries"]
                sources["calidad_aire_mapa"]["raw_hashes"].append(raw_map["sha256"])
                parsed = parse_air_map(
                    map_text, raw_hash=raw_map["sha256"], source_url=AIR_MAP_URL
                )
                sources["calidad_aire_mapa"]["quality"] = parsed["quality"]
                if parsed.get("errors"):
                    sources["calidad_aire_mapa"]["warnings"] = parsed["errors"][:20]
                air_station_payloads = list(parsed["stations"])
                count_variables(parsed["observations"])
                applied = self._persist(parsed["stations"], parsed["observations"])
                register_source("calidad_aire_mapa", ok=True, parsed=parsed, applied=applied)
            except (SenamhiSourceError, SenamhiParseError) as exc:
                record_error("calidad_aire_mapa", str(exc))
                register_source("calidad_aire_mapa", ok=False)
            except Exception as exc:  # noqa: BLE001
                log.exception("Fallo inesperado en mapa de calidad del aire SENAMHI")
                record_error("calidad_aire_mapa", f"Error inesperado: {type(exc).__name__}")
                register_source("calidad_aire_mapa", ok=False)

            if not air_station_payloads:
                # Respaldo: estaciones de calidad del aire ya conocidas en DB.
                with db(self.settings) as conn:
                    cached = conn.execute(
                        """SELECT * FROM senamhi_stations
                           WHERE network = 'calidad_aire_lima' AND station_code != ''
                           ORDER BY station_code"""
                    ).fetchall()
                for row in cached:
                    data = dict(row)
                    air_station_payloads.append(
                        _station_base(
                            station_id=data["id"],
                            name=data["name"],
                            department=data["department"],
                            department_code=data["department_code"],
                            province=data["province"],
                            district=data["district"],
                            latitude=data["latitude"],
                            longitude=data["longitude"],
                            altitude_m=data["altitude_m"],
                            station_code=data["station_code"],
                            network=data["network"],
                            department_source=data["department_source"],
                        )
                    )

            # 3) Medias diarias públicas de PM2.5, PM10 y SO2 (mes en curso).
            if not self.settings.senamhi_history_enabled:
                sources["calidad_aire_diario"]["status"] = "disabled"
                sources["calidad_aire_diario"]["note"] = "Desactivado por OBS_SENAMHI_HISTORY_ENABLED=0."
            elif not air_station_payloads:
                sources["calidad_aire_diario"]["status"] = "error"
                sources["calidad_aire_diario"]["errors"].append(
                    "Sin estaciones de calidad del aire disponibles para consultar la serie diaria."
                )
                record_error(
                    "calidad_aire_diario",
                    "Sin estaciones de calidad del aire disponibles.",
                )
                source_failures += 1
            else:
                today = self.today_func()
                start = today.replace(day=1)
                f1 = start.strftime("%d/%m/%Y")
                f2 = today.strftime("%d/%m/%Y")
                daily_stations: list[dict[str, Any]] = []
                daily_obs: list[dict[str, Any]] = []
                daily_invalid = 0
                station_codes = sorted(
                    {str(s.get("station_code")) for s in air_station_payloads if s.get("station_code")}
                )
                for code in station_codes:
                    for cont, variable in AIR_HISTORY_CONTS.items():
                        station = next(
                            s for s in air_station_payloads if str(s.get("station_code")) == code
                        )
                        sources["calidad_aire_diario"]["requests"] += 1
                        try:
                            text_chart, raw_daily = await self._fetch(
                                run_id,
                                f"aire_diario_{code}_{variable}",
                                "GET",
                                AIR_DAILY_URL,
                                params={
                                    "estacion": code,
                                    "cont": cont,
                                    "f1": f1,
                                    "f2": f2,
                                },
                            )
                            sources["calidad_aire_diario"]["ok_requests"] += 1
                            sources["calidad_aire_diario"]["bytes"] += raw_daily["bytes"]
                            sources["calidad_aire_diario"]["retries"] += raw_daily["retries"]
                            sources["calidad_aire_diario"]["raw_hashes"].append(raw_daily["sha256"])
                            parsed = parse_air_daily_chart(
                                text_chart,
                                station=station,
                                variable=variable,
                                raw_hash=raw_daily["sha256"],
                                source_url=AIR_DAILY_URL,
                            )
                            if not parsed["observations"]:
                                sources["calidad_aire_diario"]["empty_responses"] += 1
                            daily_obs.extend(parsed["observations"])
                            daily_invalid += int(parsed["invalid"])
                            daily_stations.append(station)
                        except (SenamhiSourceError, SenamhiParseError) as exc:
                            record_error(
                                "calidad_aire_diario",
                                f"estacion={code} variable={variable}: {exc}",
                            )
                        except Exception as exc:  # noqa: BLE001
                            log.exception("Fallo inesperado en serie diaria SENAMHI")
                            record_error(
                                "calidad_aire_diario",
                                f"estacion={code} variable={variable}: inesperado {type(exc).__name__}",
                            )
                unique_stations = {s["id"]: s for s in daily_stations}
                sources["calidad_aire_diario"]["stations"] = len(unique_stations)
                parsed_daily = {
                    "stations": list(unique_stations.values()),
                    "observations": daily_obs,
                    "invalid": daily_invalid,
                }
                count_variables(daily_obs)
                applied = self._persist(list(unique_stations.values()), daily_obs)
                daily_ok = bool(daily_obs) and sources["calidad_aire_diario"]["errors"] == []
                if sources["calidad_aire_diario"]["errors"] and not daily_obs:
                    daily_ok = False
                elif sources["calidad_aire_diario"]["errors"] and daily_obs:
                    sources["calidad_aire_diario"]["note"] = (
                        "Serie diaria parcial: algunas consultas fallaron; se conserva lo obtenido."
                    )
                register_source("calidad_aire_diario", ok=daily_ok, parsed=parsed_daily, applied=applied)
                if not daily_ok and daily_obs:
                    # Hay datos parciales; ya se contó como fallo de fuente.
                    sources["calidad_aire_diario"]["status"] = "partial"

            # 4) Red meteorológica SEA Lima: temperatura y precipitación horaria.
            if not self.settings.senamhi_met_history_enabled:
                sources["met_historico"]["status"] = "disabled"
                sources["met_historico"]["note"] = "Desactivado por OBS_SENAMHI_MET_HISTORY_ENABLED=0."
            else:
                today = self.today_func()
                start = today - timedelta(days=9)
                f1 = start.strftime("%d/%m/%Y")
                f2 = today.strftime("%d/%m/%Y")
                met_obs: list[dict[str, Any]] = []
                met_invalid = 0
                any_ok = 0
                for code in MET_STATION_CODES:
                    for variable, cont in (("temperature", "TEMP"), ("precipitation", "PREC")):
                        sources["met_historico"]["requests"] += 1
                        try:
                            text_chart, raw_met = await self._fetch(
                                run_id,
                                f"met_{code}_{variable}",
                                "GET",
                                MET_HOURLY_URL,
                                params={"estacion": code, "cont": cont, "f1": f1, "f2": f2},
                            )
                            sources["met_historico"]["ok_requests"] += 1
                            any_ok += 1
                            sources["met_historico"]["bytes"] += raw_met["bytes"]
                            sources["met_historico"]["retries"] += raw_met["retries"]
                            sources["met_historico"]["raw_hashes"].append(raw_met["sha256"])
                            parsed = parse_met_hourly_chart(
                                text_chart,
                                station_code=code,
                                variable=variable,
                                raw_hash=raw_met["sha256"],
                                source_url=MET_HOURLY_URL,
                            )
                            if not parsed["observations"]:
                                sources["met_historico"]["empty_responses"] += 1
                                continue
                            met_station_payloads[code] = parsed["station"]
                            met_obs.extend(parsed["observations"])
                            met_invalid += int(parsed["invalid"])
                        except (SenamhiSourceError, SenamhiParseError) as exc:
                            record_error(
                                "met_historico",
                                f"estacion={code} variable={variable}: {exc}",
                            )
                        except Exception as exc:  # noqa: BLE001
                            log.exception("Fallo inesperado en serie meteorológica SENAMHI")
                            record_error(
                                "met_historico",
                                f"estacion={code} variable={variable}: inesperado {type(exc).__name__}",
                            )
                met_stations = list(met_station_payloads.values())
                sources["met_historico"]["stations"] = len(met_stations)
                if any_ok == 0:
                    met_ok = False
                else:
                    met_ok = True
                    if not met_obs:
                        sources["met_historico"]["note"] = (
                            "Los endpoints oficiales respondieron sin series con datos en la ventana consultada."
                        )
                    elif sources["met_historico"]["errors"]:
                        sources["met_historico"]["note"] = (
                            "Serie meteorológica parcial: algunas consultas fallaron; se conserva lo obtenido."
                        )
                parsed_met = {
                    "stations": met_stations,
                    "observations": met_obs,
                    "invalid": met_invalid,
                }
                count_variables(met_obs)
                applied = self._persist(met_stations, met_obs)
                register_source("met_historico", ok=met_ok, parsed=parsed_met, applied=applied)
                if not met_ok and met_obs:
                    sources["met_historico"]["status"] = "partial"
                if met_obs:
                    # La precipitación histórica de Lima está disponible; se
                    # refleja explícitamente si no hubo lluvia actual nacional.
                    if any(obs["variable"] == "precipitation" for obs in met_obs):
                        sources["precipitacion_actual"]["fallback"] = (
                            "Precipitación horaria disponible en la red SEA Lima "
                            "(dato_hora_met.php, normalizada de mm/min a mm/h)."
                        )

            counts["retries"] = int(self.retries)
            for name in ("temperatura_actual", "calidad_aire_mapa", "calidad_aire_diario", "met_historico"):
                sources[name]["retries"] = max(
                    int(sources[name].get("retries") or 0), 0
                )
            # Recalcular agregados mensuales de los meses tocados por la corrida.
            monthly_stats = {"station_rows": 0, "department_rows": 0}
            if affected_months:
                stamp = now_iso()
                with db(self.settings) as conn:
                    monthly_stats = recompute_monthly_conn(
                        conn, affected_months, stamp=stamp
                    )
            # Estado final de la corrida.
            if all_sources_ok == 0:
                status_value = "error"
            elif source_failures == 0 and counts["errors_count"] == 0:
                status_value = "ok"
            else:
                status_value = "partial"
            duration_ms = int((time.monotonic() - started_monotonic) * 1000)
            message = (
                f"{counts['found']} observación(es) encontrada(s), "
                f"{counts['new']} nueva(s), {counts['updated']} actualizada(s), "
                f"{counts['duplicates']} duplicada(s), {counts['invalid']} inválida(s), "
                f"{counts['errors_count']} error(es), {counts['retries']} reintento(s); "
                f"{len(stations_touched)} estación(es) tocada(s); "
                f"{monthly_stats['station_rows']} agregado(s) por estación y "
                f"{monthly_stats['department_rows']} por departamento."
            )
            finish_senamhi_run(
                self.settings,
                run_id,
                status_value,
                counts=counts,
                variables=variables_found,
                sources=sources,
                errors=errors,
                stations_count=len(stations_touched),
                message=message,
                duration_ms=duration_ms,
            )
            _audit_sync(
                self.settings,
                user_id,
                run_id,
                f"finalizada trigger={trigger} status={status_value} · {message}",
            )
            return {
                "run_id": run_id,
                "status": status_value,
                "counts": counts,
                "variables": variables_found,
                "sources": sources,
                "errors": errors,
                "monthly": monthly_stats,
                "message": message,
            }
        except asyncio.CancelledError:
            finish_senamhi_run(
                self.settings,
                run_id,
                "error",
                counts=counts,
                variables=variables_found,
                sources=sources,
                errors=errors,
                stations_count=len(stations_touched),
                message="Sincronización cancelada por apagado del servicio.",
                duration_ms=int((time.monotonic() - started_monotonic) * 1000),
            )
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("Fallo inesperado en la sincronización SENAMHI")
            record_error("conector", f"Error inesperado: {type(exc).__name__}: {exc}")
            message = f"Error inesperado en la sincronización SENAMHI: {type(exc).__name__}."
            finish_senamhi_run(
                self.settings,
                run_id,
                "error",
                counts=counts,
                variables=variables_found,
                sources=sources,
                errors=errors,
                stations_count=len(stations_touched),
                message=message,
                duration_ms=int((time.monotonic() - started_monotonic) * 1000),
            )
            return {
                "run_id": run_id,
                "status": "error",
                "counts": counts,
                "variables": variables_found,
                "sources": sources,
                "errors": errors,
                "message": message,
            }


def _audit_sync(
    settings: Settings,
    user_id: int | None,
    run_id: str,
    detail: str,
    *,
    ip: str = "",
) -> None:
    with db(settings) as conn:
        conn.execute(
            """INSERT INTO audit_log
               (user_id, action, entity, entity_id, detail, ip, created_at)
               VALUES (?, 'senamhi.sync', 'senamhi', ?, ?, ?, ?)""",
            (user_id, run_id, detail[:1000], ip[:80], now_iso()),
        )


# ------------------------------------------------------------------ consultas
def _department_filter(value: str) -> tuple[str, list[Any]]:
    raw = (value or "").strip()
    if not raw:
        return "", []
    code = resolve_department(raw)
    if code:
        return " AND m.department_code = ?", [code]
    if normalize(_strip_accents(raw)) in {"desconocido", "unknown", "sin_departamento"}:
        return " AND (m.department = 'DESCONOCIDO' OR m.department = '')", []
    return " AND 0", []


def _validate_iso_date(value: str, field_name: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        raise ValueError(f"{field_name} debe tener formato YYYY-MM-DD.")
    try:
        date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"{field_name} no es una fecha válida.") from exc
    return raw


def list_observations(
    settings: Settings,
    *,
    date_from: str = "",
    date_to: str = "",
    station_id: str = "",
    department: str = "",
    variable: str = "",
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    start = _validate_iso_date(date_from, "date_from")
    end = _validate_iso_date(date_to, "date_to")
    if start and end and start > end:
        raise ValueError("date_from no puede ser posterior a date_to.")
    variable_value = (variable or "").strip()
    if variable_value and variable_value not in VARIABLES:
        raise ValueError("Variable no válida.")
    where: list[str] = []
    params: list[Any] = []
    if start:
        where.append("o.observed_date >= ?")
        params.append(start)
    if end:
        where.append("o.observed_date <= ?")
        params.append(end)
    if station_id.strip():
        where.append("o.station_id = ?")
        params.append(station_id.strip())
    if variable_value:
        where.append("o.variable = ?")
        params.append(variable_value)
    if department.strip():
        raw = department.strip()
        code = resolve_department(raw)
        if code:
            where.append("s.department_code = ?")
            params.append(code)
        elif normalize(_strip_accents(raw)) in {"desconocido", "unknown", "sin_departamento"}:
            where.append("(s.department = 'DESCONOCIDO' OR s.department = '')")
        else:
            where.append("0")
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    limit = max(1, min(500, int(limit)))
    offset = max(0, int(offset))
    with db(settings) as conn:
        total = int(
            conn.execute(
                f"""SELECT COUNT(*) AS n FROM senamhi_observations o
                    JOIN senamhi_stations s ON s.id = o.station_id{where_sql}""",
                params,
            ).fetchone()["n"]
        )
        rows = conn.execute(
            f"""SELECT o.*, s.name AS station_name, s.station_code,
                       s.department, s.department_code, s.province, s.district,
                       s.latitude, s.longitude, s.department_source, s.network
                FROM senamhi_observations o
                JOIN senamhi_stations s ON s.id = o.station_id{where_sql}
                ORDER BY o.observed_at DESC, o.id DESC
                LIMIT ? OFFSET ?""",
            [*params, limit, offset],
        ).fetchall()
    items = []
    for row in rows:
        data = dict(row)
        items.append(
            {
                "id": data["id"],
                "station_id": data["station_id"],
                "station_name": data["station_name"],
                "station_code": data["station_code"],
                "department": data["department"],
                "department_code": data.get("department_code") or "",
                "province": data["province"],
                "district": data["district"],
                "latitude": data["latitude"],
                "longitude": data["longitude"],
                "network": data["network"],
                "department_source": data["department_source"],
                "variable": data["variable"],
                "variable_label": VARIABLES.get(data["variable"], {}).get("label", data["variable"]),
                "unit": data["unit"],
                "value": data["value"],
                "observed_at": data["observed_at"],
                "observed_date": data["observed_date"],
                "observed_hour": data["observed_hour"],
                "period_type": data["period_type"],
                "quality": data["quality"],
                "source_url": data["source_url"],
                "raw_hash": data["raw_hash"],
                "raw_excerpt": data["raw_excerpt"],
                "ingested_at": data["ingested_at"],
                "updated_at": data["updated_at"],
            }
        )
    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": offset,
        "filters": {
            "date_from": start,
            "date_to": end,
            "station_id": station_id.strip(),
            "department": department.strip(),
            "variable": variable_value,
        },
    }


def list_monthly(
    settings: Settings,
    *,
    department: str = "",
    year: int | None = None,
    month: int | None = None,
    variable: str = "",
    station_id: str = "",
    level: str = "",
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    if year is not None and not 2000 <= int(year) <= 2100:
        raise ValueError("El año debe estar entre 2000 y 2100.")
    if month is not None and not 1 <= int(month) <= 12:
        raise ValueError("El mes debe estar entre 1 y 12.")
    variable_value = (variable or "").strip()
    if variable_value and variable_value not in VARIABLES:
        raise ValueError("Variable no válida.")
    level_value = (level or "").strip()
    if level_value and level_value not in {"station", "department"}:
        raise ValueError("level debe ser 'station' o 'department'.")
    where: list[str] = []
    params: list[Any] = []
    if department.strip():
        raw = department.strip()
        code = resolve_department(raw)
        if code:
            where.append("m.department_code = ?")
            params.append(code)
        elif normalize(_strip_accents(raw)) in {"desconocido", "unknown", "sin_departamento"}:
            where.append("(m.department = 'DESCONOCIDO' OR m.department = '')")
        else:
            where.append("0")
    if year is not None:
        where.append("m.year = ?")
        params.append(int(year))
    if month is not None:
        where.append("m.month = ?")
        params.append(int(month))
    if variable_value:
        where.append("m.variable = ?")
        params.append(variable_value)
    if station_id.strip():
        where.append("m.station_id = ?")
        params.append(station_id.strip())
    if level_value:
        where.append("m.level = ?")
        params.append(level_value)
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    limit = max(1, min(500, int(limit)))
    offset = max(0, int(offset))
    with db(settings) as conn:
        total = int(
            conn.execute(
                f"SELECT COUNT(*) AS n FROM senamhi_monthly m{where_sql}", params
            ).fetchone()["n"]
        )
        rows = conn.execute(
            f"""SELECT m.*, s.name AS station_name, s.station_code,
                       s.latitude, s.longitude, s.network, s.department_source
                FROM senamhi_monthly m
                LEFT JOIN senamhi_stations s
                  ON s.id = m.station_id AND m.level = 'station'
                {where_sql}
                ORDER BY m.year DESC, m.month DESC, m.level ASC,
                         m.department ASC, COALESCE(s.name, '') ASC, m.variable ASC
                LIMIT ? OFFSET ?""",
            [*params, limit, offset],
        ).fetchall()
    items = []
    for row in rows:
        data = dict(row)
        items.append(
            {
                "id": data["id"],
                "level": data["level"],
                "station_id": data["station_id"],
                "station_name": data.get("station_name") or "",
                "station_code": data.get("station_code") or "",
                "department": data["department"],
                "department_code": data["department_code"],
                "variable": data["variable"],
                "variable_label": VARIABLES.get(data["variable"], {}).get("label", data["variable"]),
                "year": data["year"],
                "month": data["month"],
                "aggregation": data["aggregation"],
                "unit": data["unit"],
                "value": data["value"],
                "observations_count": data["observations_count"],
                "days_covered": data["days_covered"],
                "days_in_month": data["days_in_month"],
                "missing_days": data["missing_days"],
                "coverage_pct": data["coverage_pct"],
                "stations_observed": data["stations_observed"],
                "is_complete": bool(data["is_complete"]),
                "computed_at": data["computed_at"],
            }
        )
    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": offset,
        "filters": {
            "department": department.strip(),
            "year": year,
            "month": month,
            "variable": variable_value,
            "station_id": station_id.strip(),
            "level": level_value,
        },
    }


def senamhi_counts(settings: Settings) -> dict[str, Any]:
    with db(settings) as conn:
        stations_total = int(
            conn.execute("SELECT COUNT(*) AS n FROM senamhi_stations").fetchone()["n"]
        )
        stations_known = int(
            conn.execute(
                """SELECT COUNT(*) AS n FROM senamhi_stations
                   WHERE department_code != '' AND department NOT IN ('', 'DESCONOCIDO')"""
            ).fetchone()["n"]
        )
        observations = int(
            conn.execute("SELECT COUNT(*) AS n FROM senamhi_observations").fetchone()["n"]
        )
        variable_rows = conn.execute(
            """SELECT variable, COUNT(*) AS n FROM senamhi_observations
               GROUP BY variable"""
        ).fetchall()
        monthly_station = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM senamhi_monthly WHERE level = 'station'"
            ).fetchone()["n"]
        )
        monthly_department = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM senamhi_monthly WHERE level = 'department'"
            ).fetchone()["n"]
        )
        monthly_rows = conn.execute(
            """SELECT variable, COUNT(*) AS n FROM senamhi_monthly
               WHERE level = 'station' GROUP BY variable"""
        ).fetchall()
        date_row = conn.execute(
            "SELECT MIN(observed_date) AS min_date, MAX(observed_date) AS max_date FROM senamhi_observations"
        ).fetchone()
        latest_row = conn.execute(
            "SELECT observed_at FROM senamhi_observations ORDER BY observed_at DESC LIMIT 1"
        ).fetchone()
        dept_rows = conn.execute(
            """SELECT DISTINCT s.department_code, s.department
               FROM senamhi_observations o
               JOIN senamhi_stations s ON s.id = o.station_id
               WHERE s.department_code != '' AND s.department NOT IN ('', 'DESCONOCIDO')
               ORDER BY s.department_code"""
        ).fetchall()
    variable_counts = {key: 0 for key in VARIABLES}
    for row in variable_rows:
        variable_counts[row["variable"]] = int(row["n"])
    monthly_counts = {key: 0 for key in VARIABLES}
    for row in monthly_rows:
        monthly_counts[row["variable"]] = int(row["n"])
    detected = [
        {"code": row["department_code"], "name": row["department"]} for row in dept_rows
    ]
    detected_codes = {item["code"] for item in detected}
    missing_departments = [
        {"code": code, "name": name}
        for code, name in DEPARTMENTS
        if code not in detected_codes
    ]
    return {
        "stations": stations_total,
        "stations_known_department": stations_known,
        "stations_unknown_department": max(0, stations_total - stations_known),
        "observations": observations,
        "monthly_station_rows": monthly_station,
        "monthly_department_rows": monthly_department,
        "departments_covered": len(detected),
        "departments_expected": len(DEPARTMENTS),
        "variables": variable_counts,
        "monthly_by_variable": monthly_counts,
        "date_min": date_row["min_date"] if date_row else None,
        "date_max": date_row["max_date"] if date_row else None,
        "latest_observed_at": latest_row["observed_at"] if latest_row else None,
        "departments_detected": detected,
        "departments_missing": missing_departments,
    }


def compute_next_run(settings: Settings, latest: dict[str, Any] | None) -> str | None:
    if not settings.senamhi_enabled or not settings.senamhi_autorun:
        return None
    now = datetime.now(timezone.utc)
    if latest and latest.get("started_at"):
        try:
            started = datetime.fromisoformat(
                str(latest["started_at"]).replace("Z", "+00:00")
            )
            candidate = started + timedelta(minutes=settings.senamhi_interval_minutes)
        except ValueError:
            candidate = now + timedelta(seconds=settings.senamhi_initial_delay_seconds)
    else:
        candidate = now + timedelta(seconds=settings.senamhi_initial_delay_seconds)
    if candidate <= now:
        candidate = now + timedelta(seconds=min(AUTORUN_CHECK_SECONDS, max(1.0, settings.senamhi_initial_delay_seconds)))
    return candidate.replace(microsecond=0).isoformat()


def senamhi_status_payload(settings: Settings, manager: "SenamhiManager | None" = None) -> dict[str, Any]:
    latest = latest_senamhi_run(settings)
    counts = senamhi_counts(settings)
    running = bool(manager.running if manager is not None else (latest and latest.get("status") == "running"))
    run_id = (
        manager.run_id
        if manager is not None and manager.running
        else (latest["id"] if latest and latest.get("status") == "running" else None)
    )
    sources = latest.get("sources", {}) if latest else {}
    errors = latest.get("errors", []) if latest else []
    variables = []
    for key, meta in VARIABLES.items():
        records = int(counts["variables"].get(key, 0))
        note = ""
        if key == "precipitation":
            precip_state = sources.get("precipitacion_actual") if isinstance(sources, dict) else None
            if precip_state and precip_state.get("note"):
                note = str(precip_state.get("note"))
            elif records == 0:
                note = (
                    "Sin registros de precipitación disponibles en los endpoints públicos consultados."
                )
        variables.append(
            {
                "key": key,
                "label": meta["label"],
                "unit": meta["unit"],
                "aggregation": meta["aggregation"],
                "records": records,
                "monthly_records": int(counts["monthly_by_variable"].get(key, 0)),
                "available": records > 0,
                "note": note,
            }
        )
    payload = {
        "enabled": bool(settings.senamhi_enabled),
        "available": bool(senamhi_available()),
        "running": running,
        "run_id": run_id,
        "autorun": bool(settings.senamhi_autorun),
        "interval_minutes": int(settings.senamhi_interval_minutes),
        "initial_delay_seconds": float(settings.senamhi_initial_delay_seconds),
        "timeout_seconds": int(settings.senamhi_timeout_seconds),
        "request_interval_ms": int(settings.senamhi_request_interval_ms),
        "history_enabled": bool(settings.senamhi_history_enabled),
        "met_history_enabled": bool(settings.senamhi_met_history_enabled),
        "next_run": compute_next_run(settings, latest),
        "latest": latest,
        "job": latest,
        "run": latest,
        "counts": counts,
        "variables": variables,
        "precipitation_status": sources.get("precipitacion_actual")
        if isinstance(sources, dict)
        else None,
        "sources": sources,
        "errors": errors,
        "coverage": {
            "departments_detected": counts["departments_detected"],
            "departments_missing": counts["departments_missing"],
            "departments_covered": counts["departments_covered"],
            "departments_expected": counts["departments_expected"],
            "stations_known_department": counts["stations_known_department"],
            "stations_unknown_department": counts["stations_unknown_department"],
            "date_min": counts["date_min"],
            "date_max": counts["date_max"],
            "latest_observed_at": counts["latest_observed_at"],
        },
        "source_pages": SOURCE_PAGES,
        "methodology": METHODOLOGY,
        "history": list_senamhi_runs(settings, limit=10, offset=0)["items"],
    }
    return payload


# ------------------------------------------------------------------ manager
class SenamhiManager:
    """Ejecuta el conector en segundo plano, con auto-run y sin solaparse."""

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

    def start(
        self,
        *,
        trigger: str = "manual",
        user_id: int | None = None,
        ip: str = "",
    ) -> str:
        if not self.settings.senamhi_enabled or not senamhi_available():
            raise SenamhiUnavailableError(
                "El conector SENAMHI está desactivado o falta la dependencia httpx."
            )
        if self._running:
            raise SenamhiBusyError("Ya hay una sincronización SENAMHI en curso.")
        with db(self.settings) as conn:
            stale = conn.execute(
                "SELECT id FROM senamhi_runs WHERE status = 'running' LIMIT 1"
            ).fetchone()
            if stale is not None:
                raise SenamhiBusyError("Ya hay una sincronización SENAMHI en curso.")
        run_id = create_senamhi_run(
            self.settings, trigger=trigger, created_by=user_id, ip=ip
        )
        self._running = True
        self._run_id = run_id
        self._task = asyncio.create_task(
            self._execute(run_id, trigger=trigger, user_id=user_id, ip=ip)
        )
        return run_id

    async def _execute(
        self,
        run_id: str,
        *,
        trigger: str,
        user_id: int | None,
        ip: str,
    ) -> None:
        client = None
        try:
            client = _make_client(self.settings)
            sync = SenamhiSync(self.settings, client)
            await sync.run(run_id, trigger=trigger, user_id=user_id, ip=ip)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("Error inesperado en el manager SENAMHI")
            current = get_senamhi_run(self.settings, run_id)
            if current and current.get("status") == "running":
                try:
                    finish_senamhi_run(
                        self.settings,
                        run_id,
                        "error",
                        counts={"errors_count": 1},
                        variables={},
                        sources={},
                        errors=[{"source": "manager", "error": "Error inesperado del manager"}],
                        stations_count=0,
                        message="Error inesperado del manager SENAMHI.",
                        duration_ms=0,
                    )
                except Exception:  # noqa: BLE001
                    log.exception("No se pudo cerrar la corrida SENAMHI %s", run_id)
        finally:
            if client is not None:
                with suppress(Exception):
                    await client.aclose()
            self._running = False
            self._run_id = None

    def next_run_at(self) -> str | None:
        return compute_next_run(self.settings, latest_senamhi_run(self.settings))

    def _due(self) -> bool:
        latest = latest_senamhi_run(self.settings)
        if not latest or not latest.get("started_at"):
            return True
        try:
            started = datetime.fromisoformat(
                str(latest["started_at"]).replace("Z", "+00:00")
            )
        except ValueError:
            return True
        return datetime.now(timezone.utc) - started >= timedelta(
            minutes=self.settings.senamhi_interval_minutes
        )

    def start_autorun(self) -> None:
        if not self.settings.senamhi_enabled or not self.settings.senamhi_autorun:
            return
        if not senamhi_available():
            return
        if self._auto_task is not None and not self._auto_task.done():
            return
        self._auto_task = asyncio.create_task(self._autorun_loop())

    async def _autorun_loop(self) -> None:
        try:
            await asyncio.sleep(self.settings.senamhi_initial_delay_seconds)
            while True:
                if not self._running and self._due():
                    try:
                        self.start(trigger="auto")
                    except (SenamhiBusyError, SenamhiUnavailableError):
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
