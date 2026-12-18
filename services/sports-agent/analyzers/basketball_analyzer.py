"""
Analizador de baloncesto — offensive/defensive ratings + ventaja local.

Señales:
  off_edge   — (off_rating_home - def_rating_away) normalizado
  def_edge   — (def_rating_away - def_rating_home) normalizado
  form       — win% ponderado por recencia últimos 10
  home_adv   — constante por liga (NBA 3.2 pts, Euroliga 2.8 pts)

Mercados: h2h (moneyline), spread (handicap puntos), totals (o/u puntos)

Odds: The Odds API — basketball_nba, basketball_euroleague
"""
import asyncio
import logging
from datetime import date, datetime, timedelta, timezone
from scipy.stats import norm

import httpx
import numpy as np

from shared.config import (
    BASKETBALL_HOME_ADV_NBA, BASKETBALL_HOME_ADV_EURO, BASKETBALL_SPREAD_SIGMA,
    ODDS_API_KEY, SPORTS_ALERT_EDGE, SPORTS_DIVERGENCE_UNDERDOG_ODDS,
    SPORTS_MAX_DIVERGENCE, SPORTS_MIN_CONFIDENCE,
    SPORTS_MIN_EDGE, BASKETBALL_MIN_EDGE, TAVILY_API_KEY,
)
from shared.firestore_client import col
from shared.api_quota_manager import quota
from shared import odds_cache

logger = logging.getLogger(__name__)

_THE_ODDS_API_BASE = "https://api.the-odds-api.com/v4/sports"
_HTTP_TIMEOUT = 15.0
_LEAGUE_ODDS_CACHE: dict[str, tuple[datetime, list]] = {}
_CACHE_TTL = timedelta(hours=24)

_SPORT_KEY_MAP = {
    "NBA":        "basketball_nba",
    "EUROLEAGUE": "basketball_euroleague",
    # ACB: basketball_spain_acb no existe en The Odds API (HTTP 404) ni en odds-api.io
    # Sin odds no se puede generar señal de value bet — requiere proveedor de pago (Pinnacle, Betfair)
    "NBA_GL":     "basketball_nba",
}

_HOME_ADV = {
    "NBA":        BASKETBALL_HOME_ADV_NBA,
    "EUROLEAGUE": BASKETBALL_HOME_ADV_EURO,
    "ACB":        BASKETBALL_HOME_ADV_EURO,
}

# Mercados NBA son más eficientes → exigir edge mayor antes de alertar.
# Euroleague/ACB: menor liquidez → umbral menor.
_LEAGUE_MIN_EDGE = {
    "NBA":        0.06,
    "NBA_GL":     0.05,
    "EUROLEAGUE": 0.04,
    "ACB":        0.04,
}


def _american_to_decimal(ml: int) -> float:
    """Moneyline americano → decimal (Caesars, DraftKings)."""
    if ml < 0:
        return round(100 / abs(ml) + 1, 4)
    return round(ml / 100 + 1, 4)


def _build_event_from_espn_odds(home: str, away: str, espn_odds: dict) -> dict | None:
    """
    Construye un 'event' con formato The Odds API a partir de los odds de ESPN/Caesars
    embebidos en la respuesta del scoreboard. Permite calcular edge sin The Odds API.
    """
    import re as _re2
    home_ml = espn_odds.get("home_ml")
    away_ml = espn_odds.get("away_ml")
    if not home_ml or not away_ml:
        return None
    home_dec = _american_to_decimal(int(home_ml))
    away_dec = _american_to_decimal(int(away_ml))
    markets = [{
        "key": "h2h",
        "outcomes": [{"name": home, "price": home_dec}, {"name": away, "price": away_dec}],
    }]
    # Spread: ESPN "details" puede ser "-4", "+3.5" o "Cavaliers -4.5"
    spread_str = str(espn_odds.get("spread") or "")
    _sm = _re2.search(r'([+-]?\d+\.?\d*)\s*$', spread_str)
    if _sm:
        try:
            spread_pt = float(_sm.group(1))
            markets.append({
                "key": "spreads",
                "outcomes": [
                    {"name": home, "point": spread_pt,  "price": 1.909},
                    {"name": away, "point": -spread_pt, "price": 1.909},
                ],
            })
        except (ValueError, TypeError):
            pass
    total = espn_odds.get("total")
    if total:
        markets.append({
            "key": "totals",
            "outcomes": [
                {"name": "Over",  "point": float(total), "price": 1.909},
                {"name": "Under", "point": float(total), "price": 1.909},
            ],
        })
    return {"home_team": home, "away_team": away,
            "bookmakers": [{"key": "espn_caesars", "markets": markets}]}


async def _fetch_basketball_odds(sport_key: str) -> list:
    now = datetime.now(timezone.utc)
    cached = _LEAGUE_ODDS_CACHE.get(sport_key)
    if cached and (now - cached[0]) < _CACHE_TTL:
        return cached[1]
    if not ODDS_API_KEY:
        return []
    # FIX B: caché Firestore persistente — sobrevive cold starts (min-instances=0).
    # Sin esto, cada uno de los 4 ciclos/día re-fetchaba (estampida de créditos).
    fs = odds_cache.get_events("basketball", sport_key, _CACHE_TTL.total_seconds())
    if fs is not None:
        _LEAGUE_ODDS_CACHE[sport_key] = (now, fs)
        return fs
    # FIX C: gate de cuota — The Odds API cobra créditos; no llamar si está agotada.
    if not quota.can_call_monthly("the_odds_api"):
        logger.warning("basketball_analyzer: The Odds API cuota mensual agotada — saltando %s", sport_key)
        return []
    try:
        markets = "h2h,spreads,totals"
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            resp = await client.get(
                f"{_THE_ODDS_API_BASE}/{sport_key}/odds",
                params={"apiKey": ODDS_API_KEY, "regions": "eu",
                        "markets": markets, "oddsFormat": "decimal"},
            )
        if resp.status_code == 200:
            events = resp.json()
            remaining = resp.headers.get("x-requests-remaining", "?")
            # FIX C: reportar consumo (header = fuente de verdad; cost = markets×regiones).
            quota.track_monthly("the_odds_api",
                                remaining=(remaining if remaining != "?" else None),
                                cost=len(markets.split(",")))
            logger.info("basketball_analyzer: The Odds API '%s' — %d eventos, %s req restantes",
                        sport_key, len(events), remaining)
            _LEAGUE_ODDS_CACHE[sport_key] = (now, events)
            odds_cache.set_events("basketball", sport_key, events)
            return events
        if resp.status_code == 429:
            # Cuota real agotada → marcar remaining=0 para que el gate corte el resto de sport_keys.
            quota.track_monthly("the_odds_api", remaining=0)
            logger.warning("basketball_analyzer: The Odds API 429 (cuota agotada) %s", sport_key)
            return []
        logger.warning("basketball_analyzer: The Odds API %s → HTTP %d", sport_key, resp.status_code)
        # Cachear vacío 1h en memoria — no repetir el fallo en cada partido del ciclo.
        _LEAGUE_ODDS_CACHE[sport_key] = (now - _CACHE_TTL + timedelta(hours=1), [])
    except Exception:
        logger.error("basketball_analyzer: error fetching odds %s", sport_key, exc_info=True)
    return []


def _normalize(name: str) -> str:
    import re, unicodedata
    n = unicodedata.normalize("NFD", name.lower().strip()).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z ]", "", n).strip()


# Ligas cuyos partidos se fechan en hora de EE. UU.: un partido de las 22:00 ET cae al
# día siguiente en UTC, así que la fecha UTC sola no dice qué día se jugó.
_US_TZ_LEAGUES = {"NBA", "NBA_GL"}


def _us_eastern():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("America/New_York")
    except Exception:
        # Sin base de zonas: UTC-5 da el mismo día que ET para cualquier hora de NBA
        return timezone(timedelta(hours=-5))


def _game_local_date(raw, league: str) -> "date | None":
    """Fecha local de un partido: hora de EE. UU. (Nueva York) en NBA, UTC en el resto
    (Europa juega por la tarde, sin cruzar medianoche UTC). En NBA una fecha sin hora
    ("2026-10-29", historial anterior a match_datetime) es ambigua → None."""
    txt = str(raw or "").strip()
    if len(txt) < 10:
        return None
    if len(txt) == 10:
        if league in _US_TZ_LEAGUES:
            return None
        try:
            return date.fromisoformat(txt)
        except ValueError:
            return None
    try:
        dt = datetime.fromisoformat(txt.replace("Z", "+00:00").replace(" ", "T", 1))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_us_eastern() if league in _US_TZ_LEAGUES else timezone.utc).date()


def _rest_days(raw_matches: list, game_day: "date | None", league: str) -> int | None:
    """Días entre el último partido jugado ANTES de este y este, en fecha local de la
    liga (1 = back-to-back). None si no se puede saber (sin fecha del partido o sin
    historial fechado con hora en NBA): sin ajuste, mejor que uno equivocado."""
    if game_day is None:
        return None
    prev = [d for m in raw_matches or []
            if (d := _game_local_date(m.get("match_datetime") or m.get("match_date"), league))
            and d < game_day]
    return (game_day - max(prev)).days if prev else None


def _find_event(events: list, home: str, away: str) -> dict | None:
    for ev in events:
        h = _normalize(ev.get("home_team", ""))
        a = _normalize(ev.get("away_team", ""))
        n1, n2 = _normalize(home), _normalize(away)
        if (n1[:6] in h or h[:6] in n1) and (n2[:6] in a or a[:6] in n2):
            return ev
    return None


def _pts_per_game(raw_matches: list, team_id: int, scored: bool) -> float:
    """pts anotados (scored=True) o recibidos (scored=False) por partido."""
    totals, count = 0.0, 0
    for m in raw_matches:
        is_home = m.get("home_team_id") == team_id or m.get("was_home") is True
        gh = float(m.get("goals_home", 0) or 0)
        ga = float(m.get("goals_away", 0) or 0)
        pts = (gh if is_home else ga) if scored else (ga if is_home else gh)
        totals += pts
        count += 1
    return round(totals / count, 2) if count > 0 else 100.0


def _build_ratings(home_stats: dict, away_stats: dict, league: str) -> dict:
    home_id = int(home_stats.get("team_id", 0))
    away_id = int(away_stats.get("team_id", 0))
    raw_h = home_stats.get("raw_matches", [])
    raw_a = away_stats.get("raw_matches", [])

    off_home = _pts_per_game(raw_h, home_id, scored=True)
    def_home = _pts_per_game(raw_h, home_id, scored=False)
    off_away = _pts_per_game(raw_a, away_id, scored=True)
    def_away = _pts_per_game(raw_a, away_id, scored=False)

    home_adv = _HOME_ADV.get(league, BASKETBALL_HOME_ADV_NBA)

    # Esperanza de puntos
    exp_home = (off_home + def_away) / 2 + home_adv
    exp_away = (off_away + def_home) / 2
    expected_margin = exp_home - exp_away  # positivo = home gana

    form_h = float(home_stats.get("form_score", 50.0)) / 100.0
    form_a = float(away_stats.get("form_score", 50.0)) / 100.0

    # Probabilidades
    # Moneyline: P(home wins) = P(margin > 0)
    p_home = float(norm.cdf(0, loc=-expected_margin, scale=BASKETBALL_SPREAD_SIGMA))

    # Confianza por dispersión de señales
    off_sig = round(max(0.0, min(1.0, (off_home - off_away + 30) / 60)), 4)
    def_sig = round(max(0.0, min(1.0, (def_away - def_home + 30) / 60)), 4)
    form_sig = round((form_h - form_a + 1.0) / 2.0, 4)
    signals = {"off_edge": off_sig, "def_edge": def_sig, "form": form_sig}
    conf = max(0.0, 1.0 - float(np.std(list(signals.values()))))

    # Si todas las señales están en el valor neutro (0.50 = sin datos reales) → cap conf 60%
    if all(abs(v - 0.5) < 0.001 for v in signals.values()):
        conf = min(conf, 0.60)
        logger.debug("_build_ratings: señales todas default (0.50) → conf capped 0.60")
    # FIX: off_edge=0.00 AND form=0.00 → datos de entrada extremos/inválidos → cap conf 60%
    # Causa: std([0, 0, 0]) = 0 → conf = 1.0, señal falsa con edge enorme (+50%+).
    # Ocurre cuando form_score=0 para ambos equipos Y los ratings están invertidos.
    if off_sig < 0.001 and form_sig < 0.001:
        conf = min(conf, 0.60)
        logger.warning(
            "_build_ratings: SYNTHETIC_DEFAULT_CAP off_edge=%.4f AND form=%.4f "
            "— datos inválidos → conf capped 0.60",
            off_sig, form_sig,
        )

    return {
        "off_home": off_home, "def_home": def_home,
        "off_away": off_away, "def_away": def_away,
        "exp_home": round(exp_home, 1), "exp_away": round(exp_away, 1),
        "expected_margin": round(expected_margin, 2),
        "p_home_win": round(p_home, 4),
        "signals": signals,
        "confidence": round(conf, 4),
    }


def _get_moneyline_odds(event: dict) -> dict | None:
    home_team = event.get("home_team", "")
    for bk in event.get("bookmakers", []):
        for mkt in bk.get("markets", []):
            if mkt.get("key") != "h2h":
                continue
            home_odds = away_odds = None
            for o in mkt.get("outcomes", []):
                nm = o.get("name", "")
                pr = float(o.get("price", 0))
                if _normalize(nm)[:6] == _normalize(home_team)[:6]:
                    home_odds = pr
                else:
                    away_odds = pr
            if home_odds and away_odds:
                return {"home_odds": home_odds, "away_odds": away_odds,
                        "bookmaker": bk.get("key", "bet365")}
    return None


def _get_spread_odds(event: dict) -> dict | None:
    """
    Extrae la línea de spread del evento The Odds API.
    The Odds API codifica spreads con signo opuesto por equipo:
      home outcome pt=-1.5, away outcome pt=+1.5 para el mismo handicap.
    Normalizamos home_line al punto del local (mismo patrón que football_markets FIX6).

    Línea PRINCIPAL, no alternativa: el mercado `spreads` puede traer además las líneas
    alternativas de la casa (odds-api.io mapea alternative_spread → spreads). Antes se
    devolvía la línea más negativa de todas las casas juntas, que siempre es una
    alternativa extrema con cuota larga (CB Breogan -3.5 @3.40 con EV +205%). Ahora,
    casa por casa y en el mismo orden que el moneyline, se elige la línea con ambos lados
    cuyas cuotas están más equilibradas, que es la principal. Sin pareja completa no hay
    línea: un lado suelto no se puede validar contra el otro.
    """
    home_team = event.get("home_team", "")
    for bk in event.get("bookmakers", []):
        collected: dict[float, dict] = {}
        for mkt in bk.get("markets", []):
            if mkt.get("key") != "spreads":
                continue
            for o in mkt.get("outcomes", []):
                nm = o.get("name", "")
                try:
                    pt = float(o.get("point", 0))
                except (TypeError, ValueError):
                    continue
                pr = float(o.get("price", 0))
                if pr <= 1:
                    continue
                is_home = _normalize(nm)[:6] == _normalize(home_team)[:6]
                # Normalizar clave al punto home (negativo si home da puntos)
                key = round(pt if is_home else -pt, 1)
                entry = collected.setdefault(key, {"bookmaker": bk.get("key", "bet365")})
                if is_home:
                    entry["home_line"] = pt
                    entry["home_odds"] = pr
                else:
                    entry["away_line"] = pt
                    entry["away_odds"] = pr
        complete = [e for e in collected.values() if "home_odds" in e and "away_odds" in e]
        if complete:
            return min(complete, key=lambda e: abs(e["home_odds"] - e["away_odds"]))
    return None


def _get_totals_odds(event: dict) -> dict | None:
    """
    Línea PRINCIPAL de totales: casa por casa, la pareja Over/Under del MISMO punto con
    cuotas más equilibradas. Antes se quedaba con el último Over y el último Under que
    aparecieran en la lista, cada uno de una línea distinta si la casa traía alternativas
    (de ahí los "Over 186.5 @2.80" que se colaban como valor).
    """
    for bk in event.get("bookmakers", []):
        by_line: dict[float, dict] = {}
        for mkt in bk.get("markets", []):
            if mkt.get("key") != "totals":
                continue
            for o in mkt.get("outcomes", []):
                try:
                    pt = float(o.get("point") or o.get("description") or 0)
                except (TypeError, ValueError):
                    continue
                pr = float(o.get("price", 0))
                nm = o.get("name", "").lower()
                if not pt or pr <= 1 or nm not in ("over", "under"):
                    continue
                by_line.setdefault(round(pt, 1), {})[nm] = pr
        complete = [(pt, s) for pt, s in by_line.items() if "over" in s and "under" in s]
        if complete:
            line, sides = min(complete, key=lambda c: abs(c[1]["over"] - c[1]["under"]))
            return {"over_odds": sides["over"], "under_odds": sides["under"], "line": line,
                    "bookmaker": bk.get("key", "pinnacle")}
    return None


def _make_pred(base: dict, market: str, selection: str, odds: float,
               prob: float, signals: dict, conf: float, match_date,
               weights_version: int, bookmaker: str,
               edge_discount: float = 1.0) -> dict | None:
    from analyzers.value_bet_engine import kelly_criterion, calculate_ev
    edge = round((prob - 1.0 / odds) * edge_discount, 4) if odds > 1 else 0.0
    ev = calculate_ev(prob, odds)
    if ev <= BASKETBALL_MIN_EDGE or conf <= SPORTS_MIN_CONFIDENCE:
        return None
    return {
        **base,
        "market_type": market,
        "selection": selection,
        "bookmaker": bookmaker,
        "odds": round(odds, 3),
        "calculated_prob": round(prob, 4),
        "edge": edge,
        "ev": round(ev, 4),
        "confidence": round(conf, 4),
        "kelly_fraction": kelly_criterion(ev, odds),
        "signals": signals,
        "factors": signals,
        "data_source": "basketball_model",
        "match_date": match_date,
        "weights_version": weights_version,
        "created_at": datetime.now(timezone.utc),
        "result": None, "correct": None, "error_type": None,
    }


# Un doc por partido y mercado ({match_id}_{sufijo}). Antes cada lado tenía doc propio
# (_ml_home/_ml_away, _tot_over/_tot_under) y los dos sobrevivían entre ejecuciones:
# Besiktas–Barça acabó con Barça y Besiktas alertados, Hapoel–Real Madrid y Paris–ASVEL
# con ambos lados guardados, y el grader copia el `correct` del primario al duplicado.
_DOC_SUFFIXES = ("ml", "spread", "tot", "h1_spread", "h1_tot", "q1_tot")


_ML_SHADOW_EV = 0.25

# Sombra (desde 2026-11-01): la señal se guarda y se gradúa (y su shadow_trade), pero no
# se envía a Telegram. Queda marcada con shadow=True y shadow_reason.
def _shadow_reason(pred: dict, sfx: str) -> str | None:
    # NBA: solo la moneyline se envía; totales y hándicaps (también 1ª mitad / 1er cuarto)
    # van a sombra.
    if str(pred.get("league") or "").upper() == "NBA" and sfx != "ml":
        return "nba_alt_market"
    # Moneyline (todas las ligas) con EV > 0,25, desde 2026-11-01: en las enviadas y
    # graduadas, 1/7 aciertos y ROI -75,1 % (EV <= 0,25: 16/37, ROI +7,3 %).
    if sfx == "ml" and float(pred.get("ev", pred.get("edge")) or 0) > _ML_SHADOW_EV:
        return "ml_ev_high"
    return None


def _best_side(candidates: list[dict]) -> dict | None:
    """El lado de mayor EV entre los que han pasado los filtros (igual que fútbol)."""
    return max(candidates, key=lambda p: p["ev"]) if candidates else None


def _cap_per_match(queued: list[tuple[dict, str]], existing: dict[str, dict],
                   match_id: str) -> list[tuple[dict, str]]:
    """
    Máximo 2 señales por partido: la moneyline + el mejor mercado alternativo. Se aplica
    ANTES de guardar y enviar: antes lo hacía main._dedup_signals_for_match después, y
    Warriors–Lakers (401898390) llegó a Telegram con el hándicap y su doc se borró un
    segundo después — alerta vista que nunca se gradúa.

    Si un mercado alternativo ya se alertó en otra ejecución, él ocupa la plaza: solo
    puede pasar una señal de ese mismo mercado (el bot decide si es reenvío legítimo).
    """
    ml = [(p, s) for p, s in queued if s == "ml"]
    alt = [(p, s) for p, s in queued if s != "ml"]
    alerted_alt = {
        sfx for sfx in _DOC_SUFFIXES
        if sfx != "ml" and existing.get(f"{match_id}_{sfx}", {}).get("alerted")
    }
    if alerted_alt:
        alt = [(p, s) for p, s in alt if s in alerted_alt]
    if len(alt) > 1:
        alt = [max(alt, key=lambda ps: ps[0]["ev"])]
    return ml + alt


# Guarda de calidad de datos: con muestra corta o de la temporada pasada, off/def caen a
# los valores por defecto (100 pts, _pts_per_game sin partidos) y la forma a 0, y el
# modelo saca EV absurdos. Warriors–Lakers (oct-2026, pretemporada): Warriors sin
# team_stats y Lakers con 9 partidos de mayo → Under 235.5 con EV +78.6%.
_BBALL_MIN_GAMES = 5
_BBALL_MAX_STALE_DAYS = 45  # mismo criterio de frescura que el feed de tendencias


def _team_data_issue(stats: dict, tag: str) -> str | None:
    """Motivo por el que los datos de un equipo no sirven, o None si sirven."""
    if stats.get("stale"):  # el colector no encontró partidos terminados en la fuente
        return f"{tag}_caducado"
    raw = stats.get("raw_matches") or []
    if len(raw) < _BBALL_MIN_GAMES:
        return f"{tag}_pocos_partidos"
    last = max((str(m.get("match_date", ""))[:10] for m in raw), default="")
    try:
        age = (datetime.now(timezone.utc).date() - datetime.fromisoformat(last).date()).days
    except ValueError:
        return f"{tag}_sin_fecha"
    if age > _BBALL_MAX_STALE_DAYS:
        return f"{tag}_datos_viejos"
    return None


def _log_quality_block(game: dict, match_id: str, reasons: list[str],
                       home_stats: dict, away_stats: dict) -> None:
    """
    Registra el partido descartado en `bball_quality_blocks` (doc por partido) para
    medir cuánto corta la guarda. No va a filter_blocks: grade_filter_blocks gradúa con
    check_result, que es solo fútbol, y un id ESPN numérico se buscaría como partido de
    fútbol.
    """
    def _last(stats: dict) -> str | None:
        raw = stats.get("raw_matches") or []
        return max((str(m.get("match_date", ""))[:10] for m in raw), default=None) or None

    try:
        col("bball_quality_blocks").document(match_id).set({
            "match_id": match_id,
            "league": game.get("league"),
            "home_team": game.get("home_team_name", game.get("home_team", "")),
            "away_team": game.get("away_team_name", game.get("away_team", "")),
            "match_date": game.get("date") or game.get("match_date"),
            "reasons": reasons,
            "home_games": len(home_stats.get("raw_matches") or []),
            "away_games": len(away_stats.get("raw_matches") or []),
            "home_last_game": _last(home_stats),
            "away_last_game": _last(away_stats),
            "blocked_at": datetime.now(timezone.utc),
        })
    except Exception:
        logger.warning("basketball_analyzer(%s): error registrando bloqueo de calidad",
                       match_id, exc_info=True)


async def _save_and_alert(pred: dict, doc_id: str, enriched: dict, batch=None,
                          existing: dict | None = None) -> bool:
    """
    Guarda la señal en el doc único de su partido+mercado y la manda a Telegram.

    Un doc ya alertado no se sobrescribe salvo que el bot entregue esta señal (reenvío
    por cuota mejorada, misma selección). Si el modelo cambia de lado o de línea después
    de alertar, el bot lo bloquea y el doc conserva lo que llegó al canal: lo que se
    gradúa es lo que se vio. Devuelve True si el doc queda con esta señal.
    """
    from analyzers.value_bet_engine import _send_telegram_alert, _build_alert_payload
    locked = bool(existing and existing.get("alerted"))
    sent = False
    if not pred.get("shadow") and pred.get("ev", pred["edge"]) > SPORTS_ALERT_EDGE:
        try:
            sent, _ = await _send_telegram_alert(_build_alert_payload(pred, enriched))
        except Exception:
            logger.error("basketball_analyzer: error enviando alerta %s", doc_id, exc_info=True)
    if locked and not sent:
        if existing.get("selection") != pred.get("selection"):
            logger.info(
                "basketball_analyzer(%s): doc ya alertado con '%s' — se conserva, '%s' no se guarda",
                doc_id, existing.get("selection"), pred.get("selection"),
            )
        return False
    if sent:
        pred["alerted"] = True
        pred["alerted_at"] = datetime.now(timezone.utc)
    try:
        if batch is not None:
            batch.set(col("predictions").document(doc_id), pred)
        else:
            col("predictions").document(doc_id).set(pred)
    except Exception:
        logger.error("basketball_analyzer: error guardando %s", doc_id, exc_info=True)
    return True


async def _fetch_nba_injury_context(home_name: str, away_name: str) -> dict:
    """
    Busca injury reports NBA via Tavily.
    Si un top-3 scorer es mencionado como 'out' o 'questionable' → reduce prob del equipo en 8%.
    Devuelve dict con:
      home_adj: float (multiplicador para p_home_win, 1.0 = sin cambio)
      away_adj: float (multiplicador para p_home_win por lesión visitante, 1.0 = sin cambio)
      notes: list[str]
    Nunca lanza excepción.
    """
    if not TAVILY_API_KEY:
        return {"home_adj": 1.0, "away_adj": 1.0, "notes": []}

    try:
        from tavily import TavilyClient
        client = TavilyClient(api_key=TAVILY_API_KEY)

        _OUT_KEYWORDS = {"out", "questionable", "doubtful", "baja", "lesionado", "injured"}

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

        home_results, away_results = await asyncio.gather(
            _run_query(f"{home_name} injury report today"),
            _run_query(f"{away_name} injury report today"),
        )

        home_adj = 1.0
        away_adj = 1.0
        notes: list[str] = []

        for item in home_results:
            content = (item.get("content", "") + " " + item.get("title", "")).lower()
            if any(kw in content for kw in _OUT_KEYWORDS):
                home_adj = round(home_adj * (1.0 - 0.08), 4)
                domain = item.get("url", "").split("/")[2] if "/" in item.get("url", "") else ""
                notes.append(f"{home_name} injury concern — {item.get('title', '')[:60]} (fuente: {domain})")
                break

        for item in away_results:
            content = (item.get("content", "") + " " + item.get("title", "")).lower()
            if any(kw in content for kw in _OUT_KEYWORDS):
                away_adj = round(away_adj * (1.0 - 0.08), 4)
                domain = item.get("url", "").split("/")[2] if "/" in item.get("url", "") else ""
                notes.append(f"{away_name} injury concern — {item.get('title', '')[:60]} (fuente: {domain})")
                break

        if notes:
            logger.info(
                "_fetch_nba_injury_context(%s vs %s): home_adj=%.2f away_adj=%.2f notes=%s",
                home_name, away_name, home_adj, away_adj, notes,
            )

        return {"home_adj": home_adj, "away_adj": away_adj, "notes": notes}

    except Exception:
        logger.error(
            "_fetch_nba_injury_context(%s vs %s): error — devolviendo sin ajuste",
            home_name, away_name, exc_info=True,
        )
        return {"home_adj": 1.0, "away_adj": 1.0, "notes": []}


def _parse_series_state(game: dict, home_name: str, away_name: str) -> dict | None:
    """
    Extrae el estado actual de la serie de playoffs.
    Devuelve {"home_wins": int, "away_wins": int} o None si no hay datos.

    Fuentes en orden de prioridad:
    1. series_wins_home / series_wins_away  (campos directos del collector)
    2. series_title string: "Boston leads 3-1", "Series tied 2-2", "OKC wins 4-1"
    """
    import re as _re

    # 1. Campos directos
    h_w = game.get("series_wins_home")
    a_w = game.get("series_wins_away")
    if h_w is not None and a_w is not None:
        try:
            return {"home_wins": int(h_w), "away_wins": int(a_w)}
        except (TypeError, ValueError):
            pass

    # 2. Parsear series_title
    title = str(game.get("series_title", "")).lower().strip()
    if not title:
        return None

    score_m = _re.search(r'(\d+)-(\d+)', title)
    if not score_m:
        return None
    w1, w2 = int(score_m.group(1)), int(score_m.group(2))

    # Empate: los dos tienen el mismo número de victorias
    if "tied" in title or "empatada" in title:
        return {"home_wins": w1, "away_wins": w2}

    # Buscar el equipo líder antes del score
    leader_m = _re.search(r'^(.+?)\s+(?:leads?|wins?|lidera)\s+\d+-\d+', title)
    if leader_m:
        leader_text = leader_m.group(1).strip()
        home_lower = _normalize(home_name)
        # Comprobar si alguna palabra significativa del líder coincide con el equipo local
        leader_words = [w for w in leader_text.split() if len(w) >= 4]
        home_words   = [w for w in home_lower.split()   if len(w) >= 4]
        leader_is_home = any(lw in home_words or lw in home_lower for lw in leader_words)
        return (
            {"home_wins": w1, "away_wins": w2}
            if leader_is_home
            else {"home_wins": w2, "away_wins": w1}
        )

    return None


async def generate_basketball_signals(game: dict, weights_version: int = 0) -> list[dict]:
    match_id  = str(game.get("match_id", ""))
    home_name = game.get("home_team_name", game.get("home_team", ""))
    away_name = game.get("away_team_name", game.get("away_team", ""))
    league    = game.get("league") or "NBA"
    home_id   = str(game.get("home_team_id", ""))
    away_id   = str(game.get("away_team_id", ""))
    match_date = game.get("date") or game.get("match_date")

    if not home_id or not away_id:
        return []

    # Leer stats de Firestore
    try:
        # Dentro de una pasada de analyze, cada equipo se lee una vez (18-dic, cuota gratis de Firestore:
        # un equipo juega varios partidos en la ventana de 7 días). El hilo no hereda el contexto: la
        # caché de la pasada se toma aquí.
        from analyzers.analyze_pass_cache import current as _pass_cache, get_doc as _pass_get_doc
        _pc = _pass_cache()
        loop = asyncio.get_event_loop()
        hd, ad = await asyncio.gather(
            loop.run_in_executor(None, lambda: _pass_get_doc("team_stats", f"bball_{home_id}", _pc)),
            loop.run_in_executor(None, lambda: _pass_get_doc("team_stats", f"bball_{away_id}", _pc)),
        )
        home_stats = hd.to_dict() if hd.exists else {}
        away_stats = ad.to_dict() if ad.exists else {}
    except Exception:
        logger.error("basketball_analyzer(%s): error leyendo team_stats", match_id, exc_info=True)
        return []

    if not home_stats.get("raw_matches") and not away_stats.get("raw_matches"):
        logger.info(
            "basketball_analyzer(%s): sin team_stats (raw_matches) para %s vs %s — skip (%s). "
            "home_stats_keys=%s away_stats_keys=%s",
            match_id, home_name, away_name, league,
            list(home_stats.keys()) if home_stats else "MISSING",
            list(away_stats.keys()) if away_stats else "MISSING",
        )
        return []

    _quality_reasons = [r for r in (_team_data_issue(home_stats, "home"),
                                    _team_data_issue(away_stats, "away")) if r]
    if _quality_reasons:
        logger.info(
            "basketball_analyzer(%s): BBALL_DATA_INSUFFICIENT %s — partidos %d/%d "
            "(mín %d, frescura %dd) — sin señal [%s vs %s | %s]",
            match_id, ",".join(_quality_reasons),
            len(home_stats.get("raw_matches") or []), len(away_stats.get("raw_matches") or []),
            _BBALL_MIN_GAMES, _BBALL_MAX_STALE_DAYS, home_name, away_name, league,
        )
        _log_quality_block(game, match_id, _quality_reasons, home_stats, away_stats)
        return []

    # Ratings
    rats = _build_ratings(home_stats, away_stats, league)
    sigs = rats["signals"]
    conf = rats["confidence"]
    margin = rats["expected_margin"]
    logger.info(
        "basketball_analyzer(%s): ratings — p_home=%.3f margin=%.1f conf=%.3f "
        "off_home=%.1f def_home=%.1f off_away=%.1f def_away=%.1f "
        "form_h=%.1f form_a=%.1f sigs=%s [%s vs %s]",
        match_id, rats["p_home_win"], margin, conf,
        rats["off_home"], rats["def_home"], rats["off_away"], rats["def_away"],
        float(home_stats.get("form_score", 50.0)), float(away_stats.get("form_score", 50.0)),
        sigs, home_name, away_name,
    )

    # --- Back-to-back detection ---
    # ORDEN: _consecutive_wins lee "los últimos partidos". Antes se asumía raw_matches
    # del más antiguo al más reciente ([-3:], reversed([-5:])), pero el colector los guarda
    # del más reciente al más antiguo → leían los MÁS VIEJOS: rachas contadas desde el
    # principio del historial. Con el historial de Euroliga mezclando dos temporadas, eso
    # son partidos de la anterior. Se ordena aquí por fecha (no se confía en el orden
    # guardado: los docs viejos siguen en Firestore hasta el próximo collect).
    def _recent_first(raw_matches: list) -> list:
        con_fecha = [m for m in raw_matches if str(m.get("match_date") or "")[:10]]
        return sorted(con_fecha, key=lambda m: str(m.get("match_date"))[:10], reverse=True)

    # Descanso y back-to-back respecto a la FECHA DEL PARTIDO en hora local de la liga
    # (EE. UU. en NBA), no respecto a la hora del análisis: antes "ayer" era el de ahora
    # en UTC y se marcaba B2B a quien jugó 2-3 días antes del partido (Lakers en
    # Warriors–Lakers, 29-oct). Ver _rest_days.
    _game_day = _game_local_date(match_date, league)

    def _consecutive_wins(raw_matches: list, team_id: int) -> int:
        # was_home es fiable (seteado por el collector); fallback a comparación de id
        # con normalización a str para evitar mismatch int/str según la fuente.
        team_id_str = str(team_id)
        streak = 0
        for m in _recent_first(raw_matches)[:10]:
            was_home = m.get("was_home")
            if was_home is None:
                htid = m.get("home_team_id")
                was_home = (htid == team_id or str(htid) == team_id_str)
            gh = float(m.get("goals_home", 0) or 0)
            ga = float(m.get("goals_away", 0) or 0)
            pts_for = gh if was_home else ga
            pts_against = ga if was_home else gh
            if pts_for > pts_against:
                streak += 1
            else:
                break
        return streak

    _home_rest = _rest_days(home_stats.get("raw_matches", []), _game_day, league)
    _away_rest = _rest_days(away_stats.get("raw_matches", []), _game_day, league)
    home_b2b = _home_rest == 1
    away_b2b = _away_rest == 1

    p_home = rats["p_home_win"]
    if home_b2b:
        p_home = round(max(0.01, p_home - 0.05), 4)
        logger.info(
            "basketball_analyzer(%s): %s back-to-back → p_home reducida a %.3f",
            match_id, home_name, p_home,
        )
    if away_b2b:
        p_home = round(min(0.99, p_home + 0.05), 4)
        logger.info(
            "basketball_analyzer(%s): %s back-to-back → p_home aumentada a %.3f (away B2B)",
            match_id, away_name, p_home,
        )
    # Actualizar rats con p_home ajustada
    rats = {**rats, "p_home_win": p_home}

    # --- PLAYOFF_SERIES_ADJUSTMENT ---
    # En una serie al mejor de 7, el equipo que va ganando tiene momentum real:
    # sus stats generales de temporada subestiman su ventaja psicológica y táctica.
    # El equipo que va perdiendo (0-2, 0-3) tiene probabilidad real menor de lo que
    # indican sus ratings, ya que el rival ha encontrado la clave táctica.
    _is_playoff_series = (
        game.get("playoff") is True
        or any(kw in str(game.get("series_title", "")).lower()
               for kw in ("round", "finals", "playoffs", "semifinal", "conference"))
    )
    if _is_playoff_series:
        _series = _parse_series_state(game, home_name, away_name)
        if _series is not None:
            _hw = _series["home_wins"]
            _aw = _series["away_wins"]
            _series_diff = _hw - _aw  # positivo = home lleva ventaja
            _p_series_before = rats["p_home_win"]

            if abs(_series_diff) == 2:
                # 2-0: equipo dominante suma +6pp; perdedor −6pp
                _adj = 0.06 * (1 if _series_diff > 0 else -1)
                rats = {**rats, "p_home_win": round(min(0.99, max(0.01, _p_series_before + _adj)), 4)}
            elif abs(_series_diff) >= 3:
                # 3-0, 3-1: dominio mayor → +4pp por cada victoria de ventaja, capped a ±16pp
                _adj = min(0.16, 0.04 * abs(_series_diff)) * (1 if _series_diff > 0 else -1)
                rats = {**rats, "p_home_win": round(min(0.99, max(0.01, _p_series_before + _adj)), 4)}
            # 1-0 o 0-1: ventaja mínima, sin ajuste (dentro del margen normal)

            if abs(_series_diff) >= 2:
                logger.info(
                    "basketball_analyzer(%s): PLAYOFF_SERIES_ADJUSTMENT home=%d away=%d "
                    "→ p_home %.3f→%.3f [%s vs %s | %s]",
                    match_id, _hw, _aw, _p_series_before, rats["p_home_win"],
                    home_name, away_name, league,
                )

    # --- NBA injury search via Tavily ---
    injury_ctx = await _fetch_nba_injury_context(home_name, away_name)
    if injury_ctx["home_adj"] < 1.0:
        adj_p = round(max(0.01, rats["p_home_win"] * injury_ctx["home_adj"]), 4)
        logger.info(
            "basketball_analyzer(%s): %s injury → p_home %.3f → %.3f",
            match_id, home_name, rats["p_home_win"], adj_p,
        )
        rats = {**rats, "p_home_win": adj_p}
    if injury_ctx["away_adj"] < 1.0:
        adj_p = round(min(0.99, rats["p_home_win"] / max(injury_ctx["away_adj"], 0.01)), 4)
        logger.info(
            "basketball_analyzer(%s): %s injury → p_home adjusted to %.3f (away injured)",
            match_id, away_name, adj_p,
        )
        rats = {**rats, "p_home_win": adj_p}

    # --- REST_ADVANTAGE: 3+ días descanso vs 1 día → ventaja real en NBA ---
    if _home_rest is not None and _away_rest is not None:
        _rest_diff = _home_rest - _away_rest
        if _rest_diff >= 2:
            # Local con 2+ días más de descanso → ventaja probabilística
            p_before = rats["p_home_win"]
            rats = {**rats, "p_home_win": round(min(0.99, p_before + 0.03), 4)}
            logger.info(
                "basketball_analyzer(%s): REST_ADVANTAGE home=%ddays away=%ddays → p_home %.3f→%.3f",
                match_id, _home_rest, _away_rest, p_before, rats["p_home_win"],
            )
        elif _rest_diff <= -2:
            p_before = rats["p_home_win"]
            rats = {**rats, "p_home_win": round(max(0.01, p_before - 0.03), 4)}
            logger.info(
                "basketball_analyzer(%s): REST_DISADVANTAGE home=%ddays away=%ddays → p_home %.3f→%.3f",
                match_id, _home_rest, _away_rest, p_before, rats["p_home_win"],
            )

    # --- FORM_CONTEXT_PENALTY: diferencia de forma >20pp → -10% conf ---
    _form_h_raw = float(home_stats.get("form_score", 50.0))
    _form_a_raw = float(away_stats.get("form_score", 50.0))
    _form_diff = abs(_form_h_raw - _form_a_raw)
    if _form_diff > 20.0:
        conf = round(conf * 0.90, 4)
        logger.info(
            "basketball_analyzer(%s): FORM_CONTEXT_PENALTY form_h=%.0f form_a=%.0f diff=%.0f → conf=%.3f",
            match_id, _form_h_raw, _form_a_raw, _form_diff, conf,
        )

    # --- STREAK_PENALTY: rival en racha de 3+ victorias consecutivas → -10% conf ---
    _home_id_int = int(home_stats.get("team_id", 0))
    _away_id_int = int(away_stats.get("team_id", 0))
    _away_streak = _consecutive_wins(away_stats.get("raw_matches", []), _away_id_int)
    _home_streak = _consecutive_wins(home_stats.get("raw_matches", []), _home_id_int)
    if _away_streak >= 3 or _home_streak >= 3:
        conf = round(conf * 0.90, 4)
        logger.info(
            "basketball_analyzer(%s): STREAK_PENALTY home_streak=%d away_streak=%d → conf=%.3f",
            match_id, _home_streak, _away_streak, conf,
        )

    # --- Seeding NBA Playoffs ---
    home_seed: int | None = game.get("home_seed")
    away_seed: int | None = game.get("away_seed")
    seed_diff = abs(home_seed - away_seed) if (home_seed and away_seed) else 0
    # Si la diferencia de seed es >2, reducir confianza al 50% (el modelo subestima la brecha de calidad)
    if seed_diff > 2:
        conf = round(conf * 0.5, 4)
        logger.info(
            "basketball_analyzer(%s): seed_diff=%d → confianza reducida al 50%% (%.3f) [%s vs %s]",
            match_id, seed_diff, conf, home_name, away_name,
        )

    # Odds — cascada de 3 fuentes:
    # 1. odds-api.io (primario, ya tiene NBA=10/ACB=83 eventos con odds)
    # 2. The Odds API (fallback si odds-api.io no tiene el partido)
    # 3. ESPN odds embebidas en Firestore (fallback final para NBA)
    event: dict | None = None
    try:
        from collectors.odds_apiio_client import get_league_odds as _get_league_odds_io
        _io_events = await _get_league_odds_io(league)
        event = _find_event(_io_events, home_name, away_name)
        if event:
            logger.info(
                "basketball_analyzer(%s): odds via odds-api.io (%d eventos %s) [%s vs %s]",
                match_id, len(_io_events), league, home_name, away_name,
            )
        else:
            logger.info(
                "basketball_analyzer(%s): odds-api.io sin partido (%d eventos %s) — intentando The Odds API [%s vs %s]",
                match_id, len(_io_events), league, home_name, away_name,
            )
    except Exception as _oaio_err:
        logger.warning("basketball_analyzer(%s): error odds-api.io — %s", match_id, _oaio_err)

    if event is None:
        # Sin default: antes ACB caía a "basketball_nba" y compraba las cuotas NBA (3
        # créditos) para buscar en ellas un partido de ACB que nunca iba a estar.
        sport_key = _SPORT_KEY_MAP.get(league)
        if sport_key:
            events = await _fetch_basketball_odds(sport_key)
            event = _find_event(events, home_name, away_name)
        else:
            logger.info(
                "basketball_analyzer(%s): %s sin sport_key en The Odds API — sin fallback [%s vs %s]",
                match_id, league, home_name, away_name,
            )

    # Fallback final NBA: odds ESPN/Caesars embebidas en Firestore (guardadas en collect).
    if event is None and league in ("NBA", "NBA_GL"):
        _espn_odds = game.get("espn_odds")
        if _espn_odds:
            event = _build_event_from_espn_odds(home_name, away_name, _espn_odds)
            if event:
                logger.info(
                    "basketball_analyzer(%s): odds ESPN/Caesars home_ml=%s away_ml=%s spread=%s total=%s [%s vs %s]",
                    match_id, _espn_odds.get("home_ml"), _espn_odds.get("away_ml"),
                    _espn_odds.get("spread"), _espn_odds.get("total"),
                    home_name, away_name,
                )
            else:
                logger.info(
                    "basketball_analyzer(%s): ESPN odds incompletas (home_ml=%s away_ml=%s) — sin event [%s vs %s]",
                    match_id, _espn_odds.get("home_ml"), _espn_odds.get("away_ml"),
                    home_name, away_name,
                )
        else:
            logger.info(
                "basketball_analyzer(%s): sin odds ESPN en Firestore — recollect necesario [%s vs %s]",
                match_id, home_name, away_name,
            )

    base = {
        "match_id": match_id,
        "home_team": home_name,
        "away_team": away_name,
        "sport": "basketball",
        "league": league,
        "elo_sufficient": False,
        "h2h_sufficient": False,
        "external_context": injury_ctx["notes"],
    }

    predictions: list[dict] = []
    from shared.firestore_client import get_client as _get_fs_client
    _fs_batch = _get_fs_client().batch()  # WriteBatch: todas las writes en 1 RPC

    # Docs ya guardados de este partido (1 RPC): _save_and_alert no pisa uno alertado.
    _existing: dict[str, dict] = {}
    try:
        _refs = [col("predictions").document(f"{match_id}_{sfx}") for sfx in _DOC_SUFFIXES]
        for _snap in _get_fs_client().get_all(_refs):
            if _snap.exists:
                _existing[_snap.id] = _snap.to_dict() or {}
    except Exception:
        logger.warning("basketball_analyzer(%s): error leyendo docs previos", match_id, exc_info=True)

    # Las señales se encolan y se guardan/envían al final, tras el tope por partido.
    _queued: list[tuple[dict, str]] = []

    async def _emit(pred: dict, sfx: str) -> None:
        _queued.append((pred, sfx))

    # Over/Under: se evalúan los dos y se emite solo el de mayor EV al final.
    _side_cands: dict[str, list[dict]] = {"tot": [], "h1_tot": [], "q1_tot": []}

    # ── Moneyline ─────────────────────────────────────────────────────────────
    if event:
        ml = _get_moneyline_odds(event)
        if not ml:
            logger.info(
                "basketball_analyzer(%s): _get_moneyline_odds=None — sin h2h market en event "
                "bookmakers=%s [%s vs %s]",
                match_id,
                [{"bk": bk.get("key"), "mkts": [m.get("key") for m in bk.get("markets", [])]}
                 for bk in event.get("bookmakers", [])],
                home_name, away_name,
            )
        if ml:
            logger.info(
                "basketball_analyzer(%s): moneyline home_odds=%.3f away_odds=%.3f bk=%s "
                "p_home=%.3f conf=%.3f [%s vs %s]",
                match_id, ml["home_odds"], ml["away_odds"], ml.get("bookmaker"),
                rats["p_home_win"], conf, home_name, away_name,
            )
            # Guardia de divergencia extrema: descarta si modelo difiere >2.5× del mercado
            _impl_home = 1.0 / ml["home_odds"] if ml["home_odds"] > 1.0 else 1.0
            _impl_away = 1.0 / ml["away_odds"] if ml["away_odds"] > 1.0 else 1.0
            _p_home_chk = rats["p_home_win"]
            _p_away_chk = 1.0 - _p_home_chk
            if _p_home_chk > _impl_home * 2.5 or _p_away_chk > _impl_away * 2.5:
                logger.warning(
                    "basketball_analyzer(%s): divergencia extrema modelo/mercado — "
                    "p_home=%.3f impl_home=%.3f p_away=%.3f impl_away=%.3f — "
                    "señal moneyline descartada [%s vs %s]",
                    match_id, _p_home_chk, _impl_home, _p_away_chk, _impl_away,
                    home_name, away_name,
                )
                ml = None
            # NOTA: el guard de divergencia ABSOLUTA (0.10) ya NO se evalúa aquí pre-bucle.
            # Antes hacía max(div_home, div_away) y mataba el partido entero si CUALQUIER
            # lado divergía — direction-blind doble: cortaba favoritos sobreconfiados (que
            # ganan igual, ver fútbol) y además el lado que ni se iba a apostar. Ahora el
            # check es DIRECCIONAL y per-lado dentro del bucle (solo underdogs, cuota>=frontera).
        if ml:
            _league_min_edge = _LEAGUE_MIN_EDGE.get(league, BASKETBALL_MIN_EDGE)
            _ml_candidates: list[dict] = []
            for team, prob, odds, tag, team_seed, opp_seed in [
                (home_name, rats["p_home_win"], ml["home_odds"], "home", home_seed, away_seed),
                (away_name, 1.0 - rats["p_home_win"], ml["away_odds"], "away", away_seed, home_seed),
            ]:
                # Filtro seed: si el equipo seleccionado es peor en seed por >3 → no señal
                if team_seed and opp_seed and (team_seed - opp_seed) > 3:
                    logger.info(
                        "basketball_analyzer(%s): señal %s descartada — "
                        "seed %d vs rival seed %d (diff>3) [%s]",
                        match_id, tag, team_seed, opp_seed, team,
                    )
                    continue
                # NBA_UNDERDOG_EXTREME: visitante con odds > 6.00 no tiene valor apostable en NBA
                if tag == "away" and odds > 6.00:
                    logger.info(
                        "basketball_analyzer(%s): NBA_UNDERDOG_EXTREME: %s descartado "
                        "(odds=%.2f > 6.00) [%s vs %s]",
                        match_id, team, odds, home_name, away_name,
                    )
                    continue
                # NBA_UNDERDOG_EXTREME: visitante con odds > 4.00 y win_prob < 20% → sin valor
                if tag == "away" and odds > 4.00 and prob < 0.20:
                    logger.info(
                        "basketball_analyzer(%s): NBA_UNDERDOG_EXTREME: %s descartado "
                        "(odds=%.2f > 4.00, win_prob=%.1f%%) [%s vs %s]",
                        match_id, team, odds, prob * 100, home_name, away_name,
                    )
                    continue
                # Guard de divergencia DIRECCIONAL per-lado (espejo de fútbol/tenis): solo
                # bloquea si el lado apostado es UNDERDOG (odds >= frontera) y el modelo se
                # separa de la implícita > SPORTS_MAX_DIVERGENCE. Favoritos claros exentos
                # (la divergencia alta ahí es esperable, no edge inflado de longshot).
                _impl_sel = 1.0 / odds if odds > 1.0 else 1.0
                _div_sel = prob - _impl_sel
                if odds >= SPORTS_DIVERGENCE_UNDERDOG_ODDS and _div_sel > SPORTS_MAX_DIVERGENCE:
                    logger.info(
                        "basketball_analyzer(%s): SKIP_HIGH_DIVERGENCE [underdog] %s @ %.2f | "
                        "calculated_prob=%.3f implícita=%.3f divergencia=%.3f > %.2f — descartada "
                        "(edge inflado de underdog; favoritos <%.2f exentos) [%s vs %s]",
                        match_id, team, odds, prob, _impl_sel, _div_sel, SPORTS_MAX_DIVERGENCE,
                        SPORTS_DIVERGENCE_UNDERDOG_ODDS, home_name, away_name,
                    )
                    continue
                # Descuento elite: rival con seed ≤2 → bookmakers más eficientes, −20% edge
                edge_discount = 0.80 if (opp_seed and opp_seed <= 2) else 1.0
                from analyzers.value_bet_engine import calculate_ev as _cev
                _ev_check = _cev(prob, odds)
                if _ev_check <= _league_min_edge or conf <= SPORTS_MIN_CONFIDENCE:
                    logger.info(
                        "basketball_analyzer(%s): ML %s FILTRADO — "
                        "ev=%.4f (min=%.2f league=%s) conf=%.3f (min=%.2f) seed=%s opp_seed=%s [%s vs %s]",
                        match_id, tag, _ev_check, _league_min_edge, league,
                        conf, SPORTS_MIN_CONFIDENCE,
                        team_seed, opp_seed, home_name, away_name,
                    )
                    continue  # antes solo logueaba y _make_pred aplicaba el umbral genérico
                pred = _make_pred(base, "h2h", team, odds, prob,
                                  sigs, conf, match_date, weights_version, ml["bookmaker"],
                                  edge_discount=edge_discount)
                if pred:
                    _ml_candidates.append(pred)
            _ml_pick = _best_side(_ml_candidates)
            if _ml_pick:
                await _emit(_ml_pick, "ml")

    # ── Spread ────────────────────────────────────────────────────────────────
    if event:
        sp = _get_spread_odds(event)
        if sp:
            home_line = sp["home_line"]  # negativo = home da puntos
            p_covers = float(norm.cdf(0, loc=-(margin + home_line),
                                       scale=BASKETBALL_SPREAD_SIGMA))
            sel = f"{home_name} {home_line:+.1f}"
            pred = _make_pred(base, "spread", sel, sp["home_odds"],
                              round(p_covers, 4),
                              {**sigs, "expected_margin": round(margin, 2)},
                              conf * 0.9, match_date, weights_version, sp["bookmaker"])
            if pred:
                await _emit(pred, "spread")

    # ── Totals ────────────────────────────────────────────────────────────────
    if event:
        tot = _get_totals_odds(event)
        if tot:
            exp_total = rats["exp_home"] + rats["exp_away"]

            # Guardia de escala: si los raw_matches tienen goals en escala de fútbol
            # (0-4 por partido) en vez de puntos NBA (85-130), exp_total sale < 50.
            # En ese caso la señal O/U sería espuria (edge ~48% falso) → descartar.
            if exp_total < 50:
                logger.warning(
                    "basketball_analyzer(%s): exp_total=%.1f < 50 — escala incorrecta, "
                    "O/U omitido [%s vs %s]",
                    match_id, exp_total, home_name, away_name,
                )
                tot = None

        if tot:
            # Playoffs NBA: ritmo más lento → totales ~8% inferiores a temporada regular
            _series_title = str(game.get("series_title", "")).lower()
            _is_playoff = (
                game.get("playoff") is True
                or "round" in _series_title
                or "finals" in _series_title
                or "playoffs" in _series_title
            )
            if _is_playoff:
                _total_original = exp_total
                exp_total = round(exp_total * 0.92, 1)
                logger.info(
                    "basketball_analyzer(%s): PLAYOFF_DISCOUNT aplicado: %.1f → %.1f",
                    match_id, _total_original, exp_total,
                )

            line = tot["line"]
            p_over = float(1.0 - norm.cdf(line, loc=exp_total,
                                           scale=BASKETBALL_SPREAD_SIGMA * 1.2))
            for sel, prob, odds_k in [
                (f"Over {line:.1f}", round(p_over, 4), tot["over_odds"]),
                (f"Under {line:.1f}", round(1.0 - p_over, 4), tot["under_odds"]),
            ]:
                pred = _make_pred(
                    base, "totals", sel, odds_k, prob,
                    {**sigs, "expected_total": round(exp_total, 1)},
                    conf * 0.9, match_date, weights_version, tot["bookmaker"]
                )
                if pred:
                    _side_cands["tot"].append(pred)

    # ── PRIMERA MITAD — SPREAD y TOTALS ──────────────────────────────────────
    # Modelo: H1 ≈ 48% del total esperado (NBA historical average)
    H1_FACTOR = 0.48
    exp_total = rats["exp_home"] + rats["exp_away"]
    _h1_scale_ok = exp_total >= 50  # misma guardia que totals: escala NBA válida
    exp_h1_total  = exp_total  * H1_FACTOR
    exp_h1_margin = margin     * H1_FACTOR

    # H1 spread: intentar The Odds API markets h1_spreads; si no, derivar
    for mkt_key, (h1_line_ref, odds_key_sfx, p_h1_cover) in {
        "h1_spreads": (
            round(exp_h1_margin, 1),
            "home_odds",
            float(norm.cdf(0, loc=-(exp_h1_margin + 0.5), scale=BASKETBALL_SPREAD_SIGMA * 0.7)),
        ),
    }.items():
        h1_sp = _get_market_odds_by_key(event, mkt_key) if event else None
        if h1_sp:
            h1_line  = h1_sp.get("home_line", h1_line_ref)
            h1_odds  = h1_sp.get("home_odds", 0)
            p_h1_cov = float(norm.cdf(0, loc=-(exp_h1_margin + h1_line),
                                      scale=BASKETBALL_SPREAD_SIGMA * 0.7))
        else:
            # Sin odds directas → skip (no hay precio de mercado para calcular edge)
            continue

        sel = f"{home_name} {h1_line:+.1f} H1"
        pred = _make_pred(
            base, "basketball_h1_spread", sel, h1_odds, round(p_h1_cov, 4),
            {**sigs, "exp_h1_margin": round(exp_h1_margin, 2)},
            conf * 0.85, match_date, weights_version, h1_sp.get("bookmaker", "bet365"),
        )
        if pred:
            await _emit(pred, "h1_spread")

    # H1 totals
    h1_tot = _get_market_odds_by_key(event, "h1_totals") if event and _h1_scale_ok else None
    if h1_tot:
        h1_line_t = h1_tot.get("line", round(exp_h1_total, 1))
        p_h1_over = float(1.0 - norm.cdf(h1_line_t, loc=exp_h1_total,
                                          scale=BASKETBALL_SPREAD_SIGMA * 0.85))
        for sel, prob, ok in [
            (f"Over {h1_line_t:.1f} H1",  round(p_h1_over, 4), h1_tot.get("over_odds", 0)),
            (f"Under {h1_line_t:.1f} H1", round(1.0 - p_h1_over, 4), h1_tot.get("under_odds", 0)),
        ]:
            if ok <= 1:
                continue
            pred = _make_pred(
                base, "basketball_h1_totals", sel, ok, prob,
                {**sigs, "exp_h1_total": round(exp_h1_total, 1)},
                conf * 0.85, match_date, weights_version, h1_tot.get("bookmaker", "pinnacle"),
            )
            if pred:
                _side_cands["h1_tot"].append(pred)

    # ── PRIMER CUARTO TOTALS ──────────────────────────────────────────────────
    # Q1 ≈ 12% del total (NBA: cada cuarto ~25% de FH que es ~48% del total → 12%)
    Q1_FACTOR  = 0.12
    exp_q1_tot = exp_total * Q1_FACTOR
    q1_tot = _get_market_odds_by_key(event, "quarter_totals") if event else None
    if q1_tot:
        q1_line = q1_tot.get("line", round(exp_q1_tot, 1))
        p_q1_over = float(1.0 - norm.cdf(q1_line, loc=exp_q1_tot,
                                          scale=BASKETBALL_SPREAD_SIGMA * 0.5))
        for sel, prob, ok in [
            (f"Over {q1_line:.1f} Q1",  round(p_q1_over, 4), q1_tot.get("over_odds", 0)),
            (f"Under {q1_line:.1f} Q1", round(1.0 - p_q1_over, 4), q1_tot.get("under_odds", 0)),
        ]:
            if ok <= 1:
                continue
            pred = _make_pred(
                base, "basketball_q1_totals", sel, ok, prob,
                {**sigs, "exp_q1_total": round(exp_q1_tot, 1)},
                conf * 0.80, match_date, weights_version, q1_tot.get("bookmaker", "pinnacle"),
            )
            if pred:
                _side_cands["q1_tot"].append(pred)

    for _sfx, _cands in _side_cands.items():
        _pick = _best_side(_cands)
        if _pick:
            await _emit(_pick, _sfx)

    _kept = _cap_per_match(_queued, _existing, match_id)
    if len(_kept) < len(_queued):
        logger.info(
            "basketball_analyzer(%s): tope por partido — %s fuera, quedan %s",
            match_id, [s for p, s in _queued if not any(p is k for k, _ in _kept)],
            [s for _, s in _kept],
        )
    for pred, sfx in _kept:
        doc_id = f"{match_id}_{sfx}"
        pred["match_id"] = doc_id
        _reason = _shadow_reason(pred, sfx)
        if _reason:
            pred["shadow"] = True
            pred["shadow_reason"] = _reason
        if await _save_and_alert(pred, doc_id, game, batch=_fs_batch,
                                 existing=_existing.get(doc_id)):
            predictions.append(pred)

    try:
        _fs_batch.commit()
    except Exception:
        logger.error("basketball_analyzer(%s): error en batch commit", match_id, exc_info=True)

    if predictions:
        logger.info("basketball_analyzer(%s): %d señales — %s vs %s",
                    match_id, len(predictions), home_name, away_name)
    return predictions


def _get_market_odds_by_key(event: dict, market_key: str) -> dict | None:
    """Busca un mercado por key exacta en The Odds API event."""
    if not event:
        return None
    for bk in event.get("bookmakers", []):
        for mkt in bk.get("markets", []):
            if mkt.get("key") != market_key:
                continue
            result: dict = {"bookmaker": bk.get("key", "bet365")}
            over = under = line = home_odds = home_line = None
            for o in mkt.get("outcomes", []):
                nm = o.get("name", "").lower()
                pr = float(o.get("price", 0))
                try:
                    pt = float(o.get("point", 0))
                except (TypeError, ValueError):
                    pt = 0.0
                if nm == "over":   over  = pr; line = pt
                elif nm == "under": under = pr
                elif "home" in nm: home_odds = pr; home_line = pt
            if over and under:
                result.update({"over_odds": over, "under_odds": under, "line": line})
            if home_odds:
                result.update({"home_odds": home_odds, "home_line": home_line})
            if len(result) > 1:
                return result
    return None
