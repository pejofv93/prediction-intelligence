"""
Motor de value bets — recibe enriched_match → genera senal si hay edge suficiente.
Thresholds: edge > SPORTS_MIN_EDGE (0.08) + confianza > SPORTS_MIN_CONFIDENCE (0.65).
Si edge > SPORTS_ALERT_EDGE (0.10) → POST al telegram-bot /send-alert.

Flujo por llamada a generate_signal():
  load_weights → ensemble_probability (home y away) → fetch_bookmaker_odds
  → calculate_edge → si supera threshold → kelly_criterion → guarda predictions
"""
import asyncio
import json
import logging
import time as _time_mod
from datetime import datetime, timedelta, timezone

import httpx
import numpy as np

from shared.config import (
    CLOUD_RUN_TOKEN,
    DEFAULT_WEIGHTS,
    LEAGUE_MIN_EDGE,
    ODDS_API_KEY,
    SPORTS_ALERT_EDGE,
    SPORTS_DIVERGENCE_UNDERDOG_ODDS,
    SPORTS_MAX_DIVERGENCE,
    SPORTS_MIN_CONFIDENCE,
    SPORTS_MIN_EDGE,
    TAVILY_API_KEY,
    TELEGRAM_BOT_URL,
)
from google.cloud.firestore_v1.base_query import FieldFilter
from shared.firestore_client import col
from shared.api_quota_manager import quota
from enrichers.elo_rating import DEFAULT_ELO

logger = logging.getLogger(__name__)

# ── Dynamic filter params ─────────────────────────────────────────────────────
_DEFAULT_FILTER_PARAMS: dict = {
    "HIGH_DRAW_PROB":   {"threshold": 0.30},
    "UNDERDOG_EXTREME": {"PD": 4.5, "SA": 4.5, "PL": 4.5, "BL1": 4.5, "FL1": 4.5},
    # Gate único para señales a visitante — sustituye a AWAY_DEAD_ZONE (banda de cuota
    # 2.5–3.5), AWAY_PD_FILTER (liga única) y AWAY_GATE_CONF (umbral de confianza ciego).
    # Los tres cortaban por la cuota o por la confianza del propio modelo, nunca por el
    # dato que decide una apuesta a visitante: cómo rinde ese equipo fuera de casa.
    "AWAY_ROAD_FORM": {
        "min_played":   4,      # partidos fuera mínimos para fiarse de la muestra
        "min_ppg":      1.00,   # puntos/partido fuera mínimos del visitante
        "max_ppg_gap":  0.75,   # cuánto puede quedar por debajo del local en casa
        "min_gd":      -1.00,   # diferencia de goles/partido fuera mínima
        "no_data_conf": 0.70,   # confianza exigida cuando no hay muestra de visitante
    },
}

_FILTER_PARAMS_CACHE: dict = {}
_FILTER_PARAMS_CACHE_TS: float = 0.0
_FILTER_PARAMS_TTL: float = 1800.0  # 30 min

# Umbral de confianza para mercados alternativos (BTTS, O/U, corners, tarjetas, AH).
# SPORTS_MIN_CONFIDENCE (0.75) está calibrado para 1X2; los mercados binarios tienen
# cuotas naturalmente más altas (~2.0) y necesitan un umbral menor.
_ALT_MARKET_MIN_CONF: float = 0.60

# Alertas Telegram de los mercados alternativos (BTTS/totals/AH/correct score).
# Desactivadas hasta acumular ~30 señales RESUELTAS con las que medir ROI por mercado.
# Las señales se guardan igual en `predictions` y se ven en el panel: esto solo silencia
# el móvil, no la generación. Poner a True cuando haya muestra.
_ALT_MARKETS_ALERT_ENABLED: bool = False


def _alt_divergence_blocks(match_id: str, market: str, selection: str,
                           p_model: float, fair_p: float | None) -> bool:
    """
    True si hay que DESCARTAR la selección por divergencia excesiva con el mercado.

    Los mercados alternativos pasaban solo por `ev > SPORTS_MIN_EDGE` y `conf >= 0.60`,
    donde conf ES la probabilidad del modelo — es decir, circular. La guarda de divergencia
    que sí discrimina rentabilidad (_MAX_DIVERGENCE) vivía únicamente en la ruta 1X2.

    La referencia es la probabilidad JUSTA vig-removida (fair_*), no 1/cuota: 1/cuota
    arrastra la vig del mejor precio (~+2,9 pp medido) y subestimaría la divergencia.
    El pago sigue calculándose con el mejor precio, que es el que se puede cobrar.

    No se usa el corte por cuota (>=1.80) del 1X2: en mercados de dos vías casi todo cotiza
    cerca de 1.95 y ese umbral no separaría nada.
    """
    if fair_p is None:
        return False
    divergence = p_model - fair_p
    if divergence > _MAX_DIVERGENCE:
        logger.info(
            "SKIP_DIVERGENCE_%s(%s): %s p_modelo=%.3f fair=%.3f divergencia=%.3f > %.2f",
            market.upper(), match_id, selection, p_model, fair_p, divergence, _MAX_DIVERGENCE,
        )
        return True
    return False

# Ligas domésticas que usan ELO como proxy cuando el Poisson aún no se puede ajustar
# (arranque de temporada: menos de MIN_MATCHES_TO_FIT partidos jugados).
_ELO_FALLBACK_LEAGUES: set[str] = {"PD", "PL", "SA", "BL1", "FL1"}

# Techo de confianza para señales que van SOLO con ELO (Poisson sintético + forma todavía
# en el default 50/50). Penaliza sin silenciar: tiene que quedar por encima del gate de
# emisión (SPORTS_MIN_CONFIDENCE = 0.65) DESPUÉS de la penalización por data_quality
# "partial" (×0.9), que es el estado en el que llegan estos partidos:
#     0.75 × 0.9 = 0.675 > 0.65  → puede emitir
#     techo efectivo 0.675      → nunca alcanza el tier "fuerte" (>0.80)
# Con un cap de 0.60 (el que se aplica al resto de ligas exentas) el resultado sería
# 0.54 < 0.65: no un cap, un mute. Según se juegan jornadas el Poisson real vuelve,
# la forma deja de ser el default y el cap deja de aplicarse solo.
_ELO_ONLY_CONF_CAP: float = 0.75

# Filtro de divergencia modelo-mercado para señales 1X2 — espejo de _BUY_YES_MIN_MP_YES
# en polymarket-agent. El discriminador de rentabilidad NO es el edge, es la divergencia:
# cuando el modelo se separa mucho de la probabilidad implícita (1/odds), el edge está
# inflado (underdogs tipo Túnez, Escocia, Haiti) y la señal pierde. Backtest: las dos
# peores bandas (0.10-0.15 y 0.15+) suman -27.5u. 0.10 conservador, no sobreajustado a
# la banda rentable pequeña — mismo criterio prudente que en Polymarket.
# Valor único en shared.config.SPORTS_MAX_DIVERGENCE (compartido con tenis y baloncesto).
_MAX_DIVERGENCE: float = SPORTS_MAX_DIVERGENCE
# Frontera favorito/underdog para condicionar el guard (ver shared.config).
_DIVERGENCE_UNDERDOG_ODDS: float = SPORTS_DIVERGENCE_UNDERDOG_ODDS


def _split_metrics(split: dict | None) -> dict | None:
    """
    Convierte un bloque {played, won, drawn, lost, goals_for, goals_against} de
    team_stats (ver data_enricher 1b) en métricas comparables:
      played  — tamaño de muestra
      ppg     — puntos por partido en ese contexto (0–3)
      gd      — diferencia de goles por partido
      win_pct — fracción de victorias
    Devuelve None si el split falta o no tiene partidos jugados.
    """
    if not isinstance(split, dict):
        return None
    try:
        played = int(split.get("played") or 0)
    except (TypeError, ValueError):
        return None
    if played <= 0:
        return None
    try:
        won   = int(split.get("won") or 0)
        drawn = int(split.get("drawn") or 0)
        gf    = float(split.get("goals_for") or 0.0)
        ga    = float(split.get("goals_against") or 0.0)
    except (TypeError, ValueError):
        return None
    return {
        "played":  played,
        "ppg":     round((3 * won + drawn) / played, 3),
        "gd":      round((gf - ga) / played, 3),
        "win_pct": round(won / played, 3),
    }


def _get_filter_params() -> dict:
    """Lee parámetros dinámicos de filtros desde Firestore con caché 30min."""
    global _FILTER_PARAMS_CACHE, _FILTER_PARAMS_CACHE_TS
    now = _time_mod.monotonic()
    if _FILTER_PARAMS_CACHE and (now - _FILTER_PARAMS_CACHE_TS) < _FILTER_PARAMS_TTL:
        return _FILTER_PARAMS_CACHE
    try:
        doc = col("model_weights").document("filter_performance").get()
        if doc.exists:
            stored = doc.to_dict().get("params", {})
            merged = {k: dict(v) for k, v in _DEFAULT_FILTER_PARAMS.items()}
            for fname, fparams in stored.items():
                if fname in merged and isinstance(fparams, dict):
                    merged[fname].update(fparams)
            _FILTER_PARAMS_CACHE = merged
        else:
            _FILTER_PARAMS_CACHE = {k: dict(v) for k, v in _DEFAULT_FILTER_PARAMS.items()}
    except Exception:
        logger.warning("_get_filter_params: error leyendo Firestore — usando defaults")
        _FILTER_PARAMS_CACHE = {k: dict(v) for k, v in _DEFAULT_FILTER_PARAMS.items()}
    _FILTER_PARAMS_CACHE_TS = now
    return _FILTER_PARAMS_CACHE


# Buffer de bloqueos pendientes de escribir. Firestore admite 500 operaciones por lote;
# 400 deja margen y mantiene los lotes pequeños si el proceso muere a mitad de analyze.
_FILTER_BLOCK_BUFFER: list[tuple[str, dict]] = []
_FILTER_BLOCK_BATCH_SIZE: int = 400


def _flush_filter_blocks() -> int:
    """
    Vuelca el buffer de bloqueos a Firestore en lotes. Devuelve cuántos se escribieron.
    Nunca lanza: un fallo escribiendo diagnóstico no puede tumbar el análisis.
    """
    global _FILTER_BLOCK_BUFFER
    if not _FILTER_BLOCK_BUFFER:
        return 0
    pending, _FILTER_BLOCK_BUFFER = _FILTER_BLOCK_BUFFER, []
    written = 0
    try:
        from shared.firestore_client import get_client
        client = get_client()
        for i in range(0, len(pending), _FILTER_BLOCK_BATCH_SIZE):
            chunk = pending[i:i + _FILTER_BLOCK_BATCH_SIZE]
            batch = client.batch()
            for doc_id, payload in chunk:
                batch.set(col("filter_blocks").document(doc_id), payload)
            batch.commit()
            written += len(chunk)
    except Exception:
        logger.warning(
            "_flush_filter_blocks: error escribiendo %d bloqueos — se descartan",
            len(pending), exc_info=True,
        )
        return written
    logger.info("_flush_filter_blocks: %d bloqueos registrados", written)
    return written


def _log_filter_block(
    filter_name: str,
    match_id: str,
    team_to_back: str,
    league: str,
    home_team: str,
    away_team: str,
    odds: float,
    confidence: float,
    extra: dict | None = None,
    *,
    side: str | None = None,
    match_date=None,
    ev: float | None = None,
    edge: float | None = None,
    prob: float | None = None,
) -> None:
    """
    Registra un bloqueo de filtro en Firestore para evaluación posterior
    (learning_engine.grade_filter_blocks → evaluate_filter_performance).

    side: "home" | "away" — desde el fix de ambos-lados, _eval_side puede bloquear los
    dos lados del MISMO partido con el mismo filtro. Sin el lado en el doc_id el segundo
    bloqueo pisaba al primero y la mitad de los cortes desaparecía de la muestra.

    match_date / ev / edge / prob: necesarios para graduar el bloqueo después (saber si
    el partido ya se jugó) y para saber CON QUÉ magnitud se cortó — el gate decide por
    ev, no por edge, y sin guardar ambas no se puede reconstruir la decisión.
    """
    try:
        doc_id = f"{filter_name}_{match_id}" + (f"_{side}" if side else "")
        payload: dict = {
            "filter_name": filter_name,
            "match_id": match_id,
            "team_to_back": team_to_back,
            "side": side,
            "league": league,
            "home_team": home_team,
            "away_team": away_team,
            "match_date": match_date,
            "market_type": "h2h",
            "odds": round(float(odds), 4),
            "confidence": round(float(confidence), 4),
            "ev": round(float(ev), 4) if ev is not None else None,
            "edge": round(float(edge), 4) if edge is not None else None,
            "calculated_prob": round(float(prob), 4) if prob is not None else None,
            "blocked_at": datetime.now(timezone.utc),
            "result": None,
            "would_have_won": None,
        }
        if extra:
            payload.update(extra)
        # Los cortes instrumentados incluyen los dos más frecuentes (BELOW_THRESHOLD,
        # EDGE_ZERO): con ~600 partidos × 2 lados, un .set() suelto por bloqueo serían
        # miles de escrituras síncronas dentro del bucle async de analyze. Se acumulan y
        # se escriben por lotes (ver _flush_filter_blocks).
        _FILTER_BLOCK_BUFFER.append((doc_id, payload))
        if len(_FILTER_BLOCK_BUFFER) >= _FILTER_BLOCK_BATCH_SIZE:
            _flush_filter_blocks()
    except Exception:
        logger.warning(
            "_log_filter_block(%s, %s): error preparando registro",
            filter_name, match_id,
        )


# The Odds API — fuente primaria de cuotas
_THE_ODDS_API_BASE = "https://api.the-odds-api.com/v4/sports"

# The Odds API — sport key map (league field in Firestore → The Odds API sport key)
_ODDS_SPORT_MAP: dict[str, str] = {
    # ── Fútbol masculino Europa (football-data.org) ────────────────────────────
    # "soccer_england_premier_league" NO existe en The Odds API (devuelve 404 en todos
    # los endpoints). La clave real es "soccer_epl" — verificada contra /v4/sports.
    "PL":  "soccer_epl",
    "PD":  "soccer_spain_la_liga",
    "BL1": "soccer_germany_bundesliga",
    "SA":  "soccer_italy_serie_a",
    "FL1": "soccer_france_ligue_one",
    "CL":  "soccer_uefa_champs_league",
    "EL":  "soccer_uefa_europa_league",
    "ECL": "soccer_uefa_europa_conference_league",
    "TU1": "soccer_turkey_super_league",

    # ── Fútbol masculino internacional (selecciones) ───────────────────────────
    # Competiciones de clubes por confederación
    "CSUD": "soccer_conmebol_sudamericana",
    # Mundial 2026 (empieza 11 jun 2026 — liga guardada como WC26 en Firestore)
    "WC26": "soccer_fifa_world_cup",
    # Competiciones de selecciones — Europa
    "NL":  "soccer_uefa_nations_league",
    "WCQ": "soccer_fifa_world_cup_qualification_europe",
    "EC":  "soccer_uefa_european_championship",          # Euro 2024/2028 (solo activo durante torneo)
    # Competiciones de selecciones — Sudamérica (AllSportsAPI colector activo)
    "CAM":  "soccer_conmebol_copa_america",              # solo activo durante torneo
    # Competiciones de selecciones — otras confederaciones (sin colector aún)
    "WCQ_CONMEBOL":  "soccer_conmebol_world_cup_qualification",
    "WCQ_CONCACAF":  "soccer_concacaf_world_cup_qualification",  # ⚠️ verify key
    "WCQ_AFC":       "soccer_afc_asian_cup_qualification",       # ⚠️ verify key
    "WCQ_CAF":       "soccer_africa_cup_of_nations_qualification", # ⚠️ verify key
    "INTL":          "soccer_international",                     # friendlies internacionales
    "WC":            "soccer_fifa_world_cup",                    # solo activo durante torneo

    # ── Fútbol masculino Sudamérica / ligas domésticas ────────────────────────
    "ARG": "soccer_argentina_primera_division",

    # ── Fútbol femenino (sin colector activo — listo para cuando se implemente) ─
    # Torneos internacionales
    "W_WWC":     "soccer_fifa_womens_world_cup",
    "W_WEURO":   "soccer_uefa_womens_euro",                      # ⚠️ verify key
    "W_WNATIONS":"soccer_uefa_womens_nations_league",            # ⚠️ verify key
    "W_WCL":     "soccer_uefa_womens_champions_league",         # ⚠️ verify key
    # Ligas domésticas femeninas
    "W_WSL":     "soccer_england_womens_super_league",
    "W_NWSL":    "soccer_usa_nwsl",
    "W_LIGA_F":  "soccer_spain_primera_division_w",              # ⚠️ verify key (Liga F)
    "W_D1F":     "soccer_france_d1_feminine",                   # ⚠️ verify key
    "W_FRAUEN_BL":"soccer_germany_frauen_bundesliga",            # ⚠️ verify key

    # ── Baloncesto ─────────────────────────────────────────────────────────────
    # Con colector activo (basketball_collector.py)
    "NBA":        "basketball_nba",
    "EUROLEAGUE": "basketball_euroleague",
    # Sin colector activo (preparado para cuando se implemente)
    "ACB":        "basketball_spain_acb",                        # ⚠️ verify key
    "NCAA_BB":    "basketball_ncaab",
    "FIBA_WC":    "basketball_fiba_world_cup",                   # ⚠️ verify key; solo torneo
    "EUROBASKET": "basketball_eurobasket",                       # ⚠️ verify key; solo torneo

    # ── Tenis (prefetch; señal real vía _TENNIS_SPORT_KEYS en tennis_analyzer) ──
    "ATP_AUS_OPEN":    "tennis_atp_australian_open",
    "WTA_AUS_OPEN":    "tennis_wta_australian_open",
    "ATP_FRENCH_OPEN": "tennis_atp_french_open",
    "WTA_FRENCH_OPEN": "tennis_wta_french_open",
    "ATP_WIMBLEDON":   "tennis_atp_wimbledon",
    "WTA_WIMBLEDON":   "tennis_wta_wimbledon",
    "ATP_US_OPEN":     "tennis_atp_us_open",
    "WTA_US_OPEN":     "tennis_wta_us_open",
    "ATP_BARCELONA":   "tennis_atp_barcelona_open",
    "ATP_MADRID":      "tennis_atp_madrid_open",
    "WTA_MADRID":      "tennis_wta_madrid_open",
    "ATP_MUNICH":      "tennis_atp_munich",
    "ATP_ROME":        "tennis_atp_rome",
    "WTA_ROME":        "tennis_wta_rome",
    "WTA_STUTTGART":   "tennis_wta_stuttgart_open",
}

# Football sport keys where Poisson totals model is applicable
_FOOTBALL_SPORT_KEYS: frozenset[str] = frozenset({
    # ── Ligas domésticas masculinas (modelo Poisson+ELO completo) ─────────────
    # Europa
    "soccer_epl",
    "soccer_spain_la_liga",
    "soccer_germany_bundesliga",
    "soccer_italy_serie_a",
    "soccer_france_ligue_one",
    "soccer_uefa_champs_league",            "soccer_uefa_europa_league",
    "soccer_uefa_europa_conference_league",
    "soccer_portugal_primeira_liga",        "soccer_netherlands_eredivisie",
    "soccer_turkey_super_league",
    # Sudamérica — ligas domésticas con fixture regular
    "soccer_brazil_campeonato",
    "soccer_argentina_primera_division",
    # Copas sudamericanas: fase de grupos tiene 6 partidos fijos → Poisson aplicable
    "soccer_conmebol_libertadores",
    "soccer_conmebol_sudamericana",

    # ── Ligas domésticas femeninas (Poisson aplicable con datos suficientes) ───
    # Nota: actualmente sin colector — se activarán cuando se implemente
    "soccer_england_womens_super_league",   # W_WSL
    "soccer_usa_nwsl",                      # W_NWSL
    "soccer_germany_frauen_bundesliga",     # W_FRAUEN_BL ⚠️ verify key
    "soccer_france_d1_feminine",            # W_D1F ⚠️ verify key
    "soccer_spain_primera_division_w",      # W_LIGA_F ⚠️ verify key

    # ── Torneos internacionales con mercados alternativos activos ────────────
    # Poisson 1X2 usa ELO sintético (exento en _POISSON_EXEMPT_LEAGUES).
    # BTTS/OU/AH sí son fiables: cuotas reales de bookmaker + Poisson λ desde ELO.
    "soccer_fifa_world_cup",                # WC26 / WC — activo Jun-Jul 2026

    # EXCLUIDOS intencionalmente (Poisson no fiable — selecciones nacionales,
    # rotación de plantillas, partidos únicos sin historial de equipo estable):
    # soccer_uefa_nations_league, soccer_fifa_world_cup_qualification_europe,
    # soccer_conmebol_world_cup_qualification, soccer_concacaf_world_cup_qualification,
    # soccer_conmebol_copa_america, soccer_uefa_european_championship,
    # soccer_international,
    # soccer_uefa_womens_euro, soccer_fifa_womens_world_cup,
    # soccer_uefa_womens_champions_league, soccer_uefa_womens_nations_league
})

_FOOTBALL_TOTALS_LINE: float = 2.5

# Ligas que reciben markets=h2h,h2h_h1 en The Odds API (top ligas con máxima cobertura)
_TOP_LEAGUES_H2H_H1: frozenset[str] = frozenset({
    "soccer_uefa_champs_league",
    "soccer_epl",
    "soccer_spain_la_liga",
    "soccer_italy_serie_a",
    "soccer_germany_bundesliga",
    "soccer_france_ligue_one",
})

# Cache en memoria de odds por liga: {sport_key: (fetched_at, [events])}
# TTL 24h: con guard de upcoming_matches se llama solo cuando hay partidos.
# Además se persiste en Firestore (league_odds_cache) para sobrevivir reinicios Cloud Run.
_LEAGUE_ODDS_CACHE: dict[str, tuple[datetime, list]] = {}
_LEAGUE_CACHE_TTL = timedelta(hours=24)

# Cache de odds-api.io en memoria: {league_code: (fetched_at, [events_normalised], is_error)}
# is_error=True → respuesta vacía/429 → TTL corto para no bloquear reintentos indefinidamente
# Versión del parser cuyo resultado se guarda en odds_cache. `all_markets` es SALIDA del
# parser, no dato crudo: al cambiar el parser, los documentos cacheados siguen sirviendo la
# forma antigua durante todo el TTL (24h) y el arreglo parece no haber surtido efecto.
# Subir este número al cambiar _parse_market / _extract_markets_summary / _MARKET_ALIASES
# invalida lo cacheado sin borrar nada: la entrada se trata como miss y se re-normaliza.
#   1 → parser original (all_markets solo contenía h2h)
#   2 → alias por nombre legible + campo hdp + líneas múltiples + signo de spreads
#   3 → correct_score fuera de _MARKETS_ENABLED (sin guarda válida para longshots)
#   4 → correct_score reactivado con fair_prob multi-vía (Tanda 4, 2026-09-15)
_ODDS_CACHE_PARSER_VERSION: int = 4

_ODDSAPIIO_CACHE: dict[str, tuple[datetime, list, bool]] = {}
_ODDSAPIIO_CACHE_TTL     = timedelta(hours=24)
_ODDSAPIIO_CACHE_ERR_TTL = timedelta(minutes=30)

# Cache de optic-odds en memoria: {league_code: (fetched_at, [events_normalised])}
_OPTICODDS_CACHE: dict[str, tuple[datetime, list]] = {}
_OPTICODDS_CACHE_TTL = timedelta(hours=24)

# Mutex para serializar los track_call concurrentes del pre-fetch (evita race condition
# donde N coroutines leen can_call=True y hacen N llamadas antes de que se actualice used)
_THE_ODDS_API_LOCK = asyncio.Lock()

# Flag de quota agotada — True solo cuando la API devuelve 422 o Firestore confirma agotada.
# NO bloquea hits de cache de Firestore (solo bloquea nuevas llamadas HTTP).
_THE_ODDS_API_EXHAUSTED: bool = False
# Instante en que se latcheó el flag. Necesario para el auto-reset: la cuota mensual de
# The Odds API se renueva el día 1, pero antes el flag en memoria NO rotaba con el mes y
# mataba la API hasta el siguiente redeploy (bug: tras el reset solo llegaban señales 1X2,
# porque el 1X2 tira de odds-api.io). Ver _the_odds_api_blocked() / _mark_the_odds_api_exhausted().
_THE_ODDS_API_EXHAUSTED_AT: "datetime | None" = None
# Cada cuánto reintentar tras latchear. Cubre rotación de mes y 401/429 transitorios.
_THE_ODDS_API_RETRY_TTL = timedelta(hours=6)

# Sport keys verificados como inexistentes en The Odds API → skip permanente, 0 HTTP requests.
# Diferente de 404 temporal (liga sin partidos hoy): ese se reintenta a las 4h.
# Añadir aquí cuando un sport_key devuelve 404 sistemáticamente, no de forma temporal.
_THE_ODDS_API_NO_COVERAGE: frozenset[str] = frozenset({
    "basketball_spain_acb",  # ACB — no disponible en The Odds API, 404 permanente verificado
})


def _mark_the_odds_api_exhausted() -> None:
    """Latchea el flag de cuota agotada y registra el instante (para el auto-reset por TTL/mes)."""
    global _THE_ODDS_API_EXHAUSTED, _THE_ODDS_API_EXHAUSTED_AT
    _THE_ODDS_API_EXHAUSTED = True
    _THE_ODDS_API_EXHAUSTED_AT = datetime.now(timezone.utc)


def _the_odds_api_blocked() -> bool:
    """
    True si The Odds API sigue marcada como agotada y no toca reintentar todavía.

    Auto-reset: pasado _THE_ODDS_API_RETRY_TTL, si la cuota mensual (Firestore, cuya clave
    the_odds_api_monthly_YYYY-MM rota el día 1 de cada mes) vuelve a estar disponible, limpia
    el flag y permite reintentar. Arregla el bug por el que el flag en memoria se quedaba
    latcheado entre meses y mataba The Odds API hasta el siguiente redeploy.
    """
    global _THE_ODDS_API_EXHAUSTED, _THE_ODDS_API_EXHAUSTED_AT
    if not _THE_ODDS_API_EXHAUSTED:
        return False
    if _THE_ODDS_API_EXHAUSTED_AT is not None:
        elapsed = datetime.now(timezone.utc) - _THE_ODDS_API_EXHAUSTED_AT
        if elapsed >= _THE_ODDS_API_RETRY_TTL and quota.can_call_monthly("the_odds_api"):
            logger.info(
                "The Odds API: flag de cuota agotada limpiado (TTL %s + cuota mensual disponible) — reintentando",
                _THE_ODDS_API_RETRY_TTL,
            )
            _THE_ODDS_API_EXHAUSTED = False
            _THE_ODDS_API_EXHAUSTED_AT = None
            return False
    return True

# Timeout para llamadas HTTP a API externa
_HTTP_TIMEOUT = 15.0

# Cache de thresholds por liga desde Firestore model_weights/backtest_thresholds.
# TTL 6h — se recarga automáticamente cuando el backtest actualiza Firestore.
# Las claves del doc son league names ("Premier League"), se mapean a codes ("PL").
_BACKTEST_THRESHOLDS_CACHE: dict[str, float] = {}
_BACKTEST_THRESHOLDS_LOADED_AT: datetime | None = None
_BACKTEST_THRESHOLDS_TTL = timedelta(hours=6)
_LEAGUE_NAME_TO_CODE: dict[str, str] = {
    "Premier League": "PL",
    "La Liga":        "PD",
    "Bundesliga":     "BL1",
    "Serie A":        "SA",
    "Ligue 1":        "FL1",
}


def merge_backtest_thresholds(base: dict[str, float], doc: dict | None) -> dict[str, float]:
    """Mínimo de EV h2h por liga: max(config, Firestore). El backtest de backtest_engine solo
    puede SUBIR el mínimo de la config, nunca bajarlo (19-nov-2026: con 0 apuestas recomendaba
    0,08 y pisaba el 0,096 de SA/BL1/FL1; así pasó la señal de Sassuolo con EV 0,085)."""
    merged = dict(base)
    for league_name, markets in (doc or {}).items():
        code = _LEAGUE_NAME_TO_CODE.get(league_name)
        if not code or not isinstance(markets, dict) or markets.get("h2h") is None:
            continue
        try:
            thr = float(markets["h2h"])
        except (TypeError, ValueError):
            continue
        merged[code] = max(thr, float(base.get(code, SPORTS_MIN_EDGE)))
    return merged


def _load_backtest_thresholds() -> dict[str, float]:
    """
    Lee model_weights/backtest_thresholds de Firestore (TTL 6h).
    Mapea league names → league codes. Fusión max(LEAGUE_MIN_EDGE, Firestore h2h).
    Si Firestore no tiene datos aún → devuelve LEAGUE_MIN_EDGE directamente.
    """
    global _BACKTEST_THRESHOLDS_CACHE, _BACKTEST_THRESHOLDS_LOADED_AT
    now = datetime.now(timezone.utc)
    if (
        _BACKTEST_THRESHOLDS_LOADED_AT is not None
        and (now - _BACKTEST_THRESHOLDS_LOADED_AT) < _BACKTEST_THRESHOLDS_TTL
        and _BACKTEST_THRESHOLDS_CACHE
    ):
        return _BACKTEST_THRESHOLDS_CACHE
    try:
        doc = col("model_weights").document("backtest_thresholds").get()
        merged = merge_backtest_thresholds(LEAGUE_MIN_EDGE, doc.to_dict() if doc.exists else None)
        if doc.exists:
            logger.info(
                "_load_backtest_thresholds: cargados desde Firestore — %s",
                {k: v for k, v in merged.items() if k in _LEAGUE_NAME_TO_CODE.values()},
            )
        _BACKTEST_THRESHOLDS_CACHE = merged
        _BACKTEST_THRESHOLDS_LOADED_AT = now
    except Exception as _bt_err:
        logger.warning("_load_backtest_thresholds: error Firestore — usando LEAGUE_MIN_EDGE: %s", _bt_err)
        _BACKTEST_THRESHOLDS_CACHE = dict(LEAGUE_MIN_EDGE)
        _BACKTEST_THRESHOLDS_LOADED_AT = now
    return _BACKTEST_THRESHOLDS_CACHE


def _has_upcoming_matches_for_league(league_code: str, within_hours: int) -> bool:
    """
    True si hay partidos SCHEDULED/TIMED para esta liga en las próximas `within_hours` horas.
    Fail-open: si Firestore falla devuelve True para no bloquear la llamada.
    """
    try:
        from google.cloud.firestore_v1.base_query import FieldFilter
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
        logger.warning(
            "_has_upcoming_matches_for_league(%s): error Firestore — fail-closed (protegiendo cuota)",
            league_code,
        )
        return False


_WEIGHTS_DOC_CACHE: dict = {}          # {"ts": monotonic, "data": dict | None}
_WEIGHTS_DOC_TTL = 600                 # 10 min: los pesos solo cambian con el aprendizaje de las 02:00


def _current_weights_doc() -> dict | None:
    """model_weights/current con caché en memoria de _WEIGHTS_DOC_TTL (11-dic, Firestore a cuota gratis:
    load_weights y _get_weights_version lo leían por cada partido, ~190 lecturas por pasada de analyze).
    None si no existe. Lanza si Firestore falla (los llamadores ya lo capturan); un fallo no se guarda."""
    now = _time_mod.monotonic()
    hit = _WEIGHTS_DOC_CACHE.get("ts")
    if hit is not None and now - hit < _WEIGHTS_DOC_TTL:
        return _WEIGHTS_DOC_CACHE["data"]
    doc = col("model_weights").document("current").get()
    data = doc.to_dict() if doc.exists else None
    _WEIGHTS_DOC_CACHE.update(ts=now, data=data)
    return data


def load_weights() -> dict:
    """
    Lee doc 'current' de Firestore model_weights (con caché de 10 min).
    Si no existe, usa DEFAULT_WEIGHTS de config.py.
    """
    try:
        data = _current_weights_doc()
        if data is not None:
            weights = data.get("weights", {})
            # Verificar que tiene las cuatro claves necesarias
            if all(k in weights for k in DEFAULT_WEIGHTS):
                return dict(weights)
            logger.warning("load_weights: pesos incompletos en Firestore — usando DEFAULT_WEIGHTS")
    except Exception:
        logger.error("load_weights: error leyendo Firestore — usando DEFAULT_WEIGHTS", exc_info=True)
    return dict(DEFAULT_WEIGHTS)


def ensemble_probability(enriched_match: dict, weights: dict, team: str = "home") -> dict:
    """
    Combina senales estadisticas con pesos del modelo.
    team: "home" analiza victoria local | "away" analiza victoria visitante.

    Senales base:
      poisson = poisson_home/away_win  (o 0.5 si None — no-football)
      elo     = elo_home_win_prob      — SOLO si elo_sufficient=True
      form    = 0.5 + 0.6*(form_score/100 - 0.5)  — calibrado: regresion hacia 0.5
      h2h     = (h2h_advantage + 1) / 2  — SOLO si h2h_sufficient=True

    Señales excluidas cuando no hay datos reales (patrón uniforme):
      - ELO excluido si ambos equipos tienen ELO=DEFAULT_ELO (1500): nunca actualizado,
        infla probabilidades de visitantes débiles contra equipos de élite.
      - H2H excluido si h2h_sufficient=False: lista de partidos directos vacía.
      En ambos casos los pesos se renormalizan sobre las señales activas.

    final_prob = sum(signal * norm_weight) sobre senales activas
    confidence = max(0.0, 1 - std(senales activas))

    Devuelve {"prob", "confidence", "signals", "elo_sufficient", "h2h_used"}
    """
    poisson_home = enriched_match.get("poisson_home_win")
    poisson_away = enriched_match.get("poisson_away_win")
    elo_home = enriched_match.get("elo_home_win_prob")
    home_form = enriched_match.get("home_form_score", 50.0)
    away_form = enriched_match.get("away_form_score", 50.0)
    h2h_adv = enriched_match.get("h2h_advantage", 0.0)
    h2h_sufficient = enriched_match.get("h2h_sufficient", True)

    # ELO solo aporta información real si al menos uno difiere del default
    home_elo_val = enriched_match.get("home_elo")
    away_elo_val = enriched_match.get("away_elo")
    elo_sufficient = not (
        home_elo_val is not None
        and away_elo_val is not None
        and abs(float(home_elo_val) - DEFAULT_ELO) < 1.0
        and abs(float(away_elo_val) - DEFAULT_ELO) < 1.0
    )

    # Fallback neutral para deportes sin modelo Poisson/ELO
    poisson_home_s = float(poisson_home) if poisson_home is not None else 0.5
    poisson_away_s = float(poisson_away) if poisson_away is not None else 0.5
    elo_home_s = float(elo_home) if elo_home is not None else 0.5

    # Form: regresion hacia 0.5 para evitar sobreconfianza — win-rate reciente sin ajuste
    # de calidad de rival infla EV. Factor 0.6: form=80 → 0.68 (era 0.80), form=20 → 0.32.
    _FORM_SHRINK = 0.6
    form_home_cal = 0.5 + _FORM_SHRINK * (float(home_form) / 100.0 - 0.5)
    form_away_cal = 0.5 + _FORM_SHRINK * (float(away_form) / 100.0 - 0.5)

    # form_score == 0 = sin historial reciente (típico en selecciones sin partidos
    # registrados): es AUSENCIA de dato, no una señal pesimista. Excluirla del ensemble
    # igual que se excluye el ELO default — si entra como 0.20 infla la dispersión y hunde
    # la confianza artificialmente (1-std). General a todas las ligas: en domésticas el
    # form==0.0 exacto casi nunca ocurre, así que no las afecta.
    home_form_sufficient = float(home_form) != 0.0
    away_form_sufficient = float(away_form) != 0.0

    if team == "home":
        signals = {"poisson": poisson_home_s}
        if home_form_sufficient:
            signals["form"] = form_home_cal
        if elo_sufficient:
            signals["elo"] = elo_home_s
        if h2h_sufficient:
            signals["h2h"] = (float(h2h_adv) + 1.0) / 2.0
    else:  # away
        signals = {"poisson": poisson_away_s}
        if away_form_sufficient:
            signals["form"] = form_away_cal
        if elo_sufficient:
            signals["elo"] = 1.0 - elo_home_s
        if h2h_sufficient:
            signals["h2h"] = 1.0 - (float(h2h_adv) + 1.0) / 2.0

    # Clampear todas las senales al rango [0.0, 1.0]
    signals = {k: max(0.0, min(1.0, v)) for k, v in signals.items()}

    # Renormalizar pesos sobre señales activas (ELO y/o H2H pueden estar ausentes)
    raw_weights = {k: weights.get(k, 0.25) for k in signals}

    # FORM_ELO_CONFLICT: cuando form y ELO divergen >0.40, reducir peso de form al 30%.
    # Form reciente inflada por victorias contra rivales débiles no debe generar señales
    # contra rivales fuertes — ELO es más robusto porque refleja calidad real del equipo.
    _FORM_ELO_CONFLICT_THRESHOLD = 0.40
    if "elo" in signals and "form" in signals:
        _form_elo_diff = abs(signals["form"] - signals["elo"])
        if _form_elo_diff > _FORM_ELO_CONFLICT_THRESHOLD:
            raw_weights["form"] = raw_weights.get("form", 0.25) * 0.30
            logger.debug(
                "ensemble_probability: FORM_ELO_CONFLICT form=%.3f elo=%.3f diff=%.3f "
                "→ peso form reducido 70%% (team=%s)",
                signals["form"], signals["elo"], _form_elo_diff, team,
            )
    total_w = sum(raw_weights.values())
    norm_weights = (
        {k: v / total_w for k, v in raw_weights.items()}
        if total_w > 0
        else {k: 1.0 / len(signals) for k in signals}
    )

    # Probabilidad final ponderada con pesos normalizados
    final_prob = sum(signals[k] * norm_weights[k] for k in signals)
    final_prob = max(0.0, min(1.0, final_prob))

    # Confianza: mayor dispersion de senales → menor confianza
    confidence = max(0.0, 1.0 - float(np.std(list(signals.values()))))

    return {
        "prob": round(final_prob, 4),
        "confidence": round(confidence, 4),
        "signals": {k: round(v, 4) for k, v in signals.items()},
        "elo_sufficient": elo_sufficient,
        "h2h_used": h2h_sufficient,
    }


async def fetch_bookmaker_odds(
    match_id: str,
    home_team: str = "",
    away_team: str = "",
    league: str = "",
) -> dict | None:
    """
    Obtiene cuotas 1X2 para un partido. Orden de prioridad:
    1. Cache Firestore (TTL 4h) — evita llamadas redundantes
    2. The Odds API (fuente primaria — free tier incluye cuotas reales)
    2b. OddsPapi v1 fallback — usa caché ya cargada en el pre-fetch, lookup en memoria
    Devuelve {bookmaker, home_odds, draw_odds, away_odds, opening_home_odds} o None.
    """
    # DIAG: si este log no aparece → generate_signal() sale antes de llegar aquí (Poisson guard)
    logger.warning("DIAG_FBO: iniciando fetch para match_id=%s league=%s", match_id, league)
    now = datetime.now(timezone.utc)
    cache_ttl = timedelta(hours=24)

    # --- 1. Verificar cache ---
    try:
        doc = col("odds_cache").document(match_id).get()
        if doc.exists:
            data = doc.to_dict()
            fetched_at = data.get("fetched_at")
            if fetched_at and hasattr(fetched_at, "tzinfo") and fetched_at.tzinfo is None:
                fetched_at = fetched_at.replace(tzinfo=timezone.utc)
            _cached_ver = int(data.get("parser_version") or 1)
            if _cached_ver != _ODDS_CACHE_PARSER_VERSION:
                logger.info(
                    "fetch_bookmaker_odds(%s): cache Firestore IGNORADA — parser_version=%d "
                    "!= %d (se re-normaliza)",
                    match_id, _cached_ver, _ODDS_CACHE_PARSER_VERSION,
                )
            elif fetched_at and (now - fetched_at) < cache_ttl:
                cached_result = {
                    "bookmaker": data.get("bookmaker", "bet365"),
                    "home_odds": float(data.get("home_odds", 2.0)),
                    "draw_odds": float(data.get("draw_odds", 3.2)),
                    "away_odds": float(data.get("away_odds", 3.5)),
                    "opening_home_odds": float(data.get("opening_home_odds", data.get("home_odds", 2.0))),
                }
                # Restaurar source y all_markets para que EXTRA_MARKETS genere AH/BTTS
                if data.get("source"):
                    cached_result["source"] = data["source"]
                _am = _fresh_cached_all_markets(data, now, cache_ttl)
                if _am:
                    cached_result["all_markets"] = _am
                    logger.info(
                        "fetch_bookmaker_odds(%s): cache Firestore HIT source=%s all_markets_keys=%s",
                        match_id, data.get("source", "?"), list(_am.keys()),
                    )
                elif data.get("all_markets"):
                    logger.info(
                        "fetch_bookmaker_odds(%s): cache Firestore — all_markets caducados "
                        "(all_markets_fetched_at=%s), se ignoran",
                        match_id, data.get("all_markets_fetched_at"),
                    )
                return cached_result
    except Exception:
        logger.error("fetch_bookmaker_odds(%s): error leyendo odds_cache", match_id, exc_info=True)

    # --- 2. odds-api.io (fuente PRIMARIA — 5000 req/h, >72k/mes) ---
    if home_team and away_team:
        try:
            from shared.config import ODDSAPIIO_KEY as _ODDSAPIIO_KEY
            if _ODDSAPIIO_KEY:
                oaio = await _fetch_oddsapiio(match_id, home_team, away_team, league, now)
                if oaio:
                    result = {**oaio, "source": "oddsapiio"}
                    # Persistir en odds_cache con source+all_markets para que cache hits
                    # también generen AH/BTTS en runs posteriores (fix mercados alternativos)
                    await _save_odds_cache(match_id, result, now)
                    return result
        except Exception:
            logger.error("fetch_bookmaker_odds(%s): error en odds-api.io", match_id, exc_info=True)

    # --- 3. The Odds API (secundaria — 500/mes) ---
    if ODDS_API_KEY and home_team and away_team and league in _ODDS_SPORT_MAP:
        odds_result = await _fetch_the_odds_api(match_id, home_team, away_team, league, now)
        if odds_result:
            return {**odds_result, "source": "theoddsapi"}

    # --- 4. OddsPapi (terciaria — 250/mes, cuando quota activa) ---
    if home_team and away_team:
        try:
            from analyzers.football_markets import get_oddspapi_h2h_odds, _ODDSPAPI_LEAGUE_MAP as _op_map
            if league in _op_map:
                op_result = await get_oddspapi_h2h_odds(league, home_team, away_team)
                if op_result:
                    await _save_odds_cache(match_id, {**op_result, "source": op_result.get("source") or "oddspapi"}, now)
                    logger.info("fetch_bookmaker_odds(%s): OddsPapi h2h — %s @ home=%.2f away=%.2f",
                                match_id, op_result.get("bookmaker", "oddspapi"),
                                op_result.get("home_odds", 0), op_result.get("away_odds", 0))
                    return op_result
        except Exception:
            logger.error("fetch_bookmaker_odds(%s): error en OddsPapi fallback", match_id, exc_info=True)

    # --- 5. Optic Odds (cuaternaria — 1000/mes, fallback cuando todo lo anterior falla) ---
    if home_team and away_team:
        try:
            from shared.config import OPTIC_ODDS_KEY as _OPTIC_KEY
            if _OPTIC_KEY:
                optic = await _fetch_opticodds(match_id, home_team, away_team, league, now)
                if optic:
                    await _save_odds_cache(match_id, {**optic, "source": "opticodds"}, now)
                    logger.info("fetch_bookmaker_odds(%s): opticodds — %s @ home=%.2f away=%.2f",
                                match_id, optic.get("bookmaker", "opticodds"),
                                optic.get("home_odds", 0), optic.get("away_odds", 0))
                    return {**optic, "source": "opticodds"}
        except Exception:
            logger.error("fetch_bookmaker_odds(%s): error en opticodds fallback", match_id, exc_info=True)

    # RapidAPI /odds no está disponible en el plan free de API-Football (siempre 403).
    # apifootball_odds.py cubre BTTS/AH/DC via /v3/odds en generate_football_extra_signals.
    logger.debug("fetch_bookmaker_odds(%s): sin cuotas h2h disponibles", match_id)
    return None


_GENERIC_WORDS = {"fc", "cf", "ac", "sc", "ss", "ca", "cd", "ud", "sd", "rc", "rcd",
                  "afc", "fk", "sk", "bv", "sv", "vfb", "fsv", "tsg", "rb", "us",
                  "ad", "de", "futbol", "football", "balompie", "club", "sports"}


def _normalize_team(name: str) -> str:
    """Minusculas, sin acentos, sin prefijos/sufijos genericos."""
    import re, unicodedata
    # Eliminar acentos (é→e, ü→u, etc.) antes de filtrar caracteres
    n = unicodedata.normalize("NFD", name.lower().strip())
    n = n.encode("ascii", "ignore").decode()
    n = re.sub(r"[^a-z0-9 ]", "", n)
    words = [w for w in n.split() if w not in _GENERIC_WORDS]
    return " ".join(words)


# Aliases de selecciones nacionales con nombres divergentes entre fuentes
_COUNTRY_ALIASES: dict[str, str] = {
    "turkiye": "turkey",
    "ivory coast": "cote divoire",
    "cote divoire": "ivory coast",
    "czechia": "czech republic",
    "czech republic": "czechia",
    "cape verde": "cabo verde",
    "cabo verde": "cape verde",
    "north macedonia": "macedonia",
    "macedonia": "north macedonia",
    "bosnia herzegovina": "bosnia",
    "bosniaherzegovina": "bosnia",
    "north korea": "korea dpr",
    "korea dpr": "north korea",
    "south korea": "korea republic",
    "korea republic": "south korea",
    "dr congo": "congo",
    "usa": "united states",
    "united states": "usa",
}


def _teams_match(our_name: str, api_name: str) -> bool:
    """
    True si los nombres de equipo son el mismo club o selección.
    Estrategias en orden:
    1. Coincidencia exacta tras normalizar
    2. Alias de selecciones nacionales (Turkey/Turkiye, etc.)
    3. Uno contiene al otro (min 5 chars)
    4. Primera palabra significativa coincide en ambos (cubre Athletic Club / Athletic Bilbao)
    """
    a = _normalize_team(our_name)
    b = _normalize_team(api_name)
    if not a or not b:
        return False
    if a == b:
        return True
    # Mismos tokens en distinto orden: "dr congo" vs "congo dr", "korea south" vs
    # "south korea". Las fuentes de cuotas (odds-api.io) a veces invierten el orden de
    # las palabras de la selección. Comparar como conjunto de palabras lo resuelve sin
    # depender de un alias por cada permutación. Igualdad estricta de sets → 0 falsos
    # positivos (dos equipos distintos no comparten exactamente el mismo conjunto de palabras).
    _ta, _tb = set(a.split()), set(b.split())
    if len(_ta) > 1 and _ta == _tb:
        return True
    # Alias de selecciones nacionales (nombres divergentes entre football-data.org y odds-api.io)
    if _COUNTRY_ALIASES.get(a) == b or _COUNTRY_ALIASES.get(b) == a:
        return True
    if len(a) >= 5 and a in b:
        return True
    if len(b) >= 5 and b in a:
        return True
    # Comparar primera palabra significativa (min 4 chars)
    first_a = a.split()[0] if a.split() else ""
    first_b = b.split()[0] if b.split() else ""
    if len(first_a) >= 4 and len(first_b) >= 4 and first_a == first_b:
        return True
    return False


async def _fetch_oddsapiio(
    match_id: str, home_team: str, away_team: str, league: str, now: datetime
) -> dict | None:
    """
    Obtiene cuotas de odds-api.io (fuente primaria).
    Usa el cliente odds_apiio_client que cachea por liga TTL 4h.
    Normaliza la respuesta al mismo formato que The Odds API.
    """
    # Verificar caché en memoria (evita re-llamar al cliente entre partidos de la misma liga)
    cached = _ODDSAPIIO_CACHE.get(league)
    if cached is not None:
        fetched_at, events, is_err = cached
        ttl = _ODDSAPIIO_CACHE_ERR_TTL if is_err else _ODDSAPIIO_CACHE_TTL
        if (now - fetched_at) < ttl:
            age_min = int((now - fetched_at).total_seconds() / 60)
            logger.info(
                "DIAG_VBE_CACHE_HIT: _ODDSAPIIO_CACHE[%s] → %d eventos age=%dmin err=%s",
                league, len(events), age_min, is_err,
            )
            return _search_oddsapiio_event(events, home_team, away_team, match_id)

    logger.warning("DIAG_VBE_CACHE_MISS: _ODDSAPIIO_CACHE[%s] miss → llamando get_league_odds", league)

    try:
        from collectors.odds_apiio_client import get_league_odds
        events = await get_league_odds(league)
        # Siempre cachear: eventos reales → TTL 24h; vacío/error (429) → TTL 30min
        _ODDSAPIIO_CACHE[league] = (now, events, not bool(events))
    except Exception:
        logger.error("_fetch_oddsapiio(%s): error llamando cliente", match_id, exc_info=True)
        _ODDSAPIIO_CACHE[league] = (now, [], True)
        return None

    return _search_oddsapiio_event(events, home_team, away_team, match_id)


def _search_oddsapiio_event(events: list, home_team: str, away_team: str, match_id: str) -> dict | None:
    """Busca el partido en la lista de eventos de odds-api.io y extrae cuotas h2h + all_markets."""
    for ev in events:
        api_home = ev.get("home_team", "")
        api_away = ev.get("away_team", "")
        if not (_teams_match(home_team, api_home) and _teams_match(away_team, api_away)):
            continue
        result = _parse_the_odds_event(ev)
        if result:
            ev_markets = ev.get("markets", {})
            if ev_markets:
                result["all_markets"] = ev_markets
            logger.info(
                "fetch_bookmaker_odds(%s): odds-api.io — %s @ home=%.2f draw=%.2f away=%.2f markets=%s",
                match_id, result["bookmaker"],
                result["home_odds"], result["draw_odds"], result["away_odds"],
                list(ev_markets.keys()) if ev_markets else [],
            )
            return result
    if events:
        sample = [f"{_normalize_team(e.get('home_team','?'))} vs {_normalize_team(e.get('away_team','?'))}"
                  for e in events[:5]]
        logger.info(
            "fetch_bookmaker_odds(%s): odds-api.io — partido no encontrado (%s vs %s) en %d eventos | "
            "muestra normalizados: %s",
            match_id, _normalize_team(home_team), _normalize_team(away_team), len(events), sample,
        )
    return None


async def _fetch_opticodds(
    match_id: str, home_team: str, away_team: str, league: str, now: datetime
) -> dict | None:
    """
    Obtiene cuotas de optic-odds.io (fallback cuaternario — 1000 req/mes).
    Mismo patrón que _fetch_oddsapiio: caché en memoria por liga TTL 4h.
    Reutiliza _search_oddsapiio_event porque el formato normalizado es idéntico.
    """
    cached = _OPTICODDS_CACHE.get(league)
    if cached is not None:
        fetched_at, events = cached
        if (now - fetched_at) < _OPTICODDS_CACHE_TTL:
            return _search_oddsapiio_event(events, home_team, away_team, match_id)

    try:
        from collectors.opticodds_client import get_league_odds as _optic_get
        events = await _optic_get(league)
        if events:
            _OPTICODDS_CACHE[league] = (now, events)
    except Exception:
        logger.error("_fetch_opticodds(%s): error llamando cliente", match_id, exc_info=True)
        return None

    return _search_oddsapiio_event(events, home_team, away_team, match_id)


async def _fetch_the_odds_api(
    match_id: str, home_team: str, away_team: str, league: str, now: datetime
) -> dict | None:
    """
    Obtiene cuotas de The Odds API para un partido.
    Cache en memoria por liga (TTL 1h): un run con N fixtures de la misma liga
    hace 1 sola llamada HTTP en vez de N.
    """
    sport_key = _ODDS_SPORT_MAP[league]

    # Guard: skip si no hay partidos en las próximas 48h (ahorra quota)
    cached = _LEAGUE_ODDS_CACHE.get(sport_key)
    cache_fresh = cached is not None and (now - cached[0]) < _LEAGUE_CACHE_TTL
    if not cache_fresh and not _has_upcoming_matches_for_league(league, within_hours=48):
        logger.info("_fetch_the_odds_api: %s — sin partidos en 48h, skip", league)
        return None

    # --- Cache en memoria por liga ---
    events = await _get_league_events(sport_key, match_id, now)
    if events is None:
        return None

    # Buscar el evento que coincida con home_team y away_team
    for event in events:
        api_home = event.get("home_team", "")
        api_away = event.get("away_team", "")
        if _teams_match(home_team, api_home) and _teams_match(away_team, api_away):
            odds_result = _parse_the_odds_event(event)
            if odds_result:
                logger.info(
                    "fetch_bookmaker_odds(%s): The Odds API — %s @ home=%.2f draw=%.2f away=%.2f",
                    match_id, odds_result["bookmaker"],
                    odds_result["home_odds"], odds_result["draw_odds"], odds_result["away_odds"],
                )
                await _save_odds_cache(match_id, {**odds_result, "source": "theoddsapi"}, now)
                return odds_result

    # Logging detallado para diagnosticar por qué no matchea.
    # Muestra los nombres normalizados que buscábamos y los primeros 5 eventos del caché.
    h_norm = _normalize_team(home_team)
    a_norm = _normalize_team(away_team)
    sample = [
        f"{_normalize_team(ev.get('home_team','?'))} vs {_normalize_team(ev.get('away_team','?'))}"
        for ev in events[:5]
    ]
    logger.info(
        "fetch_bookmaker_odds(%s): The Odds API — no encontrado | "
        "buscando: '%s' vs '%s' | caché %d eventos | muestra: %s",
        match_id, h_norm, a_norm, len(events), sample,
    )
    return None


async def _get_league_events(sport_key: str, match_id: str, now: datetime) -> list | None:
    """
    Devuelve todos los eventos de una liga. Orden de precedencia:
    1. Cache en memoria (rápido, sin I/O) — TTL 8h
    2. Cache en Firestore (persiste entre reinicios Cloud Run) — TTL 8h
    3. The Odds API (HTTP) — solo si cuota disponible y ambos caches expirados
    Devuelve None si no hay cache Y la cuota está agotada.
    El flag de cuota agotada se gestiona vía _the_odds_api_blocked()/_mark_the_odds_api_exhausted().
    """
    # --- 0. Blocklist permanente (sin HTTP, sin cache, O(1)) ---
    if sport_key in _THE_ODDS_API_NO_COVERAGE:
        logger.debug("_get_league_events: %s — sin cobertura en The Odds API (blocklist)", sport_key)
        return []

    # --- 1. Cache en memoria ---
    cached = _LEAGUE_ODDS_CACHE.get(sport_key)
    if cached is not None:
        fetched_at, events = cached
        if (now - fetched_at) < _LEAGUE_CACHE_TTL:
            # INFO solo en el primer partido de cada liga (no spam por cada uno)
            if match_id == "prefetch" or not events:
                logger.info("The Odds API: caché memoria '%s' — %d eventos", sport_key, len(events))
            else:
                logger.debug("The Odds API: caché memoria '%s' vigente (%d eventos)", sport_key, len(events))
            return events

    # --- 2. Cache en Firestore (sobrevive reinicios Cloud Run) ---
    try:
        fs_doc = col("league_odds_cache").document(sport_key + "_v4").get()
        if fs_doc.exists:
            fs_data = fs_doc.to_dict()
            fs_fetched = fs_data.get("fetched_at")
            if fs_fetched:
                if hasattr(fs_fetched, "tzinfo") and fs_fetched.tzinfo is None:
                    fs_fetched = fs_fetched.replace(tzinfo=timezone.utc)
                if (now - fs_fetched) < _LEAGUE_CACHE_TTL:
                    events = fs_data.get("events", [])
                    # No cargar en memoria si está vacío — mejor no contaminar la RAM
                    if events:
                        _LEAGUE_ODDS_CACHE[sport_key] = (fs_fetched, events)
                        age_min = round((now - fs_fetched).total_seconds() / 60)
                        logger.info("The Odds API: caché Firestore '%s' — %d eventos (edad %d min)",
                                    sport_key, len(events), age_min)
                        return events
                    # Firestore vacío → caer al HTTP call (no cargar 0 en RAM)
    except Exception:
        logger.warning("fetch_bookmaker_odds(%s): error leyendo cache Firestore para '%s'", match_id, sport_key, exc_info=True)

    # --- 3. The Odds API (solo si quota disponible) ---
    # Mutex: evita race condition donde N coroutines concurrentes todas pasan can_call=True
    # y todas hacen HTTP request antes de que ninguna llame track_call.
    if _the_odds_api_blocked():
        return None

    async with _THE_ODDS_API_LOCK:
        # Re-check dentro del lock (otro coroutine pudo haberlo agotado mientras esperábamos)
        if _the_odds_api_blocked():
            return None

        # Re-check cache (podría haber sido actualizado por otro coroutine)
        cached = _LEAGUE_ODDS_CACHE.get(sport_key)
        if cached is not None:
            fetched_at, events = cached
            if (now - fetched_at) < _LEAGUE_CACHE_TTL:
                return events

        # Verificar cuota mensual (The Odds API es 500/mes, no diaria)
        if not quota.can_call_monthly("the_odds_api"):
            logger.warning("fetch_bookmaker_odds(%s): The Odds API — cuota mensual agotada", match_id)
            _mark_the_odds_api_exhausted()
            return None

        url = f"{_THE_ODDS_API_BASE}/{sport_key}/odds"
        try:
            # FIX A (consumo): The Odds API cobra CRÉDITOS = markets × regiones. Pedir
            # h2h,spreads,totals,btts (4) × eu = 4 créditos/llamada agotaba los 500/mes.
            # The Odds API aquí es SECUNDARIA (fallback tras odds-api.io); su único trabajo
            # es el h2h de respaldo. BTTS/AH/totals/córners vienen de odds-api.io all_markets
            # (_generate_oddsapiio_extra_signals). Por eso pedimos solo h2h = 1 crédito.
            markets_param = "h2h"
            async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
                resp = await client.get(url, params={
                    "apiKey": ODDS_API_KEY,
                    "regions": "eu",
                    "markets": markets_param,
                    "oddsFormat": "decimal",
                })

            if resp.status_code == 401:
                logger.warning("fetch_bookmaker_odds(%s): The Odds API — clave invalida (401)", match_id)
                _mark_the_odds_api_exhausted()
                # Marcar también en el quota manager para que all_monthly_exhausted() lo refleje
                quota.track_monthly("the_odds_api", remaining=0)
                return None
            if resp.status_code == 404:
                # 404 temporal = liga sin partidos hoy (p.ej. lunes). Reintento en 4h.
                # 404 permanente = sport_key no existe → añadir a _THE_ODDS_API_NO_COVERAGE.
                logger.info("fetch_bookmaker_odds(%s): The Odds API — %s sin eventos (404), cache 4h", match_id, sport_key)
                _LEAGUE_ODDS_CACHE[sport_key] = (now - (_LEAGUE_CACHE_TTL - timedelta(hours=4)), [])
                return []
            if resp.status_code == 422:
                # 422 = mercado no disponible en este plan. NO es cuota agotada (eso sería 429).
                # Caché vacío con TTL 30 min para reintentar tras deploy de fix de markets.
                logger.warning("fetch_bookmaker_odds(%s): The Odds API — liga %s 422 (plan/markets) — retry en 30 min", match_id, sport_key)
                _LEAGUE_ODDS_CACHE[sport_key] = (now - (_LEAGUE_CACHE_TTL - timedelta(minutes=30)), [])
                return []
            if resp.status_code == 429:
                # 429 = cuota real agotada → bloquear todas las ligas
                _mark_the_odds_api_exhausted()
                # Sincronizar con el quota manager: sin esto el contador Firestore no refleja
                # el agotamiento real (el header x-requests-remaining no llega en un 429) y
                # can_call_monthly seguiría diciendo "disponible", provocando reintentos HTTP
                # inútiles cada vez que el TTL de _the_odds_api_blocked() vence dentro del mes.
                quota.track_monthly("the_odds_api", remaining=0)
                logger.warning("fetch_bookmaker_odds(%s): The Odds API — cuota agotada (429)", match_id)
                return None
            if resp.status_code != 200:
                logger.warning("fetch_bookmaker_odds(%s): The Odds API respondio %d para %s", match_id, resp.status_code, sport_key)
                return None

            events = resp.json()
            remaining = resp.headers.get("x-requests-remaining")
            # Coste real = markets × regiones (regions="eu" = 1). Con remaining del header,
            # ese es la fuente de verdad; cost solo alimenta el contador interno.
            _credits = len(markets_param.split(",")) * 1
            quota.track_monthly("the_odds_api", remaining=remaining, cost=_credits)  # límite mensual en créditos
            logger.info("The Odds API: '%s' — %d eventos cargados, %s requests restantes",
                        sport_key, len(events), remaining or "?")

            # Actualizar cache en memoria y en Firestore
            # Si la respuesta es vacía, usar TTL corto (1h) para reintentar pronto
            _cache_ts = now if events else (now - (_LEAGUE_CACHE_TTL - timedelta(hours=1)))
            _LEAGUE_ODDS_CACHE[sport_key] = (_cache_ts, events)
            if events:  # no sobreescribir con lista vacía — envenenarías la caché 24h
                try:
                    col("league_odds_cache").document(sport_key + "_v4").set({
                        "sport_key": sport_key,
                        "fetched_at": now,
                        "events": events,
                    })
                except Exception:
                    logger.warning("fetch_bookmaker_odds(%s): error guardando cache Firestore para '%s'", match_id, sport_key, exc_info=True)

            return events

        except Exception:
            logger.error("fetch_bookmaker_odds(%s): error llamando The Odds API", match_id, exc_info=True)
            return None


def _parse_the_odds_event(event: dict) -> dict | None:
    """Extrae cuotas h2h de un evento de The Odds API."""
    try:
        bookmakers = event.get("bookmakers", [])
        if not bookmakers:
            return None

        home_team = event.get("home_team", "")

        for bk in bookmakers:
            for market in bk.get("markets", []):
                if market.get("key") != "h2h":
                    continue
                home_odds = draw_odds = away_odds = None
                for outcome in market.get("outcomes", []):
                    name = outcome.get("name", "")
                    price = float(outcome.get("price", 0))
                    if name == home_team:
                        home_odds = price
                    elif name == "Draw":
                        draw_odds = price
                    else:
                        away_odds = price
                if home_odds and away_odds:
                    return {
                        "bookmaker": bk.get("key", "bet365"),
                        "home_odds": home_odds,
                        "draw_odds": draw_odds or 3.2,
                        "away_odds": away_odds,
                        "opening_home_odds": home_odds,
                    }
        return None
    except Exception:
        logger.error("_parse_the_odds_event: error", exc_info=True)
        return None


def _parse_totals_event(event: dict, line: float = _FOOTBALL_TOTALS_LINE) -> dict | None:
    """Extrae cuotas over/under para una línea específica de un evento de The Odds API."""
    try:
        bookmakers = event.get("bookmakers", [])
        if not bookmakers:
            return None
        for bk in bookmakers:
            for market in bk.get("markets", []):
                if market.get("key") != "totals":
                    continue
                over_odds = under_odds = None
                actual_line = line
                for outcome in market.get("outcomes", []):
                    name = outcome.get("name", "")
                    # The Odds API usa "point" para la línea en totals
                    pt = outcome.get("point") or outcome.get("description")
                    try:
                        pt_val = float(pt) if pt is not None else None
                    except (TypeError, ValueError):
                        pt_val = None
                    price = float(outcome.get("price", 0))
                    if pt_val is not None and abs(pt_val - line) < 0.26:
                        if name == "Over":
                            over_odds = price
                            actual_line = pt_val
                        elif name == "Under":
                            under_odds = price
                if over_odds and under_odds:
                    return {
                        "bookmaker": bk.get("key", "pinnacle"),
                        "line": actual_line,
                        "over_odds": over_odds,
                        "under_odds": under_odds,
                    }
        return None
    except Exception:
        logger.error("_parse_totals_event: error", exc_info=True)
        return None


def _calculate_totals_prob(enriched_match: dict, line: float = _FOOTBALL_TOTALS_LINE) -> dict | None:
    """
    Calcula P(over/under line goles) usando el modelo Poisson bivariado.
    Requiere home_xg y away_xg del enriquecedor (solo fútbol con modelo Poisson completo).
    """
    from scipy.stats import poisson as _poisson
    home_xg = enriched_match.get("home_xg")
    away_xg = enriched_match.get("away_xg")
    if home_xg is None or away_xg is None:
        return None
    try:
        expected_total = float(home_xg) + float(away_xg)
        if expected_total <= 0:
            return None
        floor_line = int(line)  # 2 para línea 2.5
        prob_under_or_equal = sum(_poisson.pmf(k, expected_total) for k in range(floor_line + 1))
        over_prob = max(0.0, min(1.0, 1.0 - prob_under_or_equal))
        under_prob = max(0.0, min(1.0, prob_under_or_equal))
        return {
            "over_prob": round(over_prob, 4),
            "under_prob": round(under_prob, 4),
            "expected_total": round(expected_total, 2),
            "line": line,
        }
    except Exception:
        logger.error("_calculate_totals_prob: error", exc_info=True)
        return None


def _calculate_btts_prob(enriched_match: dict) -> dict | None:
    """P(BTTS) = P(home≥1) × P(away≥1) usando Poisson independiente."""
    from scipy.stats import poisson as _poisson
    home_xg = enriched_match.get("home_xg")
    away_xg = enriched_match.get("away_xg")
    if home_xg is None or away_xg is None:
        return None
    try:
        lh = max(0.01, float(home_xg))
        la = max(0.01, float(away_xg))
        p_yes = (1.0 - float(_poisson.pmf(0, lh))) * (1.0 - float(_poisson.pmf(0, la)))
        p_yes = max(0.0, min(1.0, p_yes))
        return {"btts_prob": round(p_yes, 4), "no_btts_prob": round(1.0 - p_yes, 4)}
    except Exception:
        logger.error("_calculate_btts_prob: error", exc_info=True)
        return None


def _calculate_corners_prob(enriched_match: dict, line: float) -> dict | None:
    """
    Estimación Poisson de corners totales.
    Prioridad: stats reales Sofascore (avg_corners_for/against) → proxy xG.
    """
    from scipy.stats import poisson as _poisson
    try:
        h_cn_for = enriched_match.get("home_avg_corners_for")
        a_cn_for = enriched_match.get("away_avg_corners_for")
        h_cn_ag  = enriched_match.get("home_avg_corners_against")
        a_cn_ag  = enriched_match.get("away_avg_corners_against")

        if h_cn_for is not None and a_cn_for is not None:
            # Modelo ofensivo + defensivo promediados para robustez
            offensive = float(h_cn_for) + float(a_cn_for)
            if h_cn_ag is not None and a_cn_ag is not None:
                defensive = float(h_cn_ag) + float(a_cn_ag)
                expected_corners = (offensive + defensive) / 2.0
            else:
                expected_corners = offensive
        else:
            # Fallback: proxy xG
            home_xg = enriched_match.get("home_xg")
            away_xg = enriched_match.get("away_xg")
            if home_xg is None or away_xg is None:
                return None
            expected_corners = 5.5 + (float(home_xg) + float(away_xg)) * 2.5

        expected_corners = max(6.0, min(14.0, expected_corners))
        floor_line = int(line)
        prob_under_or_equal = sum(_poisson.pmf(k, expected_corners) for k in range(floor_line + 1))
        over_prob = max(0.0, min(1.0, 1.0 - prob_under_or_equal))
        under_prob = max(0.0, min(1.0, prob_under_or_equal))
        return {
            "over_prob": round(over_prob, 4),
            "under_prob": round(under_prob, 4),
            "expected_corners": round(expected_corners, 2),
            "line": line,
        }
    except Exception:
        logger.error("_calculate_corners_prob: error", exc_info=True)
        return None


def _calculate_ah_prob(enriched_match: dict, line: float = -0.5) -> dict | None:
    """
    P(home covers AH line).
    AH -0.5 para home = P(home wins) — equivalente a poisson_home_win si disponible.
    """
    if abs(line + 0.5) < 0.01:
        p_home = enriched_match.get("poisson_home_win")
        if p_home is None:
            return None
        p_home = max(0.0, min(1.0, float(p_home)))
        return {"home_covers": round(p_home, 4), "away_covers": round(1.0 - p_home, 4), "line": line}
    return None


def _calculate_correct_score_probs(home_xg: float, away_xg: float, max_goals: int = 4) -> dict[str, float]:
    """
    Distribución bivariada Poisson: P(home=i, away=j) para resultados 0-0 … max_goals-max_goals.
    Retorna {"0-0": prob, "1-0": prob, ...} ordenado por probabilidad descendente.
    """
    from scipy.stats import poisson as _poisson
    lh = max(0.01, float(home_xg))
    la = max(0.01, float(away_xg))
    probs: dict[str, float] = {}
    for h in range(max_goals + 1):
        for a in range(max_goals + 1):
            p = float(_poisson.pmf(h, lh)) * float(_poisson.pmf(a, la))
            probs[f"{h}-{a}"] = round(p, 6)
    return probs


def _calculate_ht_goals_probs(enriched_match: dict, line: float = 0.5) -> dict | None:
    """
    P(over/under line goles en primera mitad).
    xG_1H = xG_total × 0.45 (distribución histórica por mitad).
    """
    from scipy.stats import poisson as _poisson
    home_xg = enriched_match.get("home_xg")
    away_xg = enriched_match.get("away_xg")
    if home_xg is None or away_xg is None:
        return None
    try:
        ht_expected = (float(home_xg) + float(away_xg)) * 0.45
        if ht_expected <= 0:
            return None
        floor_line = int(line)
        prob_under_or_eq = sum(float(_poisson.pmf(k, ht_expected)) for k in range(floor_line + 1))
        over_prob = max(0.0, min(1.0, 1.0 - prob_under_or_eq))
        under_prob = max(0.0, min(1.0, prob_under_or_eq))
        return {
            "over_prob": round(over_prob, 4),
            "under_prob": round(under_prob, 4),
            "expected_total": round(ht_expected, 2),
            "line": line,
        }
    except Exception:
        logger.error("_calculate_ht_goals_probs: error", exc_info=True)
        return None


async def _generate_oddsapiio_extra_signals(
    enriched_match: dict,
    all_markets: dict,
    match_id: str,
    home_team: str,
    away_team: str,
    league: str,
    sport: str,
    match_date,
    weights_version: int,
) -> list[dict]:
    """
    Emite señales BTTS, Over/Under 2.5 y Asian Handicap -0.5 usando:
      - Probabilidades Poisson del enriched_match
      - Cuotas de odds-api.io (all_markets dict del evento normalizado)
    """
    results: list[dict] = []
    now = datetime.now(timezone.utc)

    # ── BTTS ──────────────────────────────────────────────────────────────────
    btts_mkt = all_markets.get("btts")
    if not btts_mkt:
        logger.info("EXTRA_MARKETS_BTTS(%s): no disponible en all_markets", match_id)
    else:
        logger.info("EXTRA_MARKETS_BTTS(%s): mkt=%s", match_id, btts_mkt)
    if btts_mkt:
        btts_probs = _calculate_btts_prob(enriched_match)
        if btts_probs:
            yes_odds = btts_mkt.get("yes_odds") or 0.0
            if yes_odds > 1.05:
                edge = calculate_edge(btts_probs["btts_prob"], yes_odds)
                ev_btts = calculate_ev(btts_probs["btts_prob"], yes_odds)
                conf = round(min(0.99, max(0.0, btts_probs["btts_prob"])), 4)
                logger.info(
                    "EXTRA_MARKETS_BTTS(%s): btts_prob=%.3f yes_odds=%.2f "
                    "edge=%.4f ev=%.4f(min_ev=%.3f) conf=%.3f(min=%.3f) → %s",
                    match_id, btts_probs["btts_prob"], yes_odds,
                    edge, ev_btts, SPORTS_MIN_EDGE, conf, _ALT_MARKET_MIN_CONF,
                    "OK" if ev_btts > SPORTS_MIN_EDGE and conf >= _ALT_MARKET_MIN_CONF else "SKIP",
                )
                if (ev_btts > SPORTS_MIN_EDGE and conf >= _ALT_MARKET_MIN_CONF
                        and not _alt_divergence_blocks(
                            match_id, "btts", "Yes",
                            btts_probs["btts_prob"], btts_mkt.get("fair_yes"))):
                    doc_id = f"{match_id}_btts"
                    pred = {
                        "match_id": doc_id, "home_team": home_team, "away_team": away_team,
                        "sport": sport, "league": league, "market_type": "btts",
                        "selection": "Yes", "bookmaker": btts_mkt.get("bookmaker", ""),
                        "odds": round(yes_odds, 3),
                        "calculated_prob": btts_probs["btts_prob"],
                        "edge": round(edge, 4), "ev": round(ev_btts, 4), "confidence": conf,
                        "kelly_fraction": kelly_criterion(ev_btts, yes_odds),
                        "factors": {
                            "btts_prob": btts_probs["btts_prob"],
                            "home_xg": enriched_match.get("home_xg"),
                            "away_xg": enriched_match.get("away_xg"),
                        },
                        "signals": {}, "data_source": "poisson_btts", "odds_source": "oddsapiio",
                        "match_date": match_date, "weights_version": weights_version,
                        "created_at": now, "poisson_fit": enriched_match.get("poisson_fit"), "result": None, "correct": None, "error_type": None,
                    }
                    try:
                        col("predictions").document(doc_id).set(pred)
                        logger.info("generate_signal(%s): BTTS Yes @ %.2f edge=%.1f%% ev=%.1f%%",
                                    match_id, yes_odds, edge * 100, ev_btts * 100)
                    except Exception:
                        logger.error("generate_signal(%s): error guardando btts", match_id, exc_info=True)
                    if _ALT_MARKETS_ALERT_ENABLED and ev_btts > SPORTS_ALERT_EDGE:
                        await _send_telegram_alert(_build_alert_payload(pred, enriched_match))
                    results.append(pred)

    # ── Over/Under 2.5 ────────────────────────────────────────────────────────
    totals_list = all_markets.get("totals", [])
    available_lines = [t.get("line") for t in totals_list]
    t25 = next((t for t in totals_list if abs(t.get("line", 0) - 2.5) < 0.01), None)
    logger.info(
        "EXTRA_MARKETS_OU(%s): totals_lines=%s t25=%s",
        match_id, available_lines, bool(t25),
    )
    if t25:
        totals_probs = _calculate_totals_prob(enriched_match, line=2.5)
        if totals_probs:
            over_odds = t25.get("over_odds") or 0.0
            under_odds = t25.get("under_odds") or 0.0
            over_edge = calculate_edge(totals_probs["over_prob"], over_odds) if over_odds > 1.05 else -1
            under_edge = calculate_edge(totals_probs["under_prob"], under_odds) if under_odds > 1.05 else -1
            over_ev = calculate_ev(totals_probs["over_prob"], over_odds) if over_odds > 1.05 else -1.0
            under_ev = calculate_ev(totals_probs["under_prob"], under_odds) if under_odds > 1.05 else -1.0

            logger.info(
                "EXTRA_MARKETS_OU(%s): over_prob=%.3f over_odds=%.2f over_edge=%.4f over_ev=%.4f "
                "| under_prob=%.3f under_odds=%.2f under_edge=%.4f under_ev=%.4f | min_ev=%.3f",
                match_id,
                totals_probs["over_prob"], over_odds, over_edge, over_ev,
                totals_probs["under_prob"], under_odds, under_edge, under_ev,
                SPORTS_MIN_EDGE,
            )
            if over_ev >= under_ev and over_ev > SPORTS_MIN_EDGE:
                sel, sel_p, sel_odds, sel_edge, sel_ev = "Over", totals_probs["over_prob"], over_odds, over_edge, over_ev
            elif under_ev > over_ev and under_ev > SPORTS_MIN_EDGE:
                sel, sel_p, sel_odds, sel_edge, sel_ev = "Under", totals_probs["under_prob"], under_odds, under_edge, under_ev
            else:
                sel = None
                logger.info("EXTRA_MARKETS_OU(%s): SKIP — ningún lado supera min_ev=%.3f", match_id, SPORTS_MIN_EDGE)

            if sel:
                _fair_over = t25.get("fair_over")
                _fair_sel = (_fair_over if sel == "Over"
                             else (1.0 - _fair_over) if _fair_over is not None else None)
                if _alt_divergence_blocks(match_id, "totals", f"{sel} 2.5", sel_p, _fair_sel):
                    sel = None
            if sel:
                sel_conf = round(min(0.99, sel_p), 4)
                logger.info(
                    "EXTRA_MARKETS_OU(%s): sel=%s sel_p=%.3f ev=%.4f conf=%.3f(min=%.3f) → %s",
                    match_id, sel, sel_p, sel_ev, sel_conf, _ALT_MARKET_MIN_CONF,
                    "OK" if sel_conf >= _ALT_MARKET_MIN_CONF else "SKIP",
                )
                if sel_conf >= _ALT_MARKET_MIN_CONF:
                    doc_id = f"{match_id}_ou25_oaio"
                    pred = {
                        "match_id": doc_id, "home_team": home_team, "away_team": away_team,
                        "sport": sport, "league": league, "market_type": "totals",
                        "selection": f"{sel} 2.5", "line": 2.5,
                        "bookmaker": t25.get("bookmaker", ""),
                        "odds": round(sel_odds, 3), "calculated_prob": sel_p,
                        "edge": round(sel_edge, 4), "ev": round(sel_ev, 4), "confidence": sel_conf,
                        "kelly_fraction": kelly_criterion(sel_ev, sel_odds),
                        "factors": {
                            "expected_total": totals_probs["expected_total"],
                            "home_xg": enriched_match.get("home_xg"),
                            "away_xg": enriched_match.get("away_xg"),
                        },
                        "signals": {}, "data_source": "poisson_totals", "odds_source": "oddsapiio",
                        "match_date": match_date, "weights_version": weights_version,
                        "created_at": now, "poisson_fit": enriched_match.get("poisson_fit"), "result": None, "correct": None, "error_type": None,
                    }
                    try:
                        col("predictions").document(doc_id).set(pred)
                        logger.info("generate_signal(%s): %s 2.5 @ %.2f edge=%.1f%% ev=%.1f%%",
                                    match_id, sel, sel_odds, sel_edge * 100, sel_ev * 100)
                    except Exception:
                        logger.error("generate_signal(%s): error guardando ou25_oaio", match_id, exc_info=True)
                    results.append(pred)

    # ── Asian Handicap -0.5 ───────────────────────────────────────────────────
    spreads_list = all_markets.get("spreads", [])
    available_points = [s.get("point") for s in spreads_list]
    ah_m05 = next(
        (s for s in spreads_list if s.get("point") is not None and abs(s.get("point", 0) + 0.5) < 0.01),
        None,
    )
    logger.info(
        "EXTRA_MARKETS_AH(%s): spreads_points=%s ah_m05=%s",
        match_id, available_points, bool(ah_m05),
    )
    if ah_m05:
        ah_probs = _calculate_ah_prob(enriched_match, line=-0.5)
        if ah_probs:
            home_ah_odds = ah_m05.get("home_odds") or 0.0
            away_ah_odds = ah_m05.get("away_odds") or 0.0
            home_edge = calculate_edge(ah_probs["home_covers"], home_ah_odds) if home_ah_odds > 1.05 else -1
            away_edge = calculate_edge(ah_probs["away_covers"], away_ah_odds) if away_ah_odds > 1.05 else -1
            home_ev_ah = calculate_ev(ah_probs["home_covers"], home_ah_odds) if home_ah_odds > 1.05 else -1.0
            away_ev_ah = calculate_ev(ah_probs["away_covers"], away_ah_odds) if away_ah_odds > 1.05 else -1.0

            logger.info(
                "EXTRA_MARKETS_AH(%s): home_covers=%.3f home_odds=%.2f home_edge=%.4f home_ev=%.4f "
                "| away_covers=%.3f away_odds=%.2f away_edge=%.4f away_ev=%.4f | min_ev=%.3f",
                match_id,
                ah_probs["home_covers"], home_ah_odds, home_edge, home_ev_ah,
                ah_probs["away_covers"], away_ah_odds, away_edge, away_ev_ah,
                SPORTS_MIN_EDGE,
            )
            if home_ev_ah >= away_ev_ah and home_ev_ah > SPORTS_MIN_EDGE:
                sel, sel_p, sel_odds, sel_edge, sel_ev_ah = home_team, ah_probs["home_covers"], home_ah_odds, home_edge, home_ev_ah
            elif away_ev_ah > home_ev_ah and away_ev_ah > SPORTS_MIN_EDGE:
                sel, sel_p, sel_odds, sel_edge, sel_ev_ah = away_team, ah_probs["away_covers"], away_ah_odds, away_edge, away_ev_ah
            else:
                sel = None
                logger.info("EXTRA_MARKETS_AH(%s): SKIP — ningún lado supera min_ev=%.3f", match_id, SPORTS_MIN_EDGE)

            if sel:
                _fair_home = ah_m05.get("fair_home")
                _fair_sel = (_fair_home if sel == home_team
                             else (1.0 - _fair_home) if _fair_home is not None else None)
                if _alt_divergence_blocks(match_id, "ah", str(sel), sel_p, _fair_sel):
                    sel = None
            if sel:
                sel_conf = round(min(0.99, sel_p), 4)
                logger.info(
                    "EXTRA_MARKETS_AH(%s): sel=%s sel_p=%.3f ev=%.4f conf=%.3f(min=%.3f) → %s",
                    match_id, sel, sel_p, sel_ev_ah, sel_conf, _ALT_MARKET_MIN_CONF,
                    "OK" if sel_conf >= _ALT_MARKET_MIN_CONF else "SKIP",
                )
                if sel_conf >= _ALT_MARKET_MIN_CONF:
                    doc_id = f"{match_id}_ah05"
                    pred = {
                        "match_id": doc_id, "home_team": home_team, "away_team": away_team,
                        "sport": sport, "league": league, "market_type": "asian_handicap",
                        "selection": sel, "line": -0.5,
                        "bookmaker": ah_m05.get("bookmaker", ""),
                        "odds": round(sel_odds, 3), "calculated_prob": sel_p,
                        "edge": round(sel_edge, 4), "ev": round(sel_ev_ah, 4), "confidence": sel_conf,
                        "kelly_fraction": kelly_criterion(sel_ev_ah, sel_odds),
                        "factors": {
                            "home_covers": ah_probs["home_covers"],
                            "home_xg": enriched_match.get("home_xg"),
                            "away_xg": enriched_match.get("away_xg"),
                        },
                        "signals": {}, "data_source": "poisson_ah", "odds_source": "oddsapiio",
                        "match_date": match_date, "weights_version": weights_version,
                        "created_at": now, "poisson_fit": enriched_match.get("poisson_fit"), "result": None, "correct": None, "error_type": None,
                    }
                    try:
                        col("predictions").document(doc_id).set(pred)
                        logger.info("generate_signal(%s): AH -0.5 %s @ %.2f edge=%.1f%% ev=%.1f%%",
                                    match_id, sel, sel_odds, sel_edge * 100, sel_ev_ah * 100)
                    except Exception:
                        logger.error("generate_signal(%s): error guardando ah05", match_id, exc_info=True)
                    if _ALT_MARKETS_ALERT_ENABLED and sel_ev_ah > SPORTS_ALERT_EDGE:
                        await _send_telegram_alert(_build_alert_payload(pred, enriched_match))
                    results.append(pred)

    # ── Correct Score ─────────────────────────────────────────────────────────
    _CS_MIN_EV = 0.20
    # Corte por RATIO sobre fair_prob (no divergencia absoluta como BTTS/totals/AH):
    # verificado 2026-09-15 con los números reales del bug (EV hasta +135%, cuota
    # 41-401) que la divergencia absoluta nunca supera ~0.04 en este mercado — un
    # resultado exacto tiene 38 salidas con probabilidades individuales pequeñas,
    # así que 0.10 absoluto (calibrado para mercados de 2 vías ~0.3-0.7) es un listón
    # que casi nunca se alcanza y habría dejado pasar el bug igual. La ratio sí
    # discrimina esos mismos casos (2.7-3.0x) una vez la referencia es fair_prob
    # (renormalizado SOLO contra las salidas que este partido realmente cotiza, ver
    # _fair_multi_way en odds_apiio_client.py) en vez de 1/cuota sin corregir por vig
    # del resto del mercado (el corte viejo de 2,5x, que se quedaba clavado en
    # 2,00-2,35x justo por debajo del umbral).
    _CS_MAX_PROB_RATIO = 2.0
    cs_mkt = all_markets.get("correct_score", {})
    logger.info("EXTRA_MARKETS_CS(%s): %d scorelines disponibles", match_id, len(cs_mkt))
    if cs_mkt and enriched_match.get("home_xg") is not None:
        cs_probs = _calculate_correct_score_probs(
            enriched_match["home_xg"], enriched_match["away_xg"]
        )
        best_cs_score: str | None = None
        best_cs_ev = -999.0
        best_cs_odds = 0.0
        best_cs_prob = 0.0
        best_cs_bk = ""
        best_cs_fair: float | None = None
        for score, mkt_info in cs_mkt.items():
            prob = cs_probs.get(score, 0.0)
            if prob <= 0.0:
                continue
            s_odds = mkt_info.get("odds", 0.0)
            if s_odds <= 1.05:
                continue
            ev = calculate_ev(prob, s_odds)
            if ev > best_cs_ev:
                best_cs_ev = ev
                best_cs_score = score
                best_cs_odds = s_odds
                best_cs_prob = prob
                best_cs_bk = mkt_info.get("bookmaker", "")
                best_cs_fair = mkt_info.get("fair_prob")
        logger.info(
            "EXTRA_MARKETS_CS(%s): best=%s odds=%.2f prob=%.4f ev=%.4f (min=%.2f) → %s",
            match_id, best_cs_score, best_cs_odds, best_cs_prob, best_cs_ev, _CS_MIN_EV,
            "OK" if best_cs_ev > _CS_MIN_EV else "SKIP",
        )
        if best_cs_score and best_cs_ev > _CS_MIN_EV:
            _cs_ratio = (best_cs_prob / best_cs_fair) if best_cs_fair else None
            if _cs_ratio is not None and _cs_ratio > _CS_MAX_PROB_RATIO:
                logger.warning(
                    "EXTRA_MARKETS_CS(%s): divergencia %s prob=%.4f fair=%.4f ratio=%.2f > %.1f — descartado",
                    match_id, best_cs_score, best_cs_prob, best_cs_fair, _cs_ratio, _CS_MAX_PROB_RATIO,
                )
            else:
                doc_id = f"{match_id}_cs_{best_cs_score.replace('-', '')}"
                pred = {
                    "match_id": doc_id, "home_team": home_team, "away_team": away_team,
                    "sport": sport, "league": league, "market_type": "CORRECT_SCORE",
                    "selection": best_cs_score, "bookmaker": best_cs_bk,
                    "odds": round(best_cs_odds, 3), "calculated_prob": best_cs_prob,
                    "edge": round(calculate_edge(best_cs_prob, best_cs_odds), 4),
                    "ev": round(best_cs_ev, 4),
                    "confidence": round(min(1.0, best_cs_prob * best_cs_odds), 4),
                    "kelly_fraction": kelly_criterion(best_cs_ev, best_cs_odds),
                    "factors": {
                        "home_xg": enriched_match.get("home_xg"),
                        "away_xg": enriched_match.get("away_xg"),
                        "model_prob": best_cs_prob,
                        "fair_prob": best_cs_fair,
                    },
                    "signals": {}, "data_source": "poisson_cs", "odds_source": "oddsapiio",
                    "match_date": match_date, "weights_version": weights_version,
                    "created_at": now, "poisson_fit": enriched_match.get("poisson_fit"), "result": None, "correct": None, "error_type": None,
                }
                try:
                    col("predictions").document(doc_id).set(pred)
                    logger.info(
                        "generate_signal(%s): CorrectScore %s @ %.2f ev=%.1f%%",
                        match_id, best_cs_score, best_cs_odds, best_cs_ev * 100,
                    )
                except Exception:
                    logger.error("generate_signal(%s): error guardando cs", match_id, exc_info=True)
                if _ALT_MARKETS_ALERT_ENABLED and best_cs_ev > SPORTS_ALERT_EDGE:
                    await _send_telegram_alert(_build_alert_payload(pred, enriched_match))
                results.append(pred)

    # ── HT Goals (primera mitad) ───────────────────────────────────────────────
    _HT_MIN_EV = 0.10
    ht_totals_list = all_markets.get("ht_totals", [])
    available_ht_lines = [t.get("line") for t in ht_totals_list]
    logger.info("EXTRA_MARKETS_HT(%s): ht_lines=%s", match_id, available_ht_lines)
    ht05 = next((t for t in ht_totals_list if abs(t.get("line", 0) - 0.5) < 0.01), None)
    if not ht05 and ht_totals_list:
        ht05 = ht_totals_list[0]  # usar la línea más cercana disponible
    if ht05:
        ht_line = ht05.get("line", 0.5)
        ht_probs = _calculate_ht_goals_probs(enriched_match, line=ht_line)
        if ht_probs:
            ht_over_odds = ht05.get("over_odds") or 0.0
            ht_under_odds = ht05.get("under_odds") or 0.0
            ht_over_ev = calculate_ev(ht_probs["over_prob"], ht_over_odds) if ht_over_odds > 1.05 else -1.0
            ht_under_ev = calculate_ev(ht_probs["under_prob"], ht_under_odds) if ht_under_odds > 1.05 else -1.0
            logger.info(
                "EXTRA_MARKETS_HT(%s): line=%.1f over_prob=%.3f odds=%.2f ev=%.4f "
                "| under_prob=%.3f odds=%.2f ev=%.4f | min=%.2f",
                match_id, ht_line,
                ht_probs["over_prob"], ht_over_odds, ht_over_ev,
                ht_probs["under_prob"], ht_under_odds, ht_under_ev,
                _HT_MIN_EV,
            )
            if ht_over_ev >= ht_under_ev and ht_over_ev > _HT_MIN_EV:
                ht_sel, ht_sp, ht_so, ht_sev = "Over", ht_probs["over_prob"], ht_over_odds, ht_over_ev
            elif ht_under_ev > ht_over_ev and ht_under_ev > _HT_MIN_EV:
                ht_sel, ht_sp, ht_so, ht_sev = "Under", ht_probs["under_prob"], ht_under_odds, ht_under_ev
            else:
                ht_sel = None
                logger.info("EXTRA_MARKETS_HT(%s): SKIP — ningún lado supera min_ev=%.2f", match_id, _HT_MIN_EV)
            if ht_sel:
                ht_conf = round(min(0.99, ht_sp), 4)
                if ht_conf >= _ALT_MARKET_MIN_CONF:
                    doc_id = f"{match_id}_ht{str(ht_line).replace('.', '')}"
                    pred = {
                        "match_id": doc_id, "home_team": home_team, "away_team": away_team,
                        "sport": sport, "league": league, "market_type": "HT_GOALS",
                        "selection": f"{ht_sel} {ht_line} (1H)", "line": ht_line,
                        "bookmaker": ht05.get("bookmaker", ""),
                        "odds": round(ht_so, 3), "calculated_prob": ht_sp,
                        "edge": round(calculate_edge(ht_sp, ht_so), 4),
                        "ev": round(ht_sev, 4), "confidence": ht_conf,
                        "kelly_fraction": kelly_criterion(ht_sev, ht_so),
                        "factors": {
                            "ht_expected_total": ht_probs["expected_total"],
                            "home_xg": enriched_match.get("home_xg"),
                            "away_xg": enriched_match.get("away_xg"),
                        },
                        "signals": {}, "data_source": "poisson_ht", "odds_source": "oddsapiio",
                        "match_date": match_date, "weights_version": weights_version,
                        "created_at": now, "poisson_fit": enriched_match.get("poisson_fit"), "result": None, "correct": None, "error_type": None,
                    }
                    try:
                        col("predictions").document(doc_id).set(pred)
                        logger.info(
                            "generate_signal(%s): HT %s %.1f (1H) @ %.2f ev=%.1f%%",
                            match_id, ht_sel, ht_line, ht_so, ht_sev * 100,
                        )
                    except Exception:
                        logger.error("generate_signal(%s): error guardando ht", match_id, exc_info=True)
                    if ht_sev > SPORTS_ALERT_EDGE:
                        await _send_telegram_alert(_build_alert_payload(pred, enriched_match))
                    results.append(pred)

    # ── Corners Over/Under (odds-api.io) ──────────────────────────────────────
    _CORNERS_MIN_EV = 0.08
    corners_list = all_markets.get("corners_ou", [])
    available_cn_lines = [c.get("line") for c in corners_list]
    logger.info("EXTRA_MARKETS_CORNERS(%s): lines=%s", match_id, available_cn_lines)
    if corners_list:
        cn_entry = min(corners_list, key=lambda c: abs(c.get("line", 10.5) - 10.5))
        cn_line = cn_entry.get("line", 10.5)
        cn_probs = _calculate_corners_prob(enriched_match, line=cn_line)
        if cn_probs:
            cn_over_odds = cn_entry.get("over_odds") or 0.0
            cn_under_odds = cn_entry.get("under_odds") or 0.0
            cn_over_ev = calculate_ev(cn_probs["over_prob"], cn_over_odds) if cn_over_odds > 1.05 else -1.0
            cn_under_ev = calculate_ev(cn_probs["under_prob"], cn_under_odds) if cn_under_odds > 1.05 else -1.0
            logger.info(
                "EXTRA_MARKETS_CORNERS(%s): line=%.1f exp_corners=%.1f over_prob=%.3f odds=%.2f ev=%.4f "
                "| under_prob=%.3f odds=%.2f ev=%.4f | min=%.2f",
                match_id, cn_line, cn_probs["expected_corners"],
                cn_probs["over_prob"], cn_over_odds, cn_over_ev,
                cn_probs["under_prob"], cn_under_odds, cn_under_ev,
                _CORNERS_MIN_EV,
            )
            if cn_over_ev >= cn_under_ev and cn_over_ev > _CORNERS_MIN_EV:
                cn_sel, cn_sp, cn_so, cn_sev = "Over", cn_probs["over_prob"], cn_over_odds, cn_over_ev
            elif cn_under_ev > cn_over_ev and cn_under_ev > _CORNERS_MIN_EV:
                cn_sel, cn_sp, cn_so, cn_sev = "Under", cn_probs["under_prob"], cn_under_odds, cn_under_ev
            else:
                cn_sel = None
                logger.info("EXTRA_MARKETS_CORNERS(%s): SKIP — ningún lado supera min_ev=%.2f", match_id, _CORNERS_MIN_EV)
            if cn_sel:
                cn_conf = round(min(0.99, cn_sp), 4)
                if cn_conf >= _ALT_MARKET_MIN_CONF:
                    doc_id = f"{match_id}_cn{str(cn_line).replace('.', '')}"
                    pred = {
                        "match_id": doc_id, "home_team": home_team, "away_team": away_team,
                        "sport": sport, "league": league, "market_type": "corners_ou",
                        "selection": f"{cn_sel} {cn_line}", "line": cn_line,
                        "bookmaker": cn_entry.get("bookmaker", ""),
                        "odds": round(cn_so, 3), "calculated_prob": cn_sp,
                        "edge": round(calculate_edge(cn_sp, cn_so), 4),
                        "ev": round(cn_sev, 4), "confidence": cn_conf,
                        "kelly_fraction": kelly_criterion(cn_sev, cn_so),
                        "factors": {
                            "expected_corners": cn_probs["expected_corners"],
                            "home_xg": enriched_match.get("home_xg"),
                            "away_xg": enriched_match.get("away_xg"),
                        },
                        "signals": {}, "data_source": "poisson_corners", "odds_source": "oddsapiio",
                        "match_date": match_date, "weights_version": weights_version,
                        "created_at": now, "poisson_fit": enriched_match.get("poisson_fit"), "result": None, "correct": None, "error_type": None,
                    }
                    try:
                        col("predictions").document(doc_id).set(pred)
                        logger.info(
                            "generate_signal(%s): Corners %s %.1f @ %.2f ev=%.1f%%",
                            match_id, cn_sel, cn_line, cn_so, cn_sev * 100,
                        )
                    except Exception:
                        logger.error("generate_signal(%s): error guardando corners", match_id, exc_info=True)
                    if cn_sev > SPORTS_ALERT_EDGE:
                        await _send_telegram_alert(_build_alert_payload(pred, enriched_match))
                    results.append(pred)

    return results


def _parse_odds_response(fixture_data: dict) -> dict | None:
    """Extrae cuotas 1X2 de la respuesta de API-Football /odds."""
    try:
        bookmakers = fixture_data.get("bookmakers", [])
        if not bookmakers:
            return None

        bookmaker = bookmakers[0]
        bookmaker_name = bookmaker.get("name", "bet365")
        bets = bookmaker.get("bets", [])

        for bet in bets:
            if bet.get("name") in ("Match Winner", "1X2"):
                home_odds = draw_odds = away_odds = None
                for value in bet.get("values", []):
                    label = value.get("value", "")
                    odd = float(value.get("odd", 0))
                    if label == "Home":
                        home_odds = odd
                    elif label == "Draw":
                        draw_odds = odd
                    elif label == "Away":
                        away_odds = odd

                if home_odds and draw_odds and away_odds:
                    return {
                        "bookmaker": bookmaker_name,
                        "home_odds": home_odds,
                        "draw_odds": draw_odds,
                        "away_odds": away_odds,
                        "opening_home_odds": home_odds,
                    }
        return None
    except Exception:
        logger.error("_parse_odds_response: error parseando respuesta", exc_info=True)
        return None


def _fresh_cached_all_markets(data: dict, now: datetime, ttl: timedelta) -> dict | None:
    """all_markets del odds_cache solo si su propia fecha (all_markets_fetched_at) está
    dentro del TTL. fetched_at no vale: lo renueva cualquier fuente del 1X2 (The Odds API
    refrescaba el 1X2 y los BTTS/AH/CS de odds-api.io de días antes revivían, 27-29 oct).
    Sin all_markets_fetched_at (docs anteriores a este cambio) → no se usan."""
    am = data.get("all_markets")
    am_at = data.get("all_markets_fetched_at")
    if not am or not am_at:
        return None
    if isinstance(am_at, str):
        try:
            am_at = datetime.fromisoformat(am_at.replace("Z", "+00:00"))
        except ValueError:
            return None
    if am_at.tzinfo is None:
        am_at = am_at.replace(tzinfo=timezone.utc)
    return am if (now - am_at) < ttl else None


def _odds_cache_extra(odds: dict, now: datetime, existing: bool) -> dict:
    """source/all_markets del odds_cache. Una fuente sin mercados alternativos (The Odds
    API, OddsPapi) BORRA los anteriores al actualizar: no se mezclan con su 1X2 nuevo."""
    from google.cloud import firestore
    extra: dict = {"parser_version": _ODDS_CACHE_PARSER_VERSION,
                   "source": odds.get("source") or "desconocida"}
    if odds.get("all_markets"):
        extra["all_markets"] = odds["all_markets"]
        extra["all_markets_fetched_at"] = now
    elif existing:
        extra["all_markets"] = firestore.DELETE_FIELD
        extra["all_markets_fetched_at"] = firestore.DELETE_FIELD
    return extra


async def _save_odds_cache(match_id: str, odds: dict, now: datetime) -> None:
    """Guarda cuotas en odds_cache. opening_* solo se establece la primera vez."""
    try:
        doc_ref = col("odds_cache").document(match_id)
        existing = doc_ref.get()

        # Campos extra: source y all_markets para que el cache hit también genere AH/BTTS
        _extra = _odds_cache_extra(odds, now, existing.exists)

        if existing.exists:
            # Actualizar cuotas actuales — NO tocar opening_*
            doc_ref.update({
                "home_odds": odds["home_odds"],
                "draw_odds": odds["draw_odds"],
                "away_odds": odds["away_odds"],
                "bookmaker": odds["bookmaker"],
                "fetched_at": now,
                **_extra,
            })
        else:
            # Primera vez — guardar opening_* y actuales
            doc_ref.set({
                "fixture_id": match_id,
                "home_odds": odds["home_odds"],
                "draw_odds": odds["draw_odds"],
                "away_odds": odds["away_odds"],
                "opening_home_odds": odds["home_odds"],
                "opening_draw_odds": odds["draw_odds"],
                "opening_away_odds": odds["away_odds"],
                "bookmaker": odds["bookmaker"],
                "first_fetched_at": now,
                "fetched_at": now,
                **_extra,
            })
    except Exception:
        logger.error("_save_odds_cache(%s): error guardando en Firestore", match_id, exc_info=True)

    # Poblar odds_history para que _detect_odds_movement() tenga datos reales (SMART_MONEY/FADING)
    try:
        from analyzers.line_movement import save_odds_snapshot
        await save_odds_snapshot(
            fixture_id=match_id,
            bookmaker=odds.get("bookmaker", "bet365"),
            market_type="h2h",
            home_odds=float(odds.get("home_odds", 0)),
            draw_odds=odds.get("draw_odds"),
            away_odds=float(odds.get("away_odds", 0)),
        )
    except Exception:
        logger.debug("_save_odds_cache(%s): save_odds_snapshot falló — no crítico", match_id)


def calculate_edge(prob_calculated: float, decimal_odds: float) -> float:
    """edge = prob_calculated - (1 / decimal_odds)"""
    if decimal_odds <= 1.0:
        return 0.0
    return round(prob_calculated - (1.0 / decimal_odds), 4)


def calculate_ev(prob: float, decimal_odds: float) -> float:
    """
    EV = prob × (odds - 1) - (1 - prob).
    Positivo = valor esperado positivo por unidad apostada.
    EV=0.08 equivale a +8% de retorno esperado por apuesta.
    """
    if decimal_odds <= 1.0:
        return -1.0
    return round(prob * (decimal_odds - 1.0) - (1.0 - prob), 4)


def kelly_criterion(ev: float, decimal_odds: float) -> float:
    """
    Kelly fraction = ev / (decimal_odds - 1).
    ev debe ser el Expected Value (calculate_ev), no el edge porcentual.
    Si ev <= 0 devuelve 0.0 (nunca apostar con EV negativo).
    Clampea resultado entre 0.0 y 0.05 (max 5% del bankroll — cap global de riesgo).
    """
    if ev <= 0.0 or decimal_odds <= 1.0:
        return 0.0
    fraction = ev / (decimal_odds - 1.0)
    return round(max(0.0, min(0.05, fraction)), 4)


async def _send_telegram_alert(prediction: dict) -> tuple[bool, bool]:
    """
    Envia alerta al telegram-bot via POST /send-alert.
    Devuelve siempre (enviada, sombra): enviada=True si el bot confirma sent=True (mensaje
    entregado al usuario); sombra=True si el bot la registra en sombra sin enviarla.
    (False, False) si deduplicada o tardía (409), error HTTP o excepción.
    21-dic: las salidas tempranas devolvían False a secas y los que desempaquetan
    (baloncesto, fútbol) lanzaban TypeError con cada 409/502.
    """
    if not TELEGRAM_BOT_URL or not CLOUD_RUN_TOKEN:
        logger.debug("_send_telegram_alert: TELEGRAM_BOT_URL o CLOUD_RUN_TOKEN no configurados")
        return False, False

    try:
        payload = {"type": "sports", "data": prediction}
        payload_bytes = json.dumps(
            payload,
            default=lambda o: o.isoformat() if isinstance(o, datetime) else str(o),
        ).encode()
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{TELEGRAM_BOT_URL}/send-alert",
                content=payload_bytes,
                headers={
                    "Content-Type": "application/json",
                    "x-cloud-token": CLOUD_RUN_TOKEN,
                },
            )
        if resp.status_code not in (200, 202):
            logger.warning("_send_telegram_alert: bot respondio %d", resp.status_code)
            return False, False

        body = resp.json()
        sent = body.get("sent", False)
        if sent:
            logger.info("_send_telegram_alert: alerta entregada al usuario")
        elif body.get("reason") == "shadow":
            logger.info("_send_telegram_alert: en sombra (1X2 de fútbol o tenis odds-only) — registrada sin enviar")
        else:
            logger.info("_send_telegram_alert: deduplicada por el bot (sent=False)")
        return bool(sent), body.get("reason") == "shadow"

    except Exception:
        logger.error("_send_telegram_alert: error al enviar alerta — continuando", exc_info=True)
        return False, False


# Palabras clave de equipos top-6 por liga para el filtro de underdog extremo.
# Comparación case-insensitive contra los nombres completos de football-data.org.
_TOP6_KEYWORDS: dict[str, list[str]] = {
    "PD":  ["real madrid", "barcelona", "atlético", "atletico", "athletic", "villarreal", "real sociedad"],
    "SA":  ["inter", "napoli", "atalanta", "juventus", "lazio", "fiorentina", "milan"],
    "PL":  ["manchester city", "arsenal", "liverpool", "chelsea", "manchester united", "aston villa"],
    "BL1": ["bayern", "leverkusen", "dortmund", "leipzig", "frankfurt", "stuttgart"],
    "FL1": ["psg", "paris saint-germain", "marseille", "monaco", "lens", "nice"],
}

# Umbral de cuota de underdog extremo: 4.5 en todas las ligas.
# Antes BL1/FL1 llevaban 5.0 "por ser más competitivas" — una distinción sin respaldo
# empírico que solo añadía superficie de reglas. Valor único, medible desde filter_blocks.
_EXTREME_UNDERDOG_ODDS: dict[str, float] = {
    "PD":  4.5,
    "SA":  4.5,
    "PL":  4.5,
    "BL1": 4.5,
    "FL1": 4.5,
}

# Cache en memoria de posiciones de tabla: {league_team_key: position}
# TTL no crítico — se invalida al reiniciar el proceso (Cloud Run, max 24h).
_STANDINGS_CACHE: dict[str, int] = {}

# Penalización por posición en la tabla (5g-i, rival_position_better). Hasta hoy NUNCA se ha
# aplicado: la lectura de abajo busca team_id en la raíz de standings, pero standings/{liga}
# guarda la tabla dentro de «teams» ({team_id: {position, …}}) → siempre None. Con True se lee la
# posición del documento standings/{liga} (el mismo que ya lee MOTIVATION_CHECK, una lectura por
# liga y pasada: 0 lecturas más) y la penalización empieza a aplicarse. APAGADO hasta que el
# backtest con y sin penalización (scripts/ops/table_position_backtest.py, workflow manual
# sports-table-position-backtest) diga que mejora. Con False, producción hace exactamente lo de antes.
TABLE_POSITION_LIVE: bool = False


def _table_position_from_standings(standings_teams: dict | None, team_id: int | str | None) -> int | None:
    """Posición de team_id en el mapa «teams» de standings/{liga} ({str(team_id): {"position": …}}).
    None si falta el equipo o la posición no es un entero positivo."""
    if not team_id or not isinstance(standings_teams, dict):
        return None
    entry = standings_teams.get(str(team_id))
    if not isinstance(entry, dict):
        return None
    try:
        pos = int(entry.get("position") or 0)
    except (TypeError, ValueError):
        return None
    return pos if pos > 0 else None


def _table_position_penalty(sel_pos: int | None, rival_pos: int | None) -> tuple[float, str | None]:
    """Regla 5g-i: el rival está mejor clasificado que el equipo elegido.
    Δ = pos_elegido − pos_rival (positivo = rival más arriba). Δ > 6 → ×0.80; Δ > 3 → ×0.90; si no, ×1.
    Devuelve (factor, etiqueta para CONTEXT_PENALTY o None). Sin las dos posiciones → (1.0, None).
    La usa también el backtest, para medir exactamente la misma regla."""
    if sel_pos is None or rival_pos is None:
        return 1.0, None
    diff = sel_pos - rival_pos
    if diff > 6:
        return 0.80, f"rival_position_better(rival={rival_pos} sel={sel_pos} Δ={diff})(−20%)"
    if diff > 3:
        return 0.90, f"rival_position_better(rival={rival_pos} sel={sel_pos} Δ={diff})(−10%)"
    return 1.0, None


def _get_table_position_live(team_id: int | str | None, league: str) -> int | None:
    """Lectura buena (solo con TABLE_POSITION_LIVE): standings/{liga} → teams[str(team_id)].position.
    Dentro de una pasada de analyze el documento sale de la caché de la pasada (ya leído por
    MOTIVATION_CHECK); fuera, una lectura por id. Sin caché de proceso: la tabla cambia tras cada collect."""
    if not team_id or not league:
        return None
    try:
        from analyzers.analyze_pass_cache import get_doc as _pass_get_doc
        snap = _pass_get_doc("standings", league)
        if not snap.exists:
            return None
        return _table_position_from_standings((snap.to_dict() or {}).get("teams"), team_id)
    except Exception as e:
        logger.debug("_get_table_position_live(%s, %s): %s", team_id, league, e)
        return None


def _get_table_position(team_id: int | str | None, league: str) -> int | None:
    """
    Lee la posición en tabla de un equipo desde col("standings") con cache en memoria.
    Devuelve None si el dato no está disponible.
    Con TABLE_POSITION_LIVE=False (por defecto) es la lectura de siempre, que busca team_id en la
    raíz de standings y por eso devuelve None; con True, _get_table_position_live.
    """
    if TABLE_POSITION_LIVE:
        return _get_table_position_live(team_id, league)
    if not team_id:
        return None
    key = f"{league}_{team_id}"
    if key in _STANDINGS_CACHE:
        return _STANDINGS_CACHE[key]
    # Dentro de una pasada de analyze también se recuerda el «no hay dato» (18-dic, cuota gratis de
    # Firestore: una consulta sin resultados se cobra como una lectura).
    from analyzers.analyze_pass_cache import current as _pass_cache
    _pc = _pass_cache()
    if _pc is not None and key in _pc.table_pos:
        _pc.hits["standings_position"] += 1
        return _pc.table_pos[key]
    try:
        docs = list(
            col("standings")
            .where(filter=FieldFilter("team_id", "==", int(team_id)))
            .limit(1)
            .stream()
        )
        if docs:
            pos = docs[0].to_dict().get("position")
            if pos:
                _STANDINGS_CACHE[key] = int(pos)
                return int(pos)
        if _pc is not None:
            _pc.table_pos[key] = None
    except Exception as e:
        logger.debug("_get_table_position(%s, %s): %s", team_id, league, e)
    return None


async def _fetch_external_context(home_team: str, away_team: str, match_date_str: str) -> dict:
    """
    Busca contexto externo (lesiones, rotaciones) via Tavily.
    Devuelve dict con:
      confidence_adj: float (multiplicador, 1.0 = sin cambio)
      notes: list[str]  (mensajes para la alerta)
    Nunca lanza excepción — en cualquier error devuelve {"confidence_adj": 1.0, "notes": []}.
    """
    if not TAVILY_API_KEY:
        return {"confidence_adj": 1.0, "notes": []}

    try:
        from tavily import TavilyClient
        client = TavilyClient(api_key=TAVILY_API_KEY)

        queries = [
            f"{home_team} lesiones {match_date_str}",
            f"{away_team} lesiones {match_date_str}",
            f"{home_team} rotaciones alineación {match_date_str}",
        ]

        _INJURY_KEYWORDS = {"lesión", "lesionado", "baja confirmada", "out", "doubt", "injured"}
        _ROTATION_KEYWORDS = {"rotaciones", "rotación confirmada", "descansa", "suplentes", "lineup changes"}

        async def _run_query(q: str) -> list:
            try:
                loop = asyncio.get_event_loop()
                result = await loop.run_in_executor(
                    None,
                    lambda: client.search(q, max_results=3, search_depth="basic"),
                )
                return result.get("results", [])
            except Exception:
                return []

        all_results = await asyncio.gather(*[_run_query(q) for q in queries])

        confidence_adj = 1.0
        notes: list[str] = []
        injury_found = False
        rotation_found = False

        for results in all_results:
            for item in results:
                content = (item.get("content", "") + " " + item.get("title", "")).lower()
                url = item.get("url", "")
                title = item.get("title", "")

                if not injury_found:
                    for kw in _INJURY_KEYWORDS:
                        if kw in content:
                            injury_found = True
                            domain = url.split("/")[2] if url.count("/") >= 2 else url
                            notes.append(f"{title[:80]} (fuente: {domain})")
                            break

                if not rotation_found:
                    for kw in _ROTATION_KEYWORDS:
                        if kw in content:
                            rotation_found = True
                            domain = url.split("/")[2] if url.count("/") >= 2 else url
                            if not any(domain in n for n in notes):
                                notes.append(f"Rotaciones detectadas — {title[:60]} (fuente: {domain})")
                            break

        if injury_found:
            confidence_adj = round(confidence_adj * 0.85, 4)
        if rotation_found:
            confidence_adj = round(confidence_adj * 0.90, 4)

        # Cap: nunca reducir por debajo de 0.75 desde esta función
        confidence_adj = max(0.75, confidence_adj)

        if confidence_adj < 1.0:
            logger.info(
                "_fetch_external_context(%s vs %s): adj=%.2f injuries=%s rotations=%s notes=%s",
                home_team, away_team, confidence_adj, injury_found, rotation_found, notes,
            )

        return {"confidence_adj": confidence_adj, "notes": notes}

    except Exception:
        logger.error(
            "_fetch_external_context(%s vs %s): error — devolviendo sin ajuste",
            home_team, away_team, exc_info=True,
        )
        return {"confidence_adj": 1.0, "notes": []}


async def _alt_football_signals_only(
    enriched_match: dict,
    odds_data: dict | None,
    league: str,
    sport: str,
    match_id: str,
    home_team: str,
    away_team: str,
    match_date,
    weights_version: int,
) -> list[dict]:
    """
    Genera señales solo de mercados alternativos (BTTS/O-U/corners) cuando el h2h
    no es aplicable (guard Poisson/form bajo, h2h inválido por motivos de mercado).
    Prueba: 1) oddsapiio all_markets, 2) caché de liga para football_extra_signals.

    SIN USO desde el fix del crash de _eval_side (2026-08-18): sus dos llamadas devolvían
    una lista donde generate_signal esperaba un candidato dict. La cola de generate_signal
    ya genera exactamente estos mismos mercados, así que aquellas ramas devuelven None.
    Se conserva por si vuelve a hacer falta una ruta "solo mercados alt"; si no, es candidata
    a eliminarse.
    """
    results: list[dict] = []
    sport_key = _ODDS_SPORT_MAP.get(league, "")
    if sport_key not in _FOOTBALL_SPORT_KEYS:
        return results

    if odds_data:
        all_mkt = odds_data.get("all_markets", {})
        if all_mkt:
            try:
                extra = await _generate_oddsapiio_extra_signals(
                    enriched_match, all_mkt, match_id,
                    home_team, away_team, league, sport, match_date, weights_version,
                )
                results.extend(extra)
            except Exception:
                logger.error(
                    "_alt_football_signals_only(%s): error oddsapiio extra", match_id, exc_info=True
                )

    try:
        from analyzers.football_markets import generate_football_extra_signals
        extra2 = await generate_football_extra_signals(
            enriched_match,
            home_team, away_team,
            league, match_id, match_date, weights_version,
        )
        results.extend(extra2)
    except Exception:
        logger.error(
            "_alt_football_signals_only(%s): error football_markets extra", match_id, exc_info=True
        )

    return results


async def generate_signal(enriched_match: dict) -> list[dict]:
    """
    Pipeline completo de generacion de senal para un partido enriquecido.
    Analiza home y away por separado y elige el mejor edge.

    1. load_weights()
    2. ensemble_probability() para home y away
    3. fetch_bookmaker_odds() con fallback a odds_current del enriched_match
    4. calculate_edge() para home y away
    5. Seleccionar el lado con mayor edge (si supera threshold)
    6. Si edge > SPORTS_MIN_EDGE AND confidence > SPORTS_MIN_CONFIDENCE:
       - kelly_criterion()
       - Guarda en Firestore predictions
       - Si edge > SPORTS_ALERT_EDGE: envia alerta Telegram
    7. Devuelve lista de predictions (h2h y/o totals); lista vacia si no hay edge suficiente
    """
    match_id = str(enriched_match.get("match_id", ""))
    sport = enriched_match.get("sport", "football")
    home_team = enriched_match.get("home_team", enriched_match.get("home_team_id", ""))
    away_team = enriched_match.get("away_team", enriched_match.get("away_team_id", ""))
    league = enriched_match.get("league", "")
    match_date = enriched_match.get("match_date") or enriched_match.get("date")
    data_quality = enriched_match.get("data_quality", "partial")

    # Si faltan nombres o liga (docs enriquecidos antes del fix), leerlos de upcoming_matches
    if not home_team or not away_team or not league:
        try:
            # De la lectura de upcoming_matches de la pasada si está ahí (18-dic); si no, por id.
            from analyzers.analyze_pass_cache import current as _pass_cache_um
            _pc_um = _pass_cache_um()
            um = _pc_um.upcoming_by_id(match_id) if _pc_um is not None else None
            if um is None:
                um_doc = col("upcoming_matches").document(match_id).get()
                um = um_doc.to_dict() if um_doc.exists else None
            if um is not None:
                home_team = home_team or um.get("home_team", str(enriched_match.get("home_team_id", "")))
                away_team = away_team or um.get("away_team", str(enriched_match.get("away_team_id", "")))
                league = league or um.get("league", "")
                match_date = match_date or um.get("match_date") or um.get("date")
        except Exception:
            logger.warning("generate_signal(%s): no se pudo resolver nombre de equipo desde upcoming_matches", match_id)

    # Mínimo de EV de la liga DESPUÉS de rellenar la liga desde upcoming_matches: antes se
    # calculaba con league vacío y caía en SPORTS_MIN_EDGE aunque luego la liga se conociera.
    _min_edge = _load_backtest_thresholds().get(league, SPORTS_MIN_EDGE)

    # Ligas donde Poisson puede faltar: se permite continuar con ELO o form como proxy.
    # Copa/BSA: datos históricos insuficientes en fase de grupos.
    # CL/EL/ECL: ELO DB puede no cubrir equipos — pero cuotas siempre disponibles.
    # Ligas domésticas: en las primeras jornadas no hay partidos suficientes para ajustar
    # Poisson (MIN_MATCHES_TO_FIT), pero el ELO viene rodado de la temporada anterior. Sin
    # esta excepción el guard bloqueaba el 100% del fútbol doméstico cada agosto.
    # Las señales que salen por esta vía llevan cap de confianza (_ELO_ONLY_CONF_CAP).
    _POISSON_EXEMPT_LEAGUES = (
        {"ARG", "CSUD", "CAM", "CL", "EL", "ECL", "WC26", "WC"} | _ELO_FALLBACK_LEAGUES
    )

    # POISSON_GUARD: bloquear SOLO si no hay ningún modelo disponible.
    # Regla: si poisson_home_win existe → pasar siempre (elo=-1 no bloquea).
    #        si poisson=None → intentar ELO o form como proxy en ligas exentas.
    if sport == "football" and enriched_match.get("poisson_home_win") is None:
        elo_prob = enriched_match.get("elo_home_win_prob")
        # elo=-1 significa equipo no en DB — tratarlo como no disponible
        elo_available = elo_prob is not None and float(elo_prob) > 0

        if league in _POISSON_EXEMPT_LEAGUES:
            if elo_available:
                # ELO disponible → Poisson sintético desde ELO
                elo_p = float(elo_prob)
                logger.info(
                    "generate_signal(%s): %s vs %s [%s] — Poisson sintético desde ELO elo=%.3f",
                    match_id, home_team, away_team, league, elo_p,
                )
                # xG sintético desde ELO: share proporcional a prob, total=2.5 goles (media WC)
                _syn_total = 2.5
                _syn_share_h = 0.35 + 0.55 * elo_p  # [0.35, 0.90] para elo_p ∈ [0, 1]
                enriched_match = {
                    **enriched_match,
                    "poisson_home_win": elo_p,
                    "poisson_draw":     max(0.0, 1.0 - elo_p - (1.0 - elo_p) * 0.6),
                    "poisson_away_win": (1.0 - elo_p) * 0.6,
                    "_synthetic_poisson": True,
                    "home_xg": round(_syn_total * _syn_share_h, 3),
                    "away_xg": round(_syn_total * (1.0 - _syn_share_h), 3),
                }
            else:
                # ELO también ausente — usar form como proxy si no es el default 50/50
                home_form = float(enriched_match.get("home_form_score", 50.0))
                away_form = float(enriched_match.get("away_form_score", 50.0))
                if home_form == 50.0 and away_form == 50.0:
                    logger.warning(
                        "DIAG_POISSON_GUARD: %s vs %s [%s] — poisson=None elo=None form=default "
                        "— sin datos reales, bloqueado",
                        home_team, away_team, league,
                    )
                    return []
                total_form = home_form + away_form
                form_p = home_form / total_form if total_form > 0 else 0.45
                logger.info(
                    "generate_signal(%s): %s vs %s [%s] — Poisson sintético desde FORM "
                    "home=%.1f away=%.1f → p_home=%.3f",
                    match_id, home_team, away_team, league, home_form, away_form, form_p,
                )
                _syn_total = 2.5
                _syn_share_h = 0.35 + 0.55 * form_p
                enriched_match = {
                    **enriched_match,
                    "poisson_home_win": form_p,
                    "poisson_draw":     max(0.0, 1.0 - form_p - (1.0 - form_p) * 0.6),
                    "poisson_away_win": (1.0 - form_p) * 0.6,
                    "_synthetic_poisson": True,
                    "home_xg": round(_syn_total * _syn_share_h, 3),
                    "away_xg": round(_syn_total * (1.0 - _syn_share_h), 3),
                }
        else:
            logger.warning(
                "DIAG_POISSON_GUARD: %s vs %s [%s] — poisson=None quality=%s "
                "elo=%.3f form=%.1f/%.1f — fetch_bookmaker_odds NO se llamará",
                home_team, away_team, league,
                enriched_match.get("data_quality", "?"),
                enriched_match.get("elo_home_win_prob") or -1.0,
                enriched_match.get("home_form_score", 50.0),
                enriched_match.get("away_form_score", 50.0),
            )
            return []

    # Guardia de calidad: omitir partidos sin datos reales (no-football)
    poisson_none = enriched_match.get("poisson_home_win") is None
    form_default = (
        enriched_match.get("home_form_score", 50.0) == 50.0
        and enriched_match.get("away_form_score", 50.0) == 50.0
    )
    h2h_neutral = enriched_match.get("h2h_advantage", 0.0) == 0.0
    if poisson_none and form_default and h2h_neutral:
        logger.warning(
            "generate_signal(%s): omitido por datos insuficientes "
            "(poisson=None, form=50/50 default, h2h=0)",
            match_id,
        )
        return []

    # --- Filtro de relevancia por standings + MOTIVATION_CHECK ---
    # Ajuste de confianza según importancia del partido para cada equipo.
    # No se descarta la señal: se penaliza/bonifica la confianza.
    _standings_confidence_adj = 1.0
    try:
        # Una lectura por liga y pasada de analyze (antes, una por partido); fuera de una pasada, por id.
        from analyzers.analyze_pass_cache import get_doc as _pass_get_doc
        _standings_doc = _pass_get_doc("standings", league)
        if _standings_doc.exists:
            _standings = _standings_doc.to_dict().get("teams", {})
            _home_standing = _standings.get(str(enriched_match.get("home_team_id", home_team)), {})
            _away_standing = _standings.get(str(enriched_match.get("away_team_id", away_team)), {})

            # Calcular posición del 5º y umbral de últimos-3 con los datos de la liga
            _all_st = [
                (int(t.get("position", 99)), float(t.get("points", 0)))
                for t in _standings.values()
                if isinstance(t, dict) and t.get("position")
            ]
            _all_st.sort()
            _total_teams_st = len(_all_st)
            _fifth_points    = _all_st[4][1] if _total_teams_st >= 5 else None
            _relegation_pos  = _total_teams_st - 2  # posición >= esta → últimos 3

            _motivation_log: list[str] = []
            for _team_name, _standing in [(home_team, _home_standing), (away_team, _away_standing)]:
                if not _standing:
                    continue
                _relegated       = _standing.get("mathematically_relegated", False)
                _champion        = _standing.get("mathematically_champion", False)
                _nothing_at_stake = _standing.get("nothing_at_stake", False)
                _pos  = _standing.get("position")
                _pts  = float(_standing.get("points", 0))

                if _relegated:
                    _standings_confidence_adj *= 0.85
                    _motivation_log.append(f"{_team_name}:descendido(−15%)")
                elif _champion:
                    _standings_confidence_adj *= 0.90
                    _motivation_log.append(f"{_team_name}:campeon_rotacion(−10%)")
                elif _nothing_at_stake:
                    _standings_confidence_adj *= 0.90
                    _motivation_log.append(f"{_team_name}:sin_juego(−10%)")
                elif (
                    _pos is not None and _pos <= 4
                    and _fifth_points is not None
                    and _pts - _fifth_points > 5
                ):
                    _standings_confidence_adj *= 0.95
                    _motivation_log.append(
                        f"{_team_name}:top4_seguro(pos={_pos} gap={_pts - _fifth_points:.0f}pts)(−5%)"
                    )
                elif (
                    _pos is not None and _total_teams_st > 0
                    and _pos >= _relegation_pos
                    and not _relegated
                ):
                    _standings_confidence_adj *= 1.05
                    _motivation_log.append(f"{_team_name}:zona_descenso(pos={_pos})(+5%)")

            # Cap a rango sensato
            _standings_confidence_adj = round(max(0.70, min(1.05, _standings_confidence_adj)), 4)
            if _motivation_log:
                logger.info(
                    "MOTIVATION_CHECK(%s): %s [%s vs %s | %s]",
                    match_id, " | ".join(_motivation_log), home_team, away_team, league,
                )
    except Exception as _se:
        logger.debug("generate_signal(%s): error en MOTIVATION_CHECK — %s", match_id, _se)

    # Determinar data_source segun si hay modelo estadistico
    has_statistical_model = (
        enriched_match.get("poisson_home_win") is not None
        and enriched_match.get("elo_home_win_prob") is not None
    )
    data_source = "statistical_model" if has_statistical_model else "groq_ai"

    # --- 1. Pesos del modelo ---
    weights = load_weights()
    weights_version = _get_weights_version()

    # --- 2. Ensemble probability para home y away ---
    result_home = ensemble_probability(enriched_match, weights, team="home")
    result_away = ensemble_probability(enriched_match, weights, team="away")

    elo_sufficient = result_home.get("elo_sufficient", True)
    if not elo_sufficient:
        logger.info(
            "generate_signal(%s): ELO en DEFAULT para ambos equipos — señal ELO excluida del ensemble",
            match_id,
        )

    # --- 2b. Filtro empate: descartar si ningún equipo es favorito claro ---
    prob_home_raw = result_home["prob"]
    prob_away_raw = result_away["prob"]
    if prob_home_raw < 0.45 and prob_away_raw < 0.45:
        prob_draw_est = max(0.0, 1.0 - prob_home_raw - prob_away_raw)
        _draw_threshold = _get_filter_params()["HIGH_DRAW_PROB"]["threshold"]
        if prob_draw_est > _draw_threshold:
            logger.info(
                "generate_signal(%s): señal descartada — alta probabilidad de empate estimada "
                "(p_home=%.2f p_away=%.2f p_draw≈%.2f > %.2f) [%s vs %s | %s]",
                match_id, prob_home_raw, prob_away_raw, prob_draw_est, _draw_threshold,
                home_team, away_team, league,
            )
            _tob_guess = str(home_team) if prob_home_raw >= prob_away_raw else str(away_team)
            _log_filter_block(
                "HIGH_DRAW_PROB", match_id, _tob_guess, league,
                str(home_team), str(away_team), 0.0, 0.0,
                {"prob_draw": round(prob_draw_est, 4)},
                match_date=match_date,
                prob=max(prob_home_raw, prob_away_raw),
            )
            return []

    # --- 3. Cuotas ---
    odds_data = await fetch_bookmaker_odds(match_id, home_team=str(home_team), away_team=str(away_team), league=league)
    if odds_data is None:
        # Fallback Poisson sintético cuando todas las fuentes externas están inaccesibles.
        # Condiciones:
        #   a) quota manager confirma the_odds_api + oddspapi agotadas (429/cuota), O
        #   b) _THE_ODDS_API_EXHAUSTED=True (401 global en The Odds API) — el flag de
        #      memoria no actualiza el quota manager, por eso se comprueba explícitamente.
        all_sources_down = (
            quota.all_monthly_exhausted(["the_odds_api", "oddspapi"])
            or (_the_odds_api_blocked() and quota.all_monthly_exhausted(["oddspapi"]))
        )
        if all_sources_down:
            # No crear _synthetic si ya existe predicción plain con odds reales
            try:
                plain_doc = col("predictions").document(match_id).get()
                if plain_doc.exists and plain_doc.to_dict().get("data_source") == "statistical_model":
                    logger.info(
                        "generate_signal(%s): plain ya existe — omitiendo _synthetic", match_id
                    )
                    return []
            except Exception:
                pass  # si falla el check, continúa con el flujo normal
            return await _generate_poisson_signal(
                enriched_match, match_id, str(home_team), str(away_team),
                league, sport, match_date, weights_version, result_home, result_away,
            )
        # FIX 2: sin cuotas h2h pero los mercados alternativos (BTTS/O-U/corners)
        # no dependen de quién gana — intentar generar señales desde la caché de liga.
        _sport_key_noh2h = _ODDS_SPORT_MAP.get(league, "")
        if _sport_key_noh2h in _FOOTBALL_SPORT_KEYS:
            _alt_noh2h: list[dict] = []
            try:
                from analyzers.football_markets import generate_football_extra_signals
                _alt_noh2h = await generate_football_extra_signals(
                    enriched_match,
                    str(home_team), str(away_team),
                    league, match_id, match_date, weights_version,
                )
            except Exception:
                logger.error(
                    "generate_signal(%s): error en alt markets (sin cuotas h2h)", match_id, exc_info=True
                )
            if _alt_noh2h:
                logger.info(
                    "generate_signal(%s): sin cuotas h2h, %d señales alt generadas (%s vs %s | %s)",
                    match_id, len(_alt_noh2h), home_team, away_team, league,
                )
                return _alt_noh2h
        logger.warning(
            "generate_signal(%s): sin cuotas reales de bookmaker — partido descartado (%s vs %s | %s)",
            match_id, home_team, away_team, league,
        )
        return []

    home_odds = odds_data["home_odds"]
    away_odds = odds_data["away_odds"]

    # --- 3b. Odds movement detection ---
    try:
        from analyzers.line_movement import _detect_odds_movement
        odds_movement = _detect_odds_movement(match_id)
    except Exception:
        odds_movement = {"flag": "NONE", "direction": None, "pct_change_6h": 0.0,
                        "pct_change_24h": 0.0, "timeframe": None, "message": ""}

    # --- 4. Probabilidad canónica, Edge y EV ---
    # BUG2-FIX: para fútbol con Poisson real (no sintético), usar Poisson directamente.
    # El ensemble infla sistemáticamente la prob a través de form_score/100 que puede
    # ser 0.85-0.90 para equipos en buena forma, aunque su win-rate real sea 50-60%.
    _is_real_poisson = (
        sport == "football"
        and enriched_match.get("poisson_home_win") is not None
        and not enriched_match.get("_synthetic_poisson", False)
    )
    if _is_real_poisson:
        _prob_home = float(enriched_match["poisson_home_win"])
        _prob_away = float(enriched_match.get("poisson_away_win") or 0.0)
    else:
        _prob_home = result_home["prob"]
        _prob_away = result_away["prob"]

    # Guardia de divergencia extrema DIRECCIONAL — si prob > 2.5× la implícita del
    # bookmaker, ESE lado es un underdog con edge imposible (e.g. PSG +176% EV).
    # Matemáticamente sólo un underdog puede superar el ratio (un favorito a 1.49 tiene
    # implícita 0.67 → 2.5× = 1.68 > 1, inalcanzable); se exige odds>=_DIVERGENCE_UNDERDOG_ODDS
    # por claridad y coherencia con el filtro SKIP_HIGH_DIVERGENCE.
    # ANTES (direction-blind): si CUALQUIER lado divergía → return [] descartaba el PARTIDO
    # entero, tirando también al favorito legítimo del otro lado (Croacia cayó por la
    # divergencia de Panamá). AHORA: el lado underdog que diverge se marca inelegible y se
    # excluye de la selección; el favorito del otro lado se sigue evaluando con normalidad.
    _impl_home = 1.0 / home_odds if home_odds > 1.0 else 1.0
    _impl_away = 1.0 / away_odds if away_odds > 1.0 else 1.0
    _div_home = home_odds >= _DIVERGENCE_UNDERDOG_ODDS and _prob_home > _impl_home * 2.5
    _div_away = away_odds >= _DIVERGENCE_UNDERDOG_ODDS and _prob_away > _impl_away * 2.5
    if _div_home and _div_away:
        # Ambos lados imposibles → datos rotos, descartar partido entero
        logger.warning(
            "generate_signal(%s): divergencia extrema en AMBOS lados — descartado "
            "(p_home=%.2f impl=%.2f ratio=%.1fx | p_away=%.2f impl=%.2f ratio=%.1fx) [%s vs %s | %s]",
            match_id,
            _prob_home, _impl_home, _prob_home / max(_impl_home, 0.01),
            _prob_away, _impl_away, _prob_away / max(_impl_away, 0.01),
            home_team, away_team, league,
        )
        _log_filter_block(
            "DIVERGENCE_BOTH_SIDES", match_id,
            str(home_team) if _prob_home >= _prob_away else str(away_team), league,
            str(home_team), str(away_team),
            home_odds if _prob_home >= _prob_away else away_odds, 0.0,
            {"prob_home": round(_prob_home, 4), "implied_home": round(_impl_home, 4),
             "prob_away": round(_prob_away, 4), "implied_away": round(_impl_away, 4)},
            match_date=match_date,
            prob=max(_prob_home, _prob_away),
        )
        return []
    if _div_home or _div_away:
        logger.info(
            "generate_signal(%s): divergencia extrema DIRECCIONAL — excluido lado underdog %s "
            "(p_home=%.2f impl=%.2f ratio=%.1fx | p_away=%.2f impl=%.2f ratio=%.1fx); "
            "favorito del otro lado sigue evaluándose [%s vs %s | %s]",
            match_id, home_team if _div_home else away_team,
            _prob_home, _impl_home, _prob_home / max(_impl_home, 0.01),
            _prob_away, _impl_away, _prob_away / max(_impl_away, 0.01),
            home_team, away_team, league,
        )

    edge_home = calculate_edge(_prob_home, home_odds)
    edge_away = calculate_edge(_prob_away, away_odds)
    ev_home = calculate_ev(_prob_home, home_odds)
    ev_away = calculate_ev(_prob_away, away_odds)

    logger.info(
        "generate_signal(%s): HOME %s p=%.2f @%.2f edge=%.3f ev=%.3f | AWAY %s p=%.2f @%.2f edge=%.3f ev=%.3f %s",
        match_id,
        home_team, _prob_home, home_odds, edge_home, ev_home,
        away_team, _prob_away, away_odds, edge_away, ev_away,
        "(Poisson)" if _is_real_poisson else "(ensemble)",
    )

    # --- 5. Evaluar AMBOS lados y emitir el de mayor EV que pase TODOS los filtros ---
    # FIX (return [] prematuro): antes se elegia solo el lado de mayor EV bruto; si ese
    # lado caia en un gate (AWAY gate, divergencia, extremo) el partido entero moria con
    # `return []` SIN probar el otro lado, y el favorito coherente nunca se evaluaba
    # (France/England/Spain). Ahora cada lado pasa por los MISMOS filtros (sin tocarlos) y
    # se emite el mejor superviviente. Los underdogs siguen cayendo en sus gates.
    results: list[dict] = []

    async def _eval_side(pick_home: bool) -> dict | None:
        if pick_home:
            best_edge = edge_home
            best_ev = ev_home
            best_prob = _prob_home
            best_confidence = result_home["confidence"]
            best_signals = result_home["signals"]
            best_odds = home_odds
            team_to_back = str(home_team)
        else:
            best_edge = edge_away
            best_ev = ev_away
            best_prob = _prob_away
            best_confidence = result_away["confidence"]
            best_signals = result_away["signals"]
            best_odds = away_odds
            team_to_back = str(away_team)
        # Etiqueta de lado — entra en el doc_id de filter_blocks para que los bloqueos
        # de HOME y AWAY del mismo partido no se pisen entre sí.
        _side_tag = "home" if pick_home else "away"
        # --- 5a-prev. RISING_ODDS_BLOCK ---
        # Cuota del equipo apostado subiendo >20% = el bookmaker tiene info negativa
        # (lesión, alineación débil, etc.). Una cuota en alza infla el edge aritméticamente
        # sin que haya valor real — no generar señal.
        # Cuota BAJANDO: SMART_MONEY (dinero entrando) → señal válida, no bloquear.
        _RISING_ODDS_THRESHOLD = 0.20
        _ttb_dir = "home" if team_to_back == str(home_team) else "away"
        _om_pct6  = odds_movement.get("pct_change_6h", 0.0)
        _om_pct24 = odds_movement.get("pct_change_24h", 0.0)
        _om_dir   = odds_movement.get("direction")
        # pct positivo = cuota subió; direction = hacia quién fue el dinero (opuesto al equipo con cuota alta)
        # Si direction != equipo apostado → las odds del equipo apostado están subiendo → bloquear
        _max_rising = max(_om_pct6, _om_pct24)
        if _max_rising > _RISING_ODDS_THRESHOLD and _om_dir is not None and _om_dir != _ttb_dir:
            logger.info(
                "generate_signal(%s): RISING_ODDS_BLOCK — cuota de %s subió %.1f%% "
                "(bookmaker tiene info negativa) — descartado [%s vs %s | %s]",
                match_id, team_to_back, _max_rising * 100, home_team, away_team, league,
            )
            _log_filter_block(
                "RISING_ODDS_BLOCK", match_id, team_to_back, league,
                str(home_team), str(away_team), best_odds, best_confidence,
                {"pct_change_6h": round(_om_pct6, 4), "pct_change_24h": round(_om_pct24, 4),
                 "movement_direction": _om_dir},
                side=_side_tag, match_date=match_date,
                ev=best_ev, edge=best_edge, prob=best_prob,
            )
            return None

        # --- 5a. Cap de confianza para Poisson sintético con forma en default ---
        # Si _synthetic_poisson=True (sin xG/posesión real) Y además form=50.0 (sin datos de forma),
        # la confianza del ensemble es artificialmente alta (std≈0 → conf≈1.0).
        # Cap a 0.60 para forzar bloqueo en el threshold 0.65 — idéntico a basketball_analyzer.
        # WC26/WC: exento — los equipos nacionales nunca tienen historial en football-data.org;
        # usar Poisson sintético + form default ES el flujo esperado, no un degradado temporal.
        # La divergencia extrema (germany vs curaçao) la filtra el bloque siguiente.
        # Ligas domésticas en arranque de temporada: cap más alto (_ELO_ONLY_CONF_CAP) porque
        # ahí el ELO SÍ es informativo (viene rodado de la campaña anterior) y un cap de 0.60
        # equivaldría a silenciarlas. Ver la nota de la constante para el cálculo del umbral.
        if enriched_match.get("_synthetic_poisson", False) and league not in {"WC26", "WC"}:
            _fh = float(enriched_match.get("home_form_score", 50.0))
            _fa = float(enriched_match.get("away_form_score", 50.0))
            if abs(_fh - 50.0) < 0.5 and abs(_fa - 50.0) < 0.5:
                _cap = _ELO_ONLY_CONF_CAP if league in _ELO_FALLBACK_LEAGUES else 0.60
                if best_confidence > _cap:
                    logger.info(
                        "generate_signal(%s): SYNTHETIC_DEFAULT_CAP conf %.2f→%.2f "
                        "(poisson sintético + form default) [%s vs %s | %s]",
                        match_id, best_confidence, _cap, home_team, away_team, league,
                    )
                    best_confidence = _cap

        # --- 5b. Filtro underdog extremo: umbral dinámico por liga vs rival top-6 ---
        rival_team = str(away_team) if team_to_back == str(home_team) else str(home_team)
        top6_keywords = _TOP6_KEYWORDS.get(league, [])
        _underdog_dyn = _get_filter_params()["UNDERDOG_EXTREME"]
        underdog_threshold = _underdog_dyn.get(league, _EXTREME_UNDERDOG_ODDS.get(league, 5.0))
        if best_odds > underdog_threshold and top6_keywords:
            rival_lower = rival_team.lower()
            if any(kw in rival_lower for kw in top6_keywords):
                logger.info(
                    "generate_signal(%s): señal descartada — underdog extremo (odds=%.2f > %.1f) "
                    "vs rival top-6 '%s' [%s]",
                    match_id, best_odds, underdog_threshold, rival_team, league,
                )
                _log_filter_block(
                    "UNDERDOG_EXTREME", match_id, team_to_back, league,
                    str(home_team), str(away_team), best_odds, best_confidence,
                    {"rival_team": rival_team, "threshold": underdog_threshold},
                    side=_side_tag, match_date=match_date,
                    ev=best_ev, edge=best_edge, prob=best_prob,
                )
                return None

        # --- 5c. (eliminado) Filtro rival élite: descuento -20% por rival top-3 y corte
        # bottom-6. Ambas reglas eran heurísticas de nombres/posición sin validación: el
        # descuento distorsionaba el edge que después se compara contra LEAGUE_MIN_EDGE
        # (y arrastraba edges marginales a ≤0), y el corte bottom-6 solo se aplicaba si el
        # rival casaba con una keyword hardcodeada. El contexto de tabla sigue vivo, pero
        # como penalización de confianza en 5g (rival_position_better), no como corte.

        # --- 5e. Gate AWAY basado en factores (AWAY_ROAD_FORM) ---
        # Sustituye a los tres filtros AWAY ciegos anteriores:
        #   F1 AWAY_DEAD_ZONE  — cortaba toda cuota en [2.5, 3.5)
        #   F2 AWAY_PD_FILTER  — cortaba todo visitante de LaLiga por encima de 2.5
        #   F3 AWAY_GATE_CONF  — exigía conf>0.85 fuera de las bandas <2.5 y >3.5
        # Los tres decidían mirando la cuota (o la confianza del propio modelo, que es
        # circular: es el modelo el que propone la apuesta). Ninguno miraba el único dato
        # que distingue a un visitante apostable de uno que no lo es: cómo rinde fuera.
        #
        # Criterio nuevo — el visitante tiene que demostrar dos cosas sobre su muestra
        # de partidos FUERA de casa (splits cableados en data_enricher, paso 1b):
        #   1) Solvencia absoluta: ppg >= min_ppg (1.00) y gd >= min_gd (-1.00).
        #      1.00 pt/partido fuera es rendimiento de zona de descenso a domicilio;
        #      por debajo de eso no se apuesta a que gane, dé la cuota que dé.
        #      gd -1.00 = encaja un gol neto por partido fuera.
        #   2) Solvencia relativa: el local no puede sacarle más de max_ppg_gap (0.75
        #      pt/partido) en su propio campo. 0.75 sobre 8 partidos ≈ dos victorias de
        #      diferencia: por encima de eso la ventaja de campo no es marginal.
        # Sin muestra suficiente (< min_played partidos fuera) no hay factores que mirar:
        # se cae al único criterio disponible, confianza > no_data_conf (0.70). Es más
        # permisivo que el 0.85 ciego anterior; el bloqueo se registra con reason="no_data"
        # (log AWAY_ROAD_NO_DATA) para poder medir ese tramo por separado del resto.
        _lado = "HOME" if team_to_back == str(home_team) else "AWAY"
        _ctx_road_factors: dict = {}
        if _lado == "AWAY":
            _arf = _get_filter_params().get(
                "AWAY_ROAD_FORM", _DEFAULT_FILTER_PARAMS["AWAY_ROAD_FORM"]
            )
            _min_played   = int(_arf.get("min_played", 4))
            _min_ppg      = float(_arf.get("min_ppg", 1.00))
            _max_ppg_gap  = float(_arf.get("max_ppg_gap", 0.75))
            _min_gd       = float(_arf.get("min_gd", -1.00))
            _no_data_conf = float(_arf.get("no_data_conf", 0.70))

            _road = _split_metrics(enriched_match.get("away_away_split"))
            _host = _split_metrics(enriched_match.get("home_home_split"))

            if _road is None or _road["played"] < _min_played:
                _road_n = _road["played"] if _road else 0
                if best_confidence < _no_data_conf:
                    logger.info(
                        "generate_signal(%s): AWAY_ROAD_NO_DATA — %d partidos fuera (min %d) "
                        "y conf=%.2f < %.2f [%s vs %s | %s]",
                        match_id, _road_n, _min_played, best_confidence, _no_data_conf,
                        home_team, away_team, league,
                    )
                    _log_filter_block(
                        "AWAY_ROAD_FORM", match_id, team_to_back, league,
                        str(home_team), str(away_team), best_odds, best_confidence,
                        {"reason": "no_data", "road_played": _road_n,
                         "no_data_conf": _no_data_conf},
                        side=_side_tag, match_date=match_date,
                        ev=best_ev, edge=best_edge, prob=best_prob,
                    )
                    return None
                logger.info(
                    "generate_signal(%s): AWAY sin muestra de visitante (%d partidos) — "
                    "pasa por conf=%.2f >= %.2f [%s vs %s | %s]",
                    match_id, _road_n, best_confidence, _no_data_conf,
                    home_team, away_team, league,
                )
            else:
                _road_reasons: list[str] = []
                if _road["ppg"] < _min_ppg:
                    _road_reasons.append(
                        "ppg_fuera=%.2f<%.2f" % (_road["ppg"], _min_ppg)
                    )
                if _road["gd"] < _min_gd:
                    _road_reasons.append(
                        "gd_fuera=%.2f<%.2f" % (_road["gd"], _min_gd)
                    )
                _ppg_gap = (_host["ppg"] - _road["ppg"]) if _host else None
                if _ppg_gap is not None and _ppg_gap > _max_ppg_gap:
                    _road_reasons.append(
                        "gap_local=%.2f>%.2f (local %.2f vs visitante %.2f)"
                        % (_ppg_gap, _max_ppg_gap, _host["ppg"], _road["ppg"])
                    )
                if _road_reasons:
                    logger.info(
                        "generate_signal(%s): AWAY_ROAD_FORM descartada — %s "
                        "[%s fuera: %dPJ ppg=%.2f gd=%+.2f win=%.0f%%] [%s vs %s | %s]",
                        match_id, " | ".join(_road_reasons), team_to_back,
                        _road["played"], _road["ppg"], _road["gd"], _road["win_pct"] * 100,
                        home_team, away_team, league,
                    )
                    _log_filter_block(
                        "AWAY_ROAD_FORM", match_id, team_to_back, league,
                        str(home_team), str(away_team), best_odds, best_confidence,
                        {
                            "reason": ",".join(r.split("=")[0] for r in _road_reasons),
                            "road_played": _road["played"],
                            "road_ppg": _road["ppg"],
                            "road_gd": _road["gd"],
                            "road_win_pct": _road["win_pct"],
                            "host_ppg": _host["ppg"] if _host else None,
                            "ppg_gap": round(_ppg_gap, 3) if _ppg_gap is not None else None,
                        },
                        side=_side_tag, match_date=match_date,
                        ev=best_ev, edge=best_edge, prob=best_prob,
                    )
                    return None
                logger.info(
                    "AWAY_ROAD_FORM_OK(%s): %s fuera %dPJ ppg=%.2f gd=%+.2f win=%.0f%% | "
                    "local en casa ppg=%s [%s vs %s | %s]",
                    match_id, team_to_back, _road["played"], _road["ppg"], _road["gd"],
                    _road["win_pct"] * 100,
                    ("%.2f" % _host["ppg"]) if _host else "n/d",
                    home_team, away_team, league,
                )
                _ctx_road_factors.update({
                    "road_ppg": _road["ppg"],
                    "road_gd": _road["gd"],
                    "road_win_pct": _road["win_pct"],
                })

        # --- 5f. Filtros adicionales underdogs (FIX 1) ---
        if _lado == "AWAY":
            if best_odds > 6.00:
                logger.info(
                    "generate_signal(%s): AWAY extremo descartado (odds=%.2f > 6.00) [%s vs %s | %s]",
                    match_id, best_odds, home_team, away_team, league,
                )
                _log_filter_block(
                    "AWAY_EXTREME_ODDS", match_id, team_to_back, league,
                    str(home_team), str(away_team), best_odds, best_confidence,
                    {"threshold": 6.00},
                    side=_side_tag, match_date=match_date,
                    ev=best_ev, edge=best_edge, prob=best_prob,
                )
                return None
            # (eliminado) cap de confianza a 0.70 para AWAY con odds>4.00: penalizaba dos
            # veces lo mismo — la cuota alta ya entra en el gate y en los tiers de EV.
        _sel_form = (
            enriched_match.get("home_form_score", 50.0) if team_to_back == str(home_team)
            else enriched_match.get("away_form_score", 50.0)
        ) / 100.0
        _sel_poisson = float(
            (enriched_match.get("poisson_home_win") if team_to_back == str(home_team)
             else enriched_match.get("poisson_away_win")) or 0.5
        )
        if _sel_form < 0.25 and _sel_poisson < 0.20:
            logger.info(
                "generate_signal(%s): h2h descartado — form=%.2f y poisson=%.2f del equipo seleccionado "
                "[%s | %s] — los mercados alt siguen evaluándose",
                match_id, _sel_form, _sel_poisson, team_to_back, league,
            )
            _log_filter_block(
                "LOW_FORM_POISSON", match_id, team_to_back, league,
                str(home_team), str(away_team), best_odds, best_confidence,
                {"sel_form": round(_sel_form, 4), "sel_poisson": round(_sel_poisson, 4)},
                side=_side_tag, match_date=match_date,
                ev=best_ev, edge=best_edge, prob=best_prob,
            )
            # FIX 3: guard es para 1X2; BTTS/O-U/corners no dependen del ganador, y la cola
            # de generate_signal ya los genera. _eval_side devuelve UN candidato 1X2 o None.
            return None

        # EV alto en cuotas altas no compensa cuando la probabilidad propia del modelo es baja.
        # Caso típico: Genoa @4.50 vs Milan — EV puede ser 20%+ pero Poisson 0.38 indica
        # que el equipo tiene <40% de ganar según el modelo estadístico.
        _is_real_poisson_sel = not enriched_match.get("_synthetic_poisson", False)
        if _is_real_poisson_sel and _sel_poisson < 0.35:
            logger.info(
                "generate_signal(%s): h2h descartado — poisson=%.2f < 0.35 (prob propia demasiado baja) "
                "[%s | %s] — los mercados alt siguen evaluándose",
                match_id, _sel_poisson, team_to_back, league,
            )
            _log_filter_block(
                "LOW_POISSON", match_id, team_to_back, league,
                str(home_team), str(away_team), best_odds, best_confidence,
                {"sel_poisson": round(_sel_poisson, 4), "threshold": 0.35},
                side=_side_tag, match_date=match_date,
                ev=best_ev, edge=best_edge, prob=best_prob,
            )
            # FIX 3: guard es para 1X2; BTTS/O-U/corners no dependen del ganador, y la cola
            # de generate_signal ya los genera. _eval_side devuelve UN candidato 1X2 o None.
            return None
        if _sel_poisson < 0.40 and _sel_form < 0.45:
            _conf_before_low = best_confidence
            best_confidence = round(best_confidence * 0.85, 4)
            logger.info(
                "generate_signal(%s): confianza −15%% — poisson=%.2f form=%.2f bajos "
                "(%.2f→%.2f) [%s | %s]",
                match_id, _sel_poisson, _sel_form, _conf_before_low, best_confidence,
                team_to_back, league,
            )

        # Aplicar ajuste de motivación (puede reducir o aumentar confianza)
        if _standings_confidence_adj != 1.0:
            best_confidence = round(best_confidence * _standings_confidence_adj, 4)

        # --- 5g. Contexto situacional: posición en tabla, forma comparada, momentum ---
        _ctx_penalties: list[str] = []
        # Los factores de rendimiento a domicilio que ha usado el gate 5e viajan con la
        # señal, para que la alerta y el análisis posterior vean por qué pasó.
        _ctx_factors: dict = dict(_ctx_road_factors)
        _conf_before_ctx = best_confidence

        _selected_team_id = (
            enriched_match.get("home_team_id") if team_to_back == str(home_team)
            else enriched_match.get("away_team_id")
        )
        _rival_team_id = (
            enriched_match.get("away_team_id") if team_to_back == str(home_team)
            else enriched_match.get("home_team_id")
        )

        # i) Posición en tabla: si el rival está mejor clasificado que el equipo seleccionado
        try:
            _ctx_sel_pos   = _get_table_position(_selected_team_id, league)
            _ctx_rival_pos = _get_table_position(_rival_team_id, league)
            _pos_factor, _pos_label = _table_position_penalty(_ctx_sel_pos, _ctx_rival_pos)
            if _pos_label is not None:
                best_confidence = round(best_confidence * _pos_factor, 4)
                _ctx_penalties.append(_pos_label)
        except Exception as _cpe:
            logger.debug("generate_signal(%s): error posición en tabla — %s", match_id, _cpe)

        # ii) Forma reciente comparada: si el rival tiene forma significativamente mejor
        _ctx_sel_form_score = float(
            enriched_match.get("home_form_score", 50.0) if team_to_back == str(home_team)
            else enriched_match.get("away_form_score", 50.0)
        )
        _ctx_rival_form_score = float(
            enriched_match.get("away_form_score", 50.0) if team_to_back == str(home_team)
            else enriched_match.get("home_form_score", 50.0)
        )
        if _ctx_rival_form_score > _ctx_sel_form_score + 15:
            best_confidence = round(best_confidence * 0.90, 4)
            _ctx_penalties.append(
                f"rival_form>{_ctx_rival_form_score:.0f}_vs_{_ctx_sel_form_score:.0f}(−10%)"
            )
        _ctx_factors["rival_form"] = round(_ctx_rival_form_score / 100.0, 4)

        # iii) Momentum: racha del equipo seleccionado y del rival
        _ctx_sel_streak = (
            enriched_match.get("home_streak", {}) if team_to_back == str(home_team)
            else enriched_match.get("away_streak", {})
        )
        _ctx_rival_streak = (
            enriched_match.get("away_streak", {}) if team_to_back == str(home_team)
            else enriched_match.get("home_streak", {})
        )
        _ctx_sel_streak_type  = _ctx_sel_streak.get("type", "")    if isinstance(_ctx_sel_streak, dict) else ""
        _ctx_sel_streak_count = int(_ctx_sel_streak.get("count", 0)) if isinstance(_ctx_sel_streak, dict) else 0
        _ctx_rival_streak_type  = _ctx_rival_streak.get("type", "")    if isinstance(_ctx_rival_streak, dict) else ""
        _ctx_rival_streak_count = int(_ctx_rival_streak.get("count", 0)) if isinstance(_ctx_rival_streak, dict) else 0

        if _ctx_rival_streak_type == "win" and _ctx_rival_streak_count >= 2:
            _ctx_factors["rival_momentum"] = _ctx_rival_streak_count
            _ctx_penalties.append(f"rival_momentum_{_ctx_rival_streak_count}W")

        if _ctx_sel_streak_type == "loss" and _ctx_sel_streak_count >= 2:
            best_confidence = round(best_confidence * 0.85, 4)
            _ctx_factors["bad_streak"] = _ctx_sel_streak_count
            _ctx_penalties.append(f"bad_streak_{_ctx_sel_streak_count}L(−15%)")

        # --- 5h. Ventaja de descanso comparado ---
        try:
            _home_days_r = enriched_match.get("home_days_rest")
            _away_days_r = enriched_match.get("away_days_rest")
            if _home_days_r is not None and _away_days_r is not None:
                _sel_days_r   = _home_days_r if team_to_back == str(home_team) else _away_days_r
                _rival_days_r = _away_days_r if team_to_back == str(home_team) else _home_days_r
                _rest_delta   = _rival_days_r - _sel_days_r  # positivo = rival descansó más

                logger.info(
                    "REST_ADVANTAGE(%s): home=%dd away=%dd delta=%+dd [%s vs %s | %s]",
                    match_id, _home_days_r, _away_days_r, _away_days_r - _home_days_r,
                    home_team, away_team, league,
                )
                if _rest_delta >= 3:
                    best_confidence = round(best_confidence * 0.90, 4)
                    _ctx_penalties.append(f"rival_rest+{_rest_delta}d(−10%)")
                    _ctx_factors["rest_disadvantage"] = _rest_delta
                elif _sel_days_r - _rival_days_r >= 3:
                    best_confidence = round(best_confidence * 1.05, 4)
                    _ctx_penalties.append(f"sel_rest+{_sel_days_r - _rival_days_r}d(+5%)")
                    _ctx_factors["rest_advantage"] = _sel_days_r - _rival_days_r
        except Exception as _re:
            logger.debug("generate_signal(%s): error REST_ADVANTAGE — %s", match_id, _re)

        # Log explicativo si hubo penalizaciones/bonificaciones de contexto
        if _ctx_penalties:
            logger.info(
                "CONTEXT_PENALTY(%s): conf %.2f→%.2f (%s) [%s vs %s | %s]",
                match_id, _conf_before_ctx, best_confidence,
                ", ".join(_ctx_penalties), home_team, away_team, league,
            )

        # FIX-EDGE0: si best_edge ≤ 0 no hay valor real — descartar ANTES del threshold check.
        # (El descuento ×0.80 por rival top-3 que lo motivó ya no existe; el guard se queda
        # porque edge≤0 con ev>0 sigue siendo posible y nunca es una apuesta.)
        if best_edge <= 0.0:
            logger.debug(
                "generate_signal(%s): descartado — edge=%.4f ≤ 0 [%s vs %s | %s]",
                match_id, best_edge, home_team, away_team, league,
            )
            _log_filter_block(
                "EDGE_ZERO", match_id, team_to_back, league,
                str(home_team), str(away_team), best_odds, best_confidence,
                side=_side_tag, match_date=match_date,
                ev=best_ev, edge=best_edge, prob=best_prob,
            )
            return None

        # --- 6. Umbrales de intensidad basados en EV (FIX 2 + EV) ---
        # CL/EL/ECL/WC/WC26: umbrales relajados (eliminatorias o torneo mundial, team_stats por nombre)
        _is_intl_cup = league in {"CL", "EL", "ECL", "WC", "WC26"}
        _is_fuerte    = best_ev > 0.20 and best_confidence > 0.80 and best_odds < 5.00
        _is_moderada  = best_ev > 0.12 and best_confidence > (0.65 if _is_intl_cup else 0.70) and best_odds < 6.00
        _is_detectada = best_ev > _min_edge and best_confidence > 0.65 and best_odds < (6.00 if _is_intl_cup else 4.00)

        if not (_is_fuerte or _is_moderada or _is_detectada):
            logger.info(
                "generate_signal(%s): descartado — no cumple umbral "
                "(ev=%.1f%% min_ev=%.1f%% conf=%.0f%% odds=%.2f) [%s vs %s | %s]",
                match_id, best_ev * 100, _min_edge * 100, best_confidence * 100, best_odds,
                home_team, away_team, league,
            )
            _log_filter_block(
                "BELOW_THRESHOLD", match_id, team_to_back, league,
                str(home_team), str(away_team), best_odds, best_confidence,
                {"min_ev": round(float(_min_edge), 4)},
                side=_side_tag, match_date=match_date,
                ev=best_ev, edge=best_edge, prob=best_prob,
            )
            return None

        _signal_intensity = "🔥" if _is_fuerte else ("✅" if _is_moderada else "📊")

        # (eliminado) Umbrales estrictos EV/conf para CL/EL/ECL. Eran una tercera capa de
        # umbral sobre los tiers de arriba, con números por competición sin backtest detrás
        # (CL EV>0.15+conf>0.75, EL/ECL EV>0.10+conf>0.68). El umbral por liga vive ahora
        # en un solo sitio: LEAGUE_MIN_EDGE (vía _min_edge) y los tiers de intensidad.

        _intl_strict_leagues = {"CL", "EL", "ECL"}
        # Calidad de datos: si es partial (y no es CL/EL/ECL), reducir confianza 10% y re-evaluar tiers
        if data_quality == "partial" and league not in _intl_strict_leagues:
            best_confidence = round(max(0.0, best_confidence * 0.9), 4)
            _is_fuerte    = best_ev > 0.20 and best_confidence > 0.80 and best_odds < 5.00
            _is_moderada  = best_ev > 0.12 and best_confidence > 0.65 and best_odds < 6.00
            _is_detectada = best_ev > _min_edge and best_confidence > 0.65 and best_odds < (6.00 if _is_intl_cup else 4.00)
            if not (_is_fuerte or _is_moderada or _is_detectada):
                logger.info(
                    "generate_signal(%s): descartado — data_quality=partial baja la confianza "
                    "a %.2f y ya no cumple umbral (ev=%.3f odds=%.2f) [%s vs %s | %s]",
                    match_id, best_confidence, best_ev, best_odds,
                    home_team, away_team, league,
                )
                _log_filter_block(
                    "QUALITY_PARTIAL_RECHECK", match_id, team_to_back, league,
                    str(home_team), str(away_team), best_odds, best_confidence,
                    {"min_ev": round(float(_min_edge), 4), "data_quality": data_quality},
                    side=_side_tag, match_date=match_date,
                    ev=best_ev, edge=best_edge, prob=best_prob,
                )
                return None
            _signal_intensity = "🔥" if _is_fuerte else ("✅" if _is_moderada else "📊")

        # --- 7. Contexto externo (lesiones / rotaciones) ---
        external_ctx = await _fetch_external_context(
            str(home_team), str(away_team),
            str(match_date)[:10] if match_date else "",
        )
        if external_ctx["confidence_adj"] < 1.0:
            best_confidence = round(best_confidence * external_ctx["confidence_adj"], 4)
            if best_confidence <= SPORTS_MIN_CONFIDENCE:
                logger.info(
                    "generate_signal(%s): descartado por contexto externo (conf ajustada a %.3f) — %s",
                    match_id, best_confidence, external_ctx["notes"],
                )
                _log_filter_block(
                    "EXTERNAL_CONTEXT", match_id, team_to_back, league,
                    str(home_team), str(away_team), best_odds, best_confidence,
                    {"confidence_adj": round(float(external_ctx["confidence_adj"]), 4),
                     "notes": [str(n) for n in (external_ctx.get("notes") or [])[:3]]},
                    side=_side_tag, match_date=match_date,
                    ev=best_ev, edge=best_edge, prob=best_prob,
                )
                return None

        # FIX-CONF100: cap estricto — multiplicadores acumulados (motivación + descanso)
        # pueden superar 1.0 (ej: 1.05 × 1.05 = 1.1025). Confianza nunca puede superar 99%.
        best_confidence = min(best_confidence, 0.99)

        # --- Guard de divergencia modelo-mercado DIRECCIONAL (espejo de Polymarket) ---
        # Divergencia = prob del modelo - prob implícita (1/odds). Calculada explícitamente sobre
        # best_prob/best_odds (NO best_edge, que lleva descuento ×0.80).
        # SOLO bloquea cuando el lado apostado es UNDERDOG (cuota >= _DIVERGENCE_UNDERDOG_ODDS):
        # ahí una divergencia alta indica edge inflado de longshot. En FAVORITOS claros (cuota
        # < frontera) la divergencia alta es esperable (el modelo solo está más convencido que el
        # mercado) y NO debe auto-cortar — el guard era direction-blind y tiraba favoritos buenos
        # (WR cortados 53% ≈ WR conservados 56% en la muestra de fútbol).
        _implied = (1.0 / best_odds) if best_odds > 1.0 else 1.0
        _divergence = best_prob - _implied
        _is_underdog = best_odds >= _DIVERGENCE_UNDERDOG_ODDS
        if _is_underdog and _divergence > _MAX_DIVERGENCE:
            logger.info(
                "generate_signal(%s): SKIP_HIGH_DIVERGENCE [underdog] %s @ %.2f | "
                "calculated_prob=%.3f implícita=%.3f divergencia=%.3f > %.2f — omitida "
                "(edge inflado de underdog; favoritos <%.2f exentos)",
                match_id, team_to_back, best_odds,
                best_prob, _implied, _divergence, _MAX_DIVERGENCE, _DIVERGENCE_UNDERDOG_ODDS,
            )
            _log_filter_block(
                "SKIP_HIGH_DIVERGENCE", match_id, team_to_back, league,
                str(home_team), str(away_team), best_odds, best_confidence,
                {"divergence": round(_divergence, 4), "implied": round(_implied, 4),
                 "max_divergence": _MAX_DIVERGENCE},
                side=_side_tag, match_date=match_date,
                ev=best_ev, edge=best_edge, prob=best_prob,
            )
            return None

        kelly = kelly_criterion(best_ev, best_odds)

        # Construir factors segun data_source
        if data_source == "statistical_model":
            factors = dict(best_signals)
        else:
            home_form = enriched_match.get("home_form_score", 50.0)
            away_form = enriched_match.get("away_form_score", 50.0)
            h2h_adv = enriched_match.get("h2h_advantage", 0.0)
            factors = {
                "stats_score": round(
                    (max(home_form, away_form) / 100.0 * 0.6)
                    + (abs(h2h_adv) * 0.4), 4
                ),
                "groq_estimate": best_prob,
            }
        # Añadir factores situacionales (rival_form, rival_momentum, bad_streak)
        factors.update(_ctx_factors)

        prediction = {
            "match_id": match_id,
            "home_team": str(home_team),
            "away_team": str(away_team),
            "sport": sport,
            "league": league,
            "market_type": "h2h",
            "data_source": data_source,
            "match_date": match_date,
            "team_to_back": team_to_back,
            "bookmaker": odds_data["bookmaker"],
            "odds": best_odds,
            "calculated_prob": best_prob,
            "edge": best_edge,
            "ev": round(best_ev, 4),
            "confidence": best_confidence,
            "kelly_fraction": kelly,
            "factors": factors,
            "signals": best_signals,
            "elo_sufficient": elo_sufficient,
            "h2h_sufficient": enriched_match.get("h2h_sufficient", True),
            "odds_source": odds_data.get("source", "theoddsapi"),
            "weights_version": weights_version,
            "poisson_fit": enriched_match.get("poisson_fit"),
            "created_at": datetime.now(timezone.utc),
            "result": None,
            "correct": None,
            "error_type": None,
            "external_context": external_ctx["notes"],
            "odds_movement": odds_movement,
            "intensity": _signal_intensity,
            # mínimo de EV aplicado a esta señal (max(config, Firestore) de su liga)
            "min_ev": round(float(_min_edge), 4),
        }


        return prediction

    # Orden de lados: excluir el lado underdog marcado con divergencia extrema (igual que
    # antes — _div_home/_div_away ya lo decidieron arriba); en caso normal, evaluar ambos.
    if _div_away:
        _sides_to_try = [True]      # away underdog inflado -> solo favorito home
    elif _div_home:
        _sides_to_try = [False]     # home underdog inflado -> solo favorito away
    else:
        _sides_to_try = [True, False]
    _candidates: list[dict] = []
    for _ph in _sides_to_try:
        _cand = await _eval_side(_ph)
        if isinstance(_cand, dict):
            _candidates.append(_cand)
        elif _cand is not None:
            # _eval_side devuelve UN candidato o None. Si alguna rama devuelve otra cosa
            # (p.ej. una lista de señales alt), el max() de abajo revienta y se pierde el
            # partido entero: descartar y dejar constancia en vez de tumbar el análisis.
            logger.error(
                "generate_signal(%s): _eval_side(pick_home=%s) devolvió %s en vez de dict|None "
                "— candidato ignorado",
                match_id, _ph, type(_cand).__name__,
            )
    prediction = max(_candidates, key=lambda p: p["ev"]) if _candidates else None

    if prediction is not None:
        try:
            col("predictions").document(match_id).set(prediction)
            logger.info(
                "generate_signal(%s): %s @ %.2f | edge=%.1f%% ev=%.1f%% conf=%.0f%% kelly=%.1f%% | odds_movement=%s",
                match_id, prediction["team_to_back"], prediction["odds"],
                prediction["edge"] * 100, prediction["ev"] * 100,
                prediction["confidence"] * 100, prediction["kelly_fraction"] * 100,
                odds_movement.get("flag", "NONE"),
            )
        except Exception:
            logger.error("generate_signal(%s): error guardando prediction", match_id, exc_info=True)

        if prediction["ev"] > SPORTS_ALERT_EDGE:
            actually_sent, is_shadow = await _send_telegram_alert(_build_alert_payload(prediction, enriched_match))
            if actually_sent:
                try:
                    col("predictions").document(match_id).update({"alerted": True})
                except Exception:
                    logger.error("generate_signal(%s): error marcando alerted=True", match_id, exc_info=True)
            elif is_shadow:
                try:
                    col("predictions").document(match_id).update({"shadow": True})
                except Exception:
                    logger.error("generate_signal(%s): error marcando shadow=True", match_id, exc_info=True)

        results.append(prediction)

    # --- Señal de totals (solo fútbol con modelo Poisson) ---
    sport_key = _ODDS_SPORT_MAP.get(league, "")
    if sport_key in _FOOTBALL_SPORT_KEYS:
        totals_probs = _calculate_totals_prob(enriched_match)
        if totals_probs:
            totals_odds = None
            # Buscar totals en el evento cacheado de The Odds API
            cached_league = _LEAGUE_ODDS_CACHE.get(sport_key)
            if cached_league:
                _, events = cached_league
                for ev in events:
                    ah = ev.get("home_team", "")
                    aa = ev.get("away_team", "")
                    if _teams_match(str(home_team), ah) and _teams_match(str(away_team), aa):
                        totals_odds = _parse_totals_event(ev)
                        break

            if totals_odds:
                line = totals_odds["line"]
                over_p = totals_probs["over_prob"]
                under_p = totals_probs["under_prob"]
                over_edge = calculate_edge(over_p, totals_odds["over_odds"])
                under_edge = calculate_edge(under_p, totals_odds["under_odds"])
                over_ev_t = calculate_ev(over_p, totals_odds["over_odds"])
                under_ev_t = calculate_ev(under_p, totals_odds["under_odds"])

                if over_ev_t >= under_ev_t and over_ev_t > _min_edge:
                    sel, sel_prob, sel_odds, sel_edge, sel_ev_t = "Over", over_p, totals_odds["over_odds"], over_edge, over_ev_t
                elif under_ev_t > over_ev_t and under_ev_t > _min_edge:
                    sel, sel_prob, sel_odds, sel_edge, sel_ev_t = "Under", under_p, totals_odds["under_odds"], under_edge, under_ev_t
                else:
                    sel = None

                if sel:
                    sel_confidence = round(min(0.99, sel_prob), 4)
                    if sel_confidence >= _ALT_MARKET_MIN_CONF:
                        sel_kelly = kelly_criterion(sel_ev_t, sel_odds)
                        totals_pred = {
                            "match_id": f"{match_id}_totals",
                            "home_team": str(home_team),
                            "away_team": str(away_team),
                            "sport": sport,
                            "league": league,
                            "market_type": "totals",
                            "selection": f"{sel} {line}",
                            "line": line,
                            "bookmaker": totals_odds["bookmaker"],
                            "odds": sel_odds,
                            "calculated_prob": sel_prob,
                            "edge": sel_edge,
                            "ev": round(sel_ev_t, 4),
                            "min_ev": round(float(_min_edge), 4),
                            "confidence": sel_confidence,
                            "kelly_fraction": sel_kelly,
                            "factors": {
                                "expected_total": totals_probs["expected_total"],
                                "home_xg": enriched_match.get("home_xg"),
                                "away_xg": enriched_match.get("away_xg"),
                            },
                            "signals": {},
                            "data_source": "poisson_totals",
                            "match_date": match_date,
                            "weights_version": weights_version,
                            "poisson_fit": enriched_match.get("poisson_fit"),
                            "created_at": datetime.now(timezone.utc),
                            "result": None,
                            "correct": None,
                            "error_type": None,
                        }
                        try:
                            col("predictions").document(f"{match_id}_totals").set(totals_pred)
                            logger.info(
                                "generate_signal(%s): %s %.1f @ %.2f | edge=%.1f%% ev=%.1f%% conf=%.0f%%",
                                match_id, sel, line, sel_odds, sel_edge * 100, sel_ev_t * 100, sel_confidence * 100,
                            )
                        except Exception:
                            logger.error("generate_signal(%s): error guardando totals prediction", match_id, exc_info=True)

                        if sel_ev_t > SPORTS_ALERT_EDGE:
                            totals_payload = {**totals_pred, "match_date": str(totals_pred.get("match_date", "")[:16] if totals_pred.get("match_date") else "?"),
                                              "prediction_id": f"{match_id}_totals", "base_match_id": match_id}
                            actually_sent, is_shadow_t = await _send_telegram_alert(totals_payload)
                            if actually_sent:
                                try:
                                    col("predictions").document(f"{match_id}_totals").update({"alerted": True})
                                except Exception:
                                    pass
                            elif is_shadow_t:
                                try:
                                    col("predictions").document(f"{match_id}_totals").update({"shadow": True})
                                except Exception:
                                    pass

                        results.append(totals_pred)

    # --- Señales BTTS, OU 2.5, AH -0.5 desde odds-api.io all_markets ---
    if sport_key in _FOOTBALL_SPORT_KEYS:
        _odds_src = odds_data.get("source") if odds_data else None
        _all_mkt: dict = {}
        if _odds_src == "oddsapiio" and odds_data:
            _all_mkt = odds_data.get("all_markets", {})
            logger.info(
                "EXTRA_MARKETS_CHECK(%s): source=oddsapiio all_markets_keys=%s",
                match_id, list(_all_mkt.keys()),
            )
        else:
            # Cuotas desde Firestore/The Odds API: buscar en caché en memoria de oddsapiio
            _oaio_cached = _ODDSAPIIO_CACHE.get(league)
            if _oaio_cached:
                _, _oaio_evs, _oaio_err = _oaio_cached
                if not _oaio_err:
                    for _oaio_ev in _oaio_evs:
                        if (_teams_match(str(home_team), _oaio_ev.get("home_team", "")) and
                                _teams_match(str(away_team), _oaio_ev.get("away_team", ""))):
                            _all_mkt = _oaio_ev.get("markets", {})
                            logger.info(
                                "EXTRA_MARKETS_CACHE_LOOKUP(%s): source=%s → "
                                "encontrado en _ODDSAPIIO_CACHE[%s], all_markets_keys=%s",
                                match_id, _odds_src, league, list(_all_mkt.keys()),
                            )
                            break
            if not _all_mkt:
                logger.info(
                    "EXTRA_MARKETS_SKIP(%s): source=%s, no en _ODDSAPIIO_CACHE[%s] "
                    "— BTTS/OU/AH no disponibles",
                    match_id, _odds_src, league,
                )
        if _all_mkt:
            try:
                extra_oaio = await _generate_oddsapiio_extra_signals(
                    enriched_match, _all_mkt, match_id,
                    str(home_team), str(away_team),
                    league, sport, match_date, weights_version,
                )
                results.extend(extra_oaio)
            except Exception:
                logger.error("generate_signal(%s): error en oddsapiio extra signals", match_id, exc_info=True)

    # --- Señales extra de fútbol (BTTS, Double Chance, AH, Totals 3.5) ---
    if sport_key in _FOOTBALL_SPORT_KEYS:
        try:
            from analyzers.football_markets import generate_football_extra_signals
            extra = await generate_football_extra_signals(
                enriched_match,
                str(home_team), str(away_team),
                league, match_id, match_date, weights_version,
            )
            results.extend(extra)
        except Exception:
            logger.error("generate_signal(%s): error en football_markets", match_id, exc_info=True)

    return results


async def _generate_poisson_signal(
    enriched_match: dict,
    match_id: str,
    home_team: str,
    away_team: str,
    league: str,
    sport: str,
    match_date,
    weights_version: int,
    result_home: dict,
    result_away: dict,
) -> list[dict]:
    """
    Fallback cuando TODAS las APIs de odds están agotadas.
    Genera señal basada únicamente en el modelo Poisson propio.

    Sin bookmaker odds no hay edge real calculable, pero el modelo puede
    identificar un favorito claro con alta confianza. La señal se marca como
    'poisson_synthetic' y 'validated: False' para que el usuario sepa que
    NO es una value bet verificada contra cuotas reales.

    Threshold más alto que el normal: confianza > 0.72 y probabilidad > 0.62.
    """
    SYNTHETIC_MIN_CONFIDENCE = 0.72
    SYNTHETIC_MIN_PROB = 0.62

    prob_home = result_home["prob"]
    prob_away = result_away["prob"]
    conf_home = result_home["confidence"]
    conf_away = result_away["confidence"]

    # Elegir el lado más fuerte
    if prob_home >= prob_away:
        best_prob, best_conf, team_to_back = prob_home, conf_home, home_team
    else:
        best_prob, best_conf, team_to_back = prob_away, conf_away, away_team

    if best_conf < SYNTHETIC_MIN_CONFIDENCE or best_prob < SYNTHETIC_MIN_PROB:
        return []

    # Cuota sintética: 1/prob sin vig (no representa precio de mercado real)
    synthetic_odds = round(1.0 / max(best_prob, 0.01), 2)

    prediction = {
        "match_id": match_id,
        "home_team": home_team,
        "away_team": away_team,
        "sport": sport,
        "league": league,
        "market_type": "h2h",
        "data_source": "poisson_only",
        "odds_source": "poisson_synthetic",
        "validated": False,
        "match_date": match_date,
        "team_to_back": team_to_back,
        "bookmaker": None,
        "odds": synthetic_odds,
        "calculated_prob": round(best_prob, 4),
        "edge": None,
        "confidence": round(best_conf, 4),
        "kelly_fraction": 0.0,
        "factors": result_home["signals"] if prob_home >= prob_away else result_away["signals"],
        "signals": {},
        "weights_version": weights_version,
        "poisson_fit": enriched_match.get("poisson_fit"),
        "created_at": datetime.now(timezone.utc),
        "result": None,
        "correct": None,
        "error_type": None,
    }

    try:
        col("predictions").document(f"{match_id}_synthetic").set(prediction)
    except Exception:
        logger.error("_generate_poisson_signal(%s): error guardando en Firestore", match_id, exc_info=True)

    logger.info(
        "generate_signal(%s): POISSON_SYNTHETIC — %s p=%.2f conf=%.0f%% (sin odds externas, sin alerta)",
        match_id, team_to_back, best_prob, best_conf * 100,
    )

    # Sin alerta Telegram: señal sintética sin validación de bookmaker → edge=None → descartada
    return [prediction]


def _get_weights_version() -> int:
    """Lee la version actual de model_weights. Devuelve 0 si no existe."""
    try:
        data = _current_weights_doc()
        if data is not None:
            return int(data.get("version", 0))
    except Exception:
        pass
    return 0


_MARKET_EMOJI: dict[str, str] = {
    "h2h": "⚽", "totals_2.5": "📊", "totals_1.5": "📊", "totals_3.5": "📊",
    "totals_4.5": "📊", "btts": "🔄", "double_chance": "🎯",
    "asian_handicap": "📐", "result_and_goals": "🔢", "draw_no_bet": "🚫",
    "european_handicap": "📏", "ht_totals_0.5": "⏱️", "ht_totals_1.5": "⏱️",
    "ht_ft": "⏱️", "home_team_goals": "⚽", "away_team_goals": "⚽",
    "first_scorer": "🥅", "anytime_scorer": "🥅", "anytime_assist": "🎯",
    "corners_1x2": "📐", "bookings_1x2": "🟨", "tennis_total_games": "🎾",
    "tennis_game_handicap": "🎾", "basketball_h1_spread": "🏀",
    "basketball_h1_totals": "🏀", "basketball_q1_totals": "🏀",
    "set_handicap": "🎾", "total_sets": "🎾", "spread": "🏀", "totals": "🏀",
}


def _intensity_emoji(ev: float) -> str:
    """Tier de intensidad sobre EV — la misma magnitud con la que decide el gate. Los cortes
    viven en shared/signal_tier (los mismos para la alerta, el historial y el informe)."""
    from shared.signal_tier import emoji_from_ev
    return emoji_from_ev(ev)


def _build_alert_payload(prediction: dict, enriched_match: dict) -> dict:
    """Construye el payload de alerta con los campos del formato Telegram."""
    signals = prediction.get("signals", prediction.get("factors", {}))
    market  = prediction.get("market_type", prediction.get("market", "h2h"))
    # Fallback de intensidad sobre EV, no sobre edge: es EV lo que compara el motor
    # contra los tiers y contra SPORTS_ALERT_EDGE.
    _ev_raw = prediction.get("ev")
    _ev     = float(_ev_raw) if _ev_raw is not None else float(prediction.get("edge", 0))
    return {
        **prediction,
        # alerts_sent guarda qué predicción y qué partido se enviaron (fuente de verdad
        # de lo alertado). En mercados alternativos match_id ya es el id del doc
        # ("{match}_btts"...); quien guarde con otro id lo pasa en prediction_id.
        "prediction_id": prediction.get("prediction_id") or prediction.get("match_id"),
        "base_match_id": (prediction.get("base_match_id") or enriched_match.get("match_id")
                          or prediction.get("match_id")),
        "home_team":    prediction.get("home_team", ""),
        "away_team":    prediction.get("away_team", ""),
        "match_date":   str(prediction.get("match_date", ""))[:16],
        "sport":        prediction.get("sport", "football"),
        "market_type":  market,
        "market_emoji": prediction.get("market_emoji") or _MARKET_EMOJI.get(market, "📊"),
        "intensity":    prediction.get("intensity") or _intensity_emoji(_ev),
        "poisson":      signals.get("poisson"),
        "elo":          signals.get("elo"),
        "form":         signals.get("form"),
        "h2h":          signals.get("h2h"),
        "created_at":   datetime.now(timezone.utc).isoformat(),
    }
