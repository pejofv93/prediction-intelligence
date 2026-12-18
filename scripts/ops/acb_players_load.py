"""Recarga y mantenimiento del historial de jugadores de la ACB (np-v1) desde allsportsapi2.

Decisión del usuario (18-dic, tras la prueba run 50281992858: 23/23 jugadores con estadísticas):
recargar TRES temporadas (A2024 de calentamiento, A2025 y la actual A2026) y, después, mantener
la actual al día. Todo en el runner de GitHub Actions y en su caché (CACHE_DIR, el mismo formato
que NBA y Euroliga: {temporada}.jsonl.gz + {temporada}.state.json); 0 lecturas y 0 escrituras de
Firestore; nada en Google Cloud.

Cuota: allsportsapi2 da 100 peticiones al día a FOOTBALL_RAPID_API_KEY, compartida con la recogida
de Europa (_collect_uefa en sports-collect, 17:30 y 05:30 UTC) y con rebuild-elo (03:00); se reinicia
hacia las 07:58 UTC. La recogida de Europa va primero: esta tarea corre DESPUÉS de las dos recogidas
del día de cuota (repartidor, 06:50 UTC) y antes del reinicio, y solo gasta lo que sobra:
  - solo dentro de la ventana WINDOW (06:40-07:50 UTC); fuera, no pide nada;
  - para cuando X-RateLimit-Requests-Remaining ≤ MARGIN (10) o la API responde 429;
  - para si X-RateLimit-Requests-Reset (si viene) dice que el reinicio está a más de
    MAX_RESET_MIN: entonces aún quedan recogidas de ese día de cuota;
  - tope propio por pasada: MAX_PER_PASS (90; el input del workflow solo puede bajarlo).
La primera petición se hace sin saber cuánto queda (no se lee el contador de Firestore): si ya
quedaban ≤ 10, esa deja 9 al final del día de cuota, cuando ya no queda ninguna recogida.

Peticiones (las tres temporadas ≈ 794 en total, ≈ 3-4/día después):
  1. /api/basketball/tournament/264/seasons — solo si falta el id de alguna temporada (1).
  2. /api/basketball/tournament/264/season/{id}/matches/last/{página} — listado, 30 por página.
     Temporadas pasadas: se listan una vez (se guarda la página siguiente: reanudable).
     Temporada actual: cada pasada la página 0 y, solo si toda ella es nueva, la siguiente.
  3. /api/basketball/match/{id}/lineups — 1 por partido terminado que falte (fase regular y
     playoffs). Un partido sin datos (no 200, sin jugadores, puntos que no cuadran) se reintenta
     una vez en otra pasada y después se descarta.
Orden: la temporada actual (mantenimiento) y después de la más reciente a la más antigua.

Log público: solo recuentos, peticiones y la cuota restante. Nada de equipos, jugadores ni ids.
Entorno: FOOTBALL_RAPID_API_KEY, CACHE_DIR (acb_players_cache), MAX_REQUESTS (≤ 90),
SEASONS (por defecto las de LEAGUE_SEASONS["ACB"]), IGNORE_WINDOW (solo tests).
"""
from __future__ import annotations

import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "services", "sports-agent"))
# Al final (no delante): la raíz del repo tiene otro main.py que taparía el de sports-agent en los tests.
for _p in (os.path.join(ROOT, "scripts", "ops"), ROOT):
    if _p not in sys.path:
        sys.path.append(_p)

from analyzers import nba_player_preview as npp  # noqa: E402

HOST = "allsportsapi2.p.rapidapi.com"
BASE = f"https://{HOST}"
TID = npp.ACB_SOFASCORE_TOURNAMENT
MARGIN = 10                     # deja siempre ≥ 10 peticiones (decisión del usuario)
MAX_PER_PASS = 90               # tope propio por pasada
WINDOW = ((6, 40), (7, 50))     # UTC: tras las recogidas del día de cuota y antes del reinicio (~07:58)
MAX_RESET_MIN = 90              # si el reinicio está más lejos, aún quedan recogidas: no se gasta
MAX_ATTEMPTS = 2                # intentos de lineups por partido antes de descartarlo
PAGE_SIZE = 30
SLEEP_S = 0.5
KNOWN_SEASON_IDS = {"A2025": 80922}     # verificado (prueba del 18-dic); el resto sale de /seasons
_EVENT_KEYS = ("id", "status", "homeTeam", "awayTeam", "homeScore", "awayScore", "startTimestamp",
               "roundInfo", "tournament")


class Stop(Exception):
    """Se acabó lo que se puede gastar en esta pasada (motivo en el mensaje)."""


def in_window(now: datetime) -> bool:
    hm = (now.hour, now.minute)
    return WINDOW[0] <= hm <= WINDOW[1]


def current_code(now: datetime) -> str:
    """Temporada en curso con el código de las fichas (= highlightly_basket.season_code(current_season()))."""
    return f"A{now.year if now.month >= 8 else now.year - 1}"


class Api:
    """GET con tope por pasada y freno por cuota restante (cabecera de la API)."""

    def __init__(self, client, key: str, max_requests: int, counters: Counter, sleep=time.sleep):
        self.client, self.key, self.counters, self.sleep = client, key, counters, sleep
        self.max = max(0, min(int(max_requests), MAX_PER_PASS))
        self.done = 0
        self.remaining: int | None = None
        self.reset_min: int | None = None

    def get(self, path: str, kind: str):
        """(código HTTP, json|None). Lanza Stop si no se puede gastar más."""
        if self.done >= self.max:
            raise Stop(f"tope de la pasada ({self.max})")
        if self.remaining is not None and self.remaining <= MARGIN:
            raise Stop(f"cuota restante {self.remaining} ≤ {MARGIN}")
        self.done += 1
        self.counters[kind] += 1
        try:
            r = self.client.get(BASE + path, headers={"x-rapidapi-key": self.key, "x-rapidapi-host": HOST})
        except Exception as e:
            self.counters["errores de red"] += 1
            print(f"  error de red ({type(e).__name__})")
            return None, None
        rem = str(r.headers.get("X-RateLimit-Requests-Remaining") or "").strip()
        if rem.isdigit():
            self.remaining = int(rem)
        reset = str(r.headers.get("X-RateLimit-Requests-Reset") or "").strip()
        if reset.isdigit():
            self.reset_min = int(reset) // 60
        self.sleep(SLEEP_S)
        if r.status_code == 429:
            raise Stop("429 (cuota del día agotada)")
        if reset.isdigit() and int(reset) > MAX_RESET_MIN * 60:
            raise Stop(f"el reinicio de cuota está a {int(reset) // 60} min: aún quedan recogidas de Europa")
        if r.status_code != 200:
            self.counters[f"HTTP {r.status_code}"] += 1
            return r.status_code, None
        try:
            return 200, r.json()
        except ValueError:
            self.counters["no JSON"] += 1
            return 200, None


# ── Caché propia de la ACB (además de la de nba_player_backtest) ───────────────

def _acb_path(cache: str, season: str) -> str:
    return os.path.join(cache, f"{season}.acb.json")


def load_acb_state(cache: str, season: str) -> dict:
    st = {"events": {}, "listing_complete": False, "next_page": 0, "attempts": {}}
    p = _acb_path(cache, season)
    if os.path.exists(p):
        st.update(json.load(open(p, encoding="utf-8")))
    return st


def save_acb_state(cache: str, season: str, st: dict) -> None:
    os.makedirs(cache, exist_ok=True)
    tmp = _acb_path(cache, season) + ".tmp"
    json.dump(st, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, _acb_path(cache, season))


def load_season_ids(cache: str) -> dict:
    p = os.path.join(cache, "seasons.json")
    ids = dict(KNOWN_SEASON_IDS)
    if os.path.exists(p):
        ids.update(json.load(open(p, encoding="utf-8")))
    return ids


def save_season_ids(cache: str, ids: dict) -> None:
    os.makedirs(cache, exist_ok=True)
    json.dump(ids, open(os.path.join(cache, "seasons.json"), "w", encoding="utf-8"))


def season_ids_from(data) -> dict:
    """Respuesta de /seasons → {código: id}."""
    out = {}
    for s in (data or {}).get("seasons") or []:
        code = npp.acb_season_code(s.get("year"))
        if code and isinstance(s.get("id"), int):
            out.setdefault(code, s["id"])
    return out


def _slim(ev: dict) -> dict:
    return {k: ev[k] for k in _EVENT_KEYS if k in ev}


# ── Una temporada ──────────────────────────────────────────────────────────────

def list_season(api: Api, sid: int, st: dict, is_current: bool, counters: Counter) -> None:
    """Completa el listado de la temporada.
    Primera vez (cualquier temporada): reanudable por página (next_page) hasta la última. Si entre
    pasadas entran partidos nuevos en la página 0, el resto se desplaza hacia páginas mayores: al
    reanudar se repiten algunos (sin coste extra de lineups), no se pierde ninguno.
    Ya completa: las pasadas no piden nada; la actual pide la página 0 y la siguiente solo mientras
    toda la página sea nueva."""
    events = st["events"]
    daily = bool(st["listing_complete"])
    if daily and not is_current:
        return
    page = 0 if daily else int(st.get("next_page") or 0)
    while True:
        code, data = api.get(f"/api/basketball/tournament/{TID}/season/{sid}/matches/last/{page}", "listado")
        if data is None:
            if code == 404 and not daily:               # sin más páginas
                st["listing_complete"] = True
            return
        evs = [e for e in data.get("events") or [] if isinstance(e, dict) and isinstance(e.get("id"), int)]
        new = 0
        for e in evs:
            key = str(e["id"])
            new += key not in events
            events[key] = _slim(e)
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


def fill_lineups(api: Api, cache: str, season: str, st: dict, games: dict, skipped: set,
                 counters: Counter) -> None:
    from nba_player_backtest import save_season
    todo = [k for k, e in sorted(st["events"].items(), key=lambda kv: kv[1].get("startTimestamp") or 0)
            if (e.get("status") or {}).get("type") == "finished" and k not in games and k not in skipped]
    try:
        for i, k in enumerate(todo):
            code, data = api.get(f"/api/basketball/match/{k}/lineups", "lineups")
            rec, why = (npp.game_from_allsports(st["events"][k], data, season) if data is not None
                        else (None, f"HTTP {code}" if code else "red"))
            if rec is not None:
                games[k] = rec
                st["attempts"].pop(k, None)
                counters["partidos cargados"] += 1
            elif why == "no_terminado":
                pass
            else:
                n = int(st["attempts"].get(k, 0)) + 1
                st["attempts"][k] = n
                counters[f"sin datos ({why})"] += 1
                if n >= MAX_ATTEMPTS:
                    skipped.add(k)
                    counters["descartados"] += 1
            if i % 20 == 19:
                save_season(cache, season, games, {"skipped": skipped})
                save_acb_state(cache, season, st)
    finally:
        save_season(cache, season, games, {"skipped": skipped, "complete": False})
        save_acb_state(cache, season, st)


def season_done(st: dict, games: dict, skipped: set) -> bool:
    """Temporada pasada completa: listado entero y todos sus terminados en caché o descartados."""
    return bool(st["listing_complete"]) and all(
        k in games or k in skipped for k, e in st["events"].items()
        if (e.get("status") or {}).get("type") == "finished")


def run(api: Api, cache: str, seasons: list[str], now: datetime, counters: Counter) -> dict:
    """Devuelve {temporada: {partidos, fase regular, playoffs, listados, completa}}."""
    from nba_player_backtest import load_season, save_season
    cur = current_code(now)
    order = sorted(seasons, key=lambda s: (s != cur, [-int(s[1:])]))
    ids = load_season_ids(cache)
    stop = None
    try:
        if any(s not in ids for s in order):
            _, data = api.get(f"/api/basketball/tournament/{TID}/seasons", "temporadas")
            ids.update(season_ids_from(data))
            save_season_ids(cache, ids)
        for s in order:
            if s not in ids:
                counters[f"sin id de temporada {s}"] += 1
                continue
            games, state = load_season(cache, s)
            skipped = set(state.get("skipped") or [])
            st = load_acb_state(cache, s)
            if s != cur and state.get("complete"):
                continue
            try:
                list_season(api, ids[s], st, s == cur, counters)
            finally:
                save_acb_state(cache, s, st)
            fill_lineups(api, cache, s, st, games, skipped, counters)
            if s != cur and season_done(st, games, skipped):
                save_season(cache, s, games, {"skipped": skipped, "complete": True})
    except Stop as e:
        stop = str(e)
    out = {}
    for s in seasons:
        games, state = load_season(cache, s)
        st = load_acb_state(cache, s)
        fin = sum(1 for e in st["events"].values() if (e.get("status") or {}).get("type") == "finished")
        out[s] = {"partidos": len(games), "fase regular": sum(1 for g in games.values() if g["stype"] == npp.SEASON_TYPE_RS),
                  "playoffs": sum(1 for g in games.values() if g["stype"] != npp.SEASON_TYPE_RS),
                  "terminados listados": fin, "descartados": len(state.get("skipped") or []),
                  "listado completo": bool(st["listing_complete"]), "completa": bool(state.get("complete"))}
    out["_stop"] = stop
    return out


def main() -> int:
    now = datetime.now(timezone.utc)
    key = os.environ.get("FOOTBALL_RAPID_API_KEY")
    if not key:
        print("Falta FOOTBALL_RAPID_API_KEY")
        return 1
    if not in_window(now) and os.environ.get("IGNORE_WINDOW") != "1":
        print(f"Fuera de la ventana {WINDOW[0][0]:02d}:{WINDOW[0][1]:02d}-{WINDOW[1][0]:02d}:{WINDOW[1][1]:02d} UTC "
              "(después de las recogidas de Europa y antes del reinicio de cuota): no se pide nada.")
        return 0
    max_req = os.environ.get("MAX_REQUESTS", str(MAX_PER_PASS)).strip()
    if not max_req.isdigit():
        print("MAX_REQUESTS inválido")
        return 1
    cache = os.environ.get("CACHE_DIR", "acb_players_cache")
    seasons = [s.strip() for s in os.environ.get("SEASONS", ",".join(npp.seasons_of("ACB")["all"])).split(",")
               if s.strip()]
    counters: Counter = Counter()
    import httpx
    with httpx.Client(timeout=30) as client:
        api = Api(client, key, int(max_req), counters)
        out = run(api, cache, seasons, now, counters)
    print(f"Peticiones a allsportsapi2: {api.done} (tope {api.max}) · {dict(counters)}")
    print(f"Cuota restante según la API: {api.remaining} · reinicio en {api.reset_min} min")
    print(f"Parada: {out.pop('_stop') or 'nada pendiente'}")
    for s, v in out.items():
        print(f"{s}: {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
