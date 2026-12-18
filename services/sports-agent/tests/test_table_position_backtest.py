"""scripts/ops/table_position_backtest.py: tabla reconstruida sin mirar al futuro, misma regla que el motor y
recorrido completo con CSV de mentira (sin red ni Firestore)."""
import importlib.util
import os
import random
from datetime import date, timedelta

import pytest

from analyzers import value_bet_engine as vbe

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
_spec = importlib.util.spec_from_file_location(
    "table_position_backtest", os.path.join(_ROOT, "scripts", "ops", "table_position_backtest.py"))
tb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tb)


def _m(day, home, away, gh, ga, div="E0", season="2324", odds=(2.0, 3.4, 3.8), close=(2.0, 3.4, 3.8)):
    return {"div": div, "season": season, "date": day, "time": "", "home": home, "away": away, "gh": gh, "ga": ga,
            "avg": odds, "max": odds, "close": close}


def test_tabla_solo_con_partidos_anteriores():
    rows = [_m("2023-08-12", "A", "B", 2, 0), _m("2023-08-12", "C", "D", 1, 1),
            _m("2023-08-19", "B", "C", 3, 1), _m("2023-08-19", "D", "A", 0, 0),
            _m("2023-08-26", "A", "C", 0, 1)]
    t = tb.build_tables(rows)
    first = t[("E0", "2324", "2023-08-12")]
    assert {k: v["points"] for k, v in first.items()} == {"A": 0, "B": 0, "C": 0, "D": 0}
    assert [k for k, _ in sorted(first.items(), key=lambda kv: kv[1]["position"])] == ["A", "B", "C", "D"]
    # El 19-ago solo cuentan los del 12: A 3 (+2), C 1, D 1 (C y D empatan en todo → nombre), B 0.
    second = t[("E0", "2324", "2023-08-19")]
    assert {k: v["position"] for k, v in second.items()} == {"A": 1, "C": 2, "D": 3, "B": 4}
    # El 26: A 4 (+2, 2 GF), B 3 (+1, 3 GF), D 2, C 1.
    third = t[("E0", "2324", "2023-08-26")]
    assert {k: (v["position"], v["points"], v["played"]) for k, v in third.items()} == {
        "A": (1, 4, 2), "B": (2, 3, 2), "D": (3, 2, 2), "C": (4, 1, 2)}


def test_flags_como_save_standings():
    # 4 equipos, 6 jornadas: con 0 jugados nadie tiene nada decidido.
    t = tb._flags([("A", 0, 0), ("B", 0, 0), ("C", 0, 0), ("D", 0, 0)], 4)
    assert not any(v["mathematically_champion"] or v["mathematically_relegated"] for v in t.values())
    # Al final (todo jugado): 1.º campeón si saca puntos al 2.º; el último descendido si está bajo la salvación.
    t = tb._flags([("A", 15, 6), ("B", 10, 6), ("C", 5, 6), ("D", 1, 6)], 4)
    assert t["A"]["mathematically_champion"] and t["D"]["mathematically_relegated"]


def test_motivacion_igual_que_en_el_motor():
    table = tb._flags([(f"T{i}", 40 - i, 10) for i in range(1, 21)], 20)
    assert tb.motivation_adj(table, "T10", "T11") == 1.0
    assert tb.motivation_adj(table, "T19", "T10") == 1.05      # zona de descenso


def test_usa_la_misma_regla_del_motor(monkeypatch):
    calls = []
    real = vbe._table_position_penalty
    monkeypatch.setattr(vbe, "_table_position_penalty", lambda s, r: calls.append((s, r)) or real(s, r))
    fx = {"p": {"home": 0.70, "draw": 0.18, "away": 0.12}, "conf": {"home": 0.90, "away": 0.5},
          "ens": {"home": 0.65, "away": 0.2}, "form": {"home": 60.0, "away": 55.0},
          "streak": {"home": {"type": "win", "count": 1}, "away": {"type": "win", "count": 1}},
          "home_home_split": None, "away_away_split": None, "rest": {"home": 7, "away": 7}}
    table = {"L": {"position": 15}, "V": {"position": 2}}
    a = tb.eval_side(fx, "home", 1.75, 0.08, 1.0, table, "L", "V", with_table=False)
    b = tb.eval_side(fx, "home", 1.75, 0.08, 1.0, table, "L", "V", with_table=True)
    assert calls == [(15, 2), (15, 2)]
    assert a["conf"] == pytest.approx(0.90) and a["tier"] == 3
    assert b["conf"] == pytest.approx(0.72) and b["tier"] == 2          # 🔥 → ✅, mismo EV
    assert a["ev"] == b["ev"] and a["pos_factor"] == b["pos_factor"] == 0.80


def _liga_de_mentira(seasons, n_teams=8, seed=3):
    rng = random.Random(seed)
    teams = [f"Equipo{i}" for i in range(n_teams)]
    fuerza = {t: rng.uniform(0.6, 1.8) for t in teams}
    rows = []
    for k, s in enumerate(seasons):
        d0 = date(2018 + k, 8, 10)
        rnd = 0
        for leg in range(2):
            for i, h in enumerate(teams):
                for a in teams[i + 1:]:
                    hh, aa = (h, a) if leg == 0 else (a, h)
                    lam, mu = 1.3 * fuerza[hh] / fuerza[aa] ** 0.5, 1.0 * fuerza[aa] / fuerza[hh] ** 0.5
                    gh, ga = min(int(rng.expovariate(1 / lam)), 6), min(int(rng.expovariate(1 / mu)), 6)
                    ph = fuerza[hh] / (fuerza[hh] + fuerza[aa]) * 0.8
                    odds = (round(1 / max(ph, 0.1) * 0.95, 2), 3.4, round(1 / max(0.8 - ph, 0.1) * 0.95, 2))
                    day = (d0 + timedelta(days=7 * (rnd // 4))).isoformat()
                    rows.append(_m(day, hh, aa, gh, ga, season=s, odds=odds, close=odds))
                    rnd += 1
    return rows


def test_recorrido_completo_sin_red(capsys):
    rows = _liga_de_mentira(["1819", "1920", "2324"])
    out = tb.run(rows)
    assert out["why"]["evaluados"] > 50
    recs = out["recs"]
    assert all(r["league"] == "PL" for r in recs)
    res = tb.report(recs, "prueba")
    assert res["A"]["n"] >= res["n_quitadas"] >= 0
    # B nunca tiene más confianza que A en el mismo lado, y nunca más señales que A + nuevas.
    for r in recs:
        if r["A"] and r["B"] and r["A"]["side"] == r["B"]["side"]:
            assert r["B"]["conf"] <= r["A"]["conf"] + 1e-9
    assert isinstance(tb.verdict(res), bool)
    txt = capsys.readouterr().out
    assert "Equipo" not in txt                                     # nada de equipos en el log


def test_sin_firestore_en_main(monkeypatch):
    """main() deja get_client roto antes de nada: si algo del motor intentase leer, revienta."""
    import shared.firestore_client as fc
    monkeypatch.setattr(fc, "get_client", fc.get_client)
    monkeypatch.setattr(tb, "download_rows", lambda: (_liga_de_mentira(["1819", "2324"]), 0, 2))
    assert tb.main() == 0
    with pytest.raises(RuntimeError):
        fc.col("standings")
