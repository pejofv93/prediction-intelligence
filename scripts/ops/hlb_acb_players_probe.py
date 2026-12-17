"""PRUEBA: ¿da Highlightly BALONCESTO estadísticas por jugador en partidos de la ACB?

COMO MÁXIMO 2 peticiones a https://basketball.highlightly.net (tope fijo en el código):
  - sin MATCH_ID:  1) GET /matches?leagueId=ACB&season=SEASON&limit=5&offset=0  → un partido
                      terminado (la temporada anterior, ya completa)
                   2) GET {RUTA}/{id}
  - con MATCH_ID:  1) GET {RUTA}/{id}
                   2) GET la otra ruta, solo si la primera no trae jugadores
  RUTA = /box-score (la ruta de jugadores de Highlightly FÚTBOL; en la documentación de
  baloncesto no aparece) o /matches (detalle del partido, /matches/{id}).

Cada petición se cuenta en el contador de cuota «highlightly_basketball» igual que el cargador
(collectors/highlightly_basket.hlb_get): comprobación previa del contador y después
QuotaManager.track_call con la cabecera x-ratelimit-requests-remaining.
Firestore: SOLO api_quotas/highlightly_basketball_{fecha}. Por petición 2 lecturas (la
comprobación previa y la de track_call) y 1 escritura: como mucho 4 lecturas y 2 escrituras.
(Solo si el contador pasara del 80 % del día, track_call reservaría además el aviso en
api_quota_alerts, igual que en el cargador.) Ninguna otra colección.

El log es público: SOLO códigos HTTP, recuentos y nombres de campos del esquema. Nunca nombres
de jugadores o equipos, ids, marcadores ni valores. No escribe nada más que el contador.

env: HIGHLIGHTLY_API_KEY · MATCH_ID (opcional) · SEASON (opcional, por defecto la anterior a la
actual) · RUTA (box-score | matches; por defecto box-score) · GOOGLE_CLOUD_PROJECT y
FIRESTORE_COLLECTION_PREFIX (para el contador).
"""
from __future__ import annotations

import os
import re
import sys
from collections import Counter
from typing import Optional

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "services", "sports-agent"))

from collectors import highlightly_basket as hb  # noqa: E402

MAX_REQUESTS = 2
RUTAS = ("box-score", "matches")

# Campos que interesan para las fichas (nombre normalizado: minúsculas, solo letras y cifras)
_CANON: dict[str, tuple[str, ...]] = {
    "puntos": ("points", "pts", "totalpoints"),
    "rebotes": ("rebounds", "totalrebounds", "reb", "rebs"),
    "asistencias": ("assists", "ast"),
    "triples": ("threepointsmade", "threepointersmade", "3pointersmade", "3pointsmade", "3pm",
                "fg3m", "tpm", "successful3pointers", "threepointfieldgoalsmade",
                "3pointfieldgoalsmade", "threepointfieldgoals", "3pointfieldgoals", "threepointers",
                "3pointers", "threes"),
    "minutos": ("minutes", "min", "mins", "minutesplayed", "timeplayed", "playedtime"),
}
# Claves de identificación: no son estadísticas (y sus valores nunca se imprimen)
_ID_KEYS = {"id", "name", "fullname", "firstname", "lastname", "shortname", "number", "jersey",
            "jerseynumber", "shirtnumber", "position", "logo", "image", "photo", "team", "player",
            "country", "nationality", "slug", "url"}
_SAFE_NAME = re.compile(r"^[A-Za-z0-9 %/+\-.()_']{1,40}$")
_MAX_FIELDS_SHOWN = 80


class TooManyRequests(Exception):
    """Se intentó una tercera petición: no debe pasar nunca."""


def norm(s) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


def canon_of(field: str) -> Optional[str]:
    n = norm(field)
    for c, names in _CANON.items():
        if n in names:
            return c
    return None


def has_value(v) -> bool:
    return v not in (None, "", "-", "--") and not isinstance(v, (dict, list))


def data_of(raw) -> list:
    if isinstance(raw, dict):
        d = raw.get("data")
        return d if isinstance(d, list) else ([raw] if raw else [])
    return raw if isinstance(raw, list) else []


def find_players(raw, _depth: int = 0) -> list[dict]:
    """Listas de dicts bajo cualquier clave que contenga «player» (players, playerStatistics,
    lineup.players…), a cualquier profundidad (≤ 8). Si una lista es de {player:{…}, statistics}
    cuenta igual: un elemento = un jugador."""
    out: list[dict] = []
    if _depth > 8:
        return out
    if isinstance(raw, dict):
        for k, v in raw.items():
            if "player" in str(k).lower() and isinstance(v, list) and v and \
                    all(isinstance(x, dict) for x in v):
                out.extend(v)
            elif isinstance(v, (dict, list)):
                out.extend(find_players(v, _depth + 1))
    elif isinstance(raw, list):
        for x in raw:
            if isinstance(x, (dict, list)):
                out.extend(find_players(x, _depth + 1))
    return out


def player_fields(p: dict) -> dict[str, bool]:
    """{nombre de campo: trae valor} de un jugador: estadísticas en 'statistics'/'stats' (dict o
    lista de {displayName, value}) y campos planos que no son de identificación."""
    out: dict[str, bool] = {}

    def add(name, v):
        if name is None or norm(name) in _ID_KEYS:
            return
        out[str(name)] = out.get(str(name), False) or has_value(v)

    for k, v in p.items():
        lk = str(k).lower()
        if lk in ("statistics", "stats", "statistic"):
            if isinstance(v, dict):
                for kk, vv in v.items():
                    add(kk, vv)
            elif isinstance(v, list):
                for x in v:
                    if isinstance(x, dict):
                        add(x.get("displayName") or x.get("name") or x.get("type"), x.get("value"))
        elif not isinstance(v, (dict, list)):
            add(k, v)
    return out


def summarize(players: list[dict]) -> dict:
    """Recuentos sin datos: nº de jugadores, por campo cuántos lo traen con valor, y lo mismo
    para puntos/rebotes/asistencias/triples/minutos."""
    per_field: Counter = Counter()
    present: Counter = Counter()
    canon = {c: 0 for c in _CANON}
    canon_src: dict[str, set] = {c: set() for c in _CANON}
    for p in players:
        f = player_fields(p)
        seen: set = set()
        for name, ok in f.items():
            present[name] += 1
            if ok:
                per_field[name] += 1
            c = canon_of(name)
            if c and ok and c not in seen:
                canon[c] += 1
                seen.add(c)
            if c:
                canon_src[c].add(name)
    return {"players": len(players), "fields": dict(present), "filled": dict(per_field),
            "canon": canon, "canon_src": {c: sorted(s) for c, s in canon_src.items()}}


def pick_finished(listing) -> Optional[int]:
    for m in data_of(listing):
        if isinstance(m, dict) and hb.is_finished(m.get("state") or {}) and m.get("id") is not None:
            return m.get("id")
    return None


def shape_keys(raw) -> str:
    """Forma de la respuesta sin datos: tipo, longitud y claves del primer elemento."""
    d = data_of(raw)
    first = d[0] if d and isinstance(d[0], dict) else {}
    keys = sorted(str(k) for k in first if _SAFE_NAME.match(str(k)))
    return f"{type(raw).__name__} · elementos {len(d)} · claves del primero {keys}"


def report(summary: dict) -> list[str]:
    lines = [f"  jugadores: {summary['players']}"]
    if not summary["players"]:
        return lines
    names = sorted(summary["fields"])
    safe = [n for n in names if _SAFE_NAME.match(n)]
    lines.append(f"  campos distintos: {len(names)} (ocultos por formato raro: {len(names) - len(safe)})")
    if len(safe) <= _MAX_FIELDS_SHOWN:
        for n in safe:
            lines.append(f"    {n}: {summary['filled'].get(n, 0)} con valor de {summary['fields'][n]}")
    for c, n in summary["canon"].items():
        lines.append(f"  {c}: {n} de {summary['players']} jugadores · campos {summary['canon_src'][c]}")
    return lines


class Probe:
    """Peticiones con tope duro y el contador de cuota del cargador."""

    def __init__(self, client, api_key: str, quota):
        self.client, self.api_key, self.quota = client, api_key, quota
        self.done = 0

    def _counter_key(self) -> str:
        from shared.api_quota_manager import daily_period
        return f"{hb.HLB_QUOTA_API}_{daily_period(hb.HLB_QUOTA_API)}"

    def get(self, path: str):
        if self.done >= MAX_REQUESTS:
            raise TooManyRequests()
        # Comprobación previa como hlb_get, pero leyendo directo: si Firestore falla NO se pide
        # nada (con _get_doc el fallo se tragaría y la petición quedaría sin contar).
        snap = self.quota._col().document(self._counter_key()).get()
        doc = (snap.to_dict() or {}) if snap.exists else {}
        if hb.requests_available(doc.get("used", 0), doc.get("remaining_reported"), reserve=0) <= 0:
            print("  contador de baloncesto agotado hoy: no se pide nada")
            return None, None
        self.done += 1
        try:
            resp = self.client.get(hb.HLB_BASE + path, headers={"x-rapidapi-key": self.api_key})
        except Exception as e:
            print(f"  error de red ({type(e).__name__}) · la petición cuenta igual")
            self.quota.track_call(hb.HLB_QUOTA_API, None)
            return None, None
        remaining = resp.headers.get("x-ratelimit-requests-remaining")
        self.quota.track_call(hb.HLB_QUOTA_API, remaining)
        print(f"  HTTP {resp.status_code} · cuota restante según la API: {remaining} · "
              f"contador antes {doc.get('used', 0)}")
        try:
            body = resp.json()
        except ValueError:
            body = None
        if resp.status_code != 200:
            keys = sorted(body) if isinstance(body, dict) else type(body).__name__
            print(f"  cuerpo de error (solo claves): {keys}")
            return resp.status_code, None
        return resp.status_code, body


def look(probe: Probe, ruta: str, match_id) -> int:
    path = f"/{ruta}/{match_id}"
    print(f"\n/{ruta}/{{id}}")
    status, raw = probe.get(path)
    if raw is None:
        return 0
    print(f"  forma: {shape_keys(raw)}")
    s = summarize(find_players(raw))
    for line in report(s):
        print(line)
    return s["players"]


def run(client, api_key: str, quota, match_id: Optional[str], season: Optional[int], ruta: str) -> int:
    probe = Probe(client, api_key, quota)
    if not match_id:
        season = season or hb.current_season() - 1
        print(f"/matches?leagueId=ACB&season={season}&limit=5 (buscar un terminado)")
        status, listing = probe.get(f"/matches?leagueId={hb.ACB_LEAGUE_ID}&season={season}"
                                    f"&limit=5&offset=0")
        match_id = pick_finished(listing)
        print(f"  partidos: {len(data_of(listing))} · terminado elegido: {'sí' if match_id else 'no'}")
        if not match_id:
            print(f"\nSin partido terminado. Peticiones: {probe.done}.")
            return 1
        found = look(probe, ruta, match_id)
    else:
        found = look(probe, ruta, match_id)
        if not found:
            otra = RUTAS[1] if ruta == RUTAS[0] else RUTAS[0]
            found = look(probe, otra, match_id)
    print(f"\nPeticiones a Highlightly: {probe.done} (tope {MAX_REQUESTS}). "
          f"Jugadores con estadísticas: {'SÍ' if found else 'NO'}.")
    return 0


def main() -> int:
    key = os.environ.get("HIGHLIGHTLY_API_KEY")
    if not key:
        print("Falta HIGHLIGHTLY_API_KEY")
        return 1
    match_id = (os.environ.get("MATCH_ID") or "").strip() or None
    season_s = (os.environ.get("SEASON") or "").strip()
    ruta = (os.environ.get("RUTA") or RUTAS[0]).strip()
    if match_id and not match_id.isdigit():
        print("MATCH_ID inválido")
        return 1
    if season_s and not season_s.isdigit():
        print("SEASON inválida")
        return 1
    if ruta not in RUTAS:
        print(f"RUTA inválida (una de {RUTAS})")
        return 1
    import httpx
    from shared.api_quota_manager import QuotaManager
    with httpx.Client(timeout=30) as client:
        return run(client, key, QuotaManager(), match_id, int(season_s) if season_s else None, ruta)


if __name__ == "__main__":
    sys.exit(main())
