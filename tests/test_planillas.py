import io
import zipfile
from datetime import datetime

import openpyxl
import pytest

from demanda.ingest import planillas as pl

# --- Planillas simuladas con la forma real (encabezado en la fila 4 o 5) ---


def xlsx(hojas: dict[str, list[list]]) -> bytes:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for nombre, filas in hojas.items():
        ws = wb.create_sheet(nombre)
        for f in filas:
            ws.append(f)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def horaria(columnas: list[str], hasta: datetime = datetime(2026, 10, 31)) -> list[list]:
    enc = [*pl.COLUMNAS_HORARIAS, *columnas]
    fila = lambda d: [d.year, d, d.month, d.day, "Hábil", "Lunes", d, 1, *[1.0] * len(columnas)]
    return [["DEMANDA TOTAL PASO HORARIO"], ["Unidad: MWh"], [None], enc,
            fila(datetime(2023, 1, 1)), fila(hasta)]


def planilla_provincia(hoja: str = "Demanda por Provincia", hasta=datetime(2026, 10, 31)) -> bytes:
    return xlsx({hoja: horaria([*pl.PROVINCIAS, "TOTAL"], hasta)})


def planilla_tipo() -> bytes:
    return xlsx({"Demanda por Tipo": horaria(["Gran Usuario MEM", "DISTRIBUIDOR"])})


def planilla_diaria_zip() -> bytes:
    enc = ["AÑO", "MES", "Fecha", "Tipo día", "GRAN BS.AS.", "DEMANDA TOTAL"]
    filas = [["DEMANDA NETA POR REGIÓN"], ["UNIDAD MW"], [None], [None], enc,
             [2017, datetime(2017, 1, 1), datetime(2017, 1, 1), "Domingo o Feriado", 1.0, 2.0]]
    libro = xlsx({"Aclaraciones": [[None]], "Datos Región": filas, "Datos Tipo Usuario": [[None]]})
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Base Demanda Diaria 2017 2026.xlsx", libro)
    return buf.getvalue()


def pagina(*slugs: str) -> str:
    """Página como la real: un botón por slug, token distinto, `&` escapado."""
    return "".join(
        f'<a data-downloadurl="https://cammesaweb.cammesa.com/download/{s}/'
        f'?wpdmdl={i}&amp;refresh=abc{i}">x</a>'
        for i, s in enumerate(slugs)
    )


@pytest.fixture
def sitio(monkeypatch):
    """Simula el sitio: archivos[slug] -> bytes. Cuenta las descargas."""
    archivos = {
        "demanda-horaria-por-tipo": planilla_provincia(),
        "demanda-horaria": planilla_tipo(),
        "base-demanda-diaria-2017-2021": planilla_diaria_zip(),
    }
    llamadas: list[str] = []

    def bajar(url: str, timeout: int = 120) -> bytes:
        llamadas.append(url)
        if url == pl.PAGINA_SINTESIS:
            return pagina("demanda-mensual", "demanda-horaria", "demanda-horaria-por-tipo").encode()
        if url == pl.PAGINA_DIARIA:
            return pagina("base-de-datos-2", "base-demanda-diaria-2017-2021").encode()
        assert "&amp;" not in url  # el enlace llega desescapado
        return archivos[url.split("/download/")[1].split("/")[0]]

    monkeypatch.setattr(pl, "bajar", bajar)
    return archivos, llamadas


def eventos(data_dir) -> list[dict]:
    return pl.Bronze(data_dir / "bronze" / "planillas").eventos()


# --- Tests -----------------------------------------------------------------


def test_identificar_por_contenido_no_por_slug():
    assert pl.identificar(planilla_provincia()).tipo == "provincia"
    assert pl.identificar(planilla_tipo()).tipo == "tipo"
    assert pl.identificar(pl.extraer_xlsx(planilla_diaria_zip())).tipo == "diaria"


def test_hoja_renombrada_falla_la_validacion():
    with pytest.raises(pl.PlanillaInvalida, match="hojas no reconocidas"):
        pl.identificar(planilla_provincia(hoja="Demanda x Provincia"))


def test_falta_una_provincia_falla_la_validacion():
    sin_tucuman = xlsx({"Demanda por Provincia": horaria([*pl.PROVINCIAS[:-1], "TOTAL"])})
    with pytest.raises(pl.PlanillaInvalida, match="TUCUMAN"):
        pl.identificar(sin_tucuman)


def test_html_en_lugar_de_planilla_es_invalido():
    """Sin token, el sitio responde 200 con HTML: no puede pasar como planilla."""
    with pytest.raises(pl.PlanillaInvalida, match="ni ZIP"):
        pl.extraer_xlsx(b"<!DOCTYPE html><html>...")


def test_resolver_enlace_exige_el_slug_exacto():
    p = pagina("demanda-horaria", "demanda-horaria-por-tipo")
    assert pl.resolver_enlace(p, "demanda-horaria").endswith("?wpdmdl=0&refresh=abc0")
    assert "/demanda-horaria-por-tipo/" in pl.resolver_enlace(p, "demanda-horaria-por-tipo")
    with pytest.raises(pl.PlanillaInvalida, match="0 enlaces"):
        pl.resolver_enlace(p, "base-demanda-diaria-2017-2021")


def test_primera_corrida_archiva_las_tres(tmp_path, sitio):
    assert pl.main(["--data-dir", str(tmp_path)]) == 0

    ev = {e["slug"]: e for e in eventos(tmp_path)}
    assert {e["evento"] for e in ev.values()} == {"archivado"}
    assert ev["demanda-horaria-por-tipo"]["tipo"] == "provincia"  # el slug dice otra cosa
    assert ev["demanda-horaria"]["tipo"] == "tipo"
    diaria = ev["base-demanda-diaria-2017-2021"]
    assert diaria["tipo"] == "diaria" and diaria["archivo"].endswith(".zip")  # crudo tal cual
    assert (tmp_path / "bronze/planillas" / diaria["archivo"]).exists()


def test_segunda_corrida_no_guarda_nada_nuevo(tmp_path, sitio):
    pl.main(["--data-dir", str(tmp_path)])
    archivos = sorted((tmp_path / "bronze/planillas").rglob("*.xlsx"))

    pl.main(["--data-dir", str(tmp_path), "--forzar"])

    assert sorted((tmp_path / "bronze/planillas").rglob("*.xlsx")) == archivos
    assert [e["evento"] for e in eventos(tmp_path)][3:] == ["repetido"] * 3


def test_version_nueva_muestra_la_fecha_maxima(tmp_path, sitio):
    archivos, _ = sitio
    pl.main(["--data-dir", str(tmp_path)])
    archivos["demanda-horaria-por-tipo"] = planilla_provincia(hasta=datetime(2026, 11, 30))

    pl.main(["--data-dir", str(tmp_path), "--forzar"])

    nuevos = [e for e in eventos(tmp_path)[3:] if e["evento"] == "archivado"]
    assert [(e["tipo"], e["fecha_max"]) for e in nuevos] == [("provincia", "2026-11-30")]


def test_no_revisa_antes_del_plazo(tmp_path, sitio):
    _, llamadas = sitio
    pl.main(["--data-dir", str(tmp_path)])
    llamadas.clear()

    assert pl.main(["--data-dir", str(tmp_path)]) == 0  # el cron lo llama a diario

    assert llamadas == []


def test_invalido_se_rechaza_guarda_evidencia_y_el_log_no_dice_ok(tmp_path, sitio, capsys):
    archivos, _ = sitio
    archivos["demanda-horaria-por-tipo"] = planilla_provincia(hoja="Demanda x Provincia")

    assert pl.main(["--data-dir", str(tmp_path)]) == 1

    (e,) = [e for e in eventos(tmp_path) if e["evento"] == "invalido"]
    assert e["archivo"].startswith("_rechazados/")
    assert not (tmp_path / "bronze/planillas/provincia").exists()
    err = capsys.readouterr().err
    assert "planillas con errores" in err and "planillas ok" not in err
    # Una corrida incompleta no cuenta para el plazo: mañana se vuelve a intentar.
    assert pl.Bronze(tmp_path / "bronze/planillas").ultima_revision_ok() is None


def test_dos_versiones_el_mismo_dia_no_se_pisan(tmp_path, sitio):
    archivos, _ = sitio
    pl.main(["--data-dir", str(tmp_path)])
    archivos["demanda-horaria-por-tipo"] = planilla_provincia(hasta=datetime(2026, 11, 30))

    pl.main(["--data-dir", str(tmp_path), "--forzar"])

    raiz = tmp_path / "bronze/planillas"
    prov = [e for e in eventos(tmp_path) if e["evento"] == "archivado" and e["tipo"] == "provincia"]
    assert len(prov) == 2 and prov[0]["archivo"] != prov[1]["archivo"]
    assert prov[1]["archivo"].endswith("demanda-horaria-por-tipo.v2.xlsx")
    for e in prov:  # cada evento apunta a un archivo con su propio SHA-256
        assert pl.sha256((raiz / e["archivo"]).read_bytes()) == e["sha256"]
