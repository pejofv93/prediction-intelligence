"""estrellas-v2 (26-dic): lados ausentes, IC por partido y Platt fuera de muestra, sin Firestore."""
import os
import random
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts", "ops"))
sys.path.insert(0, os.path.join(ROOT, "services", "sports-agent"))

import stars_calibration as sc  # noqa: E402


def _pl(name, mins, **kw):
    base = {"player_id": name, "name": name, "minutes": mins, "shots_total": 0, "shots_on_target": 0,
            "fouls_committed": 0, "fouls_drawn": 0, "saves": 0, "goals": 0, "assists": 0,
            "yellows": 0, "reds": 0}
    base.update(kw)
    return base


def _doc():
    home = {"players": [_pl("a", 90, shots_total=2, shots_on_target=1, fouls_committed=1),
                        _pl("b", 30)], "fields_present": ["shots_total", "shots_on_target", "fouls_committed"]}
    away = {"players": [_pl("c", 90), _pl("d", 10)], "fields_present": ["goals"]}   # sin remates ni faltas
    return {"match_id": "m1", "fields_version": 2, "teams": [home, away]}


def test_absent_diag_cuenta_lados_y_jugadores():
    c = sc.absent_diag({("hl_match_players", "SP1", "2026-12-20"): [_doc()]})
    k = c[("hl_match_players", "con lista (desde 18-dic)", "shots")]
    assert k["lados"] == 2 and k["lados ausentes"] == 1
    assert k["jp en lado ausente"] == 2 and k["  de ellos con minutos"] == 2
    assert k["jp con dato > 0"] == 1 and k["jp con dato = 0"] == 1


def test_match_players_marca_lado_ausente():
    found = sc.match_players([_doc()], {"pp_players": {"home": [{"name": "a"}], "away": [{"name": "c"}]}})
    assert "shots" in found["c"]["_absent"] and "shots" not in found["a"]["_absent"]


def test_boot_y_platt():
    rnd = random.Random(1)
    rows = []
    for m in range(80):
        for _ in range(5):
            rows.append({"mid": m, "date": f"2026-12-{10 + m // 8:02d}", "p": 0.5, "y": int(rnd.random() < 0.35)})
    lo, hi, n = sc.boot_diff(rows)
    assert n == 80 and hi < 0
    a, b = sc.platt_fit(rows)
    assert abs(sc.platt_apply(0.5, a, b) - 0.35) < 0.06
    sc.platt_report(rows, "prueba")          # no rompe
    sc.v2_report([{**r, "kind": "sección jugadores ⭐", "sport": "jugadores fútbol ligas", "market": "shots",
                   "period": "después", "origin": "fija", "p_ref": None, "absent": False} for r in rows], {})
