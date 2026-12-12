"""Lectura y validación de archivos CSV/XLSX para el backend."""

from __future__ import annotations

import csv
import io
import math
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

try:  # openpyxl es opcional para quienes solo usan CSV.
    from openpyxl import load_workbook
except ImportError:  # pragma: no cover - depende del entorno
    load_workbook = None

DEPARTMENTS: tuple[tuple[str, str], ...] = (
    ("01", "Amazonas"),
    ("02", "Áncash"),
    ("03", "Apurímac"),
    ("04", "Arequipa"),
    ("05", "Ayacucho"),
    ("06", "Cajamarca"),
    ("07", "Callao"),
    ("08", "Cusco"),
    ("09", "Huancavelica"),
    ("10", "Huánuco"),
    ("11", "Ica"),
    ("12", "Junín"),
    ("13", "La Libertad"),
    ("14", "Lambayeque"),
    ("15", "Lima"),
    ("16", "Loreto"),
    ("17", "Madre de Dios"),
    ("18", "Moquegua"),
    ("19", "Pasco"),
    ("20", "Piura"),
    ("21", "Puno"),
    ("22", "San Martín"),
    ("23", "Tacna"),
    ("24", "Tumbes"),
    ("25", "Ucayali"),
)

INDICATORS: dict[str, dict[str, Any]] = {
    "mort": {
        "label": "Mortalidad",
        "short": "Mortalidad",
        "unit": "por 10 000 hab.",
        "decimals": 1,
        "annual": False,
        "min": 0,
        "max": 5000,
        "aliases": [
            "mort", "mortalidad", "mortalidad_tasa_10000", "tasa_mortalidad",
            "tasa_de_mortalidad", "mortalidad_general", "mortalidad_por_10000",
        ],
    },
    "morb": {
        "label": "Morbilidad IRA",
        "short": "Morbilidad",
        "unit": "por 10 000 hab.",
        "decimals": 1,
        "annual": False,
        "min": 0,
        "max": 5000,
        "aliases": [
            "morb", "morbilidad", "morbilidad_ira", "morbilidad_tasa_10000",
            "tasa_morbilidad", "ira", "casos_ira",
        ],
    },
    "pm25": {
        "label": "PM2.5",
        "short": "PM2.5",
        "unit": "µg/m³",
        "decimals": 1,
        "annual": False,
        "min": 0,
        "max": 1000,
        "aliases": [
            "pm25", "pm2_5", "pm2_5_ug_m3", "pm25_ug_m3", "material_particulado",
            "material_particulado_fino", "pm_2_5",
        ],
    },
    "temp": {
        "label": "Temperatura",
        "short": "Temperatura",
        "unit": "°C",
        "decimals": 1,
        "annual": False,
        "min": -30,
        "max": 60,
        "aliases": [
            "temp", "temperatura", "temperatura_c", "temperatura_media",
            "temperatura_promedio",
        ],
    },
    "prec": {
        "label": "Precipitación",
        "short": "Precipitación",
        "unit": "mm",
        "decimals": 1,
        "annual": False,
        "min": 0,
        "max": 10000,
        "aliases": [
            "prec", "precipitacion", "precipitacion_mm", "lluvia",
            "precipitacion_total",
        ],
    },
    "pov": {
        "label": "Pobreza monetaria",
        "short": "Pobreza",
        "unit": "%",
        "decimals": 1,
        "annual": True,
        "min": 0,
        "max": 100,
        "aliases": [
            "pov", "pobreza", "pobreza_monetaria", "pobreza_pct",
            "tasa_pobreza", "pobreza_total",
        ],
    },
    "water": {
        "label": "Agua por red pública",
        "short": "Agua",
        "unit": "%",
        "decimals": 1,
        "annual": True,
        "min": 0,
        "max": 100,
        "aliases": [
            "water", "agua", "agua_red_publica", "agua_por_red_publica",
            "agua_red_publica_pct", "acceso_agua", "agua_potable",
        ],
    },
}

INDICATOR_ORDER = ("mort", "morb", "pm25", "temp", "prec", "pov", "water")
DEPT_BY_CODE = {code: name for code, name in DEPARTMENTS}
DEPT_BY_NAME = {}


def normalize(value: Any) -> str:
    text = "" if value is None else str(value)
    text = unicodedata.normalize("NFD", text)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")
    text = text.lower().replace("µ", "u").replace("μ", "u")
    text = re.sub(r"[^a-z0-9]+", "_", text).strip("_")
    return text


DEPT_BY_NAME = {normalize(name): code for code, name in DEPARTMENTS}
ALIASES: dict[str, str] = {}
for _key, _meta in INDICATORS.items():
    ALIASES[normalize(_meta["label"])] = _key
    ALIASES[normalize(_meta["short"])] = _key
    for _alias in _meta["aliases"]:
        ALIASES[normalize(_alias)] = _key


@dataclass
class IngestResult:
    records: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    ignored: int = 0
    duplicates: int = 0
    rows_read: int = 0


def resolve_indicator(value: Any) -> str | None:
    key = normalize(value)
    if not key:
        return None
    if key in ALIASES:
        return ALIASES[key]
    base = normalize(str(value).split("(")[0])
    if base in ALIASES:
        return ALIASES[base]
    for alias, indicator in ALIASES.items():
        if key.startswith(alias + "_") or alias.startswith(key + "_"):
            return indicator
    return None


def resolve_department(value: Any) -> str | None:
    text = "" if value is None else str(value).strip()
    if not text:
        return None
    code = re.sub(r"\.0$", "", text).strip().zfill(2)
    if code in DEPT_BY_CODE:
        return code
    key = normalize(text)
    if key.startswith("departamento_de_"):
        key = key[len("departamento_de_"):]
    return DEPT_BY_NAME.get(key)


def parse_number(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(float(value)) else None
    text = str(value).strip()
    if not text:
        return None
    text = re.sub(r"\s+", "", text).replace("%", "")
    text = re.sub(r"[^\d,.\-+eE]", "", text)
    if not text:
        return None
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


def parse_period(value: Any) -> tuple[int | None, int | None]:
    if isinstance(value, datetime):
        return value.year, value.month
    if isinstance(value, date):
        return value.year, value.month
    if isinstance(value, (int, float)) and 20000 < float(value) < 80000:
        # Fecha serial de Excel (los valores pequeños suelen ser años).
        base = datetime(1899, 12, 30)
        parsed = base + timedelta(days=float(value))
        return parsed.year, parsed.month
    text = str(value or "").strip()
    match = re.match(r"^(\d{4})[-/](\d{1,2})", text)
    if match:
        return int(match.group(1)), int(match.group(2))
    match = re.match(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{4})", text)
    if match:
        return int(match.group(3)), int(match.group(2))
    match = re.match(r"^(\d{4})$", text)
    if match:
        return int(match.group(1)), 1
    return None, None


def _to_int(value: Any) -> int | None:
    number = parse_number(value)
    if number is None or not number.is_integer():
        return None
    return int(number)


def _read_csv(data: bytes) -> tuple[list[str], list[list[Any]]]:
    text = data.decode("utf-8-sig", errors="replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    first = next((line for line in lines if line.strip()), "")
    counts = {}
    for delimiter in (",", ";", "\t"):
        quote = False
        count = 0
        for char in first:
            if char == '"':
                quote = not quote
            elif char == delimiter and not quote:
                count += 1
        counts[delimiter] = count
    delimiter = max(counts, key=counts.get) if max(counts.values()) else ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = [[cell for cell in row] for row in reader]
    rows = [row for row in rows if any(str(cell).strip() for cell in row)]
    if not rows:
        raise ValueError("El archivo está vacío.")
    return [str(cell or "").strip() for cell in rows[0]], rows[1:]


def _read_xlsx(data: bytes) -> tuple[list[str], list[list[Any]]]:
    if load_workbook is None:
        raise ValueError("Este servidor no tiene openpyxl instalado; sube un CSV.")
    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        sheet = workbook["Base_datos"] if "Base_datos" in workbook.sheetnames else workbook.active
        raw_rows = []
        for row in sheet.iter_rows(values_only=True):
            raw_rows.append(["" if cell is None else cell for cell in row])
    finally:
        workbook.close()
    raw_rows = [row for row in raw_rows if any(str(cell).strip() for cell in row)]
    if not raw_rows:
        raise ValueError("La hoja de cálculo está vacía.")
    headers = [str(cell or "").strip() for cell in raw_rows[0]]
    return headers, raw_rows[1:]


def _find(headers: list[str], names: tuple[str, ...]) -> int:
    for name in names:
        if name in headers:
            return headers.index(name)
    return -1


def _validate(record: dict[str, Any], errors: list[str], row_number: int) -> bool:
    if not record["ubigeo"]:
        errors.append(f"Fila {row_number}: departamento no reconocido.")
        return False
    year = record["year"]
    month = record["month"]
    if not isinstance(year, int) or not 2014 <= year <= 2035:
        errors.append(f"Fila {row_number}: año inválido (2014–2035).")
        return False
    if not isinstance(month, int) or not 1 <= month <= 12:
        errors.append(f"Fila {row_number}: mes inválido (1–12).")
        return False
    indicator = record["indicator"]
    if indicator not in INDICATORS:
        errors.append(f"Fila {row_number}: indicador no reconocido.")
        return False
    value = record["value"]
    meta = INDICATORS[indicator]
    if value is None or not math.isfinite(value):
        errors.append(f"Fila {row_number}: valor no numérico.")
        return False
    if not meta["min"] <= value <= meta["max"]:
        errors.append(
            f"Fila {row_number}: valor fuera del rango plausible "
            f"({meta['min']}–{meta['max']})."
        )
        return False
    return True


def parse_table(
    headers: list[str],
    rows: list[list[Any]],
    default_source: str = "Carga manual",
) -> IngestResult:
    result = IngestResult(rows_read=len(rows))
    if len(rows) > 50_000:
        raise ValueError("El archivo supera 50 000 filas; divídelo por años.")
    normalized_headers = [normalize(header) for header in headers]
    dept_idx = _find(normalized_headers, (
        "departamento", "departamento_nombre", "region", "ubigeo",
        "ubigeo_inei", "codigo_departamento", "depto",
    ))
    year_idx = _find(normalized_headers, ("anio", "year", "ano"))
    month_idx = _find(normalized_headers, ("mes", "month"))
    date_idx = _find(normalized_headers, ("fecha", "periodo", "date"))
    ind_idx = _find(normalized_headers, ("indicador", "variable", "indicator"))
    val_idx = _find(normalized_headers, ("valor", "value", "dato"))
    source_idx = _find(normalized_headers, ("fuente", "source"))
    if dept_idx < 0:
        raise ValueError("Falta la columna de departamento o ubigeo.")
    if year_idx < 0 and date_idx < 0:
        raise ValueError("Falta la columna de año o de fecha.")
    wide_columns = [
        (resolve_indicator(headers[index]), index)
        for index in range(len(headers))
        if resolve_indicator(headers[index])
    ]
    long_format = ind_idx >= 0 and val_idx >= 0
    if not long_format and not wide_columns:
        raise ValueError(
            "No se reconoció ninguna variable. Usa la plantilla o columnas "
            "como Mortalidad, Pobreza, Agua o PM2.5."
        )

    records: dict[str, dict[str, Any]] = {}

    def cell(row: list[Any], index: int) -> Any:
        return row[index] if 0 <= index < len(row) else None

    def add(record: dict[str, Any], row_number: int) -> None:
        if not _validate(record, result.errors, row_number):
            return
        key = (
            f"{record['ubigeo']}|{record['year']}|{record['month']}|"
            f"{record['indicator']}"
        )
        if key in records:
            result.duplicates += 1
        records[key] = record

    if long_format:
        for index, row in enumerate(rows):
            row_number = index + 2
            raw_indicator = cell(row, ind_idx)
            raw_value = cell(row, val_idx)
            if str(raw_indicator or "").strip() == "" and str(raw_value or "").strip() == "":
                result.ignored += 1
                continue
            indicator = resolve_indicator(raw_indicator)
            if not indicator:
                result.errors.append(
                    f'Fila {row_number}: indicador "{raw_indicator}" no reconocido.'
                )
                continue
            year = _to_int(cell(row, year_idx)) if year_idx >= 0 else None
            month = _to_int(cell(row, month_idx)) if month_idx >= 0 else None
            if year is None and date_idx >= 0:
                year, month = parse_period(cell(row, date_idx))
            if INDICATORS[indicator]["annual"]:
                month = 1
            value = parse_number(raw_value)
            if value is None:
                if str(raw_value or "").strip() == "":
                    result.ignored += 1
                else:
                    result.errors.append(f"Fila {row_number}: valor no numérico.")
                continue
            add(
                {
                    "ubigeo": resolve_department(cell(row, dept_idx)),
                    "year": year,
                    "month": month,
                    "indicator": indicator,
                    "value": value,
                    "source": str(cell(row, source_idx) or "").strip() if source_idx >= 0 else "",
                },
                row_number,
            )
    else:
        for index, row in enumerate(rows):
            row_number = index + 2
            ubigeo = resolve_department(cell(row, dept_idx))
            year = _to_int(cell(row, year_idx)) if year_idx >= 0 else None
            month = _to_int(cell(row, month_idx)) if month_idx >= 0 else None
            if year is None and date_idx >= 0:
                year, month = parse_period(cell(row, date_idx))
            raw_values = [(ind, col, cell(row, col)) for ind, col in wide_columns]
            filled = [(ind, value) for ind, _, value in raw_values if str(value or "").strip() != ""]
            if not filled:
                result.ignored += 1
                continue
            monthly = [(ind, value) for ind, value in filled if not INDICATORS[ind]["annual"]]
            if monthly and (not isinstance(month, int) or not 1 <= month <= 12):
                result.errors.append(f"Fila {row_number}: falta el mes para una variable mensual.")
                continue
            for indicator, raw_value in filled:
                value = parse_number(raw_value)
                if value is None:
                    result.errors.append(
                        f"Fila {row_number}: {INDICATORS[indicator]['short']} no es numérico."
                    )
                    continue
                add(
                    {
                        "ubigeo": ubigeo,
                        "year": year,
                        "month": 1 if INDICATORS[indicator]["annual"] else month,
                        "indicator": indicator,
                        "value": value,
                        "source": (
                            str(cell(row, source_idx) or "").strip()
                            if source_idx >= 0
                            else default_source
                        ) or default_source,
                    },
                    row_number,
                )

    result.records = list(records.values())
    return result


def parse_upload(filename: str, data: bytes, default_source: str = "Carga manual") -> IngestResult:
    lower = (filename or "").lower()
    if lower.endswith(".csv"):
        headers, rows = _read_csv(data)
    elif lower.endswith(".xlsx"):
        headers, rows = _read_xlsx(data)
    else:
        raise ValueError("Formato no soportado. Usa CSV o XLSX (Excel 2007+).")
    return parse_table(headers, rows, default_source=default_source)
