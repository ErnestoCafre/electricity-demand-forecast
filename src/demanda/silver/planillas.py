"""Parser de las planillas de CAMMESA: de bronze a silver (DuckDB).

Lee la última versión archivada de cada planilla (según el manifiesto de
bronze), la valida contra un esquema fijo en código y la carga en
`data/warehouse.duckdb`:

    fact_demanda_horaria(provincia, ts, mwh, fuente, version_planilla, cargado_en)
    fact_demanda_horaria_tipo(tipo_usuario, ts, mwh, version_planilla, cargado_en)
    fact_demanda_diaria_region(region, fecha, mw_medios, version_planilla, cargado_en)
    dim_provincia(provincia, nombre_planilla, ciudad_clima, lat, lon)
    provincia_entidad_api(provincia, id_region)      -- Buenos Aires → 425 y 426

Convención de la hora (ADR 0001): la hora h es el intervalo (h−1, h] y
`ts = fecha + (h − 1) h` en America/Argentina/Buenos_Aires (el inicio del intervalo).

Esquema: si la planilla trae una columna con nombre que no está en el esquema, le
falta una, o un valor no es numérico, se lanza PlanillaInvalida: la fuente cambió y
hay que mirar, no adaptarse en silencio. `TOTAL`, `DEMANDA LOCAL` y `DEMANDA TOTAL`
no se cargan: se usan para comprobar que la suma recalculada coincide. `TIPO DIA`
se descarta (el calendario sale de dim_calendario, paso 5), y la temperatura de
referencia de GBA de la planilla diaria también, por ahora.

Carga (KON 4, *Sobrescritura*): cada carga reemplaza, en una transacción, todo el
contenido de planilla de la tabla por la versión elegida. Correrla dos veces deja
lo mismo. El paso 6 cambia esto por un MERGE con auditoría de correcciones.

Uso:
    python -m demanda.silver.planillas [--data-dir DIR]
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import openpyxl
import pandas as pd

from demanda.ingest.cammesa_api import REPO_DIR, log, sha256
from demanda.ingest.planillas import (
    COLUMNAS_HORARIAS,
    PlanillaInvalida,
    encabezado,
    extraer_xlsx,
)

ZONA = "America/Argentina/Buenos_Aires"
TOLERANCIA_MWH = 0.01  # sumas contra totales de la misma planilla (medido: < 1e-10)

# --- Esquema fijo ----------------------------------------------------------

# nombre en la planilla -> (provincia, ciudad para el clima, lat, lon).
# La ciudad es la más poblada (en Buenos Aires, CABA: la planilla incluye GBA).
# Se revisa en el paso 5, cuando se baje el clima.
PROVINCIAS: dict[str, tuple[str, str, float, float]] = {
    "BUENOS AIRES": ("Buenos Aires", "Ciudad de Buenos Aires", -34.61, -58.38),
    "CATAMARCA": ("Catamarca", "San Fernando del Valle de Catamarca", -28.47, -65.78),
    "CHACO": ("Chaco", "Resistencia", -27.46, -58.98),
    "CHUBUT": ("Chubut", "Comodoro Rivadavia", -45.86, -67.48),
    "CORDOBA": ("Córdoba", "Córdoba", -31.42, -64.18),
    "CORRIENTES": ("Corrientes", "Corrientes", -27.47, -58.83),
    "ENTRE RIOS": ("Entre Ríos", "Paraná", -31.73, -60.53),
    "FORMOSA": ("Formosa", "Formosa", -26.18, -58.17),
    "JUJUY": ("Jujuy", "San Salvador de Jujuy", -24.19, -65.30),
    "LA PAMPA": ("La Pampa", "Santa Rosa", -36.62, -64.29),
    "LA RIOJA": ("La Rioja", "La Rioja", -29.41, -66.86),
    "MENDOZA": ("Mendoza", "Mendoza", -32.89, -68.83),
    "MISIONES": ("Misiones", "Posadas", -27.37, -55.90),
    "NEUQUEN": ("Neuquén", "Neuquén", -38.95, -68.06),
    "RIO NEGRO": ("Río Negro", "General Roca", -39.03, -67.58),
    "SALTA": ("Salta", "Salta", -24.79, -65.41),
    "SAN JUAN": ("San Juan", "San Juan", -31.54, -68.54),
    "SAN LUIS": ("San Luis", "San Luis", -33.30, -66.34),
    "SANTA CRUZ": ("Santa Cruz", "Río Gallegos", -51.62, -69.22),
    "SANTA FE": ("Santa Fe", "Rosario", -32.95, -60.64),
    "SGO.DEL ESTERO": ("Santiago del Estero", "Santiago del Estero", -27.80, -64.26),
    "TUCUMAN": ("Tucumán", "San Miguel de Tucumán", -26.82, -65.22),
}

# Entidades de la API (catálogo de ObtieneDemandaYTemperaturaRegion). La BUENOS AIRES
# de la planilla incluye CABA: equivale a GBA (426) + Provincia de Buenos Aires (425).
# Tierra del Fuego (23) no está en la planilla: es un sistema aislado.
ENTIDADES_API: dict[str, tuple[int, ...]] = {
    "Buenos Aires": (425, 426), "Catamarca": (1938,), "Chaco": (1892,), "Chubut": (2543,),
    "Córdoba": (1945,), "Corrientes": (1893,), "Entre Ríos": (2541,), "Formosa": (1886,),
    "Jujuy": (1937,), "La Pampa": (427,), "La Rioja": (1910,), "Mendoza": (1946,),
    "Misiones": (2426,), "Neuquén": (2528,), "Río Negro": (2525,), "Salta": (1933,),
    "San Juan": (1922,), "San Luis": (1944,), "Santa Cruz": (2542,), "Santa Fe": (2540,),
    "Santiago del Estero": (1905,), "Tucumán": (1936,),
}

TIPOS_USUARIO = {
    "Gran Usuario MEM": "Gran Usuario MEM",
    "DISTRIBUIDOR (demanda estacional+GUMEs)": "Distribuidor",
}
TOTAL_TIPO = "DEMANDA LOCAL [MWh]"

# Nombres de región como en el catálogo de la API, para cruzarlas sin otra tabla.
REGIONES = {
    "GRAN BS.AS.": "GBA", "BUENOS AIRES": "Provincia de Buenos Aires", "CENTRO": "Centro",
    "LITORAL": "Litoral", "CUYO": "Cuyo", "NOROESTE": "NOA", "NORESTE": "NEA",
    "COMAHUE": "Comahue", "PATAGONICA": "Patagonia",
}
COLUMNAS_DIARIA = ("AÑO", "MES", "Fecha", "Tipo día")
TEMPERATURA_DIARIA = "TEMPERATURA REFERENCIA MEDIA GBA °C"

HOJAS = {"provincia": "Demanda por Provincia", "tipo": "Demanda por Tipo", "diaria": "Datos Región"}

# --- Lectura y validación --------------------------------------------------


def leer_hoja(xlsx: bytes, hoja: str, esperadas: tuple[str, ...], opcionales: tuple[str, ...] = ()
              ) -> list[dict]:
    """Filas de `hoja` como dicts, exigiendo exactamente el esquema `esperadas`.

    Las columnas sin nombre se ignoran; `opcionales` pueden estar o no. Cualquier
    otra columna con nombre, o una que falte, hace fallar la lectura.
    """
    wb = openpyxl.load_workbook(io.BytesIO(xlsx), read_only=True, data_only=True)
    try:
        if hoja not in wb.sheetnames:
            raise PlanillaInvalida(f"falta la hoja {hoja!r}: {wb.sheetnames}")
        ws = wb[hoja]
        fila_enc, columnas = encabezado(ws)
        con_nombre = [c for c in columnas if c]
        faltan = [c for c in esperadas if c not in con_nombre]
        sobran = [c for c in con_nombre if c not in esperadas and c not in opcionales]
        if faltan or sobran:
            raise PlanillaInvalida(f"hoja {hoja!r}: cambió el esquema; faltan {faltan}, sobran {sobran}")
        if len(con_nombre) != len(set(con_nombre)):
            raise PlanillaInvalida(f"hoja {hoja!r}: columnas repetidas en el encabezado")
        filas = []
        for valores in ws.iter_rows(min_row=fila_enc + 1, values_only=True):
            if all(v is None for v in valores):
                continue  # filas vacías al final
            filas.append({c: v for c, v in zip(columnas, valores) if c})
        if not filas:
            raise PlanillaInvalida(f"hoja {hoja!r}: sin datos")
        return filas
    finally:
        wb.close()


def numero(v, donde: str) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise PlanillaInvalida(f"{donde}: {v!r} no es un número")
    return float(v)


def fecha_de(v, donde: str) -> datetime:
    if not isinstance(v, datetime):
        raise PlanillaInvalida(f"{donde}: {v!r} no es una fecha")
    if (v.hour, v.minute, v.second) != (0, 0, 0):
        raise PlanillaInvalida(f"{donde}: {v!r} trae hora; se esperaba solo la fecha")
    return v


def horas(filas: list[dict], hoja: str) -> list[datetime]:
    """`ts` (inicio del intervalo, hora local sin zona) de cada fila horaria, validado.

    Exige HORA entera de 1 a 24, ninguna (FECHA, HORA) repetida y 24 horas por día.
    """
    ts, por_dia = [], {}
    for i, f in enumerate(filas):
        donde = f"hoja {hoja!r}, fila de datos {i + 1}"
        dia = fecha_de(f["FECHA"], donde)
        h = f["HORA"]
        if isinstance(h, bool) or not isinstance(h, int) or not 1 <= h <= 24:
            raise PlanillaInvalida(f"{donde}: HORA {h!r} fuera de 1–24")
        por_dia.setdefault(dia, set()).add(h)
        ts.append(dia + pd.Timedelta(hours=h - 1))
    if len(set(ts)) != len(ts):
        raise PlanillaInvalida(f"hoja {hoja!r}: (FECHA, HORA) repetidas")
    incompletos = sorted(d.date().isoformat() for d, hs in por_dia.items() if len(hs) != 24)
    if incompletos:
        raise PlanillaInvalida(f"hoja {hoja!r}: días sin 24 horas: {incompletos[:5]}")
    return ts


def comprobar_total(partes: list[float], total, donde: str) -> None:
    """La suma recalculada tiene que coincidir con el total en caché de la planilla."""
    if total is None:
        return  # fórmula sin valor en caché: no hay contra qué comparar
    t = numero(total, donde)
    if abs(sum(partes) - t) > TOLERANCIA_MWH:
        raise PlanillaInvalida(f"{donde}: la suma da {sum(partes):.3f} y el total {t:.3f}")


def a_largo(filas: list[dict], claves: list, mapa: dict[str, str], col_total: str,
            nombre_clave: str, nombre_valor: str, hoja: str) -> pd.DataFrame:
    """Formato largo (nombre_clave, clave_tiempo, nombre_valor), validando cada fila."""
    datos: dict[str, list] = {nombre_clave: [], "_t": [], nombre_valor: []}
    for i, (f, k) in enumerate(zip(filas, claves)):
        donde = f"hoja {hoja!r}, fila de datos {i + 1}"
        valores = [numero(f[col], f"{donde}, columna {col!r}") for col in mapa]
        comprobar_total(valores, f.get(col_total), f"{donde}, {col_total}")
        for nombre, v in zip(mapa.values(), valores):
            datos[nombre_clave].append(nombre)
            datos["_t"].append(k)
            datos[nombre_valor].append(v)
    return pd.DataFrame(datos)


def con_zona(df: pd.DataFrame) -> pd.DataFrame:
    df["ts"] = pd.to_datetime(df.pop("_t")).dt.tz_localize(ZONA)
    return df


def parsear_provincia(xlsx: bytes) -> pd.DataFrame:
    """(provincia, ts, mwh) de la planilla horaria por provincia."""
    hoja = HOJAS["provincia"]
    filas = leer_hoja(xlsx, hoja, (*COLUMNAS_HORARIAS, *PROVINCIAS, "TOTAL"))
    mapa = {col: prov for col, (prov, *_) in PROVINCIAS.items()}
    df = con_zona(a_largo(filas, horas(filas, hoja), mapa, "TOTAL", "provincia", "mwh", hoja))
    return df[["provincia", "ts", "mwh"]]


def parsear_tipo(xlsx: bytes) -> pd.DataFrame:
    """(tipo_usuario, ts, mwh) de la planilla horaria por tipo de usuario."""
    hoja = HOJAS["tipo"]
    filas = leer_hoja(xlsx, hoja, (*COLUMNAS_HORARIAS, *TIPOS_USUARIO, TOTAL_TIPO))
    df = con_zona(a_largo(filas, horas(filas, hoja), TIPOS_USUARIO, TOTAL_TIPO,
                          "tipo_usuario", "mwh", hoja))
    return df[["tipo_usuario", "ts", "mwh"]]


def parsear_diaria(xlsx: bytes) -> pd.DataFrame:
    """(region, fecha, mw_medios) de la planilla diaria por región."""
    hoja = HOJAS["diaria"]
    filas = leer_hoja(xlsx, hoja, (*COLUMNAS_DIARIA, *REGIONES, "DEMANDA TOTAL"),
                      opcionales=(TEMPERATURA_DIARIA,))
    fechas = [fecha_de(f["Fecha"], f"hoja {hoja!r}, fila de datos {i + 1}").date()
              for i, f in enumerate(filas)]
    if len(set(fechas)) != len(fechas):
        raise PlanillaInvalida(f"hoja {hoja!r}: fechas repetidas")
    df = a_largo(filas, fechas, REGIONES, "DEMANDA TOTAL", "region", "mw_medios", hoja)
    df["fecha"] = df.pop("_t")
    return df[["region", "fecha", "mw_medios"]]


PARSERS = {"provincia": parsear_provincia, "tipo": parsear_tipo, "diaria": parsear_diaria}


def parsear(xlsx: bytes) -> tuple[str, pd.DataFrame]:
    """Tipo de planilla (por el nombre de la hoja) y su contenido en formato largo."""
    wb = openpyxl.load_workbook(io.BytesIO(xlsx), read_only=True)
    try:
        hojas = set(wb.sheetnames)
    finally:
        wb.close()
    for tipo, hoja in HOJAS.items():
        if hoja in hojas:
            return tipo, PARSERS[tipo](xlsx)
    raise PlanillaInvalida(f"hojas no reconocidas: {sorted(hojas)}")


# --- Bronze -> versiones ---------------------------------------------------


def version_de(archivo: str) -> str:
    """`provincia/descarga=2026-12-06/x.v2.xlsx` -> `2026-12-06.v2`."""
    m = re.search(r"descarga=(\d{4}-\d{2}-\d{2})/[^/]*?(\.v\d+)?\.(xlsx|zip)$", archivo)
    if not m:
        raise ValueError(f"ruta de bronze inesperada: {archivo}")
    return m.group(1) + (m.group(2) or "")


def ultimas_versiones(raiz_bronze: Path) -> dict[str, dict]:
    """Último evento `archivado` de cada tipo de planilla, según el manifiesto."""
    manifiesto = raiz_bronze / "manifiesto.jsonl"
    ultimas: dict[str, dict] = {}
    with open(manifiesto, encoding="utf-8") as f:
        for linea in f:
            e = json.loads(linea)
            if e["evento"] == "archivado":
                ultimas[e["tipo"]] = e  # el manifiesto es de solo agregado: gana el último
    return ultimas


def leer_version(raiz_bronze: Path, evento: dict) -> bytes:
    crudo = (raiz_bronze / evento["archivo"]).read_bytes()
    if sha256(crudo) != evento["sha256"]:
        raise PlanillaInvalida(f"{evento['archivo']}: el SHA-256 no coincide con el manifiesto")
    return extraer_xlsx(crudo)


# --- Warehouse -------------------------------------------------------------

DDL = """
CREATE TABLE IF NOT EXISTS fact_demanda_horaria (
    provincia VARCHAR NOT NULL, ts TIMESTAMPTZ NOT NULL, mwh DOUBLE NOT NULL,
    fuente VARCHAR NOT NULL, version_planilla VARCHAR NOT NULL, cargado_en TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (provincia, ts, fuente));
CREATE TABLE IF NOT EXISTS fact_demanda_horaria_tipo (
    tipo_usuario VARCHAR NOT NULL, ts TIMESTAMPTZ NOT NULL, mwh DOUBLE NOT NULL,
    version_planilla VARCHAR NOT NULL, cargado_en TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tipo_usuario, ts));
CREATE TABLE IF NOT EXISTS fact_demanda_diaria_region (
    region VARCHAR NOT NULL, fecha DATE NOT NULL, mw_medios DOUBLE NOT NULL,
    version_planilla VARCHAR NOT NULL, cargado_en TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (region, fecha));
"""

# tipo -> (tabla, columnas del DataFrame, condición que delimita lo que la carga reemplaza)
DESTINOS = {
    "provincia": ("fact_demanda_horaria", "provincia, ts, mwh, 'planilla'", "fuente = 'planilla'"),
    "tipo": ("fact_demanda_horaria_tipo", "tipo_usuario, ts, mwh", "true"),
    "diaria": ("fact_demanda_diaria_region", "region, fecha, mw_medios", "true"),
}


def conectar(ruta: Path) -> duckdb.DuckDBPyConnection:
    ruta.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(ruta))
    con.execute(f"SET TimeZone = '{ZONA}'")
    con.execute(DDL)
    return con


def cargar_dimensiones(con: duckdb.DuckDBPyConnection) -> None:
    dim = pd.DataFrame(
        [(prov, nombre, ciudad, lat, lon) for nombre, (prov, ciudad, lat, lon) in PROVINCIAS.items()],
        columns=["provincia", "nombre_planilla", "ciudad_clima", "lat", "lon"])
    puente = pd.DataFrame([(p, i) for p, ids in ENTIDADES_API.items() for i in ids],
                          columns=["provincia", "id_region"])
    con.register("_dim", dim)
    con.register("_puente", puente)
    con.execute("CREATE OR REPLACE TABLE dim_provincia AS SELECT * FROM _dim")
    con.execute("CREATE OR REPLACE TABLE provincia_entidad_api AS SELECT * FROM _puente")
    con.unregister("_dim")
    con.unregister("_puente")


def cargar(con: duckdb.DuckDBPyConnection, tipo: str, df: pd.DataFrame, version: str) -> int:
    """Reemplaza, en una transacción, el contenido de planilla de la tabla del tipo."""
    tabla, columnas, alcance = DESTINOS[tipo]
    cargado_en = datetime.now(timezone.utc).replace(microsecond=0)
    con.register("_carga", df)
    con.execute("BEGIN")
    try:
        con.execute(f"DELETE FROM {tabla} WHERE {alcance}")
        con.execute(f"INSERT INTO {tabla} SELECT {columnas}, ?, ? FROM _carga", [version, cargado_en])
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    finally:
        con.unregister("_carga")
    return len(df)


def cruzar_provincia_tipo(con: duckdb.DuckDBPyConnection) -> int:
    """Horas en que la suma de provincias no coincide con la demanda local por tipo.

    No es un error de formato: las dos planillas se publican por separado y CAMMESA
    puede corregir una sin la otra (medido el 2026-12-09: 1.008 horas de febrero y
    mayo de 2026, unos 20 MWh). Se informa; el paso 7 lo lleva al informe.
    """
    return con.execute(f"""
        WITH p AS (SELECT ts, sum(mwh) AS mwh FROM fact_demanda_horaria
                   WHERE fuente = 'planilla' GROUP BY ts),
             t AS (SELECT ts, sum(mwh) AS mwh FROM fact_demanda_horaria_tipo GROUP BY ts)
        SELECT count(*) FROM p JOIN t USING (ts) WHERE abs(p.mwh - t.mwh) > {TOLERANCIA_MWH}
    """).fetchone()[0]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--data-dir", type=Path, default=REPO_DIR / "data")
    a = p.parse_args(argv)

    raiz = a.data_dir / "bronze" / "planillas"
    versiones = ultimas_versiones(raiz)
    con = conectar(a.data_dir / "warehouse.duckdb")
    fallas = 0
    try:
        cargar_dimensiones(con)
        for tipo in PARSERS:
            if tipo not in versiones:
                log(f"silver {tipo}: sin versiones archivadas en bronze")
                fallas += 1
                continue
            e = versiones[tipo]
            version = version_de(e["archivo"])
            try:
                tipo_leido, df = parsear(leer_version(raiz, e))
                if tipo_leido != tipo:
                    raise PlanillaInvalida(f"el manifiesto dice {tipo} y el archivo es {tipo_leido}")
                n = cargar(con, tipo, df, version)
            except PlanillaInvalida as err:
                log(f"ERROR silver {tipo} {version}: {err}")
                fallas += 1
                continue
            log(f"silver {tipo} {version}: {n} filas ({e['fecha_min']} a {e['fecha_max']})")
        if {"provincia", "tipo"} <= versiones.keys():
            n = cruzar_provincia_tipo(con)
            if n:
                log(f"aviso: {n} horas en que la suma de provincias no coincide con la demanda por tipo")
    finally:
        con.close()
    log(f"silver planillas {'con errores' if fallas else 'ok'}")
    return 1 if fallas else 0


if __name__ == "__main__":
    sys.exit(main())
