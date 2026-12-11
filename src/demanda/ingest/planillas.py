"""Descarga y validación de las planillas de demanda de CAMMESA.

CAMMESA publica tres planillas que traen la historia completa en cada versión
(instantáneas, no incrementos). Los enlaces llevan un token que cambia en cada
carga de la página, y los *slugs* no dicen lo que contienen:

    slug                           página              contenido real
    demanda-horaria-por-tipo       Informe Síntesis    horaria por provincia (MWh)
    demanda-horaria                Informe Síntesis    horaria por tipo de usuario (MWh)
    base-demanda-diaria-2017-2021  Covid-19 / demanda  diaria por región, ZIP con un XLSX (MW)

Por eso el tipo se decide por el contenido (`identificar`), nunca por el slug.

Uso:
    python -m demanda.ingest.planillas [--cada-dias 7] [--forzar]

Salidas (bajo DATA_DIR, por defecto <repo>/data):
    bronze/planillas/<tipo>/descarga=AAAA-MM-DD/<slug>.<xlsx|zip>   solo si el SHA-256 es nuevo
                                                                    (.v2, .v3… si ya hay otra ese día)
    bronze/planillas/_rechazados/descarga=AAAA-MM-DD/<slug>.<ext>   lo que no pasó la validación
    bronze/planillas/manifiesto.jsonl                               un evento por línea

Eventos del manifiesto: archivado, repetido, invalido, error.
El crudo se guarda tal como llega (el ZIP no se descomprime).
"""

from __future__ import annotations

import argparse
import html
import io
import json
import re
import sys
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

import openpyxl

from demanda.ingest.cammesa_api import REPO_DIR, TZ_AR, escribir_atomico, log, sha256

USER_AGENT = "electricity-demand-forecast-planillas/1.0"
PAGINA_SINTESIS = "https://cammesaweb.cammesa.com/estadistica-informe-sintesis-mem/"
# La entrada se vuelve a publicar cada mes con otra fecha en la URL; sin fecha,
# el sitio redirige a la más reciente.
PAGINA_DIARIA = (
    "https://cammesaweb.cammesa.com/"
    "covid-19-comportamiento-de-la-demanda-de-energia-electrica-en-el-mem/"
)
# (página, slug). El tipo esperado sirve solo para avisar si CAMMESA cambia el cruce.
FUENTES: dict[str, tuple[str, str]] = {
    "provincia": (PAGINA_SINTESIS, "demanda-horaria-por-tipo"),
    "tipo": (PAGINA_SINTESIS, "demanda-horaria"),
    "diaria": (PAGINA_DIARIA, "base-demanda-diaria-2017-2021"),
}
ESPERAS_REINTENTO_S = (5, 15, 45)

Tipo = Literal["provincia", "tipo", "diaria"]

PROVINCIAS = (
    "BUENOS AIRES", "CATAMARCA", "CHACO", "CHUBUT", "CORDOBA", "CORRIENTES",
    "ENTRE RIOS", "FORMOSA", "JUJUY", "LA PAMPA", "LA RIOJA", "MENDOZA",
    "MISIONES", "NEUQUEN", "RIO NEGRO", "SALTA", "SAN JUAN", "SAN LUIS",
    "SANTA CRUZ", "SANTA FE", "SGO.DEL ESTERO", "TUCUMAN",
)
COLUMNAS_HORARIAS = ("AÑO", "MES", "N° MES", "N° DIA", "TIPO DIA", "DIA", "FECHA", "HORA")


class PlanillaInvalida(ValueError):
    """El archivo no tiene la forma esperada: el pipeline no debe cargarlo."""


# --- Red -------------------------------------------------------------------


def bajar(url: str, timeout: int = 120) -> bytes:
    """GET con reintentos y espera creciente. Lanza la última excepción si todo falla."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for i, espera in enumerate((*ESPERAS_REINTENTO_S, None), start=1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if espera is None:
                raise
            log(f"fallo {url} ({e}); reintento {i} en {espera}s")
            time.sleep(espera)
    raise RuntimeError("inalcanzable")


def resolver_enlace(pagina: str, slug: str) -> str:
    """URL de descarga (con token) del botón cuyo slug es exactamente `slug`.

    `/download/demanda-horaria/` no debe confundirse con
    `/download/demanda-horaria-por-tipo/`: se exige la barra después del slug.
    """
    patron = rf'data-downloadurl="([^"]*/download/{re.escape(slug)}/[^"]*)"'
    urls = {html.unescape(u) for u in re.findall(patron, pagina)}
    if len(urls) != 1:
        raise PlanillaInvalida(f"slug {slug!r}: {len(urls)} enlaces en la página (se esperaba 1)")
    return urls.pop()


# --- Validación ------------------------------------------------------------


def extraer_xlsx(crudo: bytes) -> bytes:
    """El XLSX dentro del crudo: el crudo mismo, o el único .xlsx de un ZIP."""
    try:
        z = zipfile.ZipFile(io.BytesIO(crudo))
    except zipfile.BadZipFile:
        # Sin token válido, el sitio responde 200 con una página HTML.
        raise PlanillaInvalida(f"no es XLSX ni ZIP (empieza con {crudo[:15]!r})") from None
    nombres = z.namelist()
    if "[Content_Types].xml" in nombres:
        return crudo
    xlsx = [n for n in nombres if n.lower().endswith(".xlsx")]
    if len(xlsx) != 1:
        raise PlanillaInvalida(f"ZIP sin un único .xlsx: {nombres}")
    return z.read(xlsx[0])


def encabezado(ws, max_filas: int = 10) -> tuple[int, list[str]]:
    """Fila del encabezado (la que empieza con «AÑO») y sus nombres de columna."""
    for i, fila in enumerate(ws.iter_rows(max_row=max_filas, values_only=True), start=1):
        if fila and fila[0] == "AÑO":
            return i, [str(c).strip() if c is not None else "" for c in fila]
    raise PlanillaInvalida(f"hoja {ws.title!r}: sin fila de encabezado que empiece con «AÑO»")


def exigir(columnas: list[str], requeridas, hoja: str) -> None:
    faltan = [c for c in requeridas if c not in columnas]
    if faltan:
        raise PlanillaInvalida(f"hoja {hoja!r}: faltan columnas {faltan}")


@dataclass
class Resumen:
    tipo: Tipo
    hoja: str
    filas: int
    fecha_min: str
    fecha_max: str


def identificar(xlsx: bytes) -> Resumen:
    """Decide el tipo de planilla por su contenido y valida su esquema.

    Lanza PlanillaInvalida si no reconoce el archivo o si le falta algo: si la
    fuente cambia el formato, la ingesta tiene que fallar, no cargar basura.
    """
    try:
        wb = openpyxl.load_workbook(io.BytesIO(xlsx), read_only=True, data_only=True)
    except Exception as e:  # noqa: BLE001 - cualquier fallo de lectura es un archivo inválido
        raise PlanillaInvalida(f"openpyxl no puede abrirlo: {e}") from None
    try:
        hojas = wb.sheetnames
        if "Demanda por Provincia" in hojas:
            tipo, hoja, col_fecha = "provincia", "Demanda por Provincia", "FECHA"
            requeridas = (*COLUMNAS_HORARIAS, *PROVINCIAS, "TOTAL")
        elif "Demanda por Tipo" in hojas:
            tipo, hoja, col_fecha = "tipo", "Demanda por Tipo", "FECHA"
            requeridas = (*COLUMNAS_HORARIAS, "Gran Usuario MEM")
        elif {"Datos Región", "Datos Tipo Usuario"} <= set(hojas):
            tipo, hoja, col_fecha = "diaria", "Datos Región", "Fecha"
            requeridas = ("AÑO", "MES", "Fecha", "Tipo día", "DEMANDA TOTAL")
        else:
            raise PlanillaInvalida(f"hojas no reconocidas: {hojas}")

        ws = wb[hoja]
        fila_enc, columnas = encabezado(ws)
        exigir(columnas, requeridas, hoja)
        i = columnas.index(col_fecha)
        fechas = [
            f for (f,) in ws.iter_rows(min_row=fila_enc + 1, min_col=i + 1, max_col=i + 1,
                                       values_only=True)
            if f is not None
        ]
        if not fechas or not all(isinstance(f, datetime) for f in fechas):
            raise PlanillaInvalida(f"hoja {hoja!r}: columna {col_fecha!r} vacía o con valores que no son fechas")
        return Resumen(tipo, hoja, len(fechas), min(fechas).date().isoformat(),
                       max(fechas).date().isoformat())
    finally:
        wb.close()


# --- Bronze ----------------------------------------------------------------


@dataclass
class Bronze:
    raiz: Path

    @property
    def manifiesto(self) -> Path:
        return self.raiz / "manifiesto.jsonl"

    def eventos(self) -> list[dict]:
        if not self.manifiesto.exists():
            return []
        with open(self.manifiesto, encoding="utf-8") as f:
            return [json.loads(x) for x in f]

    def hashes(self) -> set[str]:
        return {e["sha256"] for e in self.eventos() if e["evento"] == "archivado"}

    def ultima_revision_ok(self) -> datetime | None:
        """Última corrida en la que las tres planillas quedaron archivadas o repetidas."""
        por_corrida: dict[str, set[str]] = {}
        for e in self.eventos():
            if e["evento"] in ("archivado", "repetido"):
                por_corrida.setdefault(e["corrida_utc"], set()).add(e["slug"])
        completas = [c for c, slugs in por_corrida.items() if len(slugs) == len(FUENTES)]
        return datetime.fromisoformat(max(completas)) if completas else None

    def agregar(self, evento: dict) -> None:
        self.manifiesto.parent.mkdir(parents=True, exist_ok=True)
        with open(self.manifiesto, "a", encoding="utf-8") as f:
            f.write(json.dumps(evento, ensure_ascii=False) + "\n")


def extension(crudo: bytes) -> str:
    try:
        es_xlsx = "[Content_Types].xml" in zipfile.ZipFile(io.BytesIO(crudo)).namelist()
    except zipfile.BadZipFile:
        return "bin"
    return "xlsx" if es_xlsx else "zip"


def ruta_libre(carpeta: Path, slug: str, ext: str) -> Path:
    """`<slug>.<ext>`, o `<slug>.v2.<ext>`, `.v3`… si ya existe: bronze nunca se pisa.

    Pasa si dos versiones nuevas llegan el mismo día (p. ej. `make planillas`
    después del cron, con una publicación de CAMMESA en el medio).
    """
    ruta, n = carpeta / f"{slug}.{ext}", 1
    while ruta.exists():
        n += 1
        ruta = carpeta / f"{slug}.v{n}.{ext}"
    return ruta


def guardar(bronze: Bronze, tipo_esperado: str, pagina_url: str, slug: str,
            paginas: dict[str, str], corrida: str, hoy: date) -> str:
    """Resuelve, baja, valida y guarda una planilla. Devuelve el evento registrado."""
    base = {"slug": slug, "tipo_esperado": tipo_esperado, "pagina": pagina_url,
            "corrida_utc": corrida}
    try:
        if pagina_url not in paginas:
            paginas[pagina_url] = bajar(pagina_url).decode("utf-8", errors="replace")
        url = resolver_enlace(paginas[pagina_url], slug)
        crudo = bajar(url)
    except PlanillaInvalida as e:
        bronze.agregar({**base, "evento": "invalido", "detalle": str(e)[:300]})
        return "invalido"
    except Exception as e:  # noqa: BLE001 - se registra y se reintenta en la próxima corrida
        bronze.agregar({**base, "evento": "error", "detalle": str(e)[:300]})
        return "error"

    h = sha256(crudo)
    nombre = f"{slug}.{extension(crudo)}"
    descarga = f"descarga={hoy.isoformat()}"
    try:
        r = identificar(extraer_xlsx(crudo))
    except PlanillaInvalida as e:
        ruta = bronze.raiz / "_rechazados" / descarga / nombre
        if not ruta.exists():
            escribir_atomico(ruta, crudo)  # evidencia para adaptar el parser
        bronze.agregar({**base, "evento": "invalido", "sha256": h, "bytes": len(crudo),
                        "archivo": str(ruta.relative_to(bronze.raiz)), "detalle": str(e)[:300]})
        return "invalido"

    if r.tipo != tipo_esperado:
        log(f"aviso: el slug {slug} trae «{r.tipo}», se esperaba «{tipo_esperado}»; se guarda como {r.tipo}")
    datos = {"tipo": r.tipo, "sha256": h, "bytes": len(crudo), "hoja": r.hoja,
             "filas": r.filas, "fecha_min": r.fecha_min, "fecha_max": r.fecha_max}

    if h in bronze.hashes():
        bronze.agregar({**base, "evento": "repetido", **datos})
        return "repetido"

    ruta = ruta_libre(bronze.raiz / r.tipo / descarga, slug, extension(crudo))
    escribir_atomico(ruta, crudo)
    bronze.agregar({**base, "evento": "archivado", "url": url,
                    "archivo": str(ruta.relative_to(bronze.raiz)), **datos})
    log(f"nueva versión {r.tipo}: {r.fecha_min} a {r.fecha_max}, {r.filas} filas")
    return "archivado"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--data-dir", type=Path, default=REPO_DIR / "data")
    p.add_argument("--cada-dias", type=int, default=7,
                   help="no hace nada si la última revisión completa es más reciente "
                        "(el cron la llama a diario: si la máquina estuvo apagada, recupera)")
    p.add_argument("--forzar", action="store_true", help="revisar aunque no haya pasado el plazo")
    a = p.parse_args(argv)

    bronze = Bronze(a.data_dir / "bronze" / "planillas")
    ahora = datetime.now(timezone.utc).replace(microsecond=0)
    ultima = bronze.ultima_revision_ok()
    if not a.forzar and ultima and ahora - ultima < timedelta(days=a.cada_dias):
        log(f"planillas al día: última revisión completa {ultima.isoformat()}")
        return 0

    hoy = datetime.now(TZ_AR).date()
    paginas: dict[str, str] = {}  # cada página se baja una sola vez por corrida
    cuenta: dict[str, int] = {}
    for tipo, (pagina_url, slug) in FUENTES.items():
        ev = guardar(bronze, tipo, pagina_url, slug, paginas, ahora.isoformat(), hoy)
        cuenta[ev] = cuenta.get(ev, 0) + 1

    fallas = cuenta.get("error", 0) + cuenta.get("invalido", 0)
    log(f"planillas {'con errores' if fallas else 'ok'}: {cuenta}")
    return 1 if fallas else 0


if __name__ == "__main__":
    sys.exit(main())
