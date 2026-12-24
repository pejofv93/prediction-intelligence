"""
services/sports-agent/analyzers/nba_player_preview.py
Jugadores en las fichas de la NBA (np-v1) — modelo puro: sin red ni Firestore.
Decisión del usuario (10-dic-2026): puntos, rebotes, asistencias y triples por jugador, con línea
principal y % de más; quién juega por sus últimos partidos; ⭐ con la regla de la NBA (la de Europa).

Datos: el box score por jugador del «summary» de ESPN (público, sin clave), el mismo que ya lee la
carga de nba_games (que solo guarda los totales de equipo). game_from_summary lo convierte en un
registro compacto por partido. Solo fase regular (como el backtest de equipos de la NBA).

Modelo, por jugador y partido (walk-forward por día: solo partidos de días anteriores):
  - Juega si salió en al menos PLAYS_MIN_APPS de los PLAYS_LAST_N últimos partidos de su equipo, con
    MIN_AVG_MIN minutos de media en sus últimas MIN_LAST apariciones, y sus últimas PLAYS_LAST_N
    apariciones fueron todas con ese equipo (fuera los traspasados). Sin MIN_APPS apariciones en esta
    temporada y la anterior: muestra insuficiente (se calcula, nunca lleva ⭐).
  - Minutos esperados: media de sus últimas MIN_LAST apariciones (tope 48).
  - Ritmo por minuto (temporada actual peso 1, anterior 0,5) encogido hacia el de su posición
    (G, F, C) en la liga con K_MIN minutos ficticios.
  - Rival: lo que concede por partido en esa estadística frente a la media de la liga (encogido con
    OPP_K partidos de la media). Casa/fuera: cociente de la liga.
  - media = ritmo × minutos esperados × rival × casa/fuera.
  - P(más de x,5): binomial negativa con varianza = φ × media; φ por estadística sale de los residuos
    del modelo de los días anteriores (walk-forward; sin MIN_DISP_ROWS, PHI_DEFAULT).
Referencias del backtest (las dos de la regla), con la misma distribución y la misma φ (solo cambia
la media): la media por partido del propio jugador (mismos pesos) y la media por partido de los
titulares de su posición en la liga.
Líneas: alrededor de la media del propio jugador (no del modelo, para no elegirlas con él):
L0 = parte entera de su media + 0,5 y L0 ± LINE_STEP. La línea principal de la ficha es, de esas, la de
P(más) del modelo más cercana al 50 % (como en fútbol).
"""
from __future__ import annotations

import math
from collections import defaultdict, deque
from typing import Iterable, Optional

MODEL_VERSION = "np-v1"
LEAGUE = "NBA"
METRICS_DOC = f"{MODEL_VERSION}-{LEAGUE}_backtest"

STATS = ("pts", "reb", "ast", "fg3m")
MARKETS = {"pts_player": "pts", "reb_player": "reb", "ast_player": "ast", "fg3m_player": "fg3m"}
STAT_NAMES = {"pts": "Puntos", "reb": "Rebotes", "ast": "Asistencias", "fg3m": "Triples"}
LINE_STEP = {"pts": 4.0, "reb": 2.0, "ast": 2.0, "fg3m": 1.0}
POSITIONS = ("G", "F", "C")
_POS_MAP = {"PG": "G", "SG": "G", "G": "G", "SF": "F", "PF": "F", "F": "F", "C": "C"}

PLAYS_LAST_N, PLAYS_MIN_APPS = 3, 2
MIN_AVG_MIN = 15.0
MIN_LAST = 5
MIN_APPS = 5
MAX_MIN = 48.0
K_MIN = 200.0          # minutos ficticios al ritmo de la posición
OPP_K = 8.0            # partidos de la media de la liga
W_CUR, W_PREV = 1.0, 0.5
PHI_DEFAULT = {"pts": 2.0, "reb": 1.4, "ast": 1.4, "fg3m": 1.2}
PHI_MIN, PHI_MAX = 1.0, 5.0
MIN_DISP_ROWS = 500
SEASON_TYPE_RS = 2
LABEL_EDGE_NAME = "ventaja medida"     # = analyzers.match_preview.LABEL_EDGE (aquí sin importarlo: módulo puro)

EVAL_SEASONS = ("N2024", "N2025", "N2026")
RECENT_SEASONS = ("N2025", "N2026")
WARMUP_SEASONS = ("N2023",)
SEASONS = WARMUP_SEASONS + EVAL_SEASONS
# Euroliga (10-dic, decisión del usuario: la misma regla de ⭐ que la NBA): 2023-24 de calentamiento,
# se evalúan 2024-25 a la actual y las dos últimas juntas no pueden salir peor que las referencias.
LEAGUE_SEASONS = {
    "NBA": {"warmup": WARMUP_SEASONS, "eval": EVAL_SEASONS, "recent": RECENT_SEASONS},
    "EUR": {"warmup": ("E2023",), "eval": ("E2024", "E2025", "E2026"), "recent": ("E2025", "E2026")},
    # ACB (18-dic, decisión del usuario: recarga de TRES temporadas por allsportsapi2): 2024-25 de
    # calentamiento y se evalúan 2025-26 y la actual, que son también las recientes. Códigos de
    # highlightly_basket.season_code (A2026 = 2026-27), los mismos de las fichas de la ACB.
    "ACB": {"warmup": ("A2024",), "eval": ("A2025", "A2026"), "recent": ("A2025", "A2026")},
}


def seasons_of(league: str) -> dict:
    c = LEAGUE_SEASONS[league]
    return {**c, "all": c["warmup"] + c["eval"]}


def metrics_doc(league: str) -> str:
    """match_preview_metrics/np-v1-{liga}_backtest."""
    return f"{MODEL_VERSION}-{league}_backtest"


def prev_season(s: str) -> str:
    """'N2025' → 'N2024'; 'E2025' → 'E2024'."""
    head = s.rstrip("0123456789")
    return f"{head}{int(s[len(head):]) - 1}"


# ── ESPN summary → registro compacto ───────────────────────────────────────────

def _int(v) -> Optional[int]:
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def _minutes(v) -> int:
    """'34' o '34:12' → 34; vacío o '--' → 0."""
    return _int(str(v or "").split(":")[0]) or 0


def _made(v) -> Optional[int]:
    """'3-7' → 3."""
    parts = str(v or "").split("-")
    return _int(parts[0]) if len(parts) == 2 else None


def position(athlete: dict) -> Optional[str]:
    ab = str(((athlete or {}).get("position") or {}).get("abbreviation") or "").upper()
    return _POS_MAP.get(ab.split("-")[0])


def _players(block: dict) -> list[dict]:
    """statistics[0] de un equipo del box score → jugadores que jugaron."""
    out = []
    for st in block.get("statistics") or []:
        names = [str(x).upper() for x in (st.get("names") or st.get("labels") or [])]
        idx = {n: i for i, n in enumerate(names)}
        if not all(k in idx for k in ("MIN", "PTS", "REB", "AST", "3PT")):
            continue
        for a in st.get("athletes") or []:
            vals = a.get("stats") or []
            if a.get("didNotPlay") or len(vals) < len(names):
                continue
            ath = a.get("athlete") or {}
            mins = _minutes(vals[idx["MIN"]])
            row = {"pid": str(ath.get("id") or ""), "name": ath.get("displayName") or ath.get("shortName"),
                   "pos": position(ath), "start": bool(a.get("starter")), "min": min(mins, 70),
                   "pts": _int(vals[idx["PTS"]]), "reb": _int(vals[idx["REB"]]),
                   "ast": _int(vals[idx["AST"]]), "fg3m": _made(vals[idx["3PT"]])}
            if row["pid"] and mins > 0 and all(row[s] is not None for s in STATS):
                out.append(row)
        break
    return out


def game_from_summary(summary: dict, event_id: str, us_day: str, season: str) -> tuple[Optional[dict], Optional[str]]:
    """summary de ESPN → (registro, None) o (None, motivo). us_day 'YYYYMMDD' (día de EE. UU.)."""
    comp = (((summary or {}).get("header") or {}).get("competitions") or [{}])[0]
    if not (((comp.get("status") or {}).get("type") or {}).get("completed", True)):
        return None, "no_terminado"
    sides = {c.get("homeAway"): str((c.get("team") or {}).get("id") or "") for c in comp.get("competitors") or []}
    codes = {c.get("homeAway"): (c.get("team") or {}).get("abbreviation") for c in comp.get("competitors") or []}
    if not sides.get("home") or not sides.get("away"):
        return None, "sin_local_visitante"
    rec = {"gid": str(event_id), "season": season, "date": f"{us_day[:4]}-{us_day[4:6]}-{us_day[6:]}",
           "stype": ((summary.get("header") or {}).get("season") or {}).get("type")}
    for blk in ((summary.get("boxscore") or {}).get("players") or []):
        tid = str((blk.get("team") or {}).get("id") or "")
        side = next((k for k, v in sides.items() if v == tid and k in ("home", "away")), None)
        if side:
            rec[side] = {"tid": tid, "code": codes.get(side), "players": _players(blk)}
    if "home" not in rec or "away" not in rec:
        return None, "sin_box_score_de_jugadores"
    if not rec["home"]["players"] or not rec["away"]["players"]:
        return None, "box_score_vacio"
    return rec, None


# ── Distribución ───────────────────────────────────────────────────────────────

def nb_over(mu: float, phi: float, line: float) -> float:
    """P(Y > line) con Y de media mu y varianza phi·mu: binomial negativa (phi > 1) o Poisson."""
    if mu <= 0:
        return 0.0
    k_max = int(math.floor(line))
    if k_max < 0:
        return 1.0
    if phi <= 1.0 + 1e-9:
        term = math.exp(-mu)
        cdf = term
        for i in range(1, k_max + 1):
            term *= mu / i
            cdf += term
    else:
        r = mu / (phi - 1.0)
        p = r / (r + mu)
        term = math.exp(r * math.log(p))
        cdf = term
        for i in range(1, k_max + 1):
            term *= (i - 1 + r) / i * (1.0 - p)
            cdf += term
    return max(0.0, min(1.0, 1.0 - cdf))


def lines_for(base: float, stat: str) -> tuple[float, ...]:
    """Líneas alrededor de la media del jugador: L0 = parte entera + 0,5 y L0 ± LINE_STEP (≥ 0,5)."""
    l0 = math.floor(max(base, 0.0)) + 0.5
    d = LINE_STEP[stat]
    return tuple(sorted({x for x in (l0 - d, l0, l0 + d) if x >= 0.5}))


def main_line(probs: dict) -> Optional[float]:
    """Línea con P(más) más cercana al 50 % (empate: la más baja)."""
    return min(probs, key=lambda ln: (abs(probs[ln] - 0.5), ln)) if probs else None


# ── Historial walk-forward ─────────────────────────────────────────────────────

def _acc():
    return {s: 0.0 for s in STATS}


def _w(season: str, cur: str) -> float:
    return W_CUR if season == cur else W_PREV


class History:
    """Acumulados por temporada. update(g) después de predecir el día de g."""

    def __init__(self):
        self.player = defaultdict(lambda: defaultdict(lambda: {"n": 0, "min": 0.0, "sum": _acc()}))
        self.player_last = defaultdict(lambda: deque(maxlen=MIN_LAST))     # (fecha, minutos, equipo)
        self.player_pos: dict = {}
        self.names: dict = {}
        self.team_last = defaultdict(lambda: deque(maxlen=PLAYS_LAST_N))   # {pid: minutos}
        self.team_last_date: dict = {}
        self.conc = defaultdict(lambda: defaultdict(lambda: {"n": 0, "sum": _acc()}))   # equipo → temp
        self.league = defaultdict(lambda: {"n": 0, "sum": _acc(), "home": _acc(), "nh": 0,
                                           "away": _acc(), "na": 0})
        self.pos = defaultdict(lambda: {"min": 0.0, "sum": _acc(), "st_n": 0, "st_sum": _acc()})  # (temp, pos)

    def update(self, g: dict) -> None:
        s_ = g["season"]
        lg = self.league[s_]
        for side, opp in (("home", "away"), ("away", "home")):
            t, o = g[side], g[opp]
            tot = {s: sum(p[s] for p in t["players"]) for s in STATS}
            lg["n"] += 1
            lg["nh" if side == "home" else "na"] += 1
            c = self.conc[o["tid"]][s_]
            c["n"] += 1
            for s in STATS:
                lg["sum"][s] += tot[s]
                lg[side][s] += tot[s]
                c["sum"][s] += tot[s]
            self.team_last[t["tid"]].append({p["pid"]: p["min"] for p in t["players"]})
            self.team_last_date[t["tid"]] = g["date"]
            for p in t["players"]:
                acc = self.player[p["pid"]][s_]
                acc["n"] += 1
                acc["min"] += p["min"]
                for s in STATS:
                    acc["sum"][s] += p[s]
                self.player_last[p["pid"]].append((g["date"], p["min"], t["tid"]))
                if p.get("pos"):
                    self.player_pos[p["pid"]] = p["pos"]
                if p.get("name"):
                    self.names[p["pid"]] = p["name"]
                if p.get("pos") in POSITIONS:
                    pa = self.pos[(s_, p["pos"])]
                    pa["min"] += p["min"]
                    for s in STATS:
                        pa["sum"][s] += p[s]
                    if p.get("start"):
                        pa["st_n"] += 1
                        for s in STATS:
                            pa["st_sum"][s] += p[s]

    # ── consultas ──
    def same_team(self, pid, tid) -> bool:
        apps = list(self.player_last.get(pid) or [])[-PLAYS_LAST_N:]
        return bool(apps) and all(a[2] == tid for a in apps)

    def plays(self, tid, pid) -> bool:
        last = list(self.team_last.get(tid) or [])
        if len(last) < PLAYS_LAST_N or sum(1 for m in last if pid in m) < PLAYS_MIN_APPS:
            return False
        apps = list(self.player_last.get(pid) or [])
        return bool(apps) and sum(a[1] for a in apps) / len(apps) >= MIN_AVG_MIN and self.same_team(pid, tid)

    def candidates(self, tid) -> list:
        last = list(self.team_last.get(tid) or [])
        pids = {pid for m in last for pid in m}
        return sorted(pid for pid in pids if self.player_pos.get(pid) in POSITIONS and self.plays(tid, pid))

    def predict(self, season: str, side: str, tid, oid, pid) -> Optional[dict]:
        """{estadística: {mu, ref_player, ref_pos}} + muestra, o None si no hay con qué."""
        pos = self.player_pos.get(pid)
        if pos not in POSITIONS:
            return None
        seasons = (season, prev_season(season))
        accs = [(self.player[pid][s], _w(s, season)) for s in seasons if s in self.player[pid]]
        n_raw = sum(a["n"] for a, _ in accs)
        n_w = sum(a["n"] * w for a, w in accs)
        min_w = sum(a["min"] * w for a, w in accs)
        last = list(self.player_last.get(pid) or [])
        if not n_raw or not last or min_w <= 0:
            return None
        exp_min = min(MAX_MIN, sum(a[1] for a in last) / len(last))
        lgs = [(self.league[s], _w(s, season)) for s in seasons if s in self.league]
        poss = [(self.pos[(s, pos)], _w(s, season)) for s in seasons if (s, pos) in self.pos]
        concs = [(self.conc[oid][s], _w(s, season)) for s in seasons if s in self.conc[oid]]
        ln = sum(l["n"] * w for l, w in lgs)
        pmin = sum(p["min"] * w for p, w in poss)
        st_n = sum(p["st_n"] * w for p, w in poss)
        if not ln or not pmin or not st_n:
            return None
        out = {"low_sample": n_raw < MIN_APPS, "n_apps": n_raw, "exp_min": round(exp_min, 1),
               "last_date": last[-1][0], "pos": pos, "stats": {}}
        cn = sum(c["n"] * w for c, w in concs)
        nh = sum(l["nh"] * w for l, w in lgs)
        na = sum(l["na"] * w for l, w in lgs)
        for s in STATS:
            psum = sum(a["sum"][s] * w for a, w in accs)
            pos_rate = sum(p["sum"][s] * w for p, w in poss) / pmin
            rate = (psum + K_MIN * pos_rate) / (min_w + K_MIN)
            lmean = sum(l["sum"][s] * w for l, w in lgs) / ln
            if lmean <= 0:
                continue
            csum = sum(c["sum"][s] * w for c, w in concs)
            opp = ((csum + OPP_K * lmean) / (cn + OPP_K)) / lmean
            side_sum = sum(l[side][s] * w for l, w in lgs)
            side_n = nh if side == "home" else na
            side_f = (side_sum / side_n) / lmean if side_n else 1.0
            out["stats"][s] = {"mu": rate * exp_min * opp * side_f, "ref_player": psum / n_w,
                               "ref_pos": sum(p["st_sum"][s] * w for p, w in poss) / st_n}
        return out if out["stats"] else None


class Dispersion:
    """φ por estadística = Σ(y − media)² / Σ media de las predicciones del modelo de días anteriores."""

    def __init__(self):
        self.num, self.den, self.n = _acc(), _acc(), {s: 0 for s in STATS}

    def add(self, s: str, y: float, mu: float) -> None:
        if mu > 0:
            self.num[s] += (y - mu) ** 2
            self.den[s] += mu
            self.n[s] += 1

    def phi(self, s: str) -> float:
        if self.n[s] < MIN_DISP_ROWS or self.den[s] <= 0:
            return PHI_DEFAULT[s]
        return max(PHI_MIN, min(PHI_MAX, self.num[s] / self.den[s]))

    def as_dict(self) -> dict:
        return {s: round(self.phi(s), 3) for s in STATS}


class FixedPhi:
    """φ ya calculada (la del backtest guardado) con la interfaz de Dispersion."""

    def __init__(self, phi: Optional[dict] = None):
        self._phi = {s: float((phi or {}).get(s) or PHI_DEFAULT[s]) for s in STATS}

    def phi(self, s: str) -> float:
        return self._phi[s]


def player_markets(pred: dict, disp) -> dict:
    """{mercado: {mu, phi, lines: {línea: (p_modelo, p_jugador, p_posición)}}} de una predicción.
    disp: Dispersion (backtest, walk-forward) o FixedPhi (fichas)."""
    out = {}
    for mk, s in MARKETS.items():
        sp = pred["stats"].get(s)
        if sp is None:
            continue
        phi = disp.phi(s)
        out[mk] = {"mu": sp["mu"], "phi": phi, "l0": math.floor(max(sp["ref_player"], 0.0)) + 0.5,
                   "lines": {ln: (nb_over(sp["mu"], phi, ln), nb_over(sp["ref_player"], phi, ln),
                                  nb_over(sp["ref_pos"], phi, ln))
                             for ln in lines_for(sp["ref_player"], s)}}
    return out


def games_rs(records: Iterable[dict]) -> list[dict]:
    """Registros → solo fase regular, ordenados por fecha."""
    out = [g for g in records if g.get("stype") == SEASON_TYPE_RS and g.get("home") and g.get("away")]
    return sorted(out, key=lambda g: (g["date"], g["gid"]))


def backtest_rows(games: list[dict], eval_seasons: Iterable[str] = EVAL_SEASONS,
                  league: str = LEAGUE) -> tuple[list, list, dict, dict]:
    """Walk-forward por día. Filas (temporada, liga, mercado, línea, y, p_ref, p_modelo, partido)
    frente a la media del jugador y frente a la de su posición. Solo jugadores que cumplían la regla
    de «juega» antes del partido Y jugaron (si no juega, la apuesta se anula), sin muestra
    insuficiente, en eval_seasons. φ se aprende también en el calentamiento."""
    eval_seasons = set(eval_seasons)
    hist, disp = History(), Dispersion()
    rows_player, rows_pos = [], []
    counts: dict = defaultdict(int)
    by_day = defaultdict(list)
    for g in games:
        by_day[g["date"]].append(g)
    for day in sorted(by_day):
        pending = []                                    # residuos del día: entran en φ al acabar el día
        for g in by_day[day]:
            for side, opp in (("home", "away"), ("away", "home")):
                t, o = g[side], g[opp]
                played = {p["pid"]: p for p in t["players"]}
                for pid in hist.candidates(t["tid"]):
                    if pid not in played:
                        counts["no jugó (anulada)"] += g["season"] in eval_seasons
                        continue
                    pred = hist.predict(g["season"], side, t["tid"], o["tid"], pid)
                    if pred is None:
                        counts["sin historial"] += g["season"] in eval_seasons
                        continue
                    actual = played[pid]
                    for s, sp in pred["stats"].items():
                        pending.append((s, actual[s], sp["mu"]))
                    if g["season"] not in eval_seasons:
                        continue
                    if pred["low_sample"]:
                        counts["muestra insuficiente"] += 1
                        continue
                    counts["evaluados"] += 1
                    for mk, blk in player_markets(pred, disp).items():
                        y_val = actual[MARKETS[mk]]
                        for ln, (pm, pp_, ppos) in blk["lines"].items():
                            base = (g["season"], league, mk, ln, int(y_val > ln))
                            rows_player.append(base + (pp_, pm, g["gid"]))
                            rows_pos.append(base + (ppos, pm, g["gid"]))
        for g in by_day[day]:
            hist.update(g)
        for s, y, mu in pending:
            disp.add(s, y, mu)
    return rows_player, rows_pos, dict(counts), disp.as_dict()


# ── Fichas: sección Jugadores y píldora ────────────────────────────────────────
# Lesionados: listado público de ESPN (site.api.espn.com/.../nba/injuries, una petición por pasada).
# El id del jugador no viene en athlete.id (sale null): se saca del enlace de su ficha (/id/{n}/).
# «Out» y «Suspension» → fuera de la ficha; «Day-To-Day» → sale con «Duda» y nunca da píldora.

INJURIES_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries"
OUT_STATUSES = {"out", "suspension"}
MAX_PLAYERS = 5
PILL_MIN, PILL_MAX = 0.60, 0.90

# Calibración SOLO en la ficha (el backtest no cambia). 24-dic (OK del usuario): ajuste de Platt
# p' = σ(a + b·logit p) sobre P(más), parámetros del backtest np-v1 con todas las líneas, validado
# walk-forward (cada trozo corregido solo con lo anterior): puntos NBA y Euroliga, rebotes NBA.
# Sustituye a la compresión lineal provisional del tramo 0,8-1,0. Asistencias, triples, rebotes de
# la Euroliga (b ≈ 1) y ACB (sin medida) no se tocan.
PLATT = {("NBA", "pts"): (0.024, 0.823),
         ("EUR", "pts"): (0.038, 0.866),
         ("NBA", "reb"): (-0.036, 0.950)}
_P_EPS = 1e-6


def calibrate(p: float, league: Optional[str], stat: str) -> float:
    """P(más) de la ficha calibrada con Platt (solo los pares liga-estadística de PLATT)."""
    ab = PLATT.get((league, stat))
    if ab is None:
        return p
    q = min(max(p, _P_EPS), 1 - _P_EPS)
    z = ab[0] + ab[1] * math.log(q / (1 - q))
    return 1 / (1 + math.exp(-z))


def _athlete_id(ath: dict) -> str:
    import re
    if ath.get("id"):
        return str(ath["id"])
    for ln in ath.get("links") or []:
        m = re.search(r"/id/(\d+)", str(ln.get("href") or ""))
        if m:
            return m.group(1)
    return ""


def injuries_from_espn(data: Optional[dict]) -> dict:
    """{id de jugador: 'fuera' | 'duda'} del listado de lesionados de ESPN."""
    out = {}
    for team in (data or {}).get("injuries") or []:
        for i in team.get("injuries") or []:
            pid = _athlete_id(i.get("athlete") or {})
            st = str(i.get("status") or "").strip().lower()
            if pid and st:
                out[pid] = "fuera" if st in OUT_STATUSES else "duda"
    return out


def history_from(records: Iterable[dict], before: Optional[str] = None) -> History:
    """History con los partidos de fase regular anteriores a `before` (AAAA-MM-DD; None = todos)."""
    hist = History()
    for g in games_rs(records):
        if before is None or g["date"] < before:
            hist.update(g)
    return hist


def team_ids(records: Iterable[dict]) -> dict:
    """{abreviatura de ESPN: id de equipo} con el partido más reciente de cada uno."""
    out = {}
    for g in sorted(records, key=lambda x: x.get("date") or ""):
        for side in ("home", "away"):
            t = g.get(side) or {}
            if t.get("code") and t.get("tid"):
                out[t["code"]] = t["tid"]
    return out


def ficha_players(hist: History, disp, labels: dict, season: str, home_tid, away_tid, home_name: str,
                  away_name: str, injuries: Optional[dict] = None,
                  max_players: int = MAX_PLAYERS, league: Optional[str] = None) -> tuple[Optional[dict], Optional[dict]]:
    """(sección, píldora) de una ficha de la NBA.
    Sección: {"home": [...], "away": [...]}, hasta max_players por equipo (los de más minutos
    esperados); cada jugador {name, last_date, exp_min, low_sample, doubt, stats: {mercado: {mu, line,
    p, edge}}}: línea principal = la de P(más) más cercana al 50 % de las del backtest. Los «fuera» del
    listado de lesionados no salen. None si ningún equipo tiene jugadores.
    Píldora: como mucho 1 por partido, jugador sin muestra insuficiente ni duda, y solo en la línea de
    la media del propio jugador (L0, la «línea del mercado»; nunca 0,5) con P entre PILL_MIN y
    PILL_MAX; de todas, la de más P. (10-dic: con «la línea más alta entre 60 y 90 %», como en fútbol,
    salían solo líneas triviales — más de 0,5 asistencias al 88 %.)
    17-dic (criterio nuevo del usuario: la ⭐ es solo una marca): entran todos los mercados, no solo
    los de ⭐. La píldora lleva "edge" (¿mercado con ⭐?) y, si la mejor no lo está pero hay alguna
    con ⭐, la mejor con ⭐ en "edge_best" (Telegram la usa mientras siga con el criterio «solo ⭐»).
    league: "NBA", "EUR" o "ACB" para la calibración (calibrate); None = sin calibrar."""
    injuries = injuries or {}
    out: dict = {"home": [], "away": []}
    best = best_edge = None
    for side, tid, oid, team in (("home", home_tid, away_tid, home_name), ("away", away_tid, home_tid, away_name)):
        rows = []
        for pid in hist.candidates(tid):
            status = injuries.get(pid)
            if status == "fuera":
                continue
            pred = hist.predict(season, side, tid, oid, pid)
            if pred is None:
                continue
            stats = {}
            for mk, blk in player_markets(pred, disp).items():
                probs = {ln: calibrate(v[0], league, MARKETS[mk]) for ln, v in blk["lines"].items()}
                ml = main_line(probs)
                if ml is None:
                    continue
                edge = labels.get(mk) == LABEL_EDGE_NAME
                stats[mk] = {"mu": round(blk["mu"], 1), "line": ml, "p": round(probs[ml], 3), "edge": edge}
                ln = blk["l0"]
                p = probs.get(ln)
                if (p is not None and ln > 0.5 and PILL_MIN <= p <= PILL_MAX
                        and not pred["low_sample"] and status != "duda"):
                    cand = {"player": hist.names.get(pid, "?"), "team": team, "stat": MARKETS[mk],
                            "line": ln, "p": round(p, 3), "edge": edge}
                    if best is None or p > best["p"]:
                        best = cand
                    if edge and (best_edge is None or p > best_edge["p"]):
                        best_edge = cand
            if stats:
                name = hist.names.get(pid, "?")
                rows.append((-pred["exp_min"], name, {"name": name, "last_date": pred["last_date"],
                                                      "exp_min": pred["exp_min"],
                                                      "low_sample": bool(pred["low_sample"]),
                                                      "doubt": status == "duda", "stats": stats}))
        out[side] = [r[2] for r in sorted(rows, key=lambda r: (r[0], r[1]))[:max_players]]
    if best is not None and not best["edge"] and best_edge is not None:
        best = {**best, "edge_best": best_edge}
    return (out if (out["home"] or out["away"]) else None), best


# ── Euroliga: boxscore de live.euroleague.net + posiciones ─────────────────────
# Boxscore (sin clave): Stats[i].PlayersStats[] con Player_ID ('P007200   '), Player ('LARKIN, SHANE'),
# IsStarter, IsPlaying, Minutes ('33:21' | 'DNP'), Points, TotalRebounds, Assistances, FieldGoalsMade3.
# No trae la posición ni el lado: la posición sale de api-live.euroleague.net/v2/competitions/E/seasons/
# {temporada}/people?personType=J (positionName Guard/Forward/Center; person.code = Player_ID sin la P)
# y el lado, de los puntos del feed. Equipo = código del feed (el mismo de las fichas).

EUR_PEOPLE_URL = "https://api-live.euroleague.net/v2/competitions/E/seasons/{season}/people?personType=J"
_EUR_POS = {"guard": "G", "forward": "F", "center": "C"}


def eur_positions(people) -> dict:
    """Respuesta de people?personType=J → {código de jugador: G|F|C}."""
    rows = people.get("data", []) if isinstance(people, dict) else (people or [])
    out = {}
    for r in rows:
        code = str(((r or {}).get("person") or {}).get("code") or "").strip()
        pos = _EUR_POS.get(str(r.get("positionName") or "").strip().lower())
        if code and pos:
            out[code] = pos
    return out


def _eur_name(raw: str) -> str:
    """'LARKIN, SHANE' → 'Shane Larkin'."""
    last, _, first = str(raw or "").partition(",")
    return " ".join(x.strip().title() for x in (first, last) if x.strip()) or "?"


def _eur_players(stats: dict, positions: dict) -> list[dict]:
    out = []
    for p in stats.get("PlayersStats") or []:
        pid = str(p.get("Player_ID") or "").strip().lstrip("P")
        mins = _minutes(p.get("Minutes")) if str(p.get("Minutes") or "").upper() != "DNP" else 0
        if not pid or mins <= 0:              # IsPlaying = en pista al final, no «jugó»
            continue
        row = {"pid": pid, "name": _eur_name(p.get("Player")), "pos": positions.get(pid),
               "start": bool(p.get("IsStarter")), "min": min(mins, 70),
               "pts": _int(p.get("Points")), "reb": _int(p.get("TotalRebounds")),
               "ast": _int(p.get("Assistances")), "fg3m": _int(p.get("FieldGoalsMade3"))}
        if all(row[s] is not None for s in STATS):
            out.append(row)
    return out


def game_from_eur(game: dict, box: dict, positions: dict) -> tuple[Optional[dict], Optional[str]]:
    """Partido del feed de la Euroliga + boxscore → (registro, None) o (None, motivo).
    stype: 2 = fase regular (RS), 3 = el resto (play-in, playoffs, Final Four)."""
    if str(game.get("status") or "").lower() != "result":
        return None, "no_terminado"
    stats = (box or {}).get("Stats") or []
    if len(stats) != 2:
        return None, "boxscore_sin_equipos"
    home, away = game.get("home") or {}, game.get("away") or {}
    pts = [_int(((s.get("totr") or {}).get("Points"))) for s in stats]
    hs, as_ = _int(home.get("score")), _int(away.get("score"))
    if (pts[0], pts[1]) == (hs, as_):
        h, a = stats
    elif (pts[1], pts[0]) == (hs, as_):
        a, h = stats
    else:
        return None, "puntos_no_cuadran"
    if not home.get("code") or not away.get("code") or not game.get("date"):
        return None, "sin_codigo_o_fecha"
    season = (game.get("season") or {}).get("code") or str(game.get("identifier", "_")).split("_")[0]
    phase = (game.get("phaseType") or {}).get("code")
    rec = {"gid": str(game.get("code")), "season": season, "date": str(game["date"])[:10],
           "stype": SEASON_TYPE_RS if phase == "RS" else 3,
           "home": {"tid": home["code"], "code": home["code"], "players": _eur_players(h, positions)},
           "away": {"tid": away["code"], "code": away["code"], "players": _eur_players(a, positions)}}
    if not rec["home"]["players"] or not rec["away"]["players"]:
        return None, "box_score_vacio"
    return rec, None


# ── ACB: allsportsapi2 (RapidAPI, espejo de Sofascore) ─────────────────────────
# Prueba del 18-dic (run 50281992858): /api/basketball/match/{id}/lineups trae home/away.players[] con
# player{id, name, position}, substitute y statistics{secondsPlayed, points, rebounds, assists,
# threePointsMade, …} en 23 de 23 jugadores. El partido (equipos, marcador, fecha, ronda) sale del
# listado /api/basketball/tournament/264/season/{id}/matches/last/{página}.
# Equipo = id de Sofascore (tid y code); las fichas de la ACB llevan el de Highlightly, así que las
# une el nombre (acb_team_key).

ACB_SOFASCORE_TOURNAMENT = 264


def acb_season_code(year: str) -> Optional[str]:
    """Etiqueta 'year' de /seasons de Sofascore → código de temporada: '26/27' → 'A2026'."""
    head = str(year or "").split("/")[0].strip()
    if not head.isdigit():
        return None
    y = int(head)
    return f"A{2000 + y if y < 100 else y}"


def _acb_position(raw) -> Optional[str]:
    """'G', 'F', 'C', 'PG', 'SF', 'G-F', 'GF'… → G | F | C (la primera)."""
    s = str(raw or "").strip().upper()
    if not s:
        return None
    tok = s.replace("/", "-").replace(" ", "-").split("-")[0]
    if tok in _POS_MAP:
        return _POS_MAP[tok]
    return tok[0] if tok[0] in POSITIONS else None


def acb_is_playoff(event: dict) -> bool:
    """¿Partido fuera de la fase regular? La fase regular trae roundInfo solo con «round»; los
    playoffs, un nombre o cupRoundType (o «playoff» en el nombre del torneo)."""
    ri = (event or {}).get("roundInfo") or {}
    if ri.get("name") or ri.get("cupRoundType"):
        return True
    tname = str(((event or {}).get("tournament") or {}).get("name") or "").lower()
    return "playoff" in tname or "play-off" in tname or "final" in tname


def _acb_players(block: dict) -> tuple[list[dict], int]:
    """(jugadores que jugaron, suma de puntos de TODOS los de la lista)."""
    out, total = [], 0
    for p in (block or {}).get("players") or []:
        st = p.get("statistics") or {}
        pts = _int(st.get("points"))
        total += pts or 0
        pl = p.get("player") or {}
        pid = str(pl.get("id") or "")
        secs = _int(st.get("secondsPlayed")) or 0
        if not pid or secs <= 0:
            continue
        row = {"pid": pid, "name": pl.get("name") or pl.get("shortName"), "pos": _acb_position(pl.get("position")),
               "start": p.get("substitute") is False, "min": min(secs // 60, 70),
               "pts": pts, "reb": _int(st.get("rebounds")), "ast": _int(st.get("assists")),
               "fg3m": _int(st.get("threePointsMade"))}
        if all(row[s] is not None for s in STATS):
            out.append(row)
    return out, total


def game_from_allsports(event: dict, lineups: dict, season: str) -> tuple[Optional[dict], Optional[str]]:
    """Evento del listado + lineups de allsportsapi2 → (registro, None) o (None, motivo).
    stype: 2 = fase regular, 3 = playoffs. Comprueba que los puntos de los jugadores sumen el marcador."""
    from datetime import datetime, timezone
    if ((event or {}).get("status") or {}).get("type") != "finished":
        return None, "no_terminado"
    ht, at = event.get("homeTeam") or {}, event.get("awayTeam") or {}
    if not ht.get("id") or not at.get("id") or not event.get("startTimestamp"):
        return None, "sin_equipos"
    rec = {"gid": str(event.get("id")), "season": season,
           "date": datetime.fromtimestamp(int(event["startTimestamp"]), tz=timezone.utc).strftime("%Y-%m-%d"),
           "stype": 3 if acb_is_playoff(event) else SEASON_TYPE_RS}
    for side, team, score in (("home", ht, event.get("homeScore")), ("away", at, event.get("awayScore"))):
        players, total = _acb_players((lineups or {}).get(side) or {})
        if not players:
            return None, "box_score_vacio"
        if total != _int((score or {}).get("current")):
            return None, "puntos_no_cuadran"
        rec[side] = {"tid": str(team["id"]), "code": str(team["id"]), "name": team.get("name"),
                     "players": players}
    return rec, None


# ── ACB: equipo de Sofascore (historial) ↔ equipo de Highlightly (fichas), por nombre ──────────
# Los patrocinadores cambian el nombre según la fuente y la temporada («Dreamland Gran Canaria» /
# «Gran Canaria», «Surne Bilbao Basket» / «Bilbao»): cada club tiene palabras que solo usa él. Se
# mira en orden (Gran Canaria antes que «canarias», que es el CB Canarias de Tenerife). Sin palabra
# conocida, el nombre normalizado entero.
ACB_TEAM_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("real_madrid", ("real madrid",)),
    ("barcelona", ("barcelona", "barca")),
    ("valencia", ("valencia",)),
    ("unicaja", ("unicaja", "malaga")),
    ("baskonia", ("baskonia", "vitoria", "saski")),
    ("murcia", ("murcia",)),
    ("gran_canaria", ("gran canaria", "dreamland", "herbalife")),
    ("tenerife", ("tenerife", "la laguna", "canarias", "iberostar", "lenovo")),
    ("joventut", ("joventut", "badalona", "penya")),
    ("manresa", ("manresa",)),
    ("bilbao", ("bilbao",)),
    ("zaragoza", ("zaragoza",)),
    ("girona", ("girona",)),
    ("breogan", ("breogan", "lugo")),
    ("granada", ("granada", "coviran")),
    ("lleida", ("lleida", "lerida")),
    ("andorra", ("andorra",)),
    ("burgos", ("burgos",)),
    ("coruna", ("coruna", "leyma")),
    ("obradoiro", ("obradoiro", "santiago", "monbus")),
    ("fuenlabrada", ("fuenlabrada",)),
    ("estudiantes", ("estudiantes",)),
    ("palencia", ("palencia",)),
    ("betis", ("betis", "sevilla")),
    ("valladolid", ("valladolid",)),
    ("alicante", ("lucentum", "alicante")),
    ("menorca", ("menorca",)),
)


def _norm_name(name) -> str:
    import re
    import unicodedata
    s = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode().lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


def acb_team_key(name) -> str:
    """Clave del club de la ACB a partir de su nombre en cualquier fuente ('' si no hay nombre)."""
    n = _norm_name(name)
    if not n:
        return ""
    padded = f" {n} "
    for key, words in ACB_TEAM_WORDS:
        if any(f" {w} " in padded for w in words):
            return key
    return n


def acb_team_ids(records: Iterable[dict]) -> dict:
    """{clave del club: id de Sofascore} con el partido más reciente de cada uno."""
    out = {}
    for g in sorted(records, key=lambda x: x.get("date") or ""):
        for side in ("home", "away"):
            t = g.get(side) or {}
            k = acb_team_key(t.get("name"))
            if k and t.get("tid"):
                out[k] = t["tid"]
    return out
