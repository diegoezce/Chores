import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main

LUNES = date(2026, 10, 19)


@pytest.fixture
def client(monkeypatch):
    shutil.rmtree(main.DATA, ignore_errors=True)
    Path(main.DATA).mkdir(parents=True)
    monkeypatch.setattr(main, "hoy", lambda: LUNES + timedelta(days=1))  # martes 20
    with TestClient(main.app) as c:
        yield c


def put(client, cid, tarea, hecha, fecha=None, padres=False):
    base = "/api/padres/chicas" if padres else "/api/chicas"
    body = {"hecha": hecha}
    if fecha:
        body["fecha"] = fecha
    return client.put(f"{base}/{cid}/tareas/{tarea}", json=body)


def test_pantalla_del_dia_y_marcar(client):
    r = client.get("/api/chicas/pili").json()
    assert r["dia"]["dia_nombre"] == "Martes" and r["puntos"] == 0
    assert [t["texto"] for t in r["dia"]["tareas"]] == ["Ordenar el living", "Alimentar a Moana", "Poner el lavavajillas"]
    r = put(client, "pili", "ordenar-el-living", True).json()
    assert r["resumen"]["puntos"] == 10 and r["dia"]["hechas"] == 1


def test_completar_el_dia_da_bonus_y_racha(client):
    for t in ["ordenar-el-living", "alimentar-a-moana", "poner-el-lavavajillas"]:
        r = put(client, "pili", t, True).json()
    assert r["bonus_ganado"] and r["resumen"]["puntos"] == 50
    assert r["resumen"]["racha"]["actual"] == 1


def test_volver_atras_y_marcar_ayer(client):
    r = client.get("/api/chicas/numi?fecha=2026-10-19").json()
    assert r["dia"]["dia_nombre"] == "Lunes" and not r["dia"]["es_hoy"]
    r = put(client, "numi", "ordenar-el-living", True, fecha="2026-10-19")
    assert r.status_code == 200 and r.json()["resumen"]["puntos"] == 10


def test_futuro_rechazado(client):
    assert client.get("/api/chicas/pili?fecha=2026-10-22").status_code == 400
    assert put(client, "pili", "poner-la-mesa", True, fecha="2026-10-22").status_code == 400


def test_entradas_invalidas(client):
    assert client.get("/api/chicas/nadie").status_code == 404
    assert client.put("/api/chicas/pili/tareas/x", json={}).status_code == 400
    assert client.put("/api/chicas/pili/tareas/x", json={"hecha": "si"}).status_code == 400
    assert put(client, "pili", "x", True).status_code == 400
    assert client.get("/api/chicas/pili?fecha=basura").status_code == 400


def test_doble_toque_simultaneo_suma_una_sola_vez(client):
    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(lambda _: put(client, "pili", "ordenar-el-living", True), range(16)))
    assert all(r.status_code == 200 for r in res)
    assert client.get("/api/chicas/pili").json()["puntos"] == 10


def test_marcas_simultaneas_de_las_tres_no_se_pisan(client):
    jobs = [("pili", "ordenar-el-living"), ("numi", "levantar-la-mesa"), ("vicky", "poner-la-mesa")] * 5
    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(lambda j: put(client, j[0], j[1], True), jobs))
    assert all(r.status_code == 200 for r in res)
    pts = {c["id"]: c["puntos"] for c in client.get("/api/chicas").json()["chicas"]}
    assert pts == {"pili": 10, "numi": 10, "vicky": 10}


def test_padres_requiere_pin(client):
    assert client.get("/api/padres/resumen").status_code == 401
    assert client.put("/api/padres/chicas/pili/tareas/x", json={"hecha": True}).status_code == 401
    assert client.post("/api/padres/login", json={"pin": "0000"}).status_code == 401
    assert client.post("/api/padres/login", json={"pin": "4321"}).status_code == 200
    r = client.get("/api/padres/resumen")
    assert r.status_code == 200 and len(r.json()["chicas"]) == 3


def test_padres_corrigen_cualquier_dia_y_queda_historial(client):
    client.post("/api/padres/login", json={"pin": "4321"})
    r = put(client, "pili", "poner-la-mesa", True, fecha="2026-10-19", padres=True)
    assert r.status_code == 200 and r.json()["resumen"]["puntos"] == 10
    h = client.get("/api/padres/historial").json()
    assert h[0]["quien"] == "padres" and h[0]["tarea_texto"] == "Poner la mesa"


def test_las_chicas_no_pueden_usar_la_ruta_de_padres(client):
    assert put(client, "pili", "poner-la-mesa", True, padres=True).status_code == 401


def test_backup_manual_y_restauracion(client):
    put(client, "pili", "ordenar-el-living", True)
    client.post("/api/padres/login", json={"pin": "4321"})
    nombre = client.post("/api/padres/backup").json()["archivo"]
    copia = Path(main.BACKUPS) / nombre
    assert copia.exists()
    c = sqlite3.connect(copia)
    assert c.execute("SELECT COUNT(*) FROM completadas").fetchone()[0] == 1
    assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_exportar(client):
    put(client, "pili", "ordenar-el-living", True)
    client.post("/api/padres/login", json={"pin": "4321"})
    d = client.get("/api/padres/exportar").json()
    assert len(d["completadas"]) == 1 and len(d["eventos"]) == 1


def test_los_datos_sobreviven_a_un_reinicio(client):
    put(client, "pili", "ordenar-el-living", True)
    with TestClient(main.app) as c2:  # otro arranque sobre el mismo archivo
        assert c2.get("/api/chicas/pili").json()["puntos"] == 10


def test_padres_agregan_y_quitan_tareas_sin_tocar_el_pasado(client):
    assert client.post("/api/padres/tareas", json={"chica": "pili", "texto": "X", "dias": [1]}).status_code == 401
    client.post("/api/padres/login", json={"pin": "4321"})
    # el lunes (pasado) Pili completa su día con las tareas originales
    for t in ["poner-la-mesa", "guardar-la-ropa-limpia", "barrer-aspirar-el-piso", "ordenar-la-cocina"]:
        put(client, "pili", t, True, fecha="2026-10-19")
    assert client.get("/api/chicas/pili?fecha=2026-10-19").json()["dia"]["completo"]

    r = client.post("/api/padres/tareas", json={"chica": "pili", "texto": "Sacar la basura", "dias": [0, 1]})
    assert r.status_code == 200
    tid = r.json()["id"]
    assert client.get("/api/chicas/pili?fecha=2026-10-19").json()["dia"]["completo"]  # pasado intacto
    hoy = client.get("/api/chicas/pili").json()["dia"]  # martes: aparece
    assert "Sacar la basura" in [t["texto"] for t in hoy["tareas"]]
    assert put(client, "pili", "sacar-la-basura", True).status_code == 200

    assert client.post("/api/padres/tareas", json={"chica": "pili", "texto": "sacar la basura", "dias": [1]}).status_code == 409
    assert client.post("/api/padres/tareas", json={"chica": "pili", "texto": "Poner la mesa", "dias": [0]}).status_code == 409
    assert client.post("/api/padres/tareas", json={"chica": "pili", "texto": "", "dias": [1]}).status_code == 400
    assert client.post("/api/padres/tareas", json={"chica": "pili", "texto": "Y", "dias": [9]}).status_code == 400
    assert client.post("/api/padres/tareas", json={"chica": "nadie", "texto": "Y", "dias": [1]}).status_code == 404

    assert client.delete(f"/api/padres/tareas/{tid}").status_code == 200
    assert client.get("/api/padres/tareas").json() == []
    assert client.get("/api/chicas/pili").json()["puntos"] == 70  # puntos ganados se mantienen
    assert "Sacar la basura" not in [t["texto"] for t in client.get("/api/chicas/pili").json()["dia"]["tareas"]]
    assert client.delete(f"/api/padres/tareas/{tid}").status_code == 404


def test_cambiar_color_del_perfil(client):
    base = client.get("/api/chicas/pili").json()
    numi0 = client.get("/api/chicas/numi").json()["color"]
    assert len(base["paleta"]) >= 4
    nuevo = next(p for p in base["paleta"] if p["color"] != base["color"])
    r = client.put("/api/chicas/pili/color", json={"color": nuevo["color"]})
    assert r.status_code == 200 and r.json()["fondo"] == nuevo["fondo"]
    d = client.get("/api/chicas/pili").json()
    assert (d["color"], d["fondo"]) == (nuevo["color"], nuevo["fondo"])
    assert client.get("/api/chicas/numi").json()["color"] == numi0  # solo cambia a ella
    for malo in ("#123456", "rojo", None):
        assert client.put("/api/chicas/pili/color", json={"color": malo}).status_code == 400
    assert client.put("/api/chicas/nadie/color", json={"color": nuevo["color"]}).status_code == 404


def test_resumen_padres_incluye_mes_y_premio(client):
    client.post("/api/padres/login", json={"pin": "4321"})
    m = client.get("/api/padres/resumen").json()
    assert m["minimo_premio"] == 50 and m["chicas"][0]["mes"]["pct"] == 0 and not m["chicas"][0]["mes"]["premio"]


def test_resumen_padres_incluye_mes_anterior(client):
    client.post("/api/padres/login", json={"pin": "4321"})
    r = client.get("/api/padres/resumen").json()
    assert r["mes_anterior_nombre"] in ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
                                        "agosto", "septiembre", "octubre", "noviembre", "diciembre")
    ant = r["chicas"][0]["mes_anterior"]
    assert {"puntos", "maximo", "pct", "premio", "premio_monto"} <= ant.keys()


def test_mes_historico_navegable(client):
    assert client.get("/api/padres/mes").status_code == 401
    client.post("/api/padres/login", json={"pin": "4321"})
    # sin meses cerrados todavía (la app arrancó este mes)
    assert client.get("/api/padres/mes").status_code == 400
    # la app arrancó el 15/8; hoy es 20/10 → meses cerrados: agosto y septiembre
    conn = sqlite3.connect(f"{main.DATA}/chores.sqlite3")
    conn.execute("UPDATE meta SET valor='2026-08-15' WHERE clave='inicio'")
    conn.execute("INSERT INTO completadas VALUES('pili','2026-09-03','poner-la-mesa',10,'x')")
    conn.execute("INSERT INTO completadas VALUES('pili','2026-08-20','poner-la-mesa',10,'x')")
    conn.execute("INSERT INTO completadas VALUES('pili','2026-08-21','poner-la-mesa',10,'x')")
    conn.commit(); conn.close()
    sep = client.get("/api/padres/mes").json()
    assert sep["mes"] == "2026-09" and sep["nombre"] == "septiembre 2026"
    assert sep["anterior"] == "2026-08" and sep["siguiente"] is None
    assert next(c for c in sep["chicas"] if c["id"] == "pili")["puntos"] == 10
    ago = client.get("/api/padres/mes?mes=2026-08").json()
    assert ago["anterior"] is None and ago["siguiente"] == "2026-09"
    assert next(c for c in ago["chicas"] if c["id"] == "pili")["puntos"] == 20
    for malo in ("basura", "2026-10", "2026-07"):
        assert client.get(f"/api/padres/mes?mes={malo}").status_code == 400


def test_premio_mensual_configurable(client):
    assert client.put("/api/padres/premio", json={"monto": 1}).status_code == 401
    client.post("/api/padres/login", json={"pin": "4321"})
    assert client.get("/api/padres/resumen").json()["premio_mensual"] == 0
    for malo in (-5, "mucho", 1.5, True, None):
        assert client.put("/api/padres/premio", json={"monto": malo}).status_code == 400
    assert client.put("/api/padres/premio", json={"monto": 60000}).status_code == 200
    assert client.get("/api/padres/resumen").json()["premio_mensual"] == 60000
