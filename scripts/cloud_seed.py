"""Sube los datos de tu PC a la nube, una sola vez antes del primer despliegue:
Postgres local -> Neon y la colección chunks_minilm de Qdrant local -> Qdrant Cloud.

    uv run python scripts/cloud_seed.py              (make cloud-seed)
    uv run python scripts/cloud_seed.py --force      (sobrescribe una nube que ya tiene datos)

Así el servidor arranca con los índices ya calculados (con GPU, en minutos) en vez de
recalcularlos en CPU. Después, el worker diario los mantiene al día.

Credenciales de la nube: en `.env.cloud` (no se sube a git; ver .env.cloud.example). Las locales
salen de `.env`, como siempre. Necesita `make up`: pg_dump y pg_restore se ejecutan dentro del
contenedor de Postgres 16 local (con salida a internet), así no hace falta instalarlos.

- Postgres: pg_dump/pg_restore sin dueños ni permisos (los roles de Neon son otros).
- Qdrant: se copian los puntos con la API (vectores + payload) en vez de restaurar una
  instantánea: las instantáneas solo se restauran entre versiones cercanas de Qdrant y la nube
  puede ir por delante de la 1.20 local. La colección se crea con la misma configuración e
  índices (vectorstore.recreate_collection).
"""

import argparse
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
from qdrant_client import QdrantClient
from sqlalchemy import create_engine, inspect, make_url, text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
# El proyecto se importa dentro de cada función: cloud_check.py importa este módulo y necesita
# cambiar el entorno (a la nube) ANTES de que se creen los settings.

COLLECTION = "chunks_minilm"  # MedCPT solo sirve para comparar en local: no se sube
CHECK_TABLES = ["trials", "publications", "labels", "drugs", "changes", "applied_runs"]
BATCH = 256


def read_env(path: Path) -> dict[str, str]:
    """Lee .env.cloud sin pasar por la shell: la cadena de Neon lleva '&' y `source` la rompe."""
    if not path.exists():
        sys.exit(f"Falta {path.name}: cópialo de {path.name}.example y rellénalo.")
    out = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            if v := v.strip().strip("'\""):  # vacía = no configurada aquí
                out[k.strip()] = v
    missing = [
        k for k in ("DATABASE_URL", "QDRANT_URL", "QDRANT_API_KEY") if not out.get(k)
    ]
    if missing:
        sys.exit(f"{path.name}: faltan {', '.join(missing)}")
    return out


def counts(engine) -> dict[str, int]:
    with engine.connect() as c:
        tables = set(inspect(c).get_table_names())
        return {
            t: c.execute(text(f"select count(*) from {t}")).scalar()
            for t in CHECK_TABLES
            if t in tables
        }


def seed_postgres(cloud_url: str, force: bool) -> None:
    from onco_research_ai.config import settings  # .env local

    local = create_engine(settings.postgres_url)
    cloud = create_engine(make_url(cloud_url).set(drivername="postgresql+psycopg"))
    before = counts(cloud)
    if before.get("trials") and not force:
        print(
            f"Postgres: Neon ya tiene datos ({before}); no se tocan. Para sustituirlos "
            "por los de tu PC: --force."
        )
        return
    with tempfile.TemporaryDirectory() as tmp:
        dump = Path(tmp) / "onco.dump"
        print("Postgres: volcando la base local…")
        with dump.open("wb") as f:
            subprocess.run(
                [
                    *("docker", "compose", "exec", "-T", "postgres", "pg_dump"),
                    *("-U", settings.postgres_user, "-d", settings.postgres_db),
                    *("-Fc", "--no-owner", "--no-acl"),
                ],
                cwd=ROOT,
                stdout=f,
                check=True,
            )
        print(f"Postgres: restaurando en Neon ({dump.stat().st_size / 2**20:.0f} MB)…")
        with dump.open("rb") as f:
            # la URL va por variable de entorno, no en la línea de órdenes (ps la mostraría)
            subprocess.run(
                [
                    *(
                        "docker",
                        "compose",
                        "exec",
                        "-T",
                        "-e",
                        "TARGET_URL",
                        "postgres",
                    ),
                    *("sh", "-c"),
                    'pg_restore --no-owner --no-acl --clean --if-exists -d "$TARGET_URL"',
                ],
                cwd=ROOT,
                stdin=f,
                env={
                    **os.environ,
                    "TARGET_URL": make_url(cloud_url).render_as_string(False),
                },
                check=True,
            )
    mine, theirs = counts(local), counts(cloud)
    if mine != theirs:
        sys.exit(
            f"Postgres: los recuentos no coinciden\n local {mine}\n nube  {theirs}"
        )
    print(f"Postgres: OK {theirs}")


def seed_qdrant(url: str, api_key: str, force: bool) -> None:
    from onco_research_ai.storage import vectorstore

    local = vectorstore.get_client()
    cloud = QdrantClient(url=url, api_key=api_key, timeout=120)
    if cloud.collection_exists(COLLECTION) and not force:
        n = cloud.count(COLLECTION).count
        if n:
            print(
                f"Qdrant: la nube ya tiene {COLLECTION} ({n} puntos); no se toca (--force)."
            )
            return
    dim = local.get_collection(COLLECTION).config.params.vectors.size
    vectorstore.recreate_collection(cloud, COLLECTION, dim)
    total, offset, t0 = local.count(COLLECTION).count, None, time.time()
    copied = 0
    while True:
        points, offset = local.scroll(
            COLLECTION, limit=BATCH, offset=offset, with_vectors=True, with_payload=True
        )
        if points:
            vectorstore.upsert(
                cloud,
                COLLECTION,
                [p.id for p in points],
                np.asarray([p.vector for p in points], dtype=np.float32),
                [p.payload for p in points],
            )
            copied += len(points)
            if copied % (BATCH * 20) == 0 or copied == total:
                print(f"Qdrant: {copied}/{total} puntos", flush=True)
        if offset is None:
            break
    print(f" ({time.time() - t0:.0f} s)")
    n = cloud.count(COLLECTION, exact=True).count
    if n != total:
        sys.exit(f"Qdrant: {n} puntos en la nube y {total} en local")
    print(f"Qdrant: OK {n} puntos")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--force", action="store_true", help="sobrescribe datos en la nube")
    ap.add_argument("--only", choices=["postgres", "qdrant"])
    args = ap.parse_args()
    cloud = read_env(ROOT / ".env.cloud")
    if args.only in (None, "postgres"):
        seed_postgres(cloud["DATABASE_URL"], args.force)
    if args.only in (None, "qdrant"):
        seed_qdrant(cloud["QDRANT_URL"], cloud["QDRANT_API_KEY"], args.force)
    print("Listo. Comprueba la nube con `make cloud-check`.")


if __name__ == "__main__":
    main()
