"""SOLO LECTURA (28-dic): ¿mejora el modelo de baloncesto bp-v1 dando más peso a lo reciente?
Mismo backtest walk-forward que scripts/ops/basket_backtest.py (mismas líneas, mismas temporadas,
mismos partidos evaluados) con variantes:

  base           el modelo actual (temporada anterior entera con peso 0,5; sesgo = media de todos los
                 residuos de la temporada actual y la anterior)
  prev025        temporada anterior con peso 0,25
  decay90/60     peso de cada partido × 0,5^(días de antigüedad / 90 o 60), en la media de la liga y
                 en la del equipo (la actual sigue pesando el doble que la anterior a igual edad)
  resid150       sesgo y desviación con los últimos 150 residuos (no todos)
  decay90+resid150
  y, si la liga trae rondas que no son de fase regular (ACB: playoffs, copa), las mismas sin ellas
  (fuera del historial y de la evaluación; marca «_sinPO»).

Liga(s): env LIGAS (por defecto «ACB,EUR»). Coste: una lectura por documento de la liga
(ACB ~1.150, EUR ~1.300, NBA ~5.600). No escribe nada.
Log: solo agregados (mercado, Brier, diferencia con la base [IC95 por partido], P media y real de los
rebotes). Rondas: solo la etiqueta sin números y su recuento (nada de equipos ni partidos).
"""
import os
import random
import re
import sys
from collections import Counter, defaultdict

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "services", "sports-agent"))
sys.path.insert(0, os.path.join(ROOT, "scripts", "ops"))
sys.path.insert(0, ROOT)

from analyzers import basket_preview as bp  # noqa: E402
import basket_backtest as bb  # noqa: E402

VARIANTS = {
    "base": {},
    "prev025": {"w_prev": 0.25},
    "decay90": {"half_life": 90},
    "decay60": {"half_life": 60},
    "resid150": {"resid_last": 150},
    "decay90+resid150": {"half_life": 90, "resid_last": 150},
}


class CurW(float):
    """Peso de un partido de la temporada actual (n_current los cuenta)."""


def _days(a: str, b: str) -> int:
    from datetime import date
    return (date.fromisoformat(b[:10]) - date.fromisoformat(a[:10])).days


def make_history(games: list[dict], w_prev: float = bp.W_PREV, half_life: float = 0.0):
    class H(bp.History):
        def _wt(self, g, cur: bool, before: str) -> float:
            w = bp.W_CUR if cur else w_prev
            if half_life:
                w *= 0.5 ** (max(_days(g["date"], before), 0) / half_life)
            return CurW(w) if cur else w

        def _weighted(self, league, season, before):
            key = (league, season, before)
            if key not in self._w_cache:
                if len(self._w_cache) > 64:
                    self._w_cache.clear()
                cur = [(self._wt(g, True, before), g) for g in self.by_ls.get((league, season), [])
                       if g["date"] < before]
                prev = [(self._wt(g, False, before), g) for g in self.by_ls.get((league, bp.prev_season(season)), [])]
                self._w_cache[key] = cur + prev
            return self._w_cache[key]

        def team_games(self, league, team, season, before):
            side = lambda g: "h" if g["home"] == team else "a"  # noqa: E731
            out = [(self._wt(g, True, before), g, side(g))
                   for g in self.by_team.get((league, team, season), []) if g["date"] < before]
            out += [(self._wt(g, False, before), g, side(g))
                    for g in self.by_team.get((league, team, bp.prev_season(season)), [])]
            return out

        @staticmethod
        def n_current(tg):
            return sum(1 for w, *_ in tg if isinstance(w, CurW))

    h = H(games)
    h._w_cache = {}
    return h


def make_resid(last: int = 0):
    class R(bp.Residuals):
        def _vals(self, league, season, stat, scope):
            v = self._r.get((league, bp.prev_season(season), stat, scope), []) + \
                self._r.get((league, season, stat, scope), [])
            return v[-last:] if last else v
    return R()


def round_label(d: dict) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\d+", "#", str(d.get("round") or "-"))).strip().lower()


def is_regular(label: str) -> bool:
    return not any(k in label for k in ("play", "final", "quarter", "semi", "cup", "copa", "super"))


def lines_and_cut(games: list[dict], league: str):
    """Las líneas y el corte de evaluación de basket_backtest.compute (mismas reglas)."""
    warm, evals = bb.split_seasons(games)
    half = bp.LINES_FIRST_HALF.get(league)
    cut = bp.half_cutoff(games, league, half) if half in evals else None
    if cut:
        lines = bp.FIXED_LINES.get(league) or bp.fixed_lines(
            [g for g in games if g["season"] == half and g["date"] < cut])
        return evals, lines, {half: cut}
    return evals, bp.lines_for(league, [g for g in games if g["season"] == warm]), {}


def run_variant(games, league, evals, lines, eval_from, w_prev=bp.W_PREV, half_life=0.0, resid_last=0):
    hist = make_history(games, w_prev, half_life)
    return bp.backtest_rows(hist, league, evals, lines, resid=make_resid(resid_last), eval_from=eval_from)["vs_liga"]


def paired(base: list[tuple], var: list[tuple], reps: int = 1000, seed: int = 7):
    """{mercado: (n, Brier base, Brier variante, dif media, IC95 lo, hi)} con filas emparejadas por
    posición (mismo partido, mercado y línea) y bootstrap por partido."""
    if len(base) != len(var) or any(a[2:5] != b[2:5] or a[7] != b[7] for a, b in zip(base, var)):
        return None
    by_mk = defaultdict(lambda: defaultdict(list))
    for a, b in zip(base, var):
        by_mk[a[2]][a[7]].append(((b[6] - b[4]) ** 2 - (a[6] - a[4]) ** 2, (a[6] - a[4]) ** 2, (b[6] - b[4]) ** 2))
    out = {}
    rnd = random.Random(seed)
    for mk, by in by_mk.items():
        keys = list(by)
        allv = [x for v in by.values() for x in v]
        n = len(allv)
        d = sum(x[0] for x in allv) / n
        sims = []
        for _ in range(reps):
            pick = [x for _ in keys for x in by[rnd.choice(keys)]]
            sims.append(sum(x[0] for x in pick) / len(pick))
        sims.sort()
        out[mk] = (n, sum(x[1] for x in allv) / n, sum(x[2] for x in allv) / n, d,
                   sims[int(0.025 * reps)], sims[int(0.975 * reps) - 1])
    return out


def calib(rows: list[tuple], mk: str) -> str:
    r = [x for x in rows if x[2] == mk]
    if not r:
        return "—"
    return f"P {sum(x[6] for x in r) / len(r):.1%} → real {sum(x[4] for x in r) / len(r):.1%} (n {len(r)})"


def report_league(league: str, docs: list[dict]) -> list[str]:
    out = []
    labels = Counter(round_label(d) for d in docs)
    out.append(f"\n######## {league}: {len(docs)} documentos")
    out.append("Rondas (etiqueta sin números: documentos): " + str(dict(labels.most_common(12))))
    games_all = bp.games_from_docs(docs, league)
    games_all, _ = bb.filter_phases(games_all, league, "regular")
    key = lambda d: (str(d.get("date"))[:10], d.get("home_code"), d.get("away_code"))  # noqa: E731
    nonreg_ids = {key(d) for d in docs if not is_regular(round_label(d))}
    sets = [("", games_all)]
    games_reg = [g for g in games_all if (g["date"], g["home"], g["away"]) not in nonreg_ids]
    if league != "NBA" and len(games_reg) < len(games_all):
        sets.append(("_sinPO", games_reg))
        out.append(f"Partidos fuera de fase regular reconocidos por la ronda: {len(games_all) - len(games_reg)}")
    elif league != "NBA":
        out.append("Ninguna ronda reconocida como playoff/copa: no hay variante _sinPO")
    for tag, games in sets:
        evals, lines, eval_from = lines_and_cut(games, league)
        base = run_variant(games, league, evals, lines, eval_from)
        out.append(f"\n== {league}{tag}: {len(games)} partidos · evaluadas {evals} · líneas evaluadas {len(base)}")
        out.append(f"   rebotes base: total {calib(base, 'reb_total')} · equipo {calib(base, 'reb_team')}")
        if tag:
            ref = run_variant(games_all, league, *lines_and_cut(games_all, league))
            out.append(f"   (con playoffs, mismas reglas: total {calib(ref, 'reb_total')})")
        for name, kw in VARIANTS.items():
            if name == "base":
                continue
            var = run_variant(games, league, evals, lines, eval_from, **kw)
            pr = paired(base, var)
            out.append(f"\n   [{name}{tag}] rebotes: total {calib(var, 'reb_total')} · equipo {calib(var, 'reb_team')}")
            if pr is None:
                out.append("   (filas distintas de la base: sin comparación emparejada)")
                continue
            out.append("   mercado      n      Brier base  variante  dif [IC95 por partido]")
            for mk in sorted(pr):
                n, ba, bv, d, lo, hi = pr[mk]
                flag = " mejor" if hi < 0 else (" peor" if lo > 0 else "")
                out.append(f"   {mk:11}{n:6d}    {ba:.4f}    {bv:.4f}   {d:+.4f} [{lo:+.4f}, {hi:+.4f}]{flag}")
    return out


def main() -> int:
    leagues = [x.strip().upper() for x in (os.environ.get("LIGAS") or "ACB,EUR").split(",") if x.strip()]
    total = 0
    for lg in leagues:
        if lg not in bb.SOURCES:
            print(f"Liga desconocida: {lg}")
            return 1
        docs = bb.load_docs(lg)
        total += len(docs)
        for line in report_league(lg, docs):
            print(line)
    print(f"\nLecturas de Firestore (aprox.): {total}. Sin escribir nada (solo lectura).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
