"""Backtest de la penalización por posición en la tabla (5g-i, rival_position_better). SOLO LECTURA.

Qué mide: la misma réplica de Sports v1 (fútbol 1X2) dos veces, A SIN y B CON la penalización, y compara las
señales que salen: cuántas, acierto, Brier, ROI y CLV al cierre, por liga, por bloque de temporadas y en total.
La penalización solo toca la CONFIANZA del lado elegido (×0.80 si el rival va > 6 puestos por encima, ×0.90 si
> 3): no cambia probabilidad, edge ni EV. Una señal puede perderse (deja de pasar los umbrales de confianza:
🔥 > 0.80, ✅ > 0.70, 📊 > 0.65), bajar de nivel o cambiar de lado (si cae el lado de más EV, sale el otro).

Datos: NADA de Firestore ni de APIs con cuota. Solo los CSV públicos de football-data.co.uk (8 ligas de la
réplica, 2018/19 de calentamiento + 2019/20 a 2026/27: 72 descargas). La tabla de cada partido se RECONSTRUYE
con los resultados del propio CSV jugados ANTES del día del partido (standings de Firestore solo guarda la
tabla de hoy): puntos 3/1/0, orden puntos → diferencia de goles → goles a favor → nombre; los equipos de la
temporada salen del CSV entero (se conocen antes de empezar). Los flags de MOTIVATION_CHECK (descendido,
campeón, sin nada en juego, top-4 cómodo, zona de descenso) se calculan igual que save_standings y se aplican
en A y en B, como en producción.

Modelo (igual en A y B; aproximación, ver replica_fidelity): Poisson de producción (L-BFGS-B + L2, desde
16-nov) con los 20 últimos partidos de cada equipo; confianza = 1 − desviación de las señales del ensemble;
filtros de _eval_side que se pueden reproducir con el CSV (AWAY_ROAD_FORM, cuota visitante > 6, poisson bajo,
forma y Poisson bajos, forma del rival, racha, descanso, EDGE ≤ 0, umbrales por nivel, divergencia de
underdog) y los de partido (empate probable, divergencia extrema). Sin: xG de Sofascore, copas, movimiento de
cuotas, top-6 por nombre, contexto externo (Tavily), umbrales de liga de Firestore (solo LEAGUE_MIN_EDGE).
Cuota de la apuesta: media de casas de apertura (AvgH/AvgD/AvgA) o la máxima (CUOTA=maxima); cierre: media de
cierre sin margen (AvgCH/AvgCD/AvgCA), como el CLV de producción. CLV = cuota × p_cierre_justa − 1.

Log: solo agregados (recuentos y medias por liga y bloque). Nunca equipos ni partidos. No escribe nada.
Lo lanza el workflow manual sports-table-position-backtest.
"""
import csv
import io
import math
import os
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime
from itertools import groupby

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "services", "sports-agent"))
sys.path.insert(0, os.path.dirname(__file__))
os.environ.setdefault("GOOGLE_CLOUD_PROJECT", "sin-firestore")

import numpy as np  # noqa: E402

import v1_replica as vr  # noqa: E402
from analyzers import value_bet_engine as vbe  # noqa: E402
from collectors.stats_processor import calculate_home_away_split, detect_streak  # noqa: E402
from enrichers.poisson_model import fit_attack_defense  # noqa: E402
from shared.config import LEAGUE_MIN_EDGE, SPORTS_MIN_EDGE  # noqa: E402

WARMUP = ["1819"]
SEASONS = ["1920", "2021", "2122", "2223", "2324", "2425", "2526", "2627"]
# Mismos bloques que el backtest Sports v2 (15-nov): ajuste 2019/20-2022/23, evaluación 2023/24-2025/26, 2026/27.
BLOCKS = [("2019/20-2022/23", {"1920", "2021", "2122", "2223"}),
          ("2023/24-2025/26", {"2324", "2425", "2526"}),
          ("2026/27", {"2627"})]
LEAGUE_OF = {v: k for k, v in vr.V1_DIVS.items()}
CUOTA = (os.environ.get("CUOTA") or "media").strip().lower()
MIN_PLAYED_LATE = 5          # «jornada ≥ 5»: los dos equipos con ≥ 5 partidos de liga jugados esa temporada


# ── CSV ────────────────────────────────────────────────────────────────────────

def _f(r: dict, *keys) -> float | None:
    for k in keys:
        try:
            v = float(r.get(k) or "")
        except ValueError:
            continue
        if v > 1.0:
            return v
    return None


def parse_rows(text: str, div: str, season: str) -> list[dict]:
    """vr.parse_csv + cuotas de apertura (media y máxima) y de cierre (media)."""
    out = []
    for r in csv.DictReader(io.StringIO(text)):
        if not r.get("HomeTeam") or r.get("FTHG") in (None, ""):
            continue
        d = r.get("Date") or ""
        try:
            dt = datetime.strptime(d, "%d/%m/%Y" if len(d) == 10 else "%d/%m/%y")
        except ValueError:
            continue
        out.append({"div": div, "season": season, "date": dt.date().isoformat(), "time": r.get("Time") or "",
                    "home": r["HomeTeam"].strip(), "away": r["AwayTeam"].strip(),
                    "gh": int(r["FTHG"]), "ga": int(r["FTAG"]),
                    "avg": (_f(r, "AvgH", "BbAvH"), _f(r, "AvgD", "BbAvD"), _f(r, "AvgA", "BbAvA")),
                    "max": (_f(r, "MaxH", "BbMxH"), _f(r, "MaxD", "BbMxD"), _f(r, "MaxA", "BbMxA")),
                    "close": (_f(r, "AvgCH"), _f(r, "AvgCD"), _f(r, "AvgCA"))})
    return out


def download_rows() -> tuple[list[dict], int, int]:
    import httpx
    rows, failed, gets = [], 0, 0
    with httpx.Client(timeout=30, follow_redirects=True) as c:
        for div in vr.V1_DIVS.values():
            for s in WARMUP + SEASONS:
                gets += 1
                try:
                    r = c.get(vr.FDCO_URL.format(season=s, div=div))
                    if r.status_code != 200:
                        failed += 1
                        continue
                    rows += parse_rows(r.content.decode("latin-1"), div, s)
                except Exception:
                    failed += 1
                time.sleep(0.3)
    return rows, failed, gets


# ── Tabla reconstruida (sin mirar al futuro) ───────────────────────────────────

def _flags(table: list[tuple[str, int, int]], n: int) -> dict[str, dict]:
    """table = [(equipo, puntos, jugados)] ya ordenada. Mismos flags que firestore_writer.save_standings."""
    num_relegated = 3 if n >= 20 else 2
    europe_cutoff = 5
    total_rounds = (n - 1) * 2
    pts_by_pos = {i + 1: t[1] for i, t in enumerate(table)}
    safety_pos = n - num_relegated
    safety_points = pts_by_pos.get(safety_pos, 0)
    europe_edge = pts_by_pos.get(europe_cutoff + 1, pts_by_pos.get(europe_cutoff, 0))
    second = pts_by_pos.get(2, 0)
    out = {}
    for i, (team, pts, played) in enumerate(table):
        pos = i + 1
        remaining = max(0, total_rounds - played)
        champ = pos == 1 and (pts - second) > remaining * 3
        releg = pos > safety_pos and (safety_points - pts) > remaining * 3
        can_europe = pos <= europe_cutoff or (europe_edge - pts) <= remaining * 3
        can_releg = pos >= safety_pos or (pts - safety_points) <= remaining * 3
        out[team] = {"position": pos, "points": pts, "played": played,
                     "mathematically_champion": champ, "mathematically_relegated": releg,
                     "nothing_at_stake": not can_europe and not can_releg and not champ and not releg}
    return out


def build_tables(rows: list[dict]) -> dict[tuple, dict]:
    """{(div, temporada, fecha): {equipo: {position, points, played, flags…}}} con los partidos de esa liga y
    temporada jugados ANTES de la fecha (los del mismo día no cuentan)."""
    by_ds = defaultdict(list)
    for m in rows:
        by_ds[(m["div"], m["season"])].append(m)
    out = {}
    for (div, season), ms in by_ds.items():
        teams = sorted({t for m in ms for t in (m["home"], m["away"])})
        n = len(teams)
        acc = {t: {"pts": 0, "gf": 0, "ga": 0, "pl": 0} for t in teams}
        ms.sort(key=lambda m: m["date"])
        for day, group in groupby(ms, key=lambda m: m["date"]):
            order = sorted(teams, key=lambda t: (-acc[t]["pts"], -(acc[t]["gf"] - acc[t]["ga"]), -acc[t]["gf"], t))
            out[(div, season, day)] = _flags([(t, acc[t]["pts"], acc[t]["pl"]) for t in order], n)
            for m in group:
                h, a = acc[m["home"]], acc[m["away"]]
                h["gf"] += m["gh"]; h["ga"] += m["ga"]; h["pl"] += 1
                a["gf"] += m["ga"]; a["ga"] += m["gh"]; a["pl"] += 1
                if m["gh"] > m["ga"]:
                    h["pts"] += 3
                elif m["gh"] < m["ga"]:
                    a["pts"] += 3
                else:
                    h["pts"] += 1
                    a["pts"] += 1
    return out


def motivation_adj(table: dict, home: str, away: str) -> float:
    """MOTIVATION_CHECK de generate_signal (se aplica en A y en B, como en producción)."""
    all_st = sorted((t["position"], float(t["points"])) for t in table.values())
    total = len(all_st)
    fifth = all_st[4][1] if total >= 5 else None
    relegation_pos = total - 2
    adj = 1.0
    for team in (home, away):
        s = table.get(team)
        if not s:
            continue
        pos, pts = s["position"], float(s["points"])
        if s["mathematically_relegated"]:
            adj *= 0.85
        elif s["mathematically_champion"]:
            adj *= 0.90
        elif s["nothing_at_stake"]:
            adj *= 0.90
        elif pos <= 4 and fifth is not None and pts - fifth > 5:
            adj *= 0.95
        elif total > 0 and pos >= relegation_pos:
            adj *= 1.05
    return round(max(0.70, min(1.05, adj)), 4)


# ── Réplica del partido ────────────────────────────────────────────────────────

def _as_prod(recs: list[dict]) -> list[dict]:
    return [{"home_team_id": r["home"], "away_team_id": r["away"], "goals_home": r["gh"], "goals_away": r["ga"],
             "date": r["date"]} for r in recs]


def features(st: dict, m: dict) -> dict | None:
    """Lo que el motor tendría de este partido justo antes de jugarse. None sin datos para el Poisson real
    (producción iría por ELO/forma sintéticos con tope de confianza: fuera del backtest)."""
    if len(st["raw_h"]) < vr.MIN_FIT or len(st["raw_a"]) < vr.MIN_FIT:
        return None
    params = fit_attack_defense(_as_prod(st["raw_h"] + st["raw_a"]))
    ph, pdraw, pa = (round(x, 4) for x in vr.predict(m["home"], m["away"], params))
    sig = vr.ensemble_signals(st, ph, pa)
    res_h = [vr.res_of(x, m["home"]) for x in st["raw_h"]]
    res_a = [vr.res_of(x, m["away"]) for x in st["raw_a"]]
    hh, _ = calculate_home_away_split(_as_prod(st["raw_h"]), m["home"])
    _, aa = calculate_home_away_split(_as_prod(st["raw_a"]), m["away"])
    d0 = date.fromisoformat(m["date"])
    return {
        "p": {"home": ph, "draw": pdraw, "away": pa},
        "conf": {s: max(0.0, 1 - float(np.std(sig[s]))) for s in ("home", "away")},
        "ens": {s: float(np.mean(sig[s])) for s in ("home", "away")},
        "form": {"home": vr.form_score(res_h[:10]), "away": vr.form_score(res_a[:10])},
        "streak": {"home": detect_streak(res_h[:10]), "away": detect_streak(res_a[:10])},
        "home_home_split": hh, "away_away_split": aa,
        "rest": {"home": (d0 - date.fromisoformat(st["raw_h"][0]["date"])).days,
                 "away": (d0 - date.fromisoformat(st["raw_a"][0]["date"])).days},
    }


def eval_side(fx: dict, side: str, odds: float, min_edge: float, motiv: float,
              table: dict | None, home: str, away: str, with_table: bool) -> dict | None:
    """_eval_side de generate_signal (lo que se puede reproducir con el CSV). with_table = brazo B."""
    other = "away" if side == "home" else "home"
    prob = fx["p"][side]
    edge, ev = vbe.calculate_edge(prob, odds), vbe.calculate_ev(prob, odds)
    conf = fx["conf"][side]
    # 5e AWAY_ROAD_FORM
    if side == "away":
        arf = vbe._DEFAULT_FILTER_PARAMS["AWAY_ROAD_FORM"]
        road = vbe._split_metrics(fx["away_away_split"])
        host = vbe._split_metrics(fx["home_home_split"])
        if road is None or road["played"] < int(arf["min_played"]):
            if conf < float(arf["no_data_conf"]):
                return None
        elif (road["ppg"] < arf["min_ppg"] or road["gd"] < arf["min_gd"]
              or (host is not None and host["ppg"] - road["ppg"] > arf["max_ppg_gap"])):
            return None
        if odds > 6.00:                                            # 5f
            return None
    sel_form, sel_p = fx["form"][side] / 100.0, prob
    if sel_form < 0.25 and sel_p < 0.20:                           # LOW_FORM_POISSON
        return None
    if sel_p < 0.35:                                               # LOW_POISSON
        return None
    if sel_p < 0.40 and sel_form < 0.45:
        conf = round(conf * 0.85, 4)
    if motiv != 1.0:
        conf = round(conf * motiv, 4)
    # 5g-i posición en tabla: SOLO en B
    pos_factor = 1.0
    if table is not None:
        sel, riv = (home, away) if side == "home" else (away, home)
        sp, rp = (table.get(sel) or {}).get("position"), (table.get(riv) or {}).get("position")
        pos_factor, _ = vbe._table_position_penalty(sp, rp)
    if with_table and pos_factor != 1.0:
        conf = round(conf * pos_factor, 4)
    # ii forma del rival, iii racha, 5h descanso
    if fx["form"][other] > fx["form"][side] + 15:
        conf = round(conf * 0.90, 4)
    stk = fx["streak"][side]
    if stk.get("type") == "loss" and int(stk.get("count", 0)) >= 2:
        conf = round(conf * 0.85, 4)
    rest_delta = fx["rest"][other] - fx["rest"][side]
    if rest_delta >= 3:
        conf = round(conf * 0.90, 4)
    elif -rest_delta >= 3:
        conf = round(conf * 1.05, 4)
    if edge <= 0.0:
        return None
    fuerte = ev > 0.20 and conf > 0.80 and odds < 5.00
    moderada = ev > 0.12 and conf > 0.70 and odds < 6.00
    detectada = ev > min_edge and conf > 0.65 and odds < 4.00
    if not (fuerte or moderada or detectada):
        return None
    conf = min(conf, 0.99)
    if odds >= vbe._DIVERGENCE_UNDERDOG_ODDS and prob - 1.0 / odds > vbe._MAX_DIVERGENCE:
        return None
    return {"side": side, "odds": odds, "prob": prob, "ev": ev, "conf": conf,
            "tier": 3 if fuerte else (2 if moderada else 1), "pos_factor": pos_factor}


def signal(fx: dict, m: dict, odds3: tuple, min_edge: float, motiv: float, table: dict | None,
           with_table: bool) -> dict | None:
    """El lado de más EV que pasa todo (o None). Filtros de partido antes, como generate_signal."""
    eh, ea = fx["ens"]["home"], fx["ens"]["away"]
    if eh < 0.45 and ea < 0.45 and max(0.0, 1.0 - eh - ea) > vbe._DEFAULT_FILTER_PARAMS["HIGH_DRAW_PROB"]["threshold"]:
        return None
    oh, _od, oa = odds3
    div_h = oh >= vbe._DIVERGENCE_UNDERDOG_ODDS and fx["p"]["home"] > (1.0 / oh) * 2.5
    div_a = oa >= vbe._DIVERGENCE_UNDERDOG_ODDS and fx["p"]["away"] > (1.0 / oa) * 2.5
    if div_h and div_a:
        return None
    sides = ["home"] if div_a else (["away"] if div_h else ["home", "away"])
    cands = [c for c in (eval_side(fx, s, oh if s == "home" else oa, min_edge, motiv, table,
                                   m["home"], m["away"], with_table) for s in sides) if c]
    return max(cands, key=lambda c: c["ev"]) if cands else None


# ── Métricas ───────────────────────────────────────────────────────────────────

def mean_ci(v: list[float]) -> tuple[float | None, float | None, float | None]:
    if not v:
        return None, None, None
    mu = sum(v) / len(v)
    if len(v) < 2:
        return mu, None, None
    sd = math.sqrt(sum((x - mu) ** 2 for x in v) / (len(v) - 1))
    h = 1.96 * sd / math.sqrt(len(v))
    return mu, mu - h, mu + h


def summarize(sigs: list[dict]) -> dict:
    n = len(sigs)
    if not n:
        return {"n": 0}
    won = [s["won"] for s in sigs]
    clv = [s["clv"] for s in sigs if s["clv"] is not None]
    return {"n": n, "hit": sum(won) / n,
            "brier": sum((s["prob"] - s["won"]) ** 2 for s in sigs) / n,
            "roi": mean_ci([(s["odds"] - 1.0) if s["won"] else -1.0 for s in sigs]),
            "clv": mean_ci(clv), "n_clv": len(clv)}


def _pct(x):
    return "   —  " if x is None else f"{x * 100:+6.1f}"


def fmt(s: dict) -> str:
    if not s.get("n"):
        return "n=   0"
    c, r = s["clv"], s["roi"]
    ci = "" if c[1] is None else f" [{_pct(c[1]).strip()}, {_pct(c[2]).strip()}]"
    return (f"n={s['n']:>4} · acierto {s['hit'] * 100:5.1f} % · Brier {s['brier']:.4f} · ROI {_pct(r[0])} % · "
            f"CLV {_pct(c[0])} %{ci} (n CLV {s['n_clv']})")


def diff_ci(a: list[float], b: list[float]):
    """Diferencia de medias a − b con IC95 (Welch, normal)."""
    if len(a) < 2 or len(b) < 2:
        return None, None, None
    ma, la, _ = mean_ci(a)
    mb, lb, _ = mean_ci(b)
    se = math.sqrt(((ma - la) / 1.96) ** 2 + ((mb - lb) / 1.96) ** 2)
    d = ma - mb
    return d, d - 1.96 * se, d + 1.96 * se


# ── Recorrido ──────────────────────────────────────────────────────────────────

def run(rows: list[dict]) -> dict:
    """Recorre los partidos de SEASONS y devuelve, por partido evaluable, la señal A (sin) y B (con)."""
    tables = build_tables(rows)
    wanted = {(m["div"], m["date"], m["home"], m["away"]): m for m in rows if m["season"] in SEASONS}
    states = vr.Replica(rows).states_before(wanted)
    why = Counter()
    out = []
    pick = "max" if CUOTA == "maxima" else "avg"
    for key, m in wanted.items():
        odds3 = m[pick]
        if not all(odds3):
            why["sin cuota de apertura"] += 1
            continue
        st = states.get(key)
        fx = features(st, m) if st else None
        if fx is None:
            why["sin Poisson real (pocos partidos previos)"] += 1
            continue
        table = tables.get((m["div"], m["season"], m["date"]))
        motiv = motivation_adj(table, m["home"], m["away"]) if table else 1.0
        league = LEAGUE_OF[m["div"]]
        min_edge = LEAGUE_MIN_EDGE.get(league, SPORTS_MIN_EDGE)
        res = "home" if m["gh"] > m["ga"] else ("away" if m["gh"] < m["ga"] else "draw")
        cl = m["close"]
        fair = None
        if all(cl):
            inv = [1.0 / x for x in cl]
            fair = {"home": inv[0] / sum(inv), "away": inv[2] / sum(inv)}
        played = min((table or {}).get(m["home"], {}).get("played", 0), (table or {}).get(m["away"], {}).get("played", 0))
        rec = {"league": league, "season": m["season"], "late": played >= MIN_PLAYED_LATE}
        for arm, with_t in (("A", False), ("B", True)):
            s = signal(fx, m, odds3, min_edge, motiv, table, with_t)
            if s is not None:
                s["won"] = int(res == s["side"])
                s["clv"] = (s["odds"] * fair[s["side"]] - 1.0) if fair else None
            rec[arm] = s
        out.append(rec)
        why["evaluados"] += 1
    return {"recs": out, "why": why}


def report(recs: list[dict], title: str) -> dict:
    A = [r["A"] for r in recs if r["A"]]
    B = [r["B"] for r in recs if r["B"]]
    same = [r for r in recs if r["A"] and r["B"] and r["A"]["side"] == r["B"]["side"]]
    quitadas = [r["A"] for r in recs if r["A"] and not (r["B"] and r["B"]["side"] == r["A"]["side"])]
    nuevas = [r["B"] for r in recs if r["B"] and not (r["A"] and r["A"]["side"] == r["B"]["side"])]
    bajan = sum(1 for r in same if r["B"]["tier"] < r["A"]["tier"])
    tocadas = sum(1 for r in recs if r["A"] and r["A"]["pos_factor"] < 1.0)
    sa, sb = summarize(A), summarize(B)
    print(f"\n[{title}] partidos evaluados {len(recs)} · señales A con penalización de tabla aplicable {tocadas}")
    print(f"  A sin penalización : {fmt(sa)}")
    print(f"  B con penalización : {fmt(sb)}")
    print(f"  quitadas por B     : {fmt(summarize(quitadas))}")
    print(f"  nuevas en B (otro lado al caer el de más EV): {fmt(summarize(nuevas))}")
    print(f"  comunes {len(same)} · bajan de nivel en B {bajan}")
    clv_q = [s["clv"] for s in quitadas if s["clv"] is not None]
    clv_c = [r["A"]["clv"] for r in same if r["A"]["clv"] is not None]
    d = diff_ci(clv_q, clv_c)
    if d[0] is not None:
        print(f"  CLV quitadas − CLV comunes: {_pct(d[0])} % [{_pct(d[1]).strip()}, {_pct(d[2]).strip()}]")
    return {"A": sa, "B": sb, "n_quitadas": len(quitadas), "clv_diff": d}


def verdict(res: dict) -> bool:
    """Criterio fijado ANTES de ver datos: mejora solo si (1) el CLV medio de B ≥ el de A, (2) el Brier de B
    no es peor que el de A, (3) hay ≥ 30 señales quitadas y el IC95 de (CLV quitadas − CLV comunes) queda
    entero por debajo de 0 (lo que quita es peor que lo que deja)."""
    a, b, d = res["A"], res["B"], res["clv_diff"]
    if not a.get("n") or not b.get("n") or a["clv"][0] is None or b["clv"][0] is None:
        return False
    return (b["clv"][0] >= a["clv"][0] and b["brier"] <= a["brier"] + 1e-12
            and res["n_quitadas"] >= 30 and d[2] is not None and d[2] < 0)


def _sin_firestore(*_a, **_k):
    raise RuntimeError("table_position_backtest no lee Firestore")


def main() -> int:
    import shared.firestore_client as fc
    fc.get_client = _sin_firestore       # garantía: cualquier col() del motor revienta en vez de leer
    t0 = time.time()
    rows, failed, gets = download_rows()
    print(f"CSV football-data.co.uk: {gets} descargas, {failed} sin descargar · partidos {len(rows)} · "
          f"cuota de apertura: {'máxima' if CUOTA == 'maxima' else 'media'} · Firestore: 0 lecturas")
    out = run(rows)
    recs = out["recs"]
    print("recuento:", dict(out["why"]), f"· {time.time() - t0:.0f} s")
    print("Criterio (fijado antes): B mejora si CLV(B) ≥ CLV(A), Brier(B) ≤ Brier(A) y las quitadas (≥ 30) "
          "tienen CLV peor que las comunes con IC95 entero < 0; en el total y en 2023/24-2026/27.")
    total = report(recs, "TOTAL 2019/20-2026/27")
    for name, seas in BLOCKS:
        report([r for r in recs if r["season"] in seas], name)
    recent = report([r for r in recs if r["season"] in {"2324", "2425", "2526", "2627"}], "2023/24-2026/27")
    report([r for r in recs if r["late"]], "TOTAL solo jornada ≥ 5 (tabla con algo de muestra)")
    print("\nPor liga (todas las temporadas):")
    for lg in sorted({r["league"] for r in recs}):
        report([r for r in recs if r["league"] == lg], lg)
    ok_total, ok_recent = verdict(total), verdict(recent)
    print(f"\nVEREDICTO: total {'CUMPLE' if ok_total else 'NO CUMPLE'} · 2023/24-2026/27 "
          f"{'CUMPLE' if ok_recent else 'NO CUMPLE'} → "
          f"{'la penalización MEJORA: se puede proponer TABLE_POSITION_LIVE = True' if ok_total and ok_recent else 'NO mejora: dejar TABLE_POSITION_LIVE = False'}")
    print(f"tiempo total {time.time() - t0:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
