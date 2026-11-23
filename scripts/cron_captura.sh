#!/usr/bin/env bash
# Envoltorio para cron: evita ejecuciones superpuestas y registra en logs/.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
mkdir -p "$REPO/logs"
exec /usr/bin/flock -n "$REPO/logs/.captura.lock" \
  /usr/bin/python3 -I "$REPO/src/demanda/ingest/captura_prevista.py" capturar \
  >> "$REPO/logs/captura_prevista.log" 2>&1
