"""Media de liga (_league_averages): solo docs frescos (filtro 45 días) y campo
ausente/None fuera del denominador de ese campo; un 0 explícito sí cuenta."""
from datetime import datetime, timedelta, timezone

import pytest

from analyzers import trend_finder as tf


def _iso(days_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


@pytest.fixture
def docs(monkeypatch):
    holder: list[dict] = []
    tf._LEAGUE_AVG_CACHE.clear()
    monkeypatch.setattr(tf, "_league_team_docs", lambda _league: holder)
    monkeypatch.setattr(tf, "_effective_threshold", lambda _m: 1.2)
    yield holder
    tf._LEAGUE_AVG_CACHE.clear()


def test_doc_caducado_no_entra_en_la_media(docs):
    docs += [
        {"updated_at": _iso(2), "home_corners": 6, "away_corners": 4},
        {"updated_at": _iso(200), "home_corners": 0, "away_corners": 0},  # fósil de abril
        {"home_corners": 0, "away_corners": 0},  # sin fecha = no confiable
    ]
    avg = tf._league_averages("PD")
    assert avg["corners"] == 5.0
    assert avg["n_teams"] == 1


def test_campo_ausente_o_none_no_cuenta_como_cero(docs):
    docs += [
        {"updated_at": _iso(1), "home_shots": 14, "away_shots": 10, "home_fouls": 12, "away_fouls": 10},
        {"updated_at": _iso(1), "home_shots": None, "away_shots": 8, "home_fouls": 10, "away_fouls": 8},
        {"updated_at": _iso(1), "home_fouls": 0, "away_fouls": 0},  # 0 explícito sí cuenta
    ]
    avg = tf._league_averages("PD")
    assert avg["shots"] == 12.0  # solo el 1er doc
    assert avg["fouls"] == round((11 + 9 + 0) / 3, 2)
    assert "corners" not in avg  # ningún doc lo trae
    assert avg["n_teams"] == 3


def test_sin_docs_frescos_devuelve_vacio_y_no_hay_candidatos(docs):
    docs += [{"updated_at": _iso(60), "home_corners": 5, "away_corners": 5}]
    assert tf._league_averages("PD") == {}
    stats = {"home_matches": 10, "home_corners": 9.0}
    assert tf._rolling_candidates("Equipo", "home", "Rival", "PD", stats) == []


def test_campo_sin_datos_no_emite_ese_mercado_pero_si_los_demas(docs):
    docs += [{"updated_at": _iso(1), "home_corners": 5, "away_corners": 5}]
    stats = {"home_matches": 10, "home_corners": 9.0, "home_shots": 30.0}
    markets = {c["market"] for c in tf._rolling_candidates("Equipo", "home", "Rival", "PD", stats)}
    assert markets == {"corners"}
