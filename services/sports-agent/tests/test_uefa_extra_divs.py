"""Fichas de Europa (mp-e1) con las ligas extra (extra_league_csv): historial, respaldo por nombre y
recuentos. Datos INVENTADOS. Sin red, sin Firestore, sin Highlightly."""
import asyncio
import random
from datetime import date, datetime, timedelta, timezone

from analyzers import match_preview as mp
from analyzers import match_preview_uefa as mu
from analyzers import match_preview_uefa_live as ul
from collectors import extra_league_csv as xl
from collectors import fdco_team_matches as fd

NOW = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)


# ── load_history ─────────────────────────────────────────────────────────────

def _csv_rows(teams, y0, n_days=40):
    rng = random.Random(y0)
    out = []
    for i, (h, a) in enumerate((h, a) for h in teams for a in teams if h != a):
        d = date(y0, 8, 1) + timedelta(days=3 * i)
        if i >= n_days:
            break
        out.append({"Date": d.strftime("%d/%m/%Y"), "HomeTeam": h, "AwayTeam": a,
                    **{k: rng.randint(0, 9) for k in xl.CSV_FIELDS[3:]}})
    return out


def _patch_fdco(monkeypatch, calls):
    async def fake_fetch(client, div, season):
        calls.append(div)
        if div == "SP1":
            return _csv_rows(["Iberia A", "Iberia B", "Iberia C"], 2000 + int(season[:2]))
        return None if div == "D2" else []

    async def no_sleep(_):
        return None

    monkeypatch.setattr(fd, "fetch_csv_rows", fake_fetch)
    monkeypatch.setattr(ul.asyncio, "sleep", no_sleep)


def test_load_history_lee_extra_del_almacen_y_un_doc_ausente_no_es_fallo(monkeypatch):
    calls, reads = [], []
    _patch_fdco(monkeypatch, calls)
    dk = _csv_rows(["FC Kobenhavn", "Midtjylland", "Brondby"], 2026)

    def load_extra(div, season):
        reads.append((div, season))
        if (div, season) == ("DK1", "2627"):
            return xl.csv_to_rows(xl.rows_to_csv(dk))
        if (div, season) == ("RS1", "2627"):
            raise RuntimeError("firestore caído")
        return None

    info: dict = {}
    matches, failed = asyncio.run(ul.load_history("2627", client=object(), extra=info, load_extra=load_extra))
    assert not set(calls) & set(xl.EXTRA_DIVS)                     # nunca a football-data.co.uk
    assert set(calls) == set(mu.ALL_DIVS)
    assert failed == ["D2_2627", "D2_2526"]                         # solo football-data
    assert len(reads) == 2 * len(xl.EXTRA_DIVS) == 16               # 1 lectura por liga extra y temporada
    assert info["cargadas"] == ["DK1_2627"] and info["errores"] == ["RS1_2627"]
    assert len(info["sin_doc"]) == 14 and info["partidos"] == len(dk)
    divs = {m["div"] for m in matches}
    assert divs == {"SP1", "DK1"}


def test_load_history_sin_ningun_doc_extra_sigue_igual(monkeypatch):
    calls = []
    _patch_fdco(monkeypatch, calls)
    info: dict = {}
    matches, failed = asyncio.run(ul.load_history("2627", client=object(), extra=info,
                                                  load_extra=lambda d, s: None))
    assert failed == ["D2_2627", "D2_2526"] and info["cargadas"] == [] and len(info["sin_doc"]) == 16
    assert {m["div"] for m in matches} == {"SP1"}


def test_sin_csv_ni_docs_la_pasada_no_se_para(monkeypatch):
    """Sin un solo doc extra (y con CSV de football-data que faltan) salen las fichas igual."""
    calls = []
    _patch_fdco(monkeypatch, calls)
    fixtures = [{"hl_match_id": 1, "league_id": 9001, "comp": "ECL", "date": "2026-11-25",
                 "kickoff_utc": "2026-11-25T20:00:00+00:00", "hl_home": "Iberia A", "hl_away": "Nordia",
                 "hl_home_id": 1, "hl_away_id": 2}]
    state = {"listed": {}, "fixtures": fixtures,
             "id_names": {"updated_at": NOW.isoformat(), "map": {"1": "Iberia A"}, "version": ul.ID_SOURCES}}
    out = asyncio.run(ul.run_uefa_previews(
        dry_run=True, now=NOW, highlightly=False, state=state, uefa_docs=[], backtest={"labels": {}}, live={},
        existing={}, read_hl_matches=lambda: [], lids=[], players=False, load_extra=lambda d, s: None))
    assert out["ok"] and out["would_write"] == 1
    assert out["extra_leagues"]["cargadas"] == [] and len(out["extra_leagues"]["sin_doc"]) == 16
    assert out["respaldo_nombre"]["sin_resolver"] == ["Nordia"]


# ── Respaldo por nombre ──────────────────────────────────────────────────────

TDIV = {("Real Iberia", "2627"): "SP1", ("FC Kobenhavn", "2627"): "DK1", ("FC Midtjylland", "2526"): "DK1",
        ("Universitatea Craiova", "2627"): "RO1", ("Universitatea Cluj", "2627"): "RO1",
        ("CSKA Sofia", "2627"): "BG1", ("CSKA 1948", "2627"): "BG1", ("Crvena Zvezda", "2627"): "RS1",
        ("Lugano", "2627"): "SW1"}


def test_respaldo_unico_y_temporada_anterior():
    res = mu.make_resolver({}, TDIV)
    assert res(500, "Kobenhavn", "2627") == "FC Kobenhavn"
    assert res.detail(500, "Kobenhavn", "2627") == ("FC Kobenhavn", "nombre")
    assert res(501, "Midtjylland", "2627") == "FC Midtjylland"          # solo en la temporada anterior
    assert res(502, "FC Lugano", "2627") == "Lugano"
    assert res(503, "CSKA Sofia", "2627") == "CSKA Sofia"               # "CSKA 1948" no llega a 0,75


def test_respaldo_empate_y_umbral():
    res = mu.make_resolver({}, TDIV)
    assert res.detail(510, "CSKA", "2627") == (None, "empate")           # contenida en dos nombres
    assert res.detail(511, "Universitatea", "2627") == (None, "empate")
    assert res.detail(513, "Malmo", "2627") == (None, None)              # nada parecido
    sim = {("Nordwind", "FC Kobenhavn"): 0.74}
    res2 = mu.make_resolver({}, TDIV, similarity=lambda a, b: sim.get((a, b), 0.0), normalize=str.lower)
    assert res2(514, "Nordwind", "2627") is None                       # 0,74 < 0,75
    sim[("Nordwind", "FC Kobenhavn")] = 0.75
    res3 = mu.make_resolver({}, TDIV, similarity=lambda a, b: sim.get((a, b), 0.0), normalize=str.lower)
    assert res3(514, "Nordwind", "2627") == "FC Kobenhavn"


def test_alias_de_nombre():
    res = mu.make_resolver({}, TDIV)
    assert res.detail(520, "U Craiova", "2627") == ("Universitatea Craiova", "alias_nombre")
    assert res.detail(521, "Red Star Belgrade", "2627") == ("Crvena Zvezda", "alias_nombre")
    assert res.detail(522, "Copenhagen", "2627") == ("FC Kobenhavn", "alias_nombre")
    # alias cuyo destino no existe en las ligas extra: no hace nada (sigue la similitud)
    assert res(523, "AGF", "2627") is None
    assert all(k == k.lower() for k in mu.EXTRA_NAME_ALIASES)


def test_respaldo_no_pisa_un_id_resuelto_ni_actua_sin_ligas_extra():
    res = mu.make_resolver({77: "Real Iberia", 78: "Equipo de 3ª"}, TDIV)
    assert res.detail(77, "Kobenhavn", "2627") == ("Real Iberia", "id")
    assert res.detail(78, "Kobenhavn", "2627") == (None, "id")          # id con mapa sin datos: nada
    assert res(None, "Kobenhavn", "2627") is None
    assert res(216938, "Lugano", "2627") is None                        # alias fijo por id (Hearts) manda
    # sin ligas extra (backtest, scripts): igual que antes
    base = {k: v for k, v in TDIV.items() if v not in xl.EXTRA_DIVS}
    assert mu.make_resolver({}, base)(500, "Real Iberia", "2627") is None
    assert mu.team_divs_all(mp.History([{"div": "DK1", "season": "2627", "date": "2026-08-01", "home": "X",
                                         "away": "Y", "h": {}, "a": {}}]))[("X", "2627")] == "DK1"


# ── Ficha con equipo de liga extra ───────────────────────────────────────────

DK = ["FC Kobenhavn", "Brondby", "Silkeborg", "Randers", "Vejle", "Odense"]


def _league():
    rng = random.Random(5)
    out = []
    for season, y0 in (("2526", 2025), ("2627", 2026)):
        for div, ts in (("SP1", [f"Iberia {i}" for i in range(6)]), ("DK1", DK)):
            for i, (h, a) in enumerate((h, a) for h in ts for a in ts if h != a):
                d = (date(y0, 8, 1) + timedelta(days=3 * i)).isoformat()
                if d >= "2026-11-24":
                    continue
                out.append({"div": div, "season": season, "date": d, "home": h, "away": a,
                            "h": {s: rng.randint(1, 9) for s in mp.STATS}, "a": {s: rng.randint(1, 9) for s in mp.STATS}})
    return out


def test_ficha_con_equipo_de_liga_extra_por_respaldo():
    fixtures = [{"hl_match_id": 1, "league_id": 9003, "comp": "ECL", "date": "2026-11-25",
                 "kickoff_utc": "2026-11-25T20:00:00+00:00", "hl_home": "Iberia 0", "hl_away": "København",
                 "hl_home_id": 10, "hl_away_id": 20},
                {"hl_match_id": 2, "league_id": 9003, "comp": "ECL", "date": "2026-11-25",
                 "kickoff_utc": "2026-11-25T20:00:00+00:00", "hl_home": "Brøndby IF", "hl_away": "Lejania",
                 "hl_home_id": 21, "hl_away_id": 22}]
    state = {"listed": {}, "fixtures": fixtures,
             "id_names": {"updated_at": NOW.isoformat(), "map": {"10": "Iberia 0"}, "version": ul.ID_SOURCES}}
    collect: dict = {}
    out = asyncio.run(ul.run_uefa_previews(
        dry_run=True, now=NOW, highlightly=False, state=state, matches=_league(), uefa_docs=[],
        backtest={"labels": {}}, live={}, existing={}, read_hl_matches=lambda: [], lids=[], players=False,
        collect=collect))
    assert out["ok"], out["errors"]
    fb = out["respaldo_nombre"]
    assert fb["por_nombre"] == 2 and fb["por_alias"] == 0
    assert fb["resueltos"] == [{"hl": "København", "nombre": "FC Kobenhavn", "como": "nombre"},
                               {"hl": "Brøndby IF", "nombre": "Brondby", "como": "nombre"}]
    assert fb["empates"] == [] and fb["sin_resolver"] == ["Lejania"]
    p = collect["ECL_2026-11-25_1"]
    assert p["away_team"] == "FC Kobenhavn" and p["away_resolved"] and p["teams"]["away"]["div"] == "DK1"
    assert p["teams"]["away"]["has_data"] and p["teams"]["home"]["has_data"] and not p["low_sample"]
    assert out["by_comp"]["ECL"]["equipos sin emparejar"] == 1
