import gzip
import json
from datetime import date, datetime, time, timedelta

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
    (ev,) = [e for e in eventos(tmp_path) if e["evento"] == "corregido"]
    assert ev["cambia_dem"] is True


def test_variantes_que_alternan_no_crean_versiones_nuevas(tmp_path, fuente):
    """La API alterna la temperatura entre dos variantes (visto en nov-dic 2026)."""
    respuestas, _ = fuente
    bronze = api.Bronze(tmp_path / "bronze" / "cammesa_api_dia")
    region, d = CATALOGO[0], date(2026, 11, 20)
    a = dia_api(100)
    b = [{**x, "temp": 25.0} for x in a] + [{"fecha": "2026-11-20T00:13:00.000-0300", "temp": 24.4}]

    resultados = []
    for variante in (a, b, a, a, b):
        respuestas[(1002, "2026-11-20")] = variante
        resultados.append(api.guardar_dia(bronze, d, region))

    assert resultados == ["archivado", "corregido", "revertido", "repetido", "revertido"]
    assert [p.name for p in bronze.versiones(d, 1002)] == ["1002.json.gz", "1002.v2.json.gz"]
    cambios = [e for e in eventos(tmp_path) if e["evento"] in ("corregido", "revertido")]
    assert [e["cambia_dem"] for e in cambios] == [False, False, False]  # solo temperatura
    assert ("2026-11-20", 1002) in bronze.vistos()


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


# El cierre calcula su ventana desde `datetime.now()`. Se fija «hoy» para que el
# test sepa qué fechas va a pedir; la fecha concreta no importa.
HOY = date(2026, 11, 28)
CIERRE = ["cierre", "--dias", "2", "--ventana", "5", "--pausa", "0"]  # ventana D-5 … D-1


def d(n: int) -> date:
    """D−n: d(1) es ayer."""
    return HOY - timedelta(days=n)


class _Reloj(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime.combine(HOY, time(4), tzinfo=tz)


def fechas_pedidas(llamadas: list[str], id_region: int) -> set[date]:
    return {
        date.fromisoformat(q.split("fecha=")[1])
        for q in llamadas
        if f"id_region={id_region}&" in q
    }


def test_cierre_completa_dias_faltantes(tmp_path, fuente, monkeypatch):
    """Máquina apagada dos noches: el próximo cierre baja el hueco y no relee lo visto."""
    respuestas, llamadas = fuente
    monkeypatch.setattr(api, "datetime", _Reloj)
    bronze = api.Bronze(tmp_path / "bronze" / "cammesa_api_dia")
    for n in range(1, 6):
        respuestas[(1002, d(n).isoformat())] = dia_api(100)
    api.guardar_dia(bronze, d(5), CATALOGO[0])  # D-5 visto; D-4 y D-3 faltan
    llamadas.clear()

    api.main([*CIERRE, "--data-dir", str(tmp_path)])

    assert fechas_pedidas(llamadas, 1002) == {d(4), d(3), d(2), d(1)}
    assert bronze.versiones(d(4), 1002)


def test_cierre_sin_huecos_solo_relee_los_recientes(tmp_path, fuente, monkeypatch):
    respuestas, llamadas = fuente
    monkeypatch.setattr(api, "datetime", _Reloj)
    for n in range(1, 6):
        for rid in (1002, 425):  # con datos: un vacío recién es definitivo al segundo
            respuestas[(rid, d(n).isoformat())] = dia_api(100)
    api.main([*CIERRE, "--data-dir", str(tmp_path)])  # completa la ventana
    llamadas.clear()

    api.main([*CIERRE, "--data-dir", str(tmp_path)])

    assert fechas_pedidas(llamadas, 1002) == {d(2), d(1)}  # D-1 y D-2 se releen siempre
    assert fechas_pedidas(llamadas, 425) == {d(2), d(1)}
