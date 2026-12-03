#!/usr/bin/env bash
# Cron diario (03:00): cierra D-1 y D-2 de las 35 entidades (ids únicos) de la API de CAMMESA
# y completa los días de los últimos 30 que falten (corridas perdidas con la máquina apagada).
# Corre separado de cron_captura.sh: si falla, la captura de demPrevista sigue.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
mkdir -p "$REPO/logs"
cd "$REPO"
# Los domingos relee 30 días para detectar correcciones tardías (unas 1.050 consultas).
DIAS=2
[ "$(date +%u)" = 7 ] && DIAS=30
exec /usr/bin/flock -n "$REPO/logs/.cierre.lock" \
  "$REPO/.venv/bin/python" -I -m demanda.ingest.cammesa_api cierre --dias "$DIAS" \
  >> "$REPO/logs/cierre_api.log" 2>&1
