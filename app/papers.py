"""Recuperación verificable de papers open access para el Observatorio.

Fuentes oficiales:
  - Europe PMC REST (búsqueda, metadatos y fullTextXML de artículos PMC OA).
  - PDF OA de Europe PMC cuando el XML oficial no esté disponible.
  - Crossref / OpenAlex solo para metadatos/DOI de referencias existentes.

Reglas de honestidad:
  - Solo se descarga texto completo abierto desde endpoints oficiales; nunca
    se intenta saltar paywalls ni se descargan URLs arbitrarias.
  - Un abstract no se marca como documento completo. Solo un full text
    validado (formato, tamaño, título/DOI, integridad y texto legible) se
    guarda en ``documents`` y queda en cola para la extracción de evidencia.
  - Cada archivo guarda SHA-256, procedencia, licencia (si existe) y se
    deduplica por DOI/PMID/PMCID y hash.
  - Los papers crudos no entrenan el modelo; siguen el flujo existente de
    extracción de evidencia con revisión humana.
"""

from __future__ import annotations

import asyncio
import csv
import difflib
import hashlib
import html
import io
import json
import logging
import re
import time
import unicodedata
import uuid
import xml.etree.ElementTree as ET
from contextlib import suppress
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote

try:  # httpx está en requirements; si falta, la API responde 503.
    import httpx
except ImportError:  # pragma: no cover - depende del entorno
    httpx = None  # type: ignore[assignment]

from .config import Settings
from .db import db, now_iso
from .evidence import EvidenceError, queue_document_conn, read_document_text
from .storage import clean_filename, delete_stored, path_for, save_bytes

log = logging.getLogger("observatorio.papers")

EUROPEPMC_SEARCH_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
EUROPEPMC_FULLTEXT_XML_URL = (
    "https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML"
)
EUROPEPMC_ARTICLE_URL = "https://europepmc.org/article/{source}/{external_id}"
CROSSREF_WORK_URL = "https://api.crossref.org/works/{doi}"
OPENALEX_WORK_URL = "https://api.openalex.org/works/https://doi.org/{doi}"
BIOC_XML_URL = "https://www.ncbi.nlm.nih.gov/research/bionlp/RESTful/pmcoa.cgi/BioC_xml/{pmcid}/unicode"

RETRYABLE_STATUSES = {429, 500, 502, 503, 504}
DEFAULT_MAX_ATTEMPTS = 3
PAPER_STATUSES = (
    "discovered",
    "downloading",
    "downloaded",
    "processing",
    "extracted",
    "abstract_only",
    "duplicate",
    "error",
)
COMPLETE_STATUSES = ("downloaded", "processing", "extracted")
MAX_REFERENCE_LOOKUPS = 8
MIN_FULLTEXT_CHARS = 400
MIN_XML_BODY_CHARS = 200

# Consultas reales en español/inglés. Se guardan en paper_runs.queries_json y
# en cada paper (query_name/query_text) para trazabilidad.
DEFAULT_QUERIES: tuple[dict[str, str], ...] = (
    {
        "name": "aire_peru",
        "topic": "Perú · contaminación del aire / PM2.5 · mortalidad",
        "language": "es/en",
        "query": (
            '(TITLE_ABS:"Peru" OR TITLE_ABS:"Perú" OR TITLE_ABS:"Peruvian" '
            'OR TITLE_ABS:"Lima") AND ("air pollution" OR PM2.5 '
            'OR "particulate matter" OR "contaminación del aire") '
            'AND (mortality OR death OR deaths OR mortalidad) '
            "AND OPEN_ACCESS:Y AND HAS_FT:Y"
        ),
    },
    {
        "name": "temperatura_peru",
        "topic": "Perú · temperatura / calor · mortalidad",
        "language": "es/en",
        "query": (
            '(TITLE_ABS:"Peru" OR TITLE_ABS:"Perú" OR TITLE_ABS:"Peruvian" '
            'OR TITLE_ABS:"Lima") AND (temperature OR temperatura OR heat '
            'OR "heat wave" OR "olas de calor") '
            'AND (mortality OR mortalidad OR death OR deaths) '
            "AND OPEN_ACCESS:Y AND HAS_FT:Y"
        ),
    },
    {
        "name": "desigualdad_peru",
        "topic": "Perú · desigualdad socioeconómica · mortalidad",
        "language": "es/en",
        "query": (
            '(TITLE_ABS:"Peru" OR TITLE_ABS:"Perú" OR TITLE_ABS:"Peruvian") '
            "AND (inequality OR inequity OR socioeconomic OR socioeconómico "
            'OR poverty OR pobreza OR "social determinants") '
            "AND (mortality OR mortalidad) "
            "AND OPEN_ACCESS:Y AND HAS_FT:Y"
        ),
    },
    {
        "name": "dengue_clima_peru",
        "topic": "Perú · dengue · clima",
        "language": "es/en",
        "query": (
            '(TITLE_ABS:"Peru" OR TITLE_ABS:"Perú" OR TITLE_ABS:"Peruvian") '
            "AND (dengue) AND (climate OR climatic OR temperature OR temperatura "
            'OR rainfall OR precipitation OR "El Niño") '
            "AND OPEN_ACCESS:Y AND HAS_FT:Y"
        ),
    },
    {
        "name": "salud_publica_ml_peru",
        "topic": "Perú / Latinoamérica · salud pública · machine learning",
        "language": "es/en",
        "query": (
            '(TITLE_ABS:"Peru" OR TITLE_ABS:"Perú" OR TITLE_ABS:"Peruvian" '
            'OR TITLE_ABS:"Latin America") AND ("public health" OR "salud pública") '
            'AND ("machine learning" OR "aprendizaje automático" '
            'OR "artificial intelligence" OR "deep learning") '
            "AND OPEN_ACCESS:Y AND HAS_FT:Y"
        ),
    },
)

DOI_RE = re.compile(r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+", re.IGNORECASE)
PMCID_RE = re.compile(r"\b(PMC\d{6,10})\b", re.IGNORECASE)
PMID_RE = re.compile(r"\bPMID\s*:?\s*(\d{1,9})\b", re.IGNORECASE)
URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)
TITLE_STOPWORDS = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "that",
    "this",
    "into",
    "among",
    "study",
    "analysis",
    "peru",
    "peruano",
    "peruana",
    "peruvian",
    "del",
    "las",
    "los",
    "una",
    "unos",
    "por",
    "con",
    "para",
    "como",
    "sobre",
    "sus",
}


class PapersError(RuntimeError):
    """Error base de la recuperación de papers."""


class PapersBusyError(PapersError):
    """Ya hay una recuperación en curso."""


class PapersUnavailableError(PapersError):
    """Faltan dependencias o la recuperación está desactivada."""


class PapersSourceError(PapersError):
    """Una fuente oficial no respondió o devolvió datos inválidos."""

    def __init__(self, message: str, *, status_code: int | None = None, attempts: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.attempts = attempts or []


class PaperValidationError(PapersError):
    """El archivo descargado no supera la validación de integridad/legibilidad."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------- helpers
def papers_available() -> bool:
    """True si la dependencia HTTP está instalada."""
    return httpx is not None


def default_queries() -> list[dict[str, str]]:
    return [dict(item) for item in DEFAULT_QUERIES]


def _clean(value: Any, limit: int = 500) -> str:
    text = html.unescape(str(value or ""))
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def normalize_doi(value: Any) -> str:
    text = _clean(value, 300).lower()
    text = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", text)
    text = re.sub(r"^doi\s*:?\s*", "", text)
    text = text.strip().rstrip(".,;)}]")
    return text if DOI_RE.fullmatch(text) else ""


def normalize_pmcid(value: Any) -> str:
    text = _clean(value, 40).upper()
    match = re.search(r"PMC\d{4,10}", text)
    return match.group(0) if match else ""


def normalize_pmid(value: Any) -> str:
    match = re.search(r"\d{1,9}", _clean(value, 40))
    return match.group(0) if match else ""


def _year(value: Any) -> int | None:
    match = re.search(r"(19\d{2}|20\d{2})", str(value or ""))
    if not match:
        return None
    year = int(match.group(1))
    return year if 1900 <= year <= 2035 else None


def _strip_accents(text: str) -> str:
    return "".join(
        char
        for char in unicodedata.normalize("NFKD", text)
        if not unicodedata.combining(char)
    )


def _title_tokens(value: Any) -> set[str]:
    text = _strip_accents(_clean(value, 600)).lower()
    tokens = re.findall(r"[a-z0-9]+", text)
    return {token for token in tokens if len(token) >= 3 and token not in TITLE_STOPWORDS}


def titles_match(first: Any, second: Any) -> bool:
    a = _strip_accents(_clean(first, 600)).lower()
    b = _strip_accents(_clean(second, 600)).lower()
    if not a or not b:
        return False
    if a == b or a in b or b in a:
        return True
    tokens_a = _title_tokens(a)
    tokens_b = _title_tokens(b)
    if tokens_a and tokens_b:
        overlap = len(tokens_a & tokens_b) / min(len(tokens_a), len(tokens_b))
        if overlap >= 0.6:
            return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.72


def _hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _retry_after_seconds(response: Any, default: float) -> float:
    raw = ""
    try:
        raw = str(response.headers.get("retry-after") or "").strip()
    except Exception:  # noqa: BLE001 - cabeceras mockeadas o incompletas
        raw = ""
    if not raw:
        return default
    try:
        return max(0.0, min(120.0, float(raw)))
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(raw)
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        delta = (target - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, min(120.0, delta))
    except (TypeError, ValueError, OverflowError):
        return default


async def request_with_retries(
    client: Any,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    timeout: float | None = None,
    sleep_func: Any = asyncio.sleep,
) -> tuple[Any | None, list[dict[str, Any]]]:
    """GET con reintentos y respeto de Retry-After en 429/5xx transitorios."""
    attempts: list[dict[str, Any]] = []
    response: Any | None = None
    for index in range(max(1, max_attempts)):
        try:
            if timeout is not None:
                response = await client.get(url, params=params, timeout=timeout)
            else:
                response = await client.get(url, params=params)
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
                "error": "" if status < 400 else f"HTTP {status}",
                "retry_after": None,
            }
        )
        return response, attempts
    return response, attempts


class RateLimiter:
    """Pausa entre llamadas a una fuente para respetar límites razonables."""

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


def _make_client(settings: Settings) -> Any:
    if httpx is None:  # pragma: no cover - depende del entorno
        raise PapersUnavailableError("Falta la dependencia httpx para recuperar papers.")
    return httpx.AsyncClient(
        timeout=httpx.Timeout(float(settings.papers_timeout_seconds), connect=10.0),
        follow_redirects=True,
        headers={
            "User-Agent": settings.papers_user_agent,
            "Accept": "application/json, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5",
        },
    )


# --------------------------------------------------------- parsing de fuentes
def _record_is_oa(item: dict[str, Any]) -> bool:
    if str(item.get("isOpenAccess") or "").strip().upper() == "Y":
        return True
    urls = ((item.get("fullTextUrlList") or {}).get("fullTextUrl")) or []
    for entry in urls:
        if isinstance(entry, dict) and str(entry.get("availabilityCode") or "").upper() == "OA":
            return True
    return False


def _epmc_oa_urls(item: dict[str, Any]) -> list[dict[str, str]]:
    urls = ((item.get("fullTextUrlList") or {}).get("fullTextUrl")) or []
    result: list[dict[str, str]] = []
    for entry in urls:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("availabilityCode") or "").upper() != "OA":
            continue
        url = _clean(entry.get("url"), 500)
        if not url.startswith("https://"):
            continue
        result.append(
            {
                "url": url,
                "style": _clean(entry.get("documentStyle"), 30).lower(),
                "site": _clean(entry.get("site"), 60),
                "availability": _clean(entry.get("availability"), 60),
            }
        )
    return result


def parse_epmc_record(item: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    title = _clean(item.get("title"), 500)
    if not title:
        return None
    source = _clean(item.get("source"), 20) or "MED"
    external_id = _clean(item.get("id"), 80)
    pmid = normalize_pmid(item.get("pmid"))
    pmcid = normalize_pmcid(item.get("pmcid"))
    doi = normalize_doi(item.get("doi"))
    authors = _clean(item.get("authorString"), 300)
    if not authors and isinstance(item.get("authorList"), dict):
        names = [
            _clean(author.get("fullName"), 120)
            for author in (item["authorList"].get("author") or [])
            if isinstance(author, dict)
        ]
        authors = "; ".join(name for name in names if name)[:300]
    journal = _clean(item.get("journalTitle"), 200)
    if not journal and isinstance(item.get("journalInfo"), dict):
        info_journal = item["journalInfo"].get("journal")
        if isinstance(info_journal, dict):
            journal = _clean(info_journal.get("title"), 200)
    year = (
        _year(item.get("pubYear"))
        or _year(item.get("firstPublicationDate"))
        or _year(item.get("firstIndexDate"))
    )
    license_value = _clean(item.get("license"), 200)
    is_oa = _record_is_oa(item)
    in_pmc = str(item.get("inPMC") or "").strip().upper() in {"Y", "1"}
    oa_urls = _epmc_oa_urls(item)
    pdf_url = ""
    html_url = ""
    for entry in oa_urls:
        if entry["style"] == "pdf" and not pdf_url and entry["site"] in {"Europe_PMC", "PMC"}:
            pdf_url = entry["url"]
        if entry["style"] in {"html", "doi"} and not html_url:
            html_url = entry["url"]
    epmc_article = (
        EUROPEPMC_ARTICLE_URL.format(source=quote(source), external_id=quote(external_id))
        if external_id
        else ""
    )
    url = (
        f"https://doi.org/{doi}"
        if doi
        else (epmc_article or (oa_urls[0]["url"] if oa_urls else ""))
    )
    fulltext_url = (
        EUROPEPMC_FULLTEXT_XML_URL.format(pmcid=pmcid)
        if (pmcid and is_oa and in_pmc)
        else (pdf_url if (is_oa and pdf_url) else "")
    )
    return {
        "source": "Europe PMC",
        "epmc_source": source,
        "external_id": external_id,
        "pmid": pmid,
        "pmcid": pmcid,
        "doi": doi,
        "title": title,
        "authors": authors,
        "year": year,
        "journal": journal,
        "license": license_value,
        "url": url,
        "epmc_url": epmc_article,
        "fulltext_xml_url": (
            EUROPEPMC_FULLTEXT_XML_URL.format(pmcid=pmcid) if pmcid else ""
        ),
        "pdf_url": pdf_url,
        "html_url": html_url,
        "fulltext_url": fulltext_url,
        "is_oa": bool(is_oa),
        "in_pmc": in_pmc,
        "has_pdf": str(item.get("hasPDF") or "").strip().upper() == "Y",
        "abstract": _clean(item.get("abstractText"), 8000),
        "metadata_only": False,
        "metadata_reason": "",
        "raw": {
            "source": source,
            "id": external_id,
            "pmid": pmid,
            "pmcid": pmcid,
            "doi": doi,
            "journalTitle": journal,
            "pubYear": item.get("pubYear"),
            "license": license_value,
            "isOpenAccess": item.get("isOpenAccess"),
            "inPMC": item.get("inPMC"),
            "fullTextUrlList": oa_urls,
        },
    }


async def search_europepmc(
    client: Any,
    query: str,
    *,
    page_size: int = 3,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    limiter: RateLimiter | None = None,
    sleep_func: Any = asyncio.sleep,
) -> dict[str, Any]:
    if limiter is not None:
        await limiter.wait()
    params = {
        "query": query,
        "format": "json",
        "resultType": "core",
        "pageSize": max(1, min(25, int(page_size))),
    }
    response, attempts = await request_with_retries(
        client,
        EUROPEPMC_SEARCH_URL,
        params=params,
        max_attempts=max_attempts,
        sleep_func=sleep_func,
    )
    if response is None:
        raise PapersSourceError(
            "Europe PMC no respondió tras reintentos.",
            status_code=None,
            attempts=attempts,
        )
    if response.status_code >= 400:
        raise PapersSourceError(
            f"Europe PMC devolvió HTTP {response.status_code}.",
            status_code=int(response.status_code),
            attempts=attempts,
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise PapersSourceError(
            "Europe PMC devolvió una respuesta JSON inválida.",
            status_code=int(response.status_code),
            attempts=attempts,
        ) from exc
    raw_results = ((data.get("resultList") or {}).get("result")) or []
    results = [
        parsed
        for item in raw_results
        if (parsed := parse_epmc_record(item)) is not None
    ]
    return {
        "hit_count": int(data.get("hitCount") or 0),
        "results": results,
        "attempts": attempts,
        "returned": len(results),
        "request_url": (
            str(response.request.url) if getattr(response, "request", None) is not None else ""
        ),
    }


async def lookup_crossref_metadata(
    client: Any,
    doi: str,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    limiter: RateLimiter | None = None,
    sleep_func: Any = asyncio.sleep,
) -> dict[str, Any] | None:
    normalized = normalize_doi(doi)
    if not normalized:
        return None
    if limiter is not None:
        await limiter.wait()
    response, _attempts = await request_with_retries(
        client,
        CROSSREF_WORK_URL.format(doi=quote(normalized, safe="")),
        max_attempts=max_attempts,
        sleep_func=sleep_func,
    )
    if response is None or response.status_code != 200:
        return None
    try:
        message = (response.json() or {}).get("message") or {}
    except ValueError:
        return None
    titles = message.get("title") or []
    title = _clean(titles[0] if isinstance(titles, list) and titles else "", 500)
    if not title:
        return None
    authors_parts = []
    for author in message.get("author") or []:
        if isinstance(author, dict):
            name = " ".join(
                part for part in (author.get("given"), author.get("family")) if part
            )
            if name.strip():
                authors_parts.append(_clean(name, 120))
    issued = message.get("issued") or {}
    date_parts = issued.get("date-parts") if isinstance(issued, dict) else None
    year = None
    if isinstance(date_parts, list) and date_parts and isinstance(date_parts[0], list):
        year = _year(date_parts[0][0] if date_parts[0] else None)
    licenses = message.get("license") or []
    license_url = ""
    if isinstance(licenses, list):
        for entry in licenses:
            if isinstance(entry, dict) and entry.get("URL"):
                license_url = _clean(entry.get("URL"), 300)
                break
    container = message.get("container-title") or []
    journal = _clean(container[0] if isinstance(container, list) and container else "", 200)
    return {
        "source": "Crossref",
        "external_id": _clean(message.get("DOI"), 120),
        "doi": normalize_doi(message.get("DOI") or normalized) or normalized,
        "pmid": "",
        "pmcid": "",
        "title": title,
        "authors": "; ".join(authors_parts)[:300],
        "year": year,
        "journal": journal,
        "license": license_url,
        "url": _clean(message.get("URL"), 500) or f"https://doi.org/{normalized}",
        "fulltext_xml_url": "",
        "pdf_url": "",
        "html_url": "",
        "fulltext_url": "",
        "is_oa": False,
        "in_pmc": False,
        "has_pdf": False,
        "abstract": "",
        "metadata_only": True,
        "metadata_reason": (
            "Solo metadatos Crossref/OpenAlex: sin texto completo OA verificable "
            "en Europe PMC/PMC; no se descargó ni se marcó como completo."
        ),
    }


async def lookup_openalex_metadata(
    client: Any,
    doi: str,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    limiter: RateLimiter | None = None,
    sleep_func: Any = asyncio.sleep,
) -> dict[str, Any] | None:
    normalized = normalize_doi(doi)
    if not normalized:
        return None
    if limiter is not None:
        await limiter.wait()
    response, _attempts = await request_with_retries(
        client,
        OPENALEX_WORK_URL.format(doi=quote(normalized, safe="")),
        max_attempts=max_attempts,
        sleep_func=sleep_func,
    )
    if response is None or response.status_code != 200:
        return None
    try:
        work = response.json() or {}
    except ValueError:
        return None
    title = _clean(work.get("title") or work.get("display_name"), 500)
    if not title:
        return None
    authors = []
    for authorship in work.get("authorships") or []:
        if isinstance(authorship, dict):
            author = authorship.get("author") or {}
            name = _clean(author.get("display_name"), 120)
            if name:
                authors.append(name)
    primary = work.get("primary_location") or {}
    source_info = primary.get("source") if isinstance(primary, dict) else {}
    journal = _clean(
        source_info.get("display_name") if isinstance(source_info, dict) else "", 200
    )
    license_value = ""
    if isinstance(primary, dict):
        license_value = _clean(primary.get("license"), 200)
    return {
        "source": "OpenAlex",
        "external_id": _clean(work.get("id"), 200),
        "doi": normalize_doi(work.get("doi") or normalized) or normalized,
        "pmid": "",
        "pmcid": "",
        "title": title,
        "authors": "; ".join(authors)[:300],
        "year": _year(work.get("publication_year")),
        "journal": journal,
        "license": license_value,
        "url": f"https://doi.org/{normalized}",
        "fulltext_xml_url": "",
        "pdf_url": "",
        "html_url": "",
        "fulltext_url": "",
        "is_oa": False,
        "in_pmc": False,
        "has_pdf": False,
        "abstract": "",
        "metadata_only": True,
        "metadata_reason": (
            "Solo metadatos OpenAlex: sin texto completo OA verificado en "
            "Europe PMC/PMC; no se descargó ni se marcó como completo."
        ),
    }


# --------------------------------------------------------------- validación
def _local_tag(element: Any) -> str:
    return str(getattr(element, "tag", "") or "").split("}", 1)[-1].lower()


def _element_text(element: Any) -> str:
    return re.sub(r"\s+", " ", "".join(element.itertext())).strip()


def _bioc_passage_text(passage: Any) -> str:
    texts = [
        (node.text or "").strip()
        for node in passage.iter()
        if _local_tag(node) in {"text", "title", "td", "th"}
    ]
    if not texts:
        texts = [(node.text or "").strip() for node in passage.iter() if node.text]
    return re.sub(r"\s+", " ", " ".join(item for item in texts if item)).strip()


def _parse_bioc_artifact(root: Any) -> dict[str, Any]:
    documents = root.findall(".//document")
    passages: list[tuple[dict[str, str], str]] = []
    doc_infons: dict[str, str] = {}
    for document in documents:
        for infon in document.findall("infon"):
            key = str(infon.get("key") or "")
            if key and key not in doc_infons:
                doc_infons[key] = (infon.text or "").strip()
        for passage in document.findall(".//passage"):
            infons = {
                str(infon.get("key") or ""): (infon.text or "").strip()
                for infon in passage.findall("infon")
            }
            text = _bioc_passage_text(passage)
            if text:
                passages.append((infons, text))
    if not passages:
        raise PaperValidationError(
            "El XML BioC no contiene pasajes de texto utilizables.",
            code="invalid_format",
        )
    all_infons: dict[str, str] = dict(doc_infons)
    for infons, _text in passages:
        for key, value in infons.items():
            if key and value and key not in all_infons:
                all_infons[key] = value
    title = ""
    for infons, text in passages:
        if str(infons.get("type") or "").lower() == "front":
            title = _clean(text, 500)
            break
    if not title:
        for infons, text in passages:
            if str(infons.get("type") or "").lower() != "ref":
                title = _clean(text[:300], 500)
                break
    license_value = _clean(
        all_infons.get("license") or doc_infons.get("license") or "", 300
    )
    body_chars = 0
    abstract_chars = 0
    for infons, text in passages:
        ptype = str(infons.get("type") or "").lower()
        section_type = str(infons.get("section_type") or "").upper()
        chars = len(re.sub(r"\s+", "", text))
        if ptype.startswith("abstract") or section_type == "ABSTRACT":
            abstract_chars += chars
        elif ptype not in {"front", "ref"} and section_type not in {"TITLE", "FRONT"}:
            body_chars += chars
        elif ptype in {"paragraph", "title", "title_1", "title_2", "fig_caption", "table_caption"}:
            body_chars += chars
    return {
        "format": "xml",
        "title": title,
        "doi": normalize_doi(all_infons.get("article-id_doi")),
        "pmid": normalize_pmid(all_infons.get("article-id_pmid")),
        "pmcid": normalize_pmcid(
            all_infons.get("article-id_pmc") or all_infons.get("article-id_pmc") or ""
        ),
        "license": license_value,
        "body_chars": body_chars,
        "abstract_chars": abstract_chars,
        "text_chars": body_chars + abstract_chars + len(re.sub(r"\s+", "", title)),
        "has_body": body_chars > 0,
        "bioc": True,
    }


def _parse_xml_artifact(data: bytes) -> dict[str, Any]:
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise PaperValidationError(
            f"XML inválido: {type(exc).__name__}.", code="invalid_format"
        ) from exc
    if _local_tag(root) not in {"article", "collection", "article-set"}:
        raise PaperValidationError(
            "El XML no corresponde a un artículo JATS/PMC.", code="invalid_format"
        )
    if _local_tag(root) == "collection" and root.findall(".//document//passage"):
        return _parse_bioc_artifact(root)
    title = ""
    for element in root.findall(".//article-title"):
        title = _element_text(element)
        if title:
            break
    ids: dict[str, str] = {}
    for element in root.findall(".//article-id"):
        kind = str(element.get("pub-id-type") or "").lower()
        value = _clean(element.text, 100)
        if kind and value and kind not in ids:
            ids[kind] = value
    license_text = ""
    license_href = ""
    for element in root.findall(".//license"):
        license_text = _element_text(element)
        for key, value in element.attrib.items():
            if key.endswith("href") and value:
                license_href = str(value)
                break
        if license_text or license_href:
            break
    body = root.find(".//body")
    body_chars = len(re.sub(r"\s+", "", _element_text(body))) if body is not None else 0
    abstract = root.find(".//abstract")
    abstract_chars = (
        len(re.sub(r"\s+", "", _element_text(abstract))) if abstract is not None else 0
    )
    return {
        "format": "xml",
        "title": title,
        "doi": normalize_doi(ids.get("doi")),
        "pmid": normalize_pmid(ids.get("pmid")),
        "pmcid": normalize_pmcid(ids.get("pmcid")),
        "license": _clean(
            " · ".join(part for part in (license_text, license_href) if part), 300
        ),
        "body_chars": body_chars,
        "abstract_chars": abstract_chars,
        "text_chars": body_chars + abstract_chars + len(re.sub(r"\s+", "", title)),
        "has_body": body is not None,
    }


def validate_xml_artifact(
    data: bytes, candidate: dict[str, Any], *, max_bytes: int
) -> dict[str, Any]:
    if not data:
        raise PaperValidationError("El archivo XML está vacío.", code="empty")
    if len(data) > max_bytes:
        raise PaperValidationError(
            f"El archivo XML supera el tamaño máximo permitido ({max_bytes} bytes).",
            code="too_large",
        )
    if len(data) < 200:
        raise PaperValidationError("El archivo XML es demasiado pequeño.", code="too_small")
    details = _parse_xml_artifact(data)
    if not details["has_body"] or details["body_chars"] < MIN_XML_BODY_CHARS:
        raise PaperValidationError(
            "El XML solo contiene resumen/metadatos o un cuerpo insuficiente; no se marca como completo.",
            code="abstract_only",
        )
    xml_title = details["title"]
    if not xml_title or not titles_match(xml_title, candidate.get("title")):
        raise PaperValidationError(
            "El título del XML no coincide con el metadato recuperado.",
            code="title_mismatch",
        )
    candidate_doi = normalize_doi(candidate.get("doi"))
    xml_doi = normalize_doi(details.get("doi"))
    if candidate_doi and xml_doi and candidate_doi != xml_doi:
        raise PaperValidationError(
            f"El DOI del XML ({xml_doi}) no coincide con el esperado ({candidate_doi}).",
            code="doi_mismatch",
        )
    if candidate_doi and not xml_doi:
        # Un XML oficial sin DOI puede ser un PMC con identificador propio;
        # se conserva el DOI del metadato, pero se valida que el PMCID/PMID
        # declarados tampoco contradigan al candidato.
        cand_pmcid = normalize_pmcid(candidate.get("pmcid"))
        cand_pmid = normalize_pmid(candidate.get("pmid"))
        if cand_pmcid and details.get("pmcid") and cand_pmcid != details["pmcid"]:
            raise PaperValidationError(
                "El PMCID del XML no coincide con el esperado.", code="identifier_mismatch"
            )
        if cand_pmid and details.get("pmid") and cand_pmid != details["pmid"]:
            raise PaperValidationError(
                "El PMID del XML no coincide con el esperado.", code="identifier_mismatch"
            )
    if details["text_chars"] < MIN_FULLTEXT_CHARS:
        raise PaperValidationError(
            "El texto extraíble del XML es insuficiente.", code="unreadable"
        )
    details["title"] = xml_title
    details["text_chars"] = int(details["text_chars"])
    return details


def _pdf_text(data: bytes) -> tuple[str, int]:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - depende del entorno
        raise PapersUnavailableError("Falta pypdf para validar PDF.") from exc
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            reader.decrypt("")
        parts: list[str] = []
        pages = 0
        for index, page in enumerate(reader.pages):
            if index >= 40:
                break
            pages += 1
            parts.append(page.extract_text() or "")
    except Exception as exc:  # noqa: BLE001 - pypdf lanza varios tipos
        raise PaperValidationError(
            f"No se pudo abrir el PDF ({type(exc).__name__}).", code="invalid_format"
        ) from exc
    text = re.sub(r"\s+", " ", "\n".join(parts)).strip()
    return text, pages


def validate_pdf_artifact(
    data: bytes, candidate: dict[str, Any], *, max_bytes: int
) -> dict[str, Any]:
    if not data:
        raise PaperValidationError("El archivo PDF está vacío.", code="empty")
    if len(data) > max_bytes:
        raise PaperValidationError(
            f"El archivo PDF supera el tamaño máximo permitido ({max_bytes} bytes).",
            code="too_large",
        )
    if b"%PDF-" not in data[:1024]:
        raise PaperValidationError("El archivo no tiene cabecera PDF.", code="invalid_format")
    if len(data) < 500:
        raise PaperValidationError("El archivo PDF es demasiado pequeño.", code="too_small")
    text, pages = _pdf_text(data)
    text_chars = len(re.sub(r"\s+", "", text))
    if text_chars < MIN_FULLTEXT_CHARS:
        raise PaperValidationError(
            "El PDF no tiene texto extraíble suficiente; no se marca como completo.",
            code="abstract_only",
        )
    expected_title = candidate.get("title") or ""
    if expected_title and not titles_match(expected_title, text[:12000]):
        raise PaperValidationError(
            "El título esperado no aparece de forma reconocible en el PDF.",
            code="title_mismatch",
        )
    expected_doi = normalize_doi(candidate.get("doi"))
    doi_in_pdf = expected_doi and expected_doi in text.lower()
    return {
        "format": "pdf",
        "title": expected_title,
        "doi": expected_doi,
        "pmid": normalize_pmid(candidate.get("pmid")),
        "pmcid": normalize_pmcid(candidate.get("pmcid")),
        "license": "",
        "pages": pages,
        "doi_in_pdf": bool(doi_in_pdf),
        "text_chars": text_chars,
    }


def detect_artifact_format(data: bytes) -> str:
    stripped = data.lstrip(b"\xef\xbb\xbf \t\r\n")
    if b"%PDF-" in data[:1024]:
        return "pdf"
    if stripped.startswith((b"<?xml", b"<!DOCTYPE", b"<article", b"<collection")):
        return "xml"
    return ""


def validate_artifact(
    data: bytes, candidate: dict[str, Any], *, max_bytes: int
) -> tuple[str, dict[str, Any]]:
    detected = detect_artifact_format(data)
    if detected == "xml":
        return "xml", validate_xml_artifact(data, candidate, max_bytes=max_bytes)
    if detected == "pdf":
        return "pdf", validate_pdf_artifact(data, candidate, max_bytes=max_bytes)
    raise PaperValidationError(
        "Formato no soportado para texto completo OA (se esperaba XML JATS o PDF).",
        code="invalid_format",
    )


# ------------------------------------------------------ referencias existentes
def _extract_identifiers_from_text(text: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, value: str) -> None:
        if not value:
            return
        key = (kind, value)
        if key not in seen:
            seen.add(key)
            found.append(key)

    for match in DOI_RE.finditer(text or ""):
        add("doi", normalize_doi(match.group(0)))
    for match in PMCID_RE.finditer(text or ""):
        add("pmcid", normalize_pmcid(match.group(1)))
    for match in PMID_RE.finditer(text or ""):
        add("pmid", normalize_pmid(match.group(1)))
    for url_match in URL_RE.finditer(text or ""):
        url = url_match.group(0).rstrip(".,;")
        lowered = url.lower()
        doi_match = DOI_RE.search(url)
        if "doi.org/" in lowered and doi_match:
            add("doi", normalize_doi(doi_match.group(0)))
            continue
        pmc_match = re.search(r"(?:pmc/articles/|articles/|europepmc\.org/articles/)(PMC\d+)", url, re.I)
        if pmc_match:
            add("pmcid", normalize_pmcid(pmc_match.group(1)))
            continue
        pubmed_match = re.search(
            r"(?:pubmed\.ncbi\.nlm\.nih\.gov/|ncbi\.nlm\.nih\.gov/pubmed/|europepmc\.org/article/MED/)(\d+)",
            url,
            re.I,
        )
        if pubmed_match:
            add("pmid", normalize_pmid(pubmed_match.group(1)))
            continue
        add("url", url[:500])
    return found


def existing_references(settings: Settings) -> list[dict[str, Any]]:
    """Extrae DOI/PMID/PMCID/URL de documents y bot_findings (sin red)."""
    refs: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    with db(settings) as conn:
        documents = conn.execute(
            """SELECT id, title, notes, filename, source, source_url, doi, pmid, pmcid
               FROM documents ORDER BY created_at DESC"""
        ).fetchall()
        findings = conn.execute(
            """SELECT id, title, doi, url, source_id, summary
               FROM bot_findings ORDER BY created_at DESC LIMIT 500"""
        ).fetchall()
    for row in documents:
        data = dict(row)
        text = "\n".join(
            str(data.get(key) or "")
            for key in (
                "doi",
                "pmid",
                "pmcid",
                "source_url",
                "notes",
                "title",
                "filename",
            )
        )
        for kind, value in _extract_identifiers_from_text(text):
            key = (kind, value.lower())
            if key in seen:
                continue
            seen.add(key)
            refs.append(
                {
                    "kind": kind,
                    "value": value,
                    "origin": f"document:{data['id']}",
                    "title": _clean(data.get("title"), 300),
                }
            )
    for row in findings:
        data = dict(row)
        text = "\n".join(
            str(data.get(key) or "")
            for key in ("doi", "url", "source_id", "title", "summary")
        )
        for kind, value in _extract_identifiers_from_text(text):
            key = (kind, value.lower())
            if key in seen:
                continue
            seen.add(key)
            refs.append(
                {
                    "kind": kind,
                    "value": value,
                    "origin": f"finding:{data['id']}",
                    "title": _clean(data.get("title"), 300),
                }
            )
    return refs


# ------------------------------------------------------ persistencia/consultas
def _json_loads(value: Any, default: Any) -> Any:
    try:
        parsed = json.loads(str(value or ""))
    except (TypeError, ValueError):
        return default
    return parsed if isinstance(parsed, type(default)) else default


def paper_row(row: Any) -> dict[str, Any]:
    data = dict(row)
    metadata = _json_loads(data.get("metadata_json"), {})
    return {
        "id": data["id"],
        "source": data.get("source", ""),
        "external_id": data.get("external_id", ""),
        "doi": data.get("doi", ""),
        "pmid": data.get("pmid", ""),
        "pmcid": data.get("pmcid", ""),
        "title": data.get("title", ""),
        "authors": data.get("authors", ""),
        "year": data.get("year"),
        "journal": data.get("journal", ""),
        "license": data.get("license", ""),
        "url": data.get("url", ""),
        "fulltext_url": data.get("fulltext_url", ""),
        "discovered_via": data.get("discovered_via", ""),
        "query_name": data.get("query_name", ""),
        "query_text": data.get("query_text", ""),
        "status": data.get("status", "discovered"),
        "attempts": int(data.get("attempts") or 0),
        "last_error": data.get("last_error", ""),
        "error_code": data.get("error_code", ""),
        "content_type": data.get("content_type", ""),
        "size": int(data.get("size") or 0),
        "sha256": data.get("sha256", ""),
        "filename": data.get("filename", ""),
        "document_id": data.get("document_id"),
        "evidence_status": data.get("evidence_status"),
        "evidence_error": data.get("evidence_error", ""),
        "created_at": data.get("created_at"),
        "updated_at": data.get("updated_at"),
        "downloaded_at": data.get("downloaded_at"),
        "metadata": metadata,
    }


def paper_run_row(row: Any) -> dict[str, Any]:
    data = dict(row)
    return {
        "id": data["id"],
        "trigger": data.get("trigger", "manual"),
        "status": data.get("status", "running"),
        "started_at": data.get("started_at"),
        "finished_at": data.get("finished_at"),
        "found": int(data.get("found") or 0),
        "downloaded": int(data.get("downloaded") or 0),
        "complete": int(data.get("complete") or 0),
        "abstract_only": int(data.get("abstract_only") or 0),
        "duplicates": int(data.get("duplicates") or 0),
        "errors_count": int(data.get("errors_count") or 0),
        "documents_created": int(data.get("documents_created") or 0),
        "queries": _json_loads(data.get("queries_json"), []),
        "sources": _json_loads(data.get("sources_json"), {}),
        "details": _json_loads(data.get("details_json"), {}),
        "message": data.get("message", ""),
        "created_by": data.get("created_by"),
        "user_name": data.get("user_name", ""),
    }


def latest_paper_run(settings: Settings) -> dict[str, Any] | None:
    with db(settings) as conn:
        row = conn.execute(
            """SELECT r.*, u.name AS user_name
               FROM paper_runs r LEFT JOIN users u ON u.id = r.created_by
               ORDER BY r.started_at DESC, r.rowid DESC LIMIT 1"""
        ).fetchone()
    return paper_run_row(row) if row else None


def get_paper_run(settings: Settings, run_id: str) -> dict[str, Any] | None:
    with db(settings) as conn:
        row = conn.execute(
            """SELECT r.*, u.name AS user_name
               FROM paper_runs r LEFT JOIN users u ON u.id = r.created_by
               WHERE r.id = ?""",
            (run_id,),
        ).fetchone()
    return paper_run_row(row) if row else None


def create_paper_run(settings: Settings, *, trigger: str, created_by: int | None) -> str:
    run_id = "prun_" + uuid.uuid4().hex[:16]
    with db(settings) as conn:
        conn.execute(
            """INSERT INTO paper_runs (id, trigger, status, started_at, created_by)
               VALUES (?, ?, 'running', ?, ?)""",
            (run_id, trigger, now_iso(), created_by),
        )
    return run_id


def update_paper_run_progress(settings: Settings, run_id: str, counts: dict[str, int]) -> None:
    with db(settings) as conn:
        conn.execute(
            """UPDATE paper_runs
               SET found = ?, downloaded = ?, complete = ?, abstract_only = ?,
                   duplicates = ?, errors_count = ?, documents_created = ?
               WHERE id = ?""",
            (
                int(counts.get("found", 0)),
                int(counts.get("downloaded", 0)),
                int(counts.get("complete", 0)),
                int(counts.get("abstract_only", 0)),
                int(counts.get("duplicates", 0)),
                int(counts.get("errors_count", 0)),
                int(counts.get("documents_created", 0)),
                run_id,
            ),
        )


def finish_paper_run(
    settings: Settings,
    run_id: str,
    status: str,
    *,
    counts: dict[str, int],
    queries: list[Any],
    sources: dict[str, Any],
    details: dict[str, Any],
    message: str,
) -> None:
    with db(settings) as conn:
        conn.execute(
            """UPDATE paper_runs
               SET status = ?, finished_at = ?, found = ?, downloaded = ?,
                   complete = ?, abstract_only = ?, duplicates = ?,
                   errors_count = ?, documents_created = ?, queries_json = ?,
                   sources_json = ?, details_json = ?, message = ?
               WHERE id = ?""",
            (
                status if status in {"ok", "error"} else "error",
                now_iso(),
                int(counts.get("found", 0)),
                int(counts.get("downloaded", 0)),
                int(counts.get("complete", 0)),
                int(counts.get("abstract_only", 0)),
                int(counts.get("duplicates", 0)),
                int(counts.get("errors_count", 0)),
                int(counts.get("documents_created", 0)),
                json.dumps(queries, ensure_ascii=False)[:200_000],
                json.dumps(sources, ensure_ascii=False)[:100_000],
                json.dumps(details, ensure_ascii=False)[:200_000],
                str(message or "")[:2000],
                run_id,
            ),
        )


def mark_stale_paper_runs(settings: Settings) -> None:
    """Cierra ejecuciones colgadas tras un reinicio."""
    with db(settings) as conn:
        conn.execute(
            """UPDATE paper_runs
               SET status = 'error', finished_at = COALESCE(finished_at, ?),
                   message = CASE
                     WHEN message = '' THEN 'Ejecución interrumpida por reinicio del servicio.'
                     ELSE message
                   END
               WHERE status = 'running'""",
            (now_iso(),),
        )


def recover_stale_papers(settings: Settings) -> int:
    """Devuelve a descubiertos los papers que quedaron descargando tras reinicio."""
    with db(settings) as conn:
        return conn.execute(
            """UPDATE papers
               SET status = 'discovered',
                   last_error = 'Descarga interrumpida por reinicio; se reintentará.',
                   updated_at = ?
               WHERE status = 'downloading'""",
            (now_iso(),),
        ).rowcount


def sync_paper_evidence_states(settings: Settings) -> None:
    """Refleja el estado de extracción de evidencia en los papers descargados."""
    stamp = now_iso()
    with db(settings) as conn:
        conn.execute(
            """UPDATE papers
               SET status = 'processing', updated_at = ?
               WHERE status = 'downloaded' AND document_id IN (
                   SELECT document_id FROM evidence_document_state
                   WHERE status = 'procesando'
               )""",
            (stamp,),
        )
        conn.execute(
            """UPDATE papers
               SET status = 'extracted', updated_at = ?
               WHERE status IN ('downloaded', 'processing')
                 AND document_id IN (
                   SELECT document_id FROM evidence_document_state
                   WHERE status IN ('procesado', 'sin_registros')
               )""",
            (stamp,),
        )


def record_paper_attempt(
    conn: Any,
    *,
    paper_id: str | None,
    run_id: str,
    source: str,
    url: str,
    action: str,
    status: str,
    http_status: int | None = None,
    error: str = "",
    size: int = 0,
    sha256: str = "",
) -> None:
    conn.execute(
        """INSERT INTO paper_attempts
           (paper_id, run_id, source, url, action, status, http_status, error,
            bytes, sha256, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            paper_id,
            run_id,
            source[:80],
            url[:500],
            action[:40],
            status[:40],
            http_status,
            str(error or "")[:1000],
            int(size or 0),
            sha256[:64],
            now_iso(),
        ),
    )


def _metadata_json(candidate: dict[str, Any]) -> str:
    raw = {
        "epmc_source": candidate.get("epmc_source", ""),
        "epmc_url": candidate.get("epmc_url", ""),
        "fulltext_xml_url": candidate.get("fulltext_xml_url", ""),
        "pdf_url": candidate.get("pdf_url", ""),
        "html_url": candidate.get("html_url", ""),
        "is_oa": bool(candidate.get("is_oa")),
        "in_pmc": bool(candidate.get("in_pmc")),
        "has_pdf": bool(candidate.get("has_pdf")),
        "metadata_only": bool(candidate.get("metadata_only")),
        "metadata_reason": candidate.get("metadata_reason", ""),
        "origin": candidate.get("origin", ""),
        "raw": candidate.get("raw", {}),
    }
    return json.dumps(raw, ensure_ascii=False)[:12_000]


def _insert_paper_discovered(
    conn: Any,
    candidate: dict[str, Any],
    *,
    paper_id: str,
    status: str = "discovered",
    discovered_via: str,
    query_name: str,
    query_text: str,
    last_error: str = "",
    error_code: str = "",
    last_license: str | None = None,
) -> None:
    stamp = now_iso()
    conn.execute(
        """INSERT INTO papers
           (id, source, external_id, doi, pmid, pmcid, title, authors, year,
            journal, license, url, fulltext_url, discovered_via, query_name,
            query_text, status, attempts, last_error, error_code, abstract,
            metadata_json, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?,
                   ?, ?, ?, ?)""",
        (
            paper_id,
            candidate.get("source") or "Europe PMC",
            candidate.get("external_id", ""),
            normalize_doi(candidate.get("doi")),
            normalize_pmid(candidate.get("pmid")),
            normalize_pmcid(candidate.get("pmcid")),
            _clean(candidate.get("title"), 500),
            _clean(candidate.get("authors"), 300),
            candidate.get("year"),
            _clean(candidate.get("journal"), 200),
            _clean(last_license if last_license is not None else candidate.get("license"), 300),
            _clean(candidate.get("url"), 500),
            _clean(candidate.get("fulltext_url"), 500),
            discovered_via[:80],
            query_name[:120],
            query_text[:1000],
            status,
            str(last_error)[:1000],
            error_code[:80],
            _clean(candidate.get("abstract"), 8000),
            _metadata_json(candidate),
            stamp,
            stamp,
        ),
    )


def _find_existing_paper(conn: Any, candidate: dict[str, Any]) -> Any | None:
    doi = normalize_doi(candidate.get("doi"))
    pmid = normalize_pmid(candidate.get("pmid"))
    pmcid = normalize_pmcid(candidate.get("pmcid"))
    clauses = []
    params: list[Any] = []
    if doi:
        clauses.append("doi = ?")
        params.append(doi)
    if pmid:
        clauses.append("pmid = ?")
        params.append(pmid)
    if pmcid:
        clauses.append("pmcid = ?")
        params.append(pmcid)
    if not clauses:
        return None
    return conn.execute(
        f"SELECT * FROM papers WHERE {' OR '.join(clauses)} ORDER BY created_at LIMIT 1",
        params,
    ).fetchone()


def _find_existing_document(conn: Any, candidate: dict[str, Any]) -> Any | None:
    doi = normalize_doi(candidate.get("doi"))
    pmid = normalize_pmid(candidate.get("pmid"))
    pmcid = normalize_pmcid(candidate.get("pmcid"))
    clauses = []
    params: list[Any] = []
    if doi:
        clauses.extend(["doi = ?", "notes LIKE ?"])
        params.extend([doi, f"%{doi}%"])
    if pmid:
        clauses.append("pmid = ?")
        params.append(pmid)
    if pmcid:
        clauses.append("pmcid = ?")
        params.append(pmcid)
    if not clauses:
        return None
    return conn.execute(
        f"SELECT * FROM documents WHERE {' OR '.join(clauses)} LIMIT 1", params
    ).fetchone()


def list_papers(
    settings: Settings,
    *,
    status: str = "",
    source: str = "",
    limit: int = 100,
) -> list[dict[str, Any]]:
    sync_paper_evidence_states(settings)
    clauses = []
    params: list[Any] = []
    if status:
        clauses.append("p.status = ?")
        params.append(status)
    if source:
        clauses.append("p.source = ?")
        params.append(source)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with db(settings) as conn:
        rows = conn.execute(
            f"""SELECT p.*, s.status AS evidence_status, s.last_error AS evidence_error
                FROM papers p
                LEFT JOIN evidence_document_state s ON s.document_id = p.document_id
                {where}
                ORDER BY p.created_at DESC, p.rowid DESC LIMIT ?""",
            [*params, int(limit)],
        ).fetchall()
    return [paper_row(row) for row in rows]


def paper_statistics(settings: Settings) -> dict[str, Any]:
    sync_paper_evidence_states(settings)
    with db(settings) as conn:
        total = conn.execute("SELECT COUNT(*) AS n FROM papers").fetchone()["n"]
        by_status = {
            row["status"]: int(row["n"])
            for row in conn.execute(
                "SELECT status, COUNT(*) AS n FROM papers GROUP BY status"
            ).fetchall()
        }
        by_source = {
            row["source"]: int(row["n"])
            for row in conn.execute(
                "SELECT source, COUNT(*) AS n FROM papers GROUP BY source ORDER BY n DESC"
            ).fetchall()
        }
        totals = conn.execute(
            """SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS bytes
               FROM papers WHERE document_id IS NOT NULL"""
        ).fetchone()
        attempts = conn.execute(
            """SELECT COUNT(*) AS n,
                      SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS errors
               FROM paper_attempts"""
        ).fetchone()
        linked_documents = conn.execute(
            """SELECT COUNT(*) AS n FROM documents d
               WHERE EXISTS (SELECT 1 FROM papers p WHERE p.document_id = d.id)"""
        ).fetchone()["n"]
    statuses = {status: int(by_status.get(status, 0)) for status in PAPER_STATUSES}
    complete = sum(int(statuses.get(status, 0)) for status in COMPLETE_STATUSES)
    sources = [{"source": key, "count": count} for key, count in by_source.items()]
    return {
        "total": int(total or 0),
        "complete": complete,
        "by_status": statuses,
        "by_source": by_source,
        "sources": sources,
        "documents": int(linked_documents or 0),
        "linked_documents": int(linked_documents or 0),
        "bytes": int(totals["bytes"] or 0),
        "abstract_only": int(statuses.get("abstract_only", 0)),
        "duplicates": int(statuses.get("duplicate", 0)),
        "errors": int(statuses.get("error", 0)),
        "attempts": int(attempts["n"] or 0),
        "attempt_errors": int(attempts["errors"] or 0),
    }


def export_report_csv(settings: Settings) -> bytes:
    rows = list_papers(settings, limit=1000)
    columns = (
        ("id", "id"),
        ("status", "estado"),
        ("source", "fuente"),
        ("doi", "doi"),
        ("pmid", "pmid"),
        ("pmcid", "pmcid"),
        ("title", "titulo"),
        ("authors", "autores"),
        ("year", "anio"),
        ("journal", "revista"),
        ("license", "licencia"),
        ("url", "url"),
        ("fulltext_url", "url_texto_completo"),
        ("size", "bytes"),
        ("sha256", "sha256"),
        ("content_type", "tipo_contenido"),
        ("filename", "archivo"),
        ("document_id", "documento_id"),
        ("evidence_status", "estado_evidencia"),
        ("attempts", "intentos"),
        ("error_code", "codigo_error"),
        ("last_error", "ultimo_error"),
        ("discovered_via", "via_descubrimiento"),
        ("query_name", "consulta"),
        ("query_text", "consulta_texto"),
        ("created_at", "creado_el"),
        ("updated_at", "actualizado_el"),
        ("downloaded_at", "descargado_el"),
    )
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([label for _, label in columns])
    for item in rows:
        line = []
        for key, _ in columns:
            value = item.get(key, "")
            if isinstance(value, str) and value[:1] in {"=", "+", "-", "@", "\t", "\r"}:
                value = "'" + value
            line.append("" if value is None else value)
        writer.writerow(line)
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")


def build_status_payload(settings: Settings, manager: "PapersManager | None" = None) -> dict[str, Any]:
    latest = latest_paper_run(settings)
    stats = paper_statistics(settings)
    running = bool(manager.running if manager is not None else (latest and latest["status"] == "running"))
    return {
        "enabled": bool(settings.papers_enabled),
        "available": bool(papers_available()),
        "running": running,
        "run_id": (manager.run_id if manager is not None and manager.running else (latest["id"] if latest and latest["status"] == "running" else None)),
        "job": latest,
        "latest": latest,
        "run": latest,
        "found": int(latest["found"]) if latest else 0,
        "downloaded": int(latest["downloaded"]) if latest else 0,
        "complete": int(latest["complete"]) if latest else 0,
        "abstract_only": int(latest["abstract_only"]) if latest else 0,
        "duplicates": int(latest["duplicates"]) if latest else 0,
        "errors": int(latest["errors_count"]) if latest else 0,
        "documents_created": int(latest["documents_created"]) if latest else 0,
        "sources": latest["sources"] if latest else {},
        "queries": latest["queries"] if latest else [],
        "statistics": stats,
        "counts": stats,
        "max_results_per_query": settings.papers_max_results_per_query,
        "max_downloads": settings.papers_max_downloads,
        "default_queries": [
            {"name": item["name"], "topic": item["topic"], "language": item["language"]}
            for item in DEFAULT_QUERIES
        ],
    }


def build_report_payload(settings: Settings) -> dict[str, Any]:
    latest = latest_paper_run(settings)
    return {
        "generated_at": now_iso(),
        "latest_run": latest,
        "statistics": paper_statistics(settings),
        "papers": list_papers(settings, limit=500),
        "default_queries": default_queries(),
    }


# ------------------------------------------------------------ recuperación
def _candidate_keys(candidate: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    doi = normalize_doi(candidate.get("doi"))
    pmid = normalize_pmid(candidate.get("pmid"))
    pmcid = normalize_pmcid(candidate.get("pmcid"))
    if doi:
        keys.add(f"doi:{doi}")
    if pmid:
        keys.add(f"pmid:{pmid}")
    if pmcid:
        keys.add(f"pmcid:{pmcid}")
    title_key = re.sub(r"[^a-z0-9]+", "", _strip_accents(candidate.get("title") or "").lower())[:120]
    if title_key:
        keys.add(f"title:{title_key}")
    return keys


def _safe_oa_filename(candidate: dict[str, Any], extension: str) -> str:
    suffix = "." + extension.lstrip(".")
    pmcid = normalize_pmcid(candidate.get("pmcid"))
    if pmcid:
        base = f"oa-{pmcid.lower()}{suffix}"
    else:
        doi = normalize_doi(candidate.get("doi"))
        slug = re.sub(r"[^a-zA-Z0-9]+", "-", doi or candidate.get("title") or "paper").strip("-").lower()
        base = f"oa-{slug[:80]}{suffix}"
    return clean_filename(base)[:180]


class PaperRecovery:
    """Ejecuta una pasada de descubrimiento, descarga y validación."""

    def __init__(
        self,
        settings: Settings,
        client: Any,
        *,
        limiter: RateLimiter | None = None,
        queries: Iterable[dict[str, str]] | None = None,
        sleep_func: Any = asyncio.sleep,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ) -> None:
        self.settings = settings
        self.client = client
        self.sleep = sleep_func
        self.max_attempts = max_attempts
        interval = settings.papers_request_interval_ms / 1000.0
        self.limiter = limiter or RateLimiter(interval, sleep_func=sleep_func)
        self.queries = [dict(item) for item in (queries if queries is not None else DEFAULT_QUERIES)]
        self.max_bytes = int(settings.max_doc_mb) * 1024 * 1024
        self._sources: dict[str, Any] | None = None

    def _bump_source(self, name: str, key: str, amount: int = 1) -> None:
        if self._sources is not None and name in self._sources:
            self._sources[name][key] = int(self._sources[name].get(key) or 0) + amount

    async def _lookup_identifier(
        self, kind: str, value: str
    ) -> dict[str, Any] | None:
        limiter = self.limiter
        if kind == "doi":
            query = f'DOI:"{normalize_doi(value)}"'
        elif kind == "pmid":
            query = f"EXT_ID:{normalize_pmid(value)} AND SRC:MED"
        elif kind == "pmcid":
            pmcid = normalize_pmcid(value)
            query = f"PMCID:{pmcid}"
        else:
            return None
        try:
            search = await search_europepmc(
                self.client,
                query,
                page_size=1,
                max_attempts=self.max_attempts,
                limiter=limiter,
                sleep_func=self.sleep,
            )
        except PapersSourceError:
            self._bump_source("europe_pmc", "searches")
            self._bump_source("europe_pmc", "errors")
            raise
        self._bump_source("europe_pmc", "searches")
        results = search.get("results") or []
        self._bump_source("europe_pmc", "results", len(results))
        return results[0] if results else None

    async def resolve_reference(self, ref: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        kind = str(ref.get("kind") or "")
        value = str(ref.get("value") or "")
        title = str(ref.get("title") or "")
        candidate: dict[str, Any] | None = None
        error = ""
        if kind in {"doi", "pmid", "pmcid"}:
            try:
                candidate = await self._lookup_identifier(kind, value)
            except PapersSourceError as exc:
                error = str(exc)
            if candidate is not None:
                candidate["discovered_via"] = "existing_reference"
                candidate["origin"] = ref.get("origin", "")
                return candidate, ""
            if kind == "doi":
                doi = normalize_doi(value)
                self._bump_source("crossref", "requests")
                try:
                    candidate = await lookup_crossref_metadata(
                        self.client,
                        doi,
                        max_attempts=self.max_attempts,
                        limiter=self.limiter,
                        sleep_func=self.sleep,
                    )
                except Exception:  # noqa: BLE001 - metadatos opcionales
                    self._bump_source("crossref", "errors")
                    candidate = None
                if candidate is not None:
                    candidate["discovered_via"] = "existing_reference"
                    candidate["origin"] = ref.get("origin", "")
                    return candidate, "solo_metadatos_crossref"
                self._bump_source("openalex", "requests")
                try:
                    candidate = await lookup_openalex_metadata(
                        self.client,
                        doi,
                        max_attempts=self.max_attempts,
                        limiter=self.limiter,
                        sleep_func=self.sleep,
                    )
                except Exception:  # noqa: BLE001 - metadatos opcionales
                    self._bump_source("openalex", "errors")
                    candidate = None
                if candidate is not None:
                    candidate["discovered_via"] = "existing_reference"
                    candidate["origin"] = ref.get("origin", "")
                    return candidate, "solo_metadatos_openalex"
            return None, error or "referencia sin resultado en Europe PMC"
        if kind == "url":
            if title:
                try:
                    search = await search_europepmc(
                        self.client,
                        f'TITLE:"{title[:200]}"',
                        page_size=1,
                        max_attempts=self.max_attempts,
                        limiter=self.limiter,
                        sleep_func=self.sleep,
                    )
                except PapersSourceError as exc:
                    self._bump_source("europe_pmc", "searches")
                    self._bump_source("europe_pmc", "errors")
                    return None, str(exc)
                self._bump_source("europe_pmc", "searches")
                results = search.get("results") or []
                self._bump_source("europe_pmc", "results", len(results))
                if results:
                    results[0]["discovered_via"] = "existing_reference"
                    results[0]["origin"] = ref.get("origin", "")
                    return results[0], ""
            return None, "URL sin identificador OA resoluble en Europe PMC; no se descarga contenido arbitrario"
        return None, "tipo de referencia no soportado"

    async def _download_descriptors(
        self, candidate: dict[str, Any]
    ) -> list[dict[str, Any]]:
        descriptors: list[dict[str, Any]] = []
        is_oa = bool(candidate.get("is_oa")) and not candidate.get("metadata_only")
        if not is_oa:
            return descriptors
        pmcid = normalize_pmcid(candidate.get("pmcid"))
        xml_url = _clean(candidate.get("fulltext_xml_url"), 500)
        if xml_url and pmcid:
            # Europe PMC fullTextXML primero (fuente prioritaria). Si el
            # endpoint tarda demasiado, se pasa al XML BioC oficial de PMC OA
            # en lugar de dejar la ejecución bloqueada.
            descriptors.append(
                {
                    "format": "xml",
                    "source": "Europe PMC",
                    "url": xml_url,
                    "timeout": 12.0,
                    "max_attempts": 1,
                }
            )
        if pmcid:
            descriptors.append(
                {
                    "format": "xml",
                    "source": "PMC BioC",
                    "url": BIOC_XML_URL.format(pmcid=pmcid),
                    "timeout": min(25.0, float(self.settings.papers_timeout_seconds)),
                    "max_attempts": self.max_attempts,
                }
            )
        pdf_url = _clean(candidate.get("pdf_url"), 500)
        if pdf_url.startswith("https://europepmc.org/"):
            descriptors.append(
                {
                    "format": "pdf",
                    "source": "Europe PMC PDF",
                    "url": pdf_url,
                    "timeout": 15.0,
                    "max_attempts": 1,
                }
            )
        return descriptors

    async def _process_candidate(
        self,
        run_id: str,
        candidate: dict[str, Any],
        counts: dict[str, int],
        details: dict[str, Any],
        *,
        user_id: int | None,
        download_budget: dict[str, int],
    ) -> str:
        paper_id = ""
        query_name = str(candidate.get("query_name") or "")
        query_text = str(candidate.get("query_text") or "")
        discovered_via = str(candidate.get("discovered_via") or "search")
        with db(self.settings) as conn:
            existing = _find_existing_paper(conn, candidate)
            if existing is not None:
                existing_data = dict(existing)
                if existing_data["status"] in COMPLETE_STATUSES + (
                    "abstract_only",
                    "duplicate",
                    "error",
                ):
                    counts["duplicates"] += 1
                    details["items"].append(
                        {
                            "title": candidate.get("title", ""),
                            "doi": normalize_doi(candidate.get("doi")),
                            "pmcid": normalize_pmcid(candidate.get("pmcid")),
                            "status": "duplicate",
                            "paper_id": existing_data["id"],
                            "document_id": existing_data.get("document_id"),
                            "reason": f"ya registrado como {existing_data['status']}",
                        }
                    )
                    record_paper_attempt(
                        conn,
                        paper_id=existing_data["id"],
                        run_id=run_id,
                        source=candidate.get("source") or "Europe PMC",
                        url=candidate.get("url") or "",
                        action="dedupe",
                        status="duplicate",
                        error=f"paper existente ({existing_data['status']})",
                    )
                    return "duplicate"
                paper_id = existing_data["id"]
                conn.execute(
                    """UPDATE papers SET status = 'discovered', last_error = '',
                              error_code = '', updated_at = ? WHERE id = ?""",
                    (now_iso(), paper_id),
                )
            else:
                existing_document = _find_existing_document(conn, candidate)
                if existing_document is not None:
                    counts["duplicates"] += 1
                    details["items"].append(
                        {
                            "title": candidate.get("title", ""),
                            "doi": normalize_doi(candidate.get("doi")),
                            "pmcid": normalize_pmcid(candidate.get("pmcid")),
                            "status": "duplicate",
                            "document_id": existing_document["id"],
                            "reason": "documento existente con el mismo DOI/PMID/PMCID",
                        }
                    )
                    return "duplicate"
                paper_id = "pap_" + uuid.uuid4().hex[:16]
                _insert_paper_discovered(
                    conn,
                    candidate,
                    paper_id=paper_id,
                    discovered_via=discovered_via,
                    query_name=query_name,
                    query_text=query_text,
                )
        if candidate.get("metadata_only"):
            reason = candidate.get("metadata_reason") or (
                "Solo metadatos: sin texto completo OA verificado; no se marca como completo."
            )
            with db(self.settings) as conn:
                conn.execute(
                    """UPDATE papers SET status = 'abstract_only', attempts = attempts + 1,
                              last_error = ?, error_code = 'metadata_only', updated_at = ?
                       WHERE id = ?""",
                    (reason[:1000], now_iso(), paper_id),
                )
                record_paper_attempt(
                    conn,
                    paper_id=paper_id,
                    run_id=run_id,
                    source=candidate.get("source") or "",
                    url=candidate.get("url") or "",
                    action="metadata",
                    status="abstract_only",
                    error=reason,
                )
            counts["abstract_only"] += 1
            details["items"].append(
                {
                    "title": candidate.get("title", ""),
                    "doi": normalize_doi(candidate.get("doi")),
                    "pmcid": normalize_pmcid(candidate.get("pmcid")),
                    "status": "abstract_only",
                    "paper_id": paper_id,
                    "reason": reason,
                    "license": candidate.get("license", ""),
                }
            )
            return "abstract_only"
        descriptors = await self._download_descriptors(candidate)
        if not descriptors:
            reason = (
                "Solo abstract disponible: sin texto completo OA verificable en "
                "Europe PMC/PMC; no se descargó ni se guardó como documento completo."
            )
            with db(self.settings) as conn:
                conn.execute(
                    """UPDATE papers SET status = 'abstract_only', attempts = attempts + 1,
                              last_error = ?, error_code = 'not_open_access', updated_at = ?
                       WHERE id = ?""",
                    (reason[:1000], now_iso(), paper_id),
                )
                record_paper_attempt(
                    conn,
                    paper_id=paper_id,
                    run_id=run_id,
                    source=candidate.get("source") or "",
                    url=candidate.get("url") or "",
                    action="metadata",
                    status="abstract_only",
                    error=reason,
                )
            counts["abstract_only"] += 1
            details["items"].append(
                {
                    "title": candidate.get("title", ""),
                    "doi": normalize_doi(candidate.get("doi")),
                    "pmcid": normalize_pmcid(candidate.get("pmcid")),
                    "status": "abstract_only",
                    "paper_id": paper_id,
                    "reason": reason,
                    "license": candidate.get("license", ""),
                }
            )
            return "abstract_only"
        if download_budget["remaining"] <= 0:
            details["skipped_by_download_limit"] = int(
                details.get("skipped_by_download_limit") or 0
            ) + 1
            details["items"].append(
                {
                    "title": candidate.get("title", ""),
                    "doi": normalize_doi(candidate.get("doi")),
                    "pmcid": normalize_pmcid(candidate.get("pmcid")),
                    "status": "skipped",
                    "paper_id": paper_id,
                    "reason": "límite de descargas de esta ejecución alcanzado",
                }
            )
            return "skipped"

        download_budget["remaining"] -= 1
        with db(self.settings) as conn:
            conn.execute(
                """UPDATE papers SET status = 'downloading', attempts = attempts + 1,
                          last_error = '', error_code = '', updated_at = ? WHERE id = ?""",
                (now_iso(), paper_id),
            )
        artifact: tuple[str, bytes, dict[str, Any], str, str] | None = None
        failures: list[tuple[str, str, str]] = []  # (code, message, source)
        last_http_error = ""
        for descriptor in descriptors:
            url = descriptor["url"]
            format_hint = descriptor["format"]
            source_name = descriptor["source"]
            await self.limiter.wait()
            response, attempts = await request_with_retries(
                self.client,
                url,
                max_attempts=int(descriptor.get("max_attempts") or self.max_attempts),
                timeout=descriptor.get("timeout"),
                sleep_func=self.sleep,
            )
            http_status = int(response.status_code) if response is not None else None
            if response is None or response.status_code >= 400:
                error = (
                    f"HTTP {http_status}" if response is not None else "sin respuesta"
                )
                last_http_error = error
                with db(self.settings) as conn:
                    for attempt in attempts:
                        record_paper_attempt(
                            conn,
                            paper_id=paper_id,
                            run_id=run_id,
                            source=source_name,
                            url=url,
                            action="download",
                            status="error" if not attempt.get("retry_after") else "retry",
                            http_status=attempt.get("status"),
                            error=attempt.get("error") or error,
                        )
                continue
            data = response.content or b""
            with db(self.settings) as conn:
                for attempt in attempts:
                    record_paper_attempt(
                        conn,
                        paper_id=paper_id,
                        run_id=run_id,
                        source=source_name,
                        url=url,
                        action="download",
                        status="ok" if attempt is attempts[-1] else "retry",
                        http_status=attempt.get("status"),
                        error=attempt.get("error") or "",
                        size=len(data) if attempt is attempts[-1] else 0,
                    )
            try:
                detected_format, validation = validate_artifact(
                    data, candidate, max_bytes=self.max_bytes
                )
                if format_hint and detected_format != format_hint:
                    # El formato real detectado por contenido manda, pero se
                    # registra la diferencia sin descartar un XML/PDF válido.
                    validation["format_hint"] = format_hint
            except PaperValidationError as exc:
                failures.append((exc.code, str(exc), source_name))
                with db(self.settings) as conn:
                    record_paper_attempt(
                        conn,
                        paper_id=paper_id,
                        run_id=run_id,
                        source=source_name,
                        url=url,
                        action="validate",
                        status="error",
                        http_status=http_status,
                        error=f"{exc.code}: {exc}",
                        size=len(data),
                        sha256=_hash_bytes(data),
                    )
                continue
            artifact = (detected_format, data, validation, source_name, url)
            break
        if artifact is None:
            only_abstract = bool(failures) and all(code == "abstract_only" for code, _, _ in failures)
            reason = failures[-1][1] if failures else (
                last_http_error or "No se pudo descargar el texto completo OA."
            )
            code = "abstract_only" if only_abstract else (failures[-1][0] if failures else "download_failed")
            status_value = "abstract_only" if only_abstract else "error"
            with db(self.settings) as conn:
                conn.execute(
                    """UPDATE papers SET status = ?, last_error = ?, error_code = ?,
                              updated_at = ? WHERE id = ?""",
                    (status_value, reason[:1000], code[:80], now_iso(), paper_id),
                )
                if not failures:
                    record_paper_attempt(
                        conn,
                        paper_id=paper_id,
                        run_id=run_id,
                        source="Europe PMC",
                        url=", ".join(item["url"] for item in descriptors),
                        action="download",
                        status="error",
                        error=reason,
                    )
            if only_abstract:
                counts["abstract_only"] += 1
            else:
                counts["errors_count"] += 1
            details["items"].append(
                {
                    "title": candidate.get("title", ""),
                    "doi": normalize_doi(candidate.get("doi")),
                    "pmcid": normalize_pmcid(candidate.get("pmcid")),
                    "status": status_value,
                    "paper_id": paper_id,
                    "error": reason,
                    "license": candidate.get("license", ""),
                }
            )
            return status_value

        detected_format, data, validation, source_name, url = artifact
        counts["downloaded"] += 1
        self._bump_source("europe_pmc", "downloads")
        if source_name == "PMC BioC":
            self._bump_source("pmc_oa", "bioc_xml")
        else:
            self._bump_source(
                "pmc_oa", "fulltext_xml" if detected_format == "xml" else "pdf"
            )
        sha256 = _hash_bytes(data)
        with db(self.settings) as conn:
            existing_doc = conn.execute(
                "SELECT id FROM documents WHERE sha256 = ? LIMIT 1", (sha256,)
            ).fetchone()
            if existing_doc is not None:
                counts["duplicates"] += 1
                conn.execute(
                    """UPDATE papers SET status = 'duplicate', sha256 = ?, size = ?,
                              content_type = ?, last_error = ?, error_code = 'sha256_duplicate',
                              document_id = ?, updated_at = ? WHERE id = ?""",
                    (
                        sha256,
                        len(data),
                        "application/xml" if detected_format == "xml" else "application/pdf",
                        "Archivo idéntico ya presente en Documentos (SHA-256 duplicado).",
                        existing_doc["id"],
                        now_iso(),
                        paper_id,
                    ),
                )
                record_paper_attempt(
                    conn,
                    paper_id=paper_id,
                    run_id=run_id,
                    source=source_name,
                    url=url,
                    action="dedupe",
                    status="duplicate",
                    error="SHA-256 ya existente en documents",
                    size=len(data),
                    sha256=sha256,
                )
                details["items"].append(
                    {
                        "title": candidate.get("title", ""),
                        "doi": normalize_doi(candidate.get("doi")),
                        "pmcid": normalize_pmcid(candidate.get("pmcid")),
                        "status": "duplicate",
                        "paper_id": paper_id,
                        "document_id": existing_doc["id"],
                        "reason": "SHA-256 duplicado",
                    }
                )
                return "duplicate"

        license_value = _clean(
            validation.get("license") or candidate.get("license"), 300
        )
        doi_value = normalize_doi(validation.get("doi") or candidate.get("doi"))
        pmid_value = normalize_pmid(validation.get("pmid") or candidate.get("pmid"))
        pmcid_value = normalize_pmcid(validation.get("pmcid") or candidate.get("pmcid"))
        filename = _safe_oa_filename(
            {**candidate, "pmcid": pmcid_value, "doi": doi_value}, detected_format
        )
        stored = None
        try:
            stored = save_bytes(self.settings, filename, data)
            # Verifica con el lector existente que el texto es legible antes de
            # enlazarlo a Documentos y a la cola de evidencia.
            try:
                extracted = read_document_text(
                    path_for(self.settings, stored.storage_name), filename
                )
            except EvidenceError as exc:
                delete_stored(self.settings, stored.storage_name)
                raise PaperValidationError(str(exc), code="unreadable") from exc
            with db(self.settings) as conn:
                admin_row = None
                if user_id is None:
                    admin_row = conn.execute(
                        "SELECT id FROM users WHERE role = 'admin' AND active = 1 ORDER BY id LIMIT 1"
                    ).fetchone()
                    if admin_row is None:
                        raise PapersError(
                            "No hay un administrador activo para asociar el documento recuperado."
                        )
                uploader_id = int(user_id if user_id is not None else admin_row["id"])
                document_id = "doc_" + uuid.uuid4().hex[:16]
                stamp = now_iso()
                topic_value = _clean(
                    candidate.get("query_topic")
                    or candidate.get("topic")
                    or candidate.get("query_name")
                    or "Papers open access",
                    160,
                )
                notes = (
                    "Recuperado automáticamente de fuente open access oficial "
                    f"({source_name}). Licencia: {license_value or 'no declarada'}. "
                    f"URL: {url}. DOI: {doi_value or 'no disponible'}. "
                    f"PMID: {pmid_value or 'no disponible'}. "
                    f"PMCID: {pmcid_value or 'no disponible'}. "
                    f"Consulta: {query_name or discovered_via}. "
                    "Verificar calidad y pertinencia antes de citar; no entrena el "
                    "modelo por sí solo."
                )[:2000]
                conn.execute(
                    """INSERT INTO documents
                       (id, title, authors, year, territory, topic, filename,
                        content_type, size, sha256, storage_name, notes,
                        uploaded_by, created_at, source, source_url, license, doi,
                        pmid, pmcid)
                       VALUES (?, ?, ?, ?, 'TODOS', ?, ?, ?, ?, ?, ?, ?, ?, ?,
                               ?, ?, ?, ?, ?, ?)""",
                    (
                        document_id,
                        _clean(validation.get("title") or candidate.get("title"), 200)
                        or filename,
                        _clean(candidate.get("authors"), 300),
                        candidate.get("year"),
                        topic_value,
                        filename,
                        stored.content_type
                        if detected_format == "xml"
                        else "application/pdf",
                        stored.size,
                        stored.sha256,
                        stored.storage_name,
                        notes,
                        uploader_id,
                        stamp,
                        _clean(candidate.get("source") or source_name, 120),
                        url,
                        license_value,
                        doi_value,
                        pmid_value,
                        pmcid_value,
                    ),
                )
                queue_document_conn(conn, document_id)
                conn.execute(
                    """UPDATE papers
                       SET status = 'downloaded', last_error = '', error_code = '',
                           content_type = ?, size = ?, sha256 = ?, filename = ?,
                           license = ?, document_id = ?, downloaded_at = ?,
                           updated_at = ?, fulltext_url = ?,
                           external_id = CASE WHEN external_id = '' THEN ? ELSE external_id END,
                           doi = CASE WHEN doi = '' THEN ? ELSE doi END,
                           pmid = CASE WHEN pmid = '' THEN ? ELSE pmid END,
                           pmcid = CASE WHEN pmcid = '' THEN ? ELSE pmcid END
                       WHERE id = ?""",
                    (
                        "application/xml" if detected_format == "xml" else "application/pdf",
                        stored.size,
                        stored.sha256,
                        filename,
                        license_value,
                        document_id,
                        stamp,
                        stamp,
                        url,
                        candidate.get("external_id", ""),
                        doi_value,
                        pmid_value,
                        pmcid_value,
                        paper_id,
                    ),
                )
                record_paper_attempt(
                    conn,
                    paper_id=paper_id,
                    run_id=run_id,
                    source=source_name,
                    url=url,
                    action="save",
                    status="ok",
                    http_status=200,
                    size=stored.size,
                    sha256=stored.sha256,
                )
        except PaperValidationError as exc:
            if stored is not None:
                delete_stored(self.settings, stored.storage_name)
            with db(self.settings) as conn:
                conn.execute(
                    """UPDATE papers SET status = 'error', last_error = ?,
                              error_code = ?, updated_at = ? WHERE id = ?""",
                    (str(exc)[:1000], exc.code[:80], now_iso(), paper_id),
                )
                record_paper_attempt(
                    conn,
                    paper_id=paper_id,
                    run_id=run_id,
                    source=source_name,
                    url=url,
                    action="validate",
                    status="error",
                    error=f"{exc.code}: {exc}",
                )
            counts["errors_count"] += 1
            details["items"].append(
                {
                    "title": candidate.get("title", ""),
                    "doi": doi_value,
                    "pmcid": pmcid_value,
                    "status": "error",
                    "paper_id": paper_id,
                    "error": str(exc),
                }
            )
            return "error"
        except Exception:
            if stored is not None:
                delete_stored(self.settings, stored.storage_name)
            raise
        counts["complete"] += 1
        counts["documents_created"] += 1
        details["items"].append(
            {
                "title": _clean(
                    validation.get("title") or candidate.get("title"), 500
                ),
                "doi": doi_value,
                "pmid": pmid_value,
                "pmcid": pmcid_value,
                "status": "downloaded",
                "paper_id": paper_id,
                "document_id": document_id,
                "source": source_name,
                "url": url,
                "license": license_value,
                "content_type": "application/xml"
                if detected_format == "xml"
                else "application/pdf",
                "size": stored.size,
                "sha256": stored.sha256,
                "text_chars": int(validation.get("text_chars") or 0),
            }
        )
        return "downloaded"

    async def run(
        self,
        run_id: str,
        *,
        user_id: int | None,
        ip: str = "",
        trigger: str = "manual",
    ) -> dict[str, Any]:
        counts = {
            "found": 0,
            "downloaded": 0,
            "complete": 0,
            "abstract_only": 0,
            "duplicates": 0,
            "errors_count": 0,
            "documents_created": 0,
        }
        sources: dict[str, Any] = {
            "europe_pmc": {"searches": 0, "results": 0, "downloads": 0, "errors": 0},
            "pmc_oa": {"fulltext_xml": 0, "bioc_xml": 0, "pdf": 0},
            "crossref": {"requests": 0, "errors": 0},
            "openalex": {"requests": 0, "errors": 0},
        }
        details: dict[str, Any] = {
            "items": [],
            "source_errors": [],
            "existing_references": {"found": 0, "resolved": 0, "skipped": 0, "items": []},
            "download_limit": self.settings.papers_max_downloads,
            "max_results_per_query": self.settings.papers_max_results_per_query,
        }
        query_results: list[dict[str, Any]] = []
        candidates: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        download_budget = {"remaining": int(self.settings.papers_max_downloads)}
        document_ids: list[str] = []
        status_value = "ok"
        message = ""
        self._sources = sources
        try:
            # 1) Referencias ya existentes en documentos/findings.
            refs = existing_references(self.settings)
            details["existing_references"]["found"] = len(refs)
            for ref in refs[:MAX_REFERENCE_LOOKUPS]:
                try:
                    candidate, note = await self.resolve_reference(ref)
                except PapersSourceError as exc:
                    candidate, note = None, str(exc)
                if candidate is None:
                    details["existing_references"]["items"].append(
                        {
                            "kind": ref.get("kind"),
                            "value": ref.get("value"),
                            "origin": ref.get("origin"),
                            "status": "unresolved",
                            "reason": note,
                        }
                    )
                    if "Europe PMC" in note or "HTTP" in note:
                        details["source_errors"].append(
                            {"source": "existing_reference", "error": note}
                        )
                    continue
                keys = _candidate_keys(candidate)
                if keys & seen_keys:
                    counts["duplicates"] += 1
                    continue
                seen_keys.update(keys)
                candidate["discovered_via"] = "existing_reference"
                candidate["query_name"] = (
                    f"referencia:{ref.get('origin', '')}"[:120]
                )
                candidate["query_text"] = f"{ref.get('kind')}:{ref.get('value')}"[:1000]
                candidate["query_topic"] = "Referencia existente en biblioteca/hallazgos"
                candidates.append(candidate)
                counts["found"] += 1
                details["existing_references"]["resolved"] += 1
                details["existing_references"]["items"].append(
                    {
                        "kind": ref.get("kind"),
                        "value": ref.get("value"),
                        "origin": ref.get("origin"),
                        "status": "resolved",
                        "title": candidate.get("title", ""),
                        "doi": normalize_doi(candidate.get("doi")),
                        "pmcid": normalize_pmcid(candidate.get("pmcid")),
                        "note": note,
                    }
                )
            if len(refs) > MAX_REFERENCE_LOOKUPS:
                details["existing_references"]["skipped"] = len(refs) - MAX_REFERENCE_LOOKUPS

            # 2) Búsquedas por temas reales (español/inglés) en Europe PMC.
            for query_item in self.queries:
                name = str(query_item.get("name") or "consulta")
                query_text = str(query_item.get("query") or "").strip()
                if not query_text:
                    continue
                entry: dict[str, Any] = {
                    "name": name,
                    "topic": query_item.get("topic", ""),
                    "language": query_item.get("language", "es/en"),
                    "query": query_text,
                    "hit_count": 0,
                    "returned": 0,
                    "results": [],
                    "error": "",
                }
                try:
                    search = await search_europepmc(
                        self.client,
                        query_text,
                        page_size=self.settings.papers_max_results_per_query,
                        max_attempts=self.max_attempts,
                        limiter=self.limiter,
                        sleep_func=self.sleep,
                    )
                except PapersSourceError as exc:
                    entry["error"] = str(exc)
                    sources["europe_pmc"]["errors"] += 1
                    sources["europe_pmc"]["searches"] += 1
                    details["source_errors"].append(
                        {"source": "Europe PMC", "query": name, "error": str(exc)}
                    )
                    counts["errors_count"] += 1
                    query_results.append(entry)
                    continue
                sources["europe_pmc"]["searches"] += 1
                results = search.get("results") or []
                sources["europe_pmc"]["results"] += len(results)
                entry["hit_count"] = int(search.get("hit_count") or 0)
                entry["returned"] = len(results)
                for result in results:
                    brief = {
                        "title": result.get("title", ""),
                        "doi": normalize_doi(result.get("doi")),
                        "pmid": normalize_pmid(result.get("pmid")),
                        "pmcid": normalize_pmcid(result.get("pmcid")),
                        "year": result.get("year"),
                        "journal": result.get("journal", ""),
                        "source": "Europe PMC",
                        "is_oa": bool(result.get("is_oa")),
                        "license": result.get("license", ""),
                    }
                    entry["results"].append(brief)
                    keys = _candidate_keys(result)
                    if keys & seen_keys:
                        counts["duplicates"] += 1
                        continue
                    seen_keys.update(keys)
                    result["discovered_via"] = "search"
                    result["query_name"] = name
                    result["query_text"] = query_text
                    result["query_topic"] = query_item.get("topic", "") or name
                    candidates.append(result)
                    counts["found"] += 1
                query_results.append(entry)
                update_paper_run_progress(
                    self.settings, run_id, {**counts, "found": max(counts["found"], 0)}
                )

            # 3) Descarga/validación/deduplicación de candidatos únicos.
            for candidate in candidates:
                outcome = await self._process_candidate(
                    run_id,
                    candidate,
                    counts,
                    details,
                    user_id=user_id,
                    download_budget=download_budget,
                )
                if outcome == "downloaded":
                    for item in reversed(details["items"]):
                        if item.get("paper_id") and item.get("status") == "downloaded" and item.get("document_id"):
                            doc_id = item.get("document_id")
                            if doc_id not in document_ids:
                                document_ids.append(doc_id)
                            break
                update_paper_run_progress(self.settings, run_id, counts)
            details["skipped_by_download_limit"] = int(
                details.get("skipped_by_download_limit") or 0
            )
        except asyncio.CancelledError:
            status_value = "error"
            message = "Recuperación cancelada por apagado del servicio."
            raise
        except Exception as exc:  # noqa: BLE001
            status_value = "error"
            message = f"Error inesperado en la recuperación: {type(exc).__name__}."
            log.exception("La recuperación de papers falló")
        finally:
            if not message:
                if status_value == "ok" and query_results and all(
                    item.get("error") for item in query_results
                ) and counts["found"] == 0:
                    status_value = "error"
                    message = "Todas las consultas a Europe PMC fallaron."
                else:
                    message = (
                        f"{counts['found']} encontrado(s), {counts['downloaded']} descargado(s), "
                        f"{counts['complete']} completo(s) guardado(s) en Documentos, "
                        f"{counts['abstract_only']} solo abstract, "
                        f"{counts['duplicates']} duplicado(s), "
                        f"{counts['errors_count']} error(es)."
                    )
            try:
                finish_paper_run(
                    self.settings,
                    run_id,
                    status_value,
                    counts=counts,
                    queries=query_results,
                    sources=sources,
                    details=details,
                    message=message,
                )
            except Exception:  # noqa: BLE001
                log.exception("No se pudo cerrar la ejecución de papers %s", run_id)
        return {
            "run_id": run_id,
            "status": status_value,
            "counts": counts,
            "sources": sources,
            "details": details,
            "document_ids": document_ids,
            "message": message,
        }


# ----------------------------------------------------------------- manager
class PapersManager:
    """Ejecuta la recuperación en segundo plano sin bloquear ni solaparse."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.evidence_manager: Any = None
        self._task: asyncio.Task[Any] | None = None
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
        if not self.settings.papers_enabled or not papers_available():
            raise PapersUnavailableError(
                "La recuperación de papers OA está desactivada o falta httpx en el servidor."
            )
        if self._running:
            raise PapersBusyError("Ya hay una recuperación de papers OA en curso.")
        with db(self.settings) as conn:
            stale = conn.execute(
                "SELECT id FROM paper_runs WHERE status = 'running' LIMIT 1"
            ).fetchone()
            if stale is not None:
                raise PapersBusyError(
                    "Ya hay una recuperación de papers OA en curso."
                )
        run_id = create_paper_run(
            self.settings, trigger=trigger, created_by=user_id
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
        document_ids: list[str] = []
        client = None
        try:
            client = _make_client(self.settings)
            recovery = PaperRecovery(
                self.settings,
                client,
                queries=default_queries(),
            )
            result = await recovery.run(
                run_id, user_id=user_id, ip=ip, trigger=trigger
            )
            document_ids = list(result.get("document_ids") or [])
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("Error inesperado en el manager de papers")
            current = get_paper_run(self.settings, run_id)
            if current and current["status"] == "running":
                try:
                    finish_paper_run(
                        self.settings,
                        run_id,
                        "error",
                        counts={},
                        queries=[],
                        sources={},
                        details={"fatal_error": type(exc).__name__},
                        message=f"Error inesperado: {type(exc).__name__}.",
                    )
                except Exception:  # noqa: BLE001
                    log.exception("No se pudo cerrar la ejecución fallida %s", run_id)
        finally:
            if client is not None:
                with suppress(Exception):
                    await client.aclose()
            self._running = False
            self._run_id = None
        # Al terminar, los documentos completos ya están en cola de evidencia.
        # Si hay clave NVIDIA y el manager de evidencia está libre, se dispara
        # la extracción existente sin bloquear ni solaparse.
        if (
            document_ids
            and self.settings.evidence_autorun
            and self.settings.nvidia_api_key
            and self.evidence_manager is not None
            and not getattr(self.evidence_manager, "running", False)
        ):
            try:
                self.evidence_manager.start(
                    trigger="upload",
                    user_id=user_id,
                    ip=ip,
                    document_ids=document_ids,
                )
            except Exception:  # noqa: BLE001 - la cola/scheduler lo recogerá después
                log.info("No se pudo disparar la extracción de evidencia tras papers")

    async def shutdown(self) -> None:
        task = self._task
        if task is not None and not task.done():
            task.cancel()
        if task is not None:
            with suppress(asyncio.CancelledError):
                await task
