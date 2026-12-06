#!/usr/bin/env bash
# Cron diario (03:30): revisa las planillas de CAMMESA si pasaron 7 días desde la
# última revisión completa. Corre a diario para recuperar las semanas en que la
# máquina estuvo apagada; los días intermedios sale sin descargar nada.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
mkdir -p "$REPO/logs"
cd "$REPO"
exec /usr/bin/flock -n "$REPO/logs/.planillas.lock" \
  "$REPO/.venv/bin/python" -I -m demanda.ingest.planillas \
  >> "$REPO/logs/planillas.log" 2>&1
