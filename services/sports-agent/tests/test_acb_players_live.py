"""Fichas de la ACB con jugadores (np-v1): mapa de equipos Sofascore (historial) ↔ Highlightly
(fichas) por nombre y sección calculada con la caché, sin pedir nada a allsportsapi2."""
import importlib.util
import os
import random
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest

from analyzers import nba_player_preview as npp

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
_spec = importlib.util.spec_from_file_location("nba_players_live",
                                               os.path.join(_ROOT, "scripts", "ops", "nba_players_live.py"))
lv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lv)

# Nombres de la ACB como pueden venir en cada fuente (con y sin patrocinador, con y sin tildes).
PAIRS = [
    ("Real Madrid", "Real Madrid Baloncesto"), ("FC Barcelona", "Barça"), ("Valencia Basket", "Valencia"),
    ("Unicaja", "Unicaja Málaga"), ("Baskonia", "Kosner Baskonia Vitoria-Gasteiz"), ("UCAM Murcia", "UCAM Murcia CB"),
    ("Dreamland Gran Canaria", "CB Gran Canaria"), ("La Laguna Tenerife", "Lenovo Tenerife"),
    ("Joventut Badalona", "Club Joventut Badalona"), ("BAXI Manresa", "Bàsquet Manresa"),
    ("Surne Bilbao Basket", "Bilbao Basket"), ("Casademont Zaragoza", "Basket Zaragoza"),
    ("Bàsquet Girona", "Girona"), ("Río Breogán", "CB Breogan"), ("Covirán Granada", "Fundación CB Granada"),
    ("Hiopos Lleida", "Força Lleida"), ("MoraBanc Andorra", "BC Andorra"),
    ("Recoletas Salud San Pablo Burgos", "San Pablo Burgos"), ("Leyma Coruña", "Basquet Coruna"),
]


def test_mapa_de_equipos_por_nombre():
    for sofa, hl in PAIRS:
        assert npp.acb_team_key(sofa) == npp.acb_team_key(hl) != "", (sofa, hl)
    keys = [npp.acb_team_key(a) for a, _ in PAIRS]
    assert len(set(keys)) == len(keys)                    # ningún club se confunde con otro
    assert npp.acb_team_key("Gran Canaria") != npp.acb_team_key("CB Canarias")
    assert npp.acb_team_key("CB Canarias") == npp.acb_team_key("La Laguna Tenerife")
    assert npp.acb_team_key("Movistar Estudiantes") != npp.acb_team_key("Real Madrid")
    assert npp.acb_team_key("Club Inventado") == "club inventado" and npp.acb_team_key(None) == ""


def _records():
    rng = random.Random(3)
    teams = {"2817": "Real Madrid", "2818": "FC Barcelona", "2819": "Dreamland Gran Canaria", "2820": "Valencia Basket"}
    tids = list(teams)
    out, day = [], datetime(2026, 9, 27)
    for r in range(10):
        for h, a in ((tids[r % 4], tids[(r + 1) % 4]), (tids[(r + 2) % 4], tids[(r + 3) % 4])):
            g = {"gid": f"{r}{h}{a}", "season": "A2026", "date": day.strftime("%Y-%m-%d"), "stype": 2}
            for side, t in (("home", h), ("away", a)):
                g[side] = {"tid": t, "code": t, "name": teams[t], "players": [
                    {"pid": f"{t}{k}", "name": f"J{t}{k}", "pos": "GFC"[k % 3], "start": k < 5, "min": 30 - 3 * k,
                     "pts": rng.randint(5, 20), "reb": rng.randint(0, 8), "ast": rng.randint(0, 6),
                     "fg3m": rng.randint(0, 3)} for k in range(7)]}
            out.append(g)
        day += timedelta(days=7)
    return out


def test_seccion_acb_une_equipos_por_nombre():
    recs = _records()
    fichas = [("f1", {"league": "ACB", "season": "A2026", "kickoff_utc": "2026-12-20T18:00:00+00:00",
                      "home_code": "hl-111", "away_code": "hl-222", "home_team": "Real Madrid Baloncesto",
                      "away_team": "Gran Canaria"}),
              ("f2", {"league": "ACB", "season": "A2026", "kickoff_utc": "2026-12-20T18:00:00+00:00",
                      "home_code": "hl-333", "away_code": "hl-111", "home_team": "Club Inventado",
                      "away_team": "Real Madrid"})]
    c = Counter()
    out = lv.compute_sections(recs, fichas, {}, {}, {}, c)
    sec, _ = out["f1"]
    assert sec and sec["home"] and sec["away"]
    assert "f2" not in out and c["equipo sin id en la caché"] == 1


def test_temporada_y_carga_sin_peticiones(tmp_path, monkeypatch):
    now = datetime(2026, 12, 19, 16, tzinfo=timezone.utc)
    assert lv.cur_season("ACB", now) == "A2026"
    monkeypatch.setattr(lv.nb, "fill_season", lambda *a, **k: pytest.fail("no debe pedir nada"))
    monkeypatch.setattr(lv.nb, "fill_season_eur", lambda *a, **k: pytest.fail("no debe pedir nada"))
    assert lv.nb.fill("ACB", str(tmp_path), "A2026", 0.0, Counter()) == {}
