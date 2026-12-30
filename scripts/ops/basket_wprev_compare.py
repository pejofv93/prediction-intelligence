"""SOLO LECTURA (30-dic): tabla de antes y después de dar peso 0,25 a la temporada anterior SOLO en
puntos y triples de la Euroliga (basket_preview.W_PREV_STAT), con el backtest de siempre
(scripts/ops/basket_backtest.compute: mismas líneas, temporadas y referencias; etiquetas ⭐ incluidas).
Lee eur_games una vez (~1.250 lecturas). No escribe nada.
Log: solo agregados (mercado, Brier, diferencia frente a las medias [IC95], etiqueta, P media y real)."""
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "services", "sports-agent"))
sys.path.insert(0, os.path.join(ROOT, "scripts", "ops"))
sys.path.insert(0, ROOT)

from analyzers import basket_preview as bp  # noqa: E402
import basket_backtest as bb  # noqa: E402

LEAGUE = "EUR"
AFTER = {"pts": 0.25, "fg3m": 0.25}


def _run(games: list[dict], wprev: dict) -> dict:
    old = bp.W_PREV_STAT
    bp.W_PREV_STAT = {LEAGUE: dict(wprev)} if wprev else {}
    try:
        return bb.compute(games, LEAGUE)
    finally:
        bp.W_PREV_STAT = old


def table(before: dict, after: dict) -> list[str]:
    out = ["mercado      ref     Brier antes  después · dif. frente a la ref. antes → después [IC95] · etiqueta antes → después"]
    for key, ref in (("vs_liga", "liga"), ("vs_equipo", "equipo")):
        mb, ma = before["metrics"][key], after["metrics"][key]
        for mk in sorted(mb):
            b, a = mb[mk], ma.get(mk)
            if a is None:
                continue
            ci = lambda v: ("—" if v["ci_lo"] is None else f"[{v['ci_lo']:+.4f}, {v['ci_hi']:+.4f}]")  # noqa: E731
            out.append(f"{mk:11} {ref:7} {b['brier_model']:.4f}  {a['brier_model']:.4f} · "
                       f"{b['delta']:+.4f} {ci(b)} → {a['delta']:+.4f} {ci(a)} · {b['ci_label']} → {a['ci_label']}")
    out.append("\nEtiquetas finales (las que usan las fichas): antes → después")
    for mk in sorted(before["labels"]):
        mark = lambda lab: "⭐" if lab == bp.LABEL_EDGE else "·"  # noqa: E731
        out.append(f"  {mk:11} {mark(before['labels'][mk])} → {mark(after['labels'].get(mk))}")
    return out


def calib(out: dict, mk: str) -> str:
    r = [x for x in out["rows"]["vs_liga"] if x[2] == mk]
    if not r:
        return "—"
    return f"P {sum(x[6] for x in r) / len(r):.1%} → real {sum(x[4] for x in r) / len(r):.1%} (n {len(r)})"


def main() -> int:
    docs = bb.load_docs(LEAGUE)
    games, _ = bb.filter_phases(bp.games_from_docs(docs, LEAGUE), LEAGUE, "regular")
    print(f"Lecturas de Firestore (aprox.): {len(docs)} · partidos {len(games)}")
    before, after = _run(games, {}), _run(games, AFTER)
    print(f"\nEuroliga · temporada anterior a 0,25 solo en {sorted(AFTER)} (el resto, 0,5)\n")
    for line in table(before, after):
        print(line)
    print("\nCalibración (frente a la liga, todas las líneas): antes → después")
    for mk in ("pts_team", "pts_total", "fg3m_team", "fg3m_total"):
        print(f"  {mk:11} {calib(before, mk)} → {calib(after, mk)}")
    print("\nSin escribir nada (solo lectura).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
