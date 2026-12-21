# Despliegue gratuito, paso a paso

Esta guía publica OncoResearchAI en internet con coste cero:

- la app se abre en `https://<tu-nombre>.streamlit.app`;
- los datos se actualizan solos cada día.

Por qué estos servicios: [ADR 0004](decisions/0004-free-hosting-and-daily-worker.md) y
[ADR 0005](decisions/0005-one-process-app-with-quota-protection.md).

| Pieza | Servicio | Qué guarda o hace |
|---|---|---|
| Base de datos | [Neon](https://neon.com) | Ensayos, artículos, fichas FDA, novedades, límites y caché |
| Buscador | [Qdrant Cloud](https://cloud.qdrant.io) | 25 297 fragmentos con sus vectores y el índice BM25 |
| Actualización diaria | GitHub Actions | `.github/workflows/daily-update.yml`, a las 05:23 UTC |
| App | [Streamlit Community Cloud](https://share.streamlit.io) | Interfaz y agente en un solo proceso |
| Avisos | [healthchecks.io](https://healthchecks.io) y un bot de Telegram | Si falla o no se ejecuta, te enteras |

**Tiempo:** unos 45 minutos la primera vez. Ningún servicio pide tarjeta.

> **Los secretos nunca van al chat ni a git.** Van en tres sitios:
> - `.env.cloud` en tu PC (git lo ignora);
> - los *Secrets* de GitHub;
> - los *Secrets* de Streamlit.

---

## 0. Prepara tu PC

```bash
make up
```

```bash
cp .env.cloud.example .env.cloud
```

Irás rellenando `.env.cloud` en los pasos siguientes.

## 1. GitHub: rama en `main` y repositorio público

1. **Subir la rama.** La rama `feat/daily-updates-deploy` tiene todo el trabajo. GitHub solo
   ejecuta las tareas programadas en la rama principal, así que tiene que acabar en `main`:
   - súbela (`git push -u origin feat/daily-updates-deploy`);
   - abre un pull request en GitHub y fusiónalo.
2. **Repositorio público.** GitHub Actions es gratis sin límite de minutos solo en repos
   públicos. Ve a *Settings → General → Danger Zone → Change visibility → Public*.
   - El historial se revisó el 2026-12-21: no contiene `.env`, claves ni archivos grandes.
   - Lo único personal que queda a la vista es el nombre y el email de autor de los commits.
3. **Comprobar la CI.** Abre la pestaña *Actions* y comprueba que el workflow **CI** sale verde.

## 2. Neon (Postgres)

1. Entra en <https://console.neon.tech> con tu cuenta de GitHub.
2. *Create project*:
   - nombre `oncoresearchai`;
   - Postgres **16** (o 17);
   - región **AWS Europe Central 1 (Frankfurt)**;
   - nombre de la base: `onco_research`. Si el formulario no lo pide, sirve la que crea Neon
     (`neondb`), porque la cadena de conexión ya la indica.
3. Pulsa *Connect* y **desactiva "Connection pooling"**. Copia la cadena: su host **no** debe
   contener `-pooler`, porque el candado del worker necesita una conexión directa.
4. Pégala en `.env.cloud` como `DATABASE_URL=...`. Termina en `?sslmode=require`, a veces
   seguido de `&channel_binding=require`: déjalo tal cual. No cargues `.env.cloud` con `source`,
   porque la shell corta la línea en el `&`. Los comandos `make cloud-*` lo leen bien.

## 3. Qdrant Cloud (buscador)

1. Entra en <https://cloud.qdrant.io> y crea un **Free cluster**:
   - región en Europa;
   - versión: la más reciente. Tiene que ser **1.20 o superior**, porque el BM25 la necesita.
2. Cuando esté *Healthy*, copia el *Endpoint* (termina en `:6333`) en `QDRANT_URL`.
3. Crea una *API key* (*Data Access Control*) y pégala en `QDRANT_API_KEY`.

## 4. Subir los datos

Esto se hace una sola vez. Copia lo calculado en tu PC con la GPU, así el servidor no tiene que
recalcularlo:

```bash
make cloud-seed
```

```bash
make cloud-check
```

**`make cloud-seed`:**
- Copia Postgres a Neon y comprueba que los recuentos coinciden.
- Copia los 25 297 puntos de `chunks_minilm` a Qdrant Cloud, en unos 15-60 s.
- Si una parte ya tiene datos, no la toca. `FORCE=1` la sustituye.

**`make cloud-check`:**
- Revisa la conexión directa, el esquema, los datos, la colección, el índice BM25 y una búsqueda.
- Todo lo que no sea "Avisos" debe salir con ✓.

## 5. Avisos

**Telegram**

1. En Telegram, habla con **@BotFather**:
   - envía `/newbot` y elige un nombre;
   - copia el *token* en `TELEGRAM_BOT_TOKEN`.
2. Abre tu bot nuevo y pulsa **Start**, para que pueda escribirte.
3. Averigua tu `chat_id` y cópialo en `TELEGRAM_CHAT_ID`:

   ```bash
   make telegram-chat-id
   ```

**healthchecks.io**

1. Crea una cuenta y un check llamado `OncoResearchAI daily`.
2. Configúralo:
   - *Schedule*: **Cron** `23 5 * * *`, zona horaria **UTC**;
   - *Grace time*: **3 horas**.
3. Copia su *ping URL* (`https://hc-ping.com/…`) en `HC_PING_URL`.
4. En *Integrations*, añade **Telegram** o tu email. Así healthchecks.io avisa también si un día
   el worker ni arranca, por ejemplo si GitHub desactiva el cron tras 60 días sin commits.

**Prueba**

```bash
make cloud-check ALERTS=1
```

Debe llegarte un mensaje de prueba a Telegram y el check debe ponerse en verde.

## 6. Secrets de GitHub y primera actualización

1. En GitHub, ve a *Settings → Secrets and variables → Actions → New repository secret*. Crea
   uno por línea de `.env.cloud`, con el mismo nombre y el mismo valor:
   - `DATABASE_URL`;
   - `QDRANT_URL`;
   - `QDRANT_API_KEY`;
   - `HC_PING_URL`;
   - `TELEGRAM_BOT_TOKEN`;
   - `TELEGRAM_CHAT_ID`.
2. Ve a *Actions → Actualización diaria → Run workflow*, con modo `auto`.
3. Debe acabar en verde en unos 3-5 minutos:
   - la primera vez instala dependencias y descarga el modelo;
   - después tarda menos, gracias a la caché.
4. Te llega a Telegram un resumen como este:

   ```
   ✅ OncoResearchAI · actualización 22/12/2026: OK (…)
   Descargas: clinicaltrials delta … · europepmc delta … · openfda full …
   ```

## 7. Streamlit Community Cloud (la app)

1. Entra en <https://share.streamlit.io> con GitHub y pulsa *Create app → Deploy a public app from
   GitHub*.
2. Rellena:
   - repositorio: `LuchoAquino/OncoResearchAI`;
   - rama: `main`;
   - archivo principal: `app/streamlit_app.py`;
   - *App URL*: el nombre que quieras, por ejemplo `oncoresearchai`.
3. Abre *Advanced settings*:
   - **Python version:** **3.12**. `app/requirements.txt` instala torch para 3.12.
   - **Secrets:** copia [`.streamlit/secrets.toml.example`](../.streamlit/secrets.toml.example)
     y rellénalo:
     - los valores de Neon y Qdrant;
     - tus claves de Groq y Gemini;
     - un `RATE_LIMIT_SALT` aleatorio, que puedes generar así:

       ```bash
       python3 -c "import secrets; print(secrets.token_hex(32))"
       ```
4. Pulsa *Deploy*. La primera vez tarda unos minutos, porque instala torch y carga los modelos.
5. Comprueba:
   - [ ] La barra lateral dice "Data updated" con la fecha de la última actualización.
   - [ ] Solo aparecen Groq y Gemini, sin "Local".
   - [ ] Bajo la caja de preguntas pone "10 of 10 questions left today".
   - [ ] Una pregunta de ejemplo se responde con citas, y al repetirla sale "answered before".
   - [ ] La pestaña *What's new* muestra cambios.
6. En *Manage app → Logs*, mira la memoria. Si se reinicia por pasar de su límite, ve a
   [Problemas](#problemas).

## 8. Terminado cuando…

- [ ] **Tres días seguidos** de "Actualización diaria" en verde y su mensaje en Telegram.
- [ ] La fecha "Data updated" de la app avanza cada día.
- [ ] El README enlaza la URL pública. Eso es la fase 8.

---

## Problemas

| Síntoma | Causa probable | Qué hacer |
|---|---|---|
| La app tarda ~1 min en abrir | Se durmió tras 12 h sin visitas | Es normal en el plan gratuito |
| La app se reinicia sola o dice "over its resource limits" | Memoria. Con los modelos cargados usa ~1,3 GB y Streamlit garantiza ~1 GB | Plan B: modelos en ONNX (~0,6 GB). Avísame |
| `make cloud-check` falla en "conexión directa" | Copiaste la cadena con `-pooler` | En Neon *Connect*, desactiva *Connection pooling* |
| El worker falla con `LoadError: Puerta de calidad` | La descarga trajo datos peores que los cargados | No se guardó nada y la app sigue con los datos de ayer. Mira el log del run |
| Ningún aviso de un día | GitHub desactivó el cron (60 días sin commits) o el runner no arrancó | healthchecks.io te avisa. Reactívalo en *Actions → Actualización diaria → Enable* |
| "No questions left today" para todos | Se alcanzó el tope diario de la app (60) | Se reinicia a las 00:00 UTC. Se sube con `ASK_LIMIT_GLOBAL` en los secrets |
| Qdrant Cloud "suspended" | Una semana sin uso | No debería pasar, porque el worker lo usa a diario. Reactívalo desde la consola |
