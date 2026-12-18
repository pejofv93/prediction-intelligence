"""Jugadores de fútbol en las fichas de liga (17-dic): la ⭐ es solo una marca (sin puertas de ⭐ en
_pp_load ni en _pp_pill), mercados nuevos con los porteros (paradas) y regla de las líneas 0,5.
Datos INVENTADOS. Sin red ni Firestore."""
from datetime import date, datetime, timezone

import pytest

from analyzers import match_preview_store as st
from analyzers import player_preview as pp
from analyzers.match_preview import LABEL_EDGE, LABEL_LOW_SAMPLE, LABEL_REF
from tests.test_player_preview_new_markets import _docs

FX = {"div": "SP1", "home_team": "A", "away_team": "B"}
HL_OF = {("SP1", "A"): 1, ("SP1", "B"): 2}

@pytest.fixture(autouse=True)
def _mercados_de_siempre(monkeypatch):
    """Estos tests se escribieron con los mercados de siempre (NEW_MARKETS_LIVE apagado); desde el 18-dic
    está encendido. Los que prueban los nuevos los encienden con su fixture o pasan ALL_* explícitamente."""
    monkeypatch.setattr(pp, "MARKETS", pp.BASE_MARKETS)
    monkeypatch.setattr(pp, "STATS", pp.BASE_STATS)



@pytest.fixture
def live(monkeypatch):
    """Mercados nuevos encendidos (como con NEW_MARKETS_LIVE=True)."""
    monkeypatch.setattr(pp, "MARKETS", pp.ALL_MARKETS)
    monkeypatch.setattr(pp, "STATS", pp.ALL_STATS)


def _hist():
    h, names = pp.History(), {}
    for g in pp.games_from_docs(_docs("2526", date(2025, 8, 15), seed=1) + _docs("2627", date(2026, 8, 15), seed=2)):
        h.update(g)
        for side in ("home", "away"):
            for p in g[side]["players"]:
                names[p["pid"]] = p["name"]
    return h, names


def _labels(default=LABEL_REF, **over):
    return {mk: over.get(mk, default) for mk in pp.ALL_MARKETS}


def test_pildora_sin_ninguna_estrella_sale_igual_sin_marca():
    h, names = _hist()
    pill = st._pp_pill(h, names, HL_OF, _labels(), FX, "2627")
    assert pill is not None and pill["edge"] is False and "edge_best" not in pill
    assert 0.60 <= pill["p"] <= 0.90


class _StubHist:
    """Un delantero por equipo con λ fijas: remates 3,2 y fuera 2,6 (dan píldora); sin porteros."""
    def candidates(self, tid):
        return [tid * 100 + 1]

    def gk_candidates(self, tid):
        return []

    def predict(self, div, season, side, tid, opp_id, pid):
        return {"low_sample": False, "last_date": "2026-12-10",
                "stats": {"shots": {"lam": 3.2}, "off": {"lam": 2.6}}}


def test_pildora_con_estrella_y_edge_best():
    h, names = _StubHist(), {101: "Ana", 201: "Bea"}
    todas = st._pp_pill(h, names, HL_OF, _labels(LABEL_EDGE), FX, "2627")
    assert todas["edge"] is True and "edge_best" not in todas
    assert (todas["stat"], todas["line"]) == ("off", 1.5)              # 73 % > remates +2,5 (62 %)
    # la mejor (fuera) sin ⭐ y remates con ⭐ → la de remates va en edge_best
    pill = st._pp_pill(h, names, HL_OF, _labels(shots_player=LABEL_EDGE), FX, "2627")
    assert pill["stat"] == "off" and pill["edge"] is False
    assert pill["edge_best"]["stat"] == "shots" and pill["edge_best"]["line"] == 2.5
    assert pill["edge_best"]["edge"] is True
    assert pill["edge_best"]["p"] <= pill["p"]


def test_mercado_con_muestra_insuficiente_no_da_pildora():
    h, names = _hist()
    pill = st._pp_pill(h, names, HL_OF, _labels(LABEL_LOW_SAMPLE), FX, "2627")
    assert pill is None


def test_mercados_nuevos_lineas_05_y_porteros(live):
    h, names = _hist()
    assert h.gk_candidates(1) == [100]
    labels = _labels(**{mk: LABEL_EDGE for mk in ("ga_player", "fouls_c_player", "fouls_d_player", "saves_player")})
    seen = set()
    for only in pp.ALL_MARKETS:
        lab = {mk: (labels[mk] if mk == only else LABEL_LOW_SAMPLE) for mk in pp.ALL_MARKETS}
        pill = st._pp_pill(h, names, HL_OF, lab, FX, "2627")
        if pill:
            seen.add(pill["stat"])
            assert pill["line"] != 0.5 or pill["stat"] in ("goals", "ga", "cards")   # 0,5: marca, marca o asiste, tarjeta
            assert pill["edge"] is (lab[only] == LABEL_EDGE)
    assert "saves" in seen                                              # el portero da píldora de paradas


def test_tabla_web_con_portero_detras(live):
    h, names = _hist()
    data = st._pp_players_data(h, names, HL_OF, _labels(saves_player=LABEL_EDGE), FX, "2627")
    for side in ("home", "away"):
        gk = data[side][-1]
        assert set(gk["stats"]) == {"saves_player"} and gk["stats"]["saves_player"]["edge"] is True
        assert all("saves_player" not in p["stats"] for p in data[side][:-1])
        assert {"ga_player", "cards_player", "fouls_c_player", "fouls_d_player"} <= set(data[side][0]["stats"])


def test_apagado_sin_porteros_ni_mercados_nuevos():
    h, names = _hist()
    data = st._pp_players_data(h, names, HL_OF, _labels(), FX, "2627")
    for side in ("home", "away"):
        assert all(set(p["stats"]) <= set(pp.BASE_MARKETS) for p in data[side])
        assert all("Jugador 100" != p["name"] and "Jugador 200" != p["name"] for p in data[side])


def test_pp_load_sin_estrellas_ya_no_devuelve_none(monkeypatch):
    from analyzers import match_preview_players_ref as pr
    docs = _docs("2627", date(2026, 8, 15), seed=2)
    for d in docs:
        for t in d["teams"]:
            t["team"] = "A" if t["team_id"] == 1 else "B" if t["team_id"] == 2 else f"T{t['team_id']}"
    monkeypatch.setattr(st, "_get_doc", lambda coll, doc_id: {"labels": _labels()})
    monkeypatch.setattr(pr, "cached_box_docs", lambda src, now, save=False: docs)
    monkeypatch.setattr(pr, "players_source", lambda: None)
    fx = [{"div": "SP1", "home_team": "A", "away_team": "B"}]
    hist, names, hl_of, labels = st._pp_load(fx, datetime(2026, 12, 17, tzinfo=timezone.utc))
    assert hist is not None and labels == _labels() and hl_of == {("SP1", "A"): 1, ("SP1", "B"): 2}
    # sin backtest, como antes: nada
    monkeypatch.setattr(st, "_get_doc", lambda coll, doc_id: None)
    assert st._pp_load(fx, datetime(2026, 12, 17, tzinfo=timezone.utc)) == (None, None, None, None)


@pytest.mark.parametrize("encendido", [False, True])
def test_pp_load_partido_a_partido_igual_que_todo_junto(monkeypatch, encendido):
    """La carga partido a partido (memoria) da el mismo historial que games_from_docs de la lista entera,
    aunque la copia venga desordenada y con partidos de hoy o futuros."""
    import random
    from analyzers import match_preview_players_ref as pr
    if encendido:
        monkeypatch.setattr(pp, "MARKETS", pp.ALL_MARKETS)
        monkeypatch.setattr(pp, "STATS", pp.ALL_STATS)
    docs = _docs("2526", date(2025, 8, 15), seed=1) + _docs("2627", date(2026, 8, 15), rounds=20, seed=2)
    for d in docs:
        for t in d["teams"]:
            t["team"] = {1: "A", 2: "B"}.get(t["team_id"], f"T{t['team_id']}")
    random.Random(3).shuffle(docs)
    now = datetime(2026, 12, 17, tzinfo=timezone.utc)
    monkeypatch.setattr(st, "_get_doc", lambda coll, doc_id: {"labels": _labels(LABEL_EDGE)})
    monkeypatch.setattr(pr, "cached_box_docs", lambda src, now, save=False: docs)
    monkeypatch.setattr(pr, "players_source", lambda: None)
    fx = [{"div": "SP1", "home_team": "A", "away_team": "B"}]
    hist, names, hl_of, labels = st._pp_load(fx, now)

    old, old_names = pp.History(), {}
    games = pp.games_from_docs(docs)
    for g in games:
        if g["date"] < "2026-12-17":
            old.update(g)
            old_names.update({p["pid"]: p["name"] for s in ("home", "away") for p in g[s]["players"]})
    assert names == old_names and hl_of == st._pp_team_to_hl(games, fx)
    assert st._pp_players_data(hist, names, hl_of, labels, FX, "2627") == \
        st._pp_players_data(old, old_names, hl_of, labels, FX, "2627")
    assert st._pp_pill(hist, names, hl_of, labels, FX, "2627") == st._pp_pill(old, old_names, hl_of, labels, FX, "2627")
    for tid in (1, 2, 3, 4):
        for pid in hist.candidates(tid) + hist.gk_candidates(tid):
            assert hist.predict("SP1", "2627", "home", tid, 5 - tid, pid) == \
                old.predict("SP1", "2627", "home", tid, 5 - tid, pid)


def test_interruptor_encendido():
    assert pp.NEW_MARKETS_LIVE is True


def test_linea_05_abierta_a_marca_o_asiste_y_tarjeta():
    # 18-dic (usuario): «marca o asiste» y «tarjeta» salen en píldora con su línea 0,5, como «marca».
    assert set(st._PP_PILL_ZERO_HALF_OK) == {"goals", "ga", "cards"}
