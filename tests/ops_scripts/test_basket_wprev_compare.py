"""basket_wprev_compare: antes (W_PREV_STAT vacío) y después (puntos y triples a 0,25) con el backtest de
siempre, sobre una liga inventada (sin Firestore)."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ops"))
sys.path.insert(0, str(ROOT / "services" / "sports-agent"))
sys.path.insert(0, str(ROOT / "services" / "sports-agent" / "tests"))
sys.path.insert(0, str(ROOT))
import basket_wprev_compare as wc  # noqa: E402
from test_basket_preview import _league  # noqa: E402


def test_tabla_antes_y_despues():
    games = _league(seasons=("E2023", "E2024", "E2025"))
    before, after = wc._run(games, {}), wc._run(games, wc.AFTER)
    assert wc.bp.W_PREV_STAT == {}                                   # se restaura
    rb = {k: v["brier_model"] for k, v in before["metrics"]["vs_liga"].items()}
    ra = {k: v["brier_model"] for k, v in after["metrics"]["vs_liga"].items()}
    assert rb["reb_total"] == ra["reb_total"] and rb["ast_team"] == ra["ast_team"]
    assert rb["pts_total"] != ra["pts_total"]
    text = "\n".join(wc.table(before, after)) + wc.calib(before, "pts_total")
    assert "pts_total" in text and "Etiquetas finales" in text and "T0" not in text
