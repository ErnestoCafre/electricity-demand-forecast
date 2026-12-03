# electricity_demand_forecast

Pronóstico probabilístico de la demanda eléctrica horaria por provincia del MEM argentino (CAMMESA + Open-Meteo), comparado contra el pronóstico oficial de CAMMESA (`demPrevista`).

> **Estado:** Fase 1. La captura del pronóstico oficial y el cierre diario de la API están construidos. Planillas, clima, calendario y *silver* siguen el manual del proyecto.

## Puesta en marcha

```bash
uv sync
uv run pytest -q
```

## Captura de la API de CAMMESA

La API no conserva ni el pronóstico oficial de días pasados ni la demanda a 5 minutos más allá de unos meses: **lo que no se captura a tiempo se pierde.**

| Comando | Qué hace | Cuándo |
| :--- | :--- | :--- |
| `python3 -I src/demanda/ingest/captura_prevista.py capturar` | Guarda `demPrevista` de las 10 entidades que lo publican (SADI y 9 regiones) | Cada 30 min (cron) |
| `python3 -I src/demanda/ingest/captura_prevista.py revisiones` | Informa si CAMMESA revisó el pronóstico de una hora entre consultas | A mano |
| `uv run python -m demanda.ingest.cammesa_api cierre` | Guarda D−1 y D−2 a 5 minutos de las 35 entidades del catálogo y completa los días faltantes de los últimos 30 | Diario, 03:00 (cron); los domingos relee 30 días |
| `uv run python -m demanda.ingest.cammesa_api relleno` | Relleno histórico desde el 2026-03-08; se puede retomar | Una vez |

Cron, desde la raíz del proyecto:

```bash
(crontab -l 2>/dev/null
 echo "*/30 * * * * \"$PWD/scripts/cron_captura.sh\""
 echo "0 3 * * * \"$PWD/scripts/cron_diario.sh\"") | crontab -
```

Los dos *scripts* ubican el proyecto a partir de su propia ruta. Si se mueve la carpeta, hay que reinstalar las líneas.

> ⚠️ Cron no corre lo que se perdió con la máquina apagada. El cierre completa solo los días faltantes de los últimos 30; para huecos más viejos, recuperarlos mientras la API los conserve: `uv run python -m demanda.ingest.cammesa_api relleno --desde AAAA-MM-DD --hasta AAAA-MM-DD`. Ver el ADR 0002.

| Salida | Contenido |
| :--- | :--- |
| `data/bronze/cammesa_api/<fecha>/<id>_<HHMMSS>.json.gz` | Respuesta del día en curso, con `demPrevista` |
| `data/silver_staging/pronostico_oficial.csv` | Un punto `demPrevista` por región × hora objetivo × hora de consulta |
| `data/bronze/cammesa_api_dia/fecha=AAAA-MM-DD/<id>.json.gz` | Día cerrado a 5 minutos (`.v2`, `.v3`… si CAMMESA lo corrige) |
| `data/bronze/cammesa_api_dia/manifiesto.jsonl` | archivado / repetido / corregido / vacio / error |
| `logs/captura_prevista.log`, `logs/cierre_api.log` | Resultado de cada corrida |

**Respaldo:** el relleno no se puede repetir, porque la API purga la historia vieja. Copiar `data/bronze/` a otro disco con `make respaldo BACKUP_DIR=/ruta/al/disco`.

Decisiones: [`docs/adr/0001-convencion-de-la-hora.md`](docs/adr/0001-convencion-de-la-hora.md) y [`docs/adr/0002-captura-de-la-api.md`](docs/adr/0002-captura-de-la-api.md).

## Fuentes y atribución

- **CAMMESA**: API de demanda (`api.cammesa.com/demanda-svc`) y planillas del Informe Síntesis MEM. Citar como fuente en todo uso.
- **Open-Meteo**, CC BY 4.0.
- **Feriados**: `api.argentinadatos.com`.
