"""Jugadores en las fichas de Europa y de copa (pp-v1, SOLO referencia: sin ⭐ ni píldora). Datos
INVENTADOS (no se guardan respuestas reales de Highlightly en el repo, por sus términos). Sin red ni
Firestore."""
import asyncio
from datetime import date, datetime, timedelta, timezone

from analyzers import match_preview_cups_live as ml
from analyzers import match_preview_players_ref as pr
from analyzers import player_preview as pp
from analyzers.match_preview_store import web_match

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


def _pl(pid, pos, start, minutes, shots=0, sot=0, goals=0, assists=0):
    return {"player_id": pid, "name": f"Jugador {pid}", "position": pos, "is_substitute": not start,
            "minutes": minutes, "shots_total": shots, "shots_on_target": sot, "goals": goals, "assists": assists}


def _side(t):
    """Equipo t: delantero x01 (remata 4), medio x02 (1), suplente x03."""
    return [_pl(t * 100 + 1, "Forward", True, 90, 4, 2, 1), _pl(t * 100 + 2, "Midfielder", True, 85, 1),
            _pl(t * 100 + 3, "Midfielder", False, 10)]


def _doc(mid, div, day, h, a, hp_, ap_):
    return {"match_id": mid, "div": div, "season": "2627", "date": day, "fields_version": 2,
            "teams": [{"team_id": h, "team": f"E{h}", "side": "home", "players": hp_},
                      {"team_id": a, "team": f"E{a}", "side": "away", "players": ap_}]}


def _league_docs():
    """Dos ligas: SP1 (equipos 1, 2) donde se remata poco y E0 (equipos 3, 4) donde se remata mucho.
    El equipo 4 concede muchísimo en su liga."""
    out, mid = [], 0
    for r in range(10):
        day = (date(2026, 8, 20) + timedelta(days=7 * r)).isoformat()
        mid += 1
        out.append(_doc(f"s{mid}", "SP1", day, 1, 2, _side(1), _side(2)) if r % 2 == 0
                   else _doc(f"s{mid}", "SP1", day, 2, 1, _side(2), _side(1)))
        heavy = [_pl(301, "Forward", True, 90, 9, 4, 1), _pl(302, "Midfielder", True, 85, 6), _pl(303, "Midfielder", False, 10)]
        weak = [_pl(401, "Forward", True, 90, 2, 1), _pl(402, "Midfielder", True, 85, 1), _pl(403, "Midfielder", False, 10)]
        out.append(_doc(f"e{mid}", "E0", day, 3, 4, heavy, weak) if r % 2 == 0
                   else _doc(f"e{mid}", "E0", day, 4, 3, weak, heavy))
    return out


def _hist():
    return pr.build(_league_docs(), [], "2026-12-09")


def test_liga_de_cada_equipo_y_rival_de_otra_liga():
    hist, names, _ = _hist()
    assert hist.team_div == {1: "SP1", 2: "SP1", 3: "E0", 4: "E0"}
    same = hist.predict("SP1", "2627", "home", 1, 2, 101)
    # Rival de otra liga: el factor del rival se mide con la media de SU liga, no con la de SP1.
    cross = hist.predict("SP1", "2627", "home", 1, 3, 101, opp_div="E0")
    naive = hist.predict("SP1", "2627", "home", 1, 3, 101)
    # Sin opp_div, lo que concede el 3 (3 por partido) se compararía con la media de SP1 (5) y no con
    # la de E0 (9): parecería menos sólido de lo que es en su liga.
    assert naive["stats"]["shots"]["lam"] > cross["stats"]["shots"]["lam"]
    # El 4 concede más que la media de E0 → factor > 1 frente al 3, que concede menos.
    vs4 = hist.predict("SP1", "2627", "home", 1, 4, 101, opp_div="E0")
    assert vs4["stats"]["shots"]["lam"] > cross["stats"]["shots"]["lam"]
    # La misma liga no cambia con opp_div = la suya (fichas de liga y backtest, igual que antes).
    assert hist.predict("SP1", "2627", "home", 1, 2, 101, opp_div="SP1") == same
    # Rival sin liga conocida: factor 1.
    unk = hist.predict("SP1", "2627", "home", 1, 999, 101, opp_div="?")
    assert unk["stats"]["shots"]["lam"] > 0


def test_ref_players_sin_estrella_ordenados_por_remates():
    hist, names, _ = _hist()
    data = pp.ref_players(hist, names, "2627", 1, 3, "2026-12-10")
    assert data["home_div"] == "SP1" and data["away_div"] == "E0"
    assert [p["name"] for p in data["home"]] == ["Jugador 101", "Jugador 102"]      # suplente fuera
    assert [p["name"] for p in data["away"]] == ["Jugador 301", "Jugador 302"]
    assert all(not s["edge"] for side in ("home", "away") for p in data[side] for s in p["stats"].values())
    # Equipo sin liga con box score (fuera de las ligas cargadas): su lado vacío; los dos sin datos → None.
    one = pp.ref_players(hist, names, "2627", 1, 999, "2026-12-10")
    assert one["home"] and one["away"] == [] and "away_div" not in one
    assert pp.ref_players(hist, names, "2627", 998, 999, "2026-12-10") is None


def test_quien_juega_cuenta_la_rotacion_en_europa():
    hist, names, _ = _hist()
    assert pp.ref_candidates(hist, 1) == hist.candidates(1) == [101, 102]
    # En los dos últimos partidos de Europa el 101 salió desde el banquillo y el 103 de titular.
    eu = [{"date": d, "teams": [{"team_id": 1, "players": [
        _pl(101, "Forward", False, 20), _pl(102, "Midfielder", True, 90), _pl(103, "Midfielder", True, 90)]}]}
        for d in ("2026-11-05", "2026-11-26")]
    lu = pp.lineups_from_docs(eu)
    assert pp.ref_candidates(hist, 1, lu[1], before="2026-12-10") == [102, 103]
    # Lo de Europa posterior a la ficha no cuenta (walk-forward).
    assert pp.ref_candidates(hist, 1, lu[1], before="2026-11-01") == [101, 102]
    data = pp.ref_players(hist, names, "2627", 1, 3, "2026-12-10", extra=lu)
    assert [p["name"] for p in data["home"]] == ["Jugador 102", "Jugador 103"]
    assert data["home"][0]["last_date"] == "2026-11-26"           # su último partido, el de Europa


def test_load_and_build_lee_por_temporada_y_no_guarda_nombres_por_fila():
    calls = []

    def read(coll, seasons):
        calls.append((coll, tuple(seasons)))
        return iter(_league_docs()) if coll == pr.PLAYERS else iter([])

    fx = [{"match_id": "CL_2026-12-10_1", "date": "2026-12-10", "home_id": 1, "away_id": 3},
          {"match_id": "CL_2026-12-10_2", "date": "2026-12-10", "home_id": 998, "away_id": 999}]
    out = pr.load_and_build(fx, NOW, read=read)
    assert calls == [(pr.PLAYERS, pp.RECENT_SEASONS), (pr.PLAYERS_EU, ("2627",))]
    assert list(out) == ["CL_2026-12-10_1"]
    assert pr.summary_counts(fx, out) == {"partidos": 2, "con_jugadores": 1, "equipos_con_jugadores": 2,
                                          "equipos_sin_jugadores": 2, "jugadores": 4}
    names = {}
    g = pr.compact_games(_league_docs()[:1], names)[0]
    assert "name" not in g["home"]["players"][0] and names[101] == "Jugador 101"


def test_interruptor_y_fallo_sin_tumbar_las_fichas():
    fxs = [{"match_id": "m", "date": "2026-12-10", "hl_home_id": 1, "hl_away_id": 3}]
    s = {"errors": []}
    assert asyncio.run(pr.for_previews(fxs, NOW, False, lambda f, n: {"m": {}}, s, "t")) == {}   # apagado

    def boom(f, n):
        raise RuntimeError("x")
    assert asyncio.run(pr.for_previews(fxs, NOW, True, boom, s, "t")) == {}
    assert s["errors"] == ["aviso: jugadores no disponibles (ver logs del servicio)"]
    s2 = {"errors": []}
    got = asyncio.run(pr.for_previews(fxs, NOW, True, lambda f, n: {"m": {"home": [1], "away": []}}, s2, "t"))
    assert got == {"m": {"home": [1], "away": []}} and s2["jugadores"]["con_jugadores"] == 1


def test_copa_con_jugadores_y_sin_ellos_el_hash_no_cambia():
    from tests.test_match_preview_cups_live import NOW as CNOW, _league
    state = {"listed": {f"{lid}|{d}": "x" for lid in ml.LIVE_CUPS for d in ml.window_days(CNOW)},
             "fixtures": [{"hl_match_id": 9, "cup": 122477, "country": "ES", "date": "2026-12-16",
                           "kickoff_utc": "2026-12-16T20:00:00+00:00", "hl_home": "Athletic Club",
                           "hl_home_id": 1, "hl_away": "Real Betis", "hl_away_id": 2}],
             "id_names": {"updated_at": CNOW.isoformat(), "map": {"1": "Ath Bilbao", "2": "Betis"}}}
    bt = {"labels": {"corners_team": "medido en backtest"}}
    seen, a, b = [], {}, {}

    def loader(fixtures, now):
        seen.extend(fixtures)
        return {"ES_2026-12-16_9": {"home": [{"name": "X", "stats": {}}], "away": []}}

    asyncio.run(ml.run_cup_previews(dry_run=True, now=CNOW, highlightly=False, state=state, matches=_league(),
                                    backtest=bt, existing={}, players=True, players_loader=loader, collect=a))
    asyncio.run(ml.run_cup_previews(dry_run=True, now=CNOW, highlightly=False, state=state, matches=_league(),
                                    backtest=bt, existing={}, players=False, collect=b))
    assert seen == [{"match_id": "ES_2026-12-16_9", "date": "2026-12-16", "home_id": 1, "away_id": 2}]
    assert a["ES_2026-12-16_9"]["pp_players"]["home"][0]["name"] == "X"
    assert "pp_players" not in b["ES_2026-12-16_9"]          # sin jugadores: la ficha de siempre (mismo hash)


def test_europa_con_jugadores_y_web():
    from tests.test_match_preview_uefa_live import BE, IDS, SP, _fx, _previews
    got = {}

    def loader(fixtures, now):
        return {f["match_id"]: {"home": [{"name": "Y", "last_date": None, "low_sample": False,
                                          "stats": {"shots_player": {"lam": 1.2, "line": 0.5, "p": 0.7, "edge": False}}}],
                                "away": []} for f in fixtures}

    out = _previews([_fx(1, "CL", SP[0], BE[1], IDS[SP[0]], IDS[BE[1]])], players=True, players_loader=loader,
                    collect=got)
    assert out["ok"] and out["jugadores"]["con_jugadores"] == 1
    p = got["CL_2026-11-25_1"]
    assert p["pp_players"]["home"][0]["name"] == "Y"
    w = web_match({**p, "hash": "h", "computed_at": "x"})
    assert w["pp_players"]["home"][0]["stats"]["shots_player"]["edge"] is False
    assert web_match({**p, "group": "women"}).get("pp_players") is None


def test_equipo_sin_liga_esta_temporada_sale_sin_jugadores():
    docs = _league_docs()
    # El equipo 5 solo jugó en E0 la temporada pasada (bajó a una liga sin box score).
    old = [{**_doc(f"o{i}", "E0", f"2026-0{3 + i}-10", 5, 3, _side(5), _side(3)), "season": "2526"} for i in range(3)]
    hist, names, _ = pr.build(docs + old, [], "2026-12-09")
    assert hist.team_div[5] == "E0"
    data = pp.ref_players(hist, names, "2627", 5, 1, "2026-12-10")
    assert data["home"] == [] and "home_div" not in data and data["away"]


def test_fichas_de_liga_los_5_de_mas_remates_no_los_primeros_por_id():
    from analyzers.match_preview_store import _pp_players_data
    # Equipo 1: 7 titulares; los de id más bajo (101-103) rematan poco, los altos (104-107) mucho.
    def team(t):
        return [_pl(t * 100 + k, "Forward" if k >= 4 else "Defender", True, 90, k, 0) for k in range(1, 8)]
    docs = [_doc(f"x{r}", "SP1", (date(2026, 9, 1) + timedelta(days=7 * r)).isoformat(),
                 *((1, 2) if r % 2 == 0 else (2, 1)), team(1 if r % 2 == 0 else 2), team(2 if r % 2 == 0 else 1))
            for r in range(8)]
    hist, names, _ = pr.build(docs, [], "2026-12-09")
    assert len(hist.candidates(1)) == 7
    fx = {"div": "SP1", "home_team": "A", "away_team": "B"}
    data = _pp_players_data(hist, names, {("SP1", "A"): 1, ("SP1", "B"): 2}, {}, fx, "2627")
    assert [p["name"] for p in data["home"]] == [f"Jugador {i}" for i in (107, 106, 105, 104, 103)]


def test_interruptor_encendido():
    assert pr.REF_LIVE is True
