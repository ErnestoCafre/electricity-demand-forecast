import io
from datetime import datetime, timedelta

import duckdb
import openpyxl
import pandas as pd
import pytest

from demanda.ingest import planillas as ing
from demanda.ingest.cammesa_api import sha256
from demanda.silver import planillas as sv

DESDE = datetime(2025, 2, 10)


def xlsx(hoja: str, filas: list[list]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = hoja
    for f in filas:
        ws.append(f)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def valor(dia: int, hora: int, j: int) -> float:
    return 100.0 * (j + 1) + 10 * dia + hora + 0.125


def planilla_provincia(dias: int = 2, columnas=None, total=True, cambiar=None) -> bytes:
    """Como la real: título, unidad, fila con «Provincia», encabezado en la fila 4."""
    columnas = list(columnas or ing.PROVINCIAS)
    enc = [*ing.COLUMNAS_HORARIAS, *columnas, "TOTAL", None]
    filas = [["DEMANDA TOTAL PASO HORARIO POR PROVINCIA"], ["Unidad: MWh"],
             [None] * 8 + ["Provincia"], enc]
    for d in range(dias):
        fecha = DESDE + timedelta(days=d)
        for h in range(1, 25):
            vals = [valor(d, h, j) for j in range(len(columnas))]
            fila = [fecha.year, fecha.replace(day=1), fecha.month, fecha.day, "Hábil", "Lunes",
                    fecha, h, *vals, sum(vals) if total else None, None]
            filas.append(cambiar(fila) if cambiar else fila)
    filas.append([None] * len(enc))  # fila vacía al final
    return xlsx("Demanda por Provincia", filas)


def planilla_tipo(dias: int = 2, local=lambda g, d: g + d) -> bytes:
    enc = [*ing.COLUMNAS_HORARIAS, *sv.TIPOS_USUARIO, sv.TOTAL_TIPO]
    filas = [["DEMANDA TOTAL PASO HORARIO POR TIPO"], [None], ["Unidad: MWh"], enc]
    for d in range(dias):
        fecha = DESDE + timedelta(days=d)
        for h in range(1, 25):
            g, dist = valor(d, h, 0), valor(d, h, 1)
            filas.append([fecha.year, fecha.replace(day=1), fecha.month, fecha.day, "Hábil",
                          "Lunes", fecha, h, g, dist, local(g, dist)])
    return xlsx("Demanda por Tipo", filas)


def planilla_diaria(dias: int = 3) -> bytes:
    enc = [*sv.COLUMNAS_DIARIA, *sv.REGIONES, "DEMANDA TOTAL", sv.TEMPERATURA_DIARIA, None]
    filas = [["DEMANDA NETA POR REGIÓN"], ["UNIDAD MW"], ["BASE"], [None], enc]
    for d in range(dias):
        fecha = DESDE + timedelta(days=d)
        vals = [valor(d, 0, j) for j in range(len(sv.REGIONES))]
        filas.append([fecha.year, fecha.replace(day=1), fecha, "Lunes habiles", *vals, sum(vals), 25.0])
    return xlsx("Datos Región", filas)


# --- Parser ----------------------------------------------------------------


def test_provincia_en_formato_largo_con_la_convencion_de_la_hora():
    df = sv.parsear_provincia(planilla_provincia(dias=2))

    assert len(df) == 2 * 24 * 22
    assert list(df.columns) == ["provincia", "ts", "mwh"]
    assert set(df["provincia"]) == {p for p, *_ in sv.PROVINCIAS.values()}
    assert {"Santiago del Estero", "Córdoba"} <= set(df["provincia"])  # nombres normalizados
    # Hora 1 = 00:00–01:00: ts es el inicio del intervalo, en hora argentina (ADR 0001).
    cba = df[df["provincia"] == "Córdoba"].sort_values("ts")
    assert cba["ts"].iloc[0] == pd.Timestamp("2025-02-10 00:00", tz=sv.ZONA)
    assert cba["ts"].iloc[-1] == pd.Timestamp("2025-02-11 23:00", tz=sv.ZONA)
    assert cba["mwh"].iloc[0] == valor(0, 1, ing.PROVINCIAS.index("CORDOBA"))


def test_suma_de_provincias_coincide_con_el_total():
    """Test que pide el manual: total recalculado contra el valor en caché de TOTAL."""
    crudo = planilla_provincia(dias=2)
    df = sv.parsear_provincia(crudo)
    ws = openpyxl.load_workbook(io.BytesIO(crudo), data_only=True)["Demanda por Provincia"]
    totales = [f[30] for f in ws.iter_rows(min_row=5, values_only=True) if f[0] is not None]

    recalculado = df.groupby("ts")["mwh"].sum().sort_index().tolist()

    assert recalculado == pytest.approx(totales, abs=sv.TOLERANCIA_MWH)


def test_total_que_no_coincide_falla():
    def romper(fila):
        if fila[7] == 5:
            fila[-2] += 1.0
        return fila

    with pytest.raises(ing.PlanillaInvalida, match="la suma da"):
        sv.parsear_provincia(planilla_provincia(cambiar=romper))


def test_total_sin_valor_en_cache_no_impide_la_carga():
    assert len(sv.parsear_provincia(planilla_provincia(dias=1, total=False))) == 24 * 22


def test_columna_nueva_hace_fallar_en_lugar_de_ignorarse():
    with pytest.raises(ing.PlanillaInvalida, match="sobran.*TIERRA DEL FUEGO"):
        sv.parsear_provincia(planilla_provincia(columnas=[*ing.PROVINCIAS, "TIERRA DEL FUEGO"]))


def test_valor_no_numerico_falla():
    def texto(fila):
        if fila[7] == 3:
            fila[8] = "s/d"
        return fila

    with pytest.raises(ing.PlanillaInvalida, match="'s/d' no es un número"):
        sv.parsear_provincia(planilla_provincia(cambiar=texto))


def test_dia_sin_24_horas_falla():
    with pytest.raises(ing.PlanillaInvalida, match="repetidas"):
        sv.parsear_provincia(planilla_provincia(cambiar=lambda f: f[:7] + [1 if f[7] == 2 else f[7]] + f[8:]))
    with pytest.raises(ing.PlanillaInvalida, match="fuera de 1–24"):
        sv.parsear_provincia(planilla_provincia(cambiar=lambda f: f[:7] + [0 if f[7] == 1 else f[7]] + f[8:]))


def test_tipo_sin_total_y_valida_demanda_local():
    df = sv.parsear_tipo(planilla_tipo(dias=1))
    assert len(df) == 24 * 2 and set(df["tipo_usuario"]) == {"Gran Usuario MEM", "Distribuidor"}

    with pytest.raises(ing.PlanillaInvalida, match="DEMANDA LOCAL"):
        sv.parsear_tipo(planilla_tipo(local=lambda g, d: g + d + 5))


def test_diaria_por_region_con_nombres_de_la_api():
    df = sv.parsear_diaria(planilla_diaria(dias=3))
    assert len(df) == 3 * 9
    assert {"GBA", "Provincia de Buenos Aires", "NOA", "NEA", "Patagonia"} <= set(df["region"])
    assert df["fecha"].min().isoformat() == "2025-02-10"


def test_parsear_decide_el_tipo_por_la_hoja():
    assert sv.parsear(planilla_tipo(dias=1))[0] == "tipo"
    with pytest.raises(ing.PlanillaInvalida, match="hojas no reconocidas"):
        sv.parsear(xlsx("Otra cosa", [["AÑO"]]))


def test_version_de_la_ruta():
    assert sv.version_de("provincia/descarga=2026-12-06/demanda-horaria-por-tipo.xlsx") == "2026-12-06"
    assert sv.version_de("tipo/descarga=2026-12-06/demanda-horaria.v2.xlsx") == "2026-12-06.v2"


# --- Carga desde bronze ----------------------------------------------------


def archivar(data_dir, tipo: str, crudo: bytes, archivo: str) -> None:
    raiz = data_dir / "bronze" / "planillas"
    (raiz / archivo).parent.mkdir(parents=True, exist_ok=True)
    (raiz / archivo).write_bytes(crudo)
    ing.Bronze(raiz).agregar({"evento": "archivado", "tipo": tipo, "archivo": archivo,
                              "sha256": sha256(crudo), "fecha_min": "x", "fecha_max": "y"})


@pytest.fixture
def bronze(tmp_path):
    archivar(tmp_path, "provincia", planilla_provincia(dias=2), "provincia/descarga=2026-12-06/p.xlsx")
    archivar(tmp_path, "tipo", planilla_tipo(dias=2), "tipo/descarga=2026-12-06/t.xlsx")
    archivar(tmp_path, "diaria", planilla_diaria(dias=3), "diaria/descarga=2026-12-06/d.xlsx")
    return tmp_path


def recuentos(data_dir) -> dict[str, int]:
    con = duckdb.connect(str(data_dir / "warehouse.duckdb"), read_only=True)
    try:
        tablas = ["fact_demanda_horaria", "fact_demanda_horaria_tipo", "fact_demanda_diaria_region",
                  "dim_provincia", "provincia_entidad_api"]
        return {t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tablas}
    finally:
        con.close()


def test_cargar_dos_veces_no_cambia_los_recuentos(bronze):
    """Test que pide el manual: correr dos veces la misma ingesta no cambia los recuentos."""
    assert sv.main(["--data-dir", str(bronze)]) == 0
    primera = recuentos(bronze)
    assert sv.main(["--data-dir", str(bronze)]) == 0

    assert recuentos(bronze) == primera == {
        "fact_demanda_horaria": 2 * 24 * 22, "fact_demanda_horaria_tipo": 2 * 24 * 2,
        "fact_demanda_diaria_region": 3 * 9, "dim_provincia": 22, "provincia_entidad_api": 23,
    }


def test_carga_la_ultima_version_y_la_registra(bronze):
    archivar(bronze, "provincia", planilla_provincia(dias=3), "provincia/descarga=2026-12-06/p.v2.xlsx")

    sv.main(["--data-dir", str(bronze)])

    con = duckdb.connect(str(bronze / "warehouse.duckdb"), read_only=True)
    filas, versiones = con.execute(
        "SELECT count(*), list(DISTINCT version_planilla) FROM fact_demanda_horaria").fetchone()
    con.close()
    assert (filas, versiones) == (3 * 24 * 22, ["2026-12-06.v2"])


def test_bronze_alterado_no_se_carga(bronze, capsys):
    ruta = bronze / "bronze/planillas/tipo/descarga=2026-12-06/t.xlsx"
    ruta.write_bytes(planilla_tipo(dias=1))  # otro contenido que el del manifiesto

    assert sv.main(["--data-dir", str(bronze)]) == 1

    err = capsys.readouterr().err
    assert "SHA-256 no coincide" in err and "silver planillas con errores" in err
    assert recuentos(bronze)["fact_demanda_horaria_tipo"] == 0
    assert recuentos(bronze)["fact_demanda_horaria"] == 2 * 24 * 22  # lo demás sí se carga


def test_avisa_si_provincias_y_tipo_no_coinciden(tmp_path, capsys):
    archivar(tmp_path, "provincia", planilla_provincia(dias=1), "provincia/descarga=2026-12-06/p.xlsx")
    archivar(tmp_path, "tipo", planilla_tipo(dias=1), "tipo/descarga=2026-12-06/t.xlsx")
    archivar(tmp_path, "diaria", planilla_diaria(), "diaria/descarga=2026-12-06/d.xlsx")

    assert sv.main(["--data-dir", str(tmp_path)]) == 0  # se informa, no es un error de formato

    assert "aviso: 24 horas" in capsys.readouterr().err

