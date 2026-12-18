"""
services/sports-agent/analyzers/player_preview.py
Jugadores en las fichas de fútbol de Tendencias (pp-v1) — modelo puro: sin red ni Firestore.
Decisión del usuario (28-nov-2026): remates totales, a puerta, fuera, goles y asistencias por
jugador, con línea principal y % de más; quién juega por minutos recientes, enseñando la fecha del
último partido; ⭐ con la regla de Europa; en Telegram como mucho 1 píldora de jugador por partido.

Datos: hl_match_players (box score de Highlightly de las 8 ligas, temporadas 2023/24 a la actual).
Solo en la web privada y en Telegram (los términos de Highlightly prohíben exponerlos como API o
exportación).

Modelo, por jugador y partido (walk-forward por fecha: solo partidos de días anteriores):
  - Juega si fue titular en al menos 2 de los 3 últimos partidos de liga de su equipo y jugó en el
    último (PLAYS_*). Sin al menos MIN_APPS apariciones en esta temporada y la anterior: muestra
    insuficiente (se calcula, nunca lleva ⭐).
  - Minutos esperados: media de sus últimas MIN_LAST apariciones (tope 90).
  - Ritmo por 90 minutos en esta temporada y la anterior, encogido hacia el de su posición en la liga
    (RATE_K noventas de la posición).
  - Rival: lo que concede por partido en esa estadística frente a la media de la liga (encogido con
    OPP_K partidos de la media). Casa/fuera: cociente de la liga.
  - λ = ritmo × minutos/90 × rival × casa/fuera; P(más de la línea) con Poisson.
Referencias del backtest (las dos de la regla): la media por partido del propio jugador (mismo
historial) y la media por partido de su posición en la liga (titulares).
Remates fuera = totales − a puerta (la misma definición en todos los partidos; el campo propio de
Highlightly solo está en los docs con fields_version 2). Asistencias: solo docs con fields_version 2.

Mercados nuevos (17-dic-2026, NEW_MARKETS, interruptor NEW_MARKETS_LIVE apagado): marca o asiste
(goles + asistencias, línea 0,5 = P(gol o asistencia ≥ 1)), recibe tarjeta (amarillas + rojas), faltas
cometidas y recibidas, y paradas del portero (solo porteros: gk_candidates, misma regla de «juega»;
referencia de posición = porteros titulares de la liga). Mismo modelo y misma regla de ⭐. El backtest
mide antes la cobertura de los campos (data_coverage) y deja fuera los que no llegan a COVERAGE_MIN.

Europa y copas (9-dic-2026, decisión del usuario: SOLO referencia, sin ⭐ ni píldora de jugador):
ref_players. Cada equipo con su liga (la de su último partido de liga en el historial, por id de
Highlightly) y el rival con la suya: el factor del rival es lo que concede en SU liga frente a la media
de SU liga. Casa/fuera y posición: los de la liga del jugador. Quién juega: la misma regla, pero con los
últimos partidos del equipo contando liga y Europa (alineaciones de Europa si están cargadas): así una
rotación reciente en Europa cuenta. Sin alineaciones de Europa, la regla de liga.
"""
import math
from collections import defaultdict, deque
from typing import Iterable, Optional

MODEL_VERSION = "pp-v1"
METRICS_DOC = "pp-v1_backtest"

# mercado → (estadística, líneas fijas)
BASE_MARKETS: dict[str, tuple[str, tuple[float, ...]]] = {
    "shots_player": ("shots", (0.5, 1.5, 2.5, 3.5)),
    "sot_player": ("sot", (0.5, 1.5, 2.5)),
    "off_player": ("off", (0.5, 1.5, 2.5)),
    "goals_player": ("goals", (0.5, 1.5)),
    "assists_player": ("assists", (0.5,)),
}
BASE_STATS = ("shots", "sot", "off", "goals", "assists")
# Mercados nuevos (17-dic-2026, punto 5 del usuario): marca o asiste (goles + asistencias ≥ 1; solo
# docs con fields_version 2, como las asistencias), recibe tarjeta (amarillas + rojas: cardsSecondYellow
# no se guarda porque copia cardsYellow), faltas cometidas y recibidas (fouledOthers / fouledByOthers) y
# paradas del portero (goalsSaved; solo porteros, y solo si el backtest mide cobertura ≥ 90 %).
# Todos con el mismo modelo (ritmo por 90 encogido hacia su posición × minutos × rival × casa/fuera).
# NEW_MARKETS_LIVE ENCENDIDO el 18-dic (OK del usuario; backtest 17-dic: ⭐ ga, faltas c/r y paradas,
# tarjeta sin ⭐; memoria medida por debajo del 80 % de 512Mi). El backtest los evalúa siempre (ALL_MARKETS).
NEW_MARKETS: dict[str, tuple[str, tuple[float, ...]]] = {
    "ga_player": ("ga", (0.5,)),
    "cards_player": ("cards", (0.5,)),
    "fouls_c_player": ("fouls_c", (0.5, 1.5, 2.5)),
    "fouls_d_player": ("fouls_d", (0.5, 1.5, 2.5)),
    "saves_player": ("saves", (1.5, 2.5, 3.5, 4.5)),
}
NEW_STATS = ("ga", "cards", "fouls_c", "fouls_d", "saves")
NEW_MARKETS_LIVE = True
ALL_MARKETS = {**BASE_MARKETS, **NEW_MARKETS}
ALL_STATS = BASE_STATS + NEW_STATS
MARKETS = ALL_MARKETS if NEW_MARKETS_LIVE else BASE_MARKETS
STATS = ALL_STATS if NEW_MARKETS_LIVE else BASE_STATS
STAT_NAMES = {"shots": "Remates", "sot": "A puerta", "off": "Fuera", "goals": "Goles", "assists": "Asistencias",
              "ga": "Marca o asiste", "cards": "Tarjeta", "fouls_c": "Faltas cometidas",
              "fouls_d": "Faltas recibidas", "saves": "Paradas"}
POSITIONS = ("Defender", "Midfielder", "Forward")      # porteros fuera (salvo paradas)
GK = "Goalkeeper"
GK_STATS = ("saves",)                                   # solo porteros; los de campo no las llevan
PLAYS_LAST_N, PLAYS_MIN_STARTS = 3, 2
MIN_LAST = 5
MIN_APPS = 5
RATE_K = 4.0          # noventas de la posición
OPP_K = 8.0           # partidos de la media de la liga
EVAL_SEASONS = ("2425", "2526", "2627")
RECENT_SEASONS = ("2526", "2627")
SEASONS = ("2324", "2425", "2526", "2627")


def prev_season(s: str) -> str:
    """'2526' → '2425'."""
    a = int(s[:2]) - 1
    return f"{a:02d}{a + 1:02d}"


def row_stats(p: dict, fields_version: int, stats: tuple = None) -> dict:
    """Fila de jugador de hl_match_players → {estadística: valor o None si no hay dato}, solo las de
    `stats` (None = STATS)."""
    stats = STATS if stats is None else stats
    shots, sot = int(p.get("shots_total") or 0), int(p.get("shots_on_target") or 0)
    goals = int(p.get("goals") or 0)
    assists = int(p.get("assists") or 0) if fields_version >= 2 and "assists" in p else None
    out = {"shots": shots, "sot": sot, "off": max(shots - sot, 0), "goals": goals, "assists": assists}
    if any(s in NEW_STATS for s in stats):
        out.update({
            "ga": None if assists is None else goals + assists,
            "cards": int(p.get("yellows") or 0) + int(p.get("reds") or 0) if "yellows" in p else None,
            "fouls_c": int(p.get("fouls_committed") or 0) if "fouls_committed" in p else None,
            "fouls_d": int(p.get("fouls_drawn") or 0) if "fouls_drawn" in p else None,
            "saves": int(p.get("saves") or 0) if "saves" in p else None,
        })
    return {s: out[s] for s in stats}


# ── Lado ausente (18-dic-2026, decisión del usuario) ──────────────────────────────────────────────
# «Un campo que no manda Highlightly queda como ausente y ese lado no entra en el cálculo de ese
# mercado.» Lado = un equipo en un partido. Un lado ausente para una estadística no entra en ella ni como
# historial (medias del jugador, de su posición, de la liga y lo que concede el rival) ni como partido
# evaluado; sus otras estadísticas siguen igual.
#   Docs con fields_present (colector desde el 18-dic): ausente si falta alguno de los campos que usa,
#     SOLO en remates/a puerta/fuera, faltas cometidas, faltas recibidas y paradas (estas, además, con
#     a puerta del rival − goles del rival ≥ 1). Marca o asiste y tarjeta nunca, por la lista.
#   Docs anteriores (el colector guardaba 0 lo que no llegaba): por ceros imposibles del equipo:
#     remates totales 0 → remates, a puerta y fuera; faltas cometidas 0 → faltas cometidas; faltas
#     recibidas 0 → faltas recibidas; paradas 0 con (a puerta del rival − goles del rival) ≥ 1 → paradas.
#     Goles, asistencias (marca o asiste) y tarjetas NO se pueden inferir (0 es posible): como antes.
STAT_FIELDS: dict[str, tuple[str, ...]] = {
    "shots": ("shots_total",), "sot": ("shots_on_target",), "off": ("shots_total", "shots_on_target"),
    "goals": ("goals",), "assists": ("assists",), "ga": ("goals", "assists"), "cards": ("yellows", "reds"),
    "fouls_c": ("fouls_committed",), "fouls_d": ("fouls_drawn",), "saves": ("saves",),
}
# Estadísticas en las que un 0 del equipo es imposible: las únicas que pueden quedar ausentes.
INFERABLE_STATS = ("shots", "sot", "off", "fouls_c", "fouls_d", "saves")
_TOT_KEYS = ("shots_total", "shots_on_target", "goals", "saves", "fouls_committed", "fouls_drawn")


def _side_totals(team: dict) -> dict:
    """Totales del equipo con los jugadores que jugaron (el 0 guardado cuenta como 0)."""
    tot = dict.fromkeys(_TOT_KEYS, 0)
    for p in team.get("players") or []:
        if int(p.get("minutes") or 0) > 0:
            for k in _TOT_KEYS:
                tot[k] += int(p.get(k) or 0)
    return tot


def side_absent(team: dict, rival: dict, stats: Iterable[str] = None) -> set:
    """Estadísticas (de `stats`; None = ALL_STATS) para las que este lado no tiene dato. team y rival:
    equipos de un doc de hl_match_players (o de unproject_box). Puro."""
    stats = set(ALL_STATS if stats is None else stats)
    tot, rtot = _side_totals(team), _side_totals(rival)
    fp = team.get("fields_present")
    if fp is not None:
        # Solo en los mercados donde un 0 del equipo es imposible (decisión del usuario, 18-dic): si la API
        # omitiera un campo cuando vale 0, goles/asistencias/tarjetas saldrían ausentes justo en los lados
        # con 0. Marca o asiste y tarjeta nunca quedan ausentes por la lista.
        fp = set(fp)
        out = {s for s in INFERABLE_STATS if any(f not in fp for f in STAT_FIELDS[s])}
        if "saves" in out and rtot["shots_on_target"] - rtot["goals"] < 1:
            out.discard("saves")
        return out & stats
    out = set()
    if tot["shots_total"] == 0:
        out |= {"shots", "sot", "off"}
    if tot["fouls_committed"] == 0:
        out.add("fouls_c")
    if tot["fouls_drawn"] == 0:
        out.add("fouls_d")
    if tot["saves"] == 0 and rtot["shots_on_target"] - rtot["goals"] >= 1:
        out.add("saves")
    return out & stats


def side_has(team: dict, rival: dict, market: str) -> bool:
    """¿Tiene dato este lado para el mercado (shots_player…) o la estadística (shots…)?"""
    s = ALL_MARKETS[market][0] if market in ALL_MARKETS else market
    return s not in side_absent(team, rival, (s,))


def games_from_docs(docs: Iterable[dict], stats: tuple = None) -> list[dict]:
    """Docs de hl_match_players → partidos ordenados por fecha con lo que usa el modelo (las
    estadísticas de `stats`; None = STATS). Lado ausente para una estadística (side_absent): todos sus
    jugadores con None en ella (fuera del historial y de la evaluación) y la lista en "absent"."""
    stats = STATS if stats is None else stats
    out = []
    for d in docs:
        teams = d.get("teams") or []
        if len(teams) != 2 or not d.get("date") or not d.get("season") or not d.get("div"):
            continue
        fv = int(d.get("fields_version") or 1)
        sides = {}
        for i, t in enumerate(teams):
            absent = tuple(sorted(side_absent(t, teams[1 - i], stats)))
            players = []
            for p in t.get("players") or []:
                if not p.get("player_id") or int(p.get("minutes") or 0) <= 0:
                    continue
                st = row_stats(p, fv, stats)
                for s in absent:
                    st[s] = None
                players.append({"pid": p["player_id"], "name": p.get("name"), "pos": p.get("position"),
                                "start": not p.get("is_substitute"), "min": min(int(p["minutes"]), 120),
                                "st": st})
            sides[t.get("side")] = {"team_id": t.get("team_id"), "team": t.get("team"), "players": players,
                                    "absent": absent}
        if set(sides) != {"home", "away"}:
            continue
        for side, opp in (("home", "away"), ("away", "home")):
            tot = {}
            for s in stats:
                vals = [p["st"][s] for p in sides[side]["players"]]
                tot[s] = None if any(v is None for v in vals) else sum(vals)
            sides[side]["tot"] = tot
        out.append({"match_id": d.get("match_id"), "div": d["div"], "season": str(d["season"]),
                    "date": str(d["date"])[:10], "home": sides["home"], "away": sides["away"]})
    return sorted(out, key=lambda g: (g["date"], str(g["match_id"])))


def poisson_over(lam: float, line: float) -> float:
    """P(X > line) con X ~ Poisson(λ)."""
    k = int(math.floor(line))
    term = math.exp(-lam)
    cdf = term
    for i in range(1, k + 1):
        term *= lam / i
        cdf += term
    return max(0.0, min(1.0, 1.0 - cdf))


def _acc(stats: tuple = None):
    return {s: 0.0 for s in (STATS if stats is None else stats)}


class History:
    """Acumulados walk-forward por temporada. update(g) después de predecir el día de g.
    stats: estadísticas que lleva (None = STATS; el backtest de los mercados nuevos pasa ALL_STATS y
    los partidos tienen que traerlas: games_from_docs(docs, stats))."""

    def __init__(self, stats: tuple = None):
        self.stats = STATS if stats is None else tuple(stats)
        _acc_ = lambda: _acc(self.stats)  # noqa: E731
        self.player = defaultdict(lambda: defaultdict(lambda: {"n": 0, "min": 0.0, "sum": _acc_(), "n_ok": _acc_()}))
        self.player_last = defaultdict(lambda: deque(maxlen=MIN_LAST))    # (fecha, minutos, equipo)
        self.player_pos = {}
        self.team_last = defaultdict(lambda: deque(maxlen=PLAYS_LAST_N))  # {pid: titular}
        self.team_last_dates = defaultdict(lambda: deque(maxlen=PLAYS_LAST_N))   # fechas de team_last
        self.team_last_date = {}
        self.team_div = {}                                                   # liga del último partido
        self.conc = defaultdict(lambda: defaultdict(lambda: {"n": _acc_(), "sum": _acc_()}))  # equipo→temp
        self.league = defaultdict(lambda: {"n": _acc_(), "sum": _acc_(), "home": _acc_(), "nh": _acc_(),
                                           "away": _acc_(), "na": _acc_()})                    # (div, temp)
        self.pos = defaultdict(lambda: {"min": _acc_(), "sum": _acc_(), "apps": _acc_()})       # (div, temp, pos)
        self._gk = any(s in GK_STATS for s in self.stats)

    def update(self, g: dict) -> None:
        key = (g["div"], g["season"])
        for side, opp in (("home", "away"), ("away", "home")):
            t, o = g[side], g[opp]
            lg = self.league[key]
            for s in self.stats:
                v = t["tot"][s]
                if v is None:
                    continue
                lg["sum"][s] += v
                lg["n"][s] += 1
                lg[side][s] += v
                lg["nh" if side == "home" else "na"][s] += 1
                c = self.conc[o["team_id"]][g["season"]]
                c["sum"][s] += v
                c["n"][s] += 1
            self.team_last[t["team_id"]].append({p["pid"]: p["start"] for p in t["players"]})
            self.team_last_dates[t["team_id"]].append(g["date"])
            self.team_last_date[t["team_id"]] = g["date"]
            self.team_div[t["team_id"]] = g["div"]
            for p in t["players"]:
                acc = self.player[p["pid"]][g["season"]]
                acc["n"] += 1
                acc["min"] += p["min"]
                for s in self.stats:
                    v = p["st"].get(s)          # .get: partidos armados sin las estadísticas nuevas
                    if v is not None:
                        acc["sum"][s] += v
                        acc["n_ok"][s] += 1
                self.player_last[p["pid"]].append((g["date"], p["min"], t["team_id"]))
                if p["pos"]:
                    self.player_pos[p["pid"]] = p["pos"]
                if p["start"] and (p["pos"] in POSITIONS or (self._gk and p["pos"] == GK)):
                    pa = self.pos[(g["div"], g["season"], p["pos"])]
                    for s in self.stats:
                        if p["st"][s] is not None:
                            pa["sum"][s] += p["st"][s]
                            pa["min"][s] += p["min"]
                            pa["apps"][s] += 1

    # ── consultas ──
    def plays(self, team_id, pid) -> bool:
        last = list(self.team_last.get(team_id) or [])
        if len(last) < PLAYS_LAST_N:
            return False
        starts = sum(1 for m in last if m.get(pid))
        return starts >= PLAYS_MIN_STARTS and pid in last[-1]

    def same_team(self, pid, team_id) -> bool:
        """Sus últimas PLAYS_LAST_N apariciones de liga (box score, por id de equipo, no por nombre)
        fueron todas con este equipo: fuera los traspasados que aún salen en partidos del anterior."""
        apps = list(self.player_last.get(pid) or [])[-PLAYS_LAST_N:]
        return bool(apps) and all(a[2] == team_id for a in apps)

    def recent_apps(self, pid, n: int = PLAYS_LAST_N) -> list[tuple]:
        """[(fecha, minutos, id de equipo)] de sus últimas n apariciones de liga."""
        return list(self.player_last.get(pid) or [])[-n:]

    def candidates(self, team_id) -> list:
        """Jugadores de campo que cumplen la regla de «juega» (de los últimos partidos del equipo) y
        cuyas últimas apariciones fueron todas con este equipo."""
        last = list(self.team_last.get(team_id) or [])
        pids = {pid for m in last for pid in m}
        return sorted(pid for pid in pids if self.player_pos.get(pid) in POSITIONS and self.plays(team_id, pid)
                      and self.same_team(pid, team_id))

    def gk_candidates(self, team_id) -> list:
        """Porteros con la misma regla de «juega» (titular en 2 de los 3 últimos y jugó en el último) y
        mismo equipo. Solo si el historial lleva paradas (si no, lista vacía)."""
        if not self._gk:
            return []
        last = list(self.team_last.get(team_id) or [])
        pids = {pid for m in last for pid in m}
        return sorted(pid for pid in pids if self.player_pos.get(pid) == GK and self.plays(team_id, pid)
                      and self.same_team(pid, team_id))

    def _two(self, d: dict, season: str):
        return [d[s] for s in (season, prev_season(season)) if s in d]

    def predict(self, div: str, season: str, side: str, team_id, opp_id, pid,
                opp_div: Optional[str] = None) -> Optional[dict]:
        """{estadística: {lam, ref_player, ref_pos}} + muestra, o None si no hay con qué.
        opp_div: liga del rival si es otra (Europa, copas): su factor se mide frente a la media de SU
        liga. None = la misma liga (fichas de liga y backtest, sin cambios)."""
        pos = self.player_pos.get(pid)
        is_gk = pos == GK and self._gk
        if pos not in POSITIONS and not is_gk:
            return None
        accs = self._two(self.player[pid], season)
        n_apps = sum(a["n"] for a in accs)
        mins = sum(a["min"] for a in accs)
        last = list(self.player_last[pid])
        if not n_apps or not last or mins <= 0:
            return None
        exp_min = min(90.0, sum(a[1] for a in last) / len(last))
        lgs = [self.league[(div, s)] for s in (season, prev_season(season)) if (div, s) in self.league]
        poss = [self.pos[(div, s, pos)] for s in (season, prev_season(season)) if (div, s, pos) in self.pos]
        concs = self._two(self.conc[opp_id], season)
        olgs = lgs if opp_div in (None, div) else [
            self.league[(opp_div, s)] for s in (season, prev_season(season)) if (opp_div, s) in self.league]
        out = {"low_sample": n_apps < MIN_APPS, "n_apps": n_apps, "exp_min": round(exp_min, 1),
               "last_date": last[-1][0], "pos": pos, "stats": {}}
        for s in self.stats:
            if (s in GK_STATS) != is_gk:      # paradas solo para porteros; el resto solo de campo
                continue
            n_ok = sum(a["n_ok"][s] for a in accs)
            ln = sum(l["n"][s] for l in lgs)
            pmin = sum(p["min"][s] for p in poss)
            papps = sum(p["apps"][s] for p in poss)
            if not n_ok or not ln or not pmin or not papps:
                continue
            # minutos de las apariciones con dato (asistencias: solo docs con fields_version 2)
            share = n_ok / n_apps
            mins_ok = mins * share
            psum = sum(a["sum"][s] for a in accs)
            pos_rate = sum(p["sum"][s] for p in poss) / pmin * 90.0
            rate = (psum + RATE_K * pos_rate) / (mins_ok / 90.0 + RATE_K)
            lmean = sum(l["sum"][s] for l in lgs) / ln
            cn = sum(c["n"][s] for c in concs)
            csum = sum(c["sum"][s] for c in concs)
            on = sum(l["n"][s] for l in olgs)
            omean = sum(l["sum"][s] for l in olgs) / on if on else 0.0
            opp = ((csum + OPP_K * omean) / (cn + OPP_K)) / omean if omean > 0 else 1.0
            sh = sum(l[side][s] for l in lgs)
            shn = sum(l["nh" if side == "home" else "na"][s] for l in lgs)
            side_f = (sh / shn) / lmean if shn and lmean > 0 else 1.0
            lam = rate * exp_min / 90.0 * opp * side_f
            out["stats"][s] = {"lam": lam, "ref_player": psum / n_ok,
                               "ref_pos": sum(p["sum"][s] for p in poss) / papps}
        return out if out["stats"] else None


def main_line(probs: dict) -> Optional[float]:
    """Línea principal: la de P(más) más cercana al 50 %."""
    return min(probs, key=lambda ln: (abs(probs[ln] - 0.5), ln)) if probs else None


# ── Europa y copas: solo referencia (sin ⭐ ni píldora) ──────────────────────────

REF_MAX_PLAYERS = 5


def season_code(date_iso: str) -> str:
    """'2026-12-09' → '2627' (de julio en adelante, la temporada siguiente)."""
    y, m = int(date_iso[:4]), int(date_iso[5:7])
    end = y + 1 if m >= 7 else y
    return f"{(end - 1) % 100:02d}{end % 100:02d}"


def lineups_from_docs(docs: Iterable[dict]) -> dict:
    """Box scores de Europa (hl_uefa_match_players) → {team_id: [(fecha, {pid: titular})]} por fecha.
    Solo se usan para la regla de «juega» (las estadísticas de Europa no entran en los ritmos)."""
    out: dict = defaultdict(list)
    for d in docs:
        day = str(d.get("date") or "")[:10]
        if not day:
            continue
        for t in d.get("teams") or []:
            if t.get("team_id") is None:
                continue
            lu = {p["player_id"]: not p.get("is_substitute") for p in t.get("players") or []
                  if p.get("player_id") and int(p.get("minutes") or 0) > 0}
            if lu:
                out[t["team_id"]].append((day, lu))
    for v in out.values():
        v.sort(key=lambda x: x[0])
    return dict(out)


def ref_candidates(hist: History, team_id, extra: Iterable[tuple] = (), before: Optional[str] = None) -> list:
    """Como History.candidates, pero con los últimos PLAYS_LAST_N partidos del equipo contando liga y
    `extra` [(fecha, {pid: titular})] (Europa) anteriores a `before`: titular en al menos 2 y jugó en
    el último. Sin `extra`, el mismo resultado que candidates."""
    extra = [(d, lu) for d, lu in extra if before is None or d < before]
    if not extra:
        return hist.candidates(team_id)
    league = list(zip(hist.team_last_dates.get(team_id) or [], hist.team_last.get(team_id) or []))
    last = [lu for _, lu in sorted(league + extra, key=lambda x: x[0])[-PLAYS_LAST_N:]]
    if len(last) < PLAYS_LAST_N:
        return []
    pids = {pid for m in last for pid in m}
    return sorted(pid for pid in pids
                  if hist.player_pos.get(pid) in POSITIONS and pid in last[-1]
                  and sum(1 for m in last if m.get(pid)) >= PLAYS_MIN_STARTS
                  and hist.same_team(pid, team_id))


def ref_players(hist: History, names: dict, season: str, home_id, away_id, date_iso: str,
                extra: Optional[dict] = None, max_players: int = REF_MAX_PLAYERS) -> Optional[dict]:
    """Sección Jugadores de una ficha de Europa o de copa, SOLO referencia (edge siempre False).
    Cada equipo con su liga (hist.team_div) y el rival con la suya. Hasta max_players por equipo, los
    de más remates esperados. Mismo formato que las fichas de liga (pp_players) + "div" por lado.
    None si ningún equipo tiene jugadores (p. ej. los dos de ligas sin box score). Un equipo sin
    partido de liga esta temporada sale sin jugadores."""
    extra = extra or {}
    out: dict = {"home": [], "away": []}
    for side, tid, oid in (("home", home_id, away_id), ("away", away_id, home_id)):
        div = hist.team_div.get(tid)
        # Su último partido de liga tiene que ser de esta temporada: un equipo que bajó a una liga sin
        # box score saldría con la plantilla y la liga de la temporada pasada.
        if div is None or season_code(hist.team_last_date.get(tid) or "1900-01-01") != season:
            continue
        odiv = hist.team_div.get(oid)
        rows = []
        for pid in ref_candidates(hist, tid, extra.get(tid) or (), before=date_iso):
            pred = hist.predict(div, season, side, tid, oid, pid, opp_div=odiv or "?")
            if pred is None:
                continue
            stats: dict = {}
            for mk, (s, lines) in MARKETS.items():
                sp = pred["stats"].get(s)
                if sp is None:
                    continue
                probs = {ln: poisson_over(sp["lam"], ln) for ln in lines}
                ml = main_line(probs)
                if ml is None:
                    continue
                stats[mk] = {"lam": round(sp["lam"], 2), "line": ml, "p": round(probs[ml], 3), "edge": False}
            if not stats:
                continue
            last = pred.get("last_date")
            for d, lu in extra.get(tid) or ():
                if d < date_iso and pid in lu and (last is None or d > last):
                    last = d
            shots = (pred["stats"].get("shots") or {}).get("lam", 0.0)
            rows.append((-shots, names.get(pid, "?"), {"name": names.get(pid, "?"), "last_date": last,
                                                        "low_sample": bool(pred.get("low_sample")),
                                                        "stats": stats}))
        out[side] = [r[2] for r in sorted(rows, key=lambda r: (r[0], r[1]))[:max_players]]
        out[f"{side}_div"] = div
    return out if (out["home"] or out["away"]) else None


# ── Cobertura de los campos de los mercados nuevos (sin leer nada más: los mismos docs) ──────────
# «Con dato» = side_absent (la misma regla que deja fuera el lado en el modelo). En los docs anteriores
# al 18-dic el colector guardaba 0 cuando Highlightly no mandaba el campo, así que se infiere:
#   paradas: lado con portero cuyo total de paradas es 0 cuando el rival tuvo remates a puerta que no
#            acabaron en gol (paradas derivadas = a puerta del rival − goles del rival ≥ 1) → sin dato;
#   faltas:  lado con 0 faltas cometidas (o recibidas) en el partido → sin dato (no pasa en un partido
#            real); además, faltas cometidas de un equipo frente a recibidas del otro (±2).
# Un mercado solo se evalúa si su cobertura llega a COVERAGE_MIN.
COVERAGE_MIN = 0.90


def data_coverage(docs: Iterable[dict]) -> dict:
    """Recuentos y cobertura por mercado nuevo: {"lados", "saves": {...}, "fouls_c": {...},
    "fouls_d": {...}, "cards": {...}, "ok": {mercado: bool}}. Puro."""
    c = defaultdict(int)
    cards_sum = 0
    for d in docs:
        teams = d.get("teams") or []
        if len(teams) != 2:
            continue
        played = [[p for p in (t.get("players") or []) if int(p.get("minutes") or 0) > 0] for t in teams]
        tot = [{k: sum(int(p.get(k) or 0) for p in ps) for k in
                ("shots_on_target", "goals", "saves", "fouls_committed", "fouls_drawn", "yellows", "reds")}
               for ps in played]
        for i in (0, 1):
            j = 1 - i
            c["lados"] += 1
            absent = side_absent(teams[i], teams[j], ("saves", "fouls_c", "fouls_d"))   # misma regla
            if any(p.get("position") == GK for p in played[i]):
                c["saves_con_portero"] += 1
                derived = max(0, tot[j]["shots_on_target"] - tot[j]["goals"])
                if "saves" not in absent:
                    c["saves_con_dato"] += 1
                if abs(tot[i]["saves"] - derived) <= 1:
                    c["saves_concuerda_1"] += 1
            c["fouls_c_con_dato"] += "fouls_c" not in absent
            c["fouls_d_con_dato"] += "fouls_d" not in absent
            c["fouls_cruce_2"] += abs(tot[i]["fouls_committed"] - tot[j]["fouls_drawn"]) <= 2
            cards = tot[i]["yellows"] + tot[i]["reds"]
            cards_sum += cards
            c["cards_cero"] += cards == 0
    n = c["lados"]

    def fr(k):
        return round(c[k] / n, 4) if n else 0.0
    out = {"lados": n,
           "saves": {"con_portero": fr("saves_con_portero"), "con_dato": fr("saves_con_dato"),
                     "concuerda_1": fr("saves_concuerda_1")},
           "fouls_c": {"con_dato": fr("fouls_c_con_dato"), "cruce_2": fr("fouls_cruce_2")},
           "fouls_d": {"con_dato": fr("fouls_d_con_dato"), "cruce_2": fr("fouls_cruce_2")},
           "cards": {"media_por_equipo": round(cards_sum / n, 3) if n else 0.0, "cero": fr("cards_cero")}}
    out["ok"] = {"saves_player": n > 0 and out["saves"]["con_dato"] >= COVERAGE_MIN,
                 "fouls_c_player": n > 0 and out["fouls_c"]["con_dato"] >= COVERAGE_MIN,
                 "fouls_d_player": n > 0 and out["fouls_d"]["con_dato"] >= COVERAGE_MIN,
                 "cards_player": n > 0, "ga_player": n > 0}
    return out


def backtest_rows(games: list[dict], markets: Optional[dict] = None) -> tuple[list[tuple], list[tuple], dict]:
    """Walk-forward por día. Filas (temporada, liga, mercado, línea, y, p_ref, p_modelo, partido):
    frente a la media del jugador y frente a la de su posición. Solo jugadores que cumplían la regla
    de «juega» antes del partido Y jugaron (si no juega, la apuesta se anula), sin muestra
    insuficiente, en EVAL_SEASONS. Un lado ausente para un mercado (side_absent) no entra en él; los
    recuentos "ausente: <mercado>" dicen cuántos lados quedaron fuera (en EVAL_SEASONS).
    markets: None = MARKETS; con ALL_MARKETS los partidos tienen que venir de
    games_from_docs(docs, ALL_STATS). Con paradas entran también los porteros (recuentos aparte)."""
    markets = MARKETS if markets is None else markets
    hist = History(stats=tuple(dict.fromkeys(st for st, _ in markets.values())))
    rows_player, rows_pos = [], []
    counts = defaultdict(int)
    by_day = defaultdict(list)
    for g in games:
        by_day[g["date"]].append(g)
    for day in sorted(by_day):
        day_games = by_day[day]
        for g in day_games:
            if g["season"] not in EVAL_SEASONS:
                continue
            for side, opp in (("home", "away"), ("away", "home")):
                t, o = g[side], g[opp]
                for mk, (s, _) in markets.items():
                    if s in t.get("absent", ()):
                        counts["ausente: " + mk] += 1     # lado fuera de ese mercado (side_absent)
                played = {p["pid"]: p for p in t["players"]}
                gks = hist.gk_candidates(t["team_id"])
                for pid in hist.candidates(t["team_id"]) + gks:
                    pre = "porteros: " if pid in gks else ""
                    counts[pre + "candidatos"] += 1
                    if pid not in played:
                        counts[pre + "no jugó (anulada)"] += 1
                        continue
                    pred = hist.predict(g["div"], g["season"], side, t["team_id"], o["team_id"], pid)
                    if pred is None:
                        counts[pre + "sin historial"] += 1
                        continue
                    if pred["low_sample"]:
                        counts[pre + "muestra insuficiente"] += 1
                        continue
                    counts[pre + "evaluados"] += 1
                    actual = played[pid]["st"]
                    for mk, (s, lines) in markets.items():
                        sp = pred["stats"].get(s)
                        if sp is None or actual.get(s) is None:
                            continue
                        for ln in lines:
                            y = int(actual[s] > ln)
                            pm = poisson_over(sp["lam"], ln)
                            base = (g["season"], g["div"], mk, ln, y)
                            rows_player.append(base + (poisson_over(sp["ref_player"], ln), pm, g["match_id"]))
                            rows_pos.append(base + (poisson_over(sp["ref_pos"], ln), pm, g["match_id"]))
        for g in day_games:
            hist.update(g)
    return rows_player, rows_pos, dict(counts)
