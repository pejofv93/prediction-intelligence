"""PRUEBA: ¿da allsportsapi2 (RapidAPI, espejo de Sofascore) estadísticas por jugador de la ACB?

COMO MÁXIMO 2 peticiones a https://allsportsapi2.p.rapidapi.com (tope fijo en el código,
MAX_REQUESTS; una tercera lanza TooManyRequests):
  1) GET /api/basketball/tournament/264/season/{SEASON_ID}/matches/last/{PAGE}
     → listado de partidos jugados de una temporada pasada (por defecto 2025/26 = 80922)
  2) GET /api/basketball/match/{id}/lineups
     → box score por jugador de un partido terminado de esa lista
     (solo si la 1 devuelve un partido terminado; si no, se para con 1 petición)

Firestore: 0 lecturas y 0 escrituras. No usa el contador «allsports» de api_quotas (QuotaManager):
sus 2 peticiones no quedan anotadas ahí, pero la siguiente llamada de _collect_uefa guarda
«remaining_reported» con la cabecera real de la API, así que el contador se corrige solo.

El log es público: SOLO código HTTP, cuota restante (cabecera X-RateLimit-Requests-Remaining),
nº de jugadores, nombres de campos de cada jugador y cuántos jugadores traen cada uno con valor.
Nunca nombres de jugadores o equipos, ids, marcadores ni valores.

env: FOOTBALL_RAPID_API_KEY · SEASON_ID (opcional, por defecto 80922) · PAGE (opcional, 0).
"""
from __future__ import annotations

import os
import re
import sys
from collections import Counter
from typing import Optional

MAX_REQUESTS = 2
HOST = "allsportsapi2.p.rapidapi.com"
BASE = f"https://{HOST}"
ACB_TOURNAMENT = 264          # sofascore_client.TOURNAMENTS["acb"]
DEFAULT_SEASON_ID = 80922     # ACB 2025/26 (temporada pasada, completa)
REMAINING_HEADER = "X-RateLimit-Requests-Remaining"

# Nombres de campo que se pueden imprimir (los de Sofascore son camelCase sencillos)
_SAFE_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,39}$")
_MAX_FIELDS_SHOWN = 80
# Claves de nivel jugador que nunca se listan aunque sean planas (identificación)
_ID_KEYS = {"player", "team", "teamid", "id", "name", "shortname", "slug", "jerseynumber",
            "shirtnumber", "country", "usercount"}


class TooManyRequests(Exception):
    """Se intentó una tercera petición: no debe pasar nunca."""


def has_value(v) -> bool:
    return v not in (None, "", "-", "--") and not isinstance(v, (dict, list))


def listing_path(season_id: int, page: int) -> str:
    return f"/api/basketball/tournament/{ACB_TOURNAMENT}/season/{season_id}/matches/last/{page}"


def lineups_path(match_id) -> str:
    return f"/api/basketball/match/{match_id}/lineups"


def pick_finished(listing) -> Optional[int]:
    """Id de un partido terminado del listado (el primero que se encuentre). No se imprime."""
    events = (listing or {}).get("events") if isinstance(listing, dict) else None
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        st = ev.get("status") or {}
        if st.get("type") == "finished" and isinstance(ev.get("id"), int):
            return ev["id"]
    return None


def players_of(lineups) -> list[dict]:
    """Jugadores de home.players + away.players (forma de Sofascore)."""
    out: list[dict] = []
    if not isinstance(lineups, dict):
        return out
    for side in ("home", "away"):
        team = lineups.get(side)
        if isinstance(team, dict) and isinstance(team.get("players"), list):
            out.extend(p for p in team["players"] if isinstance(p, dict))
    return out


def summarize(players: list[dict]) -> dict:
    """Recuentos sin datos.
    stats: {campo de 'statistics': nº de jugadores que lo traen con valor}
    other: {campo plano del jugador (no identificación): nº con valor} (p. ej. substitute)
    position: nº de jugadores con player.position (solo cuántos, nunca cuál)."""
    stats: Counter = Counter()
    other: Counter = Counter()
    position = 0
    with_stats = 0
    for p in players:
        st = p.get("statistics")
        if isinstance(st, dict) and st:
            with_stats += 1
            for k, v in st.items():
                if has_value(v):
                    stats[str(k)] += 1
                else:
                    stats.setdefault(str(k), 0)
        for k, v in p.items():
            if k == "statistics" or isinstance(v, (dict, list)):
                continue
            if re.sub(r"[^a-z]", "", str(k).lower()) in _ID_KEYS:
                continue
            if has_value(v) or isinstance(v, bool):
                other[str(k)] += 1
            else:
                other.setdefault(str(k), 0)
        pl = p.get("player")
        if isinstance(pl, dict) and has_value(pl.get("position")):
            position += 1
    return {"players": len(players), "with_stats": with_stats, "stats": dict(stats),
            "other": dict(other), "position": position}


def _field_lines(title: str, counts: dict, total: int) -> list[str]:
    names = sorted(counts)
    safe = [n for n in names if _SAFE_NAME.match(n)]
    lines = [f"  {title}: {len(names)} (ocultos por formato raro: {len(names) - len(safe)})"]
    for n in safe[:_MAX_FIELDS_SHOWN]:
        lines.append(f"    {n}: {counts[n]} de {total} jugadores")
    return lines


def report(s: dict) -> list[str]:
    lines = [f"  jugadores: {s['players']}"]
    if not s["players"]:
        return lines
    lines.append(f"  con 'statistics' no vacío: {s['with_stats']} de {s['players']}")
    lines += _field_lines("campos estadísticos", s["stats"], s["players"])
    lines += _field_lines("otros campos del jugador", s["other"], s["players"])
    lines.append(f"  player.position: {s['position']} de {s['players']} jugadores")
    return lines


class Probe:
    """Peticiones con tope duro. Sin contador de Firestore: la cuota real sale de la cabecera."""

    def __init__(self, client, api_key: str):
        self.client, self.api_key = client, api_key
        self.done = 0

    def get(self, path: str):
        if self.done >= MAX_REQUESTS:
            raise TooManyRequests()
        self.done += 1
        try:
            resp = self.client.get(BASE + path, headers={"x-rapidapi-key": self.api_key,
                                                         "x-rapidapi-host": HOST})
        except Exception as e:
            print(f"  error de red ({type(e).__name__}) · la petición cuenta igual")
            return None, None
        remaining = resp.headers.get(REMAINING_HEADER)
        if remaining is not None and not str(remaining).strip().isdigit():
            remaining = "?"
        print(f"  HTTP {resp.status_code} · cuota restante según la API: {remaining}")
        if resp.status_code != 200:
            return resp.status_code, None
        try:
            return resp.status_code, resp.json()
        except ValueError:
            print("  respuesta no JSON")
            return resp.status_code, None


def run(client, api_key: str, season_id: int, page: int) -> int:
    probe = Probe(client, api_key)
    print(f"1) listado ACB temporada pasada (matches/last/{page})")
    _, listing = probe.get(listing_path(season_id, page))
    match_id = pick_finished(listing)
    print(f"  partido terminado encontrado: {'sí' if match_id else 'no'}")
    found = 0
    if match_id:
        print("\n2) lineups de un partido terminado")
        _, lineups = probe.get(lineups_path(match_id))
        s = summarize(players_of(lineups))
        for line in report(s):
            print(line)
        found = s["players"] if s["with_stats"] else 0
    print(f"\nPeticiones a allsportsapi2: {probe.done} (tope {MAX_REQUESTS}). "
          f"Jugadores con estadísticas: {'SÍ' if found else 'NO'}.")
    return 0 if match_id else 1


def main() -> int:
    key = os.environ.get("FOOTBALL_RAPID_API_KEY")
    if not key:
        print("Falta FOOTBALL_RAPID_API_KEY")
        return 1
    sid = (os.environ.get("SEASON_ID") or "").strip() or str(DEFAULT_SEASON_ID)
    page = (os.environ.get("PAGE") or "").strip() or "0"
    if not sid.isdigit() or not page.isdigit():
        print("SEASON_ID o PAGE inválidos")
        return 1
    import httpx
    with httpx.Client(timeout=30) as client:
        return run(client, key, int(sid), int(page))


if __name__ == "__main__":
    sys.exit(main())
