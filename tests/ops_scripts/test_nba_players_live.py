"""nba_players_live: sección y píldora por ficha con historial inventado (sin red ni Firestore)."""
import sys
from collections import Counter
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ops"))
sys.path.insert(0, str(ROOT / "services" / "sports-agent"))
sys.path.insert(0, str(ROOT / "services" / "sports-agent" / "tests"))
sys.path.insert(0, str(ROOT))
import nba_players_live as live  # noqa: E402
from test_nba_player_preview import _season  # noqa: E402

LABELS = {mk: "ventaja medida" for mk in live.npp.MARKETS}


def _fichas():
    return [("NBA_N2026_1", {"league": "NBA", "season": "N2026", "home_code": "T0", "away_code": "T1",
                             "home_team": "Cero", "away_team": "Uno", "kickoff_utc": "2026-12-11T00:30:00+00:00"}),
            ("NBA_N2026_2", {"league": "NBA", "season": "N2026", "home_code": "T0", "away_code": "XX",
                             "home_team": "Cero", "away_team": "Nadie", "kickoff_utc": "2026-12-11T00:30:00+00:00"})]


def test_secciones_y_lesionados():
    recs = _season(season="N2025", rounds=12, start=date(2025, 10, 21)) + \
        _season(seed=5, season="N2026", rounds=12, start=date(2026, 10, 20))
    counts = Counter()
    out = live.compute_sections(recs, _fichas(), {}, LABELS, {"00": "fuera", "01": "duda"}, counts)
    sec, pill = out["NBA_N2026_1"]
    names = [p["name"] for p in sec["home"]]
    assert "00" not in names and len(sec["home"]) == 5 and len(sec["away"]) == 5
    assert next(p for p in sec["home"] if p["name"] == "01")["doubt"] is True
    assert all(set(p["stats"]) == set(live.npp.MARKETS) for p in sec["home"])
    assert all(v["edge"] for p in sec["home"] for v in p["stats"].values())
    assert pill is None or (pill["player"] != "01" and 0.60 <= pill["p"] <= 0.90)
    assert "NBA_N2026_2" not in out and counts["equipo sin id en la caché"] == 1


def test_sin_etiquetas_no_hay_pildora_ni_estrella():
    recs = _season(season="N2026", rounds=8, start=date(2026, 10, 20))
    out = live.compute_sections(recs, _fichas()[:1], {}, {}, {}, Counter())
    sec, pill = out["NBA_N2026_1"]
    # 17-dic (2661782): la píldora sale de cualquier mercado y la ⭐ («edge») es solo una marca: sin
    # etiquetas puede haber píldora, pero nunca con ⭐.
    assert not any(v["edge"] for p in sec["home"] for v in p["stats"].values())
    assert pill is None or not pill.get("edge")
