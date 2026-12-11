.PHONY: setup test prevista cierre relleno revisiones planillas silver respaldo

setup:  ## Crea el entorno virtual con las dependencias
	uv sync

test:
	uv run pytest -q

prevista:  ## Una captura de demPrevista (lo mismo que corre el cron cada 30 min)
	python3 -I src/demanda/ingest/captura_prevista.py capturar

revisiones:  ## ¿CAMMESA revisó demPrevista entre consultas?
	python3 -I src/demanda/ingest/captura_prevista.py revisiones

cierre:  ## Cierra D-1 y D-2 de las 35 entidades de la API y completa huecos de 30 días (el cron diario; los domingos usa --dias 30)
	uv run python -m demanda.ingest.cammesa_api cierre

relleno:  ## Relleno histórico de la API desde 2026-03-08 (retomable)
	uv run python -m demanda.ingest.cammesa_api relleno

planillas:  ## Descarga y valida las tres planillas de CAMMESA (aunque no hayan pasado 7 días)
	uv run python -m demanda.ingest.planillas --forzar

silver:  ## Carga en data/warehouse.duckdb la última versión de cada planilla (idempotente)
	uv run python -m demanda.silver.planillas

respaldo:  ## Copia data/bronze/ a otro disco: make respaldo BACKUP_DIR=/media/disco/edf
	@test -n "$(BACKUP_DIR)" || (echo "Falta BACKUP_DIR=/ruta" && exit 1)
	rsync -a data/bronze/ "$(BACKUP_DIR)/bronze/"

# Próximos objetivos (guía de la Fase 1): clima y calendario (paso 5), upsert y auditoría (paso 6)
