"""
services/sports-agent/collectors/highlightly_loader.py

Carga de Highlightly durante el mes de plan PRO (12-nov-2026). SOLO estadísticas para la web de
Tendencias: no lo lee el motor de apuestas, Polymarket ni nada que use cuotas.

Trabajos (job):
  nt           selecciones masculinas senior de Europa y Sudamérica → /statistics por partido
  women        Liga F y WSL (y las ligas femeninas que se pasen en `leagues`) → /statistics
  maint        mantenimiento diario (sirve con la cuota gratuita): lista por fecha los días que
               falten hasta ayer (como mucho 3) en las competiciones vivas de los tres trabajos y
               pide el detalle de lo terminado, con un tope propio de HL_MAINT_DAILY al día.
               Copas (fichas mp-v1-cups): solo los (copa, día) de esos días con alguna ficha de
               copa, y el detalle solo de esos cruces; después gradúa las fichas de copa
               (match_preview_cups_live.run_cup_grade). Sin fichas de copa no gasta nada más.
               Europa (fichas mp-e1): cada día, las competiciones de la temporada en curso (con
               ficha o sin ella) y el detalle de todos sus partidos terminados; después gradúa
               (match_preview_uefa_live.run_uefa_grade). Tras HL_PRO_UNTIL, solo Champions y
               Europa League y con tope propio HL_UEFA_MAINT_DAILY por fecha.
  women_probe  sondeo: 1 listado + 1 /statistics de Frauen-Bundesliga, Serie A, D1 y Champions
  players      box score (jugadores) de los clubes de las 8 ligas → /box-score por partido
  players_v2   vuelve a pedir el box score de los partidos de players YA hechos cuyo doc de
               hl_match_players es de antes del 28-nov-2026 (sin asistencias, remates fuera ni
               xG/xA; hl_matches sin fields_version 2), del más reciente al más antiguo. Deja libre
               HL_LOAD_RESERVE como las demás cargas. Un fallo no toca lo ya guardado.
  cups         copas y supercopas de esos países (CUPS, 2020-2026): solo cruces entre dos equipos
               de las 8 ligas (sacados de players) → /statistics. Va después de players.
  uefa_probe   sondeo de Europa (Champions, Europa League, Conference League), ≤ 10 peticiones (tope: max_requests): por
               competición 1 /leagues (ids, temporadas), 1 listado de la temporada 2025 (recuentos y
               meses, para saber si las previas van en el mismo id) y 1 /statistics (nombres de campo)
  uefa         Europa (UEFA_SEASONS, ids del sondeo): TODOS los partidos (previas, fase principal,
               playoff y eliminatorias), sin filtrar a los equipos de las 8 ligas → /statistics.
               Sin ids en UEFA_SEASONS falla con un error claro (no pide nada).
  uefa_players box score (jugadores) de los partidos de Europa YA guardados en hl_team_stats (grupo
               uefa, terminados), del más reciente al más antiguo → hl_uefa_match_players (colección
               aparte: no entra en el backtest de jugadores de liga). 1 petición por partido, sin
               listados. Deja libre HL_LOAD_RESERVE como las demás cargas. Un box score vacío o con
               error NO se reintenta (UEFA_PLAYERS_MAX_ATTEMPTS = 1: las previas no lo tienen);
               intentos en hl_load_state/uefa_players_failed.
               dry_run: recuento de pendientes por competición y temporada (las peticiones que harían falta).
               Para la sección Jugadores (solo referencia) de las fichas de Europa (9-dic-2026).
  league_ids   mapa de ids de equipo para Europa: busca en /leagues las ligas con CSV de fuera de
               las 8 (B1, T1, G1, SC0, E1, I2, F2, D2) y lista por temporada esas (2020/21 a la
               actual) y las 8 de 2020/21 a 2023/24 → hl_league_listing. Sin estadísticas. dry_run:
               solo las búsquedas de ligas.

Cada pasada: 1) lista los partidos de cada (competición, temporada) pendiente, 2) pide el
detalle de los partidos terminados que falten, del más reciente al más antiguo, hasta el tope
de la pasada. Reanudable: un partido hecho no se vuelve a pedir; uno vacío o con error se
reintenta hasta HL_MAX_ATTEMPTS. dry_run (por defecto en el endpoint) solo lista y cuenta: no
escribe nada ni pide detalle.

Selecciones — qué equipos entran:
  - Son selecciones por construcción: solo se listan competiciones de selecciones (clasificación
    del Mundial, Nations League, Euro, Copa América, Mundial y la liga "Friendlies" 9294, que en
    Highlightly es solo de selecciones: los amistosos de clubes van en "Friendlies Clubs" y los
    femeninos en "Friendlies Women").
  - Fuera juveniles y femeninas por el nombre (U17…U23, Olympic, Women, " W"…).
  - Europa y Sudamérica: las selecciones que aparecen en las competiciones propias de cada
    confederación (CORE: clasificación del Mundial de Europa y de Sudamérica, clasificación de la
    Euro y Nations League). En Mundial, Copa América y amistosos se guarda el partido si juega al
    menos una de ellas. La lista sale de los datos, sin mantenerla a mano.

Colecciones (por shared.firestore_client.col, migran con el resto):
  hl_team_stats/{match_id}        nt, women, cups y uefa (group = "cups" / "uefa"): partido +
                                  estadísticas de equipo de los dos lados (uefa además comp y round)
  hl_matches/{match_id}           players: partido + estado del box score (como highlightly_players)
  hl_match_players/{match_id}     players: un doc por partido con los jugadores de los dos equipos
  hl_load_state/{clave}           avance del listado por (trabajo, competición, temporada) y la
                                  lista de selecciones de Europa y Sudamérica (nt_core_teams)
"""
import asyncio
import logging
import os
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote

import httpx

from collectors import highlightly_players as hp

logger = logging.getLogger(__name__)

HL_LOAD_RESERVE = 1000          # lo que la carga deja siempre libre (fichas SP2, pruebas a mano)
HL_LOAD_MAX_PER_RUN = 3000      # tope por pasada aunque quede cuota
HL_LOAD_CONCURRENCY = 5         # peticiones a la vez (el plan PRO admite 12/s)
HL_RELIST_HOURS = 20            # una temporada con partidos sin terminar se vuelve a listar tras 20 h
HL_MAINT_DAILY = 50             # mantenimiento: tope propio al día (de las 100 gratuitas; el resto,
                                # para las fichas SP2 y las pruebas a mano)
HL_MAINT_MAX_DAYS = 3           # mantenimiento: días que recupera como mucho si no corrió

TEAM_STATS, MATCHES, PLAYERS, STATE = "hl_team_stats", "hl_matches", "hl_match_players", "hl_load_state"
UEFA_PLAYERS = "hl_uefa_match_players"    # box score de Europa (job uefa_players)
UEFA_PLAYERS_FAILED = "uefa_players_failed"     # hl_load_state: {match_id: intentos fallidos}
UEFA_PLAYERS_CHUNK = 300                        # box scores pedidos y guardados por tanda
# Un solo intento por partido (9-dic): en la 1.ª pasada, 974 de 3.000 salieron sin box score, repartidos
# como las rondas previas (≈40-65 CL, ≈80 EL, ≈180-210 ECL por temporada): falta fija, no un fallo
# pasajero. Reintentar costaría ~3.600 peticiones más sin datos.
UEFA_PLAYERS_MAX_ATTEMPTS = 1
CUP_PREVIEWS = "match_previews_cups"     # fichas de copa: el mantenimiento gradúa las suyas
CUP_GRADE_LOOKBACK_DAYS = 14             # = GRADE_LOOKBACK_DAYS de match_preview_store

# (id de liga, temporada, ¿CORE?) — ids verificados el 12-nov-2026.
NT_CORE = [(28016, 2020), (28016, 2024),          # clasificación del Mundial, Europa
           (817744, 2023),                        # clasificación de la Euro
           (5039, 2020), (5039, 2022), (5039, 2024), (5039, 2026),   # Nations League
           (29718, 2022), (29718, 2026)]          # clasificación del Mundial, Sudamérica
NT_OTHER = [(4188, 2020), (4188, 2024),           # Euro
            (8443, 2021), (8443, 2024),           # Copa América
            (1635, 2022), (1635, 2026),           # Mundial
            *[(9294, y) for y in range(2020, 2027)]]   # amistosos de selecciones
WOMEN_BASE = [(lid, y) for lid in (121626, 38228) for y in (2023, 2024, 2025, 2026)]   # Liga F, WSL
WOMEN_PROBE = {70566: "Frauen-Bundesliga", 119073: "Serie A Women", 55248: "Feminine Division 1",
               1014325: "UEFA Women's Champions League"}
# Ediciones de cada liga extra. La Champions femenina cambió de id con el formato de liga (2025):
# 2023 y 2024 están en 447559 (15 campos: córners, tarjetas, remates y faltas; sin xG).
WOMEN_EXTRA_SEASONS = {1014325: [(447559, 2023), (447559, 2024), (1014325, 2025), (1014325, 2026)]}
# 2023/24 añadida el 28-nov-2026 (decisión del usuario, antes del fin del PRO): con 2023/24 de
# calentamiento el backtest de jugadores evalúa tres temporadas.
PLAYER_SEASONS = ("2324", "2425", "2526", "2627")
# Equipos «de las 8 ligas» para las copas: las temporadas de siempre (2023/24 no cambia las copas).
CUP_TEAM_SEASONS = ("2425", "2526", "2627")
# Mantenimiento: competiciones vivas. Se lista por fecha, así que las temporadas nuevas de estas
# ligas entran solas. Las fases finales (Euro, Copa América, Mundial) se añaden a mano cuando toquen.
MAINT_NT = [(28016, True), (817744, True), (5039, True), (29718, True), (9294, False)]
# Copas y supercopas de los países de las 8 ligas (ids verificados el 14-nov-2026). Solo se guardan
# los cruces entre dos equipos que ya tenemos en las ligas (hl_matches de players), con estadísticas
# de equipo: para fichas de copa "solo referencia" y para medir la diferencia con la liga.
CUPS = {122477: "Copa del Rey", 473940: "Supercopa de España",
        39079: "FA Cup", 41632: "League Cup", 450112: "Community Shield",
        117371: "Coppa Italia", 466281: "Supercoppa",
        69715: "DFB-Pokal", 450963: "DFL-Supercup",
        56950: "Coupe de France", 448410: "Trophée des Champions",
        82480: "Taça de Portugal", 83331: "Taça da Liga", 468834: "Supertaça",
        77374: "KNVB Beker", 462877: "Johan Cruijff Schaal"}
CUP_SEASONS = (2026, 2025, 2024, 2023, 2022, 2021, 2020)   # la más reciente primero
CUP_CURRENT_SEASON = 2026
CUP_TEAMS_MAX_DAYS = 7          # la lista de equipos de liga se recalcula como mucho cada 7 días
CUP_TEAMS_MIN = 100             # menos equipos = players sin cargar: no se lista nada
# Europa (CL, EL, ECL). Ids de Highlightly del sondeo uefa_probe del 24-nov-2026: un solo id por
# competición en todas las temporadas, con las previas dentro (2025/26: CL 281 partidos, EL 271,
# ECL 409, frente a 189/189/153 de fase principal y eliminatorias). Por competición, lista de
# (id, temporada); temporada = año de inicio (2025 = 2025/26). De 2020/21 a la actual; la ECL
# empieza en 2021/22. Si un id cambiara con el formato, se añade aquí con la misma competición.
UEFA_COMPS = ("CL", "EL", "ECL")
_UEFA_IDS = {"CL": 2486, "EL": 3337, "ECL": 722432}
_UEFA_FIRST = {"CL": 2020, "EL": 2020, "ECL": 2021}
UEFA_CURRENT_SEASON = 2026
UEFA_SEASONS: dict[str, list[tuple[int, int]]] = {
    c: [(_UEFA_IDS[c], y) for y in range(_UEFA_FIRST[c], UEFA_CURRENT_SEASON + 1)] for c in UEFA_COMPS}
UEFA_PROBE = {"CL": "Champions League", "EL": "Europa League", "ECL": "Conference League"}
# /leagues?leagueName= busca por el nombre EXACTO (sondeo del 24-nov: "Champions League" → 0 ligas).
# Se prueban en orden y se para en el primero que devuelve algo.
UEFA_PROBE_NAMES = {"CL": ["UEFA Champions League"],
                    "EL": ["UEFA Europa League"],
                    "ECL": ["UEFA Europa Conference League", "UEFA Conference League"]}
UEFA_PROBE_SEASON = 2025
# Partidos de fase principal + playoff + eliminatorias en 2025/26 (sin previas): si el listado trae
# muchos más, las previas van en el mismo id.
UEFA_MAIN_PHASE_2025 = {"CL": 189, "EL": 189, "ECL": 153}
# Mantenimiento de Europa (fichas mp-e1): cada día pendiente lista por fecha las competiciones de la
# temporada en curso (tengan ficha o no) y pide el detalle de TODOS sus partidos terminados, así el
# historial europeo no depende del listado por temporada (27-nov: 45 partidos del 25 y 26-nov nunca
# llegaron a guardarse con él). Después de HL_PRO_UNTIL, solo Champions y Europa League y con un tope
# propio por fecha (UTC) dentro de los HL_MAINT_DAILY: un jueves de EL son 2 listados + 18 detalles.
# Lo que no quepa queda en el backlog para el día siguiente.
UEFA_PREVIEWS = "match_previews_uefa"
UEFA_MAINT_POST_PRO = ("CL", "EL")
HL_UEFA_MAINT_DAILY = 20

# Mapa de ids de equipo para Europa (job league_ids, 27-nov): listado por temporada de las ligas con
# CSV que no están en hl_matches (players solo tiene las 8 ligas desde 2024/25) → un documento por
# (liga, temporada) en hl_league_listing con id, fecha e ids y nombres de los dos equipos. Con eso el
# mapa id de Highlightly → equipo del CSV sale por votos (mismo día y división, como en copas) y el
# emparejamiento de Europa va SOLO por id. Ids de las ligas de fuera de las 8: se buscan en /leagues por
# nombre EXACTO y país; si no sale uno solo, esa liga se salta (queda en el resumen).
LEAGUE_LISTING = "hl_league_listing"
LEAGUE_ID_SEARCH: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "B1": (("belgium",), ("Pro League", "Jupiler Pro League", "First Division A")),
    "T1": (("turkey", "türkiye", "turkiye"), ("Super Lig", "Süper Lig", "Trendyol Süper Lig")),
    "G1": (("greece",), ("Super League 1", "Super League")),
    "SC0": (("scotland",), ("Premiership",)),
    "E1": (("england",), ("Championship",)),
    "I2": (("italy",), ("Serie B",)),
    "F2": (("france",), ("Ligue 2",)),
    "D2": (("germany",), ("2. Bundesliga",)),
}
LEAGUE_ID_FIRST = 2020                  # 2020/21: la primera temporada europea cargada
LEAGUE_ID_MAIN_UNTIL = 2023             # las 8 ligas: hl_matches ya trae 2024/25 en adelante
LEAGUE_ID_RELIST_DAYS = 7               # la temporada en curso se vuelve a listar como mucho cada 7 días

_YOUTH_WOMEN = re.compile(r"\bU\s?-?\d{2}\b|\bunder[- ]?\d{2}\b|olympic|women|femenin|f[ée]minin|frauen|\bW$",
                          re.IGNORECASE)

# displayName de /statistics → campo propio
_STAT_FIELDS = {"Corners": "corners", "Fouls": "fouls", "Yellow cards": "yellows", "Red cards": "reds",
                "Shots on target": "shots_on", "Shots off target": "shots_off",
                "Blocked shots": "shots_blocked", "Goalkeeper saves": "saves", "Offsides": "offsides"}
_CORE_FIELDS = ("corners", "yellows", "shots_on", "shots_off")


# ── Puros ──────────────────────────────────────────────────────────────────────

def is_senior_men(name: str) -> bool:
    return bool(name) and not _YOUTH_WOMEN.search(name)


def parse_score(score) -> tuple[Optional[int], Optional[int]]:
    m = re.match(r"\s*(\d+)\s*-\s*(\d+)", str(score or ""))
    return (int(m.group(1)), int(m.group(2))) if m else (None, None)


def listing_meta(m: dict, group: str, league_id: int, season: int) -> dict:
    state = m.get("state") or {}
    desc = state.get("description") or ""
    hg, ag = parse_score((state.get("score") or {}).get("current"))
    home, away = m.get("homeTeam") or {}, m.get("awayTeam") or {}
    return {"match_id": m.get("id"), "group": group, "league_id": league_id,
            "league": (m.get("league") or {}).get("name"), "season": season, "hl_season": season,
            "date": (m.get("date") or "")[:10], "kickoff_utc": m.get("date"),
            "home_team": home.get("name"), "home_team_id": home.get("id"),
            "away_team": away.get("name"), "away_team_id": away.get("id"),
            "finished": desc.startswith("Finished"), "state": desc,
            "goals_home": hg, "goals_away": ag, "status": "pending", "attempts": 0}


def keep_nt(meta: dict, core_ids: set, is_core_comp: bool) -> bool:
    if not (is_senior_men(meta["home_team"] or "") and is_senior_men(meta["away_team"] or "")):
        return False
    return is_core_comp or meta["home_team_id"] in core_ids or meta["away_team_id"] in core_ids


def parse_team_stats(raw, meta: dict) -> Optional[dict]:
    """/statistics/{id} → {home:{…}, away:{…}, n_fields, complete} o None si viene vacío."""
    data = raw.get("data", []) if isinstance(raw, dict) else (raw or [])
    if len(data) != 2:
        return None
    sides = {}
    for t in data:
        team = t.get("team") or {}
        tid, tname = team.get("id"), team.get("name") or ""
        if tid is not None and tid in (meta["home_team_id"], meta["away_team_id"]):
            side = "home" if tid == meta["home_team_id"] else "away"
        else:
            side = ("home" if hp.team_similarity(tname, meta["home_team"] or "")
                    >= hp.team_similarity(tname, meta["away_team"] or "") else "away")
        vals = {x.get("displayName"): x.get("value") for x in t.get("statistics") or []}
        row = {dst: _num(vals.get(src)) for src, dst in _STAT_FIELDS.items()}
        row["n_fields"] = len(vals)
        sides[side] = row
    if set(sides) != {"home", "away"}:
        return None
    complete = all(sides[s][f] is not None for s in sides for f in _CORE_FIELDS)
    return {"home": sides["home"], "away": sides["away"], "complete": complete,
            "n_fields": min(sides["home"]["n_fields"], sides["away"]["n_fields"])}


def _num(v) -> Optional[int]:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    return None


def uefa_missing(seasons: Optional[dict] = None) -> list[str]:
    """Competiciones de Europa sin ids de Highlightly en UEFA_SEASONS."""
    seasons = UEFA_SEASONS if seasons is None else seasons
    return [c for c in UEFA_COMPS if not seasons.get(c)]


def uefa_comp_of(league_id, seasons: Optional[dict] = None) -> Optional[str]:
    """Id de Highlightly → "CL" | "EL" | "ECL" (None si no es de Europa)."""
    seasons = UEFA_SEASONS if seasons is None else seasons
    for comp, pairs in seasons.items():
        if any(lid == league_id for lid, _ in pairs):
            return comp
    return None


def uefa_round(m: dict) -> Optional[str]:
    """Ronda del listado si Highlightly la manda (campo round o league.round); si no, None."""
    r = m.get("round") or (m.get("league") or {}).get("round")
    return str(r)[:60] if r else None


def next_status(parsed_ok: bool, attempts: int) -> tuple[str, int]:
    attempts += 1
    if parsed_ok:
        return "done", attempts
    return ("empty" if attempts >= hp.HL_MAX_ATTEMPTS else "error"), attempts


def to_fetch(docs: list[dict], n: int) -> list[dict]:
    """Terminados sin hacer, del más reciente al más antiguo, máximo n."""
    ok = [d for d in docs if d.get("finished") and d.get("status") in ("pending", "error")
          and d.get("attempts", 0) < hp.HL_MAX_ATTEMPTS]
    ok.sort(key=lambda d: d.get("date") or "", reverse=True)
    return ok[:max(0, n)]


def needs_listing(state: Optional[dict], now: datetime) -> bool:
    if not state or not state.get("listed_at"):
        return True
    if state.get("all_finished"):
        return False
    listed = datetime.fromisoformat(state["listed_at"])
    return (now - listed).total_seconds() >= HL_RELIST_HOURS * 3600


# ── Almacén (Firestore) ────────────────────────────────────────────────────────

# Colecciones que las fichas copian en match_previews_cache (analyzers/match_preview_docs_cache): cada
# escritura lleva loaded_at para que la copia lea solo lo nuevo (17-dic, cuota gratis de Firestore).
# hlb_games (ACB, collectors/highlightly_basket) también: historial y calendario de las fichas de baloncesto.
STAMPED = (TEAM_STATS, PLAYERS, UEFA_PLAYERS, "hlb_games")


def _stamped(coll: str, docs: dict) -> dict:
    if coll not in STAMPED or not docs:
        return docs
    from analyzers.match_preview_docs_cache import STAMP, stamp_now
    at = stamp_now()
    return {k: {**v, STAMP: at} for k, v in docs.items()}


class FirestoreStore:
    def get(self, coll: str, doc_id: str) -> Optional[dict]:
        from shared.firestore_client import col
        snap = col(coll).document(str(doc_id)).get()
        return snap.to_dict() if snap.exists else None

    def existing(self, coll: str, ids: list) -> dict:
        from shared.firestore_client import col, get_client
        refs = [col(coll).document(str(i)) for i in ids]
        out = {}
        for k in range(0, len(refs), 300):
            for snap in get_client().get_all(refs[k:k + 300]):
                if snap.exists:
                    out[snap.id] = snap.to_dict()
        return out

    def put(self, coll: str, docs: dict) -> None:
        from shared.firestore_client import col, get_client
        items = list(_stamped(coll, docs).items())
        for k in range(0, len(items), 400):
            batch = get_client().batch()
            for doc_id, doc in items[k:k + 400]:
                batch.set(col(coll).document(str(doc_id)), doc, merge=True)
            batch.commit()

    def replace(self, coll: str, docs: dict) -> None:
        """Como put, pero sustituye el documento entero (sin merge)."""
        from shared.firestore_client import col, get_client
        items = list(_stamped(coll, docs).items())
        for k in range(0, len(items), 400):
            batch = get_client().batch()
            for doc_id, doc in items[k:k + 400]:
                batch.set(col(coll).document(str(doc_id)), doc)
            batch.commit()

    def all_docs(self, coll: str) -> list[dict]:
        from shared.firestore_client import col
        return [s.to_dict() for s in col(coll).stream()]

    def cup_previews(self, lo: str, hi: str) -> list[dict]:
        """Fichas de copa (match_previews_cups) con kickoff_utc entre lo y hi (ISO)."""
        from google.cloud.firestore_v1.base_query import FieldFilter
        from shared.firestore_client import col
        q = (col(CUP_PREVIEWS).where(filter=FieldFilter("kickoff_utc", ">=", lo))
             .where(filter=FieldFilter("kickoff_utc", "<=", hi)))
        return [s.to_dict() for s in q.stream()]

    def uefa_previews(self, lo: str, hi: str) -> list[dict]:
        """Fichas de Europa (match_previews_uefa) con kickoff_utc entre lo y hi (ISO)."""
        from google.cloud.firestore_v1.base_query import FieldFilter
        from shared.firestore_client import col
        q = (col(UEFA_PREVIEWS).where(filter=FieldFilter("kickoff_utc", ">=", lo))
             .where(filter=FieldFilter("kickoff_utc", "<=", hi)))
        return [s.to_dict() for s in q.stream()]

    def group_docs(self, coll: str, group: str) -> list[dict]:
        from shared.firestore_client import iter_all
        return [d.to_dict() or {} for d in iter_all(coll, where=("group", "==", group))]

    def by_league_season(self, coll: str, league_id: int, season) -> list[dict]:
        from google.cloud.firestore_v1.base_query import FieldFilter
        from shared.firestore_client import col
        q = (col(coll).where(filter=FieldFilter("league_id", "==", league_id))
             .where(filter=FieldFilter("hl_season", "==", season)))
        return [s.to_dict() for s in q.stream()]


# ── Carga ──────────────────────────────────────────────────────────────────────

class _Budget:
    def __init__(self, n: int):
        self.left = n
        self.used = 0

    def take(self) -> bool:
        if self.left <= 0:
            return False
        self.left -= 1
        self.used += 1
        return True


class _SubBudget(_Budget):
    """Tope propio dentro de otro presupuesto: cada petición gasta de los dos."""

    def __init__(self, parent: _Budget, n: int):
        super().__init__(n)
        self.parent = parent

    def take(self) -> bool:
        if self.left <= 0 or not self.parent.take():
            return False
        self.left -= 1
        self.used += 1
        return True


async def _list_all(client, api_key, quota, budget: _Budget, league_id: int, season: int) -> Optional[list]:
    return await _list_pages(client, api_key, quota, budget, f"leagueId={league_id}&season={season}")


async def _list_day(client, api_key, quota, budget: _Budget, league_id: int, day: str) -> Optional[list]:
    return await _list_pages(client, api_key, quota, budget, f"leagueId={league_id}&date={day}")


async def _list_pages(client, api_key, quota, budget: _Budget, query: str) -> Optional[list]:
    out, offset = [], 0
    while True:
        if not budget.take():
            return None
        raw = await hp.hl_get(client, api_key, f"/matches?{query}"
                              f"&limit={hp.HL_PAGE_LIMIT}&offset={offset}", quota=quota)
        if raw is None:
            return None
        page = raw.get("data", []) if isinstance(raw, dict) else []
        out.extend(page)
        total = ((raw.get("pagination") or {}).get("totalCount") if isinstance(raw, dict) else None) or 0
        offset += hp.HL_PAGE_LIMIT
        if not page or offset >= total:
            return out


def _comps(job: str, leagues: Optional[list]) -> list[tuple[int, int, bool]]:
    if job == "nt":
        return [(l, y, True) for l, y in NT_CORE] + [(l, y, False) for l, y in NT_OTHER]
    if job == "women":
        extra = [c for l in (leagues or []) if l in WOMEN_PROBE
                 for c in WOMEN_EXTRA_SEASONS.get(l, [(l, y) for y in (2023, 2024, 2025, 2026)])]
        return [(l, y, True) for l, y in WOMEN_BASE + extra]
    if job == "players":
        return [(lid, hp.hl_season(s), True) for lid in hp.HL_LEAGUES.values() for s in PLAYER_SEASONS]
    if job == "cups":
        return [(lid, y, True) for y in CUP_SEASONS for lid in CUPS]
    if job == "uefa":     # la temporada más reciente primero; dentro, CL → EL → ECL
        pairs = [(lid, y, UEFA_COMPS.index(c)) for c in UEFA_COMPS for lid, y in UEFA_SEASONS.get(c, [])]
        return [(lid, y, True) for lid, y, _ in sorted(pairs, key=lambda t: (-t[1], t[2], t[0]))]
    raise ValueError(f"job desconocido: {job}")


async def run_hl_load(job: str, dry_run: bool = True, max_requests: int = HL_LOAD_MAX_PER_RUN,
                      leagues: Optional[list] = None, now: Optional[datetime] = None,
                      api_key: Optional[str] = None, quota=None, store=None,
                      client: Optional[httpx.AsyncClient] = None) -> dict:
    now = now or datetime.now(timezone.utc)
    api_key = api_key if api_key is not None else os.environ.get("HIGHLIGHTLY_API_KEY")
    summary = {"job": job, "dry_run": dry_run, "comps": [], "fetched": {}, "errors": [], "requests": 0}
    if not api_key:
        summary["errors"].append("faltan HIGHLIGHTLY_API_KEY")
        summary["ok"] = False
        return summary
    if quota is None:
        from shared.api_quota_manager import QuotaManager, daily_period
        quota = QuotaManager()
        qd = quota._get_doc(f"{hp.HL_QUOTA_API}_{daily_period(hp.HL_QUOTA_API)}")
        avail = hp.requests_available(qd.get("used", 0), qd.get("remaining_reported"),
                                      reserve=hp.HL_MANUAL_RESERVE if job == "maint" else HL_LOAD_RESERVE)
    else:
        avail = max_requests
    if job == "uefa" and uefa_missing():
        summary["errors"].append(f"faltan ids de Highlightly de {'/'.join(uefa_missing())} en UEFA_SEASONS "
                                 "(highlightly_loader.py): lanza uefa_probe y rellénalos; no se pide nada")
        summary["ok"] = False
        return summary
    store = store or FirestoreStore()
    if job == "maint":     # tope propio del día, aunque se lance varias veces
        avail = min(avail, max(0, HL_MAINT_DAILY - _maint_used(store, now)))
    budget = _Budget(min(max_requests, HL_LOAD_MAX_PER_RUN, avail))
    summary["budget"] = budget.left
    own_client = client is None
    client = client or httpx.AsyncClient(timeout=hp._HTTP_TIMEOUT)
    try:
        if job == "women_probe":
            summary["probe"] = await _probe(client, api_key, quota, budget)
        elif job == "uefa_probe":
            summary["probe"] = await _uefa_probe(client, api_key, quota, budget)
        elif job == "maint":
            await _maint(dry_run, leagues, now, api_key, quota, store, client, budget, summary)
        elif job == "league_ids":
            await _league_ids(dry_run, now, api_key, quota, store, client, budget, summary)
        elif job == "players_v2":
            await _players_v2(dry_run, api_key, quota, store, client, budget, summary)
        elif job == "uefa_players":
            await _uefa_players(dry_run, api_key, quota, store, client, budget, summary)
        else:
            await _load(job, dry_run, leagues, now, api_key, quota, store, client, budget, summary)
    except hp.HighlightlyBudgetExhausted:
        summary["errors"].append("cuota de Highlightly agotada (429 o contador)")
    except Exception as e:
        logger.error("hl_load(%s): error", job, exc_info=True)
        summary["errors"].append(f"{type(e).__name__}: {e}")
    finally:
        if own_client:
            await client.aclose()
    summary["requests"] = budget.used
    summary["ok"] = not summary["errors"]
    return summary


async def _load(job, dry_run, leagues, now, api_key, quota, store, client, budget, summary):
    coll = MATCHES if job == "players" else TEAM_STATS
    core_doc = (store.get(STATE, "nt_core_teams") or {}) if job == "nt" else {}
    core_ids = set(core_doc.get("ids", []))
    if job == "cups":     # en copas, core_ids = equipos de las 8 ligas
        core_ids = cup_team_ids(store, now, dry_run)
        summary["cup_teams"] = len(core_ids)
        if len(core_ids) < CUP_TEAMS_MIN:
            summary["errors"].append(f"solo {len(core_ids)} equipos de liga: carga players antes que cups")
            return
    pending_all: list[dict] = []
    for league_id, season, is_core in _comps(job, leagues):
        key = f"{job}_{league_id}_{season}"
        st = store.get(STATE, key)
        row = {"league_id": league_id, "season": season}
        listing_needed = needs_listing(st, now)
        if listing_needed:
            listing = await _list_all(client, api_key, quota, budget, league_id, season)
            if listing is None:
                row["listed"] = False
                summary["comps"].append(row)
                break     # sin presupuesto o error: se sigue en la próxima pasada (CORE va primero)
            row["listed"] = True
            docs = _ingest(job, listing, league_id, season, is_core, core_ids, store, dry_run, row)
            # Partidos repetidos entre páginas = el orden cambió mientras se paginaba y puede faltar
            # alguno: no se da por listada y se repite en la pasada siguiente.
            if not dry_run and not row["duplicados"]:
                store.put(STATE, {key: {"listed_at": now.isoformat(), "all_finished": row["all_finished"],
                                        "kept": row["kept"]}})
            row.pop("all_finished")
        else:
            row["listed"] = "ya listada"
            docs = store.by_league_season(coll, league_id, season)
        pend = _pending(docs)
        row["pending_detail"] = len(pend)
        pending_all.extend(pend)
        summary["comps"].append(row)
    if job == "nt" and not dry_run and core_ids != set(core_doc.get("ids", [])):
        store.put(STATE, {"nt_core_teams": {"ids": sorted(core_ids), "updated_at": now.isoformat()}})
    summary["core_teams"] = len(core_ids) if job == "nt" else None
    summary["pending_detail"] = len(pending_all)
    if dry_run:
        summary["would_fetch"] = min(len(pending_all), budget.left)
        return
    await _fetch_details(job, to_fetch(pending_all, budget.left), api_key, quota, store, client, budget, summary)


def _ingest(job, listing, league_id, season, is_core, core_ids: set, store, dry_run, row: dict) -> list[dict]:
    """Listado de una competición → docs (nuevos, ya guardados y los que acaban de terminar).
    Guarda los nuevos salvo en dry-run y rellena los recuentos en row. En las CORE amplía core_ids."""
    coll = MATCHES if job == "players" else TEAM_STATS
    if job == "players":
        div = next(d for d, lid in hp.HL_LEAGUES.items() if lid == league_id)
        fdco = f"{season % 100:02d}{(season + 1) % 100:02d}"
        metas = []
        for m in listing:
            mm = hp.match_meta_from_listing(m, div, fdco)
            mm.update({"league_id": league_id, "hl_season": season, "status": "pending", "attempts": 0,
                       "finished": ((m.get("state") or {}).get("description") or "").startswith("Finished")})
            metas.append(mm)
    else:
        metas = [listing_meta(m, job, league_id, season) for m in listing]
        if job == "nt":
            if is_core:
                core_ids |= {i for x in metas for i in (x["home_team_id"], x["away_team_id"])
                             if i is not None and is_senior_men(
                                 x["home_team"] if i == x["home_team_id"] else x["away_team"])}
            metas = [x for x in metas if keep_nt(x, core_ids, is_core)]
        elif job == "cups":
            metas = [x for x in metas if x["home_team_id"] in core_ids and x["away_team_id"] in core_ids]
        elif job == "uefa":   # sin filtro de equipos: también los de ligas sin datos (fuerza de liga)
            comp = uefa_comp_of(league_id)
            for x, m in zip(metas, listing):
                x["comp"], x["round"] = comp, uefa_round(m)
    known = store.existing(coll, [x["match_id"] for x in metas if x["match_id"] is not None])
    new = {str(x["match_id"]): x for x in metas
           if x["match_id"] is not None and str(x["match_id"]) not in known}
    # Un partido ya guardado que acaba de terminar: se marca para pedirlo.
    for x in metas:
        k = known.get(str(x["match_id"]))
        if k and x["finished"] and not k.get("finished"):
            new[str(x["match_id"])] = {**k, "finished": True, "goals_home": x.get("goals_home"),
                                       "goals_away": x.get("goals_away"), "state": x.get("state")}
    uniq = {str(x["match_id"]) for x in metas if x["match_id"] is not None}
    row["duplicados"] = sum(1 for x in metas if x["match_id"] is not None) - len(uniq)
    row.update({"listed_total": len(listing), "kept": len(metas),
                "finished": sum(1 for x in metas if x["finished"]), "new": len(new),
                "all_finished": bool(metas) and all(x["finished"] for x in metas)})
    if job in ("cups", "uefa"):   # el listado entero: una edición pasada sin cruces nuestros no se relista
        fin = [((m.get("state") or {}).get("description") or "").startswith("Finished") for m in listing]
        current = CUP_CURRENT_SEASON if job == "cups" else UEFA_CURRENT_SEASON
        row["all_finished"] = all(fin) if fin else season < current
    if not dry_run:
        store.put(coll, new)
    docs = []
    for x in metas:
        mid = str(x["match_id"])
        docs.append(new[mid] if mid in new else {**x, **known[mid]} if mid in known else x)
    return docs


def _pending(docs: list[dict]) -> list[dict]:
    return [d for d in docs if d.get("finished") and d.get("status") in ("pending", "error")
            and d.get("attempts", 0) < hp.HL_MAX_ATTEMPTS]


def cup_team_ids(store, now: datetime, dry_run: bool) -> set:
    """Equipos de las 8 ligas (ids de Highlightly) sacados de hl_matches de players, guardados en
    hl_load_state/cups_team_ids y recalculados como mucho cada CUP_TEAMS_MAX_DAYS."""
    doc = store.get(STATE, "cups_team_ids") or {}
    if doc.get("ids") and doc.get("updated_at") and \
            now - datetime.fromisoformat(doc["updated_at"]) < timedelta(days=CUP_TEAMS_MAX_DAYS):
        return set(doc["ids"])
    ids = set()
    for lid in hp.HL_LEAGUES.values():
        for s in CUP_TEAM_SEASONS:
            for d in store.by_league_season(MATCHES, lid, hp.hl_season(s)):
                ids |= {d.get("home_team_id"), d.get("away_team_id")}
    ids.discard(None)
    if not dry_run and len(ids) >= CUP_TEAMS_MIN:
        store.put(STATE, {"cups_team_ids": {"ids": sorted(ids), "updated_at": now.isoformat()}})
    return ids


# ── Mantenimiento ──────────────────────────────────────────────────────────────

def maint_days(last_day: Optional[str], now: datetime) -> list[str]:
    """Días a listar: del siguiente al último hecho hasta ayer, como mucho HL_MAINT_MAX_DAYS."""
    yesterday = (now - timedelta(days=1)).date()
    first = yesterday - timedelta(days=HL_MAINT_MAX_DAYS - 1)
    if last_day:
        first = max(first, date.fromisoformat(last_day) + timedelta(days=1))
    return [(first + timedelta(days=i)).isoformat() for i in range((yesterday - first).days + 1)]


def _maint_comps(leagues) -> list[tuple[str, int, bool]]:
    women = [121626, 38228] + [l for l in (leagues or []) if l in WOMEN_PROBE]
    return ([("nt", l, core) for l, core in MAINT_NT] + [("women", l, True) for l in women]
            + [("players", l, True) for l in hp.HL_LEAGUES.values()])


def _maint_used(store, now: datetime) -> int:
    return (store.get(STATE, f"maint_{now.date().isoformat()}") or {}).get("used", 0)


def _cup_previews(store, now: datetime) -> list[dict]:
    """Fichas de copa de los últimos CUP_GRADE_LOOKBACK_DAYS días (lectura; sin Highlightly). Un
    almacén sin fichas de copa (tests antiguos) → []."""
    read = getattr(store, "cup_previews", None)
    if read is None:
        return []
    try:
        return read((now - timedelta(days=CUP_GRADE_LOOKBACK_DAYS)).isoformat(), now.isoformat())
    except Exception:       # sin fichas de copa el mantenimiento sigue igual que antes
        logger.error("hl_load(maint): no se pudieron leer las fichas de copa", exc_info=True)
        return []


def cup_targets(previews: list[dict], days: list[str]) -> dict[str, dict[int, set]]:
    """{día: {copa: {ids de Highlightly}}} de las fichas de copa de esos días: lo único que el
    mantenimiento lista y pide de copas."""
    out: dict = {}
    want = set(days)
    for p in previews:
        if p.get("date") in want and p.get("cup_id") is not None and p.get("hl_match_id") is not None:
            out.setdefault(p["date"], {}).setdefault(int(p["cup_id"]), set()).add(p["hl_match_id"])
    return out


async def _maint(dry_run, leagues, now, api_key, quota, store, client, budget, summary):
    """Lista por fecha los días pendientes y pide el detalle de lo terminado, lo más reciente
    primero. Lo que no quepa queda en hl_load_state/maint_backlog para la pasada siguiente.
    Copas: solo los cruces con ficha (cup_targets); su detalle va primero (son pocos y gradúan)."""
    core_ids = set((store.get(STATE, "nt_core_teams") or {}).get("ids", []))
    last = (store.get(STATE, "maint_last_day") or {}).get("day")
    days = maint_days(last, now)
    cup_prev = _cup_previews(store, now)
    targets = cup_targets(cup_prev, days)
    uefa_prev = _uefa_previews(store, now)
    ulids = uefa_maint_lids(now)
    # Europa: tope propio por fecha después de HL_PRO_UNTIL (dentro del de mantenimiento).
    ucap = uefa_maint_cap(now.date())
    ubudget = _SubBudget(budget, budget.left if ucap is None
                         else max(0, ucap - _maint_doc(store, now).get("uefa_used", 0)))
    summary["uefa_budget"] = ubudget.left
    pend: dict = {"cups": {}, "uefa": {}, "nt": {}, "women": {}, "players": {}}
    for it in (store.get(STATE, "maint_backlog") or {}).get("items", []):
        coll = MATCHES if it["job"] == "players" else TEAM_STATS
        pend[it["job"]].update(store.existing(coll, [it["match_id"]]))
    done_day = last
    for day in days:
        complete = True
        comps = (_maint_comps(leagues) + [("cups", lid, True) for lid in sorted(targets.get(day, {}))]
                 + [("uefa", lid, True) for lid in ulids])
        for job, league_id, is_core in comps:
            listing = await _list_day(client, api_key, quota, ubudget if job == "uefa" else budget, league_id, day)
            if listing is None:      # sin presupuesto o error: ese día se repite en la pasada siguiente
                complete = False
                break
            ids = core_ids
            if job == "cups":        # solo los partidos con ficha
                listing = [m for m in listing if m.get("id") in targets[day][league_id]]
                ids = {i for m in listing for i in ((m.get("homeTeam") or {}).get("id"),
                                                    (m.get("awayTeam") or {}).get("id")) if i is not None}
            by_season: dict = {}
            for m in listing:
                by_season.setdefault((m.get("league") or {}).get("season"), []).append(m)
            for season, ms in by_season.items():
                if season is None:
                    continue
                row = {"job": job, "league_id": league_id, "season": int(season), "day": day}
                docs = _ingest(job, ms, league_id, int(season), is_core, ids, store, dry_run, row)
                row.pop("all_finished")
                pend[job].update({str(d["match_id"]): d for d in _pending(docs)})
                summary["comps"].append(row)
        if not complete:
            break
        done_day = day
    pend = {job: {k: d for k, d in v.items() if _pending([d])} for job, v in pend.items()}
    summary["days"] = days
    summary["pending_detail"] = sum(len(v) for v in pend.values())
    if dry_run:
        summary["would_fetch"] = min(summary["pending_detail"], budget.left)
        summary["cup_grade"] = await _cup_grade(True, now, store, cup_prev)
        summary["uefa_grade"] = await _uefa_grade(True, now, store, uefa_prev)
        return
    fetched = {"done": 0, "empty": 0, "error": 0}
    for job in ("cups", "uefa", "nt", "women", "players"):
        b = ubudget if job == "uefa" else budget
        picks = to_fetch(list(pend[job].values()), b.left)
        if not picks:
            continue
        sub: dict = {}
        await _fetch_details(job, picks, api_key, quota, store, client, b, sub)
        for k, v in sub["fetched"].items():
            fetched[k] += v
        got = {str(d["match_id"]) for d in picks}
        pend[job] = {k: d for k, d in pend[job].items() if k not in got}
    summary["fetched"] = fetched
    store.put(STATE, {
        "maint_backlog": {"items": [{"job": j, "match_id": k} for j in pend for k in pend[j]],
                          "updated_at": now.isoformat()},
        f"maint_{now.date().isoformat()}": {"used": _maint_used(store, now) + budget.used,
                                            "uefa_used": _maint_doc(store, now).get("uefa_used", 0) + ubudget.used}})
    if done_day and done_day != last:
        store.put(STATE, {"maint_last_day": {"day": done_day}})
    summary["cup_grade"] = await _cup_grade(False, now, store, cup_prev)
    summary["uefa_grade"] = await _uefa_grade(False, now, store, uefa_prev)


def uefa_maint_cap(today: date) -> Optional[int]:
    """Tope del día para Europa dentro del mantenimiento: sin tope propio con el plan PRO;
    HL_UEFA_MAINT_DAILY después de HL_PRO_UNTIL."""
    return None if today <= hp.HL_PRO_UNTIL else HL_UEFA_MAINT_DAILY


def _maint_doc(store, now: datetime) -> dict:
    return store.get(STATE, f"maint_{now.date().isoformat()}") or {}


def _uefa_previews(store, now: datetime) -> list[dict]:
    """Fichas de Europa de los últimos CUP_GRADE_LOOKBACK_DAYS días (lectura; sin Highlightly). Un
    almacén sin fichas de Europa (tests antiguos) → []."""
    read = getattr(store, "uefa_previews", None)
    if read is None:
        return []
    try:
        return read((now - timedelta(days=CUP_GRADE_LOOKBACK_DAYS)).isoformat(), now.isoformat())
    except Exception:       # sin fichas de Europa el mantenimiento sigue igual que antes
        logger.error("hl_load(maint): no se pudieron leer las fichas de Europa", exc_info=True)
        return []


def uefa_maint_lids(now: datetime, seasons: Optional[dict] = None) -> list[int]:
    """Ids de Highlightly de la temporada en curso que el mantenimiento lista cada día (con ficha o
    sin ella). Después de HL_PRO_UNTIL solo Champions y Europa League (UEFA_MAINT_POST_PRO); la
    Conference se queda sin detalle (decisión del usuario, 24-nov-2026)."""
    seasons = UEFA_SEASONS if seasons is None else seasons
    comps = UEFA_COMPS if now.date() <= hp.HL_PRO_UNTIL else UEFA_MAINT_POST_PRO
    cur = now.year if now.month >= 7 else now.year - 1
    return [lid for c in comps for lid, y in seasons.get(c, []) if y == cur]


async def _uefa_grade(dry_run: bool, now: datetime, store, previews: list[dict]) -> dict:
    """Graduación de las fichas de Europa con lo que ya hay en hl_team_stats (0 peticiones a
    Highlightly). Un fallo aquí no tumba el mantenimiento: queda en el resumen (uefa_grade)."""
    if not previews:
        return {"ok": True, "counts": {}, "skipped": "sin fichas de Europa en la ventana"}
    from analyzers import match_preview_cups_live as ml
    from analyzers import match_preview_uefa_live as ul
    try:
        todo = ml.previews_to_grade(previews, now)
        mids = [p["match_id"] for p in todo]
        graded = store.existing(ul.GRADES_U, mids) if mids else {}
        hl_ids = [str(p["hl_match_id"]) for p in todo if p["match_id"] not in graded and p.get("hl_match_id")]
        res = await ul.run_uefa_grade(
            dry_run=dry_run, now=now, previews=todo, graded=graded,
            results=store.existing(TEAM_STATS, hl_ids) if hl_ids else {},
            all_grades=store.all_docs(ul.GRADES_U), backtest=store.get(ul.METRICS, ul.BACKTEST_DOC) or {},
            write=store.replace)
    except Exception as e:
        logger.error("hl_load(maint): graduación de Europa fallida", exc_info=True)
        return {"ok": False, "errors": [f"{type(e).__name__}: {e}"]}
    return res


async def _cup_grade(dry_run: bool, now: datetime, store, previews: list[dict]) -> dict:
    """Graduación de las fichas de copa con lo que ya hay en hl_team_stats (0 peticiones a
    Highlightly). Un fallo aquí no tumba el mantenimiento: queda en el resumen (cup_grade)."""
    if not previews:
        return {"ok": True, "counts": {}, "skipped": "sin fichas de copa en la ventana"}
    from analyzers import match_preview_cups_live as ml
    try:
        todo = ml.previews_to_grade(previews, now)
        mids = [p["match_id"] for p in todo]
        graded = store.existing(ml.GRADES_C, mids) if mids else {}
        hl_ids = [str(p["hl_match_id"]) for p in todo if p["match_id"] not in graded and p.get("hl_match_id")]
        res = await ml.run_cup_grade(
            dry_run=dry_run, now=now, previews=todo, graded=graded,
            results=store.existing(TEAM_STATS, hl_ids) if hl_ids else {},
            all_grades=store.all_docs(ml.GRADES_C), backtest=store.get(ml.METRICS, ml.BACKTEST_DOC) or {},
            write=store.replace)
    except Exception as e:
        logger.error("hl_load(maint): graduación de copas fallida", exc_info=True)
        return {"ok": False, "errors": [f"{type(e).__name__}: {e}"]}
    return res


def v2_pending(docs: list[dict]) -> list[dict]:
    """Partidos de players ya hechos sin el box score con los campos del 28-nov (fields_version 2),
    del más reciente al más antiguo."""
    ok = [d for d in docs if d.get("status") == "done" and int(d.get("fields_version") or 1) < hp.BOX_FIELDS_VERSION]
    ok.sort(key=lambda d: d.get("date") or "", reverse=True)
    return ok


async def _players_v2(dry_run, api_key, quota, store, client, budget, summary):
    pend = []
    for lid in hp.HL_LEAGUES.values():
        for s in PLAYER_SEASONS:
            pend += store.by_league_season(MATCHES, lid, hp.hl_season(s))
    pend = v2_pending(pend)
    # Los que ya tienen el doc nuevo en hl_match_players (2023/24 y lo del mantenimiento desde el
    # 28-nov) no se piden: solo se marcan en hl_matches. Se mira por tandas hasta llenar la pasada.
    picks, already = [], {}
    for k in range(0, len(pend), 300):
        if len(picks) >= budget.left:
            break
        chunk = pend[k:k + 300]
        have = store.existing(PLAYERS, [d["match_id"] for d in chunk])
        for d in chunk:
            if int((have.get(str(d["match_id"])) or {}).get("fields_version") or 1) >= hp.BOX_FIELDS_VERSION:
                already[str(d["match_id"])] = {"fields_version": hp.BOX_FIELDS_VERSION}
            else:
                picks.append(d)
    summary["pending_detail"] = len(pend)
    summary["already_v2"] = len(already)
    if dry_run:
        summary["would_fetch"] = min(len(picks), budget.left)
        return
    if already:
        store.put(MATCHES, already)
    sem = asyncio.Semaphore(HL_LOAD_CONCURRENCY)
    counts = {"done": 0, "failed": 0}
    upd, extra = {}, {}

    async def one(d):
        async with sem:
            if not budget.take():
                return
            raw = await hp.hl_get(client, api_key, f"/box-score/{d['match_id']}", quota=quota)
            parsed = hp.parse_box_score(raw, d) if raw is not None else None
            if parsed is None:          # lo guardado se queda como estaba
                counts["failed"] += 1
                return
            counts["done"] += 1
            upd[str(d["match_id"])] = {"fields_version": hp.BOX_FIELDS_VERSION}
            extra[str(d["match_id"])] = parsed

    await asyncio.gather(*(one(d) for d in picks[:budget.left]))
    if extra:
        store.put(PLAYERS, extra)
        store.put(MATCHES, upd)
    summary["fetched"] = counts
    summary["pending_after"] = len(pend) - len(already) - counts["done"]


def _fdco_of(day: str) -> str:
    """'2026-12-09' → '2627' (de julio en adelante, la temporada siguiente)."""
    y, m = int(day[:4]), int(day[5:7])
    end = y + 1 if m >= 7 else y
    return f"{(end - 1) % 100:02d}{end % 100:02d}"


def uefa_box_pending(docs: list[dict], failed: dict) -> list[dict]:
    """Partidos de Europa terminados con los dos ids, sin agotar intentos, del más reciente al más
    antiguo (los que ya tienen box score se quitan aparte, mirando hl_uefa_match_players)."""
    ok = [d for d in docs if d.get("finished") and d.get("match_id") is not None and d.get("date")
          and d.get("comp") in UEFA_COMPS and d.get("home_team_id") is not None and d.get("away_team_id") is not None
          and int(failed.get(str(d["match_id"]), 0)) < UEFA_PLAYERS_MAX_ATTEMPTS]
    ok.sort(key=lambda d: (d.get("date") or "", str(d["match_id"])), reverse=True)
    return ok


def uefa_box_meta(d: dict) -> dict:
    """Doc de hl_team_stats (grupo uefa) → meta de parse_box_score; div = competición."""
    day = str(d["date"])[:10]
    return {"match_id": d["match_id"], "div": d["comp"], "season": _fdco_of(day), "date": day,
            "home_team": d.get("home_team") or "", "away_team": d.get("away_team") or "",
            "home_team_id": d["home_team_id"], "away_team_id": d["away_team_id"]}


async def _uefa_players(dry_run, api_key, quota, store, client, budget, summary):
    docs = store.group_docs(TEAM_STATS, "uefa")
    failed = dict((store.get(STATE, UEFA_PLAYERS_FAILED) or {}).get("attempts") or {})
    cand = uefa_box_pending(docs, failed)
    have: set = set()
    for k in range(0, len(cand), 300):
        have |= set(store.existing(UEFA_PLAYERS, [d["match_id"] for d in cand[k:k + 300]]))
    pend = [d for d in cand if str(d["match_id"]) not in have]
    by = Counter(f"{d['comp']} {_fdco_of(str(d['date'])[:10])}" for d in pend)
    summary.update(uefa_saved=len(docs), already_done=len(have), pending_detail=len(pend),
                   pending_by_comp_season=dict(sorted(by.items())),
                   failed_out=sum(1 for v in failed.values() if int(v) >= UEFA_PLAYERS_MAX_ATTEMPTS))
    if dry_run:
        summary["would_fetch"] = min(len(pend), budget.left)
        return
    sem = asyncio.Semaphore(HL_LOAD_CONCURRENCY)
    counts = {"done": 0, "empty": 0, "error": 0}
    out: dict = {}

    async def one(d):
        async with sem:
            if not budget.take():
                return
            meta = uefa_box_meta(d)
            raw = await hp.hl_get(client, api_key, f"/box-score/{d['match_id']}", quota=quota)
            parsed = hp.parse_box_score(raw, meta) if raw is not None else None
            if parsed is None:
                n = int(failed.get(str(d["match_id"]), 0)) + 1
                failed[str(d["match_id"])] = n
                counts["empty" if n >= UEFA_PLAYERS_MAX_ATTEMPTS else "error"] += 1
                return
            counts["done"] += 1
            out[str(d["match_id"])] = {**parsed, "comp": d["comp"], "round": d.get("round"),
                                       "league_id": d.get("league_id")}

    # Por tandas: cada una se guarda antes de la siguiente (memoria acotada; lo pedido no se pierde si
    # la pasada se corta o se acaba la cuota a mitad).
    picks, errs = pend[:budget.left], []
    for k in range(0, len(picks), UEFA_PLAYERS_CHUNK):
        res = await asyncio.gather(*(one(d) for d in picks[k:k + UEFA_PLAYERS_CHUNK]), return_exceptions=True)
        errs += [e for e in res if isinstance(e, Exception)]
        if out:
            store.put(UEFA_PLAYERS, out)
            out.clear()
        if errs:
            break
    store.put(STATE, {UEFA_PLAYERS_FAILED: {"attempts": failed}})
    summary["fetched"] = counts
    if any(isinstance(e, hp.HighlightlyBudgetExhausted) for e in errs):
        summary["errors"].append("cuota de Highlightly agotada (429 o contador)")
    other = [e for e in errs if not isinstance(e, hp.HighlightlyBudgetExhausted)]
    if other:
        raise other[0]
    summary["pending_after"] = len(pend) - counts["done"]


async def _fetch_details(job, picks, api_key, quota, store, client, budget, summary):
    coll = MATCHES if job == "players" else TEAM_STATS
    sem = asyncio.Semaphore(HL_LOAD_CONCURRENCY)
    counts = {"done": 0, "empty": 0, "error": 0}
    upd, extra = {}, {}

    async def one(d):
        async with sem:
            if not budget.take():
                return
            path = f"/box-score/{d['match_id']}" if job == "players" else f"/statistics/{d['match_id']}"
            raw = await hp.hl_get(client, api_key, path, quota=quota)
            if job == "players":
                parsed = hp.parse_box_score(raw, d) if raw is not None else None
            else:
                parsed = parse_team_stats(raw, d) if raw is not None else None
            status, attempts = next_status(parsed is not None, d.get("attempts", 0))
            counts[status] += 1
            if job == "players":
                upd[str(d["match_id"])] = {"status": status, "attempts": attempts,
                                           **({"fields_version": hp.BOX_FIELDS_VERSION} if parsed else {})}
                if parsed:
                    extra[str(d["match_id"])] = parsed
            else:
                upd[str(d["match_id"])] = {"status": status, "attempts": attempts,
                                           **({"stats": parsed} if parsed else {})}

    await asyncio.gather(*(one(d) for d in picks))
    store.put(coll, upd)
    if extra:
        store.put(PLAYERS, extra)
    summary["fetched"] = counts


async def _probe(client, api_key, quota, budget: _Budget) -> list[dict]:
    out = []
    for league_id, name in WOMEN_PROBE.items():
        row = {"league_id": league_id, "name": name}
        listing = None
        if budget.take():
            raw = await hp.hl_get(client, api_key, f"/matches?leagueId={league_id}&season=2025&limit=100&offset=0",
                                  quota=quota)
            if isinstance(raw, dict):
                listing = raw.get("data", [])
                row["matches_2025"] = (raw.get("pagination") or {}).get("totalCount")
        fin = [m for m in (listing or []) if ((m.get("state") or {}).get("description") or "").startswith("Finished")]
        row["finished_in_page"] = len(fin)
        if fin and budget.take():
            meta = listing_meta(fin[0], "women", league_id, 2025)
            raw = await hp.hl_get(client, api_key, f"/statistics/{meta['match_id']}", quota=quota)
            p = parse_team_stats(raw, meta) if raw is not None else None
            row["stats"] = None if p is None else {"complete": p["complete"], "n_fields": p["n_fields"],
                                                   "missing": [f for f in _STAT_FIELDS.values()
                                                               if p["home"][f] is None]}
        out.append(row)
    return out


# ── Mapa de ids de equipo (job league_ids) ─────────────────────────────────────

def _fdco(y: int) -> str:
    return f"{y % 100:02d}{(y + 1) % 100:02d}"


def pick_league(cands: list[dict], countries: tuple[str, ...], names: tuple[str, ...]) -> Optional[dict]:
    """El único candidato de /leagues con ese país y uno de esos nombres (sin mayúsculas); si hay
    cero o más de uno, None."""
    want = {n.lower() for n in names}
    ok = [c for c in cands if (c.get("country") or "").strip().lower() in countries
          and (c.get("name") or "").strip().lower() in want]
    return ok[0] if len({c.get("id") for c in ok}) == 1 else None


def league_listing_doc(div: str, hl_league_id: int, season: int, listing: list[dict], now: datetime) -> dict:
    """Listado de una (liga, temporada) → documento compacto de hl_league_listing (sin estadísticas)."""
    ms = []
    for m in listing:
        h, a = m.get("homeTeam") or {}, m.get("awayTeam") or {}
        if m.get("id") is None or h.get("id") is None or a.get("id") is None:
            continue
        ms.append({"i": m.get("id"), "d": (m.get("date") or "")[:10], "h": h.get("name"), "hi": h.get("id"),
                   "a": a.get("name"), "ai": a.get("id")})
    return {"div": div, "season": _fdco(season), "hl_league_id": hl_league_id, "hl_season": season,
            "listed_at": now.isoformat(), "n": len(ms), "matches": ms}


def league_listing_matches(docs) -> list[dict]:
    """Documentos de hl_league_listing → partidos con la forma de hl_matches (div, date, equipos e
    ids), para mc.hl_id_names."""
    out = []
    for d in docs:
        for m in d.get("matches") or []:
            out.append({"div": d.get("div"), "date": m.get("d"), "home_team": m.get("h"),
                        "home_team_id": m.get("hi"), "away_team": m.get("a"), "away_team_id": m.get("ai")})
    return out


def league_id_targets(found: dict[str, Optional[int]]) -> list[tuple[str, int, int]]:
    """(div, id de liga, temporada) a listar: las ligas de fuera de las 8 con id, de 2020/21 a la
    actual, y las 8 ligas de 2020/21 a LEAGUE_ID_MAIN_UNTIL. La temporada más reciente primero."""
    out = [(div, lid, y) for div, lid in found.items() if lid
           for y in range(LEAGUE_ID_FIRST, UEFA_CURRENT_SEASON + 1)]
    out += [(div, lid, y) for div, lid in hp.HL_LEAGUES.items()
            for y in range(LEAGUE_ID_FIRST, LEAGUE_ID_MAIN_UNTIL + 1)]
    return sorted(out, key=lambda t: (-t[2], t[0]))


async def _league_ids(dry_run, now, api_key, quota, store, client, budget: _Budget, summary: dict) -> None:
    """Ids de las ligas de fuera de las 8 (/leagues por nombre exacto y país) y listado por temporada
    → hl_league_listing. dry_run: solo las búsquedas (ids, nombres de liga y temporadas; sin equipos)
    y cuántas temporadas faltan."""
    found: dict[str, Optional[int]] = {}
    leagues = []
    for div, (countries, names) in LEAGUE_ID_SEARCH.items():
        cands: list[dict] = []
        for name in names:
            if pick_league(cands, countries, names) or not budget.take():
                break
            raw = await hp.hl_get(client, api_key, f"/leagues?leagueName={quote(name)}", quota=quota)
            data = raw.get("data", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            cands += [_league_row(x) for x in data if isinstance(x, dict) and is_senior_men(x.get("name") or "")]
        pick = pick_league(cands, countries, names)
        found[div] = pick["id"] if pick else None
        leagues.append({"div": div, "id": found[div], "name": pick["name"] if pick else None,
                        "seasons": [y for y in (pick or {}).get("seasons", []) if y >= LEAGUE_ID_FIRST],
                        "candidates": [{"id": c["id"], "name": c["name"], "country": c["country"]}
                                       for c in cands[:8]]})
        if not pick:
            summary["errors"].append(f"{div}: sin una liga única con ese nombre y país (se salta)")
    summary["leagues"] = leagues
    targets = league_id_targets(found)
    todo = []
    for div, lid, y in targets:
        doc = store.get(LEAGUE_LISTING, f"{div}_{_fdco(y)}")
        if doc and (y < UEFA_CURRENT_SEASON or
                    now - datetime.fromisoformat(doc["listed_at"]) < timedelta(days=LEAGUE_ID_RELIST_DAYS)):
            continue
        todo.append((div, lid, y))
    summary["seasons_total"], summary["seasons_todo"] = len(targets), len(todo)
    if dry_run:
        return
    done = []
    for div, lid, y in todo:
        listing = await _list_all(client, api_key, quota, budget, lid, y)
        if listing is None:
            break         # sin presupuesto o error: se sigue en la pasada siguiente
        if len({m.get("id") for m in listing}) < len(listing):
            summary["errors"].append(f"{div}_{y}: partidos repetidos entre páginas (se repite otra vez)")
            continue
        doc = league_listing_doc(div, lid, y, listing, now)
        store.replace(LEAGUE_LISTING, {f"{div}_{doc['season']}": doc})
        done.append({"div": div, "season": y, "matches": doc["n"]})
    summary["listed"] = done


# ── Sondeo de Europa ───────────────────────────────────────────────────────────

def _pick_uefa_league(cands: list[dict], name: str) -> Optional[dict]:
    """Candidato principal del /leagues: "UEFA <nombre>" o "<nombre>" exacto; si no, el primero que
    lo contenga sin "qualif" en el nombre."""
    exact = {f"uefa {name}".lower(), name.lower()}
    for c in cands:
        if (c.get("name") or "").strip().lower() in exact:
            return c
    for c in cands:
        n = (c.get("name") or "").lower()
        if name.lower() in n and "qualif" not in n:
            return c
    return None


def _league_row(x: dict) -> dict:
    """Elemento de /leagues → solo id, nombre, país y temporadas (datos de la competición)."""
    seasons = []
    for s in x.get("seasons") or []:
        v = s.get("season") if isinstance(s, dict) else s
        if isinstance(v, (int, str)) and str(v).isdigit():
            seasons.append(int(v))
    country = x.get("country") or {}
    return {"id": x.get("id"), "name": x.get("name"),
            "country": country.get("name") if isinstance(country, dict) else country,
            "seasons": sorted(set(seasons))}


async def _uefa_probe(client, api_key, quota, budget: _Budget) -> list[dict]:
    """Sondeo de Europa (≤ 9 peticiones). Por competición: 1 /leagues?leagueName=…, 1 listado de la
    temporada UEFA_PROBE_SEASON (primera página: total, meses de la página, terminados y si trae la
    ronda) y 1 /statistics de un partido terminado (SOLO los nombres de los campos: sin valores ni
    equipos)."""
    # Primero los ids de las tres (lo que más importa si el presupuesto no da para todo).
    found: dict[str, tuple[Optional[str], list[dict]]] = {}
    for comp in UEFA_PROBE:
        found[comp] = (None, [])
        for search in UEFA_PROBE_NAMES[comp]:
            if not budget.take():
                break
            raw = await hp.hl_get(client, api_key, f"/leagues?leagueName={quote(search)}", quota=quota)
            data = raw.get("data", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            cands = [_league_row(x) for x in data if isinstance(x, dict) and is_senior_men(x.get("name") or "")]
            found[comp] = (search, cands)
            if cands:
                break
    out = []
    for comp, name in UEFA_PROBE.items():
        search, cands = found[comp]
        row: dict = {"comp": comp, "search": search}
        row["candidates"] = cands[:10]
        row["qualifying_ids"] = [c["id"] for c in cands if "qualif" in (c.get("name") or "").lower()]
        main = _pick_uefa_league(cands, name)
        row["main_id"] = main["id"] if main else None
        listing = None
        if main and budget.take():
            raw = await hp.hl_get(client, api_key, f"/matches?leagueId={main['id']}&season={UEFA_PROBE_SEASON}"
                                  f"&limit={hp.HL_PAGE_LIMIT}&offset=0", quota=quota)
            if isinstance(raw, dict):
                listing = raw.get("data", [])
                total = (raw.get("pagination") or {}).get("totalCount")
                exp = UEFA_MAIN_PHASE_2025.get(comp)
                row[f"matches_{UEFA_PROBE_SEASON}"] = total
                row["main_phase_expected"] = exp
                # Bastantes más partidos que la fase principal → las previas van en el mismo id.
                row["previas_mismo_id_probable"] = (total - exp > 40) if isinstance(total, int) and exp else None
        if listing is not None:
            months = Counter((m.get("date") or "")[:7] for m in listing)
            row["months_in_page"] = dict(sorted(months.items()))
            row["jul_ago_in_page"] = sum(v for k, v in months.items() if k[5:7] in ("07", "08"))
            row["with_round_field"] = sum(1 for m in listing if uefa_round(m))
        fin = [m for m in (listing or []) if ((m.get("state") or {}).get("description") or "").startswith("Finished")]
        if listing is not None:
            row["finished_in_page"] = len(fin)
        if fin and budget.take():
            meta = listing_meta(fin[0], "uefa", main["id"], UEFA_PROBE_SEASON)
            raw = await hp.hl_get(client, api_key, f"/statistics/{meta['match_id']}", quota=quota)
            data = raw.get("data", []) if isinstance(raw, dict) else (raw or [])
            names = sorted({x.get("displayName") for t in data if isinstance(t, dict)
                            for x in t.get("statistics") or [] if x.get("displayName")})
            p = parse_team_stats(raw, meta) if raw is not None else None
            row["stats"] = {"field_names": names, "n_fields": len(names), "parsed": p is not None,
                            "complete": None if p is None else p["complete"],
                            "missing": None if p is None else [f for f in _STAT_FIELDS.values()
                                                               if p["home"][f] is None]}
        out.append(row)
    return out
