"""Ligas extra de la Conference: cargador ESPN (DK1/NO1, scripts/ops/extra_leagues_espn_load.py) y
cargador allsportsapi2 (RO1, RS1, CZ1, AL1, BG1 y SW1, scripts/ops/extra_leagues_allsports_load.py).
Respuestas de ejemplo (0 peticiones reales) y un collectors.extra_league_csv falso en sys.modules."""
import ast
import gzip
import importlib.util
import json
import os
import sys
import types
from collections import Counter
from datetime import date, datetime, timedelta, timezone

import pytest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))


def _load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, "scripts", "ops", f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, spec.origin


es, _ES_PATH = _load("extra_leagues_espn_load")
xa, _XA_PATH = _load("extra_leagues_allsports_load")


@pytest.fixture(autouse=True)
def _sys_path_intacto(monkeypatch):
    """Los cargadores tocan sys.path al importarse: se restaura tras cada test (ver test_acb_players_load)."""
    monkeypatch.setattr(sys, "path", list(sys.path))


@pytest.fixture
def store(monkeypatch):
    """collectors.extra_league_csv falso (el de verdad lo escribe otro encargo)."""
    m = types.ModuleType("collectors.extra_league_csv")
    m.EXTRA_DIVS = {"DK1": "DEN", "NO1": "NOR", "RO1": "ROU", "RS1": "SRB", "CZ1": "CZE", "AL1": "ALB",
                    "BG1": "BUL", "SW1": "SUI"}
    m.calls = []

    def save_rows(div, season, rows, source, dry_run=False):
        assert div in m.EXTRA_DIVS
        m.calls.append((div, season, len(rows), source, dry_run))
        return not dry_run
    m.save_rows = save_rows
    m.load_rows = lambda div, season: None
    monkeypatch.setitem(sys.modules, "collectors.extra_league_csv", m)
    return m


class _R:
    def __init__(self, status, body=None, headers=None):
        self.status_code, self._b, self.headers = status, body, headers or {}

    def json(self):
        if self._b is None:
            raise ValueError("vacío")
        return self._b


# ══ ESPN ═══════════════════════════════════════════════════════════════════════

_ESPN_STATS = {"foulsCommitted": 17, "yellowCards": 1, "redCards": 0, "offsides": 0, "wonCorners": 6,
               "saves": 5, "totalShots": 23, "shotsOnTarget": 6}


def _summary(iso="2026-12-07T18:00Z", completed=True, ls=((2, 0), (0, 0)), stats=None, score=(2, 0)):
    """Forma real de summary?event= (den.1 y nor.1, comprobada el 18-dic)."""
    st = dict(_ESPN_STATS) if stats is None else stats
    away = {k: max(0, v - 1) for k, v in st.items()}
    return {
        "header": {"competitions": [{"date": iso, "status": {"type": {
            "name": "STATUS_FULL_TIME" if completed else "STATUS_SCHEDULED", "completed": completed}},
            "competitors": [
                {"homeAway": "home", "score": str(score[0]), "team": {"id": "3153", "displayName": "Viborg FF"},
                 **({"linescores": [{"displayValue": str(ls[0][0])}, {"displayValue": str(ls[0][1])}]} if ls else {})},
                {"homeAway": "away", "score": str(score[1]), "team": {"id": "8118", "displayName": "Sønderjyske"},
                 **({"linescores": [{"displayValue": str(ls[1][0])}, {"displayValue": str(ls[1][1])}]} if ls else {})},
            ]}]},
        "boxscore": {"teams": [
            {"homeAway": "home", "team": {"id": "3153"},
             "statistics": [{"name": k, "displayValue": str(v)} for k, v in st.items()]},
            {"homeAway": "away", "team": {"id": "8118"},
             "statistics": [{"name": k, "displayValue": str(v)} for k, v in away.items()]}]},
    }


def test_espn_summary_a_fila():
    row, why = es.row_from_summary(_summary())
    assert why is None
    assert row == {"Date": "07/12/2026", "HomeTeam": "Viborg FF", "AwayTeam": "Sønderjyske", "FTHG": 2, "FTAG": 0,
                   "HTHG": 2, "HTAG": 0, "HS": 23, "AS": 22, "HST": 6, "AST": 5, "HC": 6, "AC": 5, "HF": 17,
                   "AF": 16, "HY": 1, "AY": 0, "HR": 0, "AR": 0}
    assert es.row_from_summary(_summary(completed=False)) == (None, "no_terminado")
    assert es.row_from_summary(_summary(ls=None)) == (None, "sin_descanso")
    # Solo falta otra estadística (no tarjetas): fuera, como antes
    sin_faltas = {k: v for k, v in _ESPN_STATS.items() if k != "foulsCommitted"}
    assert es.row_from_summary(_summary(stats=sin_faltas)) == (None, "sin_estadisticas")
    ceros = {k: 0 for k in _ESPN_STATS}
    assert es.row_from_summary(_summary(stats=ceros)) == (None, "estadisticas_a_cero")
    assert es.row_from_summary({}) == (None, "sin_cabecera")


def test_espn_temporadas_y_codigos():
    at = lambda y, m, d: datetime(y, m, d, tzinfo=timezone.utc)  # noqa: E731
    assert es.fdco_code(2026) == "2627" and es.fdco_code(2025) == "2526" and es.fdco_code(2099) == "9900"
    assert es.season_years("DK1", at(2026, 12, 18)) == [2026, 2025]
    assert es.season_years("DK1", at(2027, 2, 18)) == [2026, 2025]
    # Noruega (año natural): en febrero de 2027 la 2026 hace de actual ('2627') y la 2025 de anterior
    assert es.season_years("NO1", at(2027, 2, 18)) == [2026, 2025]
    assert es.season_years("NO1", at(2026, 12, 18)) == [2026, 2025]
    assert es.season_years("NO1", at(2027, 4, 1)) == [2027, 2026]


def _weekly(start: date, end: date) -> list[str]:
    out, d = [], start
    while d <= end:
        out.append(d.isoformat())
        d += timedelta(days=7)
    return out


class _Espn:
    """ESPN simulado: scoreboard por día (con el calendario de la temporada) y summary por partido."""
    CAL = {("den.1", 2026): _weekly(date(2026, 7, 25), date(2027, 5, 22)),
           ("den.1", 2025): _weekly(date(2025, 7, 19), date(2026, 5, 23)),
           ("nor.1", 2026): _weekly(date(2026, 3, 14), date(2026, 12, 5)),
           ("nor.1", 2025): _weekly(date(2025, 3, 29), date(2025, 11, 29))}

    def __init__(self, today: date, no_stats=()):
        self.today, self.paths, self.no_stats = today, [], set(no_stats)
        self.iso_of = {}

    @staticmethod
    def _season(slug, iso):
        y, m = int(iso[:4]), int(iso[5:7])
        return (y if m >= 7 else y - 1) if slug == "den.1" else y

    def get(self, url):
        self.paths.append(url)
        slug = url.split("/soccer/")[1].split("/")[0]
        if "/scoreboard?dates=" in url:
            d = url.rsplit("=", 1)[1]
            iso = f"{d[:4]}-{d[4:6]}-{d[6:]}"
            y = self._season(slug, iso)
            cal = self.CAL.get((slug, y), [])
            evs = []
            if iso in cal:
                fin = iso < self.today.isoformat()
                for n in range(2):
                    eid = f"{slug[:3]}{iso.replace('-', '')}{n}"
                    self.iso_of[eid] = iso
                    evs.append({"id": eid, "status": {"type": {"name": "STATUS_FULL_TIME" if fin else "STATUS_SCHEDULED",
                                                               "completed": fin}}})
            return _R(200, {"leagues": [{"season": {"year": y}, "calendar": [f"{c}T07:00Z" for c in cal]}],
                            "events": evs})
        eid = url.rsplit("=", 1)[1]
        if eid in self.no_stats:
            return _R(200, _summary(iso=f"{self.iso_of[eid]}T18:00Z", stats={}))
        return _R(200, _summary(iso=f"{self.iso_of[eid]}T18:00Z"))


def _espn_run(tmp_path, client, mode, now, store, max_req=5000, dry=False):
    c = Counter()
    http = es.Http(client, max_req, c, sleep=lambda s: None)
    out = es.run(http, str(tmp_path), mode, now, c, dry_run=dry)
    return http, out, c


def test_espn_carga_y_luego_mantenimiento(tmp_path, store):
    now = datetime(2026, 12, 18, 6, 55, tzinfo=timezone.utc)
    client = _Espn(now.date(), no_stats={"den202608010"})
    http, out, c = _espn_run(tmp_path, client, "carga", now, store)
    assert out["_stop"] is None
    played = {k: [d for d in v if d < "2026-12-18"] for k, v in _Espn.CAL.items()}
    n_days = sum(len(v) for v in played.values())
    n_games = 2 * n_days
    scoreboards = sum(1 for p in client.paths if "scoreboard" in p)
    summaries = sum(1 for p in client.paths if "summary" in p)
    assert summaries == n_games                         # 1 por partido terminado
    assert scoreboards <= n_days + 4 + 1                # 1 por día (+ ayer y los días fijos sin jornada)
    assert http.done == scoreboards + summaries
    dk = out["DK1 2627"]
    assert dk["partidos"] == 2 * len(played[("den.1", 2026)]) - 1 and not dk["completa"]
    assert out["NO1 2627"]["completa"] and out["DK1 2526"]["completa"] and out["NO1 2526"]["completa"]
    assert ("DK1", "2627", dk["partidos"], "espn", False) in store.calls and len(store.calls) == 4
    # "días hechos" solo cuenta días del calendario: el día fijo de sondeo (1-jun en Noruega, sin jornada)
    # no suma (antes salía "81/80")
    for k in ("NO1 2627", "DK1 2526", "NO1 2526"):
        hechos, total = out[k]["días hechos"].split("/")
        assert hechos == total, (k, out[k]["días hechos"])
    # Partido sin estadísticas: se reintenta en otra pasada y después se descarta
    http, out, _ = _espn_run(tmp_path, client, "carga", now, store)
    assert out["DK1 2627"]["sin estadísticas"] == 1 and out["DK1 2627"]["pendientes"] == 0
    # Mantenimiento al día siguiente sin jornada: 1 petición (el scoreboard de ayer); nada que guardar
    store.calls.clear()
    client = _Espn(date(2026, 12, 19))
    client.iso_of = {}
    http, out, _ = _espn_run(tmp_path, client, "mantenimiento", now + timedelta(days=1), store)
    assert http.done == 1 and client.paths[0].endswith("den.1/scoreboard?dates=20261218")
    assert store.calls == []


def test_espn_mantenimiento_no_carga_temporadas_pasadas(tmp_path, store):
    now = datetime(2026, 12, 18, 6, 55, tzinfo=timezone.utc)
    client = _Espn(now.date())
    http, out, _ = _espn_run(tmp_path, client, "mantenimiento", now, store)
    assert not any("dates=2025" in p for p in client.paths)          # 2025/26 solo en carga
    assert out["DK1 2526"]["partidos"] == 0 and out["NO1 2526"]["partidos"] == 0


def test_espn_reintentos_y_tope(tmp_path):
    class _C:
        def __init__(self, seq):
            self.seq, self.n = list(seq), 0

        def get(self, url):
            self.n += 1
            return self.seq.pop(0)
    waits = []
    http = es.Http(_C([_R(503), _R(429, headers={"Retry-After": "7"}), _R(200, {"ok": 1})]), 100, Counter(),
                   sleep=waits.append)
    assert http.get("u", "t") == (200, {"ok": 1}) and http.done == 3 and waits[:2] == [3, 7]
    http = es.Http(_C([_R(404)]), 100, Counter(), sleep=lambda s: None)
    assert http.get("u", "t") == (404, None) and http.done == 1          # 4xx: sin reintento
    http = es.Http(_C([_R(200, {})] * 5), 2, Counter(), sleep=lambda s: None)
    http.get("u", "t"), http.get("u", "t")
    with pytest.raises(es.Stop):
        http.get("u", "t")


def test_espn_dry_run_no_escribe(tmp_path, store):
    now = datetime(2026, 12, 18, 6, 55, tzinfo=timezone.utc)
    _espn_run(tmp_path, _Espn(now.date()), "carga", now, store, dry=True)
    assert store.calls and all(c[4] is True for c in store.calls)


# ══ allsportsapi2 ══════════════════════════════════════════════════════════════

NOW = datetime(2026, 12, 19, 6, 52, tzinfo=timezone.utc)
TS = 1765000000


def _ev(eid, ts=TS, status="finished", p1=(1, 0), ft=(2, 1), normaltime=None):
    hs, as_ = {"current": ft[0]}, {"current": ft[1]}
    if p1 is not None:
        hs["period1"], as_["period1"] = p1
    if normaltime:
        hs["normaltime"], as_["normaltime"] = normaltime
    return {"id": eid, "status": {"type": status}, "homeTeam": {"id": 1, "name": "Universitatea Craiova"},
            "awayTeam": {"id": 2, "name": "FCSB"}, "homeScore": hs, "awayScore": as_, "startTimestamp": ts,
            "roundInfo": {"round": 10}}


def _item(key, name, h, a):
    return {"key": key, "name": name, "home": str(h), "away": str(a), "homeValue": h, "awayValue": a}


def _stats(red=False, fouls=True, yellow=True):
    """Forma de Sofascore /event/{id}/statistics (periodo → grupos → statisticsItems)."""
    overview = [_item("ballPossession", "Ball possession", 55, 45),
                _item("totalShotsOnGoal", "Total shots", 14, 9),
                _item("cornerKicks", "Corner kicks", 6, 3)]
    if fouls:
        overview.append(_item("fouls", "Fouls", 12, 15))
    if yellow:
        overview.append(_item("yellowCards", "Yellow cards", 2, 3))
    if red:
        overview.append(_item("redCards", "Red cards", 0, 1))
    shots = [_item("totalShotsOnGoal", "Total shots", 14, 9), _item("shotsOnGoal", "Shots on target", 5, 2)]
    grp = [{"groupName": "Match overview", "statisticsItems": overview},
           {"groupName": "Shots", "statisticsItems": shots}]
    return {"statistics": [{"period": "ALL", "groups": grp},
                           {"period": "1ST", "groups": [{"groupName": "Shots",
                                                         "statisticsItems": [_item("shotsOnGoal", "Shots on target", 1, 1)]}]}]}


def test_allsports_evento_y_estadisticas_a_fila():
    row, why = xa.row_from_allsports(_ev(9), _stats())
    assert why is None
    assert row == {"Date": "06/12/2025", "HomeTeam": "Universitatea Craiova", "AwayTeam": "FCSB", "FTHG": 2,
                   "FTAG": 1, "HTHG": 1, "HTAG": 0, "HS": 14, "AS": 9, "HST": 5, "AST": 2, "HC": 6, "AC": 3,
                   "HF": 12, "AF": 15, "HY": 2, "AY": 3, "HR": "", "AR": ""}     # roja ausente = sin dato
    assert xa.cards_missing(row)
    full = xa.row_from_allsports(_ev(9), _stats(red=True))[0]
    assert (full["HR"], full["AR"]) == (0, 1) and not xa.cards_missing(full)
    r = xa.row_from_allsports(_ev(9), _stats(yellow=False, red=True))[0]
    assert (r["HY"], r["AY"], r["HR"], r["AR"]) == ("", "", 0, 1)
    assert xa.row_from_allsports(_ev(9, normaltime=(1, 1)), _stats())[0]["FTAG"] == 1
    assert xa.row_from_allsports(_ev(9), _stats(fouls=False)) == (None, "estadisticas_incompletas")
    assert xa.row_from_allsports(_ev(9, p1=None), _stats()) == (None, "sin_descanso")
    assert xa.row_from_allsports(_ev(9), {}) == (None, "sin_estadisticas")
    assert xa.row_from_allsports(_ev(9), None) == (None, "sin_estadisticas")
    assert xa.row_from_allsports(_ev(9, status="notstarted"), _stats()) == (None, "no_terminado")
    # Solo cuenta el periodo ALL; por nombre si falta la clave
    st = _stats()
    for g in st["statistics"][0]["groups"]:
        for it in g["statisticsItems"]:
            it.pop("key")
            it.pop("homeValue")
            it.pop("awayValue")
    assert xa.row_from_allsports(_ev(9), st)[0]["HST"] == 5


def test_allsports_reutiliza_las_guardas_de_la_acb():
    import acb_players_load as acb
    assert xa.Api is acb.Api and xa.Stop is acb.Stop and xa.MARGIN == 10 and xa.in_window is acb.in_window
    assert [d for d, _ in xa.FIRST] == ["RO1", "RS1", "CZ1", "AL1", "BG1"] and xa.LATE == (("SW1", 215),)
    assert xa.TOURNAMENTS == {"RO1": 152, "RS1": 210, "CZ1": 172, "AL1": 720, "BG1": 247, "SW1": 215}
    assert xa.season_label(NOW) == "26/27" and xa.fdco_code("26/27") == "2627"
    assert xa.season_label(datetime(2027, 2, 18, tzinfo=timezone.utc)) == "26/27"
    assert xa.season_label(datetime(2027, 7, 10, tzinfo=timezone.utc)) == "27/28"


# ── Caché de la ACB ────────────────────────────────────────────────────────────

def _acb_cache(tmp_path, past_complete=True, listing=True, cur_events=(1, 2), games=(1,), skipped=()):
    d = tmp_path / "acb"
    d.mkdir()
    for s in ("A2024", "A2025"):
        (d / f"{s}.state.json").write_text(json.dumps({"days_done": [], "skipped": [], "complete": past_complete}))
    (d / "A2026.acb.json").write_text(json.dumps({
        "events": {str(i): {"id": i, "status": {"type": "finished"}} for i in cur_events}
        | {"99": {"id": 99, "status": {"type": "notstarted"}}},
        "listing_complete": listing, "next_page": 3, "attempts": {}}))
    with gzip.open(d / "A2026.jsonl.gz", "wt", encoding="utf-8") as f:
        for g in games:
            f.write(json.dumps({"gid": str(g)}) + "\n")
    (d / "A2026.state.json").write_text(json.dumps({"days_done": [], "skipped": [str(s) for s in skipped],
                                                     "complete": False}))
    return str(d)


def test_fin_de_la_recarga_de_la_acb(tmp_path):
    assert xa.acb_reload_done(str(tmp_path / "no"), NOW) == (False, "no hay caché de la ACB")
    casos = (({"past_complete": False}, "temporada A2024 de la ACB sin completar"),
             ({"listing": False}, "listado de A2026 de la ACB sin completar"),
             ({}, "1 partidos de A2026 de la ACB pendientes"))
    for i, (kw, why) in enumerate(casos):
        sub = tmp_path / f"c{i}"
        sub.mkdir()
        assert xa.acb_reload_done(_acb_cache(sub, **kw), NOW) == (False, why)
    sub = tmp_path / "ok"
    sub.mkdir()
    ok, why = xa.acb_reload_done(_acb_cache(sub, skipped=(2,)), NOW)      # pendiente descartado = hecho
    assert ok and "terminada" in why


def test_acb_sin_terminar_cero_peticiones(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FOOTBALL_RAPID_API_KEY", "k")
    monkeypatch.setenv("IGNORE_WINDOW", "1")
    monkeypatch.setenv("CACHE_DIR", str(tmp_path / "x"))
    monkeypatch.setenv("ACB_CACHE_DIR", _acb_cache(tmp_path, listing=False))
    import httpx
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: pytest.fail("no debe abrir conexión"))
    assert xa.main() == 0
    assert "no ha terminado" in capsys.readouterr().out


def test_fuera_de_ventana_cero_peticiones(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FOOTBALL_RAPID_API_KEY", "k")
    monkeypatch.delenv("IGNORE_WINDOW", raising=False)
    monkeypatch.setenv("ACB_CACHE_DIR", _acb_cache(tmp_path, skipped=(2,)))

    class _DT(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(xa, "datetime", _DT)
    import httpx
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: pytest.fail("no debe abrir conexión"))
    assert xa.main() == 0
    assert "no se pide nada" in capsys.readouterr().out


# ── allsportsapi2 simulado ─────────────────────────────────────────────────────

class _Fake:
    """allsportsapi2 simulado: temporadas, listados por página y estadísticas."""

    def __init__(self, remaining=60, n_per_league=40, reset="3000", stats="ok", status_429=False):
        self.remaining, self.reset, self.paths, self.stats = remaining, reset, [], stats
        self.status_429 = status_429
        self.events = {tid: [_ev(tid * 1000 + i, ts=TS + i * 3600) for i in range(n_per_league)]
                       for tid in xa.TOURNAMENTS.values()}

    def _r(self, status, body=None):
        return _R(status, body, {"X-RateLimit-Requests-Remaining": str(self.remaining),
                                 "X-RateLimit-Requests-Reset": self.reset})

    def get(self, url, headers=None):
        assert url.startswith(xa.acb.BASE) and headers["x-rapidapi-host"] == xa.acb.HOST
        path = url[len(xa.acb.BASE):]
        self.paths.append(path)
        self.remaining -= 1
        if self.status_429:
            return self._r(429)
        if path.endswith("/seasons"):
            tid = int(path.split("/tournament/")[1].split("/")[0])
            return self._r(200, {"seasons": [{"year": "26/27", "id": tid * 10, "name": f"Liga {tid} 26/27"},
                                             {"year": "25/26", "id": tid * 10 - 1}]})
        if "/matches/last/" in path:
            tid = int(path.split("/tournament/")[1].split("/")[0])
            page = int(path.rsplit("/", 1)[1])
            evs = sorted(self.events[tid], key=lambda e: -e["startTimestamp"])
            chunk = evs[page * 30:(page + 1) * 30]
            if not chunk:
                return self._r(404)
            return self._r(200, {"events": chunk, "hasNextPage": len(evs) > (page + 1) * 30})
        if self.stats == "vacio":
            return self._r(200, {})
        return self._r(200, _stats())


def _xa_run(tmp_path, client, max_req=90, dry=False):
    c = Counter()
    api = xa.Api(client, "k", max_req, c, sleep=lambda s: None)
    out = xa.run(api, str(tmp_path), NOW, c, dry_run=dry)
    return api, out, c


def _tid(path):
    """Torneo de la petición (en las estadísticas, el id de partido simulado es tid * 1000 + n)."""
    n = int(path.split("/")[3])
    return n // 1000 if path.startswith("/api/match/") else n


def test_allsports_para_con_margen_de_diez(tmp_path, store):
    client = _Fake(remaining=40)
    api, out, _ = _xa_run(tmp_path, client)
    assert api.done == 30 and client.remaining == xa.MARGIN
    assert out["_stop"].startswith("cuota restante 10")


def test_allsports_429_y_reinicio_lejano(tmp_path, store):
    api, out, _ = _xa_run(tmp_path, _Fake(status_429=True))
    assert api.done == 1 and out["_stop"].startswith("429")
    api, out, _ = _xa_run(tmp_path / "b", _Fake(reset=str(10 * 3600)))
    assert api.done == 1 and "aún quedan recogidas" in out["_stop"]


def test_allsports_orden_de_ligas_y_suiza_al_final(tmp_path, store):
    client = _Fake(remaining=1000, n_per_league=40)
    api, out, _ = _xa_run(tmp_path, client)
    tids = []
    for p in client.paths:
        if not tids or tids[-1] != _tid(p):
            tids.append(_tid(p))
    assert tids == [152, 210, 172]          # 90 = RO1 (1+2+40) + RS1 (43) + 4 de CZ1, en orden
    assert out["RO1 2627"]["cargada"] and out["RS1 2627"]["cargada"] and not out["CZ1 2627"]["cargada"]
    assert not any(_tid(p) == 215 for p in client.paths)
    # Pasadas siguientes: termina las 5 y solo entonces empieza Suiza
    for _ in range(5):
        client = _Fake(remaining=1000, n_per_league=40)
        api, out, _ = _xa_run(tmp_path, client)
        if out["SW1 2627"]["cargada"]:
            break
    assert all(out[f"{d} 2627"]["cargados"] == 40 for d in xa.TOURNAMENTS)
    saved = {c[0] for c in store.calls}
    assert saved == set(xa.TOURNAMENTS) and all(c[1] == "2627" and c[3] == "allsportsapi2" for c in store.calls)
    # Mantenimiento: página 0 de cada liga y nada más (sin partidos nuevos); no se vuelve a guardar
    store.calls.clear()
    client = _Fake(remaining=1000, n_per_league=40)
    api, out, _ = _xa_run(tmp_path, client)
    assert api.done == 6 and all(p.endswith("/matches/last/0") for p in client.paths)
    assert [_tid(p) for p in client.paths] == [152, 210, 172, 720, 247, 215]
    assert store.calls == []
    # Dos partidos nuevos en Rumanía: página 0 + 2 estadísticas
    client = _Fake(remaining=1000, n_per_league=42)
    api, out, _ = _xa_run(tmp_path, client)
    assert sum(1 for p in client.paths if "/statistics" in p) == 2 * 6 and out["RO1 2627"]["cargados"] == 42
    assert len(store.calls) == 6


def test_allsports_para_tras_tres_estadisticas_vacias(tmp_path, store):
    client = _Fake(remaining=1000, stats="vacio")
    api, out, _ = _xa_run(tmp_path, client)
    stats = [p for p in client.paths if "/statistics" in p]
    assert len(stats) == 3 and "3 primeras" in out["_stop"]
    assert api.done == 1 + 2 + 3                                  # temporadas + 2 páginas + 3 estadísticas
    # Queda anotado: la pasada siguiente no gasta nada
    client = _Fake(remaining=1000)
    api, out, _ = _xa_run(tmp_path, client)
    assert api.done == 0 and client.paths == [] and "3 primeras" in out["_stop"]


def test_allsports_sondeo_superado_no_para_por_vacios_despues(tmp_path, store):
    client = _Fake(remaining=1000, n_per_league=10)
    _xa_run(tmp_path, client, max_req=1 + 1 + 1)                   # 1 estadística buena
    client = _Fake(remaining=1000, n_per_league=10, stats="vacio")
    api, out, _ = _xa_run(tmp_path, client, max_req=20)
    assert out["_stop"].startswith("tope de la pasada")            # sigue: los vacíos ya no paran
    assert out["RO1 2627"]["cargados"] == 1


def test_allsports_sin_descanso_no_gasta(tmp_path, store):
    client = _Fake(remaining=1000, n_per_league=5)
    client.events[152][0] = _ev(152000, p1=None)
    api, out, _ = _xa_run(tmp_path, client, max_req=8)
    assert "/api/match/152000/statistics" not in client.paths
    assert out["RO1 2627"]["sin descanso"] == 1 and out["RO1 2627"]["cargados"] == 4


def test_sin_firestore_ni_shared():
    for path in (_ES_PATH, _XA_PATH):
        tree = ast.parse(open(path, encoding="utf-8").read())
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                mods.add((node.module or "").split(".")[0])
        assert not mods & {"shared", "google", "firebase_admin"}


# ── Tarjetas sin dato (decisión del usuario, 18-dic): vacío, nunca 0 ───────────

def test_espn_tarjetas_ausentes_son_vacio_no_cero():
    # Sin roja en los dos lados: el partido se guarda, HR/AR vacíos, el resto igual
    sin_roja = {k: v for k, v in _ESPN_STATS.items() if k != "redCards"}
    row, why = es.row_from_summary(_summary(stats=sin_roja))
    assert why is None and (row["HR"], row["AR"]) == ("", "") and (row["HY"], row["AY"]) == (1, 0)
    assert (row["HF"], row["HC"], row["HS"]) == (17, 6, 23) and es.cards_missing(row)
    # 0 explícito de ESPN (displayValue "0") = 0, no ausente
    full, _ = es.row_from_summary(_summary())
    assert (full["HR"], full["AY"]) == (0, 0) and not es.cards_missing(full)
    # Amarilla solo en un lado: las dos vacías
    s = _summary()
    away = s["boxscore"]["teams"][1]
    away["statistics"] = [x for x in away["statistics"] if x["name"] != "yellowCards"]
    row, why = es.row_from_summary(s)
    assert why is None and (row["HY"], row["AY"]) == ("", "") and (row["HR"], row["AR"]) == (0, 0)
    # Valor vacío o no numérico = ausente
    s = _summary()
    for t in s["boxscore"]["teams"]:
        for x in t["statistics"]:
            if x["name"] == "redCards":
                x["displayValue"] = ""
    row, _ = es.row_from_summary(s)
    assert (row["HR"], row["AR"]) == ("", "")


def test_espn_cuenta_sin_dato_de_tarjetas(tmp_path):
    sin_amarilla = {k: v for k, v in _ESPN_STATS.items() if k != "yellowCards"}
    datos = {"1": _summary(stats=sin_amarilla), "2": _summary()}

    class _C:
        def get(self, url):
            return _R(200, datos[url.rsplit("=", 1)[1]])
    c = Counter()
    st = es.load_state(str(tmp_path), "DK1", "2627")
    st["events"] = {"1": True, "2": True}
    es.fill_summaries(es.Http(_C(), 10, c, sleep=lambda s: None), "DK1", st, c)
    assert len(st["rows"]) == 2 and c["DK1 sin dato de tarjetas"] == 1
    assert st["rows"]["1"]["HY"] == "" and st["rows"]["2"]["HY"] == 1


def test_allsports_tarjetas_de_un_solo_lado_y_log(tmp_path, store):
    st = _stats(red=True)
    for g in st["statistics"][0]["groups"]:
        for it in g["statisticsItems"]:
            if it["key"] == "yellowCards":
                it["awayValue"] = it["away"] = None
    row, why = xa.row_from_allsports(_ev(9), st)
    assert why is None and (row["HY"], row["AY"]) == ("", "") and (row["HR"], row["AR"]) == (0, 1)
    # Sin ningún item de tarjetas: el partido sigue entrando (el resto cuenta)
    row, why = xa.row_from_allsports(_ev(9), _stats(yellow=False))
    assert why is None and all(row[c] == "" for c in ("HY", "AY", "HR", "AR")) and row["HF"] == 12
    # Pasada: _stats() del simulado no trae rojas → todos "sin dato de tarjetas" (en el log y por liga)
    client = _Fake(remaining=1000, n_per_league=3)
    api, out, c = _xa_run(tmp_path, client, max_req=1 + 1 + 3)
    assert c["sin dato de tarjetas"] == 3 and out["RO1 2627"]["sin dato de tarjetas"] == 3
    assert store.calls[0][:3] == ("RO1", "2627", 3)
    rows = json.load(open(tmp_path / "RO1.json", encoding="utf-8"))["rows"].values()
    assert all(r["HR"] == "" and r["AR"] == "" and r["HY"] == 2 for r in rows)


# ── Diagnóstico de tarjetas: ¿Sofascore manda 0 explícitos o los omite? ─────────

def _set_card(st, key, h, a, drop=False):
    for g in st["statistics"][0]["groups"]:
        items = g["statisticsItems"]
        for it in list(items):
            if it["key"] == key:
                if drop:
                    items.remove(it)
                else:
                    it.update({"home": str(h), "away": str(a), "homeValue": h, "awayValue": a})
    return st


def test_diagnostico_de_tarjetas_por_item():
    assert xa.card_items_diag(_stats()) == {"yellowCards": "mayor_0", "redCards": "ausente"}
    assert xa.card_items_diag(_stats(red=True)) == {"yellowCards": "mayor_0", "redCards": "con_0"}
    st = _set_card(_set_card(_stats(red=True), "redCards", 0, 0), "yellowCards", 0, 0)
    assert xa.card_items_diag(st) == {"yellowCards": "cero_cero", "redCards": "cero_cero"}
    st = _set_card(_stats(red=True), "yellowCards", 2, None)
    assert xa.card_items_diag(st)["yellowCards"] == "un_lado"
    assert xa.card_items_diag(_stats(yellow=False)) == {"yellowCards": "ausente", "redCards": "ausente"}
    assert xa.card_items_diag({}) is None and xa.card_items_diag(None) is None
    # Por nombre, sin clave (como stats_from_response)
    st = _stats(red=True)
    for g in st["statistics"][0]["groups"]:
        for it in g["statisticsItems"]:
            it.pop("key")
    assert xa.card_items_diag(st) == {"yellowCards": "mayor_0", "redCards": "con_0"}


def test_resumen_y_veredicto_del_diagnostico():
    d = xa.new_cards_diag()
    assert xa.cards_diag_summary(d)["rojas"]["veredicto"] == "sin partidos todavía"
    for item in ({"yellowCards": "mayor_0", "redCards": "ausente"},
                 {"yellowCards": "con_0", "redCards": "ausente"}, None):
        xa.add_cards_diag(d, item)
    s = xa.cards_diag_summary(d)
    assert s["partidos con estadísticas"] == 2
    assert s["amarillas"] == {"presente >0": 2, "presente con 0 en algún lado": 1, "0-0 explícito": 0,
                              "un solo lado": 0, "ausente": 0, "veredicto": "manda 0 explícitos"}
    assert s["rojas"]["ausente"] == 2 and "posible omisión de ceros" in s["rojas"]["veredicto"]
    xa.add_cards_diag(d, {"yellowCards": "mayor_0", "redCards": "cero_cero"})
    s = xa.cards_diag_summary(d)
    assert s["rojas"]["0-0 explícito"] == 1 and s["rojas"]["veredicto"] == "manda 0 explícitos"


def test_diagnostico_en_la_pasada_estado_y_log_sin_peticiones_extra(tmp_path, store, monkeypatch, capsys):
    client = _Fake(remaining=1000, n_per_league=3)
    api, out, c = _xa_run(tmp_path, client, max_req=1 + 1 + 3)
    assert api.done == 5 and sum(1 for p in client.paths if "/statistics" in p) == 3
    t = out["RO1 2627"]["tarjetas"]
    assert t["partidos con estadísticas"] == 3
    assert t["amarillas"]["presente >0"] == 3 and t["amarillas"]["presente con 0 en algún lado"] == 0
    assert t["rojas"]["ausente"] == 3 and "posible omisión" in t["rojas"]["veredicto"]
    assert out["RS1 2627"]["tarjetas"]["partidos con estadísticas"] == 0
    saved = json.load(open(tmp_path / "RO1.json", encoding="utf-8"))
    assert saved["cards_diag"]["partidos"] == 3 and saved["cards_diag"]["redCards"]["ausente"] == 3
    # El CSV se guarda igual: roja vacía, amarilla con dato
    assert all(r["HR"] == "" and r["HY"] == 2 for r in saved["rows"].values())
    # Pasada siguiente sin partidos nuevos: no se cuenta dos veces
    client = _Fake(remaining=1000, n_per_league=3)
    _, out, _ = _xa_run(tmp_path, client, max_req=4)
    assert out["RO1 2627"]["tarjetas"]["partidos con estadísticas"] == 3
    # Log de main
    monkeypatch.setenv("FOOTBALL_RAPID_API_KEY", "k")
    monkeypatch.setenv("IGNORE_WINDOW", "1")
    monkeypatch.setenv("CACHE_DIR", str(tmp_path / "m"))
    monkeypatch.setenv("ACB_CACHE_DIR", _acb_cache(tmp_path, skipped=(2,)))
    monkeypatch.setenv("MAX_REQUESTS", "5")
    fake = _Fake(remaining=1000, n_per_league=3)
    import httpx

    class _Client:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return fake

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(httpx, "Client", _Client)
    xa.main()
    log = capsys.readouterr().out
    assert "Tarjetas RO1 2627: 3 partidos con estadísticas" in log and "rojas: >0 0" in log
    assert "posible omisión de ceros" in log
