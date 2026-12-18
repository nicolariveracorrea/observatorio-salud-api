# Backend del Observatorio de Salud Territorial

API y panel administrativo para centralizar los datos, los documentos de vigilancia y el estado del modelo del Observatorio. Incluye un **conector real y autónomo de SENAMHI** (Fase 2A, v27: datos públicos oficiales de temperatura, calidad del aire y red meteorológica SEA, sin login ni bypass), un radar de evidencia que busca publicaciones y noticias de forma autónoma, las resume para revisión humana y no altera el modelo predictivo. También incluye un **pipeline de evidencia documental** que extrae registros estructurados de PDF/DOCX/TXT con NVIDIA, se ejecuta en lote y en segundo plano sobre todos los documentos pendientes (con auto-run configurable y estado por documento). Al terminar cada extracción puede aplicar **auto-aprobación autónoma con reglas deterministas y auditables** (`OBS_EVIDENCE_AUTO_APPROVE=1`; confianza ≥ `OBS_EVIDENCE_AUTO_APPROVE_MIN_CONFIDENCE`, departamento peruano, año 2014–2025, campos completos y dirección válida) y el resto queda pendiente con el motivo; la revisión, edición, rechazo y aprobación en bloque humanas siguen disponibles. Solo si se habilita, la evidencia aprobada puede aportar un feature al reentrenamiento. El **reentrenamiento automático con el panel estructurado versionado** genera versiones candidatas con validación temporal y una **promoción automática con guardrails** de la ficha activa del backend/PWA. Está pensado para que el equipo de la doctora pueda cargar información desde un navegador, con usuarios y roles, sin depender de una carpeta local.

> **Principio de honestidad:** un paper crudo **nunca es una fila del modelo**. La extracción documental es automática y puede equivocarse; la auto-aprobación **no es aprobación a ciegas**: solo pasa a `aprobado` un registro que cumple **todas** las reglas deterministas, registra `auto_approved=1`, `auto_rule`, revisión/fecha y auditoría `evidence.auto_approve` con `user_id=NULL`, y puede revisarse o rechazarse después. Solo los registros **aprobados** (manual o auto-aprobados por regla) pueden alimentar el feature opcional `evidence_score`, y solo si `OBS_MODEL_EVIDENCE=1` y se cumplen los umbrales de cobertura (≥20 registros y ≥10 territorios; no se rebajan). Los datasets cargados **no cambian automáticamente** el dashboard público. Cada corrida del modelo es un **candidato**. La promoción automática solo reemplaza la **ficha activa del backend/PWA** si no degrada la persistencia y mejora el mejor AUC ambiental; el **dashboard estático y el índice no se regeneran solos**. El bot de evidencia solo busca, resume y guarda hallazgos para revisión.

## Qué incluye

- FastAPI + SQLite, sin ORM, con panel web integrado en `/`.
- Login con sesiones Bearer, contraseñas PBKDF2-HMAC-SHA256 y rate limit.
- Roles `admin`, `analista` y `lector`.
- Carga de datasets CSV/XLSX con validación por fila y detección de duplicados.
- Carga y descarga de documentos (PDF, DOCX, TXT, CSV e imágenes) con metadatos.
- Recuperación real y verificable de papers open access desde fuentes oficiales (**Europe PMC REST**, XML de PMC OA/BioC; **Crossref/OpenAlex** solo metadatos) con `POST /api/papers/recover` en segundo plano, deduplicación, SHA-256, procedencia/licencia y cola automática para extracción de evidencia (`app/papers.py`). Solo guarda textos completos OA validados; nunca paywalls ni abstracts como completos.
- **Conector SENAMHI real y autónomo (Fase 2A, v27):** `app/senamhi.py` consulta solo endpoints públicos oficiales de `www.senamhi.gob.pe` (temperatura nacional actual, mapa/medias diarias de calidad del aire de Lima y red meteorológica SEA Lima), sin login, paywalls, captchas ni descarga de imágenes. Normaliza y deduplica observaciones, conserva crudo comprimido con SHA-256, agrega por estación y departamento con cobertura/flags de incompleto y corre en segundo plano con auto-run (`OBS_SENAMHI_AUTORUN=1`, cada 60 min) sin depender del navegador. Expone `/api/senamhi/sync`, `/api/senamhi/status`, `/api/senamhi/runs`, `/api/senamhi/observations`, `/api/senamhi/monthly`, `/api/sources/status` y alias `/api/sources/sync`. La página **Fuentes** del panel administrativo y la sección **Fuentes** de la PWA muestran estado real, cobertura, variables, errores, historial y vista previa; el botón de sincronización es solo admin/analista. No modifica datasets base, umbrales 20/10, índice, evidencia ni modelo.
- Extracción de evidencia estructurada desde PDF/DOCX/TXT/MD/CSV/XML JATS-BioC con NVIDIA, individual o en lote en segundo plano (`POST /api/evidence/extract-all`), con auto-run (`OBS_EVIDENCE_AUTORUN`), estado/errores por documento y deduplicación.
- Auto-aprobación autónoma por reglas deterministas (`OBS_EVIDENCE_AUTO_APPROVE=1`, umbral de confianza configurable por defecto 80), con motivo registrado para los pendientes, flag `auto_approved`/`auto_rule`, auditoría `evidence.auto_approve` sin usuario y revisión/rechazo/edición humana posterior. Aprobación en bloque con confirmación explícita (`POST /api/evidence/approve-bulk`), auditoría y exportación CSV de lo aprobado.
- Feature opcional `evidence_score` para el reentrenamiento, construido solo con evidencia aprobada y sujeto a umbrales de cobertura (`OBS_MODEL_EVIDENCE=1`, ≥20 registros aprobados y ≥10 territorios). La UI de Modelo/Evidencia muestra el progreso actual y cuánto falta para los umbrales.
- Estado del modelo leído desde `13_Auditoria_Predictiva/resultados/resumen.json`, con copia de respaldo versionada.
- Reentrenamiento automático cada 24 h (configurable) y botón manual para administradores; versiones candidatas con AUC, F1, R², MAE y artefacto `.joblib`, con promoción automática de la ficha activa bajo guardrails.
- Radar de evidencia: PubMed y Google News, resumen automático con NVIDIA, autoguardado de cada hallazgo en Documentos y revisión humana.
- Auditoría de accesos y cambios.
- Tests de API con `pytest` y `TestClient`.

## Lo que todavía no hace

- No regenera el dashboard estático ni el índice público a partir de la ficha activa promovida. La promoción automática actualiza el backend y la PWA, no los productos publicados.
- No usa el modelo ambiental como alerta temprana: su AUC sigue por debajo de la persistencia y su R² es negativo.
- No incorpora automáticamente los datasets publicados al HTML del dashboard.
- No usa papers crudos como variables del modelo ni los indexa. La evidencia aprobada solo puede aportar `evidence_score` si `OBS_MODEL_EVIDENCE=1` y hay al menos 20 registros aprobados en 10 territorios; si no, la corrida sigue sin ese feature.
- El conector SENAMHI no tiene cobertura nacional de calidad del aire (solo 10 estaciones de Lima Metropolitana) ni precipitación actual nacional (`lluv_esta=null`; la precipitación horaria disponible es de 5 estaciones de la red SEA Lima y 10 días móviles). Falta Callao (07) en la red de temperatura consultada; las estaciones SIN datos no se rellenan con 0. El histórico persistente depende del disco; en Render free el disco es efímero y el servicio se duerme.
- La recuperación de papers OA solo usa fuentes oficiales abiertas y no intenta acceder a paywalls ni a contenido restringido; no ejecuta revisión sistemática ni validación metodológica automática. Las URLs arbitrarias de documentos/hallazgos no se descargan: se resuelven por identificadores o título en fuentes oficiales.
- No convierte la extracción automática ni la auto-aprobación por reglas en una revisión sistemática ni valida la calidad metodológica. La auto-aprobación es un filtro determinista auditable y revisable, no una aprobación a ciegas ni una garantía de validez; la revisión humana posterior sigue disponible y recomendada.
- No hace OCR: un PDF escaneado sin capa de texto devuelve un error claro y no se inventan datos.
- No tiene recuperación de contraseña por correo ni MFA.
- En el plan gratuito de Render, SQLite, los artefactos y los archivos son efímeros y el servicio se duerme.

Para que una versión promovida llegue al dashboard público hay que regenerar el HTML de forma deliberada con el panel correspondiente y revisar el resultado. La promoción automática se limita a la ficha activa del backend/PWA para no presentar un modelo no revisado en los productos publicados.

## Estructura

```text
14_Backend/
├── app/
│   ├── config.py       Configuración por variables de entorno
│   ├── db.py           Esquema SQLite, sesiones y auditoría
│   ├── security.py     Hash de contraseñas y tokens
│   ├── ingest.py       Validación de CSV/XLSX
│   ├── bot.py          Radar de evidencia (PubMed, noticias y resumen IA)
│   ├── papers.py       Recuperación OA oficial (Europe PMC/PMC), validación y dedupe
│   ├── senamhi.py      Conector SENAMHI público: parseo, normalización, agregados y auto-run
│   ├── evidence.py     Extracción documental, revisión, CSV y feature de evidencia
│   ├── training.py     Reentrenamiento, guardrails y promoción de la ficha activa
│   ├── training/data/  Panel versionado y resumen base del modelo
│   ├── storage.py      Guardado seguro de archivos
│   ├── main.py         API FastAPI
│   └── static/         Panel administrativo (HTML/CSS/JS)
├── tests/
├── requirements.txt
├── requirements-dev.txt
├── run.sh
├── Dockerfile
├── render.yaml
└── .env.example
```

## Arranque local

Requiere Python 3.11 o superior.

```bash
cd 14_Backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Edita .env: contraseña del admin y, si usarás el radar, OBS_NVIDIA_API_KEY.
./run.sh
```

Abre `http://127.0.0.1:8010`.

`config.py` carga `.env` automáticamente al importar si `python-dotenv` está instalado. También puedes exportar las variables en la shell; el entorno tiene prioridad sobre el archivo. No subas `.env` al repositorio.

Si no defines `OBS_ADMIN_PASSWORD`, el backend genera una contraseña inicial y la escribe en `data/admin_inicial.txt` con permisos restringidos. Bórrala después del primer acceso.

## Roles

| Rol | Puede |
|---|---|
| `lector` | Ver resumen, datasets, documentos, evidencia aprobada/pendiente, modelo, radar (solo lectura) y su propia cuenta. |
| `analista` | Además, subir datasets y documentos, extraer evidencia, aprobar/rechazar/editar registros, ejecutar el radar y guardar/descartar hallazgos. |
| `admin` | Además, publicar/eliminar datasets, eliminar documentos, gestionar usuarios y ver auditoría. |

El primer usuario se crea como `admin`. Los usuarios nuevos se crean desde **Usuarios** en el panel.

## API principal

| Método | Ruta | Rol | Uso |
|---|---|---|---|
| GET | `/api/health` | público | Estado del servicio. |
| POST | `/api/auth/login` | público | Login; devuelve token Bearer. |
| GET | `/api/auth/me` | autenticado | Usuario actual. |
| POST | `/api/auth/logout` | autenticado | Cierra la sesión. |
| POST | `/api/auth/change-password` | autenticado | Cambia la contraseña e invalida sesiones. |
| GET | `/api/meta` | autenticado | Indicadores y departamentos. |
| GET | `/api/stats` | autenticado | Conteos y estado del modelo. |
| GET/POST | `/api/datasets` | lectura / analista | Lista o sube datasets. |
| GET | `/api/datasets/{id}` | autenticado | Detalle, errores y observaciones. |
| POST | `/api/datasets/{id}/publish` | admin | Marca el dataset como publicado. |
| DELETE | `/api/datasets/{id}` | admin | Elimina dataset y observaciones. |
| GET | `/api/documents` | autenticado | Lista y busca documentos. |
| POST | `/api/documents` | analista | Sube un documento. |
| GET | `/api/documents/{id}/download` | autenticado | Descarga el archivo. |
| DELETE | `/api/documents/{id}` | admin | Elimina el documento. |
| POST | `/api/papers/recover` | analista | Inicia en segundo plano la recuperación de papers OA oficiales (Europe PMC REST/PMC OA; metadatos Crossref/OpenAlex) y devuelve `202` con `run_id`; `409` si ya hay una recuperación en curso; `503` si está desactivada o falta `httpx`. Audita `papers.recover`. |
| GET | `/api/papers/status` | autenticado | Estado del job actual/último: encontrados, descargados, completos, solo abstract, duplicados, errores, fuentes, consultas y totales reales. |
| GET | `/api/papers/statistics` | autenticado | Totales reales por fuente y estado en `papers`, documentos enlazados, bytes e intentos. |
| GET | `/api/papers/report` | autenticado | Reporte JSON con última ejecución, consultas/resultados, estadísticas y papers; `?format=csv` exporta CSV UTF-8. |
| POST | `/api/senamhi/sync` | analista | Lanza la sincronización SENAMHI real en segundo plano (`202` con `run_id`; `409` si ya corre; `503` si está desactivada o falta `httpx`); audita `senamhi.sync`. |
| GET | `/api/senamhi/status` | autenticado | Estado real: enabled/available/running, última corrida, próxima ejecución, conteos, variables, cobertura, fuentes, errores e historial. |
| GET | `/api/senamhi/runs` | autenticado | Historial persistido de corridas SENAMHI (`limit`, `offset`). |
| GET | `/api/senamhi/observations` | autenticado | Observaciones normalizadas con filtros `date_from`, `date_to`, `station_id`, `department`, `variable`, `limit`, `offset`; paginado. |
| GET | `/api/senamhi/monthly` | autenticado | Agregados mensuales por estación/departamento con filtros `department`, `year`, `month`, `variable`, `station_id`, `level`; incluye cobertura y `is_complete`. |
| GET | `/api/sources/status` · `GET /api/sources/sync` | autenticado | Estado combinado de SENAMHI, papers OA, evidencia, radar, modelo y datasets manuales. |
| POST | `/api/sources/sync` | analista | Alias protegido del disparo de sincronización SENAMHI; audita `senamhi.sync`. |
| POST | `/api/documents/{id}/extract-evidence` | analista | Extrae registros desde PDF/DOCX/TXT/XML y aplica auto-aprobación por reglas si está activa; devuelve `created`, `auto_approved`, `auto_approve_pending` y `auto_approve`; `422` si no se puede leer, `502` si el JSON es inválido, `503` sin NVIDIA y `409` si ya hay una extracción en curso. |
| POST | `/api/evidence/extract-all` | analista | Lanza la extracción en lote en segundo plano de todos los documentos pendientes (también aplica auto-aprobación por reglas); `202` si arranca, `200` si no hay pendientes, `409` si ya hay una extracción en curso, `503` sin `OBS_NVIDIA_API_KEY`. |
| GET | `/api/evidence/status` | autenticado | Estado de la cola: última ejecución, documentos pendientes/procesados/errores, registros por estado, `approvals` (auto vs manual), `auto_approve` (estado, umbral, regla, rango de años), progreso hacia 20/10 y configuración del auto-run. |
| GET | `/api/evidence` | autenticado | Lista evidencia con `status`, `territory`, `document_id`, `auto_approved` (`1` auto / `0` manual), `limit` y `offset`; devuelve `items` con `auto_approved`/`auto_rule`, `counts` y `approvals`. |
| PATCH | `/api/evidence/{id}` | analista | Aprueba, rechaza o edita campos y nota de revisión; audita `evidence.review`. |
| POST | `/api/evidence/approve-bulk` | analista | Aprueba en bloque varios pendientes (`ids`) o todos los pendientes visibles del filtro (`all_visible`); exige `confirm=true`, solo afecta `pendiente` y audita `evidence.bulk_approve`. |
| GET | `/api/evidence/export?status=aprobado` | autenticado | CSV UTF-8 de evidencia; por defecto solo aprobada. |
| GET | `/api/model/status` | autenticado | Métricas del modelo activo y estado del reentrenamiento. |
| GET | `/api/model/runs` | autenticado | Historial de corridas candidatas. |
| POST | `/api/model/train` | admin | Lanza un reentrenamiento en segundo plano; `409` si ya hay uno. |
| GET | `/api/bot/status` | autenticado | Estado, programación y conteos del radar. |
| POST | `/api/bot/run` | analista | Lanza una búsqueda en segundo plano; `409` si ya hay una en curso. |
| GET | `/api/bot/findings` | autenticado | Lista y filtra hallazgos (`status`, `search`, `limit`, `offset`). |
| PATCH | `/api/bot/findings/{id}` | analista | Marca un hallazgo como `nuevo`, `guardado` o `descartado`. |
| GET/POST | `/api/users` | admin | Lista o crea usuarios. |
| PATCH/DELETE | `/api/users/{id}` | admin | Actualiza o desactiva usuarios. |
| GET | `/api/audit` | admin | Últimos eventos de auditoría. |

La documentación interactiva de FastAPI queda en `/docs` y `/redoc` mientras el servicio esté en desarrollo. En producción conviene restringirlas o protegerlas.

## Formato de datasets

Se acepta CSV o XLSX, hasta 10 MB y 50 000 filas. Dos formatos:

**Largo**

```csv
Departamento,Anio,Mes,Indicador,Valor,Fuente
Loreto,2026,1,Mortalidad,12.3,Dato cargado
Loreto,2026,1,Pobreza,34.5,INEI
```

**Ancho**

```csv
Departamento,Anio,Mes,Mortalidad,Pobreza,Agua_red_publica
Loreto,2026,1,12.3,34.5,72.1
```

Indicadores admitidos: mortalidad, morbilidad/IRA, PM2.5, temperatura, precipitación, pobreza y agua por red pública. Pobreza y agua son anuales: se fuerzan a mes 1. Se validan año (2014–2035), mes (1–12), rangos plausibles, departamento/ubigeo y duplicados dentro del archivo.

Cada fila inválida se guarda como error del dataset y **no** se publica. La carga queda en estado `validado`; un admin decide después si la publica.

## Documentos

Se guardan en `data/documents/` con nombre aleatorio, hash SHA-256 y metadatos. El tipo se valida por extensión y MIME. La descarga exige sesión. Los documentos son una biblioteca de evidencia: sirven para consulta y auditoría, no como entrada directa del modelo. Solo la evidencia extraída y aprobada puede aportar el feature agregado descrito arriba, y solo si se habilita.

## Evidencia documental, auto-aprobación por reglas y revisión humana

Este flujo es distinto de la biblioteca de Documentos y del radar. El radar busca y resume; este pipeline **lee el archivo, extrae campos estructurados y aplica una regla determinista (si está activa) antes de dejar pendientes**. Un paper aprobado no se convierte en coeficiente por sí solo.

### Reglas de auto-aprobación (deterministas, no “a ciegas”)

Configuración: `OBS_EVIDENCE_AUTO_APPROVE` (`1` en `render.yaml` y `.env.example`; **default seguro `0` en el código** si la variable falta) y `OBS_EVIDENCE_AUTO_APPROVE_MIN_CONFIDENCE` (por defecto `80`, configurable 0–100). Al terminar la extracción de un documento (individual, lote, auto-run o subida) se evalúan los registros `pendiente` y solo pasa a `aprobado` el que cumple **todas** estas condiciones:

1. `confidence` es numérica en 0–100 y `>= min_confidence`. Si falta, no es numérica o está fuera de rango, queda pendiente (aunque el umbral sea 0).
2. `territory` resuelve a uno de los **25 departamentos** peruanos (ubigeo o nombre con o sin tilde; se reutiliza `resolve_department` de `ingest.py`). `Perú`, `Global`, `Latinoamérica` o textos no resolubles **no** se auto-aprueban.
3. `year` es entero en **2014–2025** (rango de la base/panel; fuera de él queda pendiente).
4. `exposure`, `outcome`, `study_type`, `key_finding` y `quote` no vacíos.
5. `effect_direction` es exactamente `aumenta`, `disminuye` o `sin_efecto` (no `mixto`/`no_especificado`).

Cada registro auto-aprobado guarda `auto_approved=1`, `auto_rule` con la regla aplicada, `reviewed_by=NULL`, `reviewed_at` y nota de auto-aprobación; cada pendiente no conforme conserva `auto_approved=0` y guarda el motivo en `auto_rule` y `review_notes` (solo si estaba vacía). Se registra auditoría `evidence.auto_approve` con `user_id=NULL`, conteos y motivos. La regla es **idempotente**: no vuelve a evaluar pendientes ya calificados ni toca aprobados/rechazados. Nunca auto-aprueba `rechazado`/descartados ni reprocesa rechazados.

La revisión humana posterior sigue permitida: aprobar, rechazar o editar en **Evidencia** o por API. Rechazar o editar un auto-aprobado lo pasa a `rechazado`/`pendiente`, limpia `auto_approved=0` y `auto_rule`, y deja la acción humana en auditoría (`evidence.review`). La UI muestra la insignia **Auto-aprobado**, filtro por origen (`auto_approved=1/0`), el estado/umbral de la regla y el conteo de aprobados automáticos vs manuales. La PWA muestra los auto-aprobados como evidencia aprobada con nota honesta de que fueron aprobados por regla automática y pueden revisarse.

Si la auto-aprobación cruza los umbrales de cobertura (≥20 aprobados y ≥10 territorios) y `OBS_MODEL_AUTOTRAIN=1` con `OBS_MODEL_EVIDENCE=1`, se puede programar una corrida de entrenamiento **no bloqueante** (`trigger=evidence`) sin solaparse con una en curso; los guardrails de promoción y los umbrales 20/10 no cambian. La corrida programada de 24 h también usará esos aprobados.

### Flujo

1. Un analista sube un PDF, DOCX, TXT, MD o CSV a **Documentos**. El documento queda marcado con estado `pendiente` para extracción automática; si hay clave NVIDIA y el auto-run está activo, se dispara una extracción en segundo plano. Los hallazgos que guarda el radar del bot también quedan marcados para el scheduler.
2. El scheduler (`OBS_EVIDENCE_AUTORUN=1`, por defecto; revisa cada 30 s y respeta `OBS_EVIDENCE_INTERVAL_MINUTES=60` para reintentos) detecta documentos sin procesar al arrancar/despertar y los extrae. También se puede lanzar todo con **Extraer evidencia de todos** (`POST /api/evidence/extract-all`), que corre en segundo plano y devuelve `409` si ya hay una extracción en curso. Una extracción individual sigue disponible por documento.
3. El backend lee el texto y pide a NVIDIA un JSON estricto con hasta 8 registros. Cada registro se guarda en `evidence_records` con estado `pendiente`, `raw_json`, modelo y fecha; al terminar la extracción se evalúa la regla de auto-aprobación si `OBS_EVIDENCE_AUTO_APPROVE=1`. Una nueva extracción del mismo documento reemplaza solo los pendientes anteriores; no toca aprobados ni rechazados. Cada documento guarda estado, intentos y último error en `evidence_document_state`; los errores permanentes (PDF sin texto, formato no soportado) y los documentos con registros rechazados no se reprocesan automáticamente, y los errores transitorios tienen un tope de intentos (`AUTO_MAX_ATTEMPTS=3`).
4. Una persona revisa en **Evidencia**, corrige campos, aprueba o rechaza y deja una nota; la acción queda auditada como `evidence.review`. Los auto-aprobados llevan insignia **Auto-aprobado** y pueden revisarse, editarse o rechazarse después (lo que retira el flag). Para agilizar la revisión existe la **aprobación en bloque** de pendientes seleccionados o de todos los visibles, con confirmación explícita en la UI y `confirm=true` en la API; solo transiciona `pendiente → aprobado`, deja revisor/fecha y audita `evidence.bulk_approve`.
5. Solo los registros `aprobado` (manuales o auto-aprobados por regla) pueden exportarse como CSV y, si se habilita, alimentar el feature `evidence_score` del modelo.

Campos extraídos: territorio/departamento, año, tipo de estudio, exposición, desenlace, dirección del efecto (`aumenta`, `disminuye`, `sin_efecto`, `mixto`, `no_especificado`), tamaño de efecto, unidad, IC95 inferior/superior, población, hallazgo clave, cita textual corta y confianza 0–100. El detalle original del modelo se conserva en `raw_json`.

Las tablas `evidence_records`, `evidence_document_state` y `evidence_runs` se crean con `CREATE TABLE IF NOT EXISTS` al arrancar. En una base existente la migración es aditiva (no borra datos); la versión actual del esquema es `PRAGMA user_version = 7` (v5 añadió `auto_approved`/`auto_rule` a `evidence_records`, v6 añadió la procedencia en `documents` y las tablas `papers`, `paper_runs` y `paper_attempts`, y v7 añade las tablas SENAMHI `senamhi_stations`, `senamhi_observations`, `senamhi_monthly`, `senamhi_runs` y `senamhi_raw`). Los registros y el estado se eliminan en cascada si se borra su documento. La información de estado por documento también se expone en `GET /api/documents` (`evidence_status`, `evidence_error`, `evidence_attempts`, `evidence_records`).

### Lectura de archivos y límites

- **PDF:** `pypdf`, hasta 40 páginas y 40 000 caracteres. Si el PDF está escaneado o no tiene capa de texto, devuelve `422` con un mensaje claro; **no se aplica OCR ni se inventa texto**.
- **XML JATS / BioC de PMC OA:** parser `ElementTree`, extrae título, resumen y cuerpo/secciones; permite leer directamente el XML original recuperado de Europe PMC/PMC.
- **DOCX:** `python-docx`, párrafos y tablas.
- **TXT/MD/CSV:** decodificación UTF-8/UTF-16/CP1252/Latin-1. Si hay menos de 40 caracteres útiles, devuelve `422`.
- **Imágenes u otros formatos:** `422` con la lista de formatos soportados.
- El texto se recorta para el prompt (28 000 caracteres) y se avisa en `warnings` si el documento fue truncado.
- El texto del documento se trata como **datos, no instrucciones**. El prompt prohíbe inventar cifras, años, territorios, citas o IC95.
- Si falta `OBS_NVIDIA_API_KEY`, responde `503` (también en `extract-all`, sin crear ejecución). Si el modelo no devuelve JSON válido, responde `502`. En ambos casos no se guardan registros de relleno; el estado/error queda asociado al documento para diagnóstico.
- Si el modelo devuelve `{"records": []}`, la extracción termina con `created=0`, estado `sin_registros` y un mensaje explícito; no se crea evidencia ficticia y el documento no se reprocesa solo.

### API y auditoría

- `POST /api/documents/{id}/extract-evidence` (analista/admin): extrae y aplica auto-aprobación por reglas si está activa; audita `evidence.extract` y `evidence.auto_approve`. Devuelve `409` si ya hay una extracción en curso.
- `POST /api/evidence/extract-all` (analista/admin): encola todos los documentos pendientes en segundo plano (con auto-aprobación por reglas); audita `evidence.extract_all`, cada `evidence.extract` y `evidence.auto_approve`. Si ya hay una extracción en curso responde `409`; sin NVIDIA `503`.
- `GET /api/evidence/status` (autenticado): estado de la cola y conteos de documentos/registros, `approvals` (auto vs manual), `auto_approve` (enabled, min_confidence, regla, años), `evidence_auto_approve`/`evidence_auto_approve_min_confidence` y progreso hacia los umbrales del modelo. `GET /api/health` también expone `evidence_auto_approve` y `evidence_auto_approve_min_confidence` (sin autenticación) para verificar el despliegue.
- `GET /api/evidence` (autenticado): filtros `status`, `territory`, `document_id`, `auto_approved` (`1`/`0`), `limit`, `offset`; devuelve total, conteos por estado, `approvals` y registros con `auto_approved`/`auto_rule`.
- `PATCH /api/evidence/{id}` (analista/admin): `status`, campos editables y `review_notes`; audita `evidence.review`. Editar un registro aprobado o rechazado lo devuelve a `pendiente` si no se envía un estado explícito; rechazar o editar un auto-aprobado limpia `auto_approved` y `auto_rule`.
- `POST /api/evidence/approve-bulk` (analista/admin): `ids` o `all_visible` + filtros opcionales `territory`/`document_id`, `review_notes` y `confirm=true` obligatorio; solo aprueba `pendiente`, guarda revisor/fecha y audita `evidence.bulk_approve`.
- `GET /api/evidence/export?status=aprobado` (autenticado): CSV UTF-8 con BOM, encabezados en español (incluye `auto_aprobado` y `regla_auto`) y solo el estado solicitado. Por defecto exporta aprobados.

### Integración con el modelo (opcional y con guardrails)

`render.yaml` y `.env.example` dejan `OBS_MODEL_EVIDENCE=1` para producción; el valor por defecto del código sigue siendo `0` si la variable no existe (los tests y entornos locales no la activan por accidente). Si se activa:

1. Solo se consultan filas `status='aprobado'` (incluye aprobados manuales y auto-aprobados por regla; los pendientes y rechazados nunca participan).
2. Se exigen al menos **20 registros aprobados** y cobertura en al menos **10 territorios** peruanos con registros utilizables (territorio resoluble, año, dirección y confianza > 0).
3. Se construye `evidence_score` por celda territorio-año:

   `evidence_score = Σ(confianza_i/100 × dirección_i) / Σ(confianza_i/100)`

   con `aumenta=+1`, `disminuye=−1`, `sin_efecto=0`. Los registros `mixto`/`no_especificado`, sin año, con territorio no resoluble o con confianza 0 no aportan al puntaje y se informan en el resumen.
4. Se añade `evidence_available=1` cuando la celda territorio-año tiene al menos un registro direccional. Las celdas sin evidencia se codifican con `0,0`, el punto neutro declarado de la escala, y `evidence_available=0`; **no se infiere dirección ni se imputa un valor observado**. Si ningún registro aprobado cae en una celda del panel, el feature se omite y la corrida lo declara.
5. El resumen de la corrida guarda `evidence_used`, `evidence_reason` y el bloque `evidence` con fórmula, umbrales, conteos, celdas y política de faltantes. Si no se alcanzan los umbrales, `evidence_used=false` y el motivo queda visible. `GET /api/model/status` expone además `training.evidence` con registros aprobados, territorios utilizables y cuántos faltan para 20/10; la UI de Evidencia y Modelo lo muestra.
6. Los guardrails de promoción no cambian: evidencia no aprobada no participa, y un candidato con evidencia sigue sujeto a validación temporal y a las mismas reglas de persistencia/AUC ambiental.

> **Límite explícito:** esto no convierte el modelo en una validación causal. La evidencia documental es escasa y observacional; 20 registros en 10 territorios es un mínimo de cobertura, no una garantía de representatividad. El dashboard estático, el índice y el simulador no se regeneran ni cambian por este feature.

## Conector SENAMHI real y autónomo (Fase 2A, v27)

`app/senamhi.py` integra datos públicos oficiales del SENAMHI como una **capa separada** (no toca datasets base, umbrales 20/10, índice, evidencia ni modelo). Las tablas nuevas son aditivas (`PRAGMA user_version=7`): `senamhi_stations`, `senamhi_observations`, `senamhi_monthly`, `senamhi_runs` y `senamhi_raw`.

### Fuentes oficiales, sin login ni bypass

- **Temperatura actual nacional:** iframe público `https://www.senamhi.gob.pe/mapas/mapa-monitoreo-temp/index-ms.php` (etiqueta `ddmmaaaahh`; el año se infiere de la fecha de ingesta en `America/Lima` porque la etiqueta no lo trae) y `POST .../include/puntos-temperatura-actual-ms.php` (235 estaciones reales con lat/lon, altitud, `temp_esta`, `lluv_esta`, departamento/provincia/distrito y `coddpto`). La URL `?p=monitoreo-de-temperatura` redirige al nuevo observatorio, pero estos endpoints legados siguen siendo públicos.
- **Calidad del aire (Lima Metropolitana):** `https://www.senamhi.gob.pe/mapas/mapa-ca-monitoreo/map_data_ca.php` (array JS `locations` + tablas HTML embebidas; 10 estaciones, PM2.5/PM10/SO2/NO2/O3/CO horarios, coordenadas, provincia/distrito) y `https://www.senamhi.gob.pe/site/sea/www/site/sea/graficas/dato_dia.php` (medias diarias públicas de PM2.5/PM10/SO2 del mes en curso; se excluye la serie ECA).
- **Red meteorológica SEA Lima:** `https://www.senamhi.gob.pe/site/sea/www/site/sea/graficas/dato_hora_met.php` (temperatura y precipitación horaria de 10 días móviles; 5 de 10 estaciones publican datos). La precipitación se normaliza de la etiqueta oficial `Milimetros/minuto` a mm/h (×60), conservando valor crudo y unidad de origen.
- **Solo URLs oficiales** construidas con constantes y validadas contra `www.senamhi.gob.pe`; no se siguen redirecciones fuera del dominio, no se descargan imágenes de mapas, no hay login/captchas/paywalls. User-Agent identificable, pausa entre peticiones (350 ms por defecto), timeouts, reintentos con backoff y `Retry-After`. Si dos peticiones consecutivas agotan sus reintentos por red/5xx/429, se abre un circuito local para no insistir contra la fuente en esa corrida (se registra el error real y la corrida termina rápido).

### Normalización, trazabilidad y agregados

- Cada respuesta cruda se guarda comprimida (`zlib`) en `senamhi_raw` con URL, estado HTTP, bytes, SHA-256 y timestamp. Cada observación normalizada guarda estación, variable, unidad, valor, `observed_at`/`observed_date`/`observed_hour`, `period_type` (`instant`/`hourly`/`daily`), calidad (`reportado_senamhi`, `no_validado_senamhi` o normalizado), URL, `raw_hash`, `raw_excerpt`, ingesta y actualización. **Sin PII.**
- Clave única `(station_id, variable, observed_at, period_type)`: misma lectura = duplicado; cambio de valor/metadato = actualizado. Valores faltantes (`null`) o inválidos (p. ej. centinelas `-999`) se descartan y se cuentan; **nunca se convierten en 0** (un 0 reportado real sí se conserva).
- **Agregación mensual documentada:** primero un valor diario por estación/variable (se prefiere la media diaria pública `dato_dia`; si no, promedio intradía para concentraciones/temperatura o suma de acumulaciones horarias para precipitación). El mensual por estación es promedio (suma para precipitación); el departamental es promedio simple de estaciones con dato. `coverage_pct` = días con dato / días del mes calendario; `missing_days` no se rellena; `is_complete=0` si falta algún día. Se recalcula en cada sync sobre los meses tocados.
- **Mapeo territorial:** temperatura valida `coddpto` contra los 25 departamentos (respaldo por nombre); aire usa provincia `LIMA` → Lima; red SEA usa la zona “Lima …” del título oficial (sin provincia/distrito/coordenadas y sin fusionar códigos nuevos/legados). Si no hay correspondencia rigurosa, la estación se conserva con departamento `DESCONOCIDO`.

### Autonomía y API

- `SenamhiManager` ejecuta la sincronización en segundo plano (`asyncio`) sin solaparse, con auto-run (`OBS_SENAMHI_AUTORUN=1` operativo por defecto —en `env=test` queda 0 salvo activación explícita—, `OBS_SENAMHI_INTERVAL_MINUTES=60`, `OBS_SENAMHI_INITIAL_DELAY=3` s). Al arrancar/despertar el servidor detecta si toca y ejecuta; no depende del navegador. Las corridas `running` interrumpidas se marcan como error al reiniciar.
- `senamhi_runs` persiste id, disparo (`manual`/`auto`), estado (`running`/`ok`/`partial`/`error`), inicio/fin, duración, encontrados, nuevos, actualizados, duplicados, errores, reintentos, inválidos, estaciones, variables, fuentes/errores, mensaje y próxima ejecución. Cada corrida manual/inicio y finalización deja auditoría `senamhi.sync`.
- Endpoints: `POST /api/senamhi/sync` (analista/admin; `202`, `409` si corre, `503` si desactivado/sin `httpx`), `GET /api/senamhi/status`, `GET /api/senamhi/runs`, `GET /api/senamhi/observations` (filtros fechas/estación/departamento/variable/paginado), `GET /api/senamhi/monthly` (filtros departamento/año/mes/variable/nivel), `GET /api/sources/status`, `GET /api/sources/sync` y alias `POST /api/sources/sync` (protegido). `/api/health` expone `senamhi_enabled`, `senamhi_available`, `senamhi_running`, `senamhi_autorun` e `senamhi_interval_minutes`.
- Página **Fuentes** del panel administrativo: estado real, KPI, variables, fuentes/errores, tablas de observaciones y agregados, historial de corridas, metodología y botón **Sincronizar SENAMHI** (oculto para `lector`). La PWA v27 añade la sección **Fuentes** con la misma información y estado vacío honesto sin conexión.

### Variables de entorno

| Variable | Uso |
|---|---|
| `OBS_SENAMHI_ENABLED` | `1`/`0` (1 por defecto). Si es 0, `POST /api/senamhi/sync` y `/api/sources/sync` responden `503`. |
| `OBS_SENAMHI_AUTORUN` | `1`/`0` (default operativo 1; en `env=test` es 0 si no se define). Activa el scheduler del servidor. |
| `OBS_SENAMHI_INTERVAL_MINUTES` | Minutos entre corridas (60 por defecto, 1–1440). |
| `OBS_SENAMHI_INITIAL_DELAY` | Segundos de espera inicial tras arrancar (3 por defecto, 0–300). |
| `OBS_SENAMHI_TIMEOUT_SECONDS` | Timeout HTTP por petición (25 por defecto, 5–120). |
| `OBS_SENAMHI_REQUEST_INTERVAL_MS` | Pausa entre peticiones para respetar la fuente (350 ms por defecto, 0–10000). |
| `OBS_SENAMHI_MAX_RETRIES` | Intentos máximos por petición con backoff/Retry-After (3 por defecto, 1–8). |
| `OBS_SENAMHI_HISTORY_ENABLED` | `1`/`0`; activa la serie diaria mensual de PM2.5/PM10/SO2 (30 peticiones). |
| `OBS_SENAMHI_MET_HISTORY_ENABLED` | `1`/`0`; activa la red SEA Lima TEMP/PREC de 10 días (20 peticiones). |
| `OBS_SENAMHI_USER_AGENT` | User-Agent institucional opcional. |

### Prueba real y límites (Fase 2A)

- **Ejecución real aislada** (`17_SENAMHI/REPORTE_SENAMHI_v27.md`, `17_SENAMHI/resultados_fase2a_resumen.json`): 1.ª corrida `srun_e18743c5f5a54a6a` con **5 292 observaciones** en **250 estaciones** (235 temperatura nacional en 24 departamentos + 10 aire Lima + 5 red SEA Lima con datos), 53 respuestas crudas (535 090 bytes sin comprimir / 88 753 zlib), **199 valores inválidos descartados**, 0 errores, 304 agregados por estación y 31 por departamento. 2.ª corrida `srun_6145140ca32b4bf9`: 0 nuevas, 0 actualizadas, 5 292 duplicadas (dedupe verificado).
- **Cobertura real:** falta **Callao (07)**; calidad del aire solo Lima (10 estaciones, datos “no validados” según SENAMHI); precipitación actual nacional **no disponible** (`lluv_esta=null` en 235 filas) y solo hay precipitación horaria de 5 estaciones SEA Lima en ventana de 10 días; todos los agregados de diciembre 2026 están **incompletos** (mes en curso; cobertura temperatura 1–10 días, PM2.5 3–18 días, SO2 14–18 días, precipitación 7–10 días). No se imputan ni rellenan faltantes.
- **Tasa:** ~53 peticiones por corrida (32–38 s con pausa de 350 ms). En Render free el servicio se duerme y el disco es efímero: las tablas SENAMHI pueden perderse al reiniciar; el auto-run re-sincroniza al despertar. No se modifican umbrales 20/10, datasets base, índice ni modelo.

## Recuperación de papers open access (Fase 1A, v26)

`app/papers.py` recupera papers reales de fuentes oficiales y los integra al flujo **Documentos → extracción de evidencia → revisión/modelo/PWA**, sin simular descargas ni inventar datos.

### Fuentes y reglas

- **Europe PMC REST** (`search`, `resultType=core`, `OPEN_ACCESS:Y AND HAS_FT:Y`) como fuente prioritaria de descubrimiento y metadatos (títulos, autores, año, revista, DOI/PMID/PMCID, licencia y enlaces OA).
- **Texto completo OA:** primero `fullTextXML` oficial de Europe PMC para PMC OA; si tarda demasiado o falla, se usa el XML **BioC oficial de PMC OA** (`pmc.ncbi.nlm.nih.gov/research/bionlp/.../BioC_xml/...`), servicio permitido por NCBI. El fallback PDF OA de Europe PMC está implementado pero no se usa si hay XML válido. No se usa el servicio legado `oa.fcgi` (retirado por NCBI en 2026).
- **Crossref / OpenAlex** solo para resolver metadatos/DOI de referencias existentes en `documents`/`bot_findings` cuando Europe PMC no devuelve un registro; nunca se marcan como texto completo ni se descargan desde esas fuentes. **Unpaywall** no se usa porque requiere credenciales/email no configurados; no se inventan claves.
- **Solo open access:** sin paywalls, sin scraping agresivo ni descarga de URLs arbitrarias. User-Agent institucional configurable, pausa entre llamadas y reintentos con `Retry-After` en 429/5xx.
- Consultas guardadas por ejecución (español/inglés) en `paper_runs.queries_json` y en cada paper (`query_name`, `query_text`): Perú + contaminación del aire/PM2.5/mortalidad; temperatura/mortalidad; desigualdad socioeconómica/mortalidad; dengue/clima Perú; salud pública/machine learning.
- Al inicio de cada ejecución se resuelven DOI/PMID/PMCID/URL de `documents` y `bot_findings` existentes (una URL genérica con título intenta búsqueda por título en Europe PMC; nunca se descarga la URL arbitraria).

### Flujo, validación y estados

1. `POST /api/papers/recover` (admin/analista) crea un `paper_runs` y lanza la recuperación en segundo plano con `asyncio`, sin bloquear la petición. Devuelve `202` con `run_id`; `409` si ya hay una ejecución en curso (también comprueba la base para evitar solapamientos); `503` si `OBS_PAPERS_ENABLED=0` o falta `httpx`. Audita `papers.recover`.
2. Los candidatos se deduplican por DOI/PMID/PMCID/título dentro de la ejecución y contra `papers`, `documents` (incluido SHA-256 y DOI/PMID/PMCID existentes) para no repetir documentos. Estados por paper: `discovered`, `downloading`, `downloaded`, `processing`, `extracted`, `abstract_only`, `duplicate`, `error`. Cada intento/error se registra en `paper_attempts` (fuente, URL, acción, HTTP, error, bytes, SHA-256).
3. Antes de guardar se valida formato por contenido (XML JATS/BioC o PDF), tamaño máximo (`OBS_MAX_DOC_MB`), título, DOI/identificadores, presencia de cuerpo full-text (un XML que solo trae resumen se rechaza como `abstract_only`), integridad y legibilidad con `read_document_text`. Los archivos reales se guardan con `save_bytes` en el almacenamiento del backend y SHA-256.
4. Solo un texto completo OA validado crea un registro en `documents` con metadatos de procedencia (`source`, `source_url`, `license`, `doi`, `pmid`, `pmcid`, `sha256`, `size`, `filename`, notas) y queda en `evidence_document_state` con `needs_extraction=1` (cola de la extracción de evidencia existente). Si hay clave NVIDIA y `OBS_EVIDENCE_AUTORUN=1`, al terminar se dispara la extracción en segundo plano sin solaparse; si no, el scheduler la recogerá.
5. Al arrancar el servicio, las ejecuciones `running` se marcan como error interrumpido y los papers que quedaron `downloading` vuelven a `discovered` para reintentarse. Los estados `processing`/`extracted` se sincronizan con `evidence_document_state`. `GET /api/health` expone `papers_enabled`, `papers_available` y `papers_running`.

### Migración y persistencia

La migración v5→v6 es **aditiva** (`PRAGMA user_version = 6`): crea las tablas `papers`, `paper_runs` y `paper_attempts` con `CREATE TABLE IF NOT EXISTS` y añade las columnas `source`, `source_url`, `license`, `doi`, `pmid`, `pmcid` a `documents` si faltan, sin borrar datos existentes. No toca datasets, índice ni umbrales 20/10.

### Variables de entorno

| Variable | Uso |
|---|---|
| `OBS_PAPERS_ENABLED` | `1`/`0` (1 por defecto). Si es 0, `POST /api/papers/recover` responde `503`. |
| `OBS_PAPERS_MAX_RESULTS_PER_QUERY` | Resultados por consulta (3 por defecto, 1–10). |
| `OBS_PAPERS_MAX_DOWNLOADS` | Máximo de descargas/validaciones por ejecución (5 por defecto, 1–20); los candidatos restantes quedan `discovered` para otra corrida. |
| `OBS_PAPERS_TIMEOUT_SECONDS` | Timeout HTTP por petición (40 por defecto, 5–120). |
| `OBS_PAPERS_REQUEST_INTERVAL_MS` | Pausa entre llamadas a la misma fuente (500 ms por defecto; 0 permitido en pruebas). |
| `OBS_PAPERS_USER_AGENT` | User-Agent institucional opcional; por defecto identifica al Observatorio y su URL pública. |

### Límites que hay que decir en voz alta

- Solo se recupera **open access** desde fuentes oficiales; no se intenta acceder a paywalls ni a contenido restringido. Un paper sin full text OA verificable queda `abstract_only` con motivo y **no** crea documento.
- La recuperación descarga y valida texto; **no** ejecuta revisión sistemática, evaluación de riesgo de sesgo ni validación causal. La extracción de evidencia depende de `OBS_NVIDIA_API_KEY`, del scheduler o de **Procesar papers**, y la revisión humana sigue siendo necesaria.
- Los papers crudos no entrenan el modelo ni modifican el índice. Solo evidencia aprobada con cobertura ≥20 registros y ≥10 territorios puede aportar `evidence_score` si `OBS_MODEL_EVIDENCE=1`.
- En Render free el servicio se duerme y el disco es efímero: los XML/PDF, documentos y papers recuperados pueden perderse al reiniciar; para conservarlos hace falta un plan con disco persistente.
- La prueba real Fase 1A (3 papers completos OA de Perú/ambiente/salud, con DOI/PMCID/licencia/bytes/SHA-256 y reporte) está documentada en `15_Papers/REPORTE_RECUPERACION_FASE1A.md` y `15_Papers/recuperados/`.

## Modelo y reentrenamiento automático

`GET /api/model/status` lee el resumen del modelo activo y devuelve, además, el estado del reentrenamiento. Las métricas reales de referencia son:

- Persistencia: AUC 0,915; F1 0,942; R² 0,579.
- Modelos ambientales: AUC 0,509–0,627 y R² negativos.
- Cohorte: 1 175 train (2017–2020) y 600 test (2021–2022).
- Cobertura: 1 775 de 2 200 unidades elegibles (80,7 %).

El panel **Modelo** permite lanzar un reentrenamiento manual (solo admin), muestra las corridas automáticas y refresca el estado cada 60 segundos sin recargar la página. El pipeline:

1. Usa `app/training/data/panel_modelo_ampliado.csv`, una copia versionada del panel estructurado. No lee papers ni documentos crudos; solo puede añadir `evidence_score` desde registros aprobados si `OBS_MODEL_EVIDENCE=1` y se cumplen los umbrales.
2. Construye los mismos lags y variables del protocolo: mortalidad, PM2.5, precipitación, temperatura, pobreza, agua y estacionalidad.
3. Entrena con 2017–2020 y evalúa con 2021–2022.
4. Compara persistencia, modelos ambientales y modelos con persistencia; calcula AUC, F1, R² y MAE.
5. Guarda una versión candidata, el resumen JSON y un artefacto `.joblib` en `data/models/`.
6. Al terminar una corrida `ok`, evalúa la promoción automática. Si el candidato cumple los guardrails, escribe `data/models/active_summary.json`; si no, deja el candidato y registra el motivo.

### Promoción automática con guardrails

La promoción automática está activada por defecto (`OBS_MODEL_AUTOPROMOTE=1`). Un candidato **solo** reemplaza la ficha activa si:

- Tiene validación temporal y métricas de persistencia y ambientales, igual que la ficha activa.
- **No degrada la persistencia:** AUC ≥ activo − 0,005; R² ≥ activo − 0,01; F1 ≥ activo − 0,01.
- **Mejora el mejor AUC ambiental:** candidato > activo + 0,005.

Cuando promueve, el backend:

1. Escribe el resumen del candidato en `data/models/active_summary.json` con `promoted=1`, `promoted_at`, versión, versión anterior y motivo.
2. Registra `promoted`, `promoted_at` y `promotion_reason` en `model_runs`.
3. Audita `model.promote` con `user_id = NULL`, porque la decisión es automática y no de una persona.
4. Expone esos campos en `GET /api/model/status` y `GET /api/model/runs`.

`GET /api/model/status` y la PWA prefieren `data/models/active_summary.json`; si no existe, usan el resumen base versionado (`app/training/data/resumen_base.json`). Al arrancar, el backend evalúa el último candidato `ok` que no tenga una decisión registrada. Así, un candidato creado antes de activar esta función se promueve en el siguiente reinicio si cumple los guardrails. Los candidatos que ya fallaron no se re-evalúan en cada arranque.

> **Límite explícito:** la promoción automática solo actualiza la ficha activa del backend y de la PWA. **No regenera el dashboard estático ni el índice público**, y no convierte el modelo ambiental en una alerta: la persistencia sigue siendo la referencia con mejor desempeño. Si se desactiva `OBS_MODEL_AUTOPROMOTE`, el candidato queda para revisión y se puede promover al reactivar la opción y reiniciar.

Variables:

| Variable | Uso |
|---|---|
| `OBS_MODEL_AUTOTRAIN` | `1`/`0`. Activa la corrida programada. |
| `OBS_MODEL_AUTOPROMOTE` | `1`/`0`. Activa la promoción automática con guardrails (1 por defecto). |
| `OBS_MODEL_INTERVAL_HOURS` | Horas entre corridas (24 por defecto). |
| `OBS_MODEL_FAST` | `1` reduce árboles para pruebas locales; en producción usar `0`. |
| `OBS_EVIDENCE_AUTORUN` | `1`/`0` (1 por defecto). Activa el scheduler que detecta documentos sin procesar al arrancar/despertar y dispara la extracción en segundo plano; los documentos nuevos quedan marcados aunque esté en 0. |
| `OBS_EVIDENCE_INTERVAL_MINUTES` | Minutos entre reintentos automáticos de errores transitorios (60 por defecto; mínimo 1). |
| `OBS_EVIDENCE_AUTO_APPROVE` | `1`/`0` (`1` en `render.yaml`/`.env.example`; **0 por defecto en el código**). Activa la auto-aprobación determinista y auditable: solo aprueba registros que cumplen todas las reglas; el resto queda pendiente con motivo y revisable. |
| `OBS_EVIDENCE_AUTO_APPROVE_MIN_CONFIDENCE` | Confianza mínima 0–100 para auto-aprobar (80 por defecto). Se aplica junto con territorio departamental, año 2014–2025, campos completos y dirección válida. |
| `OBS_MODEL_EVIDENCE` | `0` por defecto en el código; `1` en `render.yaml` y `.env.example`. Con `1`, añade `evidence_score` y `evidence_available` solo si hay ≥20 registros aprobados y ≥10 territorios; si no, la corrida sigue sin ese feature y lo declara (`evidence_used=false`). |
| `OBS_MODEL_SUMMARY` | Ruta opcional al resumen base del modelo activo. |
| `OBS_PAPERS_ENABLED` | `1`/`0` (1 por defecto). Activa la recuperación de papers OA; si es 0, `POST /api/papers/recover` devuelve `503`. |
| `OBS_PAPERS_MAX_RESULTS_PER_QUERY` | Resultados por consulta temática en Europe PMC (3 por defecto). |
| `OBS_PAPERS_MAX_DOWNLOADS` | Límite de descargas/validaciones por ejecución (5 por defecto); el resto queda `discovered`. |
| `OBS_PAPERS_TIMEOUT_SECONDS` | Timeout HTTP para fuentes oficiales (40 por defecto). |
| `OBS_PAPERS_REQUEST_INTERVAL_MS` | Pausa entre solicitudes a la misma fuente (500 ms por defecto). |
| `OBS_PAPERS_USER_AGENT` | User-Agent institucional opcional para las APIs oficiales. |

> El reentrenamiento automático **no entrena con papers crudos**. Un PDF no es una fila del panel. Con `OBS_MODEL_EVIDENCE=1`, el pipeline construye un feature agregado exclusivamente desde evidencia con estado `aprobado` (manual o auto-aprobada por la regla determinista, que es revisable y auditable); sin aprobación o sin cobertura suficiente (≥20 registros y ≥10 territorios, umbrales intactos), no se usa y la corrida declara `evidence_used=false`. Esto no sustituye una validación causal ni una revisión sistemática.

## Radar de evidencia

El radar es un bot de búsqueda, no un chatbot: no recibe instrucciones del usuario y no modifica el modelo, el índice ni los datos del dashboard. Corre solo con temas predefinidos y también puede lanzarse desde **Radar → Ejecutar ahora** (analista o admin).

### Fuentes y temas

PubMed E-utilities, con hasta 4 resultados recientes por consulta:

1. `(PM2.5 OR air pollution) AND (mortality OR cardiovascular) AND Peru`
2. `(temperature OR climate) AND (mortality OR health) AND Peru`
3. `(poverty OR socioeconomic OR water OR sanitation) AND (mortality OR health) AND Peru`
4. `(machine learning OR surveillance) AND (public health) AND Peru`
5. `(PM2.5 OR air pollution) AND mortality` (global)
6. `(climate change) AND (health) AND Latin America`

Google News RSS en español (`hl=es-419`, `gl=PE`), con hasta 3 resultados por consulta: `PM2.5 Perú salud`, `mortalidad Perú salud ambiental`, `vigilancia epidemiológica Perú` y `cambio climático salud Perú`.

Cada resultado se deduplica por DOI, URL o título normalizado mediante una huella SHA-256. Se resumen como máximo `OBS_BOT_MAX_ITEMS` hallazgos nuevos por ejecución (8 por defecto) para no saturar la API.

### Resumen automático

Cada resultado se envía al modelo de NVIDIA configurado. Se pide un JSON estricto en español con `title_es`, `summary`, `topic`, `territory`, `evidence_type`, `relevance`, `key_finding` y `caveat` (`temperature=0.1`, `max_tokens=700`). Si el modelo primario falla se intenta el de respaldo y, si tampoco hay JSON válido, se guarda un resumen de respaldo con el título/abstract y la advertencia **“Resumen automático no verificado”**. La respuesta original se conserva en `raw_json`.

### Autonomía y persistencia

- Al arrancar, si el bot está activo, una tarea `asyncio` espera unos 20 segundos y luego comprueba si toca ejecutar. Repite la comprobación cada 30 segundos y ejecuta cuando pasó el intervalo configurado (60 minutos, 1 hora, por defecto).
- **1 hora es un intervalo prudente para uso continuo.** Si se baja a 5 minutos, el bot puede agotar cuotas de PubMed, Google News o NVIDIA y mantenerse casi siempre ocupado; el intervalo mínimo permitido es 5 minutos.
- Cada hallazgo nuevo se guarda automáticamente como documento Markdown en **Documentos** (autor `Radar del bot · PubMed/Google News`), sin pulsar Guardar. El volcado es idempotente por SHA-256: no duplica documentos. Si falla, el hallazgo queda `nuevo` y el run continúa.
- Al iniciar el servicio se vuelcan a Documentos los hallazgos que hayan quedado pendientes.
- La tarea se cancela al apagar el servicio. Las ejecuciones que quedan colgadas por un reinicio se marcan como error.
- `bot_runs` guarda cada ejecución y `bot_findings` cada hallazgo con estado `nuevo`, `guardado` o `descartado`. Los hallazgos nunca se borran solos.
- Las acciones `bot.run` y `bot.finding.update` quedan en auditoría.

### Variables de entorno

| Variable | Uso |
|---|---|
| `OBS_NVIDIA_API_KEY` | Clave de NVIDIA. Sin ella, el bot queda desactivado por defecto. No se muestra en la API, el HTML ni los logs. |
| `OBS_NVIDIA_MODEL` | Modelo primario (por defecto `minimaxai/minimax-m3.1-flash`). |
| `OBS_NVIDIA_FALLBACK_MODEL` | Modelo de respaldo (por defecto `mistralai/mistral-large-4-1t-a52b`). |
| `OBS_BOT_ENABLED` | `1`/`0`. Por defecto se activa si hay clave; en tests queda apagado. |
| `OBS_BOT_INTERVAL_MINUTES` | Intervalo entre búsquedas automáticas, mínimo 5 (5 por defecto). `OBS_BOT_INTERVAL_HOURS` se acepta solo por compatibilidad. |
| `OBS_BOT_MAX_ITEMS` | Máximo de hallazgos nuevos resumidos por ejecución (8 por defecto). |
| `OBS_BOT_AUTORUN` | `1`/`0`. Permite desactivar solo la ejecución automática y conservar el botón manual. |

### Límites que hay que decir en voz alta

- **No es una revisión sistemática.** No aplica criterios de elegibilidad, evaluación de riesgo de sesgo ni metaanálisis.
- **Los resúmenes son automáticos y pueden equivocarse.** Requieren revisión humana antes de citarlos o usarlos en una decisión.
- **El bot no entrena el modelo.** Los papers y noticias no son variables del modelo predictivo ni del índice del dashboard.
- **La relevancia es una estimación del modelo**, no una validación científica.
- **Render free duerme el servicio** por inactividad. Mientras está dormido el bot no corre; al despertar no hay ejecución 24/7 garantizada. Para una programación continua hace falta un plan con la instancia siempre activa.
- PubMed y Google News pueden limitar, cambiar o bloquear consultas. El bot registra el error y continúa con las demás fuentes.

## Seguridad

- Contraseñas PBKDF2-HMAC-SHA256, 600 000 iteraciones, sal individual.
- Tokens de sesión aleatorios; solo se guarda su hash SHA-256.
- Rate limit: 5 intentos fallidos por correo/IP en 5 minutos.
- Sesiones con expiración y revocación al cambiar contraseña o desactivar usuario.
- Consultas SQL parametrizadas y validación de nombres de archivo.
- Cabeceras CSP, `X-Content-Type-Options`, `Referrer-Policy`, `Permissions-Policy` y HSTS en producción.
- No se deben commitear `.env`, `data/` ni contraseñas.

En producción, sirve siempre por HTTPS y cambia la contraseña inicial. Si el backend queda expuesto a Internet sin HTTPS ni control de acceso, los datos y las credenciales pueden comprometerse.

## Pruebas

```bash
cd 14_Backend
source .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q
```

Los tests usan un directorio temporal, así que no tocan `data/`. `tests/test_bot.py` bloquea PubMed, Google News y NVIDIA: valida el flujo, la deduplicación, los permisos, que el bot no salga a la red cuando está desactivado y que los hallazgos guardados queden en cola de evidencia. `tests/test_evidence.py` usa una respuesta NVIDIA falsa (sin red) y cubre extracción TXT/DOCX/PDF con texto, parsing y normalización, PDF ilegible, formato no soportado, JSON inválido (502), falta de clave (503), aprobación individual y en bloque con confirmación explícita, rechazo, edición que exige nueva revisión, permisos, exportación CSV, extracción en lote en segundo plano con deduplicación y `409`, auto-run al arrancar, disparo por subida, tope de reintentos/errores permanentes, rechazados no reprocesados, estado por documento, progreso hacia umbrales, feature de evidencia, migración aditiva v6 y auto-aprobación (configuración, alta confianza con campos completos, baja confianza, territorio/año/dirección/cita/confianza inválidos o ausentes, idempotencia, auditoría `evidence.auto_approve` con `user_id=NULL`, rechazo/edición humana posterior, feature con auto-aprobados, cruce de umbral con entrenamiento no bloqueante). `tests/test_papers.py` usa HTTP mockeado (sin red) y cubre parseo Europe PMC, reintentos con `Retry-After`, validación XML JATS/BioC/PDF (título/DOI/integridad/abstract-only/tamaño), lectura XML en evidencia, extracción de identificadores y metadatos Crossref/OpenAlex, permisos 401/403, `409`/`503`, integración `/api/papers/recover`→`documents`→cola de evidencia, deduplicación por DOI/PMCID/SHA-256, reporte JSON/CSV, resolución de referencias y recuperación tras reinicio. `tests/test_api.py::test_model_training_creates_candidate` ejecuta el pipeline en modo rápido y verifica que la corrida quede en estado `ok`, con AUC de persistencia 0,915, AUC ambiental entre 0,50 y 0,70, R² ambiental negativo, los campos de promoción, `evidence_used=false` por defecto y registro en auditoría. `tests/test_promotion.py` cubre la promoción con mejora ambiental sin degradar persistencia, la no promoción por degradación, la falta de mejora ambiental, la falta de validación temporal, la opción desactivada, la migración del esquema y la promoción al reiniciar un candidato heredado. `tests/test_senamhi.py` usa fixtures HTML/JS/JSON **sintéticos** etiquetados (sin red) y cubre etiqueta temporal, puntos de temperatura, mapa `locations`/tablas, Highcharts diario y `dato_hora_met`, centinelas e inválidos, normalización de precipitación, mapeo `coddpto`/provincia/zona/`DESCONOCIDO`, reintentos/`Retry-After`/URL oficial, circuito abierto ante fallos consecutivos, agregados mensuales con cobertura y flags, API 202/401/403/409/503, dedupe de una 2.ª corrida, crudo zlib+SHA-256, auditoría `senamhi.sync`, migración v7 y auto-run al arrancar. En total son **81 pruebas** (`pytest -q`).

## Despliegue en Render

### Opción gratuita (solo demostración)

1. Sube `14_Backend` a un repositorio propio, por ejemplo `observatorio-salud-api`.
2. En Render: **New → Blueprint**, selecciona el repo y usa `render.yaml`.
3. Define `OBS_ADMIN_PASSWORD` y, si usarás el radar, `OBS_NVIDIA_API_KEY` en el panel de Render (el Blueprint las pedirá porque usan `sync: false`). No uses la contraseña de demostración local ni subas la clave al repositorio.
4. La URL quedará como `https://observatorio-salud-api.onrender.com`.

En el plan gratuito el servicio se duerme por inactividad y **el disco es efímero**: al reiniciar se pierden datasets, documentos, usuarios, hallazgos del radar, evidencia pendiente/aprobada, tablas del conector SENAMHI (`senamhi_*`) y artefactos de las corridas de reentrenamiento. Además, **mientras el servicio duerme el bot no corre, la corrida programada tampoco y el auto-run de evidencia/SENAMHI no avanza**; al despertar, el scheduler revisa los documentos pendientes y si toca sincronizar SENAMHI según la última corrida existente en el disco efímero (si el disco se reinició, no hay corrida previa y sincroniza tras el retardo inicial). No hay ejecución 24/7. Es útil para mostrar el flujo, no para guardar información real ni para vigilancia continua; para que el modelo use evidencia de forma estable y para conservar histórico SENAMHI hace falta un plan con disco persistente y reunir al menos 20 registros aprobados en 10 territorios.

### Opción con persistencia (recomendada para datos reales)

En Render, cambia a un plan Starter y añade un disco:

```yaml
    plan: starter
    disk:
      name: observatorio-data
      mountPath: /var/data
      sizeGB: 1
    envVars:
      - key: OBS_DATA_DIR
        value: /var/data
```

Así SQLite y los documentos sobreviven a los despliegues. Programa respaldos del disco y del archivo `.db`.

## Siguiente fase

1. Conectar la publicación de datasets con la generación del dashboard (exportación validada y revisión).
2. Llevar la ficha activa promovida al dashboard estático con un paso deliberado de regeneración y revisión.
3. Mover SQLite a PostgreSQL y los archivos a un almacenamiento de objetos si el equipo crece.
4. Añadir recuperación de contraseña, MFA y política de retención de auditoría.
5. Añadir OCR para PDF escaneados y una revisión metodológica independiente de la calidad de los estudios; el feature actual es una agregación de dirección declarada, no un coeficiente causal.
