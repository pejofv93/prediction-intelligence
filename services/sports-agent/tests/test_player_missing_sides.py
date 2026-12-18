"""Lado ausente en los jugadores de fútbol (18-dic-2026, decisión del usuario): «un campo que no manda
Highlightly queda como ausente y ese lado no entra en el cálculo de ese mercado». Datos INVENTADOS.
Sin red ni Firestore."""
from datetime import date, timedelta

from analyzers import match_preview_docs_cache as dc
from analyzers import player_preview as pp
from collectors import highlightly_players as h


# ── Colector: fields_present por equipo ──────────────────────────────────────

def _raw_player(pid, pos, minutes, **st):
    return {"id": pid, "name": f"J{pid}", "position": pos, "isSubstitute": False, "minutesPlayed": minutes,
            "statistics": st}


_FULL = {"shotsTotal": 1, "shotsOnTarget": 0, "fouledOthers": 1, "fouledByOthers": 1, "cardsYellow": 0,
         "cardsRed": 0, "goalsSaved": 0, "goalsScored": 0, "assists": 0, "shotsOffTarget": 1}
META = {"match_id": 7, "div": "SP1", "season": "2627", "date": "2026-12-01", "home_team": "Local",
        "away_team": "Visitante", "home_team_id": 1, "away_team_id": 2}


def test_colector_guarda_los_campos_que_trae_cada_equipo():
    sin_faltas = {k: v for k, v in _FULL.items() if k != "fouledOthers"}
    raw = [
        {"team": {"id": 1, "name": "Local"}, "players": [
            _raw_player(11, "Forward", 90, **_FULL),
            # le falta goalsSaved y llega null en assists: el equipo los trae en el otro jugador
            _raw_player(12, "Defender", 90, **{**{k: v for k, v in _FULL.items() if k != "goalsSaved"},
                                               "assists": None})]},
        {"team": {"id": 2, "name": "Visitante"}, "players": [
            _raw_player(21, "Forward", 90, **sin_faltas),
            _raw_player(22, "Defender", 90, **{**sin_faltas, "fouledByOthers": ""}),
            _raw_player(23, "Midfielder", 0, **_FULL)]},          # sin minutos: no cuenta
    ]
    doc = h.parse_box_score(raw, META)
    home, away = doc["teams"]
    assert set(home["fields_present"]) == set(h._PLAYER_FIELDS.values())
    assert home["players"][1]["saves"] == 0 and home["players"][1]["assists"] == 0   # como siempre: 0
    assert "fouls_committed" not in away["fields_present"]
    assert "fouls_drawn" in away["fields_present"]           # lo trae el 21
    assert away["players"][0]["fouls_committed"] == 0         # el doc sigue igual (0)
    assert pp.side_absent(away, home) == {"fouls_c"}
    assert pp.side_absent(home, away) == set()


# ── side_absent / side_has ───────────────────────────────────────────────────

def _p(pid, pos="Forward", minutes=90, **kw):
    base = {"player_id": pid, "name": f"J{pid}", "position": pos, "is_substitute": False, "minutes": minutes,
            "shots_total": 0, "shots_on_target": 0, "goals": 0, "assists": 0, "yellows": 0, "reds": 0,
            "fouls_committed": 0, "fouls_drawn": 0, "saves": 0}
    base.update(kw)
    return base


def _team(players, side="home", tid=1, **kw):
    return {"team_id": tid, "side": side, "players": players, **kw}


def test_docs_viejos_ceros_imposibles():
    a = _team([_p(1, "Goalkeeper"), _p(2)])                     # todo 0
    b = _team([_p(3, shots_total=4, shots_on_target=3, goals=1, fouls_committed=2, fouls_drawn=1)], "away", 2)
    assert pp.side_absent(a, b) == {"shots", "sot", "off", "fouls_c", "fouls_d", "saves"}
    # goles, asistencias (marca o asiste) y tarjetas no se infieren: 0 es posible
    for mk in ("goals_player", "assists_player", "ga_player", "cards_player"):
        assert pp.side_has(a, b, mk)
    assert not pp.side_has(a, b, "saves_player") and not pp.side_has(a, b, "fouls_c")


def test_paradas_cero_posibles_si_el_rival_no_tuvo_a_puerta_sin_gol():
    gk = _team([_p(1, "Goalkeeper"), _p(2, shots_total=2, fouls_committed=1, fouls_drawn=1)])
    rival = _team([_p(3, shots_total=3, shots_on_target=2, goals=2, fouls_committed=1, fouls_drawn=1)], "away", 2)
    assert pp.side_absent(gk, rival) == set()                  # 2 a puerta, 2 goles: 0 paradas posible
    rival["players"][0]["goals"] = 1
    assert pp.side_absent(gk, rival) == {"saves"}


def test_un_jugador_sin_minutos_no_cuenta():
    a = _team([_p(1, shots_total=0), _p(2, minutes=0, shots_total=3, fouls_committed=2, fouls_drawn=2)])
    assert {"shots", "fouls_c", "fouls_d"} <= pp.side_absent(a, _team([_p(3)], "away", 2))


def test_con_fields_present_manda_la_lista_y_no_se_infiere():
    # todo 0 pero los campos llegaron: con dato
    a = _team([_p(1, "Goalkeeper")], fields_present=sorted(h._PLAYER_FIELDS.values()))
    b = _team([_p(3, shots_total=4, shots_on_target=3, goals=1)], "away", 2)
    assert pp.side_absent(a, b) == set()
    a["fields_present"] = [f for f in a["fields_present"] if f not in ("fouls_drawn", "shots_on_target")]
    assert pp.side_absent(a, b) == {"fouls_d", "sot", "off"}
    assert pp.side_absent(a, b, ("shots", "fouls_d")) == {"fouls_d"}


def test_fields_present_paradas_solo_con_a_puerta_del_rival_sin_gol():
    fields = [f for f in h._PLAYER_FIELDS.values() if f != "saves"]
    a = _team([_p(1, "Goalkeeper", shots_total=1, fouls_committed=1, fouls_drawn=1)], fields_present=fields)
    rival = _team([_p(3, shots_total=2, shots_on_target=2, goals=2)], "away", 2)
    assert pp.side_absent(a, rival) == set()                    # 2 a puerta, 2 goles: 0 paradas posible
    rival["players"][0]["goals"] = 1
    assert pp.side_absent(a, rival) == {"saves"}


def test_doc_nuevo_sin_goles_ni_rojas_sigue_evaluando_marca_o_asiste_y_tarjeta():
    """Si la API omitiera goalsScored y cardsRed en un equipo (p. ej. por valer 0), marca o asiste y
    tarjeta NO quedan ausentes: se evalúan como hoy."""
    fields = [f for f in h._PLAYER_FIELDS.values() if f not in ("goals", "reds")]
    docs = []
    for r in range(16):
        d = _doc(r, (date(2024, 8, 1) + timedelta(days=7 * r)).isoformat(), home_fc=2)
        d["season"] = "2425"
        d["teams"][0]["fields_present"] = fields
        d["teams"][1]["fields_present"] = sorted(h._PLAYER_FIELDS.values())
        docs.append(d)
    home, away = docs[0]["teams"]
    for mk in ("ga_player", "cards_player", "goals_player"):
        assert pp.side_has(home, away, mk)
    games = pp.games_from_docs(docs, pp.ALL_STATS)
    assert all(g["home"]["absent"] == () for g in games)
    rows_p, _, counts = pp.backtest_rows(games, pp.ALL_MARKETS)
    assert not any(k.startswith("ausente: ") for k in counts)
    from collections import Counter
    for mk in ("ga_player", "cards_player"):
        per = Counter(r[7] for r in rows_p if r[2] == mk)
        assert per and all(n == 2 * len(pp.ALL_MARKETS[mk][1]) for n in per.values())   # los dos lados


# ── Modelo: el lado ausente no entra en ese mercado; los demás sí ────────────

def _doc(mid, day, home_fc, away_fc=2, home_shots=2):
    # cada uno con 1 a puerta y 1 gol: paradas 0 posibles (no se infiere ausente)
    return {"match_id": mid, "div": "SP1", "season": "2526", "date": day, "fields_version": 2,
            "teams": [_team([_p(10, shots_total=home_shots, shots_on_target=1, goals=1,
                                fouls_committed=home_fc, fouls_drawn=1)], "home", 1),
                      _team([_p(20, shots_total=1, shots_on_target=1, goals=1, fouls_committed=away_fc,
                                fouls_drawn=1)], "away", 2)]}


def test_games_from_docs_marca_el_lado_y_deja_lo_demas():
    g = pp.games_from_docs([_doc(1, "2025-09-01", home_fc=0)], pp.ALL_STATS)[0]
    assert g["home"]["absent"] == ("fouls_c",) and g["away"]["absent"] == ()
    st = g["home"]["players"][0]["st"]
    assert st["fouls_c"] is None and st["fouls_d"] == 1 and st["shots"] == 2
    assert g["home"]["tot"]["fouls_c"] is None and g["home"]["tot"]["shots"] == 2
    assert g["away"]["players"][0]["st"]["fouls_c"] == 2


def test_historial_no_cuenta_el_lado_ausente():
    docs = [_doc(1, "2025-09-01", home_fc=0), _doc(2, "2025-09-08", home_fc=3)]
    hist = pp.History(stats=pp.ALL_STATS)
    for g in pp.games_from_docs(docs, pp.ALL_STATS):
        hist.update(g)
    acc = hist.player[10]["2526"]
    assert acc["n"] == 2 and acc["n_ok"]["fouls_c"] == 1 and acc["sum"]["fouls_c"] == 3
    assert acc["n_ok"]["shots"] == 2                           # remates del mismo lado: siguen
    pos = hist.pos[("SP1", "2526", "Forward")]
    assert pos["apps"]["fouls_c"] == 3 and pos["apps"]["shots"] == 4   # 1 + 2 del rival / 2 + 2
    lg = hist.league[("SP1", "2526")]
    assert lg["n"]["fouls_c"] == 3 and lg["n"]["shots"] == 4
    assert hist.conc[2]["2526"]["n"]["fouls_c"] == 1           # lo que concede el rival: solo el bueno


def test_backtest_cuenta_lados_ausentes_por_mercado_y_no_los_evalua():
    start = date(2024, 8, 1)
    docs = []
    for r in range(16):
        day = (start + timedelta(days=7 * r)).isoformat()
        d = _doc(r, day, home_fc=0 if r % 2 else 2, home_shots=0 if r == 15 else 2)
        d["season"] = "2425"
        docs.append(d)
    games = pp.games_from_docs(docs, pp.ALL_STATS)
    rows_p, rows_pos, counts = pp.backtest_rows(games, pp.ALL_MARKETS)
    in_eval = sum(1 for g in games if g["season"] in pp.EVAL_SEASONS)
    assert in_eval == 16
    assert counts["ausente: fouls_c_player"] == 8
    assert counts["ausente: shots_player"] == counts["ausente: sot_player"] == counts["ausente: off_player"] == 1
    assert "ausente: fouls_d_player" not in counts
    # por partido: faltas cometidas con 3 líneas por jugador evaluado; en los impares el local no entra
    from collections import Counter
    fc = Counter(r[7] for r in rows_p if r[2] == "fouls_c_player")
    n_fc = len(pp.ALL_MARKETS["fouls_c_player"][1])
    assert fc and all(n == (n_fc if mid % 2 else 2 * n_fc) for mid, n in fc.items())
    fd = Counter(r[7] for r in rows_p if r[2] == "fouls_d_player")
    assert all(n == 2 * len(pp.ALL_MARKETS["fouls_d_player"][1]) for n in fd.values())   # los dos lados
    sh = Counter(r[7] for r in rows_p if r[2] == "shots_player")
    n_sh = len(pp.ALL_MARKETS["shots_player"][1])
    assert sh[15] == n_sh and all(n == 2 * n_sh for mid, n in sh.items() if mid != 15)


# ── Copia incremental: fields_present pasa; las copias viejas (4 elementos) siguen leyéndose ──

def test_project_box_lleva_fields_present_y_lee_lo_viejo():
    d = _doc(1, "2025-09-01", home_fc=0)
    d["teams"][0]["fields_present"] = ["fouls_drawn", "shots_total"]
    back = dc.unproject_box(dc.project_box(d))
    assert back["teams"][0]["fields_present"] == ["fouls_drawn", "shots_total"]
    assert "fields_present" not in back["teams"][1]
    old = dc.project_box(_doc(1, "2025-09-01", home_fc=0))
    assert all(len(t) == 4 for t in old[5])
    back = dc.unproject_box(old)
    assert pp.side_absent(back["teams"][0], back["teams"][1]) == {"fouls_c"}   # inferido por el 0


def test_data_coverage_usa_la_misma_regla():
    cov = pp.data_coverage([_doc(1, "2025-09-01", home_fc=0)])
    assert cov["lados"] == 2 and cov["fouls_c"]["con_dato"] == 0.5 and cov["fouls_d"]["con_dato"] == 1.0
    d = _doc(1, "2025-09-01", home_fc=0)
    d["teams"][0]["fields_present"] = sorted(h._PLAYER_FIELDS.values())     # llegó: el 0 es un 0
    assert pp.data_coverage([d])["fouls_c"]["con_dato"] == 1.0
