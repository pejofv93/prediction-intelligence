import os
import sys
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "ops"))
import plan_navidad as pn  # noqa: E402

UTC = timezone.utc


def _buckets(days: int, per_hour: float, today: date, spike: dict | None = None) -> dict:
    """Tramos de 5 min con `per_hour` lecturas por hora los `days` días anteriores a `today`."""
    out = {}
    start = datetime(today.year, today.month, today.day, tzinfo=UTC) - timedelta(days=days)
    t = start
    while t < datetime(today.year, today.month, today.day, tzinfo=UTC):
        out[t] = per_hour / 12
        t += timedelta(minutes=5)
    for k, v in (spike or {}).items():
        out[k] = out.get(k, 0) + v
    return out


def test_mediana_horaria_ignora_un_pico_suelto():
    today = date(2026, 12, 25)
    spike = {datetime(2026, 12, 24, 15, 0, tzinfo=UTC): 7000}   # la parte 1 del 24-dic
    prof = pn.hourly_profile(_buckets(7, 1500, today, spike), today, desde=date(2026, 12, 18))
    assert prof[15] == 1500 and abs(sum(prof.values()) - 36000) < 1e-6


def test_perfil_solo_desde_el_ahorro_y_sin_tramos_puntuales():
    today = date(2026, 12, 26)
    b = _buckets(7, 1500, today)
    for k in range(12):                                          # antes del ahorro: 9.000 más a las 07h
        b[datetime(2026, 12, 22, 7, 5 * k, tzinfo=UTC)] += 750
    tarea = ["2026-12-25T09:10:00+00:00", "2026-12-25T09:30:00+00:00"]
    for k in range(2, 6):                                        # la tarea del plan, 09:10-09:30 del 25
        b[datetime(2026, 12, 25, 9, 5 * k, tzinfo=UTC)] += 2000
    prof = pn.hourly_profile(b, today, excluir=[tarea])
    assert prof[7] == 1500                                       # el 22 no entra (PERFIL_DESDE = 24)
    assert prof[9] < 1500                                        # sin las 8.000 de la tarea
    assert prof[15] < 1500 and prof[12] == 1500                  # EXCLUIR_FIJO del 24 (15:40-15:55)


def test_margen_dia_utc_y_pacifico(monkeypatch):
    monkeypatch.setattr(pn, "EXCLUIR_FIJO", [])
    today = date(2026, 12, 25)
    b = _buckets(7, 1500, today)
    now = datetime(2026, 12, 25, 9, 10, tzinfo=UTC)
    for k in range(9 * 12 + 2):                                  # hoy: 1.500/h hasta las 09:10
        b[datetime(2026, 12, 25, tzinfo=UTC) + timedelta(minutes=5 * k)] = 125
    starts = pn.quota_windows(now)
    assert starts["día del Pacífico"] == datetime(2026, 12, 25, 8, 0, tzinfo=UTC)
    used, rest = pn.window_projection(b, pn.hourly_profile(b, today), starts["día UTC"], now)
    assert abs(used - (9 * 1500 + 250)) < 1e-6 and rest == 15 * 1500
    m, lines = pn.margin(b, now)
    # Peor día: UTC (13.750 + 22.500 = 36.250) frente a Pacífico (1.750 + 24×1.500 −... hora en curso entera)
    assert m == min(50000 - 2500 - 36250, 50000 - 2500 - (1750 + 23 * 1500))
    assert len(lines) == 3


def test_sin_datos_margen_cero():
    m, lines = pn.margin({}, datetime(2026, 12, 25, 9, tzinfo=UTC))
    assert m == 0 and "sin días completos" in lines[0]


def test_eligibles_por_fecha_y_cadena_de_precios():
    st = pn.initial_state()
    ids = [i["id"] for i in pn.eligible(st, date(2026, 12, 25))]
    assert ids == ["poly-precios-2", "basket-EUR", "basket-ACB"]
    # el 27 con todo pendiente: solo el primer tramo de precios (cadena), los demás por fecha
    ids = [i["id"] for i in pn.eligible(st, date(2026, 12, 27))]
    assert ids == ["poly-precios-2", "basket-EUR", "basket-ACB", "basket-NBA", "estrellas-v2"]
    assert [i["id"] for i in pn.eligible(st, date(2026, 12, 24))] == []


def test_seleccion_lo_que_cabe_y_aplaza_el_resto():
    st = pn.initial_state()
    items = pn.eligible(st, date(2026, 12, 27))
    est = {"poly-precios-2": 8050, "basket-EUR": 1300, "basket-ACB": 1200, "basket-NBA": 6000}
    chosen, notes = pn.select(items, est, 10000)
    assert [c["id"] for c in chosen] == ["poly-precios-2", "basket-EUR"]
    assert sum("NO cabe" in n for n in notes) == 2


def test_registrar_precios_mueve_cursor_y_termina():
    st = pn.initial_state()
    man = {"poly_price_history": {"exported": 7990, "terminado": False, "ultimo_ts": "2026-11-02T00:00:00+00:00",
                                  "restantes_tras_esta_parte": 13000}}
    pn.register(st, "poly-precios-2", True, man, date(2026, 12, 25))
    assert st["poly_desde"] == "2026-11-02T00:00:00+00:00"
    assert [i["id"] for i in pn.eligible(st, date(2026, 12, 26))] == ["basket-EUR", "basket-ACB", "poly-precios-3", "basket-NBA"]
    man = {"poly_price_history": {"exported": 3000, "terminado": True, "ultimo_ts": "2026-11-23T23:00:00+00:00"}}
    pn.register(st, "poly-precios-3", True, man, date(2026, 12, 26))
    estados = {i["id"]: i["estado"] for i in st["items"]}
    assert estados["poly-precios-4"] == "innecesario" and st["poly_terminado"]


def test_ultimo_tramo_sin_terminar_anade_otro_para_manana():
    st = pn.initial_state()
    for i in st["items"]:
        if i["id"] in ("poly-precios-2", "poly-precios-3"):
            i["estado"] = "hecho"
    man = {"poly_price_history": {"exported": 9000, "terminado": False, "ultimo_ts": "2026-11-20T00:00:00+00:00",
                                  "restantes_tras_esta_parte": 600}}
    note = pn.register(st, "poly-precios-4", True, man, date(2026, 12, 27))
    new = next(i for i in st["items"] if i["id"] == "poly-precios-5")
    assert new["fecha"] == "2026-12-28" and new["tope"] == 800 and "añadida" in note


def test_fallos_y_desactivacion():
    st = pn.initial_state()
    pn.register(st, "basket-ACB", False, None, date(2026, 12, 25), ["2026-12-25T09:10:00+00:00", "2026-12-25T09:12:00+00:00"])
    assert st["excluir"] == [["2026-12-25T09:10:00+00:00", "2026-12-25T09:12:00+00:00"]]
    assert next(i for i in st["items"] if i["id"] == "basket-ACB")["estado"] == "pendiente"
    pn.register(st, "basket-ACB", False, None, date(2026, 12, 26))
    assert next(i for i in st["items"] if i["id"] == "basket-ACB")["estado"] == "fallo"
    assert not pn.should_disable(st, date(2026, 12, 28))
    for i in st["items"]:
        if i["estado"] == "pendiente":
            i["estado"] = "hecho"
    assert pn.should_disable(st, date(2026, 12, 28))
    assert pn.should_disable(pn.initial_state(), date(2026, 12, 31))   # tope duro


def test_estado_guardado_recibe_tareas_nuevas():
    st = pn.initial_state()
    st["items"] = [i for i in st["items"] if i["id"] != "estrellas-v2"]
    st["items"][0]["estado"] = "hecho"
    assert pn.add_missing_items(st) == ["estrellas-v2"]
    assert st["items"][0]["estado"] == "hecho"
    assert next(i for i in st["items"] if i["id"] == "estrellas-v2")["estado"] == "pendiente"
    assert pn.add_missing_items(st) == []
