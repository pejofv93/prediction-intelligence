"""Ligas extra por allsportsapi2 (Conference 2026/27): Rumanía, Serbia, Chequia, Albania, Bulgaria y,
después, Suiza. SOLO la temporada actual.

Para las fichas de la eliminatoria de la Conference (18-feb-2027) hacen falta partidos de liga, con
estadísticas, de equipos cuyas ligas no están en football-data ni en ESPN. allsportsapi2 (RapidAPI,
espejo de Sofascore, la misma clave FOOTBALL_RAPID_API_KEY de la recogida de Europa) los tiene. Se
convierten a filas con las columnas del CSV de football-data y se guardan con
collectors/extra_league_csv.save_rows (solo escribe si cambiaron), al final de cada pasada.

Cuándo gasta: SOLO cuando la recarga de jugadores de la ACB (acb_players_load.py, misma cuota) ha
terminado: sus temporadas pasadas marcadas como completas en su caché ({temporada}.state.json) y la
actual con el listado completo y 0 partidos pendientes ({temporada}.acb.json + .jsonl.gz). Si no,
0 peticiones (lo dice el log). Corre en el mismo job que la ACB, después de ella, con sus mismas
guardas (importadas de acb_players_load): ventana 06:40-07:50 UTC (tras las recogidas de Europa y
antes del reinicio de cuota), parar con X-RateLimit-Requests-Remaining ≤ 10, ante 429 o si el
reinicio está lejos, y tope por pasada (≤ 90). Así el tope real es lo que quede − 10. La primera
petición se hace sin conocer la cuota (como en la ACB): en el peor caso deja 9.

Orden: RO1, RS1, CZ1, AL1, BG1; SW1 solo cuando esas 5 estén cargadas. Una liga cargada (listado
completo y sin partidos pendientes) pasa a mantenimiento: página 0 del listado y los nuevos.

Ids de torneo (los mismos de Sofascore; confirmados el 18-dic por las URL públicas de sofascore.com
de cada liga): RO1 152 (SuperLiga), RS1 210 (Mozzart Bet Superliga), CZ1 172 (Czech First League),
AL1 720 (Abissnet Superiore), BG1 247 (Parva Liga), SW1 215 (Super League). El id de temporada se
resuelve en ejecución (1 petición por liga y temporada, guardado en la caché).

Peticiones:
  1. /api/tournament/{tid}/seasons — 1 por liga (y al cambiar de temporada).
  2. /api/tournament/{tid}/season/{sid}/matches/last/{página} — 30 partidos por página, con
     marcador y descanso (homeScore.period1). Reanudable por página.
  3. /api/match/{id}/statistics — 1 por partido terminado (periodo ALL → grupos → items: tiros,
     a puerta, córners, faltas, amarillas, rojas). Tarjeta ausente (sin item, o con un solo lado) =
     SIN DATO, nunca 0 (decisión del usuario, 18-dic): HY/AY (o HR/AR) vacíos en la fila; el partido
     se guarda (el resto de estadísticas cuenta) y la lectura lo deja fuera solo de las tarjetas.
     Partido sin descanso en el listado → fuera sin pedir estadísticas. Sin estadísticas → 2 intentos
     en pasadas distintas y fuera.
Si las 3 primeras peticiones de estadísticas no traen datos utilizables, PARA y lo deja anotado en la
caché (probe.json): no vuelve a gastar hasta que se borre esa caché.

Diagnóstico de tarjetas (18-dic, sin peticiones extra: solo con la respuesta de /statistics que ya se
baja): ¿Sofascore manda 0 explícitos o omite el ítem cuando no hay tarjetas? Por liga y para cada partido
guardado se mira el ítem de amarillas y el de rojas del periodo ALL: presente con total > 0, presente con
0 explícito en algún lado (y 0-0), presente con un solo lado, o ausente del todo. Se acumula en el estado
de la liga ({div}.json, "cards_diag") y sale en el log ("Tarjetas ...") y en el resumen ("tarjetas").
Mientras no esté claro, esas ligas NO se usan para tarjetas (CARDS_UNVERIFIED_DIVS en
collectors/extra_league_csv.py); el CSV se guarda igual (vacío si no hay dato).

Log: peticiones, cuota restante según la cabecera y, por liga, partidos cargados/pendientes, sin
estadísticas, sin descanso y el diagnóstico de tarjetas. Ni equipos ni ids de partido.
Entorno: FOOTBALL_RAPID_API_KEY, CACHE_DIR (extra_allsports_cache), ACB_CACHE_DIR (acb_players_cache),
MAX_REQUESTS (≤ 90), DRY_RUN (1 = no escribe), IGNORE_WINDOW (solo tests).
"""
from __future__ import annotations

import gzip
import hashlib
import importlib
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "services", "sports-agent"))
# Al final (no delante): la raíz del repo tiene otro main.py que taparía el de sports-agent en los tests.
for _p in (os.path.join(ROOT, "scripts", "ops"), ROOT):
    if _p not in sys.path:
        sys.path.append(_p)

import acb_players_load as acb  # noqa: E402  (guardas de cuota y estado de la recarga de la ACB)
from acb_players_load import MARGIN, Api, Stop, in_window  # noqa: E402,F401

FIRST = (("RO1", 152), ("RS1", 210), ("CZ1", 172), ("AL1", 720), ("BG1", 247))
LATE = (("SW1", 215),)
TOURNAMENTS = dict(FIRST + LATE)
PAGE_SIZE = 30
MAX_ATTEMPTS = 2
PROBE_N = 3                  # primeras peticiones de estadísticas que tienen que traer datos
SAVE_EVERY = 20
# Sofascore: clave del item → columnas (local, visitante); por nombre si no viene la clave
STAT_KEYS = {"totalShotsOnGoal": ("HS", "AS"), "shotsOnGoal": ("HST", "AST"), "cornerKicks": ("HC", "AC"),
             "fouls": ("HF", "AF"), "yellowCards": ("HY", "AY"), "redCards": ("HR", "AR")}
STAT_NAMES = {"total shots": "totalShotsOnGoal", "shots on target": "shotsOnGoal", "corner kicks": "cornerKicks",
              "fouls": "fouls", "yellow cards": "yellowCards", "red cards": "redCards"}
CARD_KEYS = ("yellowCards", "redCards")     # ausente = sin dato (columnas vacías), nunca 0
CARD_LABELS = {"yellowCards": "amarillas", "redCards": "rojas"}
# Categorías del diagnóstico de tarjetas por partido y tipo (ítem del periodo ALL)
DIAG_CATS = ("mayor_0", "con_0", "cero_cero", "un_lado", "ausente")
_EVENT_KEYS = ("id", "status", "homeTeam", "awayTeam", "homeScore", "awayScore", "startTimestamp")


def season_label(now: datetime) -> str:
    """Temporada en curso como la nombra la API ('26/27'); estas ligas empiezan en julio."""
    y = now.year if now.month >= 7 else now.year - 1
    return f"{y % 100:02d}/{(y + 1) % 100:02d}"


def fdco_code(label: str) -> str:
    """'26/27' → '2627' (código de football-data)."""
    return label.replace("/", "")


# ── ¿Terminó la recarga de la ACB? ─────────────────────────────────────────────

def acb_reload_done(acb_cache: str, now: datetime) -> tuple[bool, str]:
    """Lee la caché de acb_players_load: temporadas pasadas completas ({t}.state.json complete) y la
    actual con el listado completo ({t}.acb.json) y todos sus terminados cargados o descartados."""
    if not os.path.isdir(acb_cache):
        return False, "no hay caché de la ACB"
    cur = acb.current_code(now)
    for s in acb.npp.seasons_of("ACB")["all"]:
        if s == cur:
            continue
        p = os.path.join(acb_cache, f"{s}.state.json")
        state = json.load(open(p, encoding="utf-8")) if os.path.exists(p) else {}
        if not state.get("complete"):
            return False, f"temporada {s} de la ACB sin completar"
    st = acb.load_acb_state(acb_cache, cur)
    if not st.get("listing_complete"):
        return False, f"listado de {cur} de la ACB sin completar"
    games = set()
    gp = os.path.join(acb_cache, f"{cur}.jsonl.gz")
    if os.path.exists(gp):
        with gzip.open(gp, "rt", encoding="utf-8") as f:
            games = {str(json.loads(line)["gid"]) for line in f if line.strip()}
    sp = os.path.join(acb_cache, f"{cur}.state.json")
    skipped = set(map(str, (json.load(open(sp, encoding="utf-8")) if os.path.exists(sp) else {}).get("skipped") or []))
    pend = [k for k, e in st["events"].items()
            if (e.get("status") or {}).get("type") == "finished" and k not in games and k not in skipped]
    if pend:
        return False, f"{len(pend)} partidos de {cur} de la ACB pendientes"
    return True, "recarga de la ACB terminada (mantenimiento)"


# ── Conversión ─────────────────────────────────────────────────────────────────

def _num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    try:
        return int(float(str(v).strip().rstrip("%")))
    except (TypeError, ValueError):
        return None


def stats_from_response(data: dict) -> dict | None:
    """/api/match/{id}/statistics → {clave: (local, visitante)} del periodo ALL (None si no hay)."""
    allp = _all_period(data)
    if allp is None:
        return None
    out = {}
    for g in allp.get("groups") or []:
        for it in g.get("statisticsItems") or []:
            k = it.get("key")
            if k not in STAT_KEYS:
                k = STAT_NAMES.get(str(it.get("name") or "").strip().lower())
            if not k or k in out:
                continue
            h = _num(it.get("homeValue")) if it.get("homeValue") is not None else _num(it.get("home"))
            a = _num(it.get("awayValue")) if it.get("awayValue") is not None else _num(it.get("away"))
            if h is not None and a is not None:
                out[k] = (h, a)
    return out


def _all_period(data) -> dict | None:
    periods = (data or {}).get("statistics") or [] if isinstance(data, dict) else []
    return next((p for p in periods if str(p.get("period")).upper() == "ALL"), None)


def card_items_diag(data) -> dict | None:
    """Respuesta de /statistics → {"yellowCards"|"redCards": categoría} según venga el ítem en el periodo
    ALL (el primero, como stats_from_response): "mayor_0" (los dos lados > 0), "con_0" (un lado 0 y el
    otro > 0), "cero_cero" (0 explícito en los dos), "un_lado" (ítem con un solo lado legible) o
    "ausente" (sin ítem). None si no hay periodo ALL. No pide nada: solo mira lo ya bajado."""
    allp = _all_period(data)
    if allp is None:
        return None
    seen = {}
    for g in allp.get("groups") or []:
        for it in g.get("statisticsItems") or []:
            k = it.get("key")
            if k not in STAT_KEYS:
                k = STAT_NAMES.get(str(it.get("name") or "").strip().lower())
            if k in CARD_KEYS and k not in seen:
                seen[k] = it
    out = {}
    for k in CARD_KEYS:
        it = seen.get(k)
        if it is None:
            out[k] = "ausente"
            continue
        h = _num(it.get("homeValue")) if it.get("homeValue") is not None else _num(it.get("home"))
        a = _num(it.get("awayValue")) if it.get("awayValue") is not None else _num(it.get("away"))
        if h is None or a is None:
            out[k] = "un_lado"
        elif h == 0 and a == 0:
            out[k] = "cero_cero"
        elif h == 0 or a == 0:
            out[k] = "con_0"
        else:
            out[k] = "mayor_0"
    return out


def new_cards_diag() -> dict:
    return {"partidos": 0, **{k: {c: 0 for c in DIAG_CATS} for k in CARD_KEYS}}


def add_cards_diag(diag: dict, item_diag: dict | None) -> None:
    """Suma un partido guardado al diagnóstico de la liga (sin periodo ALL no se cuenta)."""
    if not item_diag:
        return
    diag["partidos"] = int(diag.get("partidos") or 0) + 1
    for k in CARD_KEYS:
        d = diag.setdefault(k, {c: 0 for c in DIAG_CATS})
        d[item_diag[k]] = int(d.get(item_diag[k]) or 0) + 1


def cards_diag_summary(diag: dict) -> dict:
    """Diagnóstico acumulado → resumen legible por tipo y veredicto: ¿manda Sofascore 0 explícitos?"""
    n = int((diag or {}).get("partidos") or 0)
    out = {"partidos con estadísticas": n}
    for k in CARD_KEYS:
        d = {c: int(((diag or {}).get(k) or {}).get(c) or 0) for c in DIAG_CATS}
        zero = d["con_0"] + d["cero_cero"]
        if not n:
            verdict = "sin partidos todavía"
        elif zero:
            verdict = "manda 0 explícitos"
        elif d["ausente"]:
            verdict = "nunca 0 explícito y ausente en algunos: posible omisión de ceros"
        else:
            verdict = "sin 0 explícitos ni ausentes todavía"
        out[CARD_LABELS[k]] = {"presente >0": d["mayor_0"] + d["con_0"], "presente con 0 en algún lado": zero,
                               "0-0 explícito": d["cero_cero"], "un solo lado": d["un_lado"],
                               "ausente": d["ausente"], "veredicto": verdict}
    return out


def has_halftime(ev: dict) -> bool:
    return all((ev.get(s) or {}).get("period1") is not None for s in ("homeScore", "awayScore"))


def row_from_allsports(ev: dict, stats_data: dict | None) -> tuple[dict | None, str | None]:
    """Evento del listado + respuesta de /statistics → (fila con columnas de football-data, None) o
    (None, motivo)."""
    if (ev.get("status") or {}).get("type") != "finished":
        return None, "no_terminado"
    hs, as_ = ev.get("homeScore") or {}, ev.get("awayScore") or {}
    ft = [s.get("normaltime") if s.get("normaltime") is not None else s.get("current") for s in (hs, as_)]
    if any(v is None for v in ft):
        return None, "sin_marcador"
    if not has_halftime(ev):
        return None, "sin_descanso"
    ts = ev.get("startTimestamp")
    home = ((ev.get("homeTeam") or {}).get("name") or "").strip()
    away = ((ev.get("awayTeam") or {}).get("name") or "").strip()
    if not ts or not home or not away:
        return None, "sin_fecha_o_nombre"
    st = stats_from_response(stats_data)
    if not st:
        return None, "sin_estadisticas"
    if any(k not in st for k in STAT_KEYS if k not in CARD_KEYS):
        return None, "estadisticas_incompletas"
    row = {"Date": datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%d/%m/%Y"),
           "HomeTeam": home, "AwayTeam": away, "FTHG": int(ft[0]), "FTAG": int(ft[1]),
           "HTHG": int(hs["period1"]), "HTAG": int(as_["period1"])}
    for k, (ch, ca) in STAT_KEYS.items():
        # Tarjetas sin dato (o con un solo lado): las dos columnas vacías, nunca 0
        row[ch], row[ca] = st[k] if k in st else ("", "")
    return row, None


def cards_missing(row: dict) -> bool:
    """La fila no tiene el dato completo de amarillas o de rojas (columnas vacías)."""
    return any(row.get(c) in ("", None) for c in ("HY", "AY", "HR", "AR"))


# ── Estado ─────────────────────────────────────────────────────────────────────

def _path(cache: str, name: str) -> str:
    return os.path.join(cache, f"{name}.json")


def _load(cache: str, name: str, default: dict) -> dict:
    out = dict(default)
    if os.path.exists(_path(cache, name)):
        out.update(json.load(open(_path(cache, name), encoding="utf-8")))
    return out


def _save(cache: str, name: str, data: dict) -> None:
    os.makedirs(cache, exist_ok=True)
    tmp = _path(cache, name) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, _path(cache, name))


def new_league_state(label: str) -> dict:
    return {"label": label, "sid": None, "season_name": None, "events": {}, "listing_complete": False,
            "next_page": 0, "rows": {}, "attempts": {}, "skipped": [], "no_ht": [], "saved_hash": None,
            "cards_diag": new_cards_diag()}


def load_league(cache: str, div: str, label: str) -> dict:
    st = _load(cache, div, new_league_state(label))
    if st.get("label") != label:          # temporada nueva: se empieza de cero (la anterior ya se guardó)
        st = new_league_state(label)
    return st


def load_probe(cache: str) -> dict:
    return _load(cache, "probe", {"verified": False, "failures": 0, "blocked": None})


def pending(st: dict) -> list[str]:
    """Terminados con descanso, sin fila y sin descartar; los más recientes primero."""
    done = set(st["rows"]) | set(st["skipped"]) | set(st["no_ht"])
    return [k for k, e in sorted(st["events"].items(), key=lambda kv: -(kv[1].get("startTimestamp") or 0))
            if (e.get("status") or {}).get("type") == "finished" and k not in done]


def loaded(st: dict) -> bool:
    return bool(st.get("listing_complete")) and not pending(st)


def sorted_rows(st: dict) -> list[dict]:
    def key(r):
        d, m, y = r["Date"].split("/")
        return (y, m, d, r["HomeTeam"], r["AwayTeam"])
    return sorted(st["rows"].values(), key=key)


def rows_hash(rows: list[dict]) -> str:
    return hashlib.sha1(json.dumps(rows, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


# ── Una liga ───────────────────────────────────────────────────────────────────

def resolve_season(api: Api, tid: int, st: dict, counters: Counter) -> bool:
    if st.get("sid"):
        return True
    _, data = api.get(f"/api/tournament/{tid}/seasons", "temporadas")
    for s in (data or {}).get("seasons") or []:
        if str(s.get("year")) == st["label"] and isinstance(s.get("id"), int):
            st["sid"], st["season_name"] = s["id"], s.get("name")
            return True
    counters["sin temporada en curso"] += 1
    return False


def list_matches(api: Api, tid: int, st: dict, counters: Counter) -> None:
    """Carga: reanudable por página hasta la última. Cargada: página 0 y la siguiente solo mientras
    toda la página sea nueva (como la ACB)."""
    events = st["events"]
    daily = bool(st["listing_complete"])
    page = 0 if daily else int(st.get("next_page") or 0)
    while True:
        code, data = api.get(f"/api/tournament/{tid}/season/{st['sid']}/matches/last/{page}", "listado")
        if data is None:
            if code == 404 and not daily:
                st["listing_complete"] = True
            return
        evs = [e for e in data.get("events") or [] if isinstance(e, dict) and isinstance(e.get("id"), int)]
        new = 0
        for e in evs:
            k = str(e["id"])
            new += k not in events
            events[k] = {x: e[x] for x in _EVENT_KEYS if x in e}
        counters["partidos listados nuevos"] += new
        more = bool(data.get("hasNextPage")) and len(evs) >= PAGE_SIZE
        if daily:
            if not more or not evs or new < len(evs):
                return
        else:
            st["next_page"] = page + 1
            if not more:
                st["listing_complete"] = True
                return
        page += 1


def fill_stats(api: Api, cache: str, div: str, st: dict, probe: dict, counters: Counter) -> None:
    # Sin descanso en el listado: fuera sin gastar
    for k, e in st["events"].items():
        if ((e.get("status") or {}).get("type") == "finished" and not has_halftime(e)
                and k not in st["no_ht"] and k not in st["rows"]):
            st["no_ht"].append(k)
    for i, k in enumerate(pending(st)):
        code, data = api.get(f"/api/match/{k}/statistics", "estadísticas")
        row, why = row_from_allsports(st["events"][k], data)
        if row is not None:
            st["rows"][k] = row
            st["attempts"].pop(k, None)
            if cards_missing(row):
                counters["sin dato de tarjetas"] += 1
            add_cards_diag(st["cards_diag"], card_items_diag(data))
            if not probe["verified"]:
                probe["verified"] = True
                _save(cache, "probe", probe)
        else:
            why = why if data is not None or why == "no_terminado" else (f"HTTP {code}" if code else "red")
            counters[f"sin datos ({why})"] += 1
            n = int(st["attempts"].get(k, 0)) + 1
            st["attempts"][k] = n
            if n >= MAX_ATTEMPTS:
                st["skipped"].append(k)
            if not probe["verified"]:
                probe["failures"] = int(probe.get("failures") or 0) + 1
                if probe["failures"] >= PROBE_N:
                    probe["blocked"] = (f"las {PROBE_N} primeras peticiones de estadísticas no trajeron datos "
                                        f"utilizables (última: {why}); no se gasta más hasta revisar la ruta "
                                        "/api/match/{id}/statistics y borrar la caché")
                _save(cache, "probe", probe)
                if probe["blocked"]:
                    raise Stop(probe["blocked"])
        if i % SAVE_EVERY == SAVE_EVERY - 1:
            _save(cache, div, st)


# ── Pasada ─────────────────────────────────────────────────────────────────────

def _store():
    return importlib.import_module("collectors.extra_league_csv")


def run(api: Api, cache: str, now: datetime, counters: Counter, dry_run: bool = False, store=None) -> dict:
    label = season_label(now)
    code = fdco_code(label)
    probe = load_probe(cache)
    states = {div: load_league(cache, div, label) for div in TOURNAMENTS}
    stop = probe.get("blocked")
    if not stop:
        try:
            for div, tid in FIRST + LATE:
                if (div, tid) in LATE and not all(loaded(states[d]) for d, _ in FIRST):
                    counters[f"{div} espera a que las 5 primeras estén cargadas"] += 1
                    continue
                st = states[div]
                before = api.done
                try:
                    if not resolve_season(api, tid, st, counters):
                        continue
                    list_matches(api, tid, st, counters)
                    fill_stats(api, cache, div, st, probe, counters)
                finally:
                    counters[f"{div} peticiones"] += api.done - before
                    _save(cache, div, st)
        except Stop as e:
            stop = str(e)
    store_mod = None
    out = {}
    for div in TOURNAMENTS:
        st = states[div]
        rows = sorted_rows(st)
        h = rows_hash(rows)
        saved = "sin cambios"
        if rows and h != st.get("saved_hash"):
            try:
                store_mod = store_mod or store or _store()
                wrote = store_mod.save_rows(div, code, rows, "allsportsapi2", dry_run=dry_run)
                saved = "escrito" if wrote else ("dry-run" if dry_run else "igual en Firestore")
                if not dry_run:
                    st["saved_hash"] = h
                    _save(cache, div, st)
            except Exception as e:  # noqa: BLE001
                saved = f"error al guardar ({type(e).__name__})"
                counters["errores al guardar"] += 1
        fin = sum(1 for e in st["events"].values() if (e.get("status") or {}).get("type") == "finished")
        out[f"{div} {code}"] = {"temporada": st.get("season_name"), "terminados listados": fin,
                                "cargados": len(st["rows"]), "pendientes": len(pending(st)),
                                "sin dato de tarjetas": sum(1 for r in st["rows"].values() if cards_missing(r)),
                                "sin estadísticas": len(st["skipped"]), "sin descanso": len(st["no_ht"]),
                                "listado completo": bool(st["listing_complete"]), "cargada": loaded(st),
                                "peticiones": counters.get(f"{div} peticiones", 0), "guardado": saved,
                                "tarjetas": cards_diag_summary(st.get("cards_diag"))}
    out["_stop"] = stop
    return out


def main() -> int:
    now = datetime.now(timezone.utc)
    key = os.environ.get("FOOTBALL_RAPID_API_KEY")
    if not key:
        print("Falta FOOTBALL_RAPID_API_KEY")
        return 1
    cache = os.environ.get("CACHE_DIR", "extra_allsports_cache")
    acb_cache = os.environ.get("ACB_CACHE_DIR", "acb_players_cache")
    done, why = acb_reload_done(acb_cache, now)
    if not done:
        print(f"La recarga de la ACB no ha terminado ({why}): 0 peticiones a allsportsapi2.")
        return 0
    if not in_window(now) and os.environ.get("IGNORE_WINDOW") != "1":
        w = acb.WINDOW
        print(f"Fuera de la ventana {w[0][0]:02d}:{w[0][1]:02d}-{w[1][0]:02d}:{w[1][1]:02d} UTC: no se pide nada.")
        return 0
    probe = load_probe(cache)
    if probe.get("blocked"):
        print(f"PARADO: {probe['blocked']}. 0 peticiones.")
        return 0
    max_req = os.environ.get("MAX_REQUESTS", str(acb.MAX_PER_PASS)).strip()
    if not max_req.isdigit():
        print("MAX_REQUESTS inválido")
        return 1
    dry = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "si", "sí")
    counters: Counter = Counter()
    print(f"{why}: se gasta lo que sobre (margen {MARGIN}).")
    import httpx
    with httpx.Client(timeout=30) as client:
        api = Api(client, key, int(max_req), counters)
        out = run(api, cache, now, counters, dry_run=dry)
    print(f"Peticiones a allsportsapi2: {api.done} (tope {api.max}) · cuota restante según la API: "
          f"{api.remaining} · reinicio en {api.reset_min} min")
    print(f"Parada: {out.pop('_stop') or 'nada pendiente'}")
    for k, v in out.items():
        print(f"{k}: {v}")
    for k, v in out.items():
        t = v["tarjetas"]
        print(f"Tarjetas {k}: {t['partidos con estadísticas']} partidos con estadísticas · "
              + " · ".join(f"{lab}: >0 {t[lab]['presente >0']}, con 0 {t[lab]['presente con 0 en algún lado']} "
                           f"(0-0 {t[lab]['0-0 explícito']}), un lado {t[lab]['un solo lado']}, "
                           f"ausente {t[lab]['ausente']} → {t[lab]['veredicto']}"
                           for lab in CARD_LABELS.values()))
    print(f"Recuentos: {dict(counters)}")
    return 1 if counters.get("errores al guardar") else 0


if __name__ == "__main__":
    sys.exit(main())
