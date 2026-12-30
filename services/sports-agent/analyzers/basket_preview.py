"""
services/sports-agent/analyzers/basket_preview.py

Baloncesto en Tendencias (bp-v1) — Fase 0: modelo por equipo y estadística. Puro: sin Firestore,
sin red, sin escribir nada. Lo usa scripts/ops/basket_backtest.py (walk-forward por jornada) y,
más adelante, las fichas. Aislado del motor de apuestas, de trend_finder y de Polymarket.

Partidos de entrada (games_from_docs convierte eur_games y las colecciones con su misma forma):
  {league, season, date, group (jornada), home, away, ot (prórrogas),
   h: {pts, reb, ast, fg3m, poss}, a: {…}}            poss = posesiones estimadas del equipo

Modelo (por 100 posesiones, ajustado por rival, ritmo, casa/fuera y prórroga):
  Liga (antes del corte; temporada actual peso 1, anterior 0,5):
    R_casa[s], R_fuera[s] = estadística s por 100 posesiones del local y del visitante
    P = posesiones por equipo en 40 minutos (NBA 48; con prórroga × 40/(40+5·prórrogas))
    tasa_prórroga = prórrogas medias por partido
  Equipo (mismos pesos, encogido hacia 1 con K = 8 partidos ficticios de equipo medio):
    ataque[s]  = media de (lo suyo por 100 / R de su sede)
    defensa[s] = media de (lo del rival por 100 / R de la sede del rival)
    ritmo      = media de (posesiones en 40 min del partido / P)
  Partido:
    posesiones = P × ritmo_local × ritmo_visitante × (1 + tasa_prórroga × 5/40)   (NBA 5/48)
    media_local[s]     = posesiones × R_casa[s]/100  × ataque_local[s]     × defensa_visitante[s]
    media_visitante[s] = posesiones × R_fuera[s]/100 × ataque_visitante[s] × defensa_local[s]
    total = las dos sumadas (los puntos con prórroga, como gradúan las casas)
  Corrección de sesgo (25-nov: el total de puntos salía de media 2,3 por debajo del real): a la
  media del modelo se le suma el residuo medio (real − modelo) de las jornadas anteriores de la
  liga, temporada actual y anterior, por estadística y ámbito (equipo / total). Walk-forward: solo
  residuos de jornadas ya jugadas. Sin MIN_RESID residuos, sin corrección.
  P(más de x,5) = normal centrada en la media corregida con la desviación de esos mismos residuos
  alrededor de su media (walk-forward); sin residuos suficientes, la desviación de la liga.

Referencias (las dos «medias» con las que se compara el modelo):
  media de la liga  = frecuencia de «más de x,5» en la liga hasta la fecha (actual 1 + anterior
                      0,5), del lado del equipo en las líneas por equipo.
  media del equipo  = frecuencia de «más de x,5» en los partidos del equipo hasta la fecha (mismos
                      pesos), con 2 partidos ficticios a la frecuencia de la liga para no dar 0 ni 1.
                      En el total, los partidos de los dos equipos juntos.

Líneas: fijas por liga y mercado, percentiles 25/50/75 de la liga redondeados a x,5 (fixed_lines),
calculadas con la temporada de calentamiento del backtest. Cuando se aprueben se copian a
FIXED_LINES y dejan de recalcularse.

Etiquetas: las de mp-v1 (analyzers.match_preview.market_metrics): «ventaja medida» solo si el IC95
por partido de (Brier modelo − Brier referencia) queda entero por debajo de 0.
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Iterable, Optional

MODEL_VERSION = "bp-v1"
SHRINK_K = 8.0
W_CUR, W_PREV = 1.0, 0.5
# Peso de la temporada anterior por estadística, solo en las medias del modelo (ritmo de la liga y del
# equipo, medias de referencia y desviación sin cambios). 30-dic: APAGADO ({}) hasta enseñar al usuario la
# tabla de antes y después (scripts/ops/basket_wprev_compare.py con {"EUR": {"pts": 0.25, "fg3m": 0.25}};
# basket-recency 28-dic: con la anterior a 0,25 en todo, Brier mejor en puntos y triples con el IC95 entero
# bajo 0).
W_PREV_STAT: dict[str, dict[str, float]] = {}
MIN_CUR = 5                  # partidos de la temporada actual de cada equipo para predecir
MIN_RESID = 60               # residuos de la liga para usar su desviación en vez de la bruta
BIAS_CORRECTION = True       # sumar el residuo medio de las jornadas anteriores (ver docstring)
TEAM_REF_PRIOR = 2.0         # partidos ficticios a la frecuencia de la liga en la media del equipo
REG_MIN, OT_MIN = 40.0, 5.0
REG_MIN_BY_LEAGUE = {"NBA": 48.0}     # FIBA 40 min; NBA 48. La prórroga es de 5 en las dos
QUANTILES = (0.25, 0.5, 0.75)

STATS = ("pts", "reb", "ast", "fg3m")
SCOPES = ("team", "total")
STAT_NAMES = {"pts": "puntos", "reb": "rebotes", "ast": "asistencias", "fg3m": "triples"}

# Líneas aprobadas por liga y mercado ({liga: {mercado: (l25, l50, l75)}}). Vacío hasta revisar
# el backtest: mientras tanto, fixed_lines con la temporada de calentamiento.
FIXED_LINES: dict[str, dict[str, tuple[float, ...]]] = {}
# Temporadas con las que se diseñó el modelo (se miraron al elegir parámetros): para la ⭐ el
# mercado tiene que ganar también en las demás temporadas evaluadas juntas (26-nov: en la Euroliga
# 2025-26 sale con ventaja en 7 de 8 mercados; 2024-25 y 2026-27, en 4 y 2).
DESIGN_SEASONS: dict[str, tuple[str, ...]] = {"EUR": ("E2025",)}
# Temporadas recientes por liga (decisión del usuario, 28-nov, la misma regla que Europa): con ellas
# juntas el modelo no puede salir peor que la referencia (diferencia media de Brier por partido ≤ 0
# frente a la media de la liga y frente a la del equipo; sin partidos = no cumple) para llevar ⭐.
# NBA y ACB (7-dic, la misma regla): la Euroliga sigue con su regla del 26-nov.
RECENT_SEASONS: dict[str, tuple[str, ...]] = {"NBA": ("N2025", "N2026"), "ACB": ("A2025", "A2026")}
# Líneas de la PRIMERA MITAD de una temporada (por jornadas) y evaluación desde la segunda mitad
# (decisión del usuario, 7-dic: en la ACB, 2024-25 casi no tiene estadísticas en Highlightly).
LINES_FIRST_HALF: dict[str, str] = {"ACB": "A2025"}


def half_cutoff(games: list[dict], league: str, season: str) -> Optional[str]:
    """Primer día de la jornada que abre la segunda mitad de `season` (jornadas en orden de su
    primer día); None si la temporada no tiene al menos 2 jornadas."""
    groups = _groups([g for g in games if g["league"] == league and g["season"] == season])
    if len(groups) < 2:
        return None
    return min(g["date"] for g in groups[len(groups) // 2])


def prev_factors(league: str) -> dict[str, float]:
    """{estadística: peso de la temporada anterior / W_PREV} de la liga (W_PREV_STAT); vacío = todas W_PREV."""
    return {st: w / W_PREV for st, w in W_PREV_STAT.get(league, {}).items()}


def market_key(stat: str, scope: str) -> str:
    return f"{stat}_{scope}"


def prev_season(season: str) -> str:
    """'E2025' → 'E2024'; 'N2025' → 'N2024'; '2025' → '2024'."""
    head = season.rstrip("0123456789")
    return f"{head}{int(season[len(head):]) - 1}"


def norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def p_over(line: float, mean: float, sd: float) -> float:
    """P(Y > line) con Y entera y línea x,5: la línea ya hace de corrección de continuidad."""
    if sd <= 0:
        return 1.0 if mean > line else 0.0
    return 1.0 - norm_cdf((line - mean) / sd)


def _num(v) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _side(d: dict) -> Optional[dict]:
    out = {s: _num((d or {}).get(s)) for s in STATS}
    out["poss"] = _num((d or {}).get("poss_est"))
    if any(v is None for v in out.values()) or out["poss"] <= 0:
        return None
    return out


# Tipo de temporada de ESPN (nba_games.season_type) → fase. 1 pretemporada y 4 All-Star no los
# guarda el colector; si llegaran, salen como «PRE»/«ASG» y el backtest los descarta.
NBA_PHASES = {2: "RS", 3: "PO", 5: "PI", 1: "PRE", 4: "ASG"}


def game_phase(d: dict) -> Optional[str]:
    """Fase del partido: la de eur_games (phase) o, en nba_games, la del tipo de temporada."""
    st = d.get("season_type")
    if st is not None:
        try:
            return NBA_PHASES.get(int(st), f"T{st}")
        except (TypeError, ValueError):
            return f"T{st}"
    return d.get("phase")


def games_from_docs(docs: Iterable[dict], league: str) -> list[dict]:
    """Docs con la forma de eur_games (season, date, home_code, away_code, ot_periods, phase,
    round, home/away con pts, reb, ast, fg3m y poss_est) → partidos del modelo. Fuera los que
    no traen las cuatro estadísticas y las posesiones de los dos equipos."""
    out = []
    for d in docs:
        h, a = _side(d.get("home")), _side(d.get("away"))
        if h is None or a is None or not d.get("date") or not d.get("season"):
            continue
        rnd = d.get("round")
        group = (f"{d['season']}_{d.get('phase') or ''}_{rnd}" if rnd is not None
                 else f"{d['season']}_{d['date']}")
        out.append({"league": league, "season": d["season"], "date": str(d["date"])[:10],
                    "group": group, "phase": game_phase(d),
                    "home": d.get("home_code"), "away": d.get("away_code"),
                    "ot": int(d.get("ot_periods") or 0), "h": h, "a": a})
    return [g for g in out if g["home"] and g["away"]]


def reg_minutes(league: str) -> float:
    return REG_MIN_BY_LEAGUE.get(league, REG_MIN)


def reg_factor(ot: int, reg: float = REG_MIN) -> float:
    """Fracción del tiempo reglamentario sobre los minutos jugados: 1 sin prórroga, 40/45 con una."""
    return reg / (reg + OT_MIN * ot)


def game_poss(g: dict) -> float:
    """Posesiones por equipo del partido, llevadas al tiempo reglamentario (40 min; NBA 48)."""
    return (g["h"]["poss"] + g["a"]["poss"]) / 2 * reg_factor(g["ot"], reg_minutes(g["league"]))


def stat_value(g: dict, stat: str, side: Optional[str]) -> float:
    return g[side][stat] if side else g["h"][stat] + g["a"][stat]


def _round_half(x: float) -> float:
    return math.floor(x) + 0.5


def quantile(vals: list[float], q: float) -> float:
    s = sorted(vals)
    if not s:
        raise ValueError("sin valores")
    pos = (len(s) - 1) * q
    lo = math.floor(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def fixed_lines(games: list[dict], quantiles: tuple[float, ...] = QUANTILES) -> dict[str, tuple[float, ...]]:
    """Líneas por mercado: percentiles de la liga redondeados a x,5 (las de equipo, con los dos
    lados juntos). Sin repetidas y en orden."""
    out = {}
    for s in STATS:
        team = [g[side][s] for g in games for side in ("h", "a")]
        total = [stat_value(g, s, None) for g in games]
        for scope, vals in (("team", team), ("total", total)):
            if vals:
                out[market_key(s, scope)] = tuple(sorted({_round_half(quantile(vals, q)) for q in quantiles}))
    return out


def lines_for(league: str, warmup_games: list[dict]) -> dict[str, tuple[float, ...]]:
    """Las aprobadas (FIXED_LINES) si existen; si no, las de la temporada de calentamiento."""
    return FIXED_LINES.get(league) or fixed_lines(warmup_games)


class History:
    """Índices sobre los partidos ya jugados de cada liga (temporada actual y anterior)."""

    def __init__(self, games: list[dict]):
        self.by_ls: dict[tuple[str, str], list[dict]] = defaultdict(list)
        self.by_team: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
        for g in games:
            self.by_ls[(g["league"], g["season"])].append(g)
        for v in self.by_ls.values():
            v.sort(key=lambda g: g["date"])
            for g in v:
                self.by_team[(g["league"], g["home"], g["season"])].append(g)
                self.by_team[(g["league"], g["away"], g["season"])].append(g)
        self._lm: dict = {}
        # Cachés por corte: todos los partidos de una jornada comparten corte (en la NBA, ~8 por
        # día), así que la frecuencia de la liga por línea se calcula una vez por jornada.
        self._w: dict = {}
        self._rate: dict = {}

    def _weighted(self, league: str, season: str, before: str) -> list[tuple[float, dict]]:
        key = (league, season, before)
        if key not in self._w:
            if len(self._w) > 64:
                self._w.clear()
            cur = [(W_CUR, g) for g in self.by_ls.get((league, season), []) if g["date"] < before]
            prev = [(W_PREV, g) for g in self.by_ls.get((league, prev_season(season)), [])]
            self._w[key] = cur + prev
        return self._w[key]

    def league_means(self, league: str, season: str, before: str) -> Optional[dict]:
        """{'pace', 'ot_rate', 'rate': {s: (por 100 en casa, por 100 fuera)}} o None sin partidos."""
        key = (league, season, before)
        if key in self._lm:
            return self._lm[key]
        ws = self._weighted(league, season, before)
        sw = sum(w for w, _ in ws)
        if not sw:
            self._lm[key] = None
            return None
        pf = prev_factors(league)
        out = {"pace": sum(w * game_poss(g) for w, g in ws) / sw,
               "ot_rate": sum(w * g["ot"] for w, g in ws) / sw,
               "rate": {}, "n": sw, "season": season, "prev_factor": pf}
        for s in STATS:
            f = pf.get(s, 1.0)
            wv = [(w * (f if g["season"] != season else 1.0), g) for w, g in ws]
            ph = sum(w * g["h"]["poss"] for w, g in wv)
            pa = sum(w * g["a"]["poss"] for w, g in wv)
            out["rate"][s] = (100 * sum(w * g["h"][s] for w, g in wv) / ph,
                              100 * sum(w * g["a"][s] for w, g in wv) / pa)
        if len(self._lm) > 512:
            self._lm.clear()
        self._lm[key] = out
        return out

    def team_games(self, league: str, team: str, season: str, before: str) -> list[tuple[float, dict, str]]:
        """[(peso, partido, 'h'|'a')]: actual antes de `before` 1,0; anterior entera 0,5."""
        out = [(W_CUR, g, "h" if g["home"] == team else "a")
               for g in self.by_team.get((league, team, season), []) if g["date"] < before]
        out += [(W_PREV, g, "h" if g["home"] == team else "a")
                for g in self.by_team.get((league, team, prev_season(season)), [])]
        return out

    @staticmethod
    def n_current(tg: list[tuple[float, dict, str]]) -> int:
        return sum(1 for w, *_ in tg if w == W_CUR)

    def team_indices(self, tg: list[tuple[float, dict, str]], lm: dict, k: float = SHRINK_K) -> dict:
        """{'att': {s}, 'def': {s}, 'pace'} relativos a la liga, encogidos hacia 1."""
        sa = {s: 0.0 for s in STATS}
        sd = {s: 0.0 for s in STATS}
        sws = {s: 0.0 for s in STATS}
        sp = sw = 0.0
        pf, cur = lm.get("prev_factor") or {}, lm.get("season")
        for w, g, v in tg:
            o = "a" if v == "h" else "h"
            iv, io = (0, 1) if v == "h" else (1, 0)
            prev = cur is not None and g["season"] != cur
            for s in STATS:
                ws_ = w * (pf.get(s, 1.0) if prev else 1.0)
                sa[s] += ws_ * (100 * g[v][s] / g[v]["poss"]) / lm["rate"][s][iv]
                sd[s] += ws_ * (100 * g[o][s] / g[o]["poss"]) / lm["rate"][s][io]
                sws[s] += ws_
            sp += w * game_poss(g) / lm["pace"]
            sw += w
        return {"att": {s: (sa[s] + k) / (sws[s] + k) for s in STATS},
                "def": {s: (sd[s] + k) / (sws[s] + k) for s in STATS},
                "pace": (sp + k) / (sw + k)}

    def league_sd(self, league: str, season: str, before: str, stat: str, scope: str) -> Optional[float]:
        """Desviación bruta de la liga (lado del equipo con los dos lados juntos, o total)."""
        vals = []
        for w, g in self._weighted(league, season, before):
            if scope == "team":
                vals += [(w, g["h"][stat]), (w, g["a"][stat])]
            else:
                vals.append((w, stat_value(g, stat, None)))
        sw = sum(w for w, _ in vals)
        if sw <= 0:
            return None
        m = sum(w * y for w, y in vals) / sw
        return math.sqrt(sum(w * (y - m) ** 2 for w, y in vals) / sw)

    def league_rate(self, league: str, season: str, before: str, stat: str, side: Optional[str],
                    line: float) -> Optional[float]:
        key = (league, season, before, stat, side, line)
        if key in self._rate:
            return self._rate[key]
        ws = self._weighted(league, season, before)
        sw = sum(w for w, _ in ws)
        out = sum(w for w, g in ws if stat_value(g, stat, side) > line) / sw if sw else None
        if len(self._rate) > 4096:
            self._rate.clear()
        self._rate[key] = out
        return out

    @staticmethod
    def team_rate(tgs: list[list[tuple[float, dict, str]]], stat: str, total: bool, line: float,
                  p_league: float) -> float:
        """Frecuencia de «más de line» en los partidos del equipo (o de los dos, en el total),
        con TEAM_REF_PRIOR partidos ficticios a la frecuencia de la liga."""
        hits = sw = 0.0
        for tg in tgs:
            for w, g, v in tg:
                y = stat_value(g, stat, None if total else v)
                hits += w * (y > line)
                sw += w
        return (hits + TEAM_REF_PRIOR * p_league) / (sw + TEAM_REF_PRIOR)


def expected(hist: History, league: str, season: str, before: str, home: str, away: str,
             k: float = SHRINK_K) -> Optional[dict]:
    """Medias del modelo: {'poss', 'h': {s}, 'a': {s}, 'total': {s}, 'n_cur': (local, visitante)}."""
    lm = hist.league_means(league, season, before)
    if lm is None:
        return None
    th = hist.team_games(league, home, season, before)
    ta = hist.team_games(league, away, season, before)
    ih, ia = hist.team_indices(th, lm, k), hist.team_indices(ta, lm, k)
    poss = lm["pace"] * ih["pace"] * ia["pace"] * (1 + lm["ot_rate"] * OT_MIN / reg_minutes(league))
    h = {s: poss * lm["rate"][s][0] / 100 * ih["att"][s] * ia["def"][s] for s in STATS}
    a = {s: poss * lm["rate"][s][1] / 100 * ia["att"][s] * ih["def"][s] for s in STATS}
    return {"poss": poss, "h": h, "a": a, "total": {s: h[s] + a[s] for s in STATS},
            "n_cur": (hist.n_current(th), hist.n_current(ta)), "tg": (th, ta)}


class Residuals:
    """Residuos (real − media del modelo) por liga, estadística y ámbito, en orden de jornada.
    Cuentan los de la temporada actual y la anterior (como las medias)."""

    def __init__(self):
        self._r: dict[tuple[str, str, str, str], list[float]] = defaultdict(list)

    def add(self, league: str, season: str, stat: str, scope: str, r: float) -> None:
        self._r[(league, season, stat, scope)].append(r)

    def _vals(self, league: str, season: str, stat: str, scope: str) -> list[float]:
        return self._r.get((league, season, stat, scope), []) + \
            self._r.get((league, prev_season(season), stat, scope), [])

    def bias(self, league: str, season: str, stat: str, scope: str, correct: bool = True) -> float:
        """Residuo medio (real − modelo); 0 sin MIN_RESID residuos o sin corrección."""
        vals = self._vals(league, season, stat, scope)
        if not correct or len(vals) < MIN_RESID:
            return 0.0
        return sum(vals) / len(vals)

    def sd(self, league: str, season: str, stat: str, scope: str, correct: bool = True) -> Optional[float]:
        """Desviación de los residuos alrededor del sesgo que se corrige (sin corrección, alrededor
        de 0, como antes del 26-nov)."""
        vals = self._vals(league, season, stat, scope)
        if len(vals) < MIN_RESID:
            return None
        b = self.bias(league, season, stat, scope, correct)
        return math.sqrt(sum((x - b) ** 2 for x in vals) / len(vals))


def _groups(games: list[dict]) -> list[list[dict]]:
    """Partidos agrupados por jornada, en orden de su primer día."""
    by: dict[str, list[dict]] = defaultdict(list)
    for g in games:
        by[g["group"]].append(g)
    return sorted(by.values(), key=lambda gs: min(g["date"] for g in gs))


def backtest_rows(hist: History, league: str, seasons: Iterable[str], lines: dict[str, tuple],
                  k: float = SHRINK_K, counts: Optional[dict] = None,
                  resid: Optional[Residuals] = None, correct: bool = BIAS_CORRECTION,
                  bias_acc: Optional[dict] = None,
                  eval_from: Optional[dict[str, str]] = None) -> dict[str, list[tuple]]:
    """
    Walk-forward por jornada: cada jornada se predice solo con lo jugado antes de su primer día;
    sus residuos entran después. Filas (season, liga, mercado, línea, y, p_ref, p_modelo, partido)
    con la forma de match_preview.backtest_rows, en dos listas: 'vs_liga' y 'vs_equipo'.
    Los dos equipos con al menos MIN_CUR partidos de la temporada antes del corte.
    correct: media corregida con el residuo medio de las jornadas anteriores. bias_acc: si se da,
    recoge por estadística (real − media usada) del total en los partidos evaluados.
    eval_from: {temporada: día}: en esa temporada solo se evalúan las jornadas que empiezan ese día
    o después (las anteriores, de donde salen las líneas, solo dejan residuos).
    """
    eval_from = eval_from or {}
    counts = counts if counts is not None else defaultdict(int)
    resid = resid or Residuals()
    out = {"vs_liga": [], "vs_equipo": []}
    seasons = list(seasons)
    # Los residuos de la temporada anterior a la primera evaluada también cuentan (calentamiento)
    warm = [prev_season(seasons[0])] if seasons else []
    for season in warm + seasons:
        for grp in _groups(hist.by_ls.get((league, season), [])):
            cutoff = min(g["date"] for g in grp)
            evaluate = season in seasons and cutoff >= eval_from.get(season, "")
            if season in seasons and not evaluate:
                counts["lineas_primera_mitad"] += len(grp)
            done = []
            for g in grp:
                e = expected(hist, league, season, cutoff, g["home"], g["away"], k)
                if e is None:
                    counts["sin_liga"] += int(evaluate)
                    continue
                if min(e["n_cur"]) < MIN_CUR:
                    counts["pocos_partidos"] += int(evaluate)
                    done.append((g, e, False))
                    continue
                done.append((g, e, evaluate))
                if not evaluate:
                    continue
                counts["evaluados"] += 1
                mk = f"{g['group']}_{g['home']}_{g['away']}_{g['date']}"
                for s in STATS:
                    if bias_acc is not None:
                        bias_acc.setdefault(s, []).append(
                            stat_value(g, s, None) - e["total"][s] - resid.bias(league, season, s, "total", correct))
                    for scope in SCOPES:
                        lns = lines.get(market_key(s, scope)) or ()
                        sd = resid.sd(league, season, s, scope, correct) or \
                            hist.league_sd(league, season, cutoff, s, scope)
                        if not sd:
                            continue
                        b = resid.bias(league, season, s, scope, correct)
                        sides = ("h", "a") if scope == "team" else (None,)
                        for side in sides:
                            mean = (e[side][s] if side else e["total"][s]) + b
                            y = stat_value(g, s, side)
                            for ln in lns:
                                pl = hist.league_rate(league, season, cutoff, s, side, ln)
                                if pl is None:
                                    continue
                                if side:
                                    tgs = [e["tg"][0 if side == "h" else 1]]
                                else:
                                    tgs = list(e["tg"])
                                pt = History.team_rate(tgs, s, side is None, ln, pl)
                                pm = p_over(ln, mean, sd)
                                key = market_key(s, scope)
                                out["vs_liga"].append((season, league, key, ln, int(y > ln), pl, pm, mk))
                                out["vs_equipo"].append((season, league, key, ln, int(y > ln), pt, pm, mk))
            for g, e, _ in done:          # la jornada ya jugada: sus residuos, para las siguientes
                for s in STATS:
                    resid.add(league, season, s, "team", g["h"][s] - e["h"][s])
                    resid.add(league, season, s, "team", g["a"][s] - e["a"][s])
                    resid.add(league, season, s, "total", stat_value(g, s, None) - e["total"][s])
    return out


def mean_bias(hist: History, league: str, seasons: Iterable[str], k: float = SHRINK_K) -> dict[str, float]:
    """Sesgo medio (real − modelo) del total por estadística en las temporadas dadas: control de
    que el ajuste de prórroga y ritmo no desplaza las medias. Walk-forward como el backtest."""
    acc: dict[str, list[float]] = defaultdict(list)
    for season in seasons:
        for grp in _groups(hist.by_ls.get((league, season), [])):
            cutoff = min(g["date"] for g in grp)
            for g in grp:
                e = expected(hist, league, season, cutoff, g["home"], g["away"], k)
                if e is None or min(e["n_cur"]) < MIN_CUR:
                    continue
                for s in STATS:
                    acc[s].append(stat_value(g, s, None) - e["total"][s])
    return {s: round(sum(v) / len(v), 3) for s, v in acc.items() if v}


# ── Etiquetas del backtest y ficha de un partido (fichas bp-v1) ─────────────────
# Las mismas palabras que mp-v1 (analyzers.match_preview), sin importarlo: este módulo sigue sin scipy.
LABEL_EDGE, LABEL_REF, LABEL_LOW_SAMPLE = "ventaja medida", "solo referencia", "muestra insuficiente"


def metrics_doc_id(league: str, kind: str) -> str:
    """match_preview_metrics/{bp-v1-EUR_backtest | bp-v1-EUR_live}: uno por liga (NBA/ACB después)."""
    return f"{MODEL_VERSION}-{league}_{kind}"


def labels_from_backtest(met_league: dict, met_team: dict,
                         clean: tuple[dict, dict] | None = None,
                         recent: tuple[dict, dict] | None = None) -> dict[str, str]:
    """{mercado: etiqueta} del backtest (salidas de match_preview.market_metrics frente a la media
    de la liga y frente a la del equipo). «ventaja medida» solo si el IC95 por partido de
    (Brier modelo − Brier referencia) queda entero bajo 0 frente a LAS DOS medias; si no, «solo
    referencia». Con una sola liga, la celda de la liga y la de todas («ALL») son la misma.
    `clean` = (liga, equipo) de las temporadas evaluadas SIN las de diseño (DESIGN_SEASONS): si se
    pasa, el mercado tiene que cumplir lo mismo también ahí. `recent` = (liga, equipo) de
    RECENT_SEASONS juntas: si se pasa, ahí la diferencia media frente a LAS DOS medias tiene que ser
    ≤ 0 (el modelo no peor que la referencia; sin partidos = no cumple)."""
    def edge(ml: dict, mt: dict, mk: str) -> bool:
        a, b = ml.get(f"{mk}|ALL") or {}, mt.get(f"{mk}|ALL") or {}
        return a.get("ci_label") == LABEL_EDGE and b.get("ci_label") == LABEL_EDGE

    def not_worse(ml: dict, mt: dict, mk: str) -> bool:
        ds = [(m.get(f"{mk}|ALL") or {}).get("delta") for m in (ml, mt)]
        return all(d is not None and d <= 0 for d in ds)

    out = {}
    for mk in {v["market"] for v in met_league.values()} | {v["market"] for v in met_team.values()}:
        ok = edge(met_league, met_team, mk) and (clean is None or edge(clean[0], clean[1], mk))
        ok = ok and (recent is None or not_worse(recent[0], recent[1], mk))
        out[mk] = LABEL_EDGE if ok else LABEL_REF
    return dict(sorted(out.items()))


def residuals_until(hist: History, league: str, season: str, k: float = SHRINK_K) -> Residuals:
    """Residuos de todas las jornadas ya jugadas de `season` y de la anterior, en el mismo orden
    walk-forward que el backtest (sin filas: solo las desviaciones para las fichas)."""
    resid = Residuals()
    backtest_rows(hist, league, [season], {}, k=k, resid=resid)
    return resid


def line_key(line: float) -> str:
    return "over_" + str(line).replace(".", "_")


def main_line(lines: dict) -> Optional[float]:
    """Línea con P(más) del modelo más cercana al 50 % (empate: la más baja), como mp-v1."""
    vals = [(abs(v["p_model"] - 0.5), v["line"]) for v in lines.values()]
    return min(vals)[1] if vals else None


def predict_game(hist: History, resid: Residuals, league: str, season: str, match_date: str,
                 home: str, away: str, lines: dict, labels: Optional[dict[str, str]] = None,
                 k: float = SHRINK_K) -> Optional[dict]:
    """
    Ficha del partido con lo jugado ANTES de match_date, con la forma de la de mp-v1
    (match_preview.predict_match): stats[s] = {available, exp_*, league_mean_*, lines: {home, away,
    total}} y en cada lado {market, label, market_label, highlight, lines: {over_x: {line, p_model,
    p_league, p_team, …}}, main_line}. Así la exportación a la web, la graduación
    (match_preview_store.grade_preview) y el resumen de Telegram valen tal cual.
    lines: {mercado: líneas fijas} (las del backtest); se añade la x,5 más cercana a la media del
    modelo (marcada extra: no se gradúa, como en mp-v1). labels: {mercado: etiqueta}; lo que no
    esté = «solo referencia». None si la liga no tiene partidos antes de la fecha.
    """
    labels = labels or {}
    e = expected(hist, league, season, match_date, home, away, k)
    if e is None:
        return None
    lm = hist.league_means(league, season, match_date)
    teams = {side: {"team": t, "n_cur": n, "n_eff": round(sum(w for w, *_ in tg), 2), "insufficient": n < MIN_CUR}
             for side, t, n, tg in (("home", home, e["n_cur"][0], e["tg"][0]),
                                    ("away", away, e["n_cur"][1], e["tg"][1]))}
    low_sample = teams["home"]["insufficient"] or teams["away"]["insufficient"]
    poss_league = lm["pace"] * (1 + lm["ot_rate"] * OT_MIN / reg_minutes(league))
    used = [g for tg in e["tg"] for w, g, _ in tg if w == W_CUR]
    stats: dict = {}
    bias = {(s, sc): resid.bias(league, season, s, sc, BIAS_CORRECTION) for s in STATS for sc in SCOPES}
    for s in STATS:
        bt, btot = bias[(s, "team")], bias[(s, "total")]
        block = {"available": True,
                 "league_mean_home": round(poss_league * lm["rate"][s][0] / 100, 2),
                 "league_mean_away": round(poss_league * lm["rate"][s][1] / 100, 2),
                 "exp_home": round(e["h"][s] + bt, 2), "exp_away": round(e["a"][s] + bt, 2),
                 "exp_total": round(e["total"][s] + btot, 2), "bias_team": round(bt, 3),
                 "bias_total": round(btot, 3), "lines": {}}
        for scope in SCOPES:
            mk = market_key(s, scope)
            sd = resid.sd(league, season, s, scope, BIAS_CORRECTION) or \
                hist.league_sd(league, season, match_date, s, scope)
            fixed = tuple(lines.get(mk) or ())
            label = labels.get(mk, LABEL_REF)
            for side in (("h", "a") if scope == "team" else (None,)):
                mean = (e[side][s] if side else e["total"][s]) + bias[(s, scope)]
                tgs = [e["tg"][0 if side == "h" else 1]] if side else list(e["tg"])
                out = {}
                for ln in sorted(set(fixed) | {_round_half(mean)}):
                    pm = p_over(ln, mean, sd or 0.0)
                    pl = hist.league_rate(league, season, match_date, s, side, ln)
                    pt = None if pl is None else History.team_rate(tgs, s, side is None, ln, pl)
                    out[line_key(ln)] = {
                        "line": ln, "p_model": round(pm, 4),
                        **({"extra": True} if ln not in fixed else {}),     # añadida: no se gradúa
                        "p_league": None if pl is None else round(pl, 4),
                        "p_team": None if pt is None else round(pt, 4),
                        "diff_vs_league": None if pl is None else round(pm - pl, 4),
                        "league_n": round(lm["n"], 1),
                    }
                block["lines"][{"h": "home", "a": "away", None: "total"}[side]] = {
                    "market": mk, "label": LABEL_LOW_SAMPLE if low_sample else label,
                    "market_label": label, "highlight": label == LABEL_EDGE and not low_sample,
                    "distribution": "normal", "sd": round(sd, 3) if sd else None, "lines": out,
                    "main_line": main_line(out),
                }
        stats[s] = block
    return {"model_version": MODEL_VERSION, "league": league, "season": season, "match_date": match_date,
            "params": {"k": k, "weights": [W_CUR, W_PREV], "min_cur": MIN_CUR, "min_resid": MIN_RESID,
                       "bias_correction": BIAS_CORRECTION},
            "exp_poss": round(e["poss"], 2),
            "data_cutoff": max((g["date"] for g in used), default=None),
            "low_sample": low_sample, "teams": teams, "stats": stats}
