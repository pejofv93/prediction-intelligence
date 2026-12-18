"""Ligas extra (extra_league_csv): amarillas o rojas sin dato = ausente, nunca 0 (decisión del usuario,
18-dic). El partido sale SOLO del cálculo de tarjetas; el resto de estadísticas cuenta. Las divisiones
de football-data no cambian. Sin red ni Firestore."""
import asyncio
import random
from datetime import date, timedelta

import pytest

from analyzers import match_preview as mp
from analyzers import match_preview_uefa as mu
from analyzers import match_preview_uefa_live as ul
from collectors import extra_league_csv as xl
from collectors import fdco_team_matches as fd

CARD_KEYS = ("yellows_for", "yellows_against", "reds_for", "reds_against", "cards_for", "cards_against",
             "cards_total")
FDCO_DIVS = (*fd.MAIN_DIVS, *fd.LOWER_DIVS, *fd.EUROPE_DIVS)


def _row(hy=2, ay=3, hr=0, ar=1, **kw):
    r = {"Date": "02/11/2026", "HomeTeam": "Alpha", "AwayTeam": "Beta", "FTHG": 2, "FTAG": 1, "HTHG": 1,
         "HTAG": 0, "HS": 12, "AS": 9, "HST": 5, "AST": 4, "HF": 11, "AF": 13, "HC": 6, "AC": 3,
         "HY": hy, "AY": ay, "HR": hr, "AR": ar}
    r.update(kw)
    return r


# ── Lectura: team_rows_from_csv_row ─────────────────────────────────────────────

def test_extra_sin_amarillas_ni_rojas_entra_sin_tarjetas():
    home, away = fd.team_rows_from_csv_row(_row(hy="", ay="", hr="", ar=""), "DK1", "2627")
    for r in (home, away):
        assert all(r[k] is None for k in CARD_KEYS) and r["cards_missing"] is True
    assert home["corners_for"] == 6 and home["fouls_total"] == 24 and home["shots_total"] == 21
    assert home["goals_for"] == 2 and away["saves_derived"] == 3


def test_extra_tipo_de_un_solo_lado_deja_los_dos_vacios():
    home, away = fd.team_rows_from_csv_row(_row(ay=""), "DK1", "2627")
    assert home["yellows_for"] is None and home["yellows_against"] is None
    assert (home["reds_for"], home["reds_against"]) == (0, 1)           # las rojas sí tienen dato
    assert home["cards_for"] is None and away["cards_total"] is None and home["cards_missing"]
    home, _ = fd.team_rows_from_csv_row(_row(hr=""), "NO1", "2627")
    assert (home["yellows_for"], home["yellows_against"]) == (2, 3)
    assert home["reds_for"] is None and home["reds_against"] is None and home["cards_for"] is None


def test_extra_completo_igual_que_football_data_y_sin_marca():
    ex = fd.team_rows_from_csv_row(_row(), "NO1", "2627")
    sp = fd.team_rows_from_csv_row(_row(), "SP1", "2627")
    assert "cards_missing" not in ex[0]
    for a, b in zip(ex, sp):
        assert {k: v for k, v in a.items() if k != "div"} == {k: v for k, v in b.items() if k != "div"}


def test_extra_si_falta_otra_estadistica_se_descarta_como_antes():
    for col in ("HC", "HF", "AS", "AST", "FTHG"):
        assert fd.team_rows_from_csv_row(_row(hy="", **{col: ""}), "CZ1", "2627") == []
        assert fd.team_rows_from_csv_row(_row(**{col: ""}), "CZ1", "2627") == []


@pytest.mark.parametrize("div", FDCO_DIVS)
def test_football_data_exactamente_igual(div):
    """Divisiones de football-data: una tarjeta vacía sigue descartando el partido entero; con datos
    completos la fila es la de siempre (sin cards_missing, tarjetas = amarillas + rojas)."""
    for col in ("HY", "AY", "HR", "AR"):
        assert fd.team_rows_from_csv_row(_row(**{col: ""}), div, "2627") == []
    rng = random.Random(div)
    for _ in range(50):
        vals = {c: rng.randint(0, 9) for c in ("HY", "AY", "HR", "AR")}
        home, away = fd.team_rows_from_csv_row(_row(hy=vals["HY"], ay=vals["AY"], hr=vals["HR"], ar=vals["AR"]),
                                               div, "2627")
        assert "cards_missing" not in home and "cards_missing" not in away
        assert home["cards_for"] == vals["HY"] + vals["HR"] and home["cards_against"] == vals["AY"] + vals["AR"]
        assert home["cards_total"] == away["cards_total"] == sum(vals.values())
        assert (home["yellows_for"], home["reds_against"]) == (vals["HY"], vals["AR"])
    # Foto de la fila (no cambia)
    home, _ = fd.team_rows_from_csv_row(_row(), "SP1", "2627")
    assert home == {
        "div": "SP1", "season": "2627", "match_date": "2026-11-02", "match_key": "2026-11-02_alpha_beta",
        "team": "Alpha", "team_slug": "alpha", "opponent": "Beta", "side": "home",
        "goals_for": 2, "goals_against": 1, "ht_goals_for": 1, "ht_goals_against": 0,
        "shots_for": 12, "shots_against": 9, "sot_for": 5, "sot_against": 4,
        "fouls_for": 11, "fouls_against": 13, "corners_for": 6, "corners_against": 3,
        "yellows_for": 2, "yellows_against": 3, "reds_for": 0, "reds_against": 1,
        "cards_for": 2, "cards_against": 4, "corners_total": 9, "cards_total": 6, "fouls_total": 24,
        "shots_total": 21, "sot_total": 9, "saves_derived": 3, "saves_source": "derivada",
        "own_goal_probable": False, "xg_for": None, "xg_against": None,
        "cards_convention": "second_yellow_counts_yellow_plus_red", "fouls_note": None}


def test_almacen_csv_vacio_llega_como_ausente():
    """Cargador → extra_league_csv (vacío en el CSV) → lectura: None, no 0."""
    raw = xl.csv_to_rows(xl.rows_to_csv([_row(hr="", ar="")]))
    assert raw[0]["HR"] == "" and raw[0]["HY"] == "2"
    home, _ = fd.team_rows_from_csv_row(raw[0], "NO1", "2627")
    assert home["cards_for"] is None and home["cards_missing"] and home["corners_for"] == 6


# ── Consumidores: el partido sale solo de las tarjetas ──────────────────────────

TEAMS = [f"Nord {i}" for i in range(6)]


def _csv_season(y0: int, seed: int) -> list[dict]:
    rng = random.Random(seed)
    out = []
    for i, (h, a) in enumerate((h, a) for h in TEAMS for a in TEAMS if h != a):
        d = date(y0, 8, 1) + timedelta(days=2 * i)
        out.append({"Date": d.strftime("%d/%m/%Y"), "HomeTeam": h, "AwayTeam": a,
                    **{k: rng.randint(0, 9) for k in xl.CSV_FIELDS[3:]}})
    return out


def _matches(raw_by_season: dict, div="DK1") -> list[dict]:
    rows = []
    for s, raw in raw_by_season.items():
        for r in raw:
            rows.extend(fd.team_rows_from_csv_row(r, div, s))
    return mp.matches_from_team_rows(rows)


def _three_histories():
    """full: todo con dato; gaps: 1 de cada 3 partidos sin tarjetas; dropped: esos partidos sin nada."""
    full = {"2526": _csv_season(2025, 1), "2627": _csv_season(2026, 2)}
    gaps, dropped = {}, {}
    for s, raw in full.items():
        gaps[s], dropped[s] = [], []
        for i, r in enumerate(raw):
            if i % 3 == 0:
                gaps[s].append({**r, "HY": "", "AY": "", **({"HR": ""} if i % 2 else {})})
            else:
                gaps[s].append(r)
                dropped[s].append(r)
    return _matches(full), _matches(gaps), _matches(dropped)


def test_mp_history_tarjetas_sin_los_partidos_ausentes_resto_igual():
    full, gaps, dropped = _three_histories()
    assert any(m["h"]["cards"] is None for m in gaps) and all(m["h"]["cards"] is not None for m in full)
    hf, hg, hd = (mp.History(x, prev_divs=["DK1"]) for x in (full, gaps, dropped))
    d = "2027-03-01"
    # Medias de la liga y frecuencias por línea: tarjetas = como si no existieran esos partidos
    assert hg.league_means("DK1", "2627", d)["cards"] == hd.league_means("DK1", "2627", d)["cards"]
    assert hg.league_means("DK1", "2627", d)["corners"] == hf.league_means("DK1", "2627", d)["corners"]
    for side in ("h", "a", None):
        assert (hg.league_line_rate("DK1", "2627", d, "cards", side, 4.5)
                == hd.league_line_rate("DK1", "2627", d, "cards", side, 4.5))
        assert (hg.league_line_rate("DK1", "2627", d, "fouls", side, 22.5)
                == hf.league_line_rate("DK1", "2627", d, "fouls", side, 22.5))
    # Ficha: el bloque de tarjetas = sin esos partidos; córners/faltas/tiros = con todos
    pg = mp.predict_match(hg, "DK1", "2627", d, TEAMS[0], TEAMS[1])
    pd = mp.predict_match(hd, "DK1", "2627", d, TEAMS[0], TEAMS[1])
    pf = mp.predict_match(hf, "DK1", "2627", d, TEAMS[0], TEAMS[1])
    assert pg["stats"]["cards"]["available"] and pg["stats"]["cards"] == pd["stats"]["cards"]
    for s in ("goals", "corners", "shots", "sot", "fouls"):
        assert pg["stats"][s] == pf["stats"][s]
    # Backtest de mp-v1 (si se usara con estas ligas): sin filas de tarjetas de esos partidos, el resto igual
    rows_g = mp.backtest_rows(hg, ["2627"], divs=["DK1"])
    rows_f = mp.backtest_rows(hf, ["2627"], divs=["DK1"])
    no_cards = [r for r in rows_f if not r[2].startswith("cards")]
    assert [r for r in rows_g if not r[2].startswith("cards")] == no_cards
    missing_keys = {f"2627_DK1_{m['date']}_{m['home']}" for m in gaps if m["season"] == "2627" and m["h"]["cards"] is None}
    assert missing_keys and not any(r[7] in missing_keys for r in rows_g if r[2].startswith("cards"))


def test_mp_e1_fuerza_en_liga_tarjetas_sin_ausentes_y_todas_ausentes_va_a_otra():
    full, gaps, dropped = _three_histories()
    engines = {}
    for name, ms in (("full", full), ("gaps", gaps), ("dropped", dropped)):
        hist = mp.History(ms, prev_divs=mu.LEAGUE_DIVS)
        engines[name] = mu.Engine(hist, mu.team_divs_all(hist))
    d = "2027-03-01"
    sg, sd, sf = (engines[n].side(TEAMS[2], "2627", d) for n in ("gaps", "dropped", "full"))
    assert sg["att"]["cards"] == sd["att"]["cards"] and sg["def"]["cards"] == sd["def"]["cards"]
    assert sg["league"]["cards"] == "DK1"
    for s in ("corners", "fouls", "shots"):
        assert sg["att"][s] == sf["att"][s] and sg["league"][s] == "DK1"
    assert sg["n_eff"] == sf["n_eff"]                 # el partido sigue contando para "con datos"
    # Ninguna tarjeta con dato en la liga: tarjetas a la referencia (OTRA), el resto con su liga
    none_cards = {s: [{**r, "HY": "", "AY": ""} for r in raw]
                  for s, raw in {"2526": _csv_season(2025, 1), "2627": _csv_season(2026, 2)}.items()}
    hist = mp.History(_matches(none_cards), prev_divs=mu.LEAGUE_DIVS)
    side = mu.Engine(hist, mu.team_divs_all(hist)).side(TEAMS[2], "2627", d)
    assert side["has_data"] and side["league"]["cards"] == mu.OTHER and side["att"]["cards"] == 1.0
    assert side["league"]["corners"] == "DK1"


def test_load_history_extra_con_tarjetas_vacias(monkeypatch):
    async def fake_fetch(client, div, season):
        return []

    async def no_sleep(_):
        return None
    monkeypatch.setattr(fd, "fetch_csv_rows", fake_fetch)
    monkeypatch.setattr(ul.asyncio, "sleep", no_sleep)
    raw = _csv_season(2026, 3)
    raw[0] = {**raw[0], "HR": "", "AR": ""}
    store = {("DK1", "2627"): xl.csv_to_rows(xl.rows_to_csv(raw))}
    info: dict = {}
    matches, _ = asyncio.run(ul.load_history("2627", client=object(), extra=info,
                                             load_extra=lambda d, s: store.get((d, s))))
    assert info["partidos"] == len(raw) == len(matches)               # ningún partido se pierde
    first = next(m for m in matches if m["date"] == "2026-08-01")
    assert first["h"]["cards"] is None and first["a"]["cards"] is None and first["h"]["corners"] is not None
    assert sum(m["h"]["cards"] is None for m in matches) == 1
    # La misma liga como RO1 (Sofascore sin verificar): ninguna tarjeta, el resto igual
    store = {("RO1", "2627"): store[("DK1", "2627")]}
    matches, _ = asyncio.run(ul.load_history("2627", client=object(), extra={},
                                             load_extra=lambda d, s: store.get((d, s))))
    assert len(matches) == len(raw) and all(m["h"]["cards"] is None and m["a"]["cards"] is None for m in matches)
    assert all(m["h"]["corners"] is not None for m in matches)


# ── Ligas de Sofascore sin verificar (CARDS_UNVERIFIED_DIVS): tarjetas nunca ───────

def test_conjunto_sin_verificar():
    assert xl.CARDS_UNVERIFIED_DIVS == {"RO1", "RS1", "CZ1", "AL1", "BG1", "SW1"}
    assert xl.CARDS_UNVERIFIED_DIVS <= set(xl.EXTRA_DIVS)
    assert not xl.CARDS_UNVERIFIED_DIVS & {"DK1", "NO1", *FDCO_DIVS}


@pytest.mark.parametrize("div", sorted(xl.CARDS_UNVERIFIED_DIVS))
def test_sin_verificar_tarjetas_siempre_ausentes(div):
    """Aunque el CSV traiga números (también 0 explícitos), tarjetas = None y cards_missing; el resto
    de estadísticas exactamente igual que en DK1."""
    for kw in ({}, {"hy": 0, "ay": 0, "hr": 0, "ar": 0}, {"hr": "", "ar": ""}, {"hy": "", "ay": "", "hr": "", "ar": ""}):
        rows = fd.team_rows_from_csv_row(_row(**kw), div, "2627")
        ref = fd.team_rows_from_csv_row(_row(**kw), "DK1", "2627")
        assert len(rows) == 2
        for r, d in zip(rows, ref):
            assert all(r[k] is None for k in CARD_KEYS) and r["cards_missing"] is True
            assert {k: v for k, v in r.items() if k not in (*CARD_KEYS, "div", "cards_missing")} == \
                   {k: v for k, v in d.items() if k not in (*CARD_KEYS, "div", "cards_missing")}
    # Si falta otra estadística, se descarta como antes
    assert fd.team_rows_from_csv_row(_row(HC=""), div, "2627") == []


@pytest.mark.parametrize("div", ("DK1", "NO1"))
def test_espn_con_tarjetas_sin_cambios(div):
    home, away = fd.team_rows_from_csv_row(_row(), div, "2627")
    assert "cards_missing" not in home and (home["cards_for"], home["cards_against"], away["cards_total"]) == (2, 4, 6)
    home, _ = fd.team_rows_from_csv_row(_row(hy=0, ay=0, hr=0, ar=0), div, "2627")
    assert home["cards_total"] == 0 and "cards_missing" not in home
