# Plan: actualización diaria automática y despliegue público

- **Estado:** aprobado el 2026-12-21 con las opciones recomendadas de la sección 3. Fases 0-6 hechas (ADR 0002: dos desviaciones de la fase 2; ADR 0003: elección de BM25; ADR 0004: hosting gratuito y worker; ADR 0005: app en un proceso y protección de la cuota). Fase 7 preparada (docs/deploy.md, make cloud-seed / cloud-check, probados contra una nube simulada); falta ejecutarla con las cuentas del usuario, y la 8.
- **Revisión (2026-12-21):** coste cero. La sección 4 sustituye al hosting en VPS (fases 4, 6 y 7
  y decisiones 1-2 de la sección 3).
- **Fecha:** 2026-12-21
- **Objetivo:** los datos se actualizan solos una vez al día y la app está desplegada en una URL
  pública con HTTPS, para que otras personas la prueben (prototipo en producción, no producto).

**Terminado significa:** plan aprobado · ingesta incremental diaria funcionando sola · app en una
URL pública con datos actualizados · tests y evaluaciones en verde · decisiones en `docs/decisions/`.

---

## 0. Lo que encontré al revisar el código y las APIs

### Código

| Hallazgo | Consecuencia para el plan |
|---|---|
| `make ingest` descarga todo; la descarga completa tarda **~80 s** (CT.gov 14 s, Europe PMC 63 s, openFDA 3 s). | La marca de agua ahorra poco tiempo de descarga. Lo caro está en la carga (vaciar y recargar todo) y en el indexado (re-embeber los 25 076 trozos). Ahí está el valor de hacerlo incremental. |
| `load.py` hace `DELETE` de 11 tablas y recarga desde la última descarga completa. | Pasar a upsert y aplicar las descargas en orden. Es el cambio más delicado. |
| `init_db()` usa `create_all`, que **no altera tablas existentes**. | Para añadir columnas a una base con datos hace falta una migración. Propongo introducir **Alembic**. |
| ChEMBL se descarga pero **no se carga** (los sinónimos vienen de `drugs_seed.py`) y su servidor es inestable. | Queda **fuera de la ejecución diaria**: un fallo de ChEMBL tumbaría la ejecución diaria sin aportar nada. |
| `retrieval/index.py` llama a `recreate_collection` (borra la colección). Los PDFs de congresos viven en la misma colección con `source=congress`. | El indexado incremental **no debe tocar** los puntos `congress`. |
| El índice BM25 es un pickle con los 25 000 payloads, cargado en la RAM de la API. | Se sustituye por un índice dentro de Qdrant (ver fase 3). |
| `generation_eval.py` tiene **respuestas esperadas fijas** ("8", "73", "41" y la lista de NCT de relatlimab). | Con datos que cambian a diario la evaluación fallará sola. Hay que calcular la respuesta esperada con SQL en el momento de evaluar. |
| `config.py` fija `host="localhost"` para Postgres y Qdrant. | En Docker hay que poder configurar el host (`POSTGRES_HOST`, `QDRANT_URL`). |
| `docker-compose.yml` publica los puertos 5432 y 6333 en todas las interfaces. | En un VPS eso expone la base de datos: **Docker se salta ufw**. En producción esos puertos no se publican. |
| El agente ejecuta SQL generado por el LLM (validado como solo lectura con sqlglot). | En público hace falta una segunda barrera: un **rol de Postgres de solo lectura** para la API. |
| Uso de Groq medido (`data/llm_usage.json`): ~1 400 tokens por llamada y 3-5 llamadas por pregunta. | Calculo **~5-7 k tokens por pregunta**, es decir, ~30-40 preguntas al día con la cuota gratuita (200 k tokens/día). El límite por usuario es imprescindible. |
| Interfaz en inglés y opción "Local · Ollama" en el selector de modelo. | La pestaña será "What's new". En el servidor no hay Ollama, así que esa opción se oculta en producción. |

### APIs: filtros incrementales verificados con peticiones reales (2026-12-21)

| Fuente | Filtro | Resultado real | Nota |
|---|---|---|---|
| ClinicalTrials.gov v2 | `filter.advanced=AREA[LastUpdatePostDate]RANGE[2026-12-14,MAX]` | **32** ensayos modificados en 7 días (de 3 798) | `GET /api/v2/version` devuelve `dataTimestamp` (2026-12-18T10:00:05): es la "fecha de los datos" que se mostrará en la UI. Los datos no se refrescan todos los días (el último fue un viernes). |
| Europe PMC | `UPDATE_DATE:[2026-12-14 TO 2026-12-21]` | **41** artículos nuevos o revisados en 7 días (de 3 936) | `FIRST_IDATE` solo trae los nuevos (6). `INDEX_DATE` **se ignora** y devuelve los 3 936. `UPDATE_DATE` no aparece en la página de ayuda oficial; lo recomienda el equipo de Europe PMC en su foro para seguir cambios de registros ya descargados. |
| openFDA `drug/label` | `effective_time:[20260901 TO 20261221]` | 5 fichas | Son 48 fichas en **una sola petición**: no merece la pena la marca de agua. Se descarga entera y los cambios se detectan por `version`/`effective_date`. `meta.last_updated` = 2026-12-18. |
| Qdrant v1.20.0 (la versión que ya usamos) | BM25 sobre índice full-text: `field_schema: {"type": "text", "scoring": true}` | Documentado como "Available as of v1.20.0" | Se construye a partir del payload `text` que ya está guardado. No hay que volver a subir nada. |

---

## 1. Fases

Cada fase termina con tests en verde, un commit (sin coautoría de Claude) y, cuando toca, un ADR.

### Fase 0. Línea base y preparación (sin cambiar el comportamiento)

1. Levantar Docker, ejecutar `make test` y `make lint`, y guardar las métricas actuales.
2. **Congelar una instantánea de referencia** (`pg_dump` y snapshot de Qdrant) en `data/snapshots/2026-12-baseline/`. Las comparaciones "antes y después" se harán sobre los mismos datos.
3. Introducir **Alembic** con una migración inicial que refleje el esquema actual (`alembic stamp` sobre la base existente).
4. Arreglar `generation_eval.py`: cada pregunta con respuesta conocida guarda su consulta SQL de referencia, y el valor esperado se calcula al evaluar.
5. Configurar el host de Postgres y Qdrant en `config.py`.

**Archivos:** `pyproject.toml`, `alembic.ini`, `migrations/`, `storage/db.py`, `config.py`, `.env.example`, `evaluation/generation_eval.py`, `Makefile`.

### Fase 1. Ingesta incremental con marca de agua

- `raw_store.py`: el manifiesto añade `mode` (`full` o `delta`), `since` y `until`. Nuevo `runs_after(source, run_name)` para listar en orden las descargas completas posteriores a una dada.
- **Marca de agua** = fecha de inicio de la última descarga completa de esa fuente **menos 2 días de solape**. Cubre el retraso de publicación y los fines de semana. El solape no duplica nada porque la carga hace upsert.
- `clinicaltrials.py`: con `since`, añade `filter.advanced=AREA[LastUpdatePostDate]RANGE[{since},MAX]`. Guarda también `dataTimestamp`.
- `europepmc.py`: con `since`, añade `AND UPDATE_DATE:[{since} TO {hoy}]` a la consulta actual. La ventana `PUB_YEAR` se mantiene.
- `openfda.py`: sin cambios (siempre completo). Guarda `meta.last_updated`.
- `__main__.py`: `--mode auto|delta|full`. En `auto` se hace **delta** a diario y **full** los domingos o si no hay línea base. La descarga completa semanal es la red de seguridad: detecta ensayos que dejan de cumplir la consulta y corrige cualquier cambio que se le escape a `UPDATE_DATE`.
- ChEMBL sale de `all` (queda como comando manual).
- Retención: se borran las descargas de más de 30 días, salvo las 2 últimas completas.

**Tests:** con un transporte HTTP falso (como ya hacen los tests de conectores), comprobar que el filtro se envía con la fecha correcta, que el modo `auto` elige bien y que la retención no borra la línea base.

**Archivos:** `ingestion/{__main__,raw_store,clinicaltrials,europepmc,openfda}.py`, `tests/test_ingestion.py`.

### Fase 2. Carga con upsert y detección de cambios

**Esquema (migración de Alembic):**

- `trials`: `last_update_posted`, `first_seen_at`, `updated_at`, `content_hash`, `is_active`.
- `publications`: `first_index_date`, `first_seen_at`, `updated_at`, `content_hash`, `title_key` (título normalizado + año, para deduplicar contra la base), `is_active`.
- `labels`: `first_seen_at`, `updated_at`, `content_hash`, `is_active`.
- Tablas nuevas:
  - `applied_runs` (qué descargas ya se cargaron).
  - `pipeline_runs` (id, etapa, estado, conteos, error, duración).
  - `changes` (run_id, entidad, id, tipo, campo, valor anterior, valor nuevo, fecha).

**Tipos de cambio** (lo que alimenta "What's new"):

- ensayo nuevo;
- cambio de estado (p. ej. RECRUITING → ACTIVE_NOT_RECRUITING);
- cambio de fase;
- resultados publicados (`has_results` pasa a true);
- artículo nuevo;
- preprint publicado (llega la versión MED de un PPR que ya teníamos);
- ficha FDA nueva o con versión nueva;
- documento retirado (solo en la reconciliación semanal; borrado lógico con `is_active=false`, el historial se conserva).

**`load.py`, nuevo flujo `apply_pending_runs()`:**

1. Las descargas completas aún no aplicadas, en orden cronológico.
2. Validación con los esquemas Pydantic actuales y cálculo de un `content_hash` por registro.
3. `INSERT … ON CONFLICT DO UPDATE … WHERE content_hash IS DISTINCT FROM excluded.content_hash`. Antes del update se leen los campos vigilados para generar las filas de `changes`.
4. Las tablas hijas (intervenciones, secciones de la ficha) se reemplazan **solo** en los documentos que cambiaron.
5. Los vínculos se recalculan **solo** para lo que cambió, en ambas direcciones: un artículo nuevo puede citar un NCT antiguo y un ensayo actualizado puede listar artículos que ya teníamos.
6. Deduplicación contra la base por DOI o `title_key`. Si llega la versión publicada de un preprint, sustituye al preprint.
7. En una descarga `full`, los ids que no aparecen pasan a `is_active=false`. **Salvaguarda:** si la descarga trae menos del 90 % de los documentos activos, se aborta (probable fallo de la API).
8. **Puerta de calidad:** todo en **una transacción**. Los controles de tipo "error" de `quality/checks.py` se ejecutan dentro de ella: si alguno no da 0, rollback y aviso.
9. **Primera carga tras la migración = línea base:** no genera "novedades". Si no, el primer día los 7 700 documentos aparecerían como nuevos.

`publication_extractions` no se toca. Se mantiene `load --rebuild` (vaciar y recargar) para desarrollo.

**Tests (nuevos, con Postgres de test):** upsert idempotente (aplicar dos veces la misma descarga no genera cambios), cambio de estado detectado, preprint→publicado, salvaguarda del 90 %, rollback si falla la calidad.

**Archivos:** `storage/{load,models}.py`, `migrations/versions/*`, `processing/schemas.py` (campos de fecha nuevos), `quality/checks.py` (función usable dentro de una sesión), `tests/test_load.py` (nuevo).

### Fase 3. Indexado incremental y sustitución del pickle BM25

**Indexado incremental:**

- Separar `build_chunks` en funciones por documento (`chunks_for_trial`, `chunks_for_publication`, `chunks_for_label`), compartidas por el modo completo y el incremental.
- Nueva tabla `indexed_docs` (doc_id, source, content_hash, n_chunks, indexed_at).
- **Reconciliación** (`index --incremental`):
  1. Se calculan los documentos cuyo hash difiere de `indexed_docs`, incluidos los cambios de vínculos a fármacos, que van al payload.
  2. Se borran sus puntos con un filtro por `doc_id`.
  3. Se embeben solo sus trozos y se hace upsert.
  4. Los documentos inactivos se eliminan de Qdrant.
- **Nunca** se toca `source=congress`.
- Es idempotente: si el indexado falla, la siguiente ejecución lo completa sola.
- Volumen esperado: ~5-40 ensayos y ~5-40 artículos al día, unos 100-300 trozos. Con MiniLM en **CPU** son segundos o pocos minutos.
- `index --full` sigue existiendo (si cambia el diccionario de fármacos o el troceado).

**Sustituir el pickle BM25.** Se comparan tres opciones **sobre la instantánea congelada** con `retrieval_eval`:

| Opción | Pros | Contras |
|---|---|---|
| **A. Índice full-text de Qdrant con BM25** (`scoring: true`, v1.20.0) | Cero código de indexado: lo mantiene Qdrant al insertar o borrar. Calcula la longitud media él mismo. Los filtros son los mismos. Qdrant lo recomienda. | Su tokenizador `word` parte "MK-3475" en "mk" y "3475" y no conserva el código entero. Lista de stopwords propia configurable. |
| **B. Vectores dispersos con `modifier: idf`** y nuestro tokenizador actual | Mismo tokenizador que hoy (código y partes), así que la paridad con las métricas actuales es máxima. Qdrant calcula el IDF. | Hay que calcular la parte de frecuencia (TF) en el cliente y fijar a mano la longitud media del documento. Un vector más por punto. |
| C. Full-text de Postgres | Sin dependencias nuevas. | `ts_rank` no es BM25 y los filtros por payload habría que duplicarlos fuera de Qdrant. **Se descarta.** |

**Regla de decisión (propuesta):** se elige la opción más simple cuyo Recall@5 global no baje más de 0,02 respecto al pickle (0,87 con reranker) y cuyo Recall@5 en `code_name` no baje más de 0,05. Después se borran `rank-bm25` y el pickle, y la API deja de cargar 25 000 payloads en memoria. Los resultados quedan en `eval/reports/retrieval_<fecha>.md` y en el ADR 0003.

**Archivos:** `retrieval/{index,bm25,hybrid}.py`, `storage/vectorstore.py`, `ingestion/manual_pdfs.py` (deja de reconstruir el pickle), `evaluation/retrieval_eval.py` (`--configs`, ya que MedCPT no estará en producción), `tests/`.

### Fase 4. Worker diario, registros y avisos

- Nuevo `src/onco_research_ai/pipeline/__main__.py` (`make daily`) con las etapas **ingest → load (con puerta de calidad) → index → informe**.
  - Cada etapa se registra en `pipeline_runs`.
  - Un **advisory lock** de Postgres impide dos ejecuciones a la vez.
  - El código de salida es distinto de 0 si algo falla.
  - Los registros salen por stdout (journald o Docker).
- **Programación:** temporizador de **systemd** en el host que ejecuta `docker compose run --rm worker` cada día a las 06:00 UTC. El solape de 2 días hace que la hora exacta no importe. Es más simple y fácil de explicar que un cron dentro de un contenedor.
- **Avisos:**
  - **healthchecks.io** (gratis): ping al empezar y al terminar, o `/fail`. Avisa también si el worker **no se ejecutó**, cosa que un aviso "si falla" no detecta.
  - **Telegram:** un mensaje con el resumen ("+3 ensayos, 2 cambios de estado, +5 artículos") o con el error. Se reutiliza en el bot de finanzas.

**Archivos:** `pipeline/` (nuevo), `deploy/systemd/onco-daily.{service,timer}`, `Makefile`, `.env.example` (`HC_PING_URL`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`).

### Fase 5. API, UI y MCP: "What's new" y fecha de actualización

- **API:**
  - `GET /status`: última ejecución correcta, fecha de los datos de cada fuente (`dataTimestamp` de CT.gov, `last_updated` de openFDA, fecha de la descarga de Europe PMC) y conteos.
  - `GET /updates?days=7&kind=&drug=`: lee la tabla `changes`.
- **UI:**
  - En la barra lateral y la cabecera, siempre visible: "Data updated 21 Dec 2026, 06:12 UTC".
  - Pestaña nueva **"What's new"**: ensayos nuevos, cambios de estado, resultados publicados, artículos nuevos y fichas FDA nuevas o actualizadas. Filtros por fármaco y por ventana de 7 o 30 días, con enlaces a la fuente.
- **MCP:** herramienta `recent_updates`, que es poco código y vistosa.
- **Tests de API** para los dos endpoints.

**Archivos:** `api/main.py`, `storage/queries.py`, `app/streamlit_app.py`, `mcp_server/server.py`, `tests/test_api.py`.

### Fase 6. Contenedores y endurecimiento para producción

- **`Dockerfile`** multi-etapa con uv:
  - **torch solo CPU** (índice `pytorch-cpu` de uv para la imagen). La imagen pasa de ~6 GB con CUDA a ~1,5-2 GB.
  - Los pesos de MiniLM y del reranker MedCPT van **dentro de la imagen**, para no descargar de Hugging Face al arrancar.
  - En local se sigue usando la GPU.
- **`docker-compose.yml`** con los servicios `postgres`, `qdrant`, `api` (uvicorn, 1 proceso, porque los modelos están en RAM), `ui`, `worker` (perfil `jobs`) y `caddy`. Más `docker-compose.prod.yml` con:
  - **sin puertos publicados** salvo 80 y 443 de Caddy;
  - `restart: unless-stopped`, healthchecks y límites de memoria.
- **Roles de Postgres:** `onco_writer` para el worker y `onco_reader` (solo `SELECT`) para la API y el SQL del agente.
- **Modo producción** (`APP_ENV=prod`):
  - se oculta "Local · Ollama";
  - hay un aviso visible "Research prototype, not medical advice";
  - la pregunta tiene una longitud máxima.
- **Límite de preguntas:**
  - Identidad: Streamlit lee la IP del cliente (`st.context.ip_address`, Streamlit ≥ 1.45, o `X-Forwarded-For` que pone Caddy) y manda a la API un **hash con sal** de la IP. La API solo es accesible desde la red interna, así que esa cabecera no se puede falsificar desde fuera.
  - Límites, configurables: **10 preguntas al día por usuario** y un **tope global de ~150 al día**. Groq aguanta unas 30-40; después responde Gemini como respaldo, que ya existe. Pasado el tope sale el mensaje "Daily demo quota reached, come back tomorrow".
  - Contadores en Postgres (`ask_quota`). Los hashes se borran a los 2 días.
  - **Caché de respuestas** 24 h para preguntas idénticas normalizadas: las preguntas de ejemplo de la UI no gastan cuota.
  - `/search` no usa el LLM pero sí CPU (reranker): límite suave por minuto.
- **Secretos:** solo en `.env` en el servidor (`chmod 600`), nunca en la imagen ni en git. Se actualiza `.env.example`.
- **Copias de seguridad:** `pg_dump` diario en el worker con rotación de 7 días. Qdrant se puede reconstruir desde Postgres.
- **CI** (opcional pero barata): GitHub Actions con `ruff` y los tests unitarios en cada push.

**Archivos:** `Dockerfile`, `.dockerignore`, `docker-compose.yml`, `docker-compose.prod.yml`, `deploy/Caddyfile`, `deploy/postgres/roles.sql`, `api/main.py` (límites y caché), `llm/client.py` (modelos disponibles según el entorno), `llm/usage.py` (ruta configurable), `app/streamlit_app.py`, `.env.example`, `.github/workflows/ci.yml`.

### Fase 7. Despliegue

- **Hosting (recomendado): Hetzner Cloud CX33**, con 4 vCPU, 8 GB de RAM y 80 GB de disco.
  - Cuesta unos 6,5-9 €/mes según la subida de precios de 2026. **Hay que confirmar el precio y la disponibilidad al contratar:** la gama CX ha estado agotada a ratos este otoño.
  - Alternativas: CPX32 (más cara) u otro proveedor europeo con 8 GB.
  - Descartados: Oracle Free ARM (gratis, pero cuesta conseguir capacidad y reclaman las cuentas inactivas) y los planes gratuitos tipo HF Spaces o Render (se duermen y no tienen Postgres persistente).
- **Presupuesto de RAM estimado:**

  | Servicio | RAM |
  |---|---|
  | Postgres | ~0,4 GB |
  | Qdrant | ~0,5 GB |
  | API (torch, MiniLM, reranker) | ~1,5-2 GB |
  | UI | ~0,3 GB |
  | Worker (solo mientras se ejecuta) | ~1-1,5 GB |
  | Caddy | ~0,05 GB |
  | **Pico total** | **~4-5 GB** |

  Con 8 GB va holgado; 4 GB quedaría justo.
- **Servidor:**
  - Ubuntu LTS, usuario sin root y solo claves SSH;
  - `ufw` abierto solo en 22, 80 y 443;
  - `unattended-upgrades` y Docker.
- **Arranque con datos:** no se recalcula todo en el VPS. Se suben el `pg_dump` y el snapshot de Qdrant generados en local con GPU y se restauran. Luego el worker incremental sigue en CPU.
- **Dominio y HTTPS:** Caddy obtiene y renueva solo el certificado de Let's Encrypt. El dominio puede ser propio (~10 €/año, queda mejor en el CV) o un subdominio gratuito.
- **Despliegue:** `scripts/deploy.sh` (git pull, build y `up -d`, más una prueba rápida contra `/health` y `/status`).
- **Aceptación:** 3 ejecuciones diarias seguidas correctas, con novedades visibles en la UI.

**Archivos:** `scripts/deploy.sh`, `deploy/README.md` (runbook: instalar, restaurar, rotar secretos, ver registros, qué hacer si falla el worker).

### Fase 8. Evaluación final y documentación

- `make eval-retrieval` sobre la instantánea congelada: tabla antes y después (pickle frente a la opción elegida).
- `make eval-generation` con respuestas calculadas, sobre los datos actuales.
- **Latencia en CPU** (VPS): búsqueda y respuesta completa. Si el reranker en CPU pasa de ~4 s por búsqueda, se baja `rerank_top` de 20 a 10 o se cuantiza el reranker a int8 con ONNX. La pérdida se mide con la misma evaluación.
- **ADRs:**
  - `0002-incremental-ingestion-and-change-detection.md`
  - `0003-bm25-in-qdrant.md` (con cifras)
  - `0004-deployment-hosting-and-rate-limits.md`
- `DOCUMENTATION.md`: fases 11 (actualización diaria) y 12 (despliegue), y actualización de la hoja de ruta y de las limitaciones.
- `README`: URL pública, "data updated daily", capturas de "What's new".

---

## 2. Riesgos

| # | Riesgo | Prob. | Impacto | Mitigación |
|---|---|---|---|---|
| 1 | `UPDATE_DATE` de Europe PMC no está en la ayuda oficial y podría cambiar | Baja | Medio | Descarga completa semanal de reconciliación y test que compara conteos delta y full. |
| 2 | Retraso de CT.gov (datos solo de lunes a viernes) | Alta | Bajo | 2 días de solape y upsert idempotente. |
| 3 | Lógica de upsert, vínculos y deduplicación incremental con errores sutiles | Media | Alto | Tests con datos sintéticos. Comprobar que una carga incremental termina **en el mismo estado** que `load --rebuild` sobre los mismos datos. |
| 4 | Migración sobre datos existentes | Baja | Alto | Copia antes de migrar y Alembic con `downgrade`. |
| 5 | Métricas que derivan porque los datos cambian | Alta | Medio | Comparaciones sobre la instantánea congelada y respuestas esperadas calculadas con SQL. |
| 6 | El nuevo BM25 rinde peor (códigos como MK-3475) | Media | Medio | Se evalúan dos opciones con una regla de decisión explícita; el pickle se mantiene hasta decidir. |
| 7 | Latencia del reranker en CPU | Media | Medio | Medir y, si hace falta, `rerank_top=10` o int8 con ONNX. |
| 8 | Abuso que agote la cuota de Groq | Media | Medio | Límite por usuario, tope global, caché y respaldo con Gemini. |
| 9 | Seguridad: SQL generado por el LLM en una app pública, puertos expuestos | Media | Alto | Rol de solo lectura, sin puertos de base de datos, solo 80/443 abiertos y secretos fuera de git. |
| 10 | Falta de RAM | Baja | Alto | 8 GB, límites de memoria y un único proceso de API. |
| 11 | Precio o disponibilidad del VPS | Media | Bajo | Proveedor alternativo con el mismo `docker compose`. |
| 12 | El worker deja de ejecutarse sin que nadie se entere | Media | Medio | El aviso "dead-man" de healthchecks.io y la fecha visible en la UI. |

**Coste estimado:** ~7-10 €/mes de VPS, más ~10 €/año de dominio si es propio. Groq y Gemini en plan gratuito.

## 3. Decisiones (aprobadas: la opción recomendada en cada punto)

1. **Hosting:** Hetzner CX33 (recomendado) u otro proveedor.
2. **Dominio:** propio (~10 €/año, recomendado para el CV) o subdominio gratuito.
3. **Avisos:** healthchecks.io + Telegram (recomendado) o correo.
4. **Límites:** 10 preguntas al día por usuario y tope global de ~150 al día (recomendado), o tus cifras.
5. **API pública:** en la v1 solo la UI es pública (recomendado); la API REST con `/docs` podría abrirse más adelante con los mismos límites.
6. **Orden:** fases 0 → 8 como están. Las fases 1-5 (datos) son independientes del despliegue (6-7), pero las haría en este orden para desplegar ya con la actualización diaria funcionando.

---

## 4. Revisión: despliegue 100 % gratuito (2026-12-21)

El usuario prefiere **no pagar nada**. Revisé las capas gratuitas tal como están en diciembre de
2026 y medí la app:

- **Datos:** 42 MB en Postgres y ~125 MB en Qdrant (solo MiniLM).
- **Buscador en CPU:** ~1,45 GB de RAM con MiniLM y el reranker, y ~3,4 s por búsqueda.

### Opciones descartadas

| Opción | Motivo |
|---|---|
| Hugging Face Spaces | Desde ~julio de 2026, los Spaces Docker/Gradio en cpu-basic exigen PRO en las cuentas nuevas. |
| Oracle Always Free | En 2026 bajó a 2 OCPU / 12 GB. Recupera las VM inactivas (CPU p95 < 20 % durante 7 días, justo lo que hace una demo) y pide tarjeta. Queda como alternativa si se quiere aprender a administrar un servidor. |
| Render, Koyeb, GCP e2-micro | 0,5-1 GB de RAM: no caben torch y los modelos. |

### Arquitectura elegida (ninguna pieza pide tarjeta)

| Pieza | Servicio gratuito | Límites relevantes |
|---|---|---|
| UI + agente (en el mismo proceso) | **Streamlit Community Cloud**: URL `*.streamlit.app` con HTTPS | ~1 GB garantizado y hasta ~2,7-3 GB. Se duerme tras 12 h sin visitas y la primera visita la despierta (~1 min). |
| Postgres | **Neon Free** | 1 GB de almacenamiento (usamos 42 MB), 100 CU-h/mes y escala a cero tras 5 min. Se fija en 0,25 CU. |
| Qdrant | **Qdrant Cloud Free** | 1 GB de RAM y 4 GB de disco. Se suspende tras 1 semana sin uso, pero el worker escribe a diario. Hay que crear el clúster con Qdrant ≥ 1.20 (BM25). |
| Worker diario | **GitHub Actions** (cron) | Gratis en repos públicos. Desactiva los cron tras 60 días sin actividad en el repo; healthchecks.io avisaría. |
| Avisos | healthchecks.io + bot de Telegram | Gratis. |
| LLM | Groq (y Gemini de respaldo) | Sin cambios. |

### Cambios en las fases

- **Fase 4:** el worker corre en GitHub Actions, sin disco persistente. El estado de las descargas
  (marca de agua, última descarga completa) se lee de `applied_runs` en Postgres además de
  `data/raw`. Se añaden un comando único `pipeline`, la tabla `pipeline_runs`, un candado para no
  ejecutar dos veces a la vez, y avisos por healthchecks.io y Telegram. **torch solo CPU** para el
  runner y Streamlit Cloud (extras `cpu`/`gpu` de uv); en local se mantiene la GPU.
- **Fase 5:** sin cambios.
- **Fase 6:**
  - La UI llama al agente **dentro del mismo proceso** cuando no hay `API_URL`. Streamlit Cloud
    solo ejecuta un proceso. La API REST y el servidor MCP siguen en el repo para uso local.
  - Configuración por variables o `st.secrets`: `DATABASE_URL` (con SSL) y `QDRANT_URL` +
    `QDRANT_API_KEY`.
  - Seguridad: rol de solo lectura en Neon para la app.
  - Límites de uso guardados en Postgres: por usuario, un tope global y caché de respuestas.
  - CI en GitHub Actions con Postgres y Qdrant como servicios.
  - Si la RAM no alcanza, se pasa a **ONNX** (sin torch): el riesgo 7 pasa de mitigación a plan B.
- **Fase 7:**
  - Crear las cuentas: Neon, Qdrant Cloud, Streamlit Cloud, healthchecks.io y el bot de
    Telegram. Las crea el usuario; los secretos van a GitHub Secrets y Streamlit Secrets, nunca
    al chat.
  - Restaurar `pg_dump` en Neon y el snapshot de Qdrant en Qdrant Cloud.
  - Activar el cron.
  - Sin Caddy, VPS ni dominio de pago: el HTTPS lo da `streamlit.app`.

### Riesgos nuevos

| # | Riesgo | Mitigación |
|---|---|---|
| 13 | Memoria de Streamlit Cloud (~1,5-1,8 GB con torch, garantizado solo ~1 GB) | Medir en el despliegue. Plan B: ONNX int8 (~0,6 GB). |
| 14 | Arranque en frío tras 12 h sin visitas | Aviso en el README ("puede tardar ~1 min en despertar"). |
| 15 | Los términos gratuitos cambian (ya pasó con HF y Oracle en 2026) | Todo es portable: el mismo código corre en local con docker compose y en un VPS. |
| 16 | El cron se desactiva tras 60 días sin commits | healthchecks.io avisa si falta el ping diario y se reactiva con un clic. |

**Coste:** 0 €.
