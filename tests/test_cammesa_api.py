import gzip
import json
from datetime import date

import pytest

from demanda.ingest import cammesa_api as api

CATALOGO = [
    {"id": 1002, "nombre": "Total del SADI"},
    {"id": 425, "nombre": "Buenos Aires"},
    {"id": 425, "nombre": "Provincia de Buenos Aires"},  # duplicado real del catálogo
    {"id": 23, "nombre": "Tierra del Fuego"},
]


def dia_api(valor: int, puntos: int = 289) -> list[dict]:
    """Día real a 5 minutos: 00:00 a 24:00 (= 21/11 00:00), 289 puntos."""
    fechas = [f"2026-11-20T{m // 60:02d}:{m % 60:02d}:00.000-0300" for m in range(0, 24 * 60, 5)]
    fechas.append("2026-11-21T00:00:00.000-0300")
    return [{"fecha": f, "dem": valor} for f in fechas[:puntos]]


@pytest.fixture
def fuente(monkeypatch):
    """Simula la API: respuestas[(id, fecha)] -> lista; Tierra del Fuego vacía."""
    respuestas: dict[tuple[int, str], list] = {}
    llamadas: list[str] = []

    def obtener(endpoint: str, timeout: int = 30) -> bytes:
        llamadas.append(endpoint)
        if endpoint == "RegionesDemanda":
            return json.dumps(CATALOGO).encode()
        q = dict(kv.split("=") for kv in endpoint.split("?")[1].split("&"))
        datos = respuestas.get((int(q["id_region"]), q["fecha"]), [])
        return json.dumps(datos).encode()

    monkeypatch.setattr(api, "obtener", obtener)
    return respuestas, llamadas


def eventos(data_dir):
    m = data_dir / "bronze" / "cammesa_api_dia" / "manifiesto.jsonl"
    return [json.loads(x) for x in m.read_text().splitlines()]


def test_relleno_archiva_y_marca_vacios(tmp_path, fuente):
    respuestas, _ = fuente
    for rid in (1002, 425):
        respuestas[(rid, "2026-11-20")] = dia_api(100)

    api.main(["relleno", "--data-dir", str(tmp_path), "--desde", "2026-11-20",
              "--hasta", "2026-11-20", "--pausa", "0"])

    ev = {(e["id_region"], e["evento"]) for e in eventos(tmp_path)}
    assert ev == {(1002, "archivado"), (425, "archivado"), (23, "vacio")}
    archivo = tmp_path / "bronze/cammesa_api_dia/fecha=2026-11-20/1002.json.gz"
    assert json.loads(gzip.decompress(archivo.read_bytes())) == dia_api(100)
    assert all(e["completo"] for e in eventos(tmp_path) if e["evento"] == "archivado")


def test_relleno_es_retomable_e_idempotente(tmp_path, fuente):
    respuestas, llamadas = fuente
    for rid in (1002, 425):
        respuestas[(rid, "2026-11-20")] = dia_api(100)
    args = ["relleno", "--data-dir", str(tmp_path), "--desde", "2026-11-20",
            "--hasta", "2026-11-20", "--pausa", "0"]

    api.main(args)
    n_eventos = len(eventos(tmp_path))
    llamadas.clear()
    api.main(args)

    assert llamadas == ["RegionesDemanda"]  # nada pendiente: solo el catálogo
    assert len(eventos(tmp_path)) == n_eventos


def test_cierre_no_pisa_y_versiona_correcciones(tmp_path, fuente, monkeypatch):
    respuestas, _ = fuente
    bronze = api.Bronze(tmp_path / "bronze" / "cammesa_api_dia")
    region = {"id": 1002, "nombre": "Total del SADI"}
    d = date(2026, 11, 20)

    respuestas[(1002, "2026-11-20")] = dia_api(100)
    assert api.guardar_dia(bronze, d, region) == "archivado"
    assert api.guardar_dia(bronze, d, region) == "repetido"

    respuestas[(1002, "2026-11-20")] = dia_api(101)  # CAMMESA corrige el día
    assert api.guardar_dia(bronze, d, region) == "corregido"

    v = bronze.versiones(d, 1002)
    assert [p.name for p in v] == ["1002.json.gz", "1002.v2.json.gz"]
    assert json.loads(gzip.decompress(v[0].read_bytes())) == dia_api(100)  # original intacto


def test_dia_incompleto_se_marca(tmp_path, fuente):
    respuestas, _ = fuente
    respuestas[(1002, "2026-03-08")] = dia_api(100, puntos=288)
    bronze = api.Bronze(tmp_path / "bronze" / "cammesa_api_dia")

    api.guardar_dia(bronze, date(2026, 3, 8), {"id": 1002, "nombre": "Total del SADI"})

    (e,) = eventos(tmp_path)
    assert e["puntos"] == 288 and e["completo"] is False


def test_error_se_reintenta_en_la_proxima_corrida(tmp_path, monkeypatch):
    def falla(endpoint, timeout=30):
        if endpoint == "RegionesDemanda":
            return json.dumps(CATALOGO[:1]).encode()
        raise ConnectionError("caída")

    monkeypatch.setattr(api, "obtener", falla)
    bronze = api.Bronze(tmp_path / "bronze" / "cammesa_api_dia")
    assert api.guardar_dia(bronze, date(2026, 11, 20), CATALOGO[0]) == "error"
    assert bronze.vistos() == set()  # un error no cuenta como visto


def test_puntos_fuera_de_grilla_no_rompen_completo(tmp_path, fuente):
    respuestas, _ = fuente
    datos = [{"fecha": f"2026-11-20T{m // 60:02d}:{m % 60:02d}:00.000-0300", "dem": 100}
             for m in range(0, 24 * 60, 5)]
    datos.append({"fecha": "2026-11-21T00:00:00.000-0300", "dem": 100})  # punto 289: 24:00
    datos.append({"fecha": "2026-11-20T01:13:00.000-0300", "temp": 25.9})  # lectura suelta
    respuestas[(1002, "2026-11-20")] = datos
    bronze = api.Bronze(tmp_path / "bronze" / "cammesa_api_dia")

    api.guardar_dia(bronze, date(2026, 11, 20), {"id": 1002, "nombre": "Total del SADI"})

    (e,) = eventos(tmp_path)
    assert (e["puntos"], e["puntos_grilla"], e["puntos_fuera_grilla"]) == (290, 289, 1)
    assert e["completo"] is True


def test_vacio_pasajero_se_reintenta(tmp_path, fuente):
    bronze = api.Bronze(tmp_path / "bronze" / "cammesa_api_dia")
    d, sadi = date(2026, 11, 20), {"id": 1002, "nombre": "Total del SADI"}

    assert api.guardar_dia(bronze, d, sadi) == "vacio"
    assert api.guardar_dia(bronze, d, {"id": 23, "nombre": "Tierra del Fuego"}) == "vacio"
    assert bronze.vistos() == {("2026-11-20", 23)}  # TDF es definitivo; el SADI, no

    assert api.guardar_dia(bronze, d, sadi) == "vacio"
    assert ("2026-11-20", 1002) in bronze.vistos()  # el segundo vacío lo vuelve definitivo


def test_log_no_dice_ok_si_hay_errores(tmp_path, monkeypatch, capsys):
    def falla(endpoint, timeout=30):
        if endpoint == "RegionesDemanda":
            return json.dumps(CATALOGO[:1]).encode()
        raise ConnectionError("caída")

    monkeypatch.setattr(api, "obtener", falla)
    assert api.main(["cierre", "--data-dir", str(tmp_path), "--dias", "1", "--pausa", "0"]) == 1
    err = capsys.readouterr().err
    assert "cierre con errores" in err and "cierre ok" not in err
