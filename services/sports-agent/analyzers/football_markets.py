"""
Mercados extra de fútbol usando el modelo Poisson existente (home_xg / away_xg).

Fuentes de cuotas (en orden de prioridad):
  1. OddsPapi (ODDSPAPI_KEY) — BTTS y Asian Handicap
     https://api.oddspapi.com/odds?sport=football&market=btts|asian_handicap
  2. The Odds API (ODDS_API_KEY) — fallback para todos los mercados
     (btts, double_chance, spreads via markets= en el mismo request que h2h)

Mercados:
  btts          — Ambos marcan (Sí/No)
  double_chance — 1X, X2, 12
  asian_handicap — AH -0.5 / -1.0 / -1.5 / +0.5 / +1.0 / +1.5
  totals_3.5    — Goles Over/Under 3.5
"""
import asyncio
import logging
from datetime import date, datetime, timedelta, timezone

import httpx
import numpy as np
from scipy.stats import poisson as _poisson

from shared.config import (
    ODDSPAPI_KEY, SPORTS_ALERT_EDGE, SPORTS_MIN_CONFIDENCE, SPORTS_MIN_EDGE,
)
from shared.firestore_client import col
from shared.api_quota_manager import quota

# ── Emojis por mercado ────────────────────────────────────────────────────────
_MARKET_EMOJI: dict[str, str] = {
    "btts":               "🔄",
    "double_chance":      "🎯",
    "asian_handicap":     "📐",
    "result_and_goals":   "🔢",
    "draw_no_bet":        "🚫",
    "european_handicap":  "📏",
    "totals_1.5":         "📊",
    "totals_3.5":         "📊",
    "totals_4.5":         "📊",
    "ht_totals_0.5":      "⏱️",
    "ht_totals_1.5":      "⏱️",
    "ht_ft":              "⏱️",
    "home_team_goals":    "⚽",
    "away_team_goals":    "⚽",
    "first_scorer":       "🥅",
    "anytime_scorer":     "🥅",
    "anytime_assist":     "🎯",
    "corners_1x2":        "📐",
    "bookings_1x2":       "🟨",
    "tennis_total_games": "🎾",
    "tennis_game_handicap": "🎾",
    "basketball_h1_spread": "🏀",
    "basketball_h1_totals": "🏀",
    "basketball_q1_totals": "🏀",
    "h2h":                "⚽",
}

def _intensity(edge: float) -> str:
    if edge > 0.15: return "🔥"
    if edge > 0.08: return "✅"
    return "📊"

logger = logging.getLogger(__name__)


def _has_upcoming_matches_for_league(league_code: str, within_hours: int) -> bool:
    """
    True si hay partidos SCHEDULED/TIMED para esta liga en las próximas `within_hours` horas.
    Fail-open: si Firestore falla devuelve True para no bloquear la llamada.
    """
    from datetime import datetime, timezone, timedelta
    try:
        from google.cloud.firestore_v1.base_query import FieldFilter
        from shared.firestore_client import col
        now = datetime.now(timezone.utc)
        cutoff = now + timedelta(hours=within_hours)
        # Dentro de una pasada de analyze, de su única lectura de upcoming_matches (18-dic, cuota gratis
        # de Firestore); fuera, la consulta de siempre.
        from analyzers.analyze_pass_cache import upcoming_for_league
        rows = upcoming_for_league(league_code)
        if rows is None:
            rows = (doc.to_dict() for doc in col("upcoming_matches").where(
                filter=FieldFilter("league", "==", league_code)
            ).where(
                filter=FieldFilter("status", "in", ["SCHEDULED", "TIMED"])
            ).stream())
        for row in rows:
            match_date_str = row.get("match_date", "")
            if not match_date_str:
                continue
            try:
                if "T" in str(match_date_str):
                    md = datetime.fromisoformat(str(match_date_str).replace("Z", "+00:00"))
                else:
                    md = datetime.strptime(str(match_date_str), "%Y-%m-%d").replace(tzinfo=timezone.utc)
                if now <= md <= cutoff:
                    return True
            except (ValueError, TypeError):
                continue
        return False
    except Exception:
        logger.warning("_has_upcoming_matches_for_league(%s): error Firestore — fail-open", league_code)
        return True


# Líneas de AH que buscamos (negativas = home da ventaja)
_AH_LINES = (-0.5, -1.0, -1.5, 0.5, 1.0, 1.5)

# ── OddsPapi client ────────────────────────────────────────────────────────────
# v1 API (api.oddspapi.com) está deprecada y su dominio no resuelve DNS.
# Usamos v4 (api.oddspapi.io) que es el dominio activo.
_ODDSPAPI_BASE = "https://api.oddspapi.io"
# Cache por liga — TTL 24h (con guard upcoming_matches)
_ODDSPAPI_LEAGUE_CACHE: dict[str, tuple[datetime, list]] = {}
_ODDSPAPI_TTL = timedelta(hours=24)

# ROBUSTEZ 429: backoff corto en memoria en vez de remaining=0 (que lockeaba OddsPapi todo
# el mes con un único 429 rate-limit — bug 1-jul). El agotamiento mensual real se detecta
# por cuota (can_call_monthly) tras las 200 que sí reportan uso.
_ODDSPAPI_BACKOFF = timedelta(minutes=30)
_ODDSPAPI_BACKOFF_UNTIL: "datetime | None" = None
_HTTP_TIMEOUT = 15.0

# Mapeo de league code → competition name (usado como filtro de fallback en v4)
_ODDSPAPI_LEAGUE_MAP = {
    # Europa
    "PL":  "PremierLeague",
    "PD":  "LaLiga",
    "BL1": "Bundesliga",
    "SA":  "SerieA",
    "FL1": "Ligue1",
    "CL":  "ChampionsLeague",
    "EL":  "EuropaLeague",
    "ECL": "ConferenceLeague",
    "TU1": "SuperLig",
    # Sudamérica
    "ARG":  "PrimeraDivision",
    "CSUD": "CopaSudamericana",
    # Internacional
    "WC26": "FIFAWorldCup",    # Mundial 2026 — activo desde 11 jun 2026
    "WC":   "FIFAWorldCup",
}

# Mapeo league code → OddsPapi v4 tournamentId (verificados en api.oddspapi.io)
_ODDSPAPI_TOURNAMENT_IDS: dict[str, int] = {
    "PL":  1,    # Premier League
    "FL1": 2,    # Ligue 1
    "BL1": 4,    # Bundesliga
    "SA":  5,    # Serie A
    "EL":  6,    # Europa League
    "CL":  7,    # Champions League
    "PD":  8,    # La Liga
    "ECL": 480,  # Conference League
    "TU1": 203,  # Süper Lig
    "ARG": 128,  # Primera División Argentina
    "WC26": 77,  # FIFA World Cup 2026 — ⚠️ verificar en api.oddspapi.io
    "WC":   77,  # FIFA World Cup (alias)
}


def _safe_float(v) -> float | None:
    try:
        f = float(v)
        return f if f > 1.0 else None
    except (TypeError, ValueError):
        return None


async def _fetch_oddspapi_league(league: str) -> list:
    """
    GET api.oddspapi.io/v4/odds — devuelve eventos con todos los mercados disponibles.
    Filtra por tournamentId cuando está mapeado. Cache TTL 1h por liga.
    """
    global _ODDSPAPI_BACKOFF_UNTIL
    if not ODDSPAPI_KEY:
        logger.debug("OddsPapi: ODDSPAPI_KEY no configurada — saltando liga %s", league)
        return []

    _now_bo = datetime.now(timezone.utc)
    if _ODDSPAPI_BACKOFF_UNTIL is not None and _now_bo < _ODDSPAPI_BACKOFF_UNTIL:
        logger.debug("OddsPapi: en backoff hasta %s — saltando liga %s", _ODDSPAPI_BACKOFF_UNTIL, league)
        return []

    if not quota.can_call_monthly("oddspapi"):
        logger.warning("OddsPapi: cuota mensual agotada para liga %s, saltando", league)
        return []

    cache_key = f"league_{league}"
    now = datetime.now(timezone.utc)
    cached = _ODDSPAPI_LEAGUE_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _ODDSPAPI_TTL:
        return cached[1]

    # Guard: skip si no hay partidos en las próximas 24h (ahorra quota mensual)
    if not _has_upcoming_matches_for_league(league, within_hours=24):
        logger.info("OddsPapi: %s — sin partidos en 24h, skip", league)
        return []

    from datetime import date as _date, timedelta as _td
    today = _date.today()
    week_end = today + _td(days=7)

    # v4 usa sportId + tournamentId (numérico) en vez de sport + competition (string)
    tid = _ODDSPAPI_TOURNAMENT_IDS.get(league)
    params: dict = {
        "apiKey":  ODDSPAPI_KEY,
        "sportId": "10",           # 10 = fútbol en OddsPapi v4
        "from":    today.isoformat(),
        "to":      week_end.isoformat(),
    }
    if tid:
        params["tournamentId"] = str(tid)

    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            resp = await client.get(f"{_ODDSPAPI_BASE}/v4/odds", params=params)

        if resp.status_code == 401:
            logger.warning("OddsPapi v4: clave inválida (401) — liga %s", league)
            _ODDSPAPI_LEAGUE_CACHE[cache_key] = (now, [])
            return []
        if resp.status_code == 404:
            logger.warning("OddsPapi v4: endpoint /v4/odds no encontrado (404) — liga %s", league)
            _ODDSPAPI_LEAGUE_CACHE[cache_key] = (now, [])
            return []
        if resp.status_code == 429:
            # ROBUSTEZ: 429 = rate-limit, NO agotamiento mensual. Backoff corto en vez de
            # remaining=0 (que lockeaba OddsPapi todo el mes — bug 1-jul).
            _ODDSPAPI_BACKOFF_UNTIL = now + _ODDSPAPI_BACKOFF
            logger.warning("OddsPapi v4: 429 (rate-limit) — backoff %s, liga %s", _ODDSPAPI_BACKOFF, league)
            return []
        if resp.status_code != 200:
            logger.warning("OddsPapi v4: HTTP %d para liga %s — body: %.200s",
                           resp.status_code, league, resp.text)
            _ODDSPAPI_LEAGUE_CACHE[cache_key] = (now, [])
            return []

        quota.track_monthly("oddspapi")
        data = resp.json()
        events = data if isinstance(data, list) else data.get("data", data.get("events", data.get("odds", [])))
        if not isinstance(events, list):
            events = []

        logger.info("OddsPapi v4: %s → %d eventos (tournamentId=%s)", league, len(events), tid)
        _ODDSPAPI_LEAGUE_CACHE[cache_key] = (now, events)
        return events

    except Exception:
        logger.error("OddsPapi v4: error fetching liga %s", league, exc_info=True)
        _ODDSPAPI_LEAGUE_CACHE[cache_key] = (now, [])  # evita retry por cada partido
        return []


async def get_oddspapi_h2h_odds(league: str, home_team: str, away_team: str) -> dict | None:
    """
    OddsPapi v4 no provee cuotas 1X2 de resultado de partido en este plan:
    - /v4/fixtures solo tiene corners/bookings en bookmakerOdds
    - /v4/odds requiere fixtureId (endpoint per-fixture, no por liga)
    La fuente principal para h2h es The Odds API. Esta función es un stub
    hasta confirmar que OddsPapi amplíe el plan a mercados de resultado.
    """
    return None


def _parse_oddspapi_v1_h2h(event: dict) -> dict | None:
    """
    Extrae cuotas 1X2 de un evento OddsPapi v1 (api.oddspapi.com/odds).
    El formato varía entre respuestas; prueba las combinaciones de claves conocidas.
    """
    odds = event.get("odds", event.get("markets", event))
    if not isinstance(odds, dict):
        return None

    # Intentar mercado h2h anidado (ej: {"1x2": {"home": 2.10, "draw": 3.40, "away": 3.20}})
    for mkt_key in ("1x2", "match_winner", "match_result", "h2h", "winner"):
        mkt = odds.get(mkt_key)
        if isinstance(mkt, dict):
            ho = _safe_float(mkt.get("home") or mkt.get("home_win") or mkt.get("1"))
            do = _safe_float(mkt.get("draw") or mkt.get("x") or mkt.get("X"))
            ao = _safe_float(mkt.get("away") or mkt.get("away_win") or mkt.get("2"))
            if ho and ao:
                logger.info(
                    "get_oddspapi_h2h_odds: v1 market=%s home=%.2f draw=%.2f away=%.2f",
                    mkt_key, ho, do or 3.2, ao,
                )
                return {
                    "bookmaker": event.get("bookmaker", event.get("source", "oddspapi")),
                    "home_odds": ho,
                    "draw_odds": do or 3.2,
                    "away_odds": ao,
                    "opening_home_odds": ho,
                    "source": "oddspapi_v1",
                }

    # Cuotas planas en el propio dict de odds (ej: {"home_win": 2.10, "draw": 3.40, "away_win": 3.20})
    ho = _safe_float(odds.get("home_win") or odds.get("home") or odds.get("1"))
    do = _safe_float(odds.get("draw") or odds.get("x") or odds.get("X") or odds.get("draw_odds"))
    ao = _safe_float(odds.get("away_win") or odds.get("away") or odds.get("2"))
    if ho and ao:
        logger.info(
            "get_oddspapi_h2h_odds: v1 flat home=%.2f draw=%.2f away=%.2f",
            ho, do or 3.2, ao,
        )
        return {
            "bookmaker": event.get("bookmaker", event.get("source", "oddspapi")),
            "home_odds": ho,
            "draw_odds": do or 3.2,
            "away_odds": ao,
            "opening_home_odds": ho,
            "source": "oddspapi_v1",
        }

    return None


def _extract_h2h_from_v4_fixture(fixture: dict) -> dict | None:
    """
    Extrae cuotas 1X2 del formato bookmakerOdds de OddsPapi v4.
    Auto-detecta el mercado 1X2 buscando el que tiene exactamente 3 outcomes activos
    con cuotas en rango típico de resultado de partido (1.10 – 15.0) y el mayor número
    de bookmakers. Funciona independientemente del marketId concreto.
    """
    bk_odds = fixture.get("bookmakerOdds", {})
    if not bk_odds:
        return None

    # Acumular candidatos: {market_id: [(bkm, ho, do, ao), ...]}
    candidates: dict[str, list[tuple]] = {}

    for bk_name, bk_data in bk_odds.items():
        markets = bk_data.get("markets", {}) if isinstance(bk_data, dict) else {}
        for market_id, mkt_data in markets.items():
            outcomes = mkt_data.get("outcomes", {}) if isinstance(mkt_data, dict) else {}
            # Recoger precios activos — límite 50.0 para grandes outsiders (ej PEC Zwolle)
            prices: list[float] = []
            for oid, odata in outcomes.items():
                players = odata.get("players", {}) if isinstance(odata, dict) else {}
                p0 = players.get("0", {}) if isinstance(players, dict) else {}
                price = _safe_float(p0.get("price")) if isinstance(p0, dict) else None
                active = p0.get("active", True) if isinstance(p0, dict) else True
                if price and active and 1.01 <= price <= 50.0:
                    prices.append(price)

            # 1X2 tiene 3 outcomes: home/draw/away. Heurística: min < 10.0 (home no es 10-to-1)
            if len(prices) == 3:
                prices_sorted = sorted(prices)
                if prices_sorted[0] < 10.0:  # la cuota más baja es el favorito
                    if market_id not in candidates:
                        candidates[market_id] = []
                    candidates[market_id].append((bk_name, prices_sorted[0], prices_sorted[1], prices_sorted[2]))

    if not candidates:
        logger.debug("_extract_h2h_from_v4_fixture: sin mercado 1X2 detectado")
        return None

    # Elegir el market_id con más bookmakers (el más cubierto es el principal 1X2)
    best_mid = max(candidates, key=lambda k: len(candidates[k]))
    entries = candidates[best_mid]

    # Usar el bookmaker con cuota home más alta (mejor valor) como referencia
    # y calcular mediana de todos para mayor robustez
    all_home  = sorted(e[1] for e in entries)
    all_draw  = sorted(e[2] for e in entries)
    all_away  = sorted(e[3] for e in entries)
    mid_idx = len(all_home) // 2

    home_odds = all_home[mid_idx]
    draw_odds = all_draw[mid_idx]
    away_odds = all_away[mid_idx]
    bookmaker = entries[mid_idx][0] if entries else "oddspapi"

    logger.info(
        "get_oddspapi_h2h_odds: v4 market=%s bkm=%s home=%.2f draw=%.2f away=%.2f (%d bkms)",
        best_mid, bookmaker, home_odds, draw_odds, away_odds, len(entries),
    )
    return {
        "bookmaker": bookmaker,
        "home_odds": home_odds,
        "draw_odds": draw_odds,
        "away_odds": away_odds,
        "opening_home_odds": home_odds,
        "source": "oddspapi_v4",
    }


def _oddspapi_find_event(events: list, home: str, away: str) -> dict | None:
    """Busca un evento en la respuesta de OddsPapi por nombre de equipos."""
    from analyzers.value_bet_engine import _normalize_team
    h_norm = _normalize_team(home)
    a_norm = _normalize_team(away)
    for ev in events:
        # OddsPapi usa diferentes keys según versión de API
        ev_home = ev.get("home_team", ev.get("home", ev.get("homeTeam", "")))
        ev_away = ev.get("away_team", ev.get("away", ev.get("awayTeam", "")))
        from analyzers.value_bet_engine import _teams_match
        if _teams_match(home, ev_home) and _teams_match(away, ev_away):
            return ev
    return None


def _parse_oddspapi_btts(event: dict) -> dict | None:
    """Extrae odds BTTS de un evento OddsPapi."""
    odds = event.get("odds", event.get("markets", event))
    # Formatos comunes de OddsPapi
    for yes_key in ("btts_yes", "yes", "both_teams_to_score_yes"):
        for no_key in ("btts_no", "no", "both_teams_to_score_no"):
            if yes_key in odds and no_key in odds:
                try:
                    return {
                        "yes_odds": float(odds[yes_key]),
                        "no_odds":  float(odds[no_key]),
                        "bookmaker": "oddspapi",
                    }
                except (TypeError, ValueError):
                    continue
    return None


def _parse_oddspapi_ah(event: dict) -> list[dict]:
    """Extrae líneas de Asian Handicap de un evento OddsPapi."""
    odds = event.get("odds", event.get("markets", {}))
    lines = []

    # Formato 1: {"asian_handicap": [{"line": -1.5, "home": 1.95, "away": 1.85}]}
    ah_data = odds.get("asian_handicap", odds.get("handicap", []))
    if isinstance(ah_data, list):
        for entry in ah_data:
            try:
                line = float(entry.get("line", entry.get("handicap", 0)))
                ho = float(entry.get("home", entry.get("home_odds", 0)))
                ao = float(entry.get("away", entry.get("away_odds", 0)))
                if ho > 1 and ao > 1:
                    lines.append({"home_line": line, "home_odds": ho,
                                  "away_line": -line, "away_odds": ao,
                                  "bookmaker": "oddspapi"})
            except (TypeError, ValueError):
                continue

    # Formato 2: {"ah_-1.5_home": 1.95, "ah_-1.5_away": 1.85}
    if not lines:
        line_map: dict = {}
        for k, v in odds.items():
            if k.startswith("ah_"):
                parts = k.split("_")
                if len(parts) >= 3:
                    try:
                        line_val = float(parts[1])
                        side = parts[2]
                        if line_val not in line_map:
                            line_map[line_val] = {}
                        line_map[line_val][side] = float(v)
                    except (ValueError, TypeError):
                        continue
        for line_val, sides in line_map.items():
            if "home" in sides and "away" in sides:
                lines.append({
                    "home_line": line_val, "home_odds": sides["home"],
                    "away_line": -line_val, "away_odds": sides["away"],
                    "bookmaker": "oddspapi",
                })

    return lines


def _parse_oddspapi_totals(event: dict, line: float = 3.5) -> dict | None:
    """
    Extrae odds Over/Under de un evento OddsPapi para la línea indicada.
    Soporta dos formatos de respuesta de OddsPapi v4:
      Formato 1: {"totals": [{"line": 3.5, "over": 1.85, "under": 2.10}]}
      Formato 2: {"over_3_5": 1.85, "under_3_5": 2.10}  (guiones → underscores)
    """
    odds = event.get("odds", event.get("markets", event))

    # Formato 1: lista de líneas
    totals_data = odds.get("totals", odds.get("total_goals", []))
    if isinstance(totals_data, list):
        for entry in totals_data:
            try:
                entry_line = float(entry.get("line", entry.get("total", 0)))
            except (TypeError, ValueError):
                continue
            if abs(entry_line - line) < 0.01:
                try:
                    ov = float(entry.get("over", entry.get("over_odds", 0)))
                    un = float(entry.get("under", entry.get("under_odds", 0)))
                    if ov > 1 and un > 1:
                        return {"over_odds": ov, "under_odds": un, "line": entry_line,
                                "bookmaker": "oddspapi"}
                except (TypeError, ValueError):
                    continue

    # Formato 2: claves planas "over_X_Y" / "under_X_Y"
    line_key = str(line).replace(".", "_")
    for over_k in (f"over_{line_key}", f"over_{line_key}_goals", f"total_over_{line_key}"):
        for under_k in (f"under_{line_key}", f"under_{line_key}_goals", f"total_under_{line_key}"):
            if over_k in odds and under_k in odds:
                try:
                    ov = float(odds[over_k])
                    un = float(odds[under_k])
                    if ov > 1 and un > 1:
                        return {"over_odds": ov, "under_odds": un, "line": line,
                                "bookmaker": "oddspapi"}
                except (TypeError, ValueError):
                    continue

    return None


# ── Probabilidades ────────────────────────────────────────────────────────────

def calc_btts(home_xg: float, away_xg: float) -> dict | None:
    try:
        p_home = 1.0 - float(_poisson.pmf(0, max(0.1, home_xg)))
        p_away = 1.0 - float(_poisson.pmf(0, max(0.1, away_xg)))
        yes = round(p_home * p_away, 4)
        return {"yes": yes, "no": round(1.0 - yes, 4)}
    except Exception:
        return None


def calc_double_chance(hw: float, d: float, aw: float) -> dict:
    return {
        "1X": round(hw + d, 4),
        "X2": round(d + aw, 4),
        "12": round(hw + aw, 4),
    }


def calc_asian_handicap(home_xg: float, away_xg: float) -> dict[float, float]:
    """Devuelve {line: prob_home_covers} para cada línea en _AH_LINES."""
    MAX = 9
    lh = max(0.1, home_xg)
    ma = max(0.1, away_xg)

    # Construir matriz de marcadores
    matrix = np.zeros((MAX, MAX))
    for i in range(MAX):
        for j in range(MAX):
            matrix[i, j] = float(_poisson.pmf(i, lh)) * float(_poisson.pmf(j, ma))

    probs: dict[float, float] = {}
    for line in _AH_LINES:
        p = 0.0
        for i in range(MAX):
            for j in range(MAX):
                diff = i - j  # margen local
                if diff + line > 0:
                    p += matrix[i, j]
                elif diff + line == 0:
                    p += matrix[i, j] * 0.5  # push
        probs[line] = round(p, 4)
    return probs


def calc_totals_n(home_xg: float, away_xg: float, line: float) -> dict | None:
    try:
        expected = home_xg + away_xg
        if expected <= 0:
            return None
        floor_line = int(line)
        under_eq = sum(float(_poisson.pmf(k, expected)) for k in range(floor_line + 1))
        over = max(0.0, min(1.0, 1.0 - under_eq))
        return {"over": round(over, 4), "under": round(1.0 - over, 4),
                "expected_total": round(expected, 2)}
    except Exception:
        return None


# ── Nuevas funciones de cálculo ───────────────────────────────────────────────

def calc_draw_no_bet(hw: float, aw: float) -> dict[str, float]:
    """P(home win) y P(away win) renormalizadas sin empate."""
    total = hw + aw
    if total <= 0:
        return {"home": 0.5, "away": 0.5}
    return {"home": round(hw / total, 4), "away": round(aw / total, 4)}


def calc_result_goals(hw: float, d: float, aw: float,
                      over_p: float, under_p: float) -> dict[str, float]:
    """Probabilidades combinadas resultado × goles (no independientes pero aproximadas)."""
    return {
        "home_over":  round(hw * over_p, 4),
        "home_under": round(hw * under_p, 4),
        "draw_under": round(d  * under_p, 4),
        "away_over":  round(aw * over_p, 4),
        "away_under": round(aw * under_p, 4),
    }


def calc_european_handicap(home_xg: float, away_xg: float) -> dict[str, float]:
    """P(home cubre handicap europeo -1/0/+1). Push = devuelve apuesta."""
    MAX = 12
    lh, la = max(0.1, home_xg), max(0.1, away_xg)
    matrix = np.zeros((MAX, MAX))
    for i in range(MAX):
        for j in range(MAX):
            matrix[i, j] = float(_poisson.pmf(i, lh)) * float(_poisson.pmf(j, la))

    def _covers(line: int) -> tuple[float, float]:
        p_win = p_push = 0.0
        for i in range(MAX):
            for j in range(MAX):
                diff = i - j + line
                if diff > 0:   p_win  += matrix[i, j]
                elif diff == 0: p_push += matrix[i, j]
        return round(p_win, 4), round(p_push, 4)

    w_m1, push_m1 = _covers(-1)
    w_0,  push_0  = _covers(0)
    w_p1, _       = _covers(1)
    return {
        "home_minus1":  w_m1,   "push_minus1": push_m1,
        "home_zero":    w_0,    "push_zero":   push_0,
        "home_plus1":   w_p1,
    }


def calc_ht_totals(home_xg: float, away_xg: float, line: float = 0.5) -> dict | None:
    """P(over/under N goles en primera mitad). Factor 0.45 del total."""
    ht_lh = home_xg * 0.45
    ht_la = away_xg * 0.45
    return calc_totals_n(ht_lh, ht_la, line)


def calc_team_goals_ou(team_xg: float, line: float = 0.5) -> dict[str, float]:
    """P(equipo marca over/under N goles)."""
    lam = max(0.1, team_xg)
    if line == 0.5:
        p_over = round(1.0 - float(_poisson.pmf(0, lam)), 4)
    elif line == 1.5:
        p_over = round(1.0 - float(_poisson.pmf(0, lam)) - float(_poisson.pmf(1, lam)), 4)
    else:
        p_over = calc_totals_n(lam, 0.0, line).get("over", 0.5)  # type: ignore
    return {"over": p_over, "under": round(1.0 - p_over, 4)}


def calc_ht_ft(hw: float, d: float, aw: float,
               home_xg: float, away_xg: float) -> dict[str, float]:
    """Probabilidades de las 9 combinaciones HT/FT."""
    MAX = 8
    ht_lh = max(0.1, home_xg * 0.45)
    ht_la = max(0.1, away_xg * 0.45)
    ht_hw = ht_d = ht_aw = 0.0
    for i in range(MAX):
        for j in range(MAX):
            p = float(_poisson.pmf(i, ht_lh)) * float(_poisson.pmf(j, ht_la))
            if i > j:   ht_hw += p
            elif i == j: ht_d  += p
            else:        ht_aw += p
    return {
        "H/H": round(ht_hw * hw, 4), "H/D": round(ht_hw * d, 4),  "H/A": round(ht_hw * aw, 4),
        "D/H": round(ht_d  * hw, 4), "D/D": round(ht_d  * d, 4),  "D/A": round(ht_d  * aw, 4),
        "A/H": round(ht_aw * hw, 4), "A/D": round(ht_aw * d, 4),  "A/A": round(ht_aw * aw, 4),
    }


# ── Parsers nuevos — The Odds API ─────────────────────────────────────────────

def parse_draw_no_bet_event(event: dict) -> dict | None:
    """Extrae cuotas draw_no_bet de un evento The Odds API."""
    home_team = event.get("home_team", "")
    for bk in event.get("bookmakers", []):
        for mkt in bk.get("markets", []):
            if mkt.get("key") != "draw_no_bet":
                continue
            home_odds = away_odds = None
            for o in mkt.get("outcomes", []):
                nm  = o.get("name", "")
                pr  = float(o.get("price", 0))
                if pr <= 1:
                    continue
                if home_team[:5].lower() in nm.lower() or nm.lower() == "home":
                    home_odds = pr
                else:
                    away_odds = pr
            if home_odds and away_odds:
                return {"bookmaker": bk.get("key", "bet365"),
                        "home_odds": home_odds, "away_odds": away_odds}
    return None


def parse_alternate_totals_event(event: dict, line: float) -> dict | None:
    """Extrae cuotas alternate_totals para una línea específica."""
    for bk in event.get("bookmakers", []):
        for mkt in bk.get("markets", []):
            if mkt.get("key") != "alternate_totals":
                continue
            over_odds = under_odds = actual_line = None
            for o in mkt.get("outcomes", []):
                try:
                    pt = float(o.get("point", o.get("description", 0)))
                except (TypeError, ValueError):
                    continue
                if abs(pt - line) < 0.26:
                    pr = float(o.get("price", 0))
                    if pr <= 1:
                        continue
                    if o.get("name") == "Over":
                        over_odds   = pr
                        actual_line = pt
                    elif o.get("name") == "Under":
                        under_odds  = pr
            if over_odds and under_odds:
                return {"bookmaker": bk.get("key", "pinnacle"),
                        "line": actual_line or line,
                        "over_odds": over_odds, "under_odds": under_odds}
    return None


def parse_team_totals_event(event: dict, home_team: str, line: float = 0.5) -> dict | None:
    """Extrae cuotas team_totals para home y away en una línea dada."""
    result: dict = {}
    for bk in event.get("bookmakers", []):
        for mkt in bk.get("markets", []):
            if mkt.get("key") != "team_totals":
                continue
            for o in mkt.get("outcomes", []):
                try:
                    pt = float(o.get("point", 0))
                except (TypeError, ValueError):
                    continue
                if abs(pt - line) >= 0.26:
                    continue
                pr   = float(o.get("price", 0))
                nm   = o.get("name", "")
                desc = o.get("description", "")
                side = "home" if home_team[:5].lower() in desc.lower() else "away"
                key  = f"{side}_{nm.lower().replace(' ', '_')}"
                result[key]    = pr
                result["bookmaker"] = bk.get("key", "bet365")
                result["line"] = pt
    return result if "home_over" in result or "away_over" in result else None


# ── Parser OddsPapi v4 — HT/FT ────────────────────────────────────────────────

_ODDSPAPI_V4_BASE = "https://api.oddspapi.io/v4"
_HTFT_MARKET_ID  = "101919"
_HTFT_CACHE: dict[str, tuple[datetime, list]] = {}
_HTFT_CACHE_TTL = timedelta(hours=1)


async def _fetch_htft_fixtures(match_date: date | None = None) -> list[dict]:
    """Fetch OddsPapi v4 fixtures para hoy (reutiliza cache de corners_bookings si existe)."""
    from analyzers.corners_bookings import _fetch_fixtures_for_date
    from datetime import date as _date
    target = match_date or _date.today()
    return await _fetch_fixtures_for_date(target)


def _parse_htft_from_fixture(fixture: dict) -> dict[str, float]:
    """
    Extrae implied probs de HT/FT (marketId=101919) del fixture OddsPapi v4.
    Outcome IDs mapeados dinámicamente por nombre (OddsPapi los varía).
    """
    bk_odds = fixture.get("bookmakerOdds", {})
    # Acumular precios por nombre de outcome
    price_sums: dict[str, list[float]] = {}
    count = 0
    for bk_data in bk_odds.values():
        if not isinstance(bk_data, dict):
            continue
        mkt = bk_data.get("markets", {}).get(_HTFT_MARKET_ID)
        if not mkt:
            continue
        for oid, outcome in mkt.get("outcomes", {}).items():
            for player in outcome.get("players", {}).values():
                if not player.get("active"):
                    continue
                price = player.get("price", 0)
                if isinstance(price, (int, float)) and price > 1.05:
                    label = player.get("bookmakerOutcomeId", oid)
                    price_sums.setdefault(label, []).append(float(price))
        count += 1

    if not price_sums or count < 3:
        return {}

    # Implied probs promedio por combinación
    implied: dict[str, float] = {}
    for label, prices in price_sums.items():
        avg_price = sum(prices) / len(prices)
        implied[label] = round(1.0 / avg_price, 4) if avg_price > 1 else 0.0

    # Normalizar
    total = sum(implied.values())
    if total <= 0:
        return {}
    return {k: round(v / total, 4) for k, v in implied.items()}


# ── Parsers de The Odds API ───────────────────────────────────────────────────

def parse_btts_event(event: dict) -> dict | None:
    for bk in event.get("bookmakers", []):
        for market in bk.get("markets", []):
            if market.get("key") != "btts":
                continue
            yes_odds = no_odds = None
            for o in market.get("outcomes", []):
                nm = o.get("name", "").lower()
                pr = float(o.get("price", 0))
                if nm in ("yes", "si", "sí"):
                    yes_odds = pr
                elif nm == "no":
                    no_odds = pr
            if yes_odds and no_odds:
                return {"bookmaker": bk.get("key", "bet365"),
                        "yes_odds": yes_odds, "no_odds": no_odds}
    return None


def parse_double_chance_event(event: dict) -> dict | None:
    home_team = event.get("home_team", "")
    for bk in event.get("bookmakers", []):
        for market in bk.get("markets", []):
            if market.get("key") != "double_chance":
                continue
            dc: dict = {}
            for o in market.get("outcomes", []):
                nm = o.get("name", "")
                pr = float(o.get("price", 0))
                if "draw" in nm.lower() or "empate" in nm.lower():
                    continue
                # The Odds API usa nombres del tipo "Real Madrid or Draw"
                if "or draw" in nm.lower() or home_team.lower() in nm.lower()[:30]:
                    dc["1X"] = pr
                elif "draw or" in nm.lower():
                    dc["X2"] = pr
                else:
                    dc["12"] = pr
            if dc:
                return {"bookmaker": bk.get("key", "bet365"), **dc}
    return None


def parse_spreads_event(event: dict) -> list[dict]:
    """Devuelve lista de {line, home_odds, away_odds, bookmaker}.

    The Odds API codifica los spreads con signo opuesto por equipo:
    home outcome pt=-1.0, away outcome pt=+1.0 para el mismo handicap.
    Normalizamos la clave al punto del equipo local (siempre negativo o 0)
    para que ambos outcomes del mismo handicap queden agrupados juntos.
    """
    home_team = event.get("home_team", "")
    collected: dict[float, dict] = {}
    for bk in event.get("bookmakers", []):
        for market in bk.get("markets", []):
            if market.get("key") != "spreads":
                continue
            for o in market.get("outcomes", []):
                try:
                    pt = float(o.get("point", 0))
                except (TypeError, ValueError):
                    continue
                pr = float(o.get("price", 0))
                nm = o.get("name", "")
                # Determinar si es home o away por nombre de equipo
                is_home = home_team[:5].lower() in nm.lower() if home_team else (pt < 0)
                # Normalizar clave al punto home: home siempre negativo, away cambia signo
                key = round(pt if is_home else -pt, 1)
                if key not in collected:
                    collected[key] = {"line": key, "bookmaker": bk.get("key", "bet365")}
                if is_home:
                    collected[key]["home_odds"] = pr
                    collected[key]["home_line"] = pt
                else:
                    collected[key]["away_odds"] = pr
                    collected[key]["away_line"] = pt
    return [v for v in collected.values() if "home_odds" in v and "away_odds" in v]


# ── Señales ───────────────────────────────────────────────────────────────────

def _make_prediction(base: dict, market_type: str, selection: str,
                     odds: float, prob: float, factors: dict,
                     match_date, weights_version: int) -> dict | None:
    """Construye el dict de predicción si supera thresholds."""
    edge = round(prob - 1.0 / odds, 4) if odds > 1 else 0.0
    if edge <= SPORTS_MIN_EDGE:
        return None

    # Confidence = prob directamente (señales Poisson tienen una sola fuente).
    # std(factors) no aplica: xg/ah_line tienen escalas dispares → resultado sin sentido.
    confidence = round(min(0.92, max(0.0, float(prob))), 4)
    # FIX 3: cap de confianza por cuota alta (mercados con poco respaldo de bookmaker)
    if odds > 8.00:
        confidence = round(min(confidence, 0.50), 4)
    elif odds > 6.00:
        confidence = round(min(confidence, 0.60), 4)
    if confidence <= SPORTS_MIN_CONFIDENCE:
        return None

    from analyzers.value_bet_engine import kelly_criterion
    kelly = kelly_criterion(edge, odds)

    bkm = base.get("bookmaker", "")
    return {
        **base,
        "market_type": market_type,
        "selection": selection,
        "odds": round(odds, 3),
        "calculated_prob": round(prob, 4),
        "edge": edge,
        "confidence": confidence,
        "kelly_fraction": kelly,
        "factors": {k: round(float(v), 4) for k, v in factors.items()},
        "signals": {},
        "data_source": "poisson_extras",
        "odds_source": "oddspapi" if bkm == "oddspapi" else "theoddsapi",
        "match_date": match_date,
        "weights_version": weights_version,
        "created_at": datetime.now(timezone.utc),
        "result": None,
        "correct": None,
        "error_type": None,
    }


async def generate_football_extra_signals(
    enriched_match: dict,
    home_team: str,
    away_team: str,
    league: str,
    match_id: str,
    match_date,
    weights_version: int,
) -> list[dict]:
    """
    Genera señales para BTTS, Double Chance, Asian Handicap y Over 3.5.
    Usa WriteBatch: todos los writes de este partido en 1 sola RPC (de N×300ms → 1×300ms).

    RUTA THE ODDS API ELIMINADA (2026-08-19). Esta función recibía cached_events de
    _LEAGUE_ODDS_CACHE y parseaba de ahí btts/spreads/totals, pero desde el arreglo de
    créditos (_get_league_events pide markets="h2h" y nada más) esa caché solo contiene
    h2h: parse_btts_event / parse_spreads_event / _parse_totals_event devolvían None en
    el 100% de los partidos. En producción se veía "BTTS — op=False toa=False af=False"
    en todos los fixtures, sin una sola excepción.

    Descartado revivirla con markets="h2h,btts,spreads,totals": The Odds API cobra
    créditos = mercados × regiones, o sea 4 por llamada de liga. Con ~6 ligas activas y
    caché de 24h son ~720 créditos/mes sobre un presupuesto de 500 — y esos 500 hacen
    falta para las cuotas LAY del escáner matched, lo único que odds-api.io no da.
    odds-api.io ya devuelve BTTS, totales, hándicap y córners en el mismo /odds/multi
    que ya pedimos, sin coste.

    Queda API-Football como única fuente de cuotas de esta ruta.
    """
    from analyzers.value_bet_engine import (
        _teams_match, _send_telegram_alert, _build_alert_payload
    )
    from shared.firestore_client import get_client as _get_fs_client

    home_xg = enriched_match.get("home_xg")
    away_xg = enriched_match.get("away_xg")
    hw = enriched_match.get("poisson_home_win")
    d  = enriched_match.get("poisson_draw")
    aw = enriched_match.get("poisson_away_win")

    if home_xg is None or away_xg is None:
        return []

    home_xg = float(home_xg)
    away_xg = float(away_xg)

    # FIX 3: form < 0.30 Y poisson < 0.20 → datos insuficientes para señales extras
    _hf = float(enriched_match.get("home_form_score", 50.0)) / 100.0
    _af = float(enriched_match.get("away_form_score", 50.0)) / 100.0
    _ph = float(enriched_match.get("poisson_home_win") or 0.5)
    _pa = float(enriched_match.get("poisson_away_win") or 0.5)
    if (_hf < 0.30 and _ph < 0.20) or (_af < 0.30 and _pa < 0.20):
        logger.info(
            "football_markets(%s): skip extras — form/poisson bajos "
            "(h_form=%.2f h_poi=%.2f a_form=%.2f a_poi=%.2f)",
            match_id, _hf, _ph, _af, _pa,
        )
        return []

    # WriteBatch: agrupa todos los writes del partido en 1 sola RPC
    _fs = _get_fs_client()
    _batch = _fs.batch()
    _pending_alerts: list[dict] = []  # alerts se envían después del commit


    base = {
        "match_id": match_id,
        "home_team": home_team,
        "away_team": away_team,
        "sport": "football",
        "league": league,
        "elo_sufficient": enriched_match.get("elo_sufficient", True),
        "h2h_sufficient": enriched_match.get("h2h_sufficient", True),
        "poisson_fit": enriched_match.get("poisson_fit"),
    }

    signals_out: list[dict] = []
    xg_factor = round(min(home_xg, away_xg) / max(home_xg, away_xg, 0.1), 4)

    # OddsPapi /v4/odds: DESACTIVADO — no provee BTTS/AH/Totals en el plan actual
    # (documentado en docstring de get_oddspapi_h2h_odds). Eliminar estas llamadas
    # ahorraba ~3-5 calls/analyze que agotaban el límite mensual de 250.
    # Las señales BTTS/AH/T2.5 llegan ahora desde The Odds API (markets=btts,spreads,totals).
    op_ev      = None
    op_btts_ev = None
    op_ah_ev   = None

    # Evento de The Odds API: siempre None desde que se eliminó esa ruta (ver docstring).
    # Se conserva la variable para que los bloques que la consultaban (hándicap europeo,
    # goles por equipo) queden inertes sin borrar su lógica de modelo, que vuelve a servir
    # en cuanto se les conecte una fuente de cuotas.
    event = None

    # API-Football: única fuente de cuotas de esta ruta (antes solo actuaba de reserva
    # cuando The Odds API no traía el evento; ahora nunca lo trae).
    _af_odds: dict | None = None
    if True:
        try:
            from collectors.apifootball_odds import get_match_odds as _get_af_odds
            from datetime import date as _date_t
            _md = match_date if isinstance(match_date, _date_t) else (
                match_date.date() if hasattr(match_date, "date") else _date_t.today()
            )
            _af_odds = await _get_af_odds(home_team, away_team, league, _md)
            if _af_odds:
                logger.info(
                    "football_markets(%s): fallback API-Football activo — mercados: %s",
                    match_id, list(_af_odds.keys()),
                )
            else:
                logger.info("football_markets(%s): fallback API-Football sin datos (fixture no encontrado o cuota)", match_id)
        except Exception:
            logger.warning("football_markets(%s): error en fallback API-Football", match_id, exc_info=True)

    # ── BTTS ─────────────────────────────────────────────────────────────────
    _af_btts = None
    if _af_odds:
        from collectors.apifootball_odds import parse_btts as _af_parse_btts
        _af_btts = _af_parse_btts(_af_odds)
    _btts_op = _parse_oddspapi_btts(op_btts_ev) if op_btts_ev else None
    _btts_toa = None  # ruta The Odds API eliminada
    logger.info(
        "football_markets(%s): BTTS — op=%s toa=%s af=%s",
        match_id, bool(_btts_op), bool(_btts_toa), bool(_af_btts),
    )
    btts_odds = _btts_op or _btts_toa or _af_btts
    if btts_odds:
        btts_probs = calc_btts(home_xg, away_xg)
        if btts_probs:
            _btts_candidates: list[dict] = []
            for sel, prob, odds_key in [("Sí", btts_probs["yes"], "yes_odds"),
                                         ("No", btts_probs["no"],  "no_odds")]:
                odds = btts_odds.get(odds_key, 0)
                if odds <= 1:
                    continue
                factors = {"xg_home": round(home_xg, 3),
                           "xg_away": round(away_xg, 3),
                           "xg_balance": xg_factor}
                pred = _make_prediction(
                    {**base, "bookmaker": btts_odds.get("bookmaker", "bet365")},
                    "btts", f"BTTS {sel}", odds, prob, factors,
                    match_date, weights_version
                )
                if pred:
                    doc_id = f"{match_id}_btts_{sel.lower().replace(' ','_')}"
                    pred["match_id"] = doc_id
                    _btts_candidates.append(pred)
            if _btts_candidates:
                best_btts = max(_btts_candidates, key=lambda p: p["edge"] * p["confidence"])
                try:
                    _batch.set(col("predictions").document(best_btts["match_id"]), best_btts)
                except Exception:
                    logger.error("football_markets: error guardando %s", best_btts["match_id"], exc_info=True)
                if best_btts["edge"] > SPORTS_ALERT_EDGE:
                    await _send_telegram_alert(_build_alert_payload(best_btts, enriched_match))
                signals_out.append(best_btts)

    # ── DOUBLE CHANCE ─────────────────────────────────────────────────────────
    if hw is not None and d is not None and aw is not None:
        _af_dc = None
        if _af_odds:
            from collectors.apifootball_odds import parse_double_chance as _af_parse_dc
            _af_dc = _af_parse_dc(_af_odds)
        dc_odds = _af_dc  # ruta The Odds API eliminada
        dc_probs = calc_double_chance(float(hw), float(d), float(aw))
        if dc_odds and dc_probs:
            for sel in ("1X", "X2", "12"):
                odds = dc_odds.get(sel, 0)
                prob = dc_probs.get(sel, 0)
                if odds <= 1:
                    continue
                factors = {"home_win": round(float(hw), 4),
                           "draw": round(float(d), 4),
                           "away_win": round(float(aw), 4)}
                pred = _make_prediction(
                    {**base, "bookmaker": dc_odds.get("bookmaker", "bet365")},
                    "double_chance", f"DC {sel}", odds, prob, factors,
                    match_date, weights_version
                )
                if pred:
                    doc_id = f"{match_id}_dc_{sel}"
                    pred["match_id"] = doc_id
                    try:
                        _batch.set(col("predictions").document(doc_id), pred)
                    except Exception:
                        logger.error("football_markets: error guardando %s", doc_id, exc_info=True)
                    if pred["edge"] > SPORTS_ALERT_EDGE:
                        await _send_telegram_alert(_build_alert_payload(pred, enriched_match))
                    signals_out.append(pred)

    # ── ASIAN HANDICAP ────────────────────────────────────────────────────────
    # OddsPapi primario; The Odds API spreads como fallback; API-Football como tercer fallback
    op_ah_lines  = _parse_oddspapi_ah(op_ah_ev) if op_ah_ev else []
    the_odds_ah  = []  # ruta The Odds API eliminada
    _af_ah_lines: list = []
    if _af_odds and not op_ah_lines and not the_odds_ah:
        from collectors.apifootball_odds import parse_asian_handicap as _af_parse_ah
        _af_ah_lines = _af_parse_ah(_af_odds)
    spread_lines = op_ah_lines or the_odds_ah or _af_ah_lines
    logger.info(
        "football_markets(%s): AH — op=%d toa=%d af=%d total=%d",
        match_id, len(op_ah_lines), len(the_odds_ah), len(_af_ah_lines), len(spread_lines),
    )
    if spread_lines:
        ah_probs = calc_asian_handicap(home_xg, away_xg)
        _ah_candidates: list[dict] = []
        for spread in spread_lines:
            line = spread.get("home_line", spread.get("line", 0))
            try:
                line_f = float(line)
            except (TypeError, ValueError):
                continue
            closest = min(_AH_LINES, key=lambda l: abs(l - line_f))
            prob = ah_probs.get(closest)
            if prob is None:
                continue
            if line_f < 0:
                odds = spread.get("home_odds", 0)
                sel = f"{home_team} {line_f:+.1f}"
            else:
                odds = spread.get("away_odds", 0)
                prob = 1.0 - prob  # AH positivo = away cubre
                sel = f"{away_team} {line_f:+.1f}"
            if odds <= 1:
                logger.info(
                    "football_markets(%s): AH line=%.1f sel=%s odds=%.2f SKIP (odds<=1)",
                    match_id, line_f, sel, odds,
                )
                continue
            edge = round(prob - 1.0 / odds, 4) if odds > 1 else 0.0
            logger.info(
                "football_markets(%s): AH line=%.1f sel=%s prob=%.3f odds=%.2f "
                "edge=%.4f (min=%.3f) → %s",
                match_id, line_f, sel, prob, odds, edge, SPORTS_MIN_EDGE,
                "OK" if edge > SPORTS_MIN_EDGE else "SKIP",
            )
            factors = {"xg_home": round(home_xg, 3),
                       "xg_away": round(away_xg, 3),
                       "ah_line": round(line_f, 1)}
            pred = _make_prediction(
                {**base, "bookmaker": spread.get("bookmaker", "bet365")},
                "asian_handicap", sel, odds, prob, factors,
                match_date, weights_version
            )
            if pred:
                tag = str(line_f).replace("-", "m").replace(".", "_").replace("+", "p")
                doc_id = f"{match_id}_ah_{tag}"
                pred["match_id"] = doc_id
                _ah_candidates.append(pred)
        if _ah_candidates:
            best_ah = max(_ah_candidates, key=lambda p: p["edge"] * p["confidence"])
            logger.info(
                "football_markets(%s): AH %d candidatos → mejor: %s (edge=%.3f conf=%.2f)",
                match_id, len(_ah_candidates), best_ah["selection"],
                best_ah["edge"], best_ah["confidence"],
            )
            try:
                _batch.set(col("predictions").document(best_ah["match_id"]), best_ah)
            except Exception:
                logger.error("football_markets: error guardando %s", best_ah["match_id"], exc_info=True)
            if best_ah["edge"] > SPORTS_ALERT_EDGE:
                await _send_telegram_alert(_build_alert_payload(best_ah, enriched_match))
            signals_out.append(best_ah)

    # ── TOTALS 2.5 (línea principal — The Odds API la provee para WC26 y ligas EU) ──
    # FIX11: cambiado de 3.5 a 2.5 — The Odds API solo publica línea 2.5 en markets=totals.
    # Orden de fuentes: TOA primario (funciona en WC26), OddsPapi secundario, AF terciario.
    t25 = calc_totals_n(home_xg, away_xg, 2.5)
    if t25:
        from analyzers.value_bet_engine import _parse_totals_event
        _t25_toa  = None  # ruta The Odds API eliminada
        _op_t25   = _parse_oddspapi_totals(op_ev, line=2.5) if op_ev and not _t25_toa else None
        _af_t25   = None
        if _af_odds and not _t25_toa and not _op_t25:
            from collectors.apifootball_odds import parse_goals_ou as _af_parse_ou
            _af_t25 = _af_parse_ou(_af_odds, 2.5)
        t25_odds = _t25_toa or _op_t25 or _af_t25
        logger.info(
            "football_markets(%s): T2.5 — toa=%s op=%s af=%s (xg=%.2f+%.2f=%.2f over=%.3f under=%.3f)",
            match_id, bool(_t25_toa), bool(_op_t25), bool(_af_t25),
            home_xg, away_xg, home_xg + away_xg, t25["over"], t25["under"],
        )
        if t25_odds:
            _t25_candidates: list[dict] = []
            for sel, prob, odds_key in [("Over 2.5",  t25["over"],  "over_odds"),
                                         ("Under 2.5", t25["under"], "under_odds")]:
                odds = t25_odds.get(odds_key, 0)
                if odds <= 1:
                    continue
                factors = {"expected_total": t25["expected_total"],
                           "xg_home": round(home_xg, 3),
                           "xg_away": round(away_xg, 3)}
                pred = _make_prediction(
                    {**base, "bookmaker": t25_odds.get("bookmaker", "pinnacle"),
                     "line": 2.5},
                    "totals_2.5", sel, odds, prob, factors,
                    match_date, weights_version
                )
                if pred:
                    tag = "over" if "Over" in sel else "under"
                    doc_id = f"{match_id}_t25_{tag}"
                    pred["match_id"] = doc_id
                    _t25_candidates.append(pred)
            if _t25_candidates:
                best_t25 = max(_t25_candidates, key=lambda p: p["edge"] * p["confidence"])
                try:
                    _batch.set(col("predictions").document(best_t25["match_id"]), best_t25)
                except Exception:
                    logger.error("football_markets: error guardando %s", best_t25["match_id"], exc_info=True)
                if best_t25["edge"] > SPORTS_ALERT_EDGE:
                    await _send_telegram_alert(_build_alert_payload(best_t25, enriched_match))
                signals_out.append(best_t25)

    # ── DRAW NO BET ───────────────────────────────────────────────────────────
    if hw is not None and aw is not None:
        dnb_odds = None  # ruta The Odds API eliminada
        if dnb_odds:
            dnb_probs = calc_draw_no_bet(float(hw), float(aw))
            for sel, prob, odds_key in [
                ("Home DNB", dnb_probs["home"], "home_odds"),
                ("Away DNB", dnb_probs["away"], "away_odds"),
            ]:
                odds = dnb_odds.get(odds_key, 0)
                if odds <= 1:
                    continue
                factors = {"home_win_raw": round(float(hw), 4),
                           "away_win_raw": round(float(aw), 4)}
                pred = _make_prediction(
                    {**base, "bookmaker": dnb_odds.get("bookmaker", "bet365"), "market": "draw_no_bet"},
                    "draw_no_bet", sel, odds, prob, factors, match_date, weights_version,
                )
                if pred:
                    tag = "home" if "Home" in sel else "away"
                    doc_id = f"{match_id}_dnb_{tag}"
                    pred["match_id"] = doc_id
                    try: _batch.set(col("predictions").document(doc_id), pred)
                    except Exception: logger.error("football_markets: error guardando %s", doc_id, exc_info=True)
                    if pred["edge"] > SPORTS_ALERT_EDGE:
                        payload = _build_alert_payload(pred, enriched_match)
                        payload["market_emoji"] = _MARKET_EMOJI.get("draw_no_bet", "🚫")
                        payload["intensity"]    = _intensity(pred["edge"])
                        await _send_telegram_alert(payload)
                    signals_out.append(pred)

    # ── RESULT & GOALS ────────────────────────────────────────────────────────
    if hw is not None and d is not None and aw is not None:
        t25 = calc_totals_n(home_xg, away_xg, 2.5)
        if t25:
            rg_probs = calc_result_goals(float(hw), float(d), float(aw),
                                         t25["over"], t25["under"])
            # Derivar implied odds desde h2h × totals si no hay mercado directo
            # (h2h_home_implied × over_implied) corregido por vig
            for combo, prob in rg_probs.items():
                if prob < 0.05:
                    continue
                # Construir odds sintéticas: no tenemos mercado directo → skip si prob < threshold
                # El modelo sirve como información; alertar solo si hay odds OddsPapi
                # OddsPapi raramente tiene este mercado → loggear si >= MIN_EDGE
                if prob >= SPORTS_MIN_CONFIDENCE:
                    logger.debug("football_markets(%s): result_goals %s p=%.3f", match_id, combo, prob)

    # ── EUROPEAN HANDICAP ─────────────────────────────────────────────────────
    if event:
        eh = calc_european_handicap(home_xg, away_xg)
        # Intentar parsear alternate_spreads de The Odds API como proxy de EH
        for bk in event.get("bookmakers", []):
            for mkt in bk.get("markets", []):
                if mkt.get("key") != "alternate_spreads":
                    continue
                for o in mkt.get("outcomes", []):
                    try:
                        pt = float(o.get("point", 0))
                    except (TypeError, ValueError):
                        continue
                    if pt not in (-1.0, 0.0, 1.0):
                        continue
                    nm  = o.get("name", "")
                    pr  = float(o.get("price", 0))
                    if pr <= 1:
                        continue
                    is_home = home_team[:5].lower() in nm.lower()
                    if is_home and pt == -1.0:
                        prob = eh["home_minus1"]
                        sel  = f"{home_team} -1 EH"
                    elif not is_home and pt == 1.0:
                        prob = 1.0 - eh["home_minus1"] - eh["push_minus1"]
                        sel  = f"{away_team} +1 EH"
                    else:
                        continue
                    factors = {"eh_home_m1": eh["home_minus1"], "eh_push_m1": eh["push_minus1"]}
                    pred = _make_prediction(
                        {**base, "bookmaker": bk.get("key", "bet365"), "market": "european_handicap",
                         "line": pt},
                        "european_handicap", sel, pr, prob, factors, match_date, weights_version,
                    )
                    if pred:
                        doc_id = f"{match_id}_eh_{str(pt).replace('-','m').replace('.','_')}"
                        pred["match_id"] = doc_id
                        try: _batch.set(col("predictions").document(doc_id), pred)
                        except Exception: logger.error("football_markets: error guardando %s", doc_id, exc_info=True)
                        if pred["edge"] > SPORTS_ALERT_EDGE:
                            payload = _build_alert_payload(pred, enriched_match)
                            payload["market_emoji"] = "📏"
                            payload["intensity"]    = _intensity(pred["edge"])
                            await _send_telegram_alert(payload)
                        signals_out.append(pred)

    # ── OVER/UNDER 1.5 y 4.5 ─────────────────────────────────────────────────
    for line, market_key in ((1.5, "totals_1.5"), (4.5, "totals_4.5")):
        tN = calc_totals_n(home_xg, away_xg, line)
        if not tN or not event:
            continue
        alt_odds = parse_alternate_totals_event(event, line)
        if not alt_odds:
            continue
        _tN_candidates: list[dict] = []
        for sel, prob, odds_key in [
            (f"Over {line}",  tN["over"],  "over_odds"),
            (f"Under {line}", tN["under"], "under_odds"),
        ]:
            odds = alt_odds.get(odds_key, 0)
            if odds <= 1:
                continue
            factors = {"expected_total": tN["expected_total"],
                       "xg_home": round(home_xg, 3), "xg_away": round(away_xg, 3)}
            pred = _make_prediction(
                {**base, "bookmaker": alt_odds.get("bookmaker", "pinnacle"),
                 "market": market_key, "line": line},
                market_key, sel, odds, prob, factors, match_date, weights_version,
            )
            if pred:
                tag = "over" if "Over" in sel else "under"
                doc_id = f"{match_id}_{market_key.replace('.','_')}_{tag}"
                pred["match_id"] = doc_id
                _tN_candidates.append(pred)
        if _tN_candidates:
            best_tN = max(_tN_candidates, key=lambda p: p["edge"] * p["confidence"])
            try: _batch.set(col("predictions").document(best_tN["match_id"]), best_tN)
            except Exception: logger.error("football_markets: error guardando %s", best_tN["match_id"], exc_info=True)
            if best_tN["edge"] > SPORTS_ALERT_EDGE:
                payload = _build_alert_payload(best_tN, enriched_match)
                payload["market_emoji"] = "📊"
                payload["intensity"]    = _intensity(best_tN["edge"])
                await _send_telegram_alert(payload)
            signals_out.append(best_tN)

    # ── HT TOTALS 0.5 y 1.5 ──────────────────────────────────────────────────
    for line, market_key in ((0.5, "ht_totals_0.5"), (1.5, "ht_totals_1.5")):
        ht_t = calc_ht_totals(home_xg, away_xg, line)
        if not ht_t:
            continue
        # Intentar alternate_totals con línea baja como proxy (no hay mercado HT específico en TheOddsAPI)
        # OddsPapi v4 podría tener HT totals — intentar parse desde fixture
        ht_fixtures = await _fetch_htft_fixtures()
        from analyzers.corners_bookings import _find_fixture as _cb_find
        ht_fix = _cb_find(ht_fixtures, home_team, away_team)
        if ht_fix:
            # Buscar mercado HT over/under en fixture (IDs conocidos: 101535 1H corners, similar para goles)
            # Si no se encuentra, loggear y continuar
            logger.debug("football_markets(%s): %s p_over=%.3f (sin odds directas)", match_id, market_key, ht_t["over"])

    # ── GOLES EQUIPO LOCAL y VISITANTE O/U 0.5 y 1.5 ─────────────────────────
    if event:
        team_odds = parse_team_totals_event(event, home_team, 0.5)
        for side, team_name, team_xg_val, market_key in [
            ("home", home_team, home_xg, "home_team_goals"),
            ("away", away_team, away_xg, "away_team_goals"),
        ]:
            for line in (0.5, 1.5):
                tg = calc_team_goals_ou(team_xg_val, line)
                # Buscar odds team_totals
                tm_odds = parse_team_totals_event(event, home_team, line)
                if not tm_odds:
                    continue
                over_key  = f"{side}_over"
                under_key = f"{side}_under"
                for sel, prob, odds_key in [
                    (f"{team_name} Over {line}",  tg["over"],  over_key),
                    (f"{team_name} Under {line}", tg["under"], under_key),
                ]:
                    odds = tm_odds.get(odds_key, 0)
                    if odds <= 1:
                        continue
                    factors = {"team_xg": round(team_xg_val, 3), "line": line}
                    pred = _make_prediction(
                        {**base, "bookmaker": tm_odds.get("bookmaker", "bet365"),
                         "market": market_key, "line": line},
                        market_key, sel, odds, prob, factors, match_date, weights_version,
                    )
                    if pred:
                        tag = "over" if "Over" in sel else "under"
                        doc_id = f"{match_id}_{side}_goals_{str(line).replace('.','_')}_{tag}"
                        pred["match_id"] = doc_id
                        try: _batch.set(col("predictions").document(doc_id), pred)
                        except Exception: logger.error("football_markets: error guardando %s", doc_id, exc_info=True)
                        if pred["edge"] > SPORTS_ALERT_EDGE:
                            payload = _build_alert_payload(pred, enriched_match)
                            payload["market_emoji"] = "⚽"
                            payload["intensity"]    = _intensity(pred["edge"])
                            await _send_telegram_alert(payload)
                        signals_out.append(pred)

    # ── HT/FT ─────────────────────────────────────────────────────────────────
    if hw is not None and d is not None and aw is not None:
        htft_probs = calc_ht_ft(float(hw), float(d), float(aw), home_xg, away_xg)
        # Buscar odds HT/FT en OddsPapi v4
        htft_fixtures = await _fetch_htft_fixtures()
        from analyzers.corners_bookings import _find_fixture as _htft_find
        htft_fix = _htft_find(htft_fixtures, home_team, away_team)
        if htft_fix:
            htft_implied = _parse_htft_from_fixture(htft_fix)
            if htft_implied:
                for combo, prob in htft_probs.items():
                    # Buscar el implied price más cercano en el fixture
                    # Los IDs de OddsPapi para HT/FT combinan ht_result/ft_result
                    # Sin mapeo exacto, usar implied market como referencia
                    best_implied = min(htft_implied.values()) if htft_implied else 0
                    if best_implied <= 0:
                        continue
                    # Construir odds sintéticas desde implied si no hay mapeo directo
                    # Esto es informacional — edge real requeriría mapeo exacto de outomeId
                    logger.debug("football_markets(%s): htft %s p=%.3f implied_ref=%.3f",
                                 match_id, combo, prob, best_implied)

    # Commit todas las writes del partido en una sola RPC (N×300ms → 1×300ms)
    try:
        _batch.commit()
    except Exception:
        logger.error("football_markets(%s): error en batch commit", match_id, exc_info=True)

    if signals_out:
        logger.info("football_markets(%s): %d señales extra",
                    match_id, len(signals_out))
    return signals_out
