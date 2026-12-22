"""SOLO LECTURA (22-dic, pedido del usuario). ¿Aciertan las píldoras con ⭐ lo que prometen?

Reconstruye lo que enseña la web de Tendencias (trends_web/site/app.js) en cada ficha ya graduada y lo
compara con lo que pasó:
  - Píldoras de equipo (matchPills): en cada mercado y lado (local/visitante), la línea MÁS ALTA con
    P(más) del modelo entre 0,60 y 0,90 (sin las de 0,5 salvo goles y mitades); como mucho 5 por
    ficha, las de más P; ⭐ si el mercado lleva la etiqueta "ventaja medida". Ninguna con muestra
    insuficiente.
  - "★ Línea destacada" (standoutLine): en un bloque con highlight, la línea que más se separa de la
    media de la liga, si llega a 10 puntos. Lo que afirma: "más que la liga" (si el modelo está por
    encima) o "menos" (si está por debajo); se mide en esa dirección.
  - Píldora de jugador (player_pill en fútbol, np_pill en baloncesto) y líneas de la sección
    Jugadores (pp_players / np_players: la línea que se enseña de cada mercado de cada jugador).
Cada fila: deporte, mercado, ⭐ sí/no, origen de la línea (fija del backtest o "añadida" por la ficha:
la más cercana al 50 %, que no se gradúa), antes/después de b29afb4 (ficha calculada antes o
después del 18-dic 20:43 UTC), P prevista y resultado. Tablas: n, P media, acierto real con IC95
(Wilson) y si el intervalo entero queda por debajo de la P media ("CLARAMENTE POR DEBAJO").

Lecturas de Firestore: las 5 colecciones de graduaciones y las 5 de fichas enteras (~1.650) y, para los
jugadores de fútbol, los partidos de hl_match_players / hl_uefa_match_players de los días con fichas
(consulta por liga y día). El baloncesto (jugadores) sale de la caché de GitHub Actions (0 lecturas).
Log: solo agregados por deporte y mercado (nada de equipos ni jugadores). No escribe nada.
Entorno: FIRESTORE_COLLECTION_PREFIX, GOOGLE_CLOUD_PROJECT, BASKET_CACHES ("NBA=dir,EUR=dir,ACB=dir").
"""
import math
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts", "ops"))
sys.path.insert(0, os.path.join(ROOT, "services", "sports-agent"))
sys.path.insert(0, ROOT)

FIX_AT = "2026-12-18T20:43:05+00:00"          # b29afb4: media de liga solo con docs frescos
PILL_MIN, PILL_MAX, PILL_MAX_N, STANDOUT = 0.60, 0.90, 5, 10
EDGE = "ventaja medida"
HALF = ("ht_goals", "h2_goals")
PAIRS = {  # deporte: (fichas, graduaciones)
    "fútbol ligas": ("match_previews", "match_preview_grades"),
    "copas": ("match_previews_cups", "match_preview_grades_cups"),
    "Europa": ("match_previews_uefa", "match_preview_grades_uefa"),
    "femenino": ("match_previews_women", "match_preview_grades_women"),
    "baloncesto": ("match_previews_basket", "match_preview_grades_basket"),
}


def zero_half_ok(stat: str) -> bool:
    return stat == "goals" or stat in HALF


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return 0.0, 1.0
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return c - h, c + h


def period(computed_at) -> str:
    return "antes" if str(computed_at or "") < FIX_AT else "después"


def _lines(blk: dict) -> list[dict]:
    return sorted((blk.get("lines") or {}).values(), key=lambda x: x["line"])


def team_rows(sport: str, ficha: dict, grade: dict) -> tuple[list, dict]:
    """Filas de píldoras de equipo y líneas destacadas de una ficha graduada. Devuelve también los
    contadores de lo que no se pudo graduar."""
    miss = defaultdict(int)
    values = {}                                    # (stat, side) → valor real
    for ln in grade.get("lines") or []:
        values[(ln["stat"], ln["side"])] = ln["value"]
    per = period(ficha.get("computed_at"))
    pills, rows = [], []
    if not ficha.get("low_sample"):
        for stat, s in (ficha.get("stats") or {}).items():
            if not s.get("available"):
                continue
            for side in ("home", "away"):
                blk = (s.get("lines") or {}).get(side) or {}
                ok = [ln for ln in _lines(blk) if PILL_MIN <= ln["p_model"] <= PILL_MAX
                      and (ln["line"] != 0.5 or zero_half_ok(stat))]
                if not ok:
                    continue
                ln = max(ok, key=lambda x: x["line"])
                pills.append((ln["p_model"], stat, side, ln, blk.get("label") == EDGE))
    for p, stat, side, ln, star in sorted(pills, key=lambda x: -x[0])[:PILL_MAX_N]:
        v = values.get((stat, side))
        if v is None:
            miss["píldora sin resultado"] += 1
            continue
        rows.append({"sport": sport, "kind": "píldora " + ("⭐" if star else "sin ⭐"), "market": stat,
                     "origin": "añadida" if ln.get("extra") else "fija", "period": per,
                     "p": p, "y": int(v > ln["line"]), "p_ref": ln.get("p_league")})
    for stat, s in (ficha.get("stats") or {}).items():
        if not s.get("available"):
            continue
        for side, blk in (s.get("lines") or {}).items():
            if not blk.get("highlight"):
                continue
            best = None
            for ln in _lines(blk):
                if ln.get("p_league") is None:
                    continue
                gap = round(100 * (ln["p_model"] - ln["p_league"]))
                if abs(gap) >= STANDOUT and (best is None or abs(gap) > abs(best[0])):
                    best = (gap, ln)
            if best is None:
                continue
            v = values.get((stat, side))
            if v is None:
                miss["destacada sin resultado"] += 1
                continue
            gap, ln = best
            y = int(v > ln["line"])
            up = gap > 0
            rows.append({"sport": sport, "kind": "★ línea destacada", "market": f"{stat}·{side}",
                         "origin": "añadida" if ln.get("extra") else "fija", "period": per,
                         "p": ln["p_model"] if up else 1 - ln["p_model"], "y": y if up else 1 - y,
                         "p_ref": ln["p_league"] if up else 1 - ln["p_league"]})
    return rows, miss


# ── jugadores ──────────────────────────────────────────────────────────────────

def player_rows(sport: str, ficha: dict, found: dict, stat_of_mk, miss) -> list:
    """found: {nombre: {estadística: valor}} de los que jugaron ese partido (None si no hay box)."""
    rows = []
    per = period(ficha.get("computed_at"))
    pill = ficha.get("player_pill") or ficha.get("np_pill")
    if pill:
        r = found.get(pill.get("player")) if found is not None else None
        v = (r or {}).get(pill.get("stat"))
        if found is None:
            miss["píldora jugador: sin box score"] += 1
        elif r is None:
            miss["píldora jugador: no jugó / sin nombre"] += 1
        elif v is None:
            miss["píldora jugador: sin ese dato"] += 1
        else:
            rows.append({"sport": sport, "kind": "píldora jugador " + ("⭐" if pill.get("edge") else "sin ⭐"),
                         "market": pill["stat"], "origin": "fija", "period": per,
                         "p": pill["p"], "y": int(v > pill["line"]), "p_ref": None})
    sec = ficha.get("pp_players") or ficha.get("np_players") or {}
    for side in ("home", "away"):
        for pl in sec.get(side) or []:
            if pl.get("low_sample") or pl.get("doubt"):
                continue
            r = found.get(pl.get("name")) if found is not None else None
            for mk, st in (pl.get("stats") or {}).items():
                if found is None or r is None:
                    miss["sección jugadores: sin dato"] += 1
                    continue
                v = r.get(stat_of_mk(mk))
                if v is None:
                    miss["sección jugadores: sin dato"] += 1
                    continue
                rows.append({"sport": sport, "kind": "sección jugadores " + ("⭐" if st.get("edge") else "sin ⭐"),
                             "market": stat_of_mk(mk), "origin": "fija", "period": per,
                             "p": st["p"], "y": int(v > st["line"]), "p_ref": None})
    return rows


def football_found(col, coll: str, div, date: str, cache: dict):
    """{nombre: estadísticas} de un partido de fútbol (por liga y día; None si no hay box)."""
    from google.cloud.firestore_v1.base_query import FieldFilter
    from analyzers import player_preview as pp
    key = (coll, div, date)
    if key not in cache:
        q = col(coll).where(filter=FieldFilter("date", "==", date))
        if div and coll == "hl_match_players":
            q = col(coll).where(filter=FieldFilter("div", "==", div)).where(filter=FieldFilter("date", "==", date))
        cache[key] = [s.to_dict() or {} for s in q.stream()]
    return cache[key]


def match_players(docs: list, ficha: dict):
    from analyzers import player_preview as pp
    names = {p.get("player") for p in [ficha.get("player_pill") or {}]} | {
        pl.get("name") for side in ("home", "away") for pl in (ficha.get("pp_players") or {}).get(side) or []}
    names.discard(None)
    best = None
    for d in docs:
        rows = {p.get("name"): p for t in d.get("teams") or [] for p in t.get("players") or []}
        hit = len(names & set(rows))
        if hit and (best is None or hit > best[0]):
            best = (hit, d, rows)
    if best is None:
        return None
    _, d, rows = best
    fv = int(d.get("fields_version") or 1)
    return {n: pp.row_stats(p, fv, tuple(pp.STATS) + tuple(pp.NEW_STATS))
            for n, p in rows.items() if int(p.get("minutes") or 0) > 0}


def basket_records(caches: dict) -> dict:
    """{liga: [registros]} de la caché de GitHub Actions (las dos últimas temporadas)."""
    import time
    from collections import Counter
    import nba_player_backtest as nb
    import nba_players_live as npl
    from analyzers import nba_player_preview as npp
    out = {}
    now = datetime.now(timezone.utc)
    for league, cache in caches.items():
        if not cache or not os.path.isdir(cache):
            continue
        cur = npl.cur_season(league, now)
        recs = []
        for s in (npp.prev_season(cur), cur):
            try:
                recs += list(nb.fill(league, cache, s, time.monotonic() + 300, Counter()).values())
            except Exception as exc:                       # sin red o sin caché: sin jugadores de esa liga
                print(f"  caché {league} {s}: {type(exc).__name__}")
        out[league] = recs
    return out


def basket_found(recs: list, ficha: dict):
    try:
        day = datetime.fromisoformat(str(ficha.get("date")))
    except ValueError:
        return None
    days = {(day + timedelta(days=k)).strftime("%Y-%m-%d") for k in (-1, 0, 1)}
    names = {(ficha.get("np_pill") or {}).get("player")} | {
        pl.get("name") for side in ("home", "away") for pl in (ficha.get("np_players") or {}).get(side) or []}
    names.discard(None)
    best = None
    for r in recs:
        if r.get("date") not in days:
            continue
        rows = {p.get("name"): p for side in ("home", "away") for p in (r.get(side) or {}).get("players") or []}
        hit = len(names & set(rows))
        if hit and (best is None or hit > best[0]):
            best = (hit, rows)
    if best is None:
        return None
    return {n: {s: p.get(s) for s in ("pts", "reb", "ast", "fg3m")} for n, p in best[1].items()
            if int(p.get("min") or 0) > 0}


# ── tablas ─────────────────────────────────────────────────────────────────────

def table(rows: list, keys: tuple, title: str) -> None:
    agg = defaultdict(lambda: [0, 0, 0.0, 0.0, 0])
    for r in rows:
        a = agg[tuple(r[k] for k in keys)]
        a[0] += 1
        a[1] += r["y"]
        a[2] += r["p"]
        if r.get("p_ref") is not None:
            a[3] += r["p_ref"]
            a[4] += 1
    print(f"\n== {title}")
    print(f"   {' · '.join(keys):58} {'n':>5} {'P media':>8} {'acierto':>8} {'IC95':>15} {'P liga':>7}")
    for k in sorted(agg):
        n, w, ps, pr, nr = agg[k]
        lo, hi = wilson(w, n)
        pm = ps / n
        flag = "  ⚠️ CLARAMENTE POR DEBAJO" if hi < pm else ("  (por encima)" if lo > pm else "")
        ref = f"{pr / nr:7.0%}" if nr else "      —"
        print(f"   {' · '.join(map(str, k)):58} {n:5} {pm:8.0%} {w / n:8.0%} [{lo:5.0%}, {hi:5.0%}] {ref}{flag}")


def main() -> int:
    from shared.firestore_client import col
    rows, miss = [], defaultdict(int)
    reads = 0
    hl_cache: dict = {}
    caches = dict(x.split("=", 1) for x in os.environ.get("BASKET_CACHES", "").split(",") if "=" in x)
    brecs = basket_records(caches)
    from analyzers import player_preview as pp
    from analyzers import nba_player_preview as npp
    for sport, (fcoll, gcoll) in PAIRS.items():
        grades = {}
        for s in col(gcoll).stream():
            reads += 1
            g = s.to_dict() or {}
            if g.get("status") == "graduada":
                grades[g.get("match_id") or s.id] = g
        fichas = {}
        for s in col(fcoll).stream():
            reads += 1
            f = s.to_dict() or {}
            fichas[f.get("match_id") or s.id] = f
        n_both = 0
        for mid, g in grades.items():
            f = fichas.get(mid)
            if f is None:
                miss[f"{sport}: graduada sin ficha"] += 1
                continue
            n_both += 1
            r, m = team_rows(sport, f, g)
            rows += r
            for k, v in m.items():
                miss[f"{sport}: {k}"] += v
            has_players = f.get("player_pill") or f.get("pp_players") or f.get("np_pill") or f.get("np_players")
            if not has_players:
                continue
            if sport == "baloncesto":
                recs = brecs.get(f.get("league") or f.get("div"))
                found = basket_found(recs, f) if recs else None
                rows += player_rows("jugadores baloncesto", f, found, lambda mk: npp.MARKETS.get(mk, mk), miss)
            else:
                coll = "hl_match_players" if sport == "fútbol ligas" else "hl_uefa_match_players"
                before = sum(len(v) for v in hl_cache.values())
                docs = football_found(col, coll, f.get("div") if sport == "fútbol ligas" else None,
                                      str(f.get("date")), hl_cache)
                reads += sum(len(v) for v in hl_cache.values()) - before
                found = match_players(docs, f)
                rows += player_rows(f"jugadores {sport}", f, found, lambda mk: pp.MARKETS[mk][0]
                                    if mk in pp.MARKETS else mk.replace("_player", ""), miss)
        print(f"{sport}: {len(grades)} fichas graduadas, {n_both} con su ficha")
    print(f"\nLecturas de Firestore (aprox.): {reads}")
    print(f"Filas: {len(rows)} · sin poder graduar: {dict(miss)}")
    table(rows, ("kind", "sport"), "Resumen: tipo · deporte")
    table(rows, ("kind", "sport", "origin"), "Línea fija (backtest) frente a añadida por la ficha")
    table(rows, ("kind", "sport", "period"), "Antes / después de b29afb4 (18-dic 20:43 UTC)")
    table(rows, ("kind", "sport", "market"), "Por mercado")
    table(rows, ("kind", "sport", "market", "period"), "Por mercado y periodo")
    # Añadidas con ⭐: la ⭐ viene del backtest de las líneas fijas; la añadida no se midió.
    star_added = [r for r in rows if r["origin"] == "añadida"
                  and (r["kind"].startswith("★") or ("⭐" in r["kind"] and "sin ⭐" not in r["kind"]))]
    print(f"\nPíldoras y destacadas con ⭐ en una línea AÑADIDA (no validada en el backtest): {len(star_added)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
