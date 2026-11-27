import csv
import json

import pytest

from demanda.ingest import captura_prevista as cp


def respuesta(dia: str, prevista: int) -> list[dict]:
    """Día en curso: puntos cada 5 min; demPrevista solo en las horas en punto."""
    puntos = []
    for m in range(0, 24 * 60 + 5, 5):
        h, mi = divmod(m, 60)
        fecha = f"{dia}T{h:02d}:{mi:02d}:00.000-0300" if h < 24 else "2026-11-21T00:00:00.000-0300"
        p = {"fecha": fecha, "demHoy": 15000}
        if mi == 0:
            p["demPrevista"] = prevista
        puntos.append(p)
    return puntos


@pytest.fixture
def api(monkeypatch):
    estado = {"dia": "2026-11-20", "prevista": 16000}

    def obtener(endpoint, intentos=3, timeout=30):
        return json.dumps(respuesta(estado["dia"], estado["prevista"])).encode()

    monkeypatch.setattr(cp, "obtener", obtener)
    return estado


def filas(tmp_path):
    with open(tmp_path / "silver_staging" / "pronostico_oficial.csv", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_captura_guarda_las_25_horas_de_cada_region(tmp_path, api):
    assert cp.main(["capturar", "--data-dir", str(tmp_path)]) == 0
    f = filas(tmp_path)
    assert len(f) == 25 * len(cp.REGIONES_CON_PREVISTA)
    # El punto de las 24:00 conserva su fecha objetivo (D+1 00:00).
    assert sum(r["fecha_objetivo"].startswith("2026-11-21") for r in f) == len(cp.REGIONES_CON_PREVISTA)


def test_corrida_repetida_no_duplica_filas(tmp_path, api):
    cp.main(["capturar", "--data-dir", str(tmp_path)])
    n = len(filas(tmp_path))
    cp.main(["capturar", "--data-dir", str(tmp_path)])  # misma respuesta

    assert len(filas(tmp_path)) == n
    man = (tmp_path / "bronze/cammesa_api/manifiesto.jsonl").read_text().splitlines()
    eventos = [json.loads(x)["evento"] for x in man]
    assert eventos.count("repetido") == len(cp.REGIONES_CON_PREVISTA)


def test_revision_del_pronostico_se_guarda(tmp_path, api):
    cp.main(["capturar", "--data-dir", str(tmp_path)])
    api["prevista"] = 16500  # CAMMESA revisa el pronóstico
    cp.main(["capturar", "--data-dir", str(tmp_path)])
    assert len(filas(tmp_path)) == 2 * 25 * len(cp.REGIONES_CON_PREVISTA)


def test_carpeta_usa_el_dia_de_la_respuesta(tmp_path, api):
    api["dia"] = "2026-11-19"  # p. ej. consulta 00:00:30 que todavía trae el día anterior
    cp.main(["capturar", "--data-dir", str(tmp_path)])
    assert [p.name for p in (tmp_path / "bronze/cammesa_api").iterdir() if p.is_dir()] == ["2026-11-19"]


def test_log_no_dice_ok_si_fallan_regiones(tmp_path, api, monkeypatch, capsys):
    def falla(endpoint, intentos=3, timeout=30):
        raise TimeoutError("sin red")

    monkeypatch.setattr(cp, "obtener", falla)
    assert cp.main(["capturar", "--data-dir", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "captura con errores: 0/10" in err and "captura ok" not in err
