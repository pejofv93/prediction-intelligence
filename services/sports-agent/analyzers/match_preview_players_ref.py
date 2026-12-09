"""
services/sports-agent/analyzers/match_preview_players_ref.py
Sección Jugadores (pp-v1) en las fichas de Europa (mp-e1) y de copa (mp-v1-cups): SOLO referencia
(decisión del usuario, 9-dic-2026): sin ⭐ y sin píldora de jugador en Telegram. El modelo es el de las
fichas de liga (analyzers/player_preview), con ref_players: cada equipo con su liga y el rival con la
suya; quién juega contando las alineaciones de Europa si están cargadas (hl_uefa_match_players).

Equipos: por id de Highlightly (el de la lista de partidos de la ficha es el mismo id que el del box
score de liga), sin nombres. Un equipo de una liga sin box score (fuera de las 8 ligas y SP2) sale sin
jugadores.

Lectura (solo Firestore, 0 peticiones a Highlightly):
  hl_match_players  temporadas RECENT_SEASONS (consulta por temporada; se queda solo con lo que usa el
                    modelo y los nombres aparte, para no llenar la memoria del servicio)
  hl_uefa_match_players  la temporada en curso (alineaciones de Europa; puede no haber ninguna)

REF_LIVE: interruptor de las pasadas programadas. Encendido el 9-dic-2026 (decisión del usuario, tras
la prueba sin escribir players-ref-show: 27 de 45 partidos de Europa con jugadores, 0 ⭐). Si la memoria
de sports-agent se pasa en la primera pasada de Europa: se apaga (False) y se optimiza, sin subir memoria.
"""
import asyncio
import logging
from datetime import datetime
from typing import Callable, Iterable, Optional

from analyzers import player_preview as pp

logger = logging.getLogger(__name__)

REF_LIVE = True
PLAYERS = "hl_match_players"
PLAYERS_EU = "hl_uefa_match_players"


season_of = pp.season_code


def compact_games(docs: Iterable[dict], names: dict) -> list[dict]:
    """Docs de hl_match_players → partidos de games_from_docs sin el nombre del jugador en cada fila
    (va una vez a `names`). Uno a uno: no se guardan los docs."""
    out = []
    for d in docs:
        for g in pp.games_from_docs([d]):
            for side in ("home", "away"):
                for p in g[side]["players"]:
                    names[p["pid"]] = p.pop("name", None) or names.get(p["pid"]) or "?"
            out.append(g)
    return out


def build(game_docs: Iterable[dict], eu_docs: Iterable[dict], today: str) -> tuple:
    """(History con lo jugado antes de `today`, nombres, alineaciones de Europa por equipo)."""
    names: dict = {}
    games = compact_games(game_docs, names)
    games.sort(key=lambda g: (g["date"], str(g["match_id"])))
    hist = pp.History()
    for g in games:
        if g["date"] < today:
            hist.update(g)
    del games
    return hist, names, pp.lineups_from_docs(eu_docs)


def players_for(fixtures: list[dict], hist, names: dict, lineups: dict) -> dict:
    """{match_id: pp_players} de los partidos que tienen algún equipo con jugadores.
    fixtures: [{match_id, date, home_id, away_id}]."""
    out = {}
    for f in fixtures:
        data = pp.ref_players(hist, names, season_of(f["date"]), f["home_id"], f["away_id"], f["date"],
                              extra=lineups)
        if data:
            out[f["match_id"]] = data
    return out


def _read_season_docs(coll: str, seasons: Iterable[str]) -> Iterable[dict]:
    from shared.firestore_client import iter_all
    for s in seasons:
        for snap in iter_all(coll, where=("season", "==", s)):
            yield snap.to_dict() or {}


def load_and_build(fixtures: list[dict], now: datetime, read: Optional[Callable] = None) -> dict:
    """Lee Firestore y devuelve {match_id: pp_players}. read(coll, seasons) para tests."""
    if not fixtures:
        return {}
    read = read or _read_season_docs
    cur = season_of(now.date().isoformat())
    hist, names, lineups = build(read(PLAYERS, pp.RECENT_SEASONS), read(PLAYERS_EU, (cur,)),
                                 now.date().isoformat())
    out = players_for(fixtures, hist, names, lineups)
    logger.info("jugadores (referencia): %d de %d partidos con sección · equipos con liga %d · "
                "equipos con alineaciones de Europa %d", len(out), len(fixtures), len(hist.team_div), len(lineups))
    return out


def summary_counts(fixtures: list[dict], data: dict) -> dict:
    """Recuentos para el log (sin nombres): partidos con sección, lados con jugadores y jugadores."""
    sides = sum(1 for v in data.values() for s in ("home", "away") if v.get(s))
    return {"partidos": len(fixtures), "con_jugadores": len(data), "equipos_con_jugadores": sides,
            "equipos_sin_jugadores": 2 * len(fixtures) - sides,
            "jugadores": sum(len(v.get(s) or []) for v in data.values() for s in ("home", "away"))}


async def for_previews(fxs: list[dict], now: datetime, players: Optional[bool], loader, summary: dict,
                       tag: str) -> dict:
    """{match_id: pp_players} para las fichas de una pasada (fxs con match_id, date, hl_home_id y
    hl_away_id). players None = REF_LIVE. Un fallo no tumba las fichas: salen sin la sección y queda
    un aviso en summary["errors"]; summary["jugadores"] = recuentos."""
    if not (REF_LIVE if players is None else players) or not fxs:
        return {}
    fixtures = [{"match_id": fx["match_id"], "date": fx["date"], "home_id": fx["hl_home_id"],
                 "away_id": fx["hl_away_id"]} for fx in fxs]
    try:
        data = await asyncio.to_thread(loader or load_and_build, fixtures, now)
    except Exception:
        logger.error("%s: jugadores no disponibles", tag, exc_info=True)
        summary["errors"].append("aviso: jugadores no disponibles (ver logs del servicio)")
        return {}
    summary["jugadores"] = summary_counts(fixtures, data)
    return data
