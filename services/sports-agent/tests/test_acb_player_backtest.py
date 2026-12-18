"""Backtest np-v1 de la ACB (scripts/ops/nba_player_backtest.py, LEAGUE=ACB): 0 peticiones, solo la
caché del cargador, y sin backtest mientras la recarga de las temporadas pasadas no termine."""
import importlib.util
import os
import random
from collections import Counter
from datetime import datetime, timedelta, timezone

from analyzers import nba_player_preview as npp

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
_spec = importlib.util.spec_from_file_location("nba_player_backtest",
                                               os.path.join(_ROOT, "scripts", "ops", "nba_player_backtest.py"))
nb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(nb)

NOW = datetime(2026, 12, 19, 10, tzinfo=timezone.utc)


def _season_games(season: str, start: datetime, n_rounds: int, rng: random.Random) -> dict:
    teams = [str(100 + i) for i in range(6)]
    pos = ("G", "G", "F", "F", "C", "C", "G")
    out = {}
    day = start
    for r in range(n_rounds):
        rot = teams[1:]
        rot = rot[r % 5:] + rot[:r % 5]
        pairs = [(teams[0], rot[0]), (rot[1], rot[4]), (rot[2], rot[3])]
        for h, a in pairs:
            gid = f"{season}{r:02d}{h}{a}"
            rec = {"gid": gid, "season": season, "date": day.strftime("%Y-%m-%d"), "stype": 2}
            for side, t in (("home", h), ("away", a)):
                players = []
                for k in range(7):
                    mins = 30 - 3 * k + rng.randint(-2, 2)
                    players.append({"pid": f"{t}{k}", "name": f"J{t}{k}", "pos": pos[k], "start": k < 5,
                                    "min": mins, "pts": max(0, int(mins * (0.6 - 0.05 * k)) + rng.randint(-4, 4)),
                                    "reb": rng.randint(0, 8), "ast": rng.randint(0, 6), "fg3m": rng.randint(0, 3)})
                rec[side] = {"tid": t, "code": t, "name": f"Equipo {t}", "players": players}
            out[gid] = rec
        day += timedelta(days=7)
    return out


def _cache(tmp_path, complete=("A2024", "A2025")):
    rng = random.Random(7)
    for s, y in (("A2024", 2024), ("A2025", 2025), ("A2026", 2026)):
        games = _season_games(s, datetime(y, 9, 25), 30 if s != "A2026" else 12, rng)
        nb.save_season(str(tmp_path), s, games, {"skipped": [], "complete": s in complete})
    return str(tmp_path)


def test_fill_acb_no_pide_nada_y_lee_la_cache(tmp_path, monkeypatch):
    cache = _cache(tmp_path)
    monkeypatch.setattr(nb, "fill_season", lambda *a, **k: (_ for _ in ()).throw(AssertionError("red")))
    monkeypatch.setattr(nb, "fill_season_eur", lambda *a, **k: (_ for _ in ()).throw(AssertionError("red")))
    c = Counter()
    assert len(nb.fill("ACB", cache, "A2025", 0.0, c)) == 90 and not c


def test_sin_backtest_hasta_que_termine_la_recarga(tmp_path, monkeypatch, capsys):
    cache = _cache(tmp_path, complete=("A2024",))
    assert nb.acb_pending(cache, NOW) == ["A2025"]
    assert nb.acb_pending(_cache(tmp_path), NOW) == []          # la actual (A2026) no cuenta
    _cache(tmp_path, complete=("A2024",))
    monkeypatch.setenv("LEAGUE", "ACB")
    monkeypatch.setenv("CACHE_DIR", cache)
    monkeypatch.setattr(nb, "compute", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no")))
    monkeypatch.setattr(nb, "acb_pending", lambda c, now=None: ["A2025"])
    assert nb.main() == 0
    assert "sin backtest" in capsys.readouterr().out


def test_backtest_acb_con_la_cache(tmp_path):
    cache = _cache(tmp_path)
    recs = []
    for s in npp.seasons_of("ACB")["all"]:
        recs += list(nb.load_season(cache, s)[0].values())
    out = nb.compute(npp.games_rs(recs), "ACB")
    assert out["league"] == "ACB" and out["n_rows"] > 0
    assert set(out["labels"]) <= set(npp.MARKETS)
    doc = nb.backtest_doc(out, NOW.isoformat())
    assert doc["league"] == "ACB" and doc["eval_seasons"] == ["A2025", "A2026"]
    assert doc["recent_seasons"] == ["A2025", "A2026"]
