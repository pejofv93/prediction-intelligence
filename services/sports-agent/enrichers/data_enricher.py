"""
Orquestador de enrichers — combina Poisson, ELO, forma, H2H y cuotas.
Lee upcoming_matches de Firestore y escribe enriched_matches completos.

Flujo por partido:
  1. team_stats (home + away) → form_score, streak, raw_matches
  2. raw_matches → fit_attack_defense → predict_match_probs (Poisson — solo futbol)
  3. team_elo → elo_win_probability (solo futbol)
  4. h2h_data → h2h_advantage (corrigiendo perspectiva segun canonical pair_key)
  5. odds_cache → odds_opening, odds_current, odds_movement
  6. Escribe enriched_matches en Firestore
"""
import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from google.cloud.firestore_v1.base_query import FieldFilter

from shared.config import MIN_MATCHES_TO_FIT, SUPPORTED_FOOTBALL_LEAGUES
from shared.firestore_client import col, iter_all

from enrichers.poisson_model import (
    FIT_VERSION, fit_attack_defense, predict_match_probs, predict_match_probs_from_xg,
)
from enrichers.elo_rating import elo_win_probability, get_team_elo, expected_score, HOME_ADVANTAGE, DEFAULT_ELO


# Versión del esquema de enriched_matches. Se sube cada vez que enrich_match empieza a
# escribir campos nuevos: run_enrichment re-enriquece cualquier doc con una versión menor,
# sin esperar a que caduque por la ventana de 6h.
# Sin esto, un campo nuevo tarda horas en aparecer y mientras tanto el motor lee el doc
# viejo sin darse cuenta — el gate AWAY_ROAD_FORM habría caído en la rama "sin muestra"
# para todos los partidos ya enriquecidos, midiendo el fallback en vez del gate.
#   1 → esquema previo
#   2 → añade home_home_split / home_away_split / away_home_split / away_away_split
_ENRICH_SCHEMA_VERSION: int = 2


def _resolve_elo(team_id, team_name: str = "") -> float:
    """
    Lee ELO de team_elo/{team_id}. Para selecciones WC26 con ID sf_XXXX,
    hace fallback a team_elo/wc_{name} donde init_wc26_national_elos guarda los ELO FIFA.
    """
    elo = get_team_elo(team_id)
    if elo == DEFAULT_ELO and isinstance(team_id, str) and team_id.startswith("sf_") and team_name:
        wc_id = f"wc_{team_name.lower().replace(' ', '_')}"
        wc_elo = get_team_elo(wc_id)
        if wc_elo != DEFAULT_ELO:
            return wc_elo
    return elo

logger = logging.getLogger(__name__)

# Ligas de futbol conocidas (para deteccion automatica de deporte)
_FOOTBALL_LEAGUE_CODES = set(SUPPORTED_FOOTBALL_LEAGUES.keys())

# Mapping de palabras clave en league → sport
_LEAGUE_SPORT_MAP = {
    "NBA": "nba",
    "NFL": "nfl",
    "MLB": "mlb",
    "NHL": "nhl",
    "UFC": "mma",
    "MMA": "mma",
    "ATP": "tennis",
    "WTA": "tennis",
    "TENNIS": "tennis",
}


def _detect_sport(match: dict) -> str:
    """Detecta el deporte del partido a partir del campo league."""
    league = match.get("league", "")
    if league in _FOOTBALL_LEAGUE_CODES:
        return "football"
    league_upper = league.upper()
    for keyword, sport in _LEAGUE_SPORT_MAP.items():
        if keyword in league_upper:
            return sport
    # Si no se reconoce, asumir futbol por defecto
    return "football"


# --- Ventana de enriquecimiento -------------------------------------------------
# Solo se enriquecen partidos que arrancan dentro de esta ventana. run_analyze ya
# solo consume ~7d; sin este tope, run_enrichment procesaba TODOS los SCHEDULED/TIMED
# (1181 y subiendo con la siembra UEFA) → cruzaba el timeout del workflow. Con la
# ventana el runtime es función de la densidad de calendario, no del archivo.
_ENRICH_HORIZON_DAYS = 10

# 'partial' = a la vez anterior faltaba team_stats o falló un modelo. Antes se
# re-enriquecía en CADA pasada; para UEFA el hueco es estructural (los team_id de
# allsportsapi2 no casan con team_stats domésticos) → nunca converge a 'full' y el
# working set solo crece. Ahora reintenta en esta cadencia (por si el colector trae
# los stats más tarde) en vez de cada run.
_PARTIAL_RETRY_INTERVAL = timedelta(hours=24)

# Índice {nombre_normalizado: doc_id} de team_stats, cacheado a nivel de módulo.
_TEAM_STATS_INDEX_TTL = timedelta(minutes=30)
_team_stats_name_index: dict | None = None
_team_stats_name_index_at: datetime | None = None


def _normalize_team_name(name: str) -> str:
    """Slug para búsqueda por nombre: minúsculas, solo alfanumérico."""
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _canonical_pair(a, b):
    """Par ordenado (t1, t2) para el pair_key de h2h_data.

    Ordena numéricamente cuando ambos ids son enteros (comportamiento histórico,
    para no romper los pair_key ya escritos) y por string solo cuando hay ids
    mezclados int/str — equipos UEFA de allsportsapi2 —, que antes reventaban
    enrich_match entero con TypeError en min()/max().
    """
    if not a or not b:
        return 0, 0
    try:
        ia, ib = int(a), int(b)
        return (ia, ib) if ia <= ib else (ib, ia)
    except (TypeError, ValueError):
        sa, sb = str(a), str(b)
        return (sa, sb) if sa <= sb else (sb, sa)


def _kickoff_within_horizon(match: dict, now: datetime, horizon: datetime) -> bool:
    """True si el partido arranca en [ahora-1d, horizonte] o si no hay fecha legible
    (mejor enriquecer de más que perder una señal por un campo de fecha raro)."""
    raw = match.get("match_date") or match.get("date")
    if not raw:
        return True
    try:
        if isinstance(raw, str):
            dt = datetime.fromisoformat(raw[:10]).replace(tzinfo=timezone.utc)
        elif hasattr(raw, "tzinfo"):
            dt = raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
        else:
            return True
    except Exception:
        return True
    return (now - timedelta(days=1)) <= dt <= horizon


def _get_team_stats_name_index() -> dict:
    """Índice {nombre_normalizado: doc_id} de team_stats, construido una vez y
    cacheado 30 min. Antes _find_team_stats_by_name hacía un stream() completo de
    team_stats POR CADA equipo internacional sin match de id, en cada run — O(n·m).

    Paginado (shared.firestore_client.iter_all): team_stats tiene 2.245 docs y
    creciendo — un .stream() sin límite es el mismo patrón que causó el 504 de
    calculate_metrics/_alerted_poly_ids; la caché de 30 min baja la frecuencia
    pero no elimina el riesgo cuando sí toca reconstruirlo."""
    global _team_stats_name_index, _team_stats_name_index_at
    now = datetime.now(timezone.utc)
    if (
        _team_stats_name_index is not None
        and _team_stats_name_index_at is not None
        and now - _team_stats_name_index_at < _TEAM_STATS_INDEX_TTL
    ):
        return _team_stats_name_index
    idx: dict = {}
    try:
        for doc in iter_all("team_stats"):
            d = doc.to_dict() or {}
            stored = _normalize_team_name(d.get("team_name", ""))
            if stored:
                idx.setdefault(stored, doc.id)
    except Exception:
        logger.warning("_get_team_stats_name_index: error construyendo índice", exc_info=True)
        return _team_stats_name_index or {}
    _team_stats_name_index = idx
    _team_stats_name_index_at = now
    return idx


def _find_team_stats_id_by_name(team_name: str) -> str | None:
    """doc_id de team_stats cuyo team_name normalizado casa (exacto o substring ≥5
    chars) con team_name. Usa el índice cacheado — cero I/O de Firestore por llamada."""
    needle = _normalize_team_name(team_name)
    if len(needle) < 5:
        return None
    idx = _get_team_stats_name_index()
    if needle in idx:
        return idx[needle]
    for stored, doc_id in idx.items():
        if len(stored) >= 5 and (needle in stored or stored in needle):
            return doc_id
    return None


async def enrich_match(match: dict) -> dict:
    """
    Orquesta todos los enrichers para un partido.
    Input: documento de upcoming_matches.
    Output: enriched_match guardado en Firestore coleccion enriched_matches.

    Para futbol: Poisson bivariado + ELO + forma + H2H + cuotas.
    Para otros deportes: forma + H2H + cuotas (sin Poisson ni ELO).
    """
    match_id = str(match.get("match_id", ""))
    home_id: int | None = match.get("home_team_id")
    away_id: int | None = match.get("away_team_id")
    sport = match.get("sport") or _detect_sport(match)
    league = match.get("league", "")

    is_football = sport == "football"
    data_quality = "full"

    logger.debug("enrich_match: %s (%s) — %s vs %s", match_id, sport, home_id, away_id)

    # --- 1-4. Reads en paralelo: team_stats ×2 + h2h_data + odds_cache ---
    canonical_t1, canonical_t2 = _canonical_pair(home_id, away_id)
    pair_key = f"{canonical_t1}_{canonical_t2}"

    loop = asyncio.get_event_loop()

    # Ligas europeas donde los team_ids de la competición pueden diferir de los domésticos
    _INTL_LEAGUES = {"CL", "EL", "ECL", "EC", "WC", "WC26", "NL", "WCQ"}

    def _get(collection: str, doc_id: str):
        if not doc_id:
            return None
        return col(collection).document(doc_id).get()

    try:
        home_doc, away_doc, h2h_doc, odds_doc = await asyncio.gather(
            loop.run_in_executor(None, _get, "team_stats", str(home_id) if home_id else ""),
            loop.run_in_executor(None, _get, "team_stats", str(away_id) if away_id else ""),
            loop.run_in_executor(None, _get, "h2h_data", pair_key),
            loop.run_in_executor(None, _get, "odds_cache", match_id),
        )
    except Exception:
        logger.error("enrich_match(%s): error en reads paralelos", match_id, exc_info=True)
        home_doc = away_doc = h2h_doc = odds_doc = None

    # --- 1. team_stats — con fallback por nombre para ligas internacionales ---
    home_stats: dict = {}
    away_stats: dict = {}

    if home_doc is not None:
        if home_doc.exists:
            home_stats = home_doc.to_dict() or {}
        elif home_id:
            logger.warning("enrich_match(%s): sin team_stats para home_id=%s", match_id, home_id)
            # Fallback por nombre en ligas internacionales (CL/EL/ECL: team_id puede diferir)
            if league in _INTL_LEAGUES:
                home_name = match.get("home_team", match.get("home_team_name", ""))
                fb_id = await loop.run_in_executor(None, _find_team_stats_id_by_name, home_name)
                fb_doc = await loop.run_in_executor(None, _get, "team_stats", fb_id) if fb_id else None
                if fb_doc is not None and fb_doc.exists:
                    home_stats = fb_doc.to_dict() or {}
                    logger.info(
                        "enrich_match(%s): home team_stats fallback por nombre '%s' → id=%s",
                        match_id, home_name, fb_id,
                    )
                else:
                    data_quality = "partial"
            else:
                data_quality = "partial"

    if away_doc is not None:
        if away_doc.exists:
            away_stats = away_doc.to_dict() or {}
        elif away_id:
            logger.warning("enrich_match(%s): sin team_stats para away_id=%s", match_id, away_id)
            if league in _INTL_LEAGUES:
                away_name = match.get("away_team", match.get("away_team_name", ""))
                fb_id = await loop.run_in_executor(None, _find_team_stats_id_by_name, away_name)
                fb_doc = await loop.run_in_executor(None, _get, "team_stats", fb_id) if fb_id else None
                if fb_doc is not None and fb_doc.exists:
                    away_stats = fb_doc.to_dict() or {}
                    logger.info(
                        "enrich_match(%s): away team_stats fallback por nombre '%s' → id=%s",
                        match_id, away_name, fb_id,
                    )
                else:
                    data_quality = "partial"
            else:
                data_quality = "partial"

    # --- 1b. Splits local/visitante ---
    # team_stats guarda dos bloques {played, won, drawn, lost, goals_for, goals_against}:
    # "home_stats" = rendimiento del equipo jugando EN CASA, "away_stats" = jugando FUERA.
    # Estaban calculados y guardados desde siempre, pero nunca llegaban al enriched_match,
    # así que el motor no podía preguntar lo único que importa en una apuesta a visitante:
    # ¿este equipo rinde fuera? Se copian en crudo (played/won/drawn/lost/goles) y las
    # métricas derivadas se calculan en el motor, para poder recalibrarlas sin re-enriquecer.
    def _clean_split(raw) -> dict:
        if not isinstance(raw, dict):
            return {}
        out: dict = {}
        for k in ("played", "won", "drawn", "lost", "goals_for", "goals_against"):
            v = raw.get(k)
            if v is not None:
                try:
                    out[k] = int(v)
                except (TypeError, ValueError):
                    continue
        return out if out.get("played") else {}

    home_home_split = _clean_split(home_stats.get("home_stats"))
    home_away_split = _clean_split(home_stats.get("away_stats"))
    away_home_split = _clean_split(away_stats.get("home_stats"))
    away_away_split = _clean_split(away_stats.get("away_stats"))

    # --- 2. Form score y racha ---
    home_form_score = float(home_stats.get("form_score", 50.0))
    away_form_score = float(away_stats.get("form_score", 50.0))
    home_streak = home_stats.get("streak", {"type": "draw", "count": 0})
    away_streak = away_stats.get("streak", {"type": "draw", "count": 0})

    # Corners reales desde Sofascore (None si aún no recopilados → proxy xG en engine)
    home_avg_corners_for = home_stats.get("avg_corners_for")
    home_avg_corners_against = home_stats.get("avg_corners_against")
    away_avg_corners_for = away_stats.get("avg_corners_for")
    away_avg_corners_against = away_stats.get("avg_corners_against")

    # --- 2b. Fatiga: días desde el último partido ---
    _match_date_ref: datetime | None = None
    try:
        _md_raw = match.get("match_date") or match.get("date")
        if _md_raw:
            if isinstance(_md_raw, str):
                _match_date_ref = datetime.fromisoformat(_md_raw[:10]).replace(tzinfo=timezone.utc)
            elif hasattr(_md_raw, "tzinfo"):
                _match_date_ref = _md_raw if _md_raw.tzinfo else _md_raw.replace(tzinfo=timezone.utc)
    except Exception:
        pass

    def _days_since_last(raw_matches: list, ref: datetime) -> int | None:
        """Días entre ref y el partido más reciente anterior a ref."""
        candidates = []
        for _rm in raw_matches:
            _d = _rm.get("match_date") or _rm.get("date")
            if not _d:
                continue
            try:
                if isinstance(_d, str):
                    _dt = datetime.fromisoformat(_d[:10]).replace(tzinfo=timezone.utc)
                elif hasattr(_d, "tzinfo"):
                    _dt = _d if _d.tzinfo else _d.replace(tzinfo=timezone.utc)
                else:
                    continue
                if _dt < ref:
                    candidates.append(_dt)
            except Exception:
                continue
        return (ref - max(candidates)).days if candidates else None

    home_days_rest: int | None = None
    away_days_rest: int | None = None
    if _match_date_ref is not None:
        try:
            home_days_rest = _days_since_last(home_stats.get("raw_matches", []), _match_date_ref)
            away_days_rest = _days_since_last(away_stats.get("raw_matches", []), _match_date_ref)
        except Exception:
            logger.debug("enrich_match(%s): error calculando days_rest", match_id)

    # --- 3. H2H advantage ---
    h2h_advantage = 0.0
    h2h_sufficient = False  # True solo si hay partidos H2H reales almacenados
    if h2h_doc is not None and h2h_doc.exists and home_id and away_id:
        try:
            h2h_doc_data = h2h_doc.to_dict()
            stored_advantage = h2h_doc_data.get("h2h_advantage", 0.0)
            h2h_matches_stored = h2h_doc_data.get("matches", [])
            h2h_sufficient = len(h2h_matches_stored) > 0
            h2h_advantage = float(stored_advantage) if home_id == canonical_t1 else -float(stored_advantage)
            if not h2h_sufficient:
                logger.debug(
                    "enrich_match(%s): h2h_data existe pero sin partidos reales — h2h_insufficient",
                    match_id,
                )
        except Exception:
            logger.error("enrich_match(%s): error procesando h2h_data", match_id, exc_info=True)
            data_quality = "partial"

    # --- 4. Cuotas desde odds_cache ---
    odds_opening: dict = {}
    odds_current: dict = {}

    if odds_doc is not None and odds_doc.exists:
        try:
            od = odds_doc.to_dict()
            home_c = od.get("home_odds")
            draw_c = od.get("draw_odds")
            away_c = od.get("away_odds")
            home_o = od.get("opening_home_odds")
            draw_o = od.get("opening_draw_odds")
            away_o = od.get("opening_away_odds")
            if home_c and away_c:
                odds_opening = {
                    "home": float(home_o or home_c),
                    "draw": float(draw_o or draw_c or 3.2),
                    "away": float(away_o or away_c),
                }
                odds_current = {
                    "home": float(home_c),
                    "draw": float(draw_c or 3.2),
                    "away": float(away_c),
                }
            else:
                data_quality = "partial"
        except Exception:
            logger.error("enrich_match(%s): error procesando odds_cache", match_id, exc_info=True)
            data_quality = "partial"
    else:
        data_quality = "partial"

    # --- 5. Movimiento de cuotas (derivado del odds_doc ya leído — sin read adicional) ---
    odds_movement = 0.0
    try:
        if odds_doc is not None and odds_doc.exists:
            od = odds_doc.to_dict()
            home_odds = od.get("home_odds")
            opening_home_odds = od.get("opening_home_odds")
            if home_odds and opening_home_odds and opening_home_odds != 0:
                odds_movement = round((home_odds - opening_home_odds) / opening_home_odds, 4)
    except Exception:
        logger.error("enrich_match(%s): error calculando odds_movement", match_id, exc_info=True)

    # --- 6. Poisson + ELO (solo futbol) ---
    poisson_home_win: float | None = None
    poisson_draw: float | None = None
    poisson_away_win: float | None = None
    home_xg: float | None = None
    away_xg: float | None = None
    poisson_fit: str | None = None  # versión del ajuste si hay Poisson real
    elo_home_win_prob: float | None = None
    home_elo: float | None = None
    away_elo: float | None = None

    if is_football and home_id and away_id:
        # Poisson bivariado — solo si ambos equipos tienen datos reales suficientes
        try:
            home_raw = home_stats.get("raw_matches", [])
            away_raw = away_stats.get("raw_matches", [])
            home_raw_count = len(home_raw)
            away_raw_count = len(away_raw)

            if home_raw_count < MIN_MATCHES_TO_FIT or away_raw_count < MIN_MATCHES_TO_FIT:
                logger.warning(
                    "enrich_match(%s): datos insuficientes para Poisson "
                    "(home=%d away=%d raw_matches, minimo=%d) — Poisson omitido",
                    match_id, home_raw_count, away_raw_count, MIN_MATCHES_TO_FIT,
                )
                data_quality = "partial"
            else:
                all_raw = home_raw + away_raw
                team_params = fit_attack_defense(all_raw)
                probs = predict_match_probs(home_id, away_id, team_params)
                poisson_home_win = probs["home_win"]
                poisson_draw = probs["draw"]
                poisson_away_win = probs["away_win"]
                home_xg = probs["home_xg"]
                away_xg = probs["away_xg"]
                poisson_fit = FIT_VERSION

                # Blend con xG real de Sofascore si está disponible
                # w_xg crece con el número de partidos con xG (máx 60% a partir de 10 partidos)
                sf_xg_h = home_stats.get("sf_xg_for")
                sf_xg_a = away_stats.get("sf_xg_for")
                sf_n_h = home_stats.get("sf_xg_matches", 0)
                sf_n_a = away_stats.get("sf_xg_matches", 0)
                if sf_xg_h and sf_xg_a and sf_n_h >= 3 and sf_n_a >= 3:
                    # xG del local = lo que genera; xG "against" del visitante = lo que concede
                    sf_xg_against_a = away_stats.get("sf_xg_against", sf_xg_a)
                    # lambda = media de (xG generado local + xG concedido visitante)
                    blended_lambda = (sf_xg_h + sf_xg_against_a) / 2.0
                    sf_xg_against_h = home_stats.get("sf_xg_against", sf_xg_h)
                    blended_mu = (sf_xg_a + sf_xg_against_h) / 2.0
                    xg_probs = predict_match_probs_from_xg(blended_lambda, blended_mu)
                    # Peso xG: 0.3 con 3 partidos → 0.6 con ≥10 partidos
                    w_xg = min((sf_n_h + sf_n_a) / 20.0, 0.6)
                    w_hist = 1.0 - w_xg
                    poisson_home_win = round(w_hist * poisson_home_win + w_xg * xg_probs["home_win"], 4)
                    poisson_draw = round(w_hist * poisson_draw + w_xg * xg_probs["draw"], 4)
                    poisson_away_win = round(w_hist * poisson_away_win + w_xg * xg_probs["away_win"], 4)
                    home_xg = round(blended_lambda, 3)
                    away_xg = round(blended_mu, 3)
                    logger.debug(
                        "enrich_match(%s): xG blend w_xg=%.2f "
                        "λ_hist=%.2f→%.2f μ_hist=%.2f→%.2f",
                        match_id, w_xg,
                        probs["home_xg"], home_xg,
                        probs["away_xg"], away_xg,
                    )
        except Exception:
            logger.error(
                "enrich_match(%s): error en modelo Poisson", match_id, exc_info=True
            )
            data_quality = "partial"

        # ELO — para selecciones WC26 sf_XXXX hace fallback a wc_name en Firestore
        try:
            home_name = match.get("home_team", match.get("home_team_name", ""))
            away_name = match.get("away_team", match.get("away_team_name", ""))
            home_elo = _resolve_elo(home_id, home_name)
            away_elo = _resolve_elo(away_id, away_name)
            # Mundial 2026 se juega en sede NEUTRAL → sin ventaja de localía: sumar +100 ELO
            # al "local" infla un edge de localía que no existe. Los clasificatorios (WCQ) y
            # Nations League (NL) SÍ son local/visitante → mantienen HOME_ADVANTAGE.
            _home_adv = 0 if league in {"WC", "WC26"} else HOME_ADVANTAGE
            elo_home_win_prob = round(expected_score(home_elo + _home_adv, away_elo), 4)
        except Exception:
            logger.error(
                "enrich_match(%s): error en ELO", match_id, exc_info=True
            )
            data_quality = "partial"

    # --- 7. Construir documento enriched_match ---
    enriched: dict = {
        "match_id": match_id,
        "sport": sport,
        "home_team_id": home_id,
        "away_team_id": away_id,
        # Nombres e info del partido — copiados desde upcoming_matches
        "home_team": match.get("home_team", match.get("home_team_name", "")),
        "away_team": match.get("away_team", match.get("away_team_name", "")),
        "league": match.get("league", ""),
        "match_date": match.get("match_date", match.get("date")),
        # Campos futbol (None para otros deportes)
        "poisson_home_win": poisson_home_win,
        "poisson_draw": poisson_draw,
        "poisson_away_win": poisson_away_win,
        "home_xg": home_xg,
        "away_xg": away_xg,
        "poisson_fit": poisson_fit,
        "elo_home_win_prob": elo_home_win_prob,
        "home_elo": home_elo,
        "away_elo": away_elo,
        # Campos todos los deportes
        "home_avg_corners_for": home_avg_corners_for,
        "home_avg_corners_against": home_avg_corners_against,
        "away_avg_corners_for": away_avg_corners_for,
        "away_avg_corners_against": away_avg_corners_against,
        "home_form_score": home_form_score,
        "away_form_score": away_form_score,
        # Splits local/visitante en crudo (ver 1b) — base del gate AWAY_ROAD_FORM
        "home_home_split": home_home_split,
        "home_away_split": home_away_split,
        "away_home_split": away_home_split,
        "away_away_split": away_away_split,
        "h2h_advantage": h2h_advantage,
        "h2h_sufficient": h2h_sufficient,
        "home_streak": home_streak,
        "away_streak": away_streak,
        "home_days_rest": home_days_rest,
        "away_days_rest": away_days_rest,
        "odds_opening": odds_opening,
        "odds_current": odds_current,
        "odds_movement": odds_movement,
        "data_quality": data_quality,
        "schema_version": _ENRICH_SCHEMA_VERSION,
        "enriched_at": datetime.now(timezone.utc),
    }

    # --- 8. Guardar en Firestore ---
    try:
        col("enriched_matches").document(match_id).set(enriched)
        _index_note(match_id, enriched)
        logger.info(
            "enrich_match(%s) [%s]: quality=%s poisson=%.3f elo=%.3f form=%.1f/%.1f "
            "split_local=%dPJ split_visitante=%dPJ",
            match_id, sport, data_quality,
            poisson_home_win or -1.0,
            elo_home_win_prob or -1.0,
            home_form_score, away_form_score,
            home_home_split.get("played", 0), away_away_split.get("played", 0),
        )
    except Exception:
        logger.error(
            "enrich_match(%s): error guardando en enriched_matches", match_id, exc_info=True
        )

    return enriched


# ── Índice de enriquecimiento (30-dic, cuota gratis de Firestore) ─────────────────────────────────────
# Para decidir si un partido hay que re-enriquecerlo bastan enriched_at, schema_version y data_quality.
# Antes se leía el documento entero de enriched_matches de cada partido en cada pasada (~380 lecturas);
# ahora un solo documento (enrich_index/current) con esos tres campos de los partidos de la ventana. Lo
# escribe run_enrichment al terminar, con lo que leyó y lo que guardó enrich_match (único escritor de
# enriched_matches). Partido que no está en el índice, o índice ilegible → lectura del documento, como antes.
INDEX_COLL, INDEX_DOC = "enrich_index", "current"
_INDEX_NOTES: dict[str, dict] = {}


def _index_entry(d: dict) -> Optional[dict]:
    ea = d.get("enriched_at")
    if ea is None:
        return None
    if hasattr(ea, "isoformat"):
        if getattr(ea, "tzinfo", None) is None:
            ea = ea.replace(tzinfo=timezone.utc)
        ea = ea.isoformat()
    return {"enriched_at": str(ea), "schema_version": int(d.get("schema_version", 0) or 0),
            "data_quality": d.get("data_quality")}


def _index_note(match_id: str, enriched: dict) -> None:
    e = _index_entry(enriched)
    if e is not None:
        _INDEX_NOTES[str(match_id)] = e


def _needs_enrich(d: dict, now: datetime, stale_threshold: datetime, match_id: str = "") -> bool:
    """True si debe enriquecerse (esquema antiguo, sin fecha, obsoleto o parcial pasado su intervalo).
    d: el documento de enriched_matches o su entrada del índice (los mismos tres campos)."""
    # Esquema antiguo → re-enriquecer aunque el doc sea reciente (ver _ENRICH_SCHEMA_VERSION). Los docs
    # anteriores a esta constante no la tienen, así que el default 0 los marca a todos.
    if int(d.get("schema_version", 0) or 0) < _ENRICH_SCHEMA_VERSION:
        logger.info("_check_enriched(%s): schema_version=%s < %d → forzar re-enrich",
                    match_id, d.get("schema_version"), _ENRICH_SCHEMA_VERSION)
        return True
    enriched_at = d.get("enriched_at")
    if enriched_at is None:
        return True
    if isinstance(enriched_at, str):
        try:
            enriched_at = datetime.fromisoformat(enriched_at)
        except ValueError:
            return True
    if hasattr(enriched_at, "tzinfo") and enriched_at.tzinfo is None:
        enriched_at = enriched_at.replace(tzinfo=timezone.utc)
    # 'partial': reintento en cadencia propia (por si el colector trae los team_stats más tarde), NO en
    # cada pasada — ver _PARTIAL_RETRY_INTERVAL.
    if d.get("data_quality") == "partial":
        return enriched_at <= (now - _PARTIAL_RETRY_INTERVAL)
    return enriched_at <= stale_threshold


def _read_index() -> dict:
    try:
        snap = col(INDEX_COLL).document(INDEX_DOC).get()
        return dict((snap.to_dict() or {}).get("matches") or {}) if snap.exists else {}
    except Exception:
        logger.warning("run_enrichment: índice ilegible → lectura por documento", exc_info=True)
        return {}


def _write_index(entries: dict) -> None:
    try:
        col(INDEX_COLL).document(INDEX_DOC).set({"matches": entries,
                                                 "updated_at": datetime.now(timezone.utc).isoformat()})
    except Exception:
        logger.warning("run_enrichment: no se pudo guardar el índice", exc_info=True)


async def run_enrichment() -> int:
    """
    Identifica partidos sin enriquecer (o con enriquecimiento antiguo) y los procesa.

    Logica:
    1. Lee todos los upcoming_matches con status == "SCHEDULED"
    2. Para cada match_id busca doc en enriched_matches
    3. Si NO existe → enrich_match()
    4. Si existe pero enriched_at < now - 6h → re-enriquece (cuotas pueden haber cambiado)

    Devuelve numero de partidos enriquecidos en esta ejecucion.
    """
    # football-data.org devuelve "TIMED" para partidos programados, no "SCHEDULED"
    try:
        scheduled_matches = list(col("upcoming_matches").where(filter=FieldFilter("status", "==", "SCHEDULED")).stream())
        timed_matches = list(col("upcoming_matches").where(filter=FieldFilter("status", "==", "TIMED")).stream())
        scheduled_matches = scheduled_matches + timed_matches
    except Exception:
        logger.error("run_enrichment: error leyendo upcoming_matches", exc_info=True)
        return 0

    if not scheduled_matches:
        logger.info("run_enrichment: sin partidos SCHEDULED/TIMED que enriquecer")
        return 0

    now = datetime.now(timezone.utc)
    stale_threshold = now - timedelta(hours=6)
    horizon = now + timedelta(days=_ENRICH_HORIZON_DAYS)
    enriched_count = 0

    # Ventana de kickoff: fuera quedan los partidos sembrados con semanas de
    # antelación (siembra UEFA) que analyze no consume todavía. Se re-evalúan
    # cuando entren en la ventana.
    _total_before = len(scheduled_matches)
    scheduled_matches = [
        m for m in scheduled_matches if _kickoff_within_horizon(m.to_dict(), now, horizon)
    ]
    logger.info(
        "run_enrichment: %d SCHEDULED/TIMED · %d dentro de la ventana de %dd (fuera: %d)",
        _total_before, len(scheduled_matches), _ENRICH_HORIZON_DAYS,
        _total_before - len(scheduled_matches),
    )
    if not scheduled_matches:
        logger.info("run_enrichment: nada dentro de la ventana de %dd", _ENRICH_HORIZON_DAYS)
        return 0

    # --- Verificar estado de enriquecimiento en paralelo ---
    loop = asyncio.get_event_loop()

    index = _read_index()
    seen: dict[str, dict] = {}            # lo que se sabe de cada partido al acabar (para el índice)
    index_hits = 0

    def _check_enriched(match_id: str) -> bool:
        """True si debe enriquecerse (no existe, obsoleto o calidad parcial)."""
        nonlocal index_hits
        try:
            e = index.get(match_id)
            if e is not None:
                index_hits += 1
                seen[match_id] = e
                return _needs_enrich(e, now, stale_threshold, match_id)
            doc = col("enriched_matches").document(match_id).get()
            if not doc.exists:
                return True
            d = doc.to_dict() or {}
            e = _index_entry(d)
            if e is not None:
                seen[match_id] = e
            return _needs_enrich(d, now, stale_threshold, match_id)
        except Exception:
            return True

    check_results = await asyncio.gather(*[
        loop.run_in_executor(None, _check_enriched, str(m.to_dict().get("match_id", "")))
        for m in scheduled_matches
    ], return_exceptions=True)

    to_enrich = [
        m.to_dict() for m, should in zip(scheduled_matches, check_results)
        if should is True and m.to_dict().get("match_id")
    ]
    skipped = len(scheduled_matches) - len(to_enrich)
    logger.info("run_enrichment: %d a enriquecer, %d ya frescos (omitidos) · índice: %d de %d sin leer documento",
                len(to_enrich), skipped, index_hits, len(scheduled_matches))

    # --- Enriquecer en paralelo con semáforo (max 8 concurrentes) ---
    sem = asyncio.Semaphore(8)

    async def _bounded_enrich(match: dict) -> bool:
        async with sem:
            try:
                await enrich_match(match)
                return True
            except Exception:
                logger.error(
                    "run_enrichment: error enriqueciendo %s", match.get("match_id"), exc_info=True
                )
                return False

    results = await asyncio.gather(*[_bounded_enrich(m) for m in to_enrich], return_exceptions=True)
    enriched_count = sum(1 for r in results if r is True)

    # Índice para la próxima pasada: solo los partidos de esta ventana; lo guardado ahora manda.
    window = {str(m.to_dict().get("match_id", "")) for m in scheduled_matches}
    entries = {mid: e for mid, e in seen.items() if mid in window}
    entries.update({mid: e for mid, e in _INDEX_NOTES.items() if mid in window})
    _INDEX_NOTES.clear()
    _write_index(entries)

    logger.info("run_enrichment: %d partidos enriquecidos", enriched_count)
    return enriched_count
