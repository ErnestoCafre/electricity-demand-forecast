"""Captura del pronóstico oficial de CAMMESA (demPrevista).

La API pública de CAMMESA solo publica `demPrevista` para el día en curso y
no lo conserva para días pasados. Este script lo guarda en cada ejecución,
junto con la hora de consulta, para:

  1. armar un archivo histórico propio del pronóstico oficial, y
  2. detectar si CAMMESA revisa el pronóstico a lo largo del día.

Uso:
    python captura_prevista.py capturar   [--data-dir DIR]
    python captura_prevista.py revisiones [--data-dir DIR] [--desde AAAA-MM-DD]

Salidas (bajo DATA_DIR, por defecto <repo>/data):
    bronze/cammesa_api/<AAAA-MM-DD>/<id>_<HHMMSS>.json.gz   respuesta cruda; la fecha
                                                            es la del día que cubre
                                                            la respuesta, no la del reloj
    bronze/cammesa_api/manifiesto.jsonl                     una línea por respuesta
    silver_staging/pronostico_oficial.csv                   puntos demPrevista, append

Si una región devuelve exactamente lo mismo que en su consulta anterior (p. ej. dos
corridas en el mismo minuto), se registra como `repetido` en el manifiesto y no se
agregan filas al CSV.

La respuesta del día D incluye el punto de las 24:00 (= D+1 00:00), que también
aparece como primer punto del día D+1. No es un duplicado: son pronósticos emitidos
en días distintos. La clave en silver incluye la hora de consulta.

Solo usa la biblioteca estándar: se puede correr desde cron sin entorno virtual.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

BASE_URL = "https://api.cammesa.com/demanda-svc/demanda/"
TZ_AR = ZoneInfo("America/Argentina/Buenos_Aires")
USER_AGENT = "electricity-demand-forecast-captura/1.0"

# Entidades que publican demPrevista (verificado el 2026-11-19 sobre las
# 35 ids únicos del catálogo RegionesDemanda). Las provincias y las distribuidoras
# no tienen pronóstico.
REGIONES_CON_PREVISTA = {
    1002: "Total del SADI",
    426: "GBA",
    425: "Provincia de Buenos Aires",
    422: "Centro",
    417: "Litoral",
    418: "NEA",
    419: "NOA",
    429: "Cuyo",
    420: "Comahue",
    111: "Patagonia",
}

CSV_CAMPOS = [
    "hora_consulta_utc",
    "id_region",
    "region",
    "fecha_objetivo",
    "dem_prevista_mw",
    "dem_real_mw",
]

REPO_DIR = Path(__file__).resolve().parents[3]


def log(msg: str) -> None:
    ahora = datetime.now(TZ_AR).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ahora}] {msg}", file=sys.stderr, flush=True)


def obtener(endpoint: str, intentos: int = 3, timeout: int = 30) -> bytes:
    url = BASE_URL + endpoint
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for i in range(1, intentos + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except (urllib.error.URLError, TimeoutError) as e:
            if i == intentos:
                raise
            espera = 5 * i
            log(f"fallo {endpoint} ({e}); reintento {i}/{intentos - 1} en {espera}s")
            time.sleep(espera)
    raise RuntimeError("inalcanzable")


def ultimos_hashes(manifiesto: Path) -> dict[str, str]:
    """endpoint -> SHA-256 de su última respuesta guardada."""
    res: dict[str, str] = {}
    if manifiesto.exists():
        with open(manifiesto, encoding="utf-8") as f:
            for linea in f:
                m = json.loads(linea)
                res[m["endpoint"]] = m["sha256"]
    return res


def dia_de_la_respuesta(datos: list[dict], por_defecto: str) -> str:
    """Fecha AAAA-MM-DD del día que cubre la respuesta (su primer punto)."""
    fechas = sorted(x["fecha"] for x in datos if "fecha" in x)
    return fechas[0][:10] if fechas else por_defecto


def capturar(data_dir: Path) -> int:
    consulta_utc = datetime.now(timezone.utc).replace(microsecond=0)
    consulta_ar = consulta_utc.astimezone(TZ_AR)

    bronze = data_dir / "bronze" / "cammesa_api"
    bronze.mkdir(parents=True, exist_ok=True)
    previos = ultimos_hashes(bronze / "manifiesto.jsonl")
    staging = data_dir / "silver_staging"
    staging.mkdir(parents=True, exist_ok=True)
    csv_path = staging / "pronostico_oficial.csv"
    nuevo_csv = not csv_path.exists()

    filas: list[dict] = []
    manifiesto: list[dict] = []
    errores = 0
    repetidos = 0

    for id_region, nombre in REGIONES_CON_PREVISTA.items():
        endpoint = f"ObtieneDemandaYTemperaturaRegion?id_region={id_region}"
        try:
            crudo = obtener(endpoint)
            datos = json.loads(crudo)
        except Exception as e:  # noqa: BLE001 - seguir con las demás regiones
            errores += 1
            log(f"ERROR región {id_region} ({nombre}): {e}")
            continue

        sha = hashlib.sha256(crudo).hexdigest()
        if previos.get(endpoint) == sha:
            repetidos += 1
            manifiesto.append(
                {
                    "hora_consulta_utc": consulta_utc.isoformat(),
                    "endpoint": endpoint,
                    "evento": "repetido",
                    "sha256": sha,
                }
            )
            continue

        dia_dir = bronze / dia_de_la_respuesta(datos, consulta_ar.strftime("%Y-%m-%d"))
        dia_dir.mkdir(parents=True, exist_ok=True)
        archivo = dia_dir / f"{id_region}_{consulta_ar.strftime('%H%M%S')}.json.gz"
        with gzip.open(archivo, "wb") as f:
            f.write(crudo)

        puntos = [x for x in datos if "demPrevista" in x]
        manifiesto.append(
            {
                "hora_consulta_utc": consulta_utc.isoformat(),
                "endpoint": endpoint,
                "evento": "archivado",
                "archivo": str(archivo.relative_to(data_dir)),
                "sha256": sha,
                "bytes": len(crudo),
                "registros": len(datos),
                "puntos_prevista": len(puntos),
            }
        )
        for x in puntos:
            filas.append(
                {
                    "hora_consulta_utc": consulta_utc.isoformat(),
                    "id_region": id_region,
                    "region": nombre,
                    "fecha_objetivo": x["fecha"],
                    "dem_prevista_mw": x["demPrevista"],
                    "dem_real_mw": x.get("demHoy", ""),
                }
            )
        if not puntos:
            log(f"AVISO región {id_region} ({nombre}): respuesta sin demPrevista")

    with open(bronze / "manifiesto.jsonl", "a", encoding="utf-8") as f:
        for m in manifiesto:
            f.write(json.dumps(m, ensure_ascii=False) + "\n")

    with open(csv_path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CSV_CAMPOS)
        if nuevo_csv:
            w.writeheader()
        w.writerows(filas)

    # «captura ok» solo si respondieron todas las regiones: la alerta del log
    # (guía de la Fase 1, paso 7) busca esa cadena.
    estado = "captura ok" if errores == 0 else "captura con errores"
    log(
        f"{estado}: {len(manifiesto)}/{len(REGIONES_CON_PREVISTA)} regiones, "
        f"{len(filas)} puntos demPrevista, {repetidos} repetidas, {errores} errores"
    )
    # Código de salida != 0 solo si fallaron todas (cron lo registra).
    return 1 if errores == len(REGIONES_CON_PREVISTA) else 0


def revisiones(data_dir: Path, desde: str | None) -> int:
    """Informa si demPrevista cambió entre consultas para la misma hora objetivo."""
    csv_path = data_dir / "silver_staging" / "pronostico_oficial.csv"
    if not csv_path.exists():
        log(f"no existe {csv_path}; ejecutar primero 'capturar'")
        return 1

    # (region, fecha_objetivo) -> [(hora_consulta, valor)]
    serie: dict[tuple[str, str], list[tuple[str, int]]] = defaultdict(list)
    with open(csv_path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if desde and r["fecha_objetivo"][:10] < desde:
                continue
            serie[(r["region"], r["fecha_objetivo"])].append(
                (r["hora_consulta_utc"], int(r["dem_prevista_mw"]))
            )

    total = len(serie)
    revisados = {k: v for k, v in serie.items() if len({val for _, val in v}) > 1}
    print(f"Horas objetivo observadas: {total}")
    print(f"Horas objetivo con más de una consulta: {sum(len(v) > 1 for v in serie.values())}")
    print(f"Horas objetivo con revisión del pronóstico: {len(revisados)}")

    if revisados:
        print("\nEjemplos (región, hora objetivo: valores en orden de consulta):")
        for (region, fecha), v in sorted(revisados.items())[:20]:
            v = sorted(v)
            cambios = [f"{h[11:16]}Z={val}" for h, val in v]
            print(f"  {region:26} {fecha[:16]}  " + " -> ".join(cambios))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("accion", choices=["capturar", "revisiones"])
    p.add_argument("--data-dir", type=Path, default=REPO_DIR / "data")
    p.add_argument("--desde", help="filtro AAAA-MM-DD para 'revisiones'")
    a = p.parse_args(argv)
    if a.accion == "capturar":
        return capturar(a.data_dir)
    return revisiones(a.data_dir, a.desde)


if __name__ == "__main__":
    sys.exit(main())
