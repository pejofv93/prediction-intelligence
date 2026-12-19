"""Ligas extra por ESPN (Conference 2026/27): Dinamarca (DK1 = den.1) y Noruega (NO1 = nor.1).

Para las fichas de la eliminatoria de la Conference (18-feb-2027) hacen falta partidos de liga, con
estadísticas, de equipos cuyas ligas no están en football-data. ESPN (API pública sin clave, sin
cuota publicada) da por partido tiros, a puerta, córners, faltas y tarjetas, y los goles al descanso.
Se convierten a filas con las columnas del CSV de football-data y se guardan con
collectors/extra_league_csv.save_rows (solo escribe si cambiaron).

Temporadas: la actual y la anterior. Código de temporada = el de football-data ('2627' = 2026/27).
  - Dinamarca (julio-mayo): temporada ESPN 2026 = 2026/27 → '2627'.
  - Noruega (año natural, marzo-diciembre): temporada 2026 → '2627', 2025 → '2526'. Así en
    febrero-2027 (eliminatoria) la temporada completa más reciente (2026) hace de "actual", igual
    que la 2026/27 de las ligas de invierno, y la 2025 de "anterior". La temporada 2027 noruega
    pasa a ser la actual ('2728') cuando empieza (marzo).

Peticiones (site.api.espn.com/apis/site/v2/sports/soccer/{liga}/…):
  1. scoreboard?dates=AAAAMMDD — 1 por día de jornada (los días salen de leagues[0].calendar, que
     viene en cualquier respuesta de scoreboard de esa temporada). Los rangos de fechas dan 400.
  2. summary?event={id} — 1 por partido terminado que falte: boxscore.teams[].statistics
     (totalShots, shotsOnTarget, wonCorners, foulsCommitted, yellowCards, redCards) y
     header.competitions[0].competitors[].linescores (goles por parte → descanso).
Partido sin estadísticas completas o sin descanso → fuera (se cuenta; 2 intentos en pasadas
distintas y se descarta). EXCEPCIÓN (decisión del usuario, 18-dic): si solo faltan las amarillas o las
rojas (la estadística no viene, o viene sin valor, en algún lado) el partido se guarda con HY/AY (o
HR/AR) vacíos: sin dato, nunca 0; la lectura lo deja fuera solo de las tarjetas. Un 0 explícito de
ESPN (displayValue "0") es 0.

Modos (MODE):
  carga         — todo lo que falte de las dos temporadas (~1.000 peticiones la primera vez).
  mantenimiento — solo la temporada en curso y los días de los últimos MAINT_DAYS: 1 petición
                  (el scoreboard de ayer, que además trae el calendario) si no hubo partidos.
Caché/estado en CACHE_DIR ({div}_{temporada}.json): días hechos, partidos, filas y descartados; un
partido terminado y guardado no se vuelve a pedir. Reintentos ante red/5xx/429 con espera.

Log: recuentos por liga y temporada (partidos, sin estadísticas, pendientes, peticiones). Ni equipos
ni ids. Entorno: MODE, CACHE_DIR (extra_espn_cache), MAX_REQUESTS, DRY_RUN (1 = no escribe).
"""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "services", "sports-agent"))
# Al final (no delante): la raíz del repo tiene otro main.py que taparía el de sports-agent en los tests.
if ROOT not in sys.path:
    sys.path.append(ROOT)

BASE = "https://site.api.espn.com/apis/site/v2/sports/soccer"
LEAGUES = {"DK1": "den.1", "NO1": "nor.1"}
SEASON_START_MONTH = {"DK1": 7, "NO1": 3}     # mes en que empieza la temporada
PROBE_MMDD = {"DK1": "0801", "NO1": "0601"}   # un día dentro de la temporada (solo para el calendario)
STATS = {"totalShots": ("HS", "AS"), "shotsOnTarget": ("HST", "AST"), "wonCorners": ("HC", "AC"),
         "foulsCommitted": ("HF", "AF"), "yellowCards": ("HY", "AY"), "redCards": ("HR", "AR")}
CARD_STATS = ("yellowCards", "redCards")   # ausentes = sin dato (columnas vacías), nunca 0
MAINT_DAYS = 7
MAX_ATTEMPTS = 2
DEFAULT_MAX = {"carga": 2500, "mantenimiento": 80}
RETRIES = 3
BACKOFF_S = (3, 10, 30)
MAX_CONSEC_ERRORS = 8
SLEEP_S = 0.4
_BAD_STATUS = ("CANCEL", "POSTPON", "ABANDON", "FORFEIT", "SUSPEND", "DELAY")


class Stop(Exception):
    """No se puede pedir más en esta pasada (motivo en el mensaje)."""


def fdco_code(year: int) -> str:
    """Año de inicio de la temporada ESPN → código de football-data (2026 → '2627')."""
    return f"{year % 100:02d}{(year + 1) % 100:02d}"


def season_years(div: str, now: datetime) -> list[int]:
    """[actual, anterior] en años de ESPN."""
    y = now.year if now.month >= SEASON_START_MONTH[div] else now.year - 1
    return [y, y - 1]


class Http:
    """GET con tope por pasada, pausa de cortesía y reintentos ante red/5xx/429."""

    def __init__(self, client, max_requests: int, counters: Counter, sleep=time.sleep):
        self.client, self.counters, self.sleep = client, counters, sleep
        self.max = max(0, int(max_requests))
        self.done = 0
        self.consec_errors = 0

    def get(self, url: str, tag: str):
        """(código HTTP | None, json | None). Lanza Stop al llegar al tope o tras muchos errores seguidos."""
        code = None
        for attempt in range(RETRIES + 1):
            if self.done >= self.max:
                raise Stop(f"tope de la pasada ({self.max})")
            self.done += 1
            self.counters[f"peticiones {tag}"] += 1
            try:
                r = self.client.get(url)
                code = r.status_code
            except Exception as e:  # noqa: BLE001
                r, code = None, None
                self.counters[f"error de red ({type(e).__name__})"] += 1
            if code == 200:
                self.consec_errors = 0
                self.sleep(SLEEP_S)
                try:
                    return 200, r.json()
                except ValueError:
                    self.counters["no JSON"] += 1
                    return 200, None
            if code is not None and code != 429 and code < 500:
                self.consec_errors = 0
                self.counters[f"HTTP {code}"] += 1
                self.sleep(SLEEP_S)
                return code, None
            # red, 429 o 5xx: se espera y se reintenta
            if code is not None:
                self.counters[f"HTTP {code} (reintento)"] += 1
            if attempt < RETRIES:
                ra = str((r.headers.get("Retry-After") if r is not None else "") or "").strip()
                self.sleep(min(int(ra), 120) if ra.isdigit() else BACKOFF_S[attempt])
        self.consec_errors += 1
        if self.consec_errors >= MAX_CONSEC_ERRORS:
            raise Stop(f"{MAX_CONSEC_ERRORS} peticiones seguidas fallidas (último código {code})")
        return code, None


# ── Conversión ─────────────────────────────────────────────────────────────────

def _int(v):
    try:
        return int(float(str(v).strip()))
    except (TypeError, ValueError):
        return None


def _ddmmyyyy(iso: str) -> str | None:
    try:
        d = datetime.strptime(str(iso)[:10], "%Y-%m-%d")
    except ValueError:
        return None
    return d.strftime("%d/%m/%Y")


def is_finished(status: dict) -> bool:
    t = (status or {}).get("type") or {}
    name = str(t.get("name") or "").upper()
    return bool(t.get("completed")) and not any(b in name for b in _BAD_STATUS)


def row_from_summary(summary: dict) -> tuple[dict | None, str | None]:
    """summary de ESPN → (fila con columnas de football-data, None) o (None, motivo)."""
    try:
        comp = ((summary or {}).get("header") or {}).get("competitions")[0]
    except (TypeError, IndexError):
        return None, "sin_cabecera"
    if not is_finished(comp.get("status") or {}):
        return None, "no_terminado"
    sides = {c.get("homeAway"): c for c in comp.get("competitors") or []}
    if set(sides) < {"home", "away"}:
        return None, "sin_local_visitante"
    fecha = _ddmmyyyy(comp.get("date") or "")
    if not fecha:
        return None, "sin_fecha"
    row = {"Date": fecha}
    for side, p in (("home", "H"), ("away", "A")):
        c = sides[side]
        row[f"{'Home' if side == 'home' else 'Away'}Team"] = ((c.get("team") or {}).get("displayName") or "").strip()
        ft = _int(c.get("score"))
        ls = c.get("linescores") or []
        ht = _int((ls[0] or {}).get("displayValue", (ls[0] or {}).get("value"))) if ls else None
        if ft is None:
            return None, "sin_marcador"
        if ht is None:
            return None, "sin_descanso"
        row[f"FT{p}G"], row[f"HT{p}G"] = ft, ht
    if not row["HomeTeam"] or not row["AwayTeam"]:
        return None, "sin_nombre"
    teams = {t.get("homeAway"): t for t in ((summary.get("boxscore") or {}).get("teams") or [])}
    if set(teams) < {"home", "away"}:
        return None, "sin_estadisticas"
    vals = {side: {s.get("name"): _int(s.get("displayValue", s.get("value")))
                   for s in teams[side].get("statistics") or []} for side in ("home", "away")}
    for key, cols in STATS.items():
        h, a = vals["home"].get(key), vals["away"].get(key)
        if h is None or a is None:
            if key in CARD_STATS:          # tarjetas sin dato (o de un solo lado): vacías, nunca 0
                row[cols[0]] = row[cols[1]] = ""
                continue
            return None, "sin_estadisticas"
        row[cols[0]], row[cols[1]] = h, a
    # ESPN deja todo a 0 cuando no siguió el partido: no es un dato
    if sum(row[c] for c in ("HS", "AS", "HF", "AF", "HC", "AC")) == 0:
        return None, "estadisticas_a_cero"
    return row, None


def cards_missing(row: dict) -> bool:
    """La fila no tiene el dato completo de amarillas o de rojas (columnas vacías)."""
    return any(row.get(c) in ("", None) for c in ("HY", "AY", "HR", "AR"))


def scoreboard_events(sb: dict) -> list[tuple[str, bool]]:
    """[(id, terminado)] del scoreboard."""
    out = []
    for e in (sb or {}).get("events") or []:
        eid = str(e.get("id") or "")
        if not eid:
            continue
        st = e.get("status") or ((e.get("competitions") or [{}])[0].get("status")) or {}
        out.append((eid, is_finished(st)))
    return out


def scoreboard_calendar(sb: dict, year: int) -> list[str] | None:
    """Días de jornada (AAAA-MM-DD) si la respuesta es de la temporada `year`; si no, None."""
    leagues = (sb or {}).get("leagues") or []
    if not leagues:
        return None
    lg = leagues[0]
    if (lg.get("season") or {}).get("year") != year:
        return None
    cal = []
    for c in lg.get("calendar") or []:
        d = c if isinstance(c, str) else (c or {}).get("startDate") or (c or {}).get("value")
        if isinstance(d, str) and len(d) >= 10:
            cal.append(d[:10])
    return sorted(set(cal)) or None


# ── Estado ─────────────────────────────────────────────────────────────────────

def _state_path(cache: str, div: str, code: str) -> str:
    return os.path.join(cache, f"{div}_{code}.json")


def load_state(cache: str, div: str, code: str) -> dict:
    st = {"calendar": None, "days_done": [], "events": {}, "rows": {}, "attempts": {}, "skipped": [],
          "saved_hash": None}
    p = _state_path(cache, div, code)
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            st.update(json.load(f))
    return st


def save_state(cache: str, div: str, code: str, st: dict) -> None:
    os.makedirs(cache, exist_ok=True)
    p = _state_path(cache, div, code)
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(p + ".tmp", p)


def pending(st: dict) -> list[str]:
    skipped = set(st["skipped"])
    return [k for k, fin in sorted(st["events"].items()) if fin and k not in st["rows"] and k not in skipped]


def season_complete(st: dict, today: date) -> bool:
    cal = st.get("calendar")
    if not cal:
        return False
    limit = (today - timedelta(days=2)).isoformat()
    done = set(st["days_done"])
    return cal[-1] <= limit and all(d in done for d in cal) and not pending(st)


def rows_hash(rows: list[dict]) -> str:
    return hashlib.sha1(json.dumps(rows, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def sorted_rows(st: dict) -> list[dict]:
    def key(r):
        d, m, y = r["Date"].split("/")
        return (y, m, d, r["HomeTeam"], r["AwayTeam"])
    return sorted(st["rows"].values(), key=key)


# ── Una temporada ──────────────────────────────────────────────────────────────

def _day(http: Http, div: str, d: str, st: dict, year: int, today: date, counters: Counter) -> None:
    _, sb = http.get(f"{BASE}/{LEAGUES[div]}/scoreboard?dates={d.replace('-', '')}", "scoreboard")
    if sb is None:
        return
    cal = scoreboard_calendar(sb, year)
    if cal:
        st["calendar"] = cal
    for eid, fin in scoreboard_events(sb):
        if fin or eid not in st["events"]:
            st["events"][eid] = fin
    if d <= (today - timedelta(days=2)).isoformat() and d not in st["days_done"]:
        st["days_done"].append(d)


def fill_season(http: Http, div: str, year: int, st: dict, mode: str, today: date, is_current: bool,
                counters: Counter) -> None:
    if season_complete(st, today):
        return
    if mode == "mantenimiento" and not is_current:
        return
    yesterday = (today - timedelta(days=1)).isoformat()
    fetched = set()
    # Calendario: el de la caché; si no hay, el que trae el scoreboard de un día fijo de la temporada.
    if not st.get("calendar"):
        probe = f"{year}-{PROBE_MMDD[div][:2]}-{PROBE_MMDD[div][2:]}"
        _day(http, div, probe, st, year, today, counters)
        fetched.add(probe)
    cal = st.get("calendar")
    if not cal:
        counters[f"{div} {fdco_code(year)}: sin calendario"] += 1
        return
    # Temporada en curso: el scoreboard de ayer refresca el calendario (aplazados) aunque ayer no
    # hubiera jornada: es la única petición del mantenimiento en un día sin partidos.
    if is_current and cal[0] <= yesterday <= cal[-1] and yesterday not in fetched:
        _day(http, div, yesterday, st, year, today, counters)
        fetched.add(yesterday)
        cal = st["calendar"]
    lo = (today - timedelta(days=MAINT_DAYS)).isoformat() if mode == "mantenimiento" else ""
    done = set(st["days_done"])
    for d in cal:
        if d > yesterday or d in done or d in fetched or d < lo:
            continue
        _day(http, div, d, st, year, today, counters)
    fill_summaries(http, div, st, counters)


def fill_summaries(http: Http, div: str, st: dict, counters: Counter) -> None:
    for eid in pending(st):
        code, data = http.get(f"{BASE}/{LEAGUES[div]}/summary?event={eid}", "summary")
        row, why = row_from_summary(data) if data is not None else (None, f"HTTP {code}" if code else "red")
        if row is not None:
            st["rows"][eid] = row
            st["attempts"].pop(eid, None)
            if cards_missing(row):
                counters[f"{div} sin dato de tarjetas"] += 1
            continue
        if why == "no_terminado":
            st["events"][eid] = False
            continue
        counters[f"{div} sin datos ({why})"] += 1
        n = int(st["attempts"].get(eid, 0)) + 1
        st["attempts"][eid] = n
        if n >= MAX_ATTEMPTS:
            st["skipped"].append(eid)


# ── Pasada ─────────────────────────────────────────────────────────────────────

def _store():
    return importlib.import_module("collectors.extra_league_csv")


def run(http: Http, cache: str, mode: str, now: datetime, counters: Counter, dry_run: bool = False,
        store=None) -> dict:
    """Devuelve {"DK1 2627": {...recuentos}, ..., "_stop": motivo|None}."""
    today = now.date()
    stop = None
    plan = [(div, y) for div in LEAGUES for y in season_years(div, now)]
    current = {div: season_years(div, now)[0] for div in LEAGUES}
    states = {}
    try:
        for div, y in plan:
            code = fdco_code(y)
            st = states[(div, code)] = load_state(cache, div, code)
            before = http.done
            try:
                fill_season(http, div, y, st, mode, today, y == current[div], counters)
            finally:
                counters[f"{div} {code} peticiones"] += http.done - before
                save_state(cache, div, code, st)
    except Stop as e:
        stop = str(e)
    # Guardar las filas (save_rows solo escribe si cambiaron; aquí además solo se llama si cambiaron
    # desde la última escritura, para no gastar la lectura de comprobación)
    out = {}
    for div, y in plan:
        code = fdco_code(y)
        st = states.get((div, code)) or load_state(cache, div, code)
        rows = sorted_rows(st)
        h = rows_hash(rows)
        saved = "sin cambios"
        if rows and h != st.get("saved_hash"):
            try:
                store = store or _store()
                wrote = store.save_rows(div, code, rows, "espn", dry_run=dry_run)
                saved = "escrito" if wrote else ("dry-run" if dry_run else "igual en Firestore")
                if not dry_run:
                    st["saved_hash"] = h
                    save_state(cache, div, code, st)
            except Exception as e:  # noqa: BLE001
                saved = f"error al guardar ({type(e).__name__})"
                counters["errores al guardar"] += 1
        out[f"{div} {code}"] = {
            "partidos": len(st["rows"]), "sin estadísticas": len(st["skipped"]), "pendientes": len(pending(st)),
            "sin dato de tarjetas": sum(1 for r in st["rows"].values() if cards_missing(r)),
            # solo días del calendario: el día fijo de sondeo (PROBE_MMDD, p. ej. 1-jun en Noruega) se
            # pide para sacar el calendario y queda en days_done aunque no sea jornada (daba "81/80")
            "días hechos": f"{len(set(st['days_done']) & set(st.get('calendar') or []))}/{len(st.get('calendar') or [])}",
            "completa": season_complete(st, today), "peticiones": counters.get(f"{div} {code} peticiones", 0),
            "guardado": saved}
    out["_stop"] = stop
    return out


def main() -> int:
    now = datetime.now(timezone.utc)
    mode = os.environ.get("MODE", "mantenimiento").strip()
    if mode not in DEFAULT_MAX:
        print(f"MODE inválido ({mode}): carga | mantenimiento")
        return 1
    max_req = os.environ.get("MAX_REQUESTS", "").strip() or str(DEFAULT_MAX[mode])
    if not max_req.isdigit():
        print("MAX_REQUESTS inválido")
        return 1
    dry = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "si", "sí")
    cache = os.environ.get("CACHE_DIR", "extra_espn_cache")
    counters: Counter = Counter()
    import httpx
    with httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}) as client:
        http = Http(client, int(max_req), counters)
        out = run(http, cache, mode, now, counters, dry_run=dry)
    print(f"ESPN ({mode}{', dry-run' if dry else ''}): {http.done} peticiones (tope {http.max})")
    print(f"Parada: {out.pop('_stop') or 'nada pendiente'}")
    for k, v in out.items():
        print(f"{k}: {v}")
    print(f"Recuentos: {dict(counters)}")
    return 1 if counters.get("errores al guardar") else 0


if __name__ == "__main__":
    sys.exit(main())
