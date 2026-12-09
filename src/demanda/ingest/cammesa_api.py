"""Cierre diario y relleno de la demanda cada 5 minutos de la API de CAMMESA.

`ObtieneDemandaYTemperaturaRegionByFecha` devuelve un día completo a 5 minutos
(demanda `dem` y temperatura `temp`) para cualquiera de las 35 entidades con
`id` único del catálogo, pero solo conserva unos meses de historia (al 2026-11-21, desde el
2026-03-08). Este módulo guarda cada día antes de que desaparezca.

Uso:
    python -m demanda.ingest.cammesa_api relleno [--desde AAAA-MM-DD] [--hasta AAAA-MM-DD]
    python -m demanda.ingest.cammesa_api cierre  [--dias 2] [--ventana 30]

Salidas (bajo DATA_DIR, por defecto <repo>/data):
    bronze/cammesa_api_dia/fecha=AAAA-MM-DD/<id>.json.gz       primera versión
    bronze/cammesa_api_dia/fecha=AAAA-MM-DD/<id>.v2.json.gz    si CAMMESA corrige el día
    bronze/cammesa_api_dia/catalogo/AAAA-MM-DD.json             catálogo del día
    bronze/cammesa_api_dia/manifiesto.jsonl                     un evento por línea

Eventos del manifiesto: archivado, repetido, corregido, revertido, vacio, error.
`corregido` y `revertido` llevan `cambia_dem`: la API alterna la temperatura de
algunos días entre dos variantes sin tocar la demanda, y eso no es una corrección.
El crudo nunca se sobrescribe (ver docs/adr/0002-captura-de-la-api.md).

Solo usa la biblioteca estándar, igual que captura_prevista.py.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

BASE_URL = "https://api.cammesa.com/demanda-svc/demanda/"
TZ_AR = ZoneInfo("America/Argentina/Buenos_Aires")
USER_AGENT = "electricity-demand-forecast-cierre/1.0"
REPO_DIR = Path(__file__).resolve().parents[3]

# Primer día con datos medido el 2026-11-21. Es una ventana móvil probable:
# el relleno pide desde acá y lo que ya no exista llega vacío.
PRIMER_DIA_CONOCIDO = date(2026, 3, 8)
PUNTOS_DIA_COMPLETO = 289  # 00:00 a 24:00 cada 5 minutos, ambos extremos incluidos
ESPERAS_REINTENTO_S = (5, 15, 45)
# Entidades que siempre responden vacío (fuera del SADI). Para el resto, un vacío
# puede ser pasajero: recién cuenta como definitivo al repetirse.
VACIO_ESPERADO = {23}  # Tierra del Fuego
VACIOS_DEFINITIVOS = 2
# Días hacia atrás que el cierre revisa para completar lo que falte (corridas
# perdidas con la máquina apagada). Solo consulta los días sin resultado definitivo.
VENTANA_AUTOSANABLE = 30


def resumen_puntos(datos: list[dict]) -> dict:
    """Cuenta los puntos de demanda en la grilla de 5 minutos y los que caen fuera.

    Algunos días traen lecturas sueltas de temperatura en minutos fuera de la
    grilla (p. ej. 01:13), sin `dem`. No faltan datos: sobran. `completo` mira
    solo la grilla.
    """
    grilla = {
        x["fecha"]
        for x in datos
        if "dem" in x and int(x["fecha"][14:16]) % 5 == 0 and x["fecha"][17:19] == "00"
    }
    return {
        "puntos": len(datos),
        "puntos_grilla": len(grilla),
        "puntos_fuera_grilla": len(datos) - len(grilla),
        "completo": len(grilla) == PUNTOS_DIA_COMPLETO,
    }


def dem_por_punto(datos: list[dict]) -> dict[str, float]:
    """Demanda por marca de tiempo; ignora la temperatura."""
    return {x["fecha"]: x["dem"] for x in datos if "dem" in x}


def log(msg: str) -> None:
    ahora = datetime.now(TZ_AR).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ahora}] {msg}", file=sys.stderr, flush=True)


def obtener(endpoint: str, timeout: int = 30) -> bytes:
    """GET con reintentos y espera creciente. Lanza la última excepción si todo falla."""
    req = urllib.request.Request(BASE_URL + endpoint, headers={"User-Agent": USER_AGENT})
    for i, espera in enumerate((*ESPERAS_REINTENTO_S, None), start=1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if espera is None:
                raise
            log(f"fallo {endpoint} ({e}); reintento {i} en {espera}s")
            time.sleep(espera)
    raise RuntimeError("inalcanzable")


def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def escribir_atomico(ruta: Path, contenido: bytes) -> None:
    ruta.parent.mkdir(parents=True, exist_ok=True)
    parcial = ruta.with_name(ruta.name + ".part")
    with open(parcial, "wb") as f:
        f.write(contenido)
        f.flush()
        os.fsync(f.fileno())
    parcial.rename(ruta)


@dataclass
class Bronze:
    raiz: Path
    # (fecha, id) -> SHA-256 de la última respuesta registrada; se carga una vez.
    _vigentes: dict[tuple[str, int], str] | None = field(default=None, init=False, repr=False)

    @property
    def manifiesto(self) -> Path:
        return self.raiz / "manifiesto.jsonl"

    def dir_dia(self, d: date) -> Path:
        return self.raiz / f"fecha={d.isoformat()}"

    def versiones(self, d: date, id_region: int) -> list[Path]:
        """Versiones guardadas de un (día, región), de la más vieja a la más nueva."""
        dir_dia = self.dir_dia(d)
        if not dir_dia.exists():
            return []
        primera = dir_dia / f"{id_region}.json.gz"
        otras = sorted(
            dir_dia.glob(f"{id_region}.v*.json.gz"),
            key=lambda p: int(p.name.split(".")[1][1:]),
        )
        return ([primera] if primera.exists() else []) + otras

    def ruta_nueva_version(self, d: date, id_region: int) -> Path:
        n = len(self.versiones(d, id_region))
        nombre = f"{id_region}.json.gz" if n == 0 else f"{id_region}.v{n + 1}.json.gz"
        return self.dir_dia(d) / nombre

    def vistos(self) -> set[tuple[str, int]]:
        """(fecha, id) con un resultado definitivo.

        Cuentan archivado, repetido y corregido. Un vacío cuenta si la entidad está
        en VACIO_ESPERADO o si ya se repitió VACIOS_DEFINITIVOS veces. Un error
        nunca cuenta: se reintenta en la próxima corrida.
        """
        res: set[tuple[str, int]] = set()
        vacios: dict[tuple[str, int], int] = {}
        if not self.manifiesto.exists():
            return res
        with open(self.manifiesto, encoding="utf-8") as f:
            for linea in f:
                e = json.loads(linea)
                clave = (e["fecha"], e["id_region"])
                if e["evento"] == "vacio":
                    vacios[clave] = vacios.get(clave, 0) + 1
                    if e["id_region"] in VACIO_ESPERADO or vacios[clave] >= VACIOS_DEFINITIVOS:
                        res.add(clave)
                elif e["evento"] != "error":
                    res.add(clave)
        return res

    def vigente(self, d: date, id_region: int) -> str | None:
        """SHA-256 de lo último que devolvió la API para (día, región), según el manifiesto.

        No siempre es la versión más nueva en disco: si la API vuelve a una
        variante anterior (`revertido`), la vigente es esa.
        """
        if self._vigentes is None:
            self._vigentes = {}
            if self.manifiesto.exists():
                with open(self.manifiesto, encoding="utf-8") as f:
                    for linea in f:
                        e = json.loads(linea)
                        if "sha256" in e:
                            self._vigentes[(e["fecha"], e["id_region"])] = e["sha256"]
        return self._vigentes.get((d.isoformat(), id_region))

    def agregar(self, evento: dict) -> None:
        self.manifiesto.parent.mkdir(parents=True, exist_ok=True)
        with open(self.manifiesto, "a", encoding="utf-8") as f:
            f.write(json.dumps(evento, ensure_ascii=False) + "\n")
        if self._vigentes is not None and "sha256" in evento:
            self._vigentes[(evento["fecha"], evento["id_region"])] = evento["sha256"]


def catalogo(bronze: Bronze, hoy: date) -> list[dict]:
    """Baja el catálogo, lo guarda una vez por día y devuelve las entidades con id único."""
    crudo = obtener("RegionesDemanda")
    ruta = bronze.raiz / "catalogo" / f"{hoy.isoformat()}.json"
    if not ruta.exists():
        escribir_atomico(ruta, crudo)
    unicas: dict[int, dict] = {}
    for r in json.loads(crudo):
        unicas.setdefault(r["id"], r)  # el id 425 figura dos veces
    return list(unicas.values())


def guardar_dia(bronze: Bronze, d: date, region: dict) -> str:
    """Baja y guarda un (día, región). Devuelve el evento registrado."""
    id_region = region["id"]
    endpoint = f"ObtieneDemandaYTemperaturaRegionByFecha?id_region={id_region}&fecha={d.isoformat()}"
    base = {
        "fecha": d.isoformat(),
        "id_region": id_region,
        "region": region.get("nombre"),
        "capturado_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    try:
        crudo = obtener(endpoint)
        datos = json.loads(crudo)
    except Exception as e:  # noqa: BLE001 - se registra y se reintenta en la próxima corrida
        bronze.agregar({**base, "evento": "error", "detalle": str(e)[:300]})
        return "error"

    if not datos:
        bronze.agregar({**base, "evento": "vacio"})
        return "vacio"

    hash_nuevo = sha256(crudo)
    # Versiones guardadas por hash (son pocas por día y región).
    guardadas: dict[str, tuple[Path, bytes]] = {}
    for ruta_v in bronze.versiones(d, id_region):
        contenido = gzip.decompress(ruta_v.read_bytes())
        guardadas.setdefault(sha256(contenido), (ruta_v, contenido))  # la más vieja si se repite

    if guardadas:
        hash_vigente = bronze.vigente(d, id_region)
        if hash_vigente not in guardadas:  # manifiesto sin ese hash: usar la más nueva
            hash_vigente = sha256(gzip.decompress(bronze.versiones(d, id_region)[-1].read_bytes()))
        if hash_nuevo == hash_vigente:
            bronze.agregar({**base, "evento": "repetido", "sha256": hash_nuevo})
            return "repetido"
        datos_vigentes = json.loads(guardadas[hash_vigente][1])
        cambia_dem = dem_por_punto(datos) != dem_por_punto(datos_vigentes)
        if hash_nuevo in guardadas:
            # La API volvió a una variante ya guardada: no se escribe otro archivo.
            ruta_igual = guardadas[hash_nuevo][0]
            bronze.agregar({**base, "evento": "revertido", "cambia_dem": cambia_dem,
                            "archivo": str(ruta_igual.relative_to(bronze.raiz)),
                            "sha256": hash_nuevo, "bytes": len(crudo), **resumen_puntos(datos)})
            return "revertido"

    ruta = bronze.ruta_nueva_version(d, id_region)
    escribir_atomico(ruta, gzip.compress(crudo))
    evento = "corregido" if guardadas else "archivado"
    bronze.agregar(
        {
            **base,
            "evento": evento,
            **({"cambia_dem": cambia_dem} if guardadas else {}),
            "archivo": str(ruta.relative_to(bronze.raiz)),
            "sha256": hash_nuevo,
            "bytes": len(crudo),
            **resumen_puntos(datos),
        }
    )
    return evento


def dias(desde: date, hasta: date) -> list[date]:
    return [desde + timedelta(days=i) for i in range((hasta - desde).days + 1)]


def correr(
    bronze: Bronze,
    fechas: list[date],
    saltar_vistos: bool,
    pausa: float,
    releer: frozenset[date] = frozenset(),
) -> dict[str, int]:
    """Consulta cada (día, entidad) de `fechas`.

    Con `saltar_vistos`, omite los que ya tienen un resultado definitivo en el
    manifiesto, salvo los días de `releer`, que se consultan siempre.
    """
    hoy = datetime.now(TZ_AR).date()
    regiones = catalogo(bronze, hoy)
    vistos = bronze.vistos() if saltar_vistos else set()
    cuenta: dict[str, int] = {}
    pendientes = [
        (d, r)
        for d in fechas
        for r in regiones
        if d in releer or (d.isoformat(), r["id"]) not in vistos
    ]
    log(f"{len(fechas)} días × {len(regiones)} entidades; {len(pendientes)} pendientes")
    for i, (d, r) in enumerate(pendientes, start=1):
        ev = guardar_dia(bronze, d, r)
        cuenta[ev] = cuenta.get(ev, 0) + 1
        if i % 500 == 0:
            log(f"progreso {i}/{len(pendientes)}: {cuenta}")
        if pausa:
            time.sleep(pausa)
    return cuenta


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("accion", choices=["relleno", "cierre"])
    p.add_argument("--data-dir", type=Path, default=REPO_DIR / "data")
    p.add_argument("--desde", type=date.fromisoformat, default=PRIMER_DIA_CONOCIDO)
    p.add_argument("--hasta", type=date.fromisoformat, help="por defecto, ayer")
    p.add_argument("--dias", type=int, default=2,
                   help="cierre: cuántos días hacia atrás releer (el cron usa 30 los domingos)")
    p.add_argument("--ventana", type=int, default=VENTANA_AUTOSANABLE,
                   help="cierre: cuántos días hacia atrás completar si faltan")
    p.add_argument("--pausa", type=float, default=0.5, help="segundos entre consultas")
    a = p.parse_args(argv)

    bronze = Bronze(a.data_dir / "bronze" / "cammesa_api_dia")
    ayer = datetime.now(TZ_AR).date() - timedelta(days=1)

    if a.accion == "relleno":
        # Retomable: saltea lo que ya tiene un resultado definitivo en el manifiesto.
        cuenta = correr(bronze, dias(a.desde, a.hasta or ayer), saltar_vistos=True, pausa=a.pausa)
    else:
        # Relee siempre D-1 … D-n: detecta correcciones tardías de la fuente.
        # Además completa los días de la ventana sin resultado definitivo: si el
        # cron no corrió (máquina apagada), el próximo cierre recupera el hueco.
        releer = frozenset(dias(ayer - timedelta(days=a.dias - 1), ayer))
        fechas = dias(ayer - timedelta(days=max(a.dias, a.ventana) - 1), ayer)
        cuenta = correr(bronze, fechas, saltar_vistos=True, pausa=a.pausa, releer=releer)

    # «<acción> ok» solo si no hubo errores: los que fallaron se reintentan en la
    # próxima corrida, pero el log no debe decir que todo salió bien.
    log(f"{a.accion} {'con errores' if 'error' in cuenta else 'ok'}: {cuenta}")
    # Error solo si nada se pudo guardar (cron lo registra en el log).
    return 1 if cuenta and set(cuenta) == {"error"} else 0


if __name__ == "__main__":
    sys.exit(main())
