"""Jugadores de la ACB por allsportsapi2: conversor (analyzers/nba_player_preview) y cargador
(scripts/ops/acb_players_load.py): ventana, margen de 10, tope por pasada, reanudación y 0 Firestore."""
import ast
import importlib.util
import os
import sys
from collections import Counter
from datetime import datetime, timezone

import pytest

from analyzers import nba_player_preview as npp

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
_spec = importlib.util.spec_from_file_location("acb_players_load",
                                               os.path.join(_ROOT, "scripts", "ops", "acb_players_load.py"))
ld = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ld)



@pytest.fixture(autouse=True)
def _sys_path_intacto(monkeypatch):
    """nba_player_backtest (que el cargador importa al vuelo) mete la raíz del repo al principio de
    sys.path, y su main.py taparía el de sports-agent en los tests siguientes: se restaura tras cada test."""
    monkeypatch.setattr(sys, "path", list(sys.path))


NOW = datetime(2026, 12, 19, 6, 52, tzinfo=timezone.utc)
TS = 1765000000          # 2025-12-06 UTC


def _pl(pid, pos, secs, pts, sub=False, reb=4, ast_=2, tpm=1):
    return {"player": {"id": pid, "name": f"J{pid}", "position": pos}, "substitute": sub,
            "statistics": {"secondsPlayed": secs, "points": pts, "rebounds": reb, "assists": ast_,
                           "threePointsMade": tpm}}


def _event(eid, hs=80, as_=75, status="finished", ri=None, ts=TS):
    return {"id": eid, "status": {"type": status}, "homeTeam": {"id": 2817, "name": "Real Madrid"},
            "awayTeam": {"id": 2818, "name": "Barça"}, "homeScore": {"current": hs},
            "awayScore": {"current": as_}, "startTimestamp": ts, "roundInfo": ri or {"round": 10},
            "tournament": {"name": "Liga ACB"}}


def _lineups(hs=80, as_=75):
    return {"home": {"players": [_pl(1, "G", 1800, hs - 10), _pl(2, "C", 1200, 10, sub=True),
                                 {"player": {"id": 3, "position": "F"}, "substitute": True,
                                  "statistics": {"secondsPlayed": 0, "points": 0}}]},
            "away": {"players": [_pl(4, "F", 2000, as_)]}}


# ── conversor ──────────────────────────────────────────────────────────────────

def test_game_from_allsports():
    rec, why = npp.game_from_allsports(_event(9), _lineups(), "A2025")
    assert why is None and rec["gid"] == "9" and rec["season"] == "A2025" and rec["stype"] == 2
    assert rec["date"] == "2025-12-06"
    h = rec["home"]
    assert h["tid"] == "2817" and h["code"] == "2817" and h["name"] == "Real Madrid"
    assert h["players"][0] == {"pid": "1", "name": "J1", "pos": "G", "start": True, "min": 30, "pts": 70,
                               "reb": 4, "ast": 2, "fg3m": 1}
    assert [p["pid"] for p in h["players"]] == ["1", "2"]          # sin el que no jugó
    assert h["players"][1]["start"] is False
    assert npp.game_from_allsports(_event(9, ri={"round": 1, "name": "Quarterfinals"}), _lineups(),
                                   "A2025")[0]["stype"] == 3
    assert npp.game_from_allsports(_event(9, status="notstarted"), _lineups(), "A2025") == (None, "no_terminado")
    assert npp.game_from_allsports(_event(9, hs=81), _lineups(), "A2025") == (None, "puntos_no_cuadran")
    assert npp.game_from_allsports(_event(9), {"home": {"players": []}, "away": {}}, "A2025") == (None, "box_score_vacio")


def test_posiciones_y_temporadas_acb():
    assert [npp._acb_position(x) for x in ("G", "F", "C", "PG", "SF", "G-F", "FC", "", None, "X")] == \
        ["G", "F", "C", "G", "F", "G", "F", None, None, None]
    assert npp.acb_season_code("26/27") == "A2026" and npp.acb_season_code("x") is None
    assert npp.seasons_of("ACB")["all"] == ("A2024", "A2025", "A2026")
    assert npp.metrics_doc("ACB") == "np-v1-ACB_backtest"
    assert npp.acb_is_playoff({"tournament": {"name": "Liga ACB, Playoffs"}})


# ── cargador ───────────────────────────────────────────────────────────────────

class _R:
    def __init__(self, status, body, remaining, reset="4000"):
        self.status_code, self._b = status, body
        self.headers = {"X-RateLimit-Requests-Remaining": str(remaining), "X-RateLimit-Requests-Reset": reset}

    def json(self):
        return self._b


class _FakeApi:
    """allsportsapi2 simulado: temporadas, listados por página y lineups."""

    def __init__(self, remaining=60, pages=None, reset="4000"):
        self.remaining, self.paths, self.reset = remaining, [], reset
        self.pages = pages or {}        # (sid, página) → [eventos]

    def get(self, url, headers=None):
        assert url.startswith(ld.BASE) and headers["x-rapidapi-host"] == ld.HOST
        path = url[len(ld.BASE):]
        self.paths.append(path)
        self.remaining -= 1
        if path.endswith("/seasons"):
            body = {"seasons": [{"year": "26/27", "id": 90001}, {"year": "25/26", "id": 80922},
                                {"year": "24/25", "id": 70001}]}
        elif "/matches/last/" in path:
            sid, page = int(path.split("/season/")[1].split("/")[0]), int(path.rsplit("/", 1)[1])
            evs = self.pages.get((sid, page), [])
            body = {"events": evs, "hasNextPage": (sid, page + 1) in self.pages}
        else:
            eid = int(path.split("/match/")[1].split("/")[0])
            body = _lineups()
            if eid % 7 == 0:
                return _R(404, None, self.remaining, self.reset)
        return _R(200, body, self.remaining, self.reset)


def _pages(sid, n_events, start=1000):
    out, evs = {}, [_event(start + i, ts=TS + i * 3600) for i in range(n_events)]
    for p in range(0, max(1, (n_events + 29) // 30)):
        out[(sid, p)] = evs[p * 30:(p + 1) * 30]
    return out


def _run(tmp_path, client, max_req=90, seasons=("A2024", "A2025", "A2026")):
    c = Counter()
    api = ld.Api(client, "k", max_req, c, sleep=lambda s: None)
    out = ld.run(api, str(tmp_path), list(seasons), NOW, c)
    return api, out, c


def test_temporada_actual_como_las_fichas():
    from collectors import highlightly_basket as hb
    for d in (datetime(2026, 12, 19, tzinfo=timezone.utc), datetime(2027, 3, 1, tzinfo=timezone.utc),
              datetime(2026, 8, 1, tzinfo=timezone.utc)):
        assert ld.current_code(d) == hb.season_code(hb.current_season(d.date()))


def test_ventana_tras_las_recogidas_y_antes_del_reinicio():
    at = lambda h, m: datetime(2026, 12, 19, h, m, tzinfo=timezone.utc)  # noqa: E731
    assert ld.in_window(at(6, 40)) and ld.in_window(at(7, 50)) and ld.in_window(NOW)
    assert not ld.in_window(at(6, 39)) and not ld.in_window(at(7, 51)) and not ld.in_window(at(17, 0))


def test_fuera_de_ventana_no_pide_nada(monkeypatch, capsys):
    monkeypatch.setenv("FOOTBALL_RAPID_API_KEY", "k")
    monkeypatch.delenv("IGNORE_WINDOW", raising=False)

    class _DT(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(ld, "datetime", _DT)
    import httpx
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: pytest.fail("no debe abrir conexión"))
    assert ld.main() == 0
    assert "no se pide nada" in capsys.readouterr().out


def test_para_con_margen_de_diez(tmp_path):
    pages = {**_pages(90001, 60, 1000), **_pages(80922, 330, 5000), **_pages(70001, 330, 9000)}
    client = _FakeApi(remaining=40, pages=pages)
    api, out, c = _run(tmp_path, client)
    assert api.remaining == ld.MARGIN and client.remaining == ld.MARGIN
    assert out["_stop"].startswith("cuota restante 10")
    assert api.done == 30                    # 40 − 10


def test_tope_por_pasada_y_nunca_mas_de_90(tmp_path):
    pages = {**_pages(90001, 60, 1000), **_pages(80922, 330, 5000), **_pages(70001, 330, 9000)}
    client = _FakeApi(remaining=1000, pages=pages)
    api, out, _ = _run(tmp_path, client, max_req=500)
    assert api.max == 90 and api.done == 90 and len(client.paths) == 90
    assert out["_stop"].startswith("tope de la pasada")
    api, _, _ = _run(tmp_path, _FakeApi(remaining=1000, pages=pages), max_req=5)
    assert api.done == 5


def test_429_y_reinicio_lejano_paran(tmp_path):
    class _429(_FakeApi):
        def get(self, url, headers=None):
            self.paths.append(url)
            return _R(429, None, 0)
    api, out, _ = _run(tmp_path, _429())
    assert api.done == 1 and out["_stop"].startswith("429")
    client = _FakeApi(remaining=80, reset=str(10 * 3600))
    api, out, _ = _run(tmp_path, client)
    assert api.done == 1 and "aún quedan recogidas" in out["_stop"]


def test_recarga_completa_en_varias_pasadas_y_despues_mantenimiento(tmp_path):
    pages = {**_pages(90001, 40, 1000), **_pages(80922, 70, 5000), **_pages(70001, 50, 9000)}
    total = 0
    for day in range(10):
        client = _FakeApi(remaining=45, pages=pages)
        api, out, c = _run(tmp_path, client)
        total += api.done
        if out["A2024"]["completa"] and out["A2025"]["completa"] and not out["_stop"]:
            break
    else:
        pytest.fail("la recarga no termina")
    # 1 temporadas + listados (2 + 3 + 2) + lineups (40 + 70 + 50), con reintento de los 404
    # (id múltiplo de 7: 2 intentos y fuera) y alguna página 0 repetida de la actual
    for s, n in (("A2024", 50), ("A2025", 70)):
        o = out[s]
        assert o["terminados listados"] == n and o["partidos"] + o["descartados"] == n and o["listado completo"]
    assert out["A2026"]["partidos"] + out["A2026"]["descartados"] == 40
    lineups_404 = sum(1 for k in list(range(1000, 1040)) + list(range(5000, 5070)) + list(range(9000, 9050))
                      if k % 7 == 0)
    assert total <= 1 + 7 + 160 + lineups_404 + 2 * day + 2
    # Mantenimiento: pasadas completas no piden nada; la actual, la página 0 y los nuevos
    pages[(90001, 0)] = [_event(2010 + i, ts=TS + 10 ** 6 + i) for i in range(3)] + pages[(90001, 0)][:27]
    client = _FakeApi(remaining=45, pages=pages)
    api, out, _ = _run(tmp_path, client)
    assert client.paths[0] == "/api/basketball/tournament/264/season/90001/matches/last/0"
    assert api.done == 1 + 3 and out["A2026"]["partidos"] + out["A2026"]["descartados"] == 43
    assert not any("/season/80922/" in p or "/season/70001/" in p for p in client.paths)


def test_actual_reanuda_por_pagina_si_la_pasada_se_corta(tmp_path):
    pages = _pages(90001, 90, 1000)                   # 3 páginas
    api, out, _ = _run(tmp_path, _FakeApi(remaining=13, pages=pages), seasons=("A2026",))
    assert api.done == 3 and not out["A2026"]["listado completo"]     # temporadas + 2 páginas
    client = _FakeApi(remaining=200, pages=pages)
    api, out, _ = _run(tmp_path, client, seasons=("A2026",))
    assert client.paths[0].endswith("/matches/last/2")                # sigue en la página 2
    assert out["A2026"]["listado completo"] and out["A2026"]["terminados listados"] == 90


def test_sin_firestore_ni_shared():
    tree = ast.parse(open(_spec.origin, encoding="utf-8").read())
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            mods.add((node.module or "").split(".")[0])
    assert not mods & {"shared", "google", "firebase_admin"}
