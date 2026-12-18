"""Mercados nuevos de jugadores (17-dic): marca o asiste, tarjeta, faltas cometidas y recibidas y paradas
del portero. Datos INVENTADOS. Sin red ni Firestore."""
import pytest
import importlib.util
import os
import random
from datetime import date, timedelta

from analyzers import player_preview as pp
_REAL = (pp.MARKETS, pp.STATS)          # valores reales del módulo, antes de la fixture


@pytest.fixture(autouse=True)
def _mercados_de_siempre(monkeypatch):
    """Estos tests se escribieron con los mercados de siempre (NEW_MARKETS_LIVE apagado); desde el 18-dic
    está encendido. Los que prueban los nuevos los encienden con su fixture o pasan ALL_* explícitamente."""
    monkeypatch.setattr(pp, "MARKETS", pp.BASE_MARKETS)
    monkeypatch.setattr(pp, "STATS", pp.BASE_STATS)



def _pl(pid, pos, start, minutes, rng, gk=False):
    shots = 0 if gk else rng.randint(0, 4)
    sot = rng.randint(0, shots)
    return {"player_id": pid, "name": f"Jugador {pid}", "position": pos, "is_substitute": not start,
            "minutes": minutes, "shots_total": shots, "shots_on_target": sot,
            "goals": 0 if gk else rng.randint(0, 1), "assists": 0 if gk else rng.randint(0, 1),
            "yellows": int(rng.random() < 0.2), "reds": 0,
            "fouls_committed": rng.randint(0, 3), "fouls_drawn": rng.randint(0, 3),
            "saves": rng.randint(1, 5) if gk else 0}


def _docs(season, start, rounds=14, seed=1):
    rng = random.Random(seed)
    pairs = [(1, 2), (3, 4), (1, 3), (2, 4), (1, 4), (2, 3)]
    out, mid = [], 0
    for r in range(rounds):
        day = (start + timedelta(days=7 * r)).isoformat()
        for h, a in pairs[(2 * r) % 6:(2 * r) % 6 + 2]:
            mid += 1

            def side(t):
                return [_pl(t * 100, "Goalkeeper", True, 90, rng, gk=True),
                        _pl(t * 100 + 1, "Forward", True, 90, rng),
                        _pl(t * 100 + 2, "Defender", True, 90, rng)]
            out.append({"match_id": f"{season}-{mid}", "div": "SP1", "season": season, "date": day,
                        "fields_version": 2,
                        "teams": [{"team_id": h, "side": "home", "players": side(h)},
                                  {"team_id": a, "side": "away", "players": side(a)}]})
    return out


def test_interruptor_encendido_las_fichas_llevan_todos_los_mercados():
    assert pp.NEW_MARKETS_LIVE
    assert _REAL == (pp.ALL_MARKETS, pp.ALL_STATS)
    assert set(pp.ALL_MARKETS) == set(pp.BASE_MARKETS) | set(pp.NEW_MARKETS)


def test_row_stats_nuevos():
    p = {"shots_total": 2, "shots_on_target": 1, "goals": 1, "assists": 1, "yellows": 1, "reds": 1,
         "fouls_committed": 3, "fouls_drawn": 0, "saves": 0}
    st = pp.row_stats(p, 2, pp.ALL_STATS)
    assert st["ga"] == 2 and st["cards"] == 2 and st["fouls_c"] == 3 and st["fouls_d"] == 0 and st["saves"] == 0
    assert pp.row_stats(p, 1, pp.ALL_STATS)["ga"] is None        # sin asistencias, sin «marca o asiste»
    assert pp.row_stats({"shots_total": 1}, 2, pp.ALL_STATS)["fouls_c"] is None
    assert set(pp.row_stats(p, 2)) == set(pp.BASE_STATS)


def test_portero_solo_paradas_y_de_campo_sin_paradas():
    games = pp.games_from_docs(_docs("2526", date(2025, 8, 15)), pp.ALL_STATS)
    h = pp.History(stats=pp.ALL_STATS)
    for g in games:
        h.update(g)
    assert h.gk_candidates(1) == [100] and 100 not in h.candidates(1)
    gk = h.predict("SP1", "2526", "home", 1, 2, 100)
    assert set(gk["stats"]) == {"saves"} and gk["stats"]["saves"]["lam"] > 0
    fw = h.predict("SP1", "2526", "home", 1, 2, 101)
    assert "saves" not in fw["stats"] and {"ga", "cards", "fouls_c", "fouls_d"} <= set(fw["stats"])
    # sin paradas en el historial (fichas): ni porteros
    h0 = pp.History()
    for g in pp.games_from_docs(_docs("2526", date(2025, 8, 15))):
        h0.update(g)
    assert h0.gk_candidates(1) == [] and h0.predict("SP1", "2526", "home", 1, 2, 100) is None


def test_backtest_con_mercados_nuevos_no_cambia_los_de_siempre():
    docs = _docs("2425", date(2024, 8, 15), seed=1) + _docs("2526", date(2025, 8, 15), seed=2)
    base_p, base_pos, _ = pp.backtest_rows(pp.games_from_docs(docs))
    all_p, all_pos, counts = pp.backtest_rows(pp.games_from_docs(docs, pp.ALL_STATS), pp.ALL_MARKETS)
    assert {r[2] for r in all_p} == set(pp.ALL_MARKETS)
    assert [r for r in all_p if r[2] in pp.BASE_MARKETS] == base_p
    assert [r for r in all_pos if r[2] in pp.BASE_MARKETS] == base_pos
    assert counts["porteros: evaluados"] > 0


def test_cobertura():
    docs = _docs("2526", date(2025, 8, 15))
    cov = pp.data_coverage(docs)
    assert cov["lados"] == 2 * len(docs)
    assert cov["saves"]["con_portero"] == 1.0 and cov["ok"]["ga_player"]
    # paradas a 0 con remates a puerta del rival sin gol → sin dato; faltas a 0 → sin dato
    for d in docs:
        for t in d["teams"]:
            for p in t["players"]:
                p["saves"], p["fouls_committed"] = 0, 0
                if p["position"] == "Forward":
                    p["shots_on_target"], p["goals"] = 3, 0
    cov = pp.data_coverage(docs)
    assert cov["saves"]["con_dato"] == 0.0 and not cov["ok"]["saves_player"]
    assert not cov["ok"]["fouls_c_player"]


def _script():
    path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "scripts", "ops", "player_backtest.py")
    spec = importlib.util.spec_from_file_location("player_backtest", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_script_solo_anade_los_nuevos_sin_tocar_las_estrellas_de_siempre():
    pb = _script()
    docs = _docs("2425", date(2024, 8, 15), seed=1) + _docs("2526", date(2025, 8, 15), seed=2)
    lines, cov = pb.coverage_new(docs)
    assert lines and "lados" in lines[0]
    out = pb.compute(pp.games_from_docs(docs, pp.ALL_STATS), pp.ALL_MARKETS)
    assert set(out["labels"]) == set(pp.ALL_MARKETS)
    existing = {"labels": {mk: "ventaja medida" for mk in pp.BASE_MARKETS},
                "lines": {mk: list(v[1]) for mk, v in pp.BASE_MARKETS.items()},
                "metrics": {"vs_jugador": {"shots_player": {"x": 1}}, "vs_posicion": {}},
                "recent": {"vs_jugador": {}, "vs_posicion": {}}}
    doc = pb.merge_new(existing, out, "2026-12-17T00:00:00+00:00", cov)
    assert all(doc["labels"][mk] == "ventaja medida" for mk in pp.BASE_MARKETS)
    assert set(pp.NEW_MARKETS) <= set(doc["labels"]) and doc["metrics"]["vs_jugador"]["shots_player"] == {"x": 1}
    assert set(pp.NEW_MARKETS) <= set(doc["metrics"]["vs_posicion"]) and doc["new_markets_excluded"] == []
    # la vista previa (player_preview_show) sigue llamando compute(games) con los de siempre
    assert set(pb.compute(pp.games_from_docs(docs))["labels"]) == set(pp.BASE_MARKETS)
