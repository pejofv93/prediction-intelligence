"""Tests del modelo de jugadores de la NBA (np-v1): puro, sin red ni Firestore."""
import math
import random
from datetime import date, timedelta

import pytest

from analyzers import nba_player_preview as npp


def _ath(pid, name, pos, starter, stats, dnp=False):
    return {"athlete": {"id": pid, "displayName": name, "position": {"abbreviation": pos}},
            "starter": starter, "didNotPlay": dnp, "stats": stats}


def _summary(completed=True):
    names = ["MIN", "PTS", "FG", "3PT", "FT", "REB", "AST", "TO", "STL", "BLK", "OREB", "DREB", "PF", "+/-"]
    def blk(tid, rows):
        return {"team": {"id": tid}, "statistics": [{"names": names, "athletes": rows}]}
    return {
        "header": {"season": {"type": 2}, "competitions": [{
            "status": {"type": {"completed": completed}},
            "competitors": [{"homeAway": "home", "team": {"id": "1", "abbreviation": "BOS"}},
                            {"homeAway": "away", "team": {"id": "2", "abbreviation": "NYK"}}]}]},
        "boxscore": {"players": [
            blk("2", [_ath("20", "B Uno", "PG", True, ["30", "12", "4-9", "2-5", "2-2", "3", "7", "1", "0", "0", "0", "3", "2", "+1"])]),
            blk("1", [_ath("10", "A Uno", "SF", True, ["36:30", "25", "9-18", "3-7", "4-4", "8", "5", "2", "1", "0", "1", "7", "3", "+5"]),
                      _ath("11", "A Dos", "C", False, ["--"] * 14, dnp=True),
                      _ath("12", "A Tres", "G-F", False, ["0", "0", "0-0", "0-0", "0-0", "0", "0", "0", "0", "0", "0", "0", "0", "0"])]),
        ]},
    }


def test_game_from_summary_parses_players_by_team_id():
    rec, why = npp.game_from_summary(_summary(), "401", "20251205", "N2025")
    assert why is None
    assert rec["date"] == "2025-12-05" and rec["stype"] == 2 and rec["home"]["code"] == "BOS"
    assert [p["pid"] for p in rec["home"]["players"]] == ["10"]        # sin el que no jugó ni el de 0 min
    p = rec["home"]["players"][0]
    assert (p["pos"], p["start"], p["min"], p["pts"], p["reb"], p["ast"], p["fg3m"]) == ("F", True, 36, 25, 8, 5, 3)
    assert rec["away"]["players"][0]["pos"] == "G"


def test_game_from_summary_not_finished():
    assert npp.game_from_summary(_summary(completed=False), "401", "20251205", "N2025") == (None, "no_terminado")


def test_position_map():
    assert npp.position({"position": {"abbreviation": "G-F"}}) == "G"
    assert npp.position({"position": {"abbreviation": "PF"}}) == "F"
    assert npp.position({}) is None


def test_nb_over_matches_poisson_and_is_monotonic():
    lam = 2.3
    pois = 1 - sum(math.exp(-lam) * lam ** k / math.factorial(k) for k in range(2))
    assert npp.nb_over(lam, 1.0, 1.5) == pytest.approx(pois)
    assert npp.nb_over(lam, 1.5, 1.5) < pois            # más varianza con media baja: más ceros
    ps = [npp.nb_over(20.0, 2.0, ln) for ln in (10.5, 15.5, 19.5, 24.5, 30.5)]
    assert ps == sorted(ps, reverse=True) and 0 < ps[-1] < ps[0] < 1
    assert npp.nb_over(0.0, 2.0, 0.5) == 0.0


def test_lines_for():
    assert npp.lines_for(21.7, "pts") == (17.5, 21.5, 25.5)
    assert npp.lines_for(1.2, "fg3m") == (0.5, 1.5, 2.5)
    assert npp.lines_for(0.3, "fg3m") == (0.5, 1.5)


def _season(seed=1, teams=4, rounds=12, season="N2024", start=date(2024, 10, 22)):
    """Liga sintética: cada equipo 6 jugadores fijos; jornada = un día, todos juegan."""
    rnd = random.Random(seed)
    roster = {t: [(f"{t}{i}", "GFC"[i % 3], i < 5) for i in range(6)] for t in range(teams)}
    games, d = [], start
    for r in range(rounds):
        order = list(range(teams))
        rnd.shuffle(order)
        for h, a in zip(order[::2], order[1::2]):
            g = {"gid": f"{season}{r}{h}{a}", "season": season, "date": d.isoformat(), "stype": 2}
            for side, t in (("home", h), ("away", a)):
                ps = []
                for pid, pos, st in roster[t]:
                    m = 34 if st else 18
                    ps.append({"pid": pid, "name": pid, "pos": pos, "start": st, "min": m,
                               "pts": rnd.randint(5, 30) if st else rnd.randint(0, 10), "reb": rnd.randint(1, 10),
                               "ast": rnd.randint(0, 8), "fg3m": rnd.randint(0, 4)})
                g[side] = {"tid": str(t), "code": f"T{t}", "players": ps}
            games.append(g)
        d += timedelta(days=1)
    return games


def test_history_candidates_and_predict():
    games = _season()
    hist = npp.History()
    for g in games:
        hist.update(g)
    cands = hist.candidates("0")
    assert cands == sorted(f"0{i}" for i in range(6))      # todos > 15 min y en los 3 últimos
    pred = hist.predict("N2024", "home", "0", "1", "00")
    assert pred and not pred["low_sample"] and pred["exp_min"] == 34
    for s in npp.STATS:
        st = pred["stats"][s]
        assert st["mu"] > 0 and st["ref_player"] > 0 and st["ref_pos"] > 0


def test_traded_player_is_not_candidate():
    games = _season(rounds=6)
    hist = npp.History()
    for g in games:
        hist.update(g)
    # el jugador 10 aparece ahora con el equipo 0 en su último partido
    g = dict(games[-1])
    hist.player_last["10"].append((g["date"], 30, "0"))
    assert not hist.same_team("10", "1")


def test_backtest_rows_walk_forward():
    games = _season(season="N2023", rounds=10) + _season(seed=2, season="N2024", start=date(2024, 10, 22), rounds=10)
    rows_p, rows_pos, counts, phi = npp.backtest_rows(games, eval_seasons=("N2024",))
    assert rows_p and len(rows_p) == len(rows_pos)
    assert {r[0] for r in rows_p} == {"N2024"} and {r[2] for r in rows_p} == set(npp.MARKETS)
    assert all(0.0 <= r[5] <= 1.0 and 0.0 <= r[6] <= 1.0 and r[4] in (0, 1) for r in rows_p)
    assert counts["evaluados"] > 0 and set(phi) == set(npp.STATS)


def test_games_rs_filters_playoffs():
    g = _season(rounds=1)
    po = dict(g[0], stype=3, gid="po")
    assert [x["gid"] for x in npp.games_rs(g + [po])] == sorted(x["gid"] for x in g)


def test_pildora_solo_en_la_linea_de_la_media_del_jugador():
    games = _season(rounds=12)
    hist = npp.history_from(games)
    labels = {mk: npp.LABEL_EDGE_NAME for mk in npp.MARKETS}
    sec, pill = npp.ficha_players(hist, npp.FixedPhi({}), labels, "N2024", "0", "1", "Cero", "Uno")
    assert sec and len(sec["home"]) == 5
    if pill:
        pred = hist.predict("N2024", "home" if pill["team"] == "Cero" else "away",
                            *(("0", "1") if pill["team"] == "Cero" else ("1", "0")), pill["player"])
        assert pill["line"] == math.floor(pred["stats"][pill["stat"]]["ref_player"]) + 0.5 > 0.5
        assert npp.PILL_MIN <= pill["p"] <= npp.PILL_MAX
        assert pill["edge"] is True and "edge_best" not in pill


def test_pildora_de_cualquier_mercado_con_marca_de_estrella():
    """17-dic: sin ⭐ en ningún mercado también hay píldora (edge False); con ⭐ solo en uno, si la mejor
    no es de ese mercado, la mejor con ⭐ va en edge_best."""
    games = _season(rounds=12)
    hist = npp.history_from(games)
    args = (hist, npp.FixedPhi({}))
    rest = ("N2024", "0", "1", "Cero", "Uno")
    todas = npp.ficha_players(*args, {mk: npp.LABEL_EDGE_NAME for mk in npp.MARKETS}, *rest)[1]
    ninguna = npp.ficha_players(*args, {}, *rest)[1]
    if todas is None:
        assert ninguna is None
        return
    assert ninguna == {**todas, "edge": False}
    mk_best = next(mk for mk, st in npp.MARKETS.items() if st == todas["stat"])
    otros = {mk: npp.LABEL_EDGE_NAME for mk in npp.MARKETS if mk != mk_best}
    una = npp.ficha_players(*args, otros, *rest)[1]
    assert una["edge"] is False and {k: v for k, v in una.items() if k not in ("edge", "edge_best")} == \
        {k: v for k, v in todas.items() if k != "edge"}
    if "edge_best" in una:
        assert una["edge_best"]["edge"] is True and una["edge_best"]["stat"] != todas["stat"]
        assert una["edge_best"]["p"] <= una["p"]


# ── Euroliga ──

def _eur_box(home_pts=80, away_pts=75):
    def ps(prefix, pts):
        rows = [{"Player_ID": f"P{prefix}01   ", "Player": "LARGO, ANA", "IsStarter": 1, "IsPlaying": 0,
                 "Minutes": "30:10", "Points": pts - 10, "TotalRebounds": 5, "Assistances": 3, "FieldGoalsMade3": 2},
                {"Player_ID": f"P{prefix}02", "Player": "CORTO, BEA", "IsStarter": 0, "IsPlaying": 1,
                 "Minutes": "12:00", "Points": 10, "TotalRebounds": 1, "Assistances": 0, "FieldGoalsMade3": 0},
                {"Player_ID": f"P{prefix}03", "Player": "BANCO, CECI", "IsStarter": 0, "IsPlaying": 0,
                 "Minutes": "DNP", "Points": 0, "TotalRebounds": 0, "Assistances": 0, "FieldGoalsMade3": 0}]
        return {"PlayersStats": rows, "totr": {"Points": pts}}
    return {"Stats": [ps("9", away_pts), ps("1", home_pts)]}       # el local no siempre va primero


def _eur_game(code=7, status="result", phase="RS"):
    return {"code": code, "status": status, "date": "2025-10-02T18:00:00.000Z", "season": {"code": "E2025"},
            "phaseType": {"code": phase}, "home": {"code": "AAA", "score": 80}, "away": {"code": "BBB", "score": 75}}


def test_game_from_eur():
    rec, why = npp.game_from_eur(_eur_game(), _eur_box(), {"101": "G", "102": "C"})
    assert why is None and rec["gid"] == "7" and rec["stype"] == 2 and rec["date"] == "2025-10-02"
    h = rec["home"]
    assert h["tid"] == "AAA" and [p["pid"] for p in h["players"]] == ["101", "102"]      # sin el DNP
    assert h["players"][0] == {"pid": "101", "name": "Ana Largo", "pos": "G", "start": True, "min": 30,
                               "pts": 70, "reb": 5, "ast": 3, "fg3m": 2}
    assert rec["away"]["players"][0]["pts"] == 65
    assert npp.game_from_eur(_eur_game(phase="PO"), _eur_box(), {})[0]["stype"] == 3
    assert npp.game_from_eur(_eur_game(status="confirmed"), _eur_box(), {}) == (None, "no_terminado")
    assert npp.game_from_eur(_eur_game(), _eur_box(81, 75), {}) == (None, "puntos_no_cuadran")


def test_eur_positions_y_temporadas():
    people = {"data": [{"person": {"code": "008811"}, "positionName": "Center"},
                       {"person": {"code": "007200"}, "positionName": "Guard"},
                       {"person": {"code": "1"}, "positionName": None}]}
    assert npp.eur_positions(people) == {"008811": "C", "007200": "G"}
    assert npp.prev_season("E2025") == "E2024" and npp.prev_season("N2025") == "N2024"
    assert npp.seasons_of("EUR")["all"] == ("E2023", "E2024", "E2025", "E2026")
    assert npp.metrics_doc("EUR") == "np-v1-EUR_backtest"


def test_calibracion_platt_puntos_y_rebotes_nba():
    # 24-dic: Platt p' = σ(a + b·logit p). Puntos NBA (0,024; 0,823), Euroliga (0,038; 0,866), rebotes NBA.
    import math
    def platt(p, a, b):
        return 1 / (1 + math.exp(-(a + b * math.log(p / (1 - p)))))
    assert abs(npp.calibrate(0.94, "NBA", "pts") - platt(0.94, 0.024, 0.823)) < 1e-12
    assert 0.89 < npp.calibrate(0.94, "NBA", "pts") < 0.91           # tramo 0,9-1: 94 → 89 real
    assert abs(npp.calibrate(0.85, "EUR", "pts") - platt(0.85, 0.038, 0.866)) < 1e-12
    assert abs(npp.calibrate(0.85, "NBA", "reb") - platt(0.85, -0.036, 0.950)) < 1e-12
    assert npp.calibrate(0.85, "EUR", "reb") == 0.85                 # b ≈ 1: sin tocar
    assert npp.calibrate(0.85, "NBA", "ast") == 0.85
    assert npp.calibrate(0.89, "ACB", "pts") == 0.89                 # sin medida
    assert npp.calibrate(0.89, None, "pts") == 0.89
    ps = [npp.calibrate(p / 100, "NBA", "pts") for p in range(1, 100)]
    assert ps == sorted(ps)                                           # monótona
    assert 0.0 < npp.calibrate(0.0, "NBA", "pts") < npp.calibrate(1.0, "NBA", "pts") < 1.0
