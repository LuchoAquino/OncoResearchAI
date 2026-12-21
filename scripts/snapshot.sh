#!/usr/bin/env bash
# Instantánea completa de los datos servidos (Postgres + colecciones de Qdrant + BM25).
#
#   scripts/snapshot.sh create  data/snapshots/<nombre>
#   scripts/snapshot.sh restore data/snapshots/<nombre>
#
# Sirve para (1) comparar evaluaciones "antes/después" sobre los MISMOS datos y (2) arrancar el
# servidor con los índices ya calculados en local (con GPU) en vez de recalcularlos en CPU.
# Necesita los servicios levantados (`make up`) y lee las credenciales de .env.
set -euo pipefail

cmd=${1:?uso: snapshot.sh create|restore <carpeta>}
dir=${2:?uso: snapshot.sh create|restore <carpeta>}
set -a && . ./.env && set +a
QDRANT=${QDRANT_URL:-http://localhost:${QDRANT_HTTP_PORT:-6333}}
COLLECTIONS=${COLLECTIONS:-chunks_minilm chunks_medcpt}

case "$cmd" in
create)
  mkdir -p "$dir"
  docker compose exec -T postgres pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc >"$dir/postgres.dump"
  for c in $COLLECTIONS; do
    name=$(curl -sf -X POST "$QDRANT/collections/$c/snapshots?wait=true" |
      python3 -c "import sys, json; print(json.load(sys.stdin)['result']['name'])")
    curl -sf -o "$dir/$c.snapshot" "$QDRANT/collections/$c/snapshots/$name"
    curl -sf -X DELETE "$QDRANT/collections/$c/snapshots/$name" >/dev/null # no dejarla dentro del contenedor
  done
  [ -f data/indexes/bm25_chunks.pkl ] && cp data/indexes/bm25_chunks.pkl "$dir/"
  ls data/raw/*/ >"$dir/raw_runs.txt" # qué descargas crudas había cargadas
  echo "Instantánea creada en $dir"
  ;;
restore)
  docker compose exec -T postgres pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists <"$dir/postgres.dump"
  for f in "$dir"/*.snapshot; do
    c=$(basename "$f" .snapshot)
    curl -sf -X POST "$QDRANT/collections/$c/snapshots/upload?priority=snapshot&wait=true" \
      -H "Content-Type: multipart/form-data" -F "snapshot=@$f" >/dev/null
  done
  [ -f "$dir/bm25_chunks.pkl" ] && mkdir -p data/indexes && cp "$dir/bm25_chunks.pkl" data/indexes/
  echo "Instantánea $dir restaurada"
  ;;
*)
  echo "uso: snapshot.sh create|restore <carpeta>" >&2
  exit 2
  ;;
esac
