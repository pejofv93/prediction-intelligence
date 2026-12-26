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

estrellas-v2 (26-dic, pedido del usuario; lo lanza plan-navidad el 27-dic). Con las MISMAS lecturas añade:
  - Lados ausentes (player_preview.side_absent: el equipo no trae el campo; el colector guarda 0 en cada
    jugador al que le falta un campo, así que por jugador «ausente» y «0 explícito» no se distinguen en
    el doc; sí por lado, con fields_present desde el 18-dic). Recuento por estadística de lados y
    jugador-partido (con minutos) en lados ausentes frente a ceros y >0 en lados con dato, y las filas
    graduadas que caen en un lado ausente (hasta ahora contaban como 0).
  - Tablas de jugadores sin los lados ausentes.
  - Intervalos por partido (bootstrap por partido) de acierto − P media: los jugadores de un mismo
    partido no son independientes.
  - Tramos de P en los mercados señalados (fútbol: remates, fuera, faltas; baloncesto: rebotes y
    destacadas).
  - Platt por mercado ajustado con la primera mitad de las fechas y validado con la segunda (fechas
    distintas): solo se informa, no se aplica.
"""
import math
import os
import random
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


def team_rows(sport: str, ficha: dict, grade: dict, mid=None) -> tuple[list, dict]:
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
                     "p": p, "y": int(v > ln["line"]), "p_ref": ln.get("p_league"),
                     "mid": mid, "date": str(ficha.get("date"))})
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
                         "p_ref": ln["p_league"] if up else 1 - ln["p_league"],
                         "mid": mid, "date": str(ficha.get("date"))})
    return rows, miss


# ── jugadores ──────────────────────────────────────────────────────────────────

def player_rows(sport: str, ficha: dict, found: dict, stat_of_mk, miss, mid=None) -> list:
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
                         "p": pill["p"], "y": int(v > pill["line"]), "p_ref": None,
                         "mid": mid, "date": str(ficha.get("date")),
                         "absent": pill.get("stat") in (r.get("_absent") or ())})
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
                stat = stat_of_mk(mk)
                v = r.get(stat)
                if v is None:
                    miss["sección jugadores: sin dato"] += 1
                    continue
                rows.append({"sport": sport, "kind": "sección jugadores " + ("⭐" if st.get("edge") else "sin ⭐"),
                             "market": stat, "origin": "fija", "period": per,
                             "p": st["p"], "y": int(v > st["line"]), "p_ref": None,
                             "mid": mid, "date": str(ficha.get("date")),
                             "absent": stat in (r.get("_absent") or ())})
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
    teams = d.get("teams") or []
    absent_of = {}                                   # nombre → estadísticas ausentes de su lado
    if len(teams) == 2:
        for i, t in enumerate(teams):
            ab = frozenset(pp.side_absent(t, teams[1 - i], pp.ALL_STATS))
            for p in t.get("players") or []:
                absent_of[p.get("name")] = ab
    out = {}
    for n, p in rows.items():
        if int(p.get("minutes") or 0) > 0:
            st = pp.row_stats(p, fv, tuple(pp.STATS) + tuple(pp.NEW_STATS))
            st["_absent"] = absent_of.get(n, frozenset())
            out[n] = st
    return out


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


# ── estrellas-v2 ───────────────────────────────────────────────────────────────

DIAG_STATS = ("shots", "sot", "off", "fouls_c", "fouls_d")
FOCUS_FOOT = ("shots", "off", "fouls_c", "fouls_d", "sot")
BINS = (0.0, 0.30, 0.45, 0.55, 0.70, 1.01)
BOOT = 1000


def absent_diag(hl_cache: dict) -> dict:
    """Recuento por (colección, con/sin lista, estadística) de lados y jugador-partido. Puro.
    Lado ausente = pp.side_absent (la regla del modelo). Por jugador el doc no distingue ausente de 0
    explícito (el colector guarda 0): se cuentan los ceros y los >0 de los lados con dato."""
    from analyzers import player_preview as pp
    c = defaultdict(lambda: defaultdict(int))
    seen = set()
    for (coll, _div, _date), docs in hl_cache.items():
        for d in docs:
            key = (coll, d.get("match_id") or id(d))
            teams = d.get("teams") or []
            if key in seen or len(teams) != 2:
                continue
            seen.add(key)
            fv = int(d.get("fields_version") or 1)
            for i, t in enumerate(teams):
                has_list = t.get("fields_present") is not None
                ab = pp.side_absent(t, teams[1 - i], DIAG_STATS)
                players = t.get("players") or []
                for stat in DIAG_STATS:
                    k = c[(coll, "con lista (desde 18-dic)" if has_list else "sin lista (antes)", stat)]
                    k["lados"] += 1
                    tot = 0
                    for p in players:
                        mins = int(p.get("minutes") or 0)
                        v = pp.row_stats(p, fv, (stat,))[stat] if mins > 0 else None
                        tot += v or 0
                        if stat in ab:
                            k["jp en lado ausente"] += 1
                            k["  de ellos con minutos"] += mins > 0
                        elif mins > 0:
                            k["jp con dato = 0" if not v else "jp con dato > 0"] += 1
                    if stat in ab:
                        k["lados ausentes"] += 1
                    elif tot == 0:
                        k["lados con dato y total 0"] += 1
    return c


def boot_diff(rows: list, seed: int = 7) -> tuple[float, float, int]:
    """IC95 de (acierto − P media) remuestreando partidos enteros; y nº de partidos."""
    by = defaultdict(lambda: [0, 0, 0.0])
    for r in rows:
        a = by[r.get("mid")]
        a[0] += 1
        a[1] += r["y"]
        a[2] += r["p"]
    cl = list(by.values())
    if len(cl) < 2:
        return -1.0, 1.0, len(cl)
    rnd = random.Random(seed)
    diffs = []
    for _ in range(BOOT):
        n = w = ps = 0
        for a in rnd.choices(cl, k=len(cl)):
            n += a[0]
            w += a[1]
            ps += a[2]
        diffs.append((w - ps) / n)
    diffs.sort()
    return diffs[int(0.025 * BOOT)], diffs[int(0.975 * BOOT) - 1], len(cl)


def table_cluster(rows: list, keys: tuple, title: str) -> None:
    groups = defaultdict(list)
    for r in rows:
        groups[tuple(r[k] for k in keys)].append(r)
    print(f"\n== {title}")
    print(f"   {' · '.join(keys):58} {'n':>5} {'part.':>5} {'P media':>8} {'acierto':>8} {'acierto−P (IC95 por partido)':>30}")
    for k in sorted(groups):
        g = groups[k]
        n = len(g)
        pm = sum(r["p"] for r in g) / n
        hit = sum(r["y"] for r in g) / n
        lo, hi, nc = boot_diff(g)
        flag = "  ⚠️ CLARAMENTE POR DEBAJO" if hi < 0 else ("  (por encima)" if lo > 0 else "")
        print(f"   {' · '.join(map(str, k)):58} {n:5} {nc:5} {pm:8.0%} {hit:8.0%} "
              f"{100 * (hit - pm):+6.1f} [{100 * lo:+6.1f}, {100 * hi:+6.1f}] pts{flag}")


def table_bins(rows: list, title: str) -> None:
    print(f"\n== {title}")
    for i in range(len(BINS) - 1):
        g = [r for r in rows if BINS[i] <= r["p"] < BINS[i + 1]]
        if not g:
            continue
        n = len(g)
        w = sum(r["y"] for r in g)
        lo, hi = wilson(w, n)
        pm = sum(r["p"] for r in g) / n
        print(f"   P {BINS[i]:.2f}–{min(BINS[i + 1], 1):.2f}: n {n:5} · P media {pm:4.0%} · acierto {w / n:4.0%} "
              f"[{lo:4.0%}, {hi:4.0%}]")


def _logit(p: float) -> float:
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def platt_fit(rows: list) -> tuple[float, float]:
    """logit(p') = a + b·logit(p), Newton con una pizca de ridge. Puro."""
    a, b = 0.0, 1.0
    for _ in range(50):
        ga = gb = haa = hab = hbb = 0.0
        for r in rows:
            x = _logit(r["p"])
            q = 1 / (1 + math.exp(-(a + b * x)))
            e = q - r["y"]
            wq = q * (1 - q)
            ga += e
            gb += e * x
            haa += wq
            hab += wq * x
            hbb += wq * x * x
        gb += 1e-3 * (b - 1)
        hbb += 1e-3
        haa += 1e-6
        det = haa * hbb - hab * hab
        if det <= 0:
            break
        da = (hbb * ga - hab * gb) / det
        db = (haa * gb - hab * ga) / det
        a, b = a - da, b - db
        if abs(da) + abs(db) < 1e-7:
            break
    return a, b


def platt_apply(p: float, a: float, b: float) -> float:
    return 1 / (1 + math.exp(-(a + b * _logit(p))))


def platt_report(rows: list, label: str, seed: int = 11) -> None:
    """Ajuste con la primera mitad de las fechas, validación con la segunda (fechas distintas)."""
    dates = sorted({r["date"] for r in rows})
    if len(dates) < 4:
        print(f"   {label}: pocas fechas ({len(dates)}), sin Platt")
        return
    cut = dates[len(dates) // 2]
    fit = [r for r in rows if r["date"] < cut]
    val = [r for r in rows if r["date"] >= cut]
    if len(fit) < 30 or len(val) < 30:
        print(f"   {label}: muestra corta (ajuste {len(fit)}, validación {len(val)}), sin Platt")
        return
    a, b = platt_fit(fit)

    def scores(g, cal):
        br = ll = 0.0
        for r in g:
            q = platt_apply(r["p"], a, b) if cal else r["p"]
            q = min(max(q, 1e-4), 1 - 1e-4)
            br += (q - r["y"]) ** 2
            ll -= math.log(q if r["y"] else 1 - q)
        return br / len(g), ll / len(g)

    by = defaultdict(list)
    for r in val:
        by[r.get("mid")].append(r)
    cl = list(by.values())
    rnd = random.Random(seed)
    gains = []
    for _ in range(BOOT // 2):
        g = [r for c in rnd.choices(cl, k=len(cl)) for r in c]
        gains.append(scores(g, False)[0] - scores(g, True)[0])
    gains.sort()
    lo, hi = gains[int(0.025 * len(gains))], gains[int(0.975 * len(gains)) - 1]
    b0, l0 = scores(val, False)
    b1, l1 = scores(val, True)
    pm0 = sum(r["p"] for r in val) / len(val)
    pm1 = sum(platt_apply(r["p"], a, b) for r in val) / len(val)
    hit = sum(r["y"] for r in val) / len(val)
    verdict = "MEJORA" if lo > 0 else ("EMPEORA" if hi < 0 else "sin diferencia clara")
    print(f"   {label}: ajuste {len(fit)} filas ({dates[0]}…<{cut}), validación {len(val)} filas / {len(cl)} "
          f"partidos (≥{cut}); a {a:+.3f} b {b:.3f}")
    print(f"      validación: P media {pm0:.1%} → {pm1:.1%} · acierto {hit:.1%} · Brier {b0:.4f} → {b1:.4f} "
          f"(mejora IC95 por partido [{lo:+.4f}, {hi:+.4f}]: {verdict}) · log-loss {l0:.4f} → {l1:.4f}")


def v2_report(rows: list, hl_cache: dict) -> None:
    print("\n\n######## estrellas-v2 ########")
    diag = absent_diag(hl_cache)
    print("\n== Lados ausentes en los box scores de jugadores leídos (por estadística)")
    print("   (por jugador el doc guarda 0 si el campo no llega: «= 0» junta ceros explícitos y omitidos)")
    for k in sorted(diag):
        print(f"   {' · '.join(k)}: " + " · ".join(f"{n} {v}" for n, v in diag[k].items()))
    pl = [r for r in rows if "jugador" in r["kind"]]
    ab = defaultdict(lambda: [0, 0])
    for r in pl:
        a = ab[(r["kind"], r["sport"], r["market"], r["period"])]
        a[0] += 1
        a[1] += bool(r.get("absent"))
    print("\n== Filas graduadas de jugadores que caen en un lado ausente (contaban como 0)")
    for k in sorted(ab):
        if ab[k][1]:
            print(f"   {' · '.join(k)}: {ab[k][1]} de {ab[k][0]}")
    clean = [r for r in pl if not r.get("absent")]
    table(clean, ("kind", "sport", "market", "period"), "Jugadores por mercado y periodo, SIN lados ausentes")
    table_cluster(pl, ("kind", "sport", "market", "period"),
                  "Jugadores, IC por partido (con lados ausentes, como el 24-dic)")
    table_cluster(clean, ("kind", "sport", "market", "period"), "Jugadores, IC por partido, SIN lados ausentes")
    std = [r for r in rows if r["kind"].startswith("★")]
    table_cluster(std, ("kind", "sport", "origin", "period"), "Líneas destacadas, IC por partido")
    table_cluster([r for r in rows if r["kind"].startswith("píldora ")], ("kind", "sport", "period"),
                  "Píldoras de equipo, IC por partido")
    foot = [r for r in pl if r["sport"] == "jugadores fútbol ligas" and r["kind"] == "sección jugadores ⭐"
            and r["period"] == "después"]
    for m in FOCUS_FOOT:
        g = [r for r in foot if r["market"] == m]
        table_bins(g, f"Tramos de P · fútbol sección ⭐ · {m} · después · con lados ausentes")
        table_bins([r for r in g if not r.get("absent")], f"Tramos de P · fútbol sección ⭐ · {m} · después · SIN lados ausentes")
    reb = [r for r in pl if r["sport"] == "jugadores baloncesto" and r["kind"] == "sección jugadores ⭐"
           and r["market"] == "reb"]
    table_bins(reb, "Tramos de P · baloncesto sección ⭐ · rebotes")
    bstd = [r for r in std if r["sport"] == "baloncesto"]
    table_bins(bstd, "Tramos de P · baloncesto líneas destacadas")
    print("\n== Platt (ajuste 1ª mitad de fechas, validación 2ª mitad; SOLO informe, no se aplica)")
    for m in FOCUS_FOOT:
        g = [r for r in foot if r["market"] == m]
        platt_report(g, f"fútbol sección ⭐ {m} · con lados ausentes")
        platt_report([r for r in g if not r.get("absent")], f"fútbol sección ⭐ {m} · SIN lados ausentes")
    platt_report(reb, "baloncesto sección ⭐ rebotes")
    platt_report(bstd, "baloncesto líneas destacadas (en la dirección que afirman)")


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
            r, m = team_rows(sport, f, g, f"{sport}:{mid}")
            rows += r
            for k, v in m.items():
                miss[f"{sport}: {k}"] += v
            has_players = f.get("player_pill") or f.get("pp_players") or f.get("np_pill") or f.get("np_players")
            if not has_players:
                continue
            if sport == "baloncesto":
                recs = brecs.get(f.get("league") or f.get("div"))
                found = basket_found(recs, f) if recs else None
                rows += player_rows("jugadores baloncesto", f, found, lambda mk: npp.MARKETS.get(mk, mk), miss,
                                    f"{sport}:{mid}")
            else:
                coll = "hl_match_players" if sport == "fútbol ligas" else "hl_uefa_match_players"
                before = sum(len(v) for v in hl_cache.values())
                docs = football_found(col, coll, f.get("div") if sport == "fútbol ligas" else None,
                                      str(f.get("date")), hl_cache)
                reads += sum(len(v) for v in hl_cache.values()) - before
                found = match_players(docs, f)
                rows += player_rows(f"jugadores {sport}", f, found, lambda mk: pp.MARKETS[mk][0]
                                    if mk in pp.MARKETS else mk.replace("_player", ""), miss, f"{sport}:{mid}")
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
    v2_report(rows, hl_cache)
    return 0


if __name__ == "__main__":
    sys.exit(main())
