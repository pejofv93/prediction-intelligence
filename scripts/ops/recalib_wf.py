"""Recalibración walk-forward de las probabilidades de los backtests (24-dic, pedido del usuario: medir
ANTES de aplicar nada). Módulo puro, sin red ni Firestore.

Entrada: las filas de los backtests (misma forma en mp-v1, bp-v1 y np-v1):
  (temporada, liga, mercado, línea, y(0/1), p_ref, p_modelo, partido)
en orden cronológico dentro de cada grupo (los backtests ya van así: por día o jornada).

Método (Platt en el logit, 2 parámetros por grupo): p' = σ(a + b·logit(p)).
Walk-forward: las filas de cada grupo se parten en BLOCKS trozos seguidos; el trozo i se recalibra con
lo ajustado SOLO en los trozos anteriores (si hay al menos MIN_TRAIN filas; si no, se deja igual). El
primer trozo solo entrena y no se cuenta: "antes" y "después" se comparan en las MISMAS filas.
La propuesta final (lo que se aplicaría en las fichas) es el ajuste con todas las filas del grupo.
"""
import math
from collections import defaultdict

BLOCKS = 10
MIN_TRAIN = 300
EPS = 1e-4
BINS = ((0.0, 0.2), (0.2, 0.4), (0.4, 0.6), (0.6, 0.7), (0.7, 0.8), (0.8, 0.9), (0.9, 1.0001))


def logit(p: float) -> float:
    p = min(1 - EPS, max(EPS, p))
    return math.log(p / (1 - p))


def sigmoid(x: float) -> float:
    if x >= 0:
        return 1 / (1 + math.exp(-x))
    e = math.exp(x)
    return e / (1 + e)


def platt_fit(ps, ys, ridge: float = 1e-3, iters: int = 50) -> tuple[float, float]:
    """(a, b) de y ~ σ(a + b·logit(p)) por Newton (máxima verosimilitud con un poco de ridge hacia
    la identidad a=0, b=1). Sin datos: identidad."""
    xs = [logit(p) for p in ps]
    a, b = 0.0, 1.0
    if not xs:
        return a, b
    for _ in range(iters):
        ga = gb = haa = hab = hbb = 0.0
        for x, y in zip(xs, ys):
            q = sigmoid(a + b * x)
            r = q - y
            w = q * (1 - q)
            ga += r
            gb += r * x
            haa += w
            hab += w * x
            hbb += w * x * x
        ga += ridge * a
        gb += ridge * (b - 1)
        haa += ridge
        hbb += ridge
        det = haa * hbb - hab * hab
        if det <= 1e-12:
            break
        da = (hbb * ga - hab * gb) / det
        db = (haa * gb - hab * ga) / det
        a, b = a - da, b - db
        if abs(da) < 1e-9 and abs(db) < 1e-9:
            break
    return a, b


def apply(p: float, ab: tuple[float, float]) -> float:
    return sigmoid(ab[0] + ab[1] * logit(p))


# Corrección solo de un tramo (24-dic, pedido del usuario para las mitades: 0,6-0,7 previsto 64 % → real
# 61-62 %, que Platt no arregla). p' = p − d·w(p): w = 1 dentro de [BAND_LO, BAND_HI], baja en línea recta a
# 0 en RAMP por cada lado (sin saltos ni cambios de orden: |d| < RAMP). d = media de (p − y) de las filas
# de entrenamiento con p en [BAND_LO, BAND_HI); con menos de MIN_BAND filas, d = 0.
BAND_LO, BAND_HI, RAMP = 0.60, 0.70, 0.05
MIN_BAND = 200
MAX_D = 0.045


def band_fit(ps, ys) -> tuple[float, int]:
    xs = [(p, y) for p, y in zip(ps, ys) if BAND_LO <= p < BAND_HI]
    if len(xs) < MIN_BAND:
        return 0.0, len(xs)
    d = sum(p - y for p, y in xs) / len(xs)
    return max(-MAX_D, min(MAX_D, d)), len(xs)


def band_apply(p: float, dn: tuple[float, int]) -> float:
    d = dn[0]
    if BAND_LO <= p <= BAND_HI:
        w = 1.0
    elif BAND_LO - RAMP < p < BAND_LO:
        w = (p - (BAND_LO - RAMP)) / RAMP
    elif BAND_HI < p < BAND_HI + RAMP:
        w = ((BAND_HI + RAMP) - p) / RAMP
    else:
        w = 0.0
    return p - d * w


def fmt_platt(v) -> str:
    return f"a={v[0]:+.3f} b={v[1]:.3f} (n={v[2]})"


def fmt_band(v) -> str:
    return f"d={v[0]:+.3f} (filas en el tramo {v[1]}, total {v[2]})"


def walk_forward(rows: list[tuple], key, blocks: int = BLOCKS, min_train: int = MIN_TRAIN,
                 fit=platt_fit, app=apply) -> list[tuple]:
    """[(grupo, fila, p_antes, p_después)] de las filas evaluadas (todas menos el primer trozo de cada
    grupo). key(fila) → grupo. Orden de las filas = orden temporal dentro del grupo."""
    groups: dict = defaultdict(list)
    for r in rows:
        groups[key(r)].append(r)
    out = []
    for g, rs in groups.items():
        n = len(rs)
        cuts = [round(i * n / blocks) for i in range(blocks + 1)]
        for i in range(1, blocks):
            lo, hi = cuts[i], cuts[i + 1]
            if lo >= hi:
                continue
            train = rs[:lo]
            ab = fit([r[6] for r in train], [r[4] for r in train]) if len(train) >= min_train else None
            for r in rs[lo:hi]:
                out.append((g, r, r[6], r[6] if ab is None else app(r[6], ab)))
    return out


def final_params(rows: list[tuple], key, min_train: int = MIN_TRAIN, fit=platt_fit) -> dict:
    """{grupo: (a, b, n)} ajustado con todas las filas (lo que se aplicaría); None si hay pocas."""
    groups: dict = defaultdict(list)
    for r in rows:
        groups[key(r)].append(r)
    return {g: (fit([r[6] for r in rs], [r[4] for r in rs]) + (len(rs),)) if len(rs) >= min_train else None
            for g, rs in groups.items()}


def _brier(ps, ys) -> float:
    return sum((p - y) ** 2 for p, y in zip(ps, ys)) / len(ps) if ps else float("nan")


def summary(evals: list[tuple]) -> dict:
    """{grupo: {...}} con n, P media antes/después, acierto real, Brier antes/después/liga y el tramo
    de píldoras (P antes entre 0,60 y 0,90): n, P media antes, después y real."""
    by: dict = defaultdict(list)
    for g, r, pb, pa in evals:
        by[g].append((r, pb, pa))
    out = {}
    for g, xs in sorted(by.items(), key=lambda kv: str(kv[0])):
        ys = [r[4] for r, _, _ in xs]
        pb = [b for _, b, _ in xs]
        pa = [a for _, _, a in xs]
        pr = [(r[5], r[4]) for r, _, _ in xs if r[5] is not None]
        pill = [(b, a, r[4]) for r, b, a in xs if 0.60 <= b <= 0.90]
        out[g] = {"n": len(xs), "p_before": sum(pb) / len(pb), "p_after": sum(pa) / len(pa),
                  "real": sum(ys) / len(ys), "brier_before": _brier(pb, ys), "brier_after": _brier(pa, ys),
                  "brier_ref": _brier([p for p, _ in pr], [y for _, y in pr]) if pr else None,
                  "pill_n": len(pill),
                  "pill_before": sum(b for b, _, _ in pill) / len(pill) if pill else None,
                  "pill_after": sum(a for _, a, _ in pill) / len(pill) if pill else None,
                  "pill_real": sum(y for _, _, y in pill) / len(pill) if pill else None}
    return out


def bins_table(evals: list[tuple], which: str = "before") -> dict:
    """{(grupo, tramo): (n, P media, real)} por tramos de P (antes o después)."""
    acc: dict = defaultdict(lambda: [0, 0.0, 0])
    for g, r, pb, pa in evals:
        p = pb if which == "before" else pa
        for lo, hi in BINS:
            if lo <= p < hi:
                a = acc[(g, f"{lo:.1f}-{min(hi, 1.0):.1f}")]
                a[0] += 1
                a[1] += p
                a[2] += r[4]
                break
    return {k: (n, s / n, y / n) for k, (n, s, y) in acc.items()}


def report(title: str, evals: list[tuple], params: dict, fmt=fmt_platt,
           formula: str = "p' = σ(a + b·logit p)", first_bin: int = 3) -> list[str]:
    """Líneas de texto: tabla antes/después por grupo, tramos 0,6-0,9 y parámetros propuestos."""
    pct = lambda v: "   —" if v is None else f"{100 * v:4.0f}%"  # noqa: E731
    lines = [f"\n== {title}",
             "   grupo                          n  P antes  P desp.  real | Brier antes  desp.   liga"
             " | píldoras n  antes  desp.  real"]
    for g, s in summary(evals).items():
        ref = "    —" if s["brier_ref"] is None else f"{s['brier_ref']:.4f}"
        lines.append(f"   {str(g):28s} {s['n']:6d}  {pct(s['p_before'])}  {pct(s['p_after'])}  {pct(s['real'])}"
                     f" |    {s['brier_before']:.4f} {s['brier_after']:.4f} {ref}"
                     f" | {s['pill_n']:9d}  {pct(s['pill_before'])}  {pct(s['pill_after'])}  {pct(s['pill_real'])}")
    before, after = bins_table(evals, "before"), bins_table(evals, "after")
    lines.append(f"   tramos (P antes → real | P después → real), desde {BINS[first_bin][0]:.1f}:")
    for g in sorted({k[0] for k in before} | {k[0] for k in after}, key=str):
        cells = []
        for lo, hi in BINS[first_bin:]:
            t = f"{lo:.1f}-{min(hi, 1.0):.1f}"
            b, a = before.get((g, t)), after.get((g, t))
            cb = f"{b[0]} {100 * b[1]:.0f}→{100 * b[2]:.0f}" if b else "—"
            ca = f"{a[0]} {100 * a[1]:.0f}→{100 * a[2]:.0f}" if a else "—"
            cells.append(f"{t}: {cb} | {ca}")
        lines.append(f"   {str(g):28s} " + " · ".join(cells))
    lines.append(f"   parámetros propuestos (todas las filas): {formula}")
    for g, v in sorted(params.items(), key=lambda kv: str(kv[0])):
        lines.append(f"   {str(g):28s} " + ("pocas filas: sin cambio" if v is None
                                              else fmt(v)))
    return lines
