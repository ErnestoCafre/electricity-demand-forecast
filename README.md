# electricity_demand_forecast

Pronóstico probabilístico de la demanda eléctrica horaria por provincia del MEM argentino (CAMMESA + Open-Meteo), comparado contra el pronóstico oficial de CAMMESA (`demPrevista`).

> **Estado:** Fase 1. La captura del pronóstico oficial, el cierre diario de la API, la descarga de las planillas y su carga en *silver* están construidos. Siguen clima, calendario y la auditoría de correcciones.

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
 echo "0 3 * * * \"$PWD/scripts/cron_diario.sh\""
 echo "30 3 * * * \"$PWD/scripts/cron_planillas.sh\"") | crontab -
```

Si ya estaban instaladas las dos primeras, agregar solo la tercera:

```bash
(crontab -l; echo "30 3 * * * \"$PWD/scripts/cron_planillas.sh\"") | crontab -
```

Los *scripts* ubican el proyecto a partir de su propia ruta. Si se mueve la carpeta, hay que reinstalar las líneas.

> ⚠️ Cron no corre lo que se perdió con la máquina apagada. El cierre completa solo los días faltantes de los últimos 30; para huecos más viejos, recuperarlos mientras la API los conserve: `uv run python -m demanda.ingest.cammesa_api relleno --desde AAAA-MM-DD --hasta AAAA-MM-DD`. Ver el ADR 0002.

| Salida | Contenido |
| :--- | :--- |
| `data/bronze/cammesa_api/<fecha>/<id>_<HHMMSS>.json.gz` | Respuesta del día en curso, con `demPrevista` |
| `data/silver_staging/pronostico_oficial.csv` | Un punto `demPrevista` por región × hora objetivo × hora de consulta |
| `data/bronze/cammesa_api_dia/fecha=AAAA-MM-DD/<id>.json.gz` | Día cerrado a 5 minutos (`.v2`, `.v3`… si una relectura trae otra respuesta; hasta ahora solo cambió la temperatura) |
| `data/bronze/cammesa_api_dia/manifiesto.jsonl` | archivado / repetido / corregido / revertido / vacio / error; `cambia_dem` dice si cambió la demanda |
| `logs/captura_prevista.log`, `logs/cierre_api.log` | Resultado de cada corrida |

## Planillas de CAMMESA

Tres planillas que traen **toda la historia en cada versión** (CAMMESA las actualiza una vez por mes, sin fecha fija). Los enlaces llevan un *token* que cambia y los *slugs* no dicen lo que contienen, así que el tipo se decide por el contenido y un archivo que no tiene la forma esperada se rechaza.

| *Slug* | Contenido real | Desde |
| :--- | :--- | :--- |
| `demanda-horaria-por-tipo` | Demanda horaria **por provincia** (MWh) | 2023-01-01 |
| `demanda-horaria` | Demanda horaria **por tipo de usuario** (MWh) | 2023-01-01 |
| `base-demanda-diaria-2017-2021` | Demanda diaria por región (MW medios), ZIP con un XLSX | 2017-01-01 |

| Comando | Qué hace | Cuándo |
| :--- | :--- | :--- |
| `uv run python -m demanda.ingest.planillas` | Baja las tres y guarda solo las versiones nuevas (SHA-256) | Cron diario 03:30; descarga si pasaron 7 días desde la última revisión completa |
| `make planillas` | Lo mismo, sin esperar los 7 días | A mano |

| Salida | Contenido |
| :--- | :--- |
| `data/bronze/planillas/<provincia\|tipo\|diaria>/descarga=AAAA-MM-DD/<slug>.<xlsx\|zip>` | El archivo tal como llega |
| `data/bronze/planillas/_rechazados/…` | Lo que no pasó la validación, para adaptar el *parser* |
| `data/bronze/planillas/manifiesto.jsonl` | archivado / repetido / invalido / error, con fecha mínima y máxima de los datos |
| `logs/planillas.log` | Resultado de cada corrida |

## *Silver*: planillas en DuckDB

`make silver` (o `uv run python -m demanda.silver.planillas`) toma la última versión archivada de cada planilla, la valida contra un esquema fijo y la carga en `data/warehouse.duckdb`. Se puede borrar la base y volver a correrlo: todo sale de bronze.

| Tabla | Contenido |
| :--- | :--- |
| `fact_demanda_horaria` | `(provincia, ts, mwh, fuente, version_planilla, cargado_en)`; `ts` es el inicio de la hora, en hora argentina (ADR 0001) |
| `fact_demanda_horaria_tipo` | Lo mismo por tipo de usuario (Gran Usuario MEM, Distribuidor) |
| `fact_demanda_diaria_region` | MW medios por día y región, con los nombres de región de la API |
| `dim_provincia` | Nombre normalizado, nombre en la planilla y la ciudad usada para el clima |
| `provincia_entidad_api` | Provincia → `id_region` de la API (Buenos Aires → 425 y 426) |

Una columna nueva o faltante, un valor no numérico, un día sin 24 horas o una suma que no coincide con el total de la planilla hacen fallar la carga de esa planilla. Que la suma de provincias no coincida con la planilla por tipo solo genera un aviso (pasa en febrero y mayo de 2026).

**Respaldo:** el relleno no se puede repetir, porque la API purga la historia vieja. Copiar `data/bronze/` a otro disco con `make respaldo BACKUP_DIR=/ruta/al/disco`.

Decisiones: [`docs/adr/0001-convencion-de-la-hora.md`](docs/adr/0001-convencion-de-la-hora.md) y [`docs/adr/0002-captura-de-la-api.md`](docs/adr/0002-captura-de-la-api.md).

## Fuentes y atribución

- **CAMMESA**: API de demanda (`api.cammesa.com/demanda-svc`) y planillas del Informe Síntesis MEM. Citar como fuente en todo uso.
- **Open-Meteo**, CC BY 4.0.
- **Feriados**: `api.argentinadatos.com`.
