"""nba_player_backtest: descarga a caché sin red (fetch inventado) e informe de solo agregados."""
import sys
from collections import Counter
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ops"))
sys.path.insert(0, str(ROOT / "services" / "sports-agent"))
sys.path.insert(0, str(ROOT / "services" / "sports-agent" / "tests"))
sys.path.insert(0, str(ROOT))
import nba_player_backtest as nb  # noqa: E402
from test_nba_player_preview import _season, _summary  # noqa: E402


def _fake_fetch(calls):
    def fetch(url):
        calls.append(url)
        if "scoreboard" in url:
            day = url.rsplit("=", 1)[1]
            if day == "20241001":
                return {"events": [{"id": "401", "status": {"type": {"completed": True, "name": "STATUS_FINAL"}},
                                    "season": {"type": 2}, "name": "NYK at BOS"}]}, 200, 0.0
            return {"events": []}, 200, 0.0
        return _summary(), 200, 0.0
    return fetch


def test_fill_season_caches_and_does_not_repeat(tmp_path):
    calls, counters = [], Counter()
    today = date(2024, 10, 4)
    games = nb.fill_season(str(tmp_path), "N2024", 1e18, counters, fetch=_fake_fetch(calls), today=today,
                           sleep=lambda s: None)
    assert list(games) == ["401"] and counters["summary"] == 1 and counters["scoreboard"] == 3
    calls2, c2 = [], Counter()
    again = nb.fill_season(str(tmp_path), "N2024", 1e18, c2, fetch=_fake_fetch(calls2), today=today,
                           sleep=lambda s: None)
    assert list(again) == ["401"] and calls2 == []           # días hechos: ni una petición más


def test_informe_y_documento_solo_agregados():
    games = (_season(season="N2023", rounds=10, start=date(2023, 10, 24))
             + _season(seed=2, season="N2024", rounds=10, start=date(2024, 10, 22))
             + _season(seed=3, season="N2025", rounds=10, start=date(2025, 10, 21))
             + _season(seed=4, season="N2026", rounds=10, start=date(2026, 10, 20)))
    out = nb.compute(nb.npp.games_rs(games))
    text = "\n".join(out["report"])
    assert "Etiquetas" in text and "temporadas recientes juntas" in text and "φ final" in text
    doc = nb.backtest_doc(out, "2026-12-10T00:00:00+00:00")
    assert set(doc["labels"]) == set(nb.npp.MARKETS) and doc["recent_seasons"] == ["N2025", "N2026"]
    for v in ("00", "10", "T0"):                                # nada de jugadores ni equipos
        assert f"'{v}'" not in repr(doc)


def test_fill_season_eur_con_429_y_temporada_completa(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test")          # shared.config lo exige al importar
    from test_nba_player_preview import _eur_box, _eur_game
    feed = [_eur_game(code=1), _eur_game(code=2)]
    calls, waits = [], []
    first_429 = {"done": False}

    def fetch(url):
        calls.append(url)
        if "people" in url:
            return {"data": [{"person": {"code": "101"}, "positionName": "Guard"}]}, None
        if "gamecode=2" in url and not first_429["done"]:
            first_429["done"] = True
            return None, 5
        return _eur_box(), None

    c = Counter()
    games = nb.fill_season_eur(str(tmp_path), "E2025", 1e18, c, fetch_feed=lambda s: feed, fetch=fetch,
                               sleep=waits.append)
    assert sorted(games) == ["1", "2"] and c["429"] == 1 and 5 in waits and c["boxscore"] == 3
    _, state = nb.load_season(str(tmp_path), "E2025")
    assert state["complete"] is True
    calls.clear()
    nb.fill_season_eur(str(tmp_path), "E2025", 1e18, Counter(), fetch_feed=lambda s: 1 / 0, fetch=fetch)
    assert calls == []                                          # completa: ni feed ni boxscores
