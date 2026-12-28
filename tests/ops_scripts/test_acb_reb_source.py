"""acb_reb_source: solo agregados, con docs inventados (sin Firestore)."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ops"))
import acb_reb_source as ar  # noqa: E402


def _doc(season, date, reb, oreb, dreb, team=None, complete=True):
    raw = {"Total rebounds": reb, "Offensive rebounds": oreb, "Defensive rebounds": dreb}
    if team is not None:
        raw["Team rebounds"] = team
    side = {"reb": reb, "oreb": oreb, "dreb": dreb}
    return {"season": season, "date": date, "complete": complete, "raw_stats": {"home": raw, "away": raw},
            "home": side, "away": side, "home_team": "Equipo X"}


def test_agregados_y_diferencias():
    docs = [_doc("A2025", "2025-10-05", 34, 10, 22, team=2), _doc("A2026", "2026-10-05", 36, 10, 26),
            _doc("A2026", "2026-11-05", 30, 8, 22, complete=False)]
    text = "\n".join(ar.analyse(docs))
    assert "Total rebounds: 6" in text and "Team rebounds: 2" in text   # por lado (2 por partido)
    assert "+2: 2" in text and "+0: 2" in text
    assert "A2025: n 2 · reb 34.00 · of+def 32.00 · de equipo 2.00 (n 2)" in text
    assert "2026-11" not in text                      # incompleto: fuera de las medias
    assert "Equipo X" not in text
