"""basket_recency: la variante base reproduce el backtest del modelo; informe solo agregados."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ops"))
sys.path.insert(0, str(ROOT / "services" / "sports-agent"))
sys.path.insert(0, str(ROOT / "services" / "sports-agent" / "tests"))
sys.path.insert(0, str(ROOT))
import basket_recency as br  # noqa: E402
from test_basket_preview import _league  # noqa: E402


def _docs(games, playoff_last=0):
    out = []
    for i, g in enumerate(games):
        side = lambda s: {"pts": s["pts"], "reb": s["reb"], "ast": s["ast"], "fg3m": s["fg3m"],  # noqa: E731
                          "poss_est": s["poss"]}
        po = playoff_last and i >= len(games) - playoff_last
        out.append({"season": g["season"], "date": g["date"], "home_code": g["home"], "away_code": g["away"],
                    "round": "Playoffs - Final" if po else f"Regular Season - {g['group'].split('_')[-1]}",
                    "phase": "RS", "ot_periods": g["ot"], "home": side(g["h"]), "away": side(g["a"])})
    return out


def test_base_igual_al_modelo_y_variantes_emparejadas():
    games = _league(seasons=("E2023", "E2024", "E2025"))
    evals, lines, ef = br.lines_and_cut(games, "EUR")
    ref = br.bp.backtest_rows(br.bp.History(games), "EUR", evals, lines, eval_from=ef)["vs_liga"]
    base = br.run_variant(games, "EUR", evals, lines, ef)
    assert ref and base == ref
    same = br.paired(base, base)
    assert same and all(v[3] == 0 for v in same.values())
    dec = br.run_variant(games, "EUR", evals, lines, ef, half_life=60, resid_last=150)
    pr = br.paired(base, dec)
    assert pr and any(v[3] != 0 for v in pr.values())


def test_informe_con_playoffs_reconocidos():
    games = _league(seasons=("E2023", "E2024", "E2025"))
    text = "\n".join(br.report_league("EUR", _docs(games, playoff_last=20)))
    assert "playoffs - final" in text and "_sinPO" in text and "decay90+resid150" in text
    assert "T0" not in text and "T1" not in text                   # nada de equipos
    assert br.is_regular("regular season - #") and not br.is_regular("playoffs - final")
