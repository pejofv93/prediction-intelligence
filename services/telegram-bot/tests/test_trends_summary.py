"""Resumen diario de Tendencias: hora de Madrid, línea principal por equipo y reparto en mensajes."""
from datetime import date, datetime, timezone

import trends_summary as ts
from shared import dispatch_schedule as ds

import pytest

# Valor real del interruptor (encendido el 17-dic). Los tests de abajo se escribieron con el criterio
# «solo ⭐» y lo fijan apagado; los del criterio nuevo lo encienden con monkeypatch o all_markets=True.
_LIVE_REAL = ts.ALL_MARKETS_LIVE


@pytest.fixture(autouse=True)
def _criterio_antiguo_por_defecto(monkeypatch):
    monkeypatch.setattr(ts, "ALL_MARKETS_LIVE", False)

UTC = timezone.utc


def test_hora_de_madrid_y_dia():
    assert ts.madrid_offset(datetime(2026, 11, 20, 12, tzinfo=UTC)).seconds == 3600        # invierno
    assert ts.madrid_offset(datetime(2026, 7, 1, 12, tzinfo=UTC)).seconds == 7200           # verano
    d, lo, hi = ts.day_window(datetime(2026, 11, 20, 8, tzinfo=UTC))
    assert d == date(2026, 11, 20)
    assert lo == datetime(2026, 11, 19, 23, tzinfo=UTC) and hi == datetime(2026, 11, 20, 23, tzinfo=UTC)


def _block(lines, main=None):
    b = {"lines": {f"over_{ln}": {"line": ln, "p_model": p} for ln, p in lines}}
    if main is not None:
        b["main_line"] = main
    return b


def _preview(home="Ath Bilbao", away="Espanol", div="SP1", ko="2026-11-20T20:00:00+00:00"):
    stat = {"available": True, "exp_home": 6.42, "exp_away": 3.71, "exp_total": 10.13, "lines": {
        "home": _block([(5.5, 0.60), (6.5, 0.47)], main=6.5),
        "away": _block([(3.5, 0.45), (4.5, 0.28)]),
        "total": _block([(9.5, 0.54), (10.5, 0.42)], main=9.5)}}
    return {"home_team": home, "away_team": away, "div": div, "kickoff_utc": ko,
            "stats": {"corners": stat, "goals": {"available": False}}}


def _edge(p, stat, side):
    p["stats"][stat]["lines"][side]["market_label"] = "ventaja medida"


def test_bloque_de_partido_html():
    p = _preview()
    _edge(p, "corners", "home")
    txt = ts.match_block(p)
    lines = txt.splitlines()
    assert lines[:3] == [ts.SEP, "⚽ LaLiga · 21:00", "<b>Athletic – Espanyol</b>"]
    assert lines[3] == "⭐ Athletic más de <b>5,5</b> córners · <b>60 %</b>"
    assert "blockquote" not in txt and "Todos los mercados" not in txt and "cuota" not in txt.lower()


def test_un_solo_mensaje_para_el_dia_con_cabecera_y_enlace():
    msgs = ts.build_messages([_preview(div="E0", home="Chelsea", away="Leeds", ko="2026-11-20T15:00:00+00:00"),
                              _preview(),
                              {**_preview(div="WLF", home="Barcelona", away="Levante"), "group": "women"}],
                             date(2026, 11, 20))
    assert len(msgs) == 1
    m = msgs[0]
    assert m.startswith("<b>📊 TENDENCIAS · Viernes 20 nov</b>\n3 partidos · 0 con ⭐\n" + ts.STAR_LEGEND)
    # sin ninguna ⭐: todos juntos en la línea final, por hora
    assert "<b>Sin tendencias destacadas:</b> Chelsea–Leeds, Athletic–Espanyol, 👩 Barcelona–Levante" in m
    assert m.endswith('<a href="https://tendencias-pi.pages.dev/#partidos/2026-11-20">Fichas completas en la web</a>')


def test_dia_largo_se_parte_entre_partidos():
    many = [_preview(home=f"Equipo {i}") for i in range(60)]
    for p in many:
        _edge(p, "corners", "home")
    msgs = ts.build_messages(many, date(2026, 11, 21))
    assert len(msgs) > 1 and all(ts.tg_len(m) <= ts.TG_LIMIT for m in msgs)
    assert "(sigue)" in msgs[1] and "Fichas completas" in msgs[-1]
    for m in msgs:                                           # ningún partido cortado
        assert m.count("<b>Equipo") == m.count("córners · ")


def test_sin_fichas_no_hay_mensajes():
    assert ts.build_messages([], date(2026, 11, 20)) == []


def test_resumen_a_las_ocho_utc_en_el_repartidor():
    t = ds.TASKS["trends-summary"]
    assert t.workflow == "trends-daily-summary.yml" and t.cron == "0 8 * * *"


def test_copa_con_icono_y_nombre_de_copa():
    cup = {**_preview(div="P1", home="Guimaraes", away="Sp Braga", ko="2026-11-21T20:45:00+00:00"),
           "group": "cups", "cup": "Taça de Portugal"}
    _edge(cup, "corners", "home")
    m = ts.build_messages([cup], date(2026, 11, 21))[0]
    assert "🏆 Taça de Portugal · 21:45" in m and "<b>Vitória Guimarães – Braga</b>" in m


def test_europa_con_icono_y_competicion_y_sin_pildora_hasta_la_estrella():
    eu = {**_preview(div="CL", home="Zorrovia Norte", away="Quimeria Valle", ko="2026-11-25T20:00:00+00:00"),
          "group": "uefa", "comp": "CL", "comp_name": "Champions League"}
    eu["stats"]["corners"]["lines"]["home"]["market_label"] = "medido en backtest"
    m = ts.build_messages([eu], date(2026, 11, 25))[0]
    assert "0 con ⭐" in m and "🌍 Zorrovia Norte–Quimeria Valle" in m          # medido en backtest: sin píldora
    _edge(eu, "corners", "home")
    m = ts.build_messages([eu], date(2026, 11, 25))[0]
    assert "🌍 Champions League · 21:00" in m and "⭐ Zorrovia Norte más de" in m
    assert ts.group_icon_label({"group": "uefa", "div": "EL"}) == "🌍 Europa League"
    cup = {**_preview(div="P1"), "group": "cups", "cup": "Taça"}
    league = _preview(div="SP1")
    assert ts._group_rank(league) < ts._group_rank(eu) < ts._group_rank(cup) < ts._group_rank(_preview(div="XX"))


def _basket(home="Zorrovia Norte", away="Quimeria Valle", ko="2026-11-26T19:00:00+00:00"):
    def stat():
        return {"available": True, "lines": {"home": _block([(75.5, 0.86), (80.5, 0.71), (85.5, 0.52)]),
                                             "away": _block([(75.5, 0.66), (80.5, 0.48)]),
                                             "total": _block([(155.5, 0.80), (160.5, 0.70)])}}
    return {"home_team": home, "away_team": away, "div": "EUR", "group": "basket", "league_name": "Euroliga",
            "kickoff_utc": ko, "stats": {s: stat() for s in ("pts", "reb", "ast", "fg3m")}}


def test_baloncesto_icono_pildoras_como_las_ligas_y_orden():
    b = _basket()
    m = ts.build_messages([b], date(2026, 11, 26))[0]
    assert "0 con ⭐" in m and "🏀 Zorrovia Norte–Quimeria Valle" in m            # sin ventaja medida: sin píldora
    b["stats"]["pts"]["lines"]["total"]["market_label"] = "ventaja medida"
    assert ts.match_pills(b) == []                                                # el total nunca da píldora
    _edge(b, "pts", "home")
    _edge(b, "fg3m", "away")
    pills = ts.match_pills(b)
    assert [(x["key"], x["line"], x["p"]) for x in pills] == [("pts", 80.5, 0.71), ("fg3m", 75.5, 0.66)]
    m = ts.build_messages([b], date(2026, 11, 26))[0]
    assert "🏀 Euroliga · 20:00" in m and "<b>Zorrovia Norte – Quimeria Valle</b>" in m
    assert "⭐ Zorrovia Norte más de <b>80,5</b> puntos · <b>71 %</b>" in m
    assert "⭐ Quimeria Valle más de <b>75,5</b> triples · <b>66 %</b>" in m
    assert ts.group_icon_label({"group": "basket", "div": "EUR"}) == "🏀 Euroliga"
    cup = {**_preview(div="P1"), "group": "cups", "cup": "Taça"}
    assert ts._group_rank(cup) < ts._group_rank(b) < ts._group_rank(_preview(div="XX"))


def test_pildoras_solo_ventaja_medida_sin_0_5_salvo_marca():
    p = _preview()
    p["stats"]["corners"]["lines"]["home"] = _block([(3.5, 0.85), (4.5, 0.73), (5.5, 0.60), (6.5, 0.47)])
    p["stats"]["corners"]["lines"]["away"] = _block([(3.5, 0.70)])            # sin ventaja: fuera
    p["stats"]["cards"] = {"available": True, "exp_home": 0.9, "exp_away": 1.1, "exp_total": 2.0, "lines": {
        "home": _block([(0.5, 0.75)]), "away": _block([(0.5, 0.70)]), "total": _block([(1.5, 0.6)])}}
    p["stats"]["goals"] = {"available": True, "exp_home": 1.6, "exp_away": 0.9, "exp_total": 2.5, "lines": {
        "home": _block([(0.5, 0.95)]), "away": _block([(0.5, 0.66), (1.5, 0.29)]), "total": _block([(2.5, 0.46)])}}
    for st, side in (("corners", "home"), ("cards", "home"), ("cards", "away"), ("goals", "home"), ("goals", "away")):
        _edge(p, st, side)
    pills = ts.match_pills(p)
    assert [(x["key"], x["line"], x["p"]) for x in pills] == [("goals", 0.5, 0.66), ("corners", 5.5, 0.60)]
    txt = ts.match_block(p)
    assert "⭐ Espanyol <b>marca</b> al menos 1 gol · <b>66 %</b>" in txt
    assert "⭐ Athletic más de <b>5,5</b> córners · <b>60 %</b>" in txt
    assert "tarjetas" not in txt.split("<blockquote")[0]       # tarjetas 0,5 fuera de las píldoras


def test_pildoras_maximo_5_de_mayor_a_menor_y_nada_con_muestra_insuficiente():
    p = _preview()
    p["stats"] = {}
    for key in ("corners", "fouls", "shots", "sot"):
        p["stats"][key] = {"available": True, "exp_home": 5, "exp_away": 5, "exp_total": 10, "lines": {
            "home": _block([(4.5, 0.61)]), "away": _block([(3.5, 0.82)]), "total": _block([(9.5, 0.5)])}}
        _edge(p, key, "home"), _edge(p, key, "away")
    pills = ts.match_pills(p)
    assert len(pills) == 5 and [x["p"] for x in pills] == sorted((x["p"] for x in pills), reverse=True)
    assert ts.match_pills({**p, "low_sample": True}) == []


def test_nombres_escapados_y_de_pantalla():
    p = _preview(home="Athletic Club", away="RCD Espanyol de Barcelona")
    assert "<b>Athletic – Espanyol</b>" in ts.match_block(p)
    assert p["home_team"] == "Athletic Club"                                    # solo presentación
    w = {**_preview(div="WLF", home="A<B", away="C&D"), "group": "women"}
    assert "<b>A&lt;B – C&amp;D</b>" in ts.match_block(w)


def test_el_enlace_no_va_solo_en_otro_mensaje(monkeypatch):
    one = ts.build_messages([_preview()], date(2026, 11, 20))[0]
    monkeypatch.setattr(ts, "MAX_LEN", len(one) - 20)                # cabe el partido, no el enlace
    msgs = ts.build_messages([_preview()], date(2026, 11, 20))
    assert msgs == [one]


def test_telegram_maximo_3_estrellas_y_largo_como_telegram():
    p = _preview()
    p["stats"] = {}
    for key in ("corners", "fouls", "shots", "sot"):
        p["stats"][key] = {"available": True, "exp_home": 5, "exp_away": 5, "exp_total": 10, "lines": {
            "home": _block([(4.5, 0.61)]), "away": _block([(3.5, 0.82)]), "total": _block([(9.5, 0.5)])}}
        _edge(p, key, "home"), _edge(p, key, "away")
    m = ts.build_messages([p], date(2026, 11, 21))[0]
    assert m.count("⭐ ") == 1 + ts.TG_PILLS_MAX                  # leyenda + 3 píldoras
    assert ts.tg_len("<b>📊 a &amp; b</b>") == len("📊 a & b") + 1    # sin etiquetas; 📊 vale 2 en UTF-16


def test_partidos_sin_estrella_al_final_y_con_estrella_arriba():
    a = _preview(home="Chelsea", away="Leeds", div="E0", ko="2026-11-21T12:30:00+00:00")
    b = _preview(home="Ath Bilbao", away="Espanol", ko="2026-11-21T20:00:00+00:00")
    _edge(b, "corners", "home")
    m = ts.build_messages([a, b], date(2026, 11, 21))[0]
    assert m.index("<b>Athletic – Espanyol</b>") < m.index("Sin tendencias destacadas") < m.index("Chelsea–Leeds")
    assert "<b>Chelsea – Leeds</b>" not in m


# ── Un fallo del baloncesto no afecta al fútbol en Telegram (condición del usuario, 25-nov) ──────

def test_ficha_de_baloncesto_rota_no_tumba_el_resumen():
    futbol = _preview()
    sin_nombre = {k: v for k, v in _basket().items() if k != "home_team"}           # antes rompía el orden
    lineas_rotas = {**_basket(away="Otra Ciudad"), "stats": {"pts": {"available": True, "lines": {"home": 7}}}}
    for roto in (sin_nombre, lineas_rotas):
        msgs = ts.build_messages([futbol, roto], date(2026, 11, 20))
        text = "\n".join(msgs)
        assert "Athletic" in text and "Quimeria" not in text and "Otra Ciudad" not in text   # el fútbol, entero
        assert text.count(ts.BASKET_FAIL) == 1 and "1 partido " in text   # aviso; la cabecera solo cuenta el fútbol
    assert ts.BASKET_FAIL not in "\n".join(ts.build_messages([futbol], date(2026, 11, 20)))


def test_europa_con_estrella_del_backtest_da_pildora():
    # Desde el 28-nov la etiqueta de Europa sale del backtest y va guardada en la ficha: "ventaja
    # medida" da píldora como en las ligas; con muestra insuficiente, ninguna.
    eu = {**_preview(div="CL", home="Zorrovia Norte", away="Quimeria Valle", ko="2026-12-08T20:00:00+00:00"),
          "group": "uefa", "comp": "CL", "comp_name": "Champions League"}
    _edge(eu, "corners", "home")
    m = ts.build_messages([eu], date(2026, 12, 8))[0]
    assert "1 con ⭐" in m and "🌍 Champions League · 21:00" in m and "⭐ Zorrovia Norte más de" in m
    assert ts.match_pills({**eu, "low_sample": True}) == []


def test_lectura_de_europa_caida_no_tumba_el_resumen(monkeypatch):
    import sys
    import types
    futbol = _preview()

    class Q:
        def __init__(self, coll):
            self.coll = coll

        def where(self, filter=None):
            return self

        def stream(self):
            if self.coll == "match_previews_uefa":
                raise RuntimeError("Firestore caído")
            return [types.SimpleNamespace(to_dict=lambda: futbol)] if self.coll == "match_previews" else []

    fake = types.ModuleType("shared.firestore_client")
    fake.col = Q
    monkeypatch.setitem(sys.modules, "shared.firestore_client", fake)
    avisos = []
    lo = datetime(2026, 11, 20, tzinfo=timezone.utc)
    assert ts.read_day_previews(lo, lo, avisos) == [futbol] and avisos == [ts.UEFA_FAIL]


def test_lectura_de_baloncesto_caida_no_tumba_el_resumen(monkeypatch):
    import sys
    import types
    futbol = _preview()

    class Q:
        def __init__(self, coll):
            self.coll = coll

        def where(self, filter=None):
            return self

        def stream(self):
            if self.coll == "match_previews_basket":
                raise RuntimeError("Firestore caído")
            return [types.SimpleNamespace(to_dict=lambda: futbol)] if self.coll == "match_previews" else []

    fake = types.ModuleType("shared.firestore_client")
    fake.col = Q
    monkeypatch.setitem(sys.modules, "shared.firestore_client", fake)
    avisos = []
    lo = datetime(2026, 11, 20, tzinfo=timezone.utc)
    previews = ts.read_day_previews(lo, lo, avisos)
    assert previews == [futbol] and avisos == [ts.BASKET_FAIL]
    text = "\n".join(ts.build_messages(previews, date(2026, 11, 20), avisos))
    assert "Athletic" in text and text.count(ts.BASKET_FAIL) == 1


# ── NBA (activada el 28-nov): los partidos de esta noche en EE. UU. entran en el resumen de hoy ──

def _nba(home, away, us_day, ko):
    return {**_basket(home=home, away=away, ko=ko), "div": "NBA", "league": "NBA", "league_name": "NBA",
            "date": us_day}


def test_nba_entra_la_de_esta_noche_y_no_la_de_anoche(monkeypatch):
    import sys
    import types
    day, lo, hi = ts.day_window(datetime(2026, 11, 28, 8, tzinfo=UTC))       # resumen del sábado 28-nov
    anoche = _nba("Anoche Uno", "Anoche Dos", "2026-11-27", "2026-11-28T01:00:00+00:00")   # ya jugado
    esta_noche = _nba("Noche Uno", "Noche Dos", "2026-11-28", "2026-11-29T00:30:00+00:00")
    manana = _nba("Manana Uno", "Manana Dos", "2026-11-29", "2026-11-30T01:00:00+00:00")
    eur_hoy = _basket(ko="2026-11-28T19:00:00+00:00")
    eur_manana = _basket(home="Otra Ciudad", ko="2026-11-29T08:00:00+00:00")   # dentro del margen leído
    assert [ts.in_summary_day(p, day, lo, hi) for p in (anoche, esta_noche, manana, eur_hoy, eur_manana)] == [
        False, True, False, True, False]
    futbol = _preview(ko="2026-11-28T15:00:00+00:00")
    pedidos = {}

    class Q:
        def __init__(self, coll):
            self.coll, self.f = coll, []

        def where(self, filter=None):
            self.f.append(filter)
            return self

        def stream(self):
            pedidos[self.coll] = self.f
            docs = {"match_previews": [futbol],
                    "match_previews_basket": [anoche, esta_noche, eur_hoy, eur_manana]}.get(self.coll, [])
            return [types.SimpleNamespace(to_dict=lambda d=d: d) for d in docs]

    fake = types.ModuleType("shared.firestore_client")
    fake.col = Q
    monkeypatch.setitem(sys.modules, "shared.firestore_client", fake)
    avisos = []
    got = ts.read_day_previews(lo, hi, avisos)
    assert got == [futbol, esta_noche, eur_hoy] and avisos == []
    msgs = ts.build_messages(got, day)
    m = "\n".join(msgs)
    assert "Anoche" not in m and "Otra Ciudad" not in m
    assert "🏀 Noche Uno–Noche Dos" in m                              # sin ⭐: en la línea final
    _edge(esta_noche, "pts", "home")
    m = "\n".join(ts.build_messages(got, day))
    assert "🏀 NBA · 01:30 (madrugada)" in m and m.count("(madrugada)") == 1
    assert "🏀 Zorrovia Norte–Quimeria Valle" in m                    # la Euroliga de hoy, sin ⭐
    assert ts.group_icon_label({"group": "basket", "div": "NBA"}) == "🏀 NBA"


# ── Píldora de jugador (pp-v1, activada 29-nov) ─────────────────────────────────

def test_pildora_jugador_sale_en_partido_de_liga():
    p = _preview()
    p["player_pill"] = {"player": "Lamine Yamal", "team": "Barcelona", "stat": "shots", "line": 1.5, "p": 0.72}
    txt = ts.match_block(p)
    assert "⭐ Lamine Yamal (Barcelona) más de <b>1,5</b> remates · <b>72 %</b>" in txt


def test_pildora_jugador_marca():
    p = _preview()
    p["player_pill"] = {"player": "Lewandowski", "team": "Barcelona", "stat": "goals", "line": 0.5, "p": 0.68}
    assert "⭐ Lewandowski (Barcelona) <b>marca</b> · <b>68 %</b>" in ts.match_block(p)


def test_pildora_jugador_no_sale_en_copa_ni_baloncesto_ni_europa():
    pill = {"player": "X", "team": "Y", "stat": "shots", "line": 1.5, "p": 0.70}
    copa = {**_preview(), "group": "cups", "player_pill": pill}
    mujer = {**_preview(div="WLF"), "group": "women", "player_pill": pill}
    uefa = {**_preview(div="CL"), "group": "uefa", "player_pill": pill}
    basket = {**_basket(), "player_pill": pill}
    for p in (copa, mujer, uefa, basket):
        assert "Lamine" not in ts.match_block(p) and "X (Y)" not in ts.match_block(p)


def test_pildora_jugador_escapa_html():
    p = _preview()
    p["player_pill"] = {"player": "Clar & Sons", "team": "Club <A>", "stat": "sot", "line": 0.5, "p": 0.65}
    txt = ts.match_block(p)
    assert "Clar &amp; Sons" in txt and "Club &lt;A&gt;" in txt


# ── Jugadores de la NBA y la Euroliga (np-v1, 10-dic): 1 píldora de jugador por partido ──

def test_nba_pildora_de_jugador():
    pill = {"player": "Ana <Uno>", "team": "Noche Uno", "stat": "pts", "line": 23.5, "p": 0.66}
    p = {**_nba("Noche Uno", "Noche Dos", "2026-11-28", "2026-11-29T00:30:00+00:00"), "np_pill": pill}
    text = ts.match_block(p, [])
    assert "⭐ Ana &lt;Uno&gt; (Noche Uno) más de <b>23,5</b> puntos · <b>66 %</b>" in text
    assert text.count("⭐") == 1
    eur = ts.match_block({**_basket(), "np_pill": pill}, [])    # la Euroliga también
    assert "⭐ Ana &lt;Uno&gt; (Noche Uno) más de <b>23,5</b> puntos" in eur and eur.count("⭐") == 1
    assert "Ana" not in ts.match_block({**p, "np_pill": None}, [])
    acb = {**_basket(), "div": "ACB", "league_name": None, "np_pill": pill}    # y la ACB (18-dic)
    acb_txt = ts.match_block(acb, [])
    assert "🏀 ACB" in acb_txt and "⭐ Ana &lt;Uno&gt; (Noche Uno) más de <b>23,5</b> puntos" in acb_txt


# ── Criterio nuevo del 17-dic (ALL_MARKETS_LIVE): todos los mercados, ⭐ solo como marca ──────────

def test_interruptor_encendido():
    assert _LIVE_REAL is True


def test_modo_actual_sin_estrella_no_hay_pildora():
    p = _preview()                                     # córners local 60 %, sin ventaja medida
    assert ts.match_pills(p) == [] and ts.match_pills(p, all_markets=False) == []
    assert "⭐" not in ts.match_block(p)


def test_modo_nuevo_sale_sin_estrella_y_la_estrella_marca_lo_validado():
    p = _preview()
    p["stats"]["goals"] = {"available": True, "exp_home": 1.6, "exp_away": 0.9, "exp_total": 2.5, "lines": {
        "home": _block([(0.5, 0.80), (1.5, 0.52)]), "away": _block([(0.5, 0.66)]), "total": _block([(2.5, 0.46)])}}
    _edge(p, "goals", "home")
    pills = ts.match_pills(p, all_markets=True)
    assert [(x["key"], x["p"], x["star"]) for x in pills] == [
        ("goals", 0.80, True), ("goals", 0.66, False), ("corners", 0.60, False)]
    txt = ts.match_block(p, all_markets=True)
    assert "⭐ Athletic <b>marca</b> al menos 1 gol · <b>80 %</b>" in txt
    assert "\nEspanyol <b>marca</b> al menos 1 gol · <b>66 %</b>" in txt          # sin ⭐
    assert "\nAthletic más de <b>5,5</b> córners · <b>60 %</b>" in txt
    # las demás reglas siguen: muestra insuficiente sin píldoras
    assert ts.match_pills({**p, "low_sample": True}, all_markets=True) == []


def test_modo_nuevo_mitades_totales_sin_estrella_salen_por_equipo():
    p = _preview()
    p["stats"] = {"ht_goals": {"available": True, "exp_home": 0.7, "exp_away": 0.5, "exp_total": 1.2, "lines": {
        "home": _block([(0.5, 0.62)]), "away": _block([(0.5, 0.4)]), "total": _block([(0.5, 0.75)])}}}
    assert ts.match_pills(p) == []
    txt = ts.match_block(p, all_markets=True)
    assert "\nAthletic <b>marca</b> en la 1ª parte · <b>62 %</b>" in txt
    assert "⭐" not in txt


def test_modo_nuevo_cabecera_y_partidos_sin_estrella_arriba():
    a = _preview(home="Chelsea", away="Leeds", div="E0", ko="2026-11-21T12:30:00+00:00")
    b = _preview(home="Ath Bilbao", away="Espanol", ko="2026-11-21T20:00:00+00:00")
    _edge(b, "corners", "home")
    viejo = ts.build_messages([a, b], date(2026, 11, 21), all_markets=False)[0]
    nuevo = ts.build_messages([a, b], date(2026, 11, 21), all_markets=True)[0]
    assert "2 partidos · 1 con ⭐\n" + ts.STAR_LEGEND in viejo and "<b>Chelsea – Leeds</b>" not in viejo
    assert "2 partidos · 2 con tendencias · 1 con ⭐\n" + ts.STAR_LEGEND_ALL in nuevo
    assert "<b>Chelsea – Leeds</b>" in nuevo and "Sin tendencias destacadas" not in nuevo
    assert "\nChelsea más de <b>5,5</b> córners" in nuevo
    assert "⭐ Athletic más de <b>5,5</b> córners" in nuevo


def test_interruptor_encendido_cambia_el_valor_por_defecto(monkeypatch):
    p = _preview()
    monkeypatch.setattr(ts, "ALL_MARKETS_LIVE", True)
    assert len(ts.match_pills(p)) == 1
    assert "con tendencias" in ts.build_messages([p], date(2026, 11, 20))[0]


_PILL_OLD = {"player": "Ana Uno", "team": "Barcelona", "stat": "shots", "line": 1.5, "p": 0.72}
_PILL_REF = {"player": "Bea Dos", "team": "Barcelona", "stat": "sot", "line": 0.5, "p": 0.81, "edge": False,
             "edge_best": {**_PILL_OLD, "edge": True}}


def test_pildora_jugador_formatos_y_modos():
    # formato antiguo (sin «edge»): siempre con ⭐, en los dos modos
    for every in (False, True):
        assert ts.pick_player_pill(_PILL_OLD, every) is _PILL_OLD
    # formato nuevo sin validar: el criterio actual enseña la mejor validada; el nuevo, la mejor sin ⭐
    assert ts.pick_player_pill(_PILL_REF, False)["player"] == "Ana Uno"
    assert ts.pick_player_pill(_PILL_REF, True)["player"] == "Bea Dos"
    assert ts.pick_player_pill({**_PILL_REF, "edge_best": None}, False) is None
    p = {**_preview(), "player_pill": _PILL_REF}
    assert "⭐ Ana Uno (Barcelona) más de <b>1,5</b> remates · <b>72 %</b>" in ts.match_block(p, [], False)
    nuevo = ts.match_block(p, [], True)
    assert "\nBea Dos (Barcelona) más de <b>0,5</b> remates a puerta · <b>81 %</b>" in nuevo and "⭐" not in nuevo


def test_pildora_jugador_mercados_nuevos():
    """17-dic: mercados nuevos pp-v1 (faltas, paradas…) con su nombre y ⭐ solo si validados."""
    def txt(stat, line, edge=True):
        pill = {"player": "Ana Uno", "team": "Barcelona", "stat": stat, "line": line, "p": 0.7, "edge": edge}
        return ts.player_pill_html(pill)
    assert txt("fouls_c", 1.5) == "⭐ Ana Uno (Barcelona) más de <b>1,5</b> faltas cometidas · <b>70 %</b>"
    assert txt("fouls_d", 2.5) == "⭐ Ana Uno (Barcelona) más de <b>2,5</b> faltas recibidas · <b>70 %</b>"
    assert txt("saves", 2.5) == "⭐ Ana Uno (Barcelona) más de <b>2,5</b> paradas · <b>70 %</b>"
    assert txt("cards", 1.5, False) == "Ana Uno (Barcelona) más de <b>1,5</b> tarjetas · <b>70 %</b>"
    # 0,5 con texto propio (hoy sports-agent solo manda la de goles)
    assert txt("ga", 0.5) == "⭐ Ana Uno (Barcelona) <b>marca o asiste</b> · <b>70 %</b>"
    assert txt("cards", 0.5, False) == "Ana Uno (Barcelona) <b>ve tarjeta</b> · <b>70 %</b>"
    assert txt("goals", 0.5) == "⭐ Ana Uno (Barcelona) <b>marca</b> · <b>70 %</b>"


def test_pildora_jugador_en_europa_solo_con_el_criterio_nuevo():
    uefa = {**_preview(div="CL"), "group": "uefa", "player_pill": {**_PILL_OLD, "edge": False}}
    assert "Ana Uno" not in ts.match_block(uefa, [], False)
    assert "\nAna Uno (Barcelona)" in ts.match_block(uefa, [], True)


def test_np_pill_sin_validar_solo_con_el_criterio_nuevo():
    pill = {"player": "Cata Tres", "team": "Zorrovia", "stat": "reb", "line": 6.5, "p": 0.7, "edge": False}
    b = {**_basket(), "np_pill": pill}
    assert "Cata Tres" not in ts.match_block(b, [], False)
    assert "\nCata Tres (Zorrovia) más de <b>6,5</b> rebotes · <b>70 %</b>" in ts.match_block(b, [], True)


def test_vista_previa_dos_criterios_sin_enviar():
    a = _preview(home="Chelsea", away="Leeds", div="E0", ko="2026-11-21T12:30:00+00:00")
    b = _preview(home="Ath Bilbao", away="Espanol", ko="2026-11-21T20:00:00+00:00")
    _edge(b, "corners", "home")
    out = ts.preview_day([a, b], date(2026, 11, 21))
    assert out["day"] == "2026-11-21" and out["matches"] == 2 and out["live"] is False
    assert (out["actual"]["with_pills"], out["actual"]["star_pills"]) == (1, 1)
    assert (out["nuevo"]["with_pills"], out["nuevo"]["pills"], out["nuevo"]["star_pills"]) == (2, 2, 1)
    for k in ("actual", "nuevo"):
        assert out[k]["messages"] == len(out[k]["texts"]) == len(out[k]["lengths"]) == 1
        assert out[k]["lengths"][0] == ts.tg_len(out[k]["texts"][0]) <= ts.TG_LIMIT


def test_dia_de_madrid_elegido():
    d, lo, hi = ts.window_for_day(date(2026, 7, 1))
    assert lo == datetime(2026, 6, 30, 22, tzinfo=UTC) and hi == datetime(2026, 7, 1, 22, tzinfo=UTC)


def test_sin_estrella_en_linea_anadida_y_rebotes_de_baloncesto():
    # 24-dic (medición de las ⭐): línea añadida por la ficha («extra») y rebotes de baloncesto, sin ⭐.
    p = _preview()
    _edge(p, "corners", "home")
    p["stats"]["corners"]["lines"]["home"]["lines"]["over_5.5"]["extra"] = True
    assert ts.match_pills(p, False) == []                                         # criterio solo-validadas
    assert [(x["line"], x["star"]) for x in ts.match_pills(p, True)] == [(5.5, False)]
    b = _basket()
    _edge(b, "reb", "home")
    _edge(b, "ast", "home")
    stars = {x["key"]: x["star"] for x in ts.match_pills(b, True) if x["team"] == "Zorrovia Norte"}
    assert (stars["reb"], stars["ast"]) == (False, True)
    assert [x["key"] for x in ts.match_pills(b, False)] == ["ast"]


def test_pildora_jugador_rebotes_baloncesto_sin_estrella():
    pill = {"player": "Cata Tres", "team": "Zorrovia", "stat": "reb", "line": 6.5, "p": 0.7, "edge": True,
            "edge_best": None}
    b = {**_basket(), "np_pill": pill}
    assert "Cata Tres" not in ts.match_block(b, [], False)
    assert "\nCata Tres (Zorrovia) más de <b>6,5</b> rebotes · <b>70 %</b>" in ts.match_block(b, [], True)
    alt = {"player": "Dani Dos", "team": "Zorrovia", "stat": "ast", "line": 4.5, "p": 0.66, "edge": True}
    b["np_pill"] = {**pill, "edge_best": alt}
    assert "⭐ Dani Dos (Zorrovia)" in ts.match_block(b, [], False)
    assert pill["edge"] is True                                                   # la ficha guardada no cambia
