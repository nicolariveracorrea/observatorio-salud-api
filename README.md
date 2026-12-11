# Backend del Observatorio de Salud Territorial

API y panel administrativo para centralizar los datos, los documentos de vigilancia y el estado del modelo del Observatorio. Está pensado para que el equipo de la doctora pueda cargar información desde un navegador, con usuarios y roles, sin depender de una carpeta local.

> **Principio de honestidad:** los documentos **no entrenan** el modelo y los datasets cargados **no cambian automáticamente** el dashboard público. El backend valida, guarda y audita; la publicación y cualquier reentrenamiento son actos deliberados y separados.

## Qué incluye

- FastAPI + SQLite, sin ORM, con panel web integrado en `/`.
- Login con sesiones Bearer, contraseñas PBKDF2-HMAC-SHA256 y rate limit.
- Roles `admin`, `analista` y `lector`.
- Carga de datasets CSV/XLSX con validación por fila y detección de duplicados.
- Carga y descarga de documentos (PDF, DOCX, TXT, CSV e imágenes) con metadatos.
- Estado del modelo leído desde `13_Auditoria_Predictiva/resultados/resumen.json`.
- Auditoría de accesos y cambios.
- Tests de API con `pytest` y `TestClient`.

## Lo que todavía no hace

- No reentrena modelos.
- No incorpora automáticamente los datasets publicados al HTML del dashboard.
- No usa los papers como variables del modelo.
- No tiene recuperación de contraseña por correo ni MFA.
- En el plan gratuito de Render, SQLite y los archivos son efímeros.

Para que un dataset publicado llegue al dashboard hay que añadir una etapa de construcción o un endpoint de exportación y volver a generar el HTML. Ese paso no se automatiza aquí para no presentar datos sin revisión como si fueran parte de la base validada.

## Estructura

```text
14_Backend/
├── app/
│   ├── config.py       Configuración por variables de entorno
│   ├── db.py           Esquema SQLite, sesiones y auditoría
│   ├── security.py     Hash de contraseñas y tokens
│   ├── ingest.py       Validación de CSV/XLSX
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

export OBS_ADMIN_EMAIL=admin@observatorio.local
export OBS_ADMIN_PASSWORD='una-clave-de-al-menos-8-caracteres'
./run.sh
```

Abre `http://127.0.0.1:8010`.

Si no defines `OBS_ADMIN_PASSWORD`, el backend genera una contraseña inicial y la escribe en `data/admin_inicial.txt` con permisos restringidos. Bórrala después del primer acceso.

`.env.example` es una referencia: la aplicación no carga `.env` automáticamente. Puedes exportar las variables o usar:

```bash
set -a
source .env
set +a
./run.sh
```

## Roles

| Rol | Puede |
|---|---|
| `lector` | Ver resumen, datasets, documentos, modelo y su propia cuenta. |
| `analista` | Además, subir datasets y documentos. |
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
| GET | `/api/model/status` | autenticado | Métricas reales del modelo; solo lectura. |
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

Se guardan en `data/documents/` con nombre aleatorio, hash SHA-256 y metadatos. El tipo se valida por extensión y MIME. La descarga exige sesión. Los documentos son una biblioteca de evidencia: sirven para consulta y auditoría, no como entrada del modelo.

## Modelo

`GET /api/model/status` lee `13_Auditoria_Predictiva/resultados/resumen.json` y devuelve las métricas reales:

- Persistencia: AUC 0,915; F1 0,942; R² 0,579.
- Modelos ambientales: AUC 0,509–0,627 y R² negativos.
- Cohorte: 1 175 train (2017–2020) y 600 test (2021–2022).
- Cobertura: 1 775 de 2 200 unidades elegibles (80,7 %).

El backend no reentrena ni inventa métricas. Para actualizar el modelo hay que ejecutar el pipeline reproducible `scripts/30_evaluacion_predictiva.py` con el panel completo y validación temporal, revisar los resultados y luego regenerar el dashboard.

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

Los tests usan un directorio temporal, así que no tocan `data/`.

## Despliegue en Render

### Opción gratuita (solo demostración)

1. Sube `14_Backend` a un repositorio propio, por ejemplo `observatorio-salud-api`.
2. En Render: **New → Blueprint**, selecciona el repo y usa `render.yaml`.
3. Define `OBS_ADMIN_PASSWORD` en el panel de Render (el Blueprint te la pedirá porque usa `sync: false`). No uses la contraseña de demostración local.
4. La URL quedará como `https://observatorio-salud-api.onrender.com`.

En el plan gratuito el servicio se duerme y **el disco es efímero**: al reiniciar se pierden datasets, documentos y usuarios. Es útil para mostrar el flujo, no para guardar información real.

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
2. Mover SQLite a PostgreSQL y los archivos a un almacenamiento de objetos si el equipo crece.
3. Añadir recuperación de contraseña, MFA y política de retención de auditoría.
4. Incorporar un pipeline de reentrenamiento con validación temporal y aprobación explícita; nunca automático a partir de papers.
