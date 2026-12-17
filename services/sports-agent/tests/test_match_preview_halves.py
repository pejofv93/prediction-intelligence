"""Mitades en las fichas de liga (17-dic): goles de la 1ª parte (CSV) y de la 2ª (finales − descanso)."""
import asyncio

import analyzers.match_preview as mp
import analyzers.match_preview_store as st


def _row(team, opp, side, date, gf, ga, htf, hta, season="2526", div="SP1"):
    base = {"div": div, "season": season, "match_date": date, "team": team, "opponent": opp, "side": side,
            "goals_for": gf, "goals_against": ga, "ht_goals_for": htf, "ht_goals_against": hta}
    for s in ("corners", "cards", "shots", "sot", "fouls"):
        base[f"{s}_for"], base[f"{s}_against"] = 5, 5
    return base


def test_mitades_desde_filas():
    m = mp.matches_from_team_rows([_row("A", "B", "home", "2025-09-01", 3, 1, 1, 1)])[0]
    assert m["h"]["ht_goals"] == 1 and m["a"]["ht_goals"] == 1
    assert m["h"]["h2_goals"] == 2 and m["a"]["h2_goals"] == 0
    # sin descanso o descanso imposible → sin 2ª parte
    m = mp.matches_from_team_rows([_row("A", "B", "home", "2025-09-01", 1, 0, None, 0)])[0]
    assert m["h"]["h2_goals"] is None and m["a"]["h2_goals"] == 0
    m = mp.matches_from_team_rows([_row("A", "B", "home", "2025-09-01", 1, 0, 2, 0)])[0]
    assert m["h"]["h2_goals"] is None


def _liga(n=12):
    teams = [f"T{i}" for i in range(6)]
    rows, d = [], 1
    for r in range(n):
        for i in range(0, 6, 2):
            h, a = teams[(i + r) % 6], teams[(i + 1 + r) % 6]
            rows.append(_row(h, a, "home", f"2025-{9 + d // 28:02d}-{1 + d % 28:02d}", (r + i) % 4, r % 2, (r + i) % 2, r % 2))
            d += 1
    return mp.matches_from_team_rows(rows)


def test_ficha_con_mitades_solo_si_se_piden():
    hist = mp.History(_liga())
    con = mp.predict_match(hist, "SP1", "2526", "2026-01-15", "T0", "T1", stats_keys=mp.LEAGUE_STATS)
    sin = mp.predict_match(hist, "SP1", "2526", "2026-01-15", "T0", "T1")
    assert set(con["stats"]) == set(mp.LEAGUE_STATS) and set(sin["stats"]) == set(mp.STATS)
    ht = con["stats"]["ht_goals"]
    assert ht["available"] and ht["lines"]["home"]["market"] == "ht_goals_team"
    assert "over_0_5" in ht["lines"]["total"]["lines"]
    # web: solo exporta las mitades si la ficha las trae
    base = {"match_id": "x", "div": "SP1", "kickoff_utc": "2026-01-15T20:00:00+00:00",
            "home_team": "T0", "away_team": "T1"}
    assert "ht_goals" in st.web_match({**base, **con})["stats"]
    assert "ht_goals" not in st.web_match({**base, **sin})["stats"]


def test_partidos_sin_mitades_no_rompen():
    """Femenino, copas y Europa montan partidos sin ht_goals: la media de liga lo ignora."""
    ms = _liga()
    for m in ms:
        m["h"].pop("ht_goals"); m["a"].pop("ht_goals"); m["h"].pop("h2_goals"); m["a"].pop("h2_goals")
    hist = mp.History(ms)
    p = mp.predict_match(hist, "SP1", "2526", "2026-01-15", "T0", "T1")
    assert p["stats"]["goals"]["available"]
    assert hist.league_means("SP1", "2526", "2026-01-15")["ht_goals"] == (None, None)
    rows = mp.backtest_rows(hist, ("2526",), divs=("SP1",), stats_keys=mp.LEAGUE_STATS)
    assert rows and not any(r[2].startswith(("ht_", "h2_")) for r in rows)


def test_backtest_mitades_no_toca_otras_etiquetas():
    old = {"model_version": "mp-v1", "metrics": {
        "goals_team|SP1": {"market": "goals_team", "div": "SP1", "label": "ventaja medida"},
        "ht_goals_team|SP1": {"market": "ht_goals_team", "div": "SP1", "label": "viejo"}}}
    half = {"ht_goals_team|SP1": {"market": "ht_goals_team", "div": "SP1", "label": "solo referencia"},
            "h2_goals_total|ALL": {"market": "h2_goals_total", "div": "ALL", "label": "ventaja medida"}}
    out = st.merge_half_metrics(old, half)
    assert out["goals_team|SP1"]["label"] == "ventaja medida"
    assert out["ht_goals_team|SP1"]["label"] == "solo referencia"
    assert "h2_goals_total|ALL" in out


def test_backtest_only_half_escribe_doc_mezclado(monkeypatch):
    written = {}
    monkeypatch.setattr(st, "_set_docs", lambda coll, docs: written.setdefault(coll, {}).update(docs))
    ms = _liga(20)
    for m in ms:
        m["season"] = "2526"
    old = {"model_version": "mp-v1", "kind": "backtest",
           "metrics": {"goals_team|SP1": {"market": "goals_team", "div": "SP1", "label": "ventaja medida"}}}
    out = asyncio.run(st.run_match_preview_backtest(dry_run=False, matches=ms, only="half", old_doc=old))
    assert out["ok"] and out["only"] == "half"
    doc = written[st.METRICS][st.backtest_doc_id()]
    assert doc["metrics"]["goals_team|SP1"]["label"] == "ventaja medida"
    assert all(v["market"].startswith(("ht_goals", "h2_goals")) for k, v in doc["metrics"].items() if k != "goals_team|SP1")
    bad = asyncio.run(st.run_match_preview_backtest(dry_run=True, matches=ms, only="x"))
    assert not bad["ok"]
