"""SOLO LECTURA (28-dic): calibración del modelo de jugadores pp-v1 de fútbol con la regla actual de
lado ausente (a96eddd/db7611f, 18-dic: un lado sin el campo no entra en el historial) frente a la regla
anterior (el 0 que guarda el colector cuenta) SOLO en remates, fuera y faltas cometidas/recibidas.
«A puerta» va de control (misma regla en las dos).

Datos: la copia comprimida de hl_match_players que ya usan las fichas (match_previews_cache, temporadas
recientes 2025/26 y 2026/27): estado + trozos + lo cargado desde la última copia + un count(); unas
10-20 lecturas. NO guarda la copia (save=False) ni escribe nada.

Walk-forward por día con DOS historiales a la vez (regla actual y regla anterior), evaluados sobre los
MISMOS jugadores y partidos de 2026/27 (jugadores que cumplían «juega» en los dos, con muestra suficiente
en los dos) y con el resultado real solo de lados con dato (los ausentes no se gradúan, como en las
fichas). Líneas fijas del backtest. Separado antes / desde el 18-dic.

Log: solo agregados (mercado, n, P media, acierto, Brier, tramos). Nada de jugadores, equipos ni partidos.
"""
import math
import os
import random
import sys
from collections import defaultdict
from datetime import datetime, timezone

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "services", "sports-agent"))
sys.path.insert(0, ROOT)

from analyzers import player_preview as pp  # noqa: E402

TARGET = ("shots", "off", "fouls_c", "fouls_d")      # vuelven a la regla anterior
CONTROL = ("sot",)
MARKETS = {mk: v for mk, v in pp.ALL_MARKETS.items() if v[0] in TARGET + CONTROL}
EVAL_SEASON = "2627"
CUT = "2026-12-18"
BINS = ((0.0, 0.30), (0.30, 0.45), (0.45, 0.55), (0.55, 0.70), (0.70, 1.01))


def old_rule_games(docs: list[dict]) -> list[dict]:
    """games_from_docs con la regla anterior en TARGET (side_absent sin esas estadísticas)."""
    real = pp.side_absent

    def old(team, rival, stats=None):
        return real(team, rival, stats) - set(TARGET)
    pp.side_absent = old
    try:
        return pp.games_from_docs(docs, pp.ALL_STATS)
    finally:
        pp.side_absent = real


def compare(games_new: list[dict], games_old: list[dict]) -> list[tuple]:
    """Filas (periodo, mercado, línea, y, p_actual, p_anterior, partido)."""
    stats = tuple(dict.fromkeys(s for s, _ in MARKETS.values()))
    h_new, h_old = pp.History(stats=stats), pp.History(stats=stats)
    old_by_id = {g["match_id"]: g for g in games_old}
    by_day = defaultdict(list)
    for g in games_new:
        by_day[g["date"]].append(g)
    rows = []
    for day in sorted(by_day):
        for g in by_day[day]:
            if g["season"] != EVAL_SEASON:
                continue
            period = "desde 18-dic" if g["date"] >= CUT else "antes 18-dic"
            for side, opp in (("home", "away"), ("away", "home")):
                t, o = g[side], g[opp]
                played = {p["pid"]: p for p in t["players"]}
                for pid in h_new.candidates(t["team_id"]):
                    if pid not in played:
                        continue
                    a = h_new.predict(g["div"], g["season"], side, t["team_id"], o["team_id"], pid)
                    b = h_old.predict(g["div"], g["season"], side, t["team_id"], o["team_id"], pid)
                    if a is None or b is None or a["low_sample"] or b["low_sample"]:
                        continue
                    actual = played[pid]["st"]
                    for mk, (s, lines) in MARKETS.items():
                        sa, sb = a["stats"].get(s), b["stats"].get(s)
                        if sa is None or sb is None or actual.get(s) is None:
                            continue
                        for ln in lines:
                            rows.append((period, mk, ln, int(actual[s] > ln), pp.poisson_over(sa["lam"], ln),
                                         pp.poisson_over(sb["lam"], ln), g["match_id"]))
        for g in by_day[day]:
            h_new.update(g)
            h_old.update(old_by_id[g["match_id"]])
    return rows


def _ci_by_match(rows, f, reps=1000, seed=7) -> tuple[float, float, float]:
    """Media de f(fila) e IC95 por bootstrap de partidos."""
    by = defaultdict(list)
    for r in rows:
        by[r[6]].append(f(r))
    keys = list(by)
    if not keys:
        return 0.0, 0.0, 0.0
    tot = sum(sum(v) for v in by.values()) / sum(len(v) for v in by.values())
    rnd = random.Random(seed)
    sims = []
    for _ in range(reps):
        pick = [by[rnd.choice(keys)] for _ in keys]
        sims.append(sum(sum(v) for v in pick) / sum(len(v) for v in pick))
    sims.sort()
    return tot, sims[int(0.025 * reps)], sims[int(0.975 * reps) - 1]


def report(rows: list[tuple]) -> None:
    for period in ("antes 18-dic", "desde 18-dic"):
        sub = [r for r in rows if r[0] == period]
        print(f"\n== 2026/27 · {period}: {len(sub)} líneas · {len({r[6] for r in sub})} partidos")
        print("   mercado          n    P actual  P anterior  real  | Brier actual  anterior  "
              "anterior − actual [IC95 por partido]")
        for mk in MARKETS:
            g = [r for r in sub if r[1] == mk]
            if not g:
                continue
            n = len(g)
            pa, pb, y = (sum(r[4] for r in g) / n, sum(r[5] for r in g) / n, sum(r[3] for r in g) / n)
            ba = sum((r[4] - r[3]) ** 2 for r in g) / n
            bb = sum((r[5] - r[3]) ** 2 for r in g) / n
            d, lo, hi = _ci_by_match(g, lambda r: (r[5] - r[3]) ** 2 - (r[4] - r[3]) ** 2)
            tag = " (control)" if MARKETS[mk][0] in CONTROL else ""
            print(f"   {mk + tag:<24}{n:>6}   {pa:6.1%}    {pb:6.1%}   {y:6.1%} |  {ba:.4f}     {bb:.4f}   "
                  f"{d:+.4f} [{lo:+.4f}, {hi:+.4f}]")
        print("   tramos de P (P media → acierto), actual | anterior:")
        for mk in MARKETS:
            g = [r for r in sub if r[1] == mk]
            if not g:
                continue
            parts = []
            for lo_, hi_ in BINS:
                ca = [r for r in g if lo_ <= r[4] < hi_]
                cb = [r for r in g if lo_ <= r[5] < hi_]
                fa = (f"{len(ca)} {sum(r[4] for r in ca) / len(ca):.0%}→{sum(r[3] for r in ca) / len(ca):.0%}"
                      if ca else "—")
                fb = (f"{len(cb)} {sum(r[5] for r in cb) / len(cb):.0%}→{sum(r[3] for r in cb) / len(cb):.0%}"
                      if cb else "—")
                parts.append(f"{lo_:.2f}-{min(hi_, 1):.2f}: {fa} | {fb}")
            print(f"   {mk:<16}" + " · ".join(parts))


def main() -> int:
    from analyzers import match_preview_docs_cache as dc
    from analyzers import match_preview_players_ref as pr
    now = datetime.now(timezone.utc)
    cached, info = dc.load(pr.players_source(), now, save=False)
    print(f"Copia de hl_match_players: modo {info.get('modo')} · documentos {info.get('documentos')} · "
          f"lecturas de Firestore {info.get('leidos')} · motivo {info.get('motivo', '-')}")
    recent = {str(s) for s in pp.RECENT_SEASONS}
    docs = [dc.unproject_box(d) for d in cached.values()]
    cached.clear()
    docs = sorted((d for d in docs if str(d.get("season", "")) in recent),
                  key=lambda d: (str(d.get("date") or "")[:10], str(d.get("match_id"))))
    games_new = pp.games_from_docs(docs, pp.ALL_STATS)
    games_old = old_rule_games(docs)
    print(f"Partidos: {len(games_new)} (temporadas {sorted(recent)}; se evalúa {EVAL_SEASON}, "
          f"2025/26 de calentamiento)")
    absent = defaultdict(int)
    for g in games_new:
        if g["season"] == EVAL_SEASON:
            for side in ("home", "away"):
                for s in g[side].get("absent", ()):
                    absent[(s, "desde 18-dic" if g["date"] >= CUT else "antes 18-dic")] += 1
    print(f"Lados ausentes con la regla actual en {EVAL_SEASON} (estadística, periodo): {dict(sorted(absent.items()))}")
    rows = compare(games_new, games_old)
    report(rows)
    print("\nSin escribir nada (solo lectura).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
