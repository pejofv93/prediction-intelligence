"""Fichas de baloncesto: historial (eur_games / nba_games / hlb_games) por la copia incremental de
match_preview_docs_cache (17-dic, cuota gratis de Firestore). Sin red ni Firestore: io de mentira."""
from datetime import datetime, timedelta, timezone

from analyzers import basket_preview as bp
from analyzers import basket_preview_live as bl
from analyzers import match_preview_docs_cache as dc
from tests.test_docs_cache import FakeIO

NOW = datetime(2026, 12, 17, 16, 0, tzinfo=timezone.utc)


def _side(pts, extra=True):
    d = {"pts": pts, "reb": 40, "ast": 20, "fg3m": 10, "poss_est": 75.5}
    if extra:
        d.update({"fga": 60, "fta": 20, "oreb": 10, "tov": 12, "raw": {"x": "y" * 40}})
    return d


def _game(i, season="E2026", stamp=None, **kw):
    d = {"season": season, "gamecode": i, "date": f"2026-11-{i % 28 + 1:02d}", "home_code": f"H{i % 9}",
         "away_code": f"A{i % 7}", "ot_periods": i % 2, "phase": "RS", "round": i // 10 + 1,
         "home": _side(80 + i % 9), "away": _side(75 + i % 5), "fetched_at": "2026-11-30T06:30:00+00:00",
         "raw_stats": [{"displayName": "algo", "value": "1"}] * 10}
    if stamp:
        d[dc.STAMP] = stamp
    d.update(kw)
    return d


def _coll(n=40):
    return ({f"E2026_{i}": _game(i) for i in range(n)} | {f"E2025_{i}": _game(i, "E2025") for i in range(n)}
            | {"E2024_1": _game(1, "E2024")})


def test_reducido_da_los_mismos_partidos_al_modelo():
    docs = list(_coll().values())
    red = [bl.project_game(d) for d in docs]
    assert bp.games_from_docs(red, "EUR") == bp.games_from_docs(docs, "EUR")
    assert "raw_stats" not in red[0] and "fga" not in red[0]["home"] and "fetched_at" not in red[0]
    # Sin estadísticas completas sigue fuera, como antes
    falta = _game(3, home={"pts": 80})
    assert bp.games_from_docs([bl.project_game(falta)], "EUR") == bp.games_from_docs([falta], "EUR") == []


def test_calendario_acb_igual_con_la_copia():
    ko = (NOW + timedelta(days=1)).isoformat()
    d = {"match_id": 991, "season": "A2026", "kickoff_utc": ko, "finished": False, "home_code": "RMB",
         "away_code": "FCB", "home_team": "Real Madrid", "away_team": "Barça", "round": 12, "hl_season": 2026,
         "state_raw": "Not started", "league_id": 100351}
    assert bl.fixtures_from_hlb([bl.project_game(d)], NOW) == bl.fixtures_from_hlb([d], NOW)
    assert len(bl.fixtures_from_hlb([d], NOW)) == 1


def test_read_games_completa_y_despues_incremental(monkeypatch):
    io = FakeIO(_coll())
    monkeypatch.setattr(dc, "FirestoreIO", lambda: io)
    first = bl._read_games(["E2025", "E2026"], "eur_games", NOW, save=True)
    assert len(first) == 80 and io.reads["full"] == 80 and io.puts == 1
    assert [d["season"] for d in first[:1]] == ["E2025"]                   # orden por id, como antes
    # Al día siguiente: un partido nuevo de la temporada en curso
    io.reset()
    io.coll["E2026_99"] = _game(99, stamp="2026-12-18T06:31:00Z")
    nxt = bl._read_games(["E2025", "E2026"], "eur_games", NOW + timedelta(hours=16), save=True)
    assert len(nxt) == 81 and io.reads["full"] == 0
    assert io.total() == 1 + 1 + 1 + 1                                     # estado, trozo, nuevo, recuento


def test_dry_run_no_guarda(monkeypatch):
    io = FakeIO(_coll())
    monkeypatch.setattr(dc, "FirestoreIO", lambda: io)
    bl._read_games(["E2025", "E2026"], "eur_games", NOW, save=False)
    assert io.puts == 0


def test_previews_pasan_now_y_guardan_solo_si_escriben(monkeypatch):
    import asyncio
    calls = []
    monkeypatch.setattr(bl, "_read_games", lambda seasons, coll, now=None, save=False:
                        calls.append((tuple(seasons), coll, now, save)) or [])
    bt = {"lines": {"pts": [150.5]}, "labels": {}}
    for dry in (True, False):
        asyncio.run(bl.run_basket_previews(dry_run=dry, now=NOW, league="ACB", backtest=bt))
    assert calls == [(("A2025", "A2026"), "hlb_games", NOW, False), (("A2025", "A2026"), "hlb_games", NOW, True)]


def test_cargadores_marcan_loaded_at(monkeypatch):
    from collectors import euroleague_boxscores as eb
    from collectors import highlightly_basket as hb
    from collectors import highlightly_loader as hl
    from collectors import nba_espn as ne
    import shared.firestore_client as fc

    assert dc.STAMP in hl._stamped(hb.GAMES, {"1": {}})["1"]
    written = {}

    class Ref:
        def __init__(self, coll, doc_id):
            self.key = (coll, doc_id)

        def set(self, doc, merge=False):
            written[self.key] = doc

    class Coll:
        def __init__(self, name):
            self.name = name

        def document(self, doc_id):
            return Ref(self.name, doc_id)

    class Batch:
        def set(self, ref, doc, merge=False):
            written[ref.key] = doc

        def commit(self):
            pass

    class Client:
        def batch(self):
            return Batch()

    monkeypatch.setattr(fc, "col", Coll)
    monkeypatch.setattr(fc, "get_client", lambda: Client())
    eb._write("E2026", {"E2026_1": {"a": 1}}, {})
    ne._write("N2026", {"N2026_1": {"a": 1}}, {})
    for key in (("eur_games", "E2026_1"), ("nba_games", "N2026_1")):
        assert written[key]["a"] == 1 and written[key][dc.STAMP] >= "2026-01-01T00:00:00Z"
    assert dc.STAMP not in written[("eur_games_state", "E2026")]
