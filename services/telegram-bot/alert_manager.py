"""
Formateador y sender de alertas Telegram.
Flujo: sports-agent/polymarket-agent llaman POST /send-alert → alert_manager formatea y envia.
on_snapshot ELIMINADO — incompatible con min-instances=0.
"""
import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone

import httpx
from google.cloud.firestore_v1.base_query import FieldFilter

from shared.config import (
    TELEGRAM_CHAT_ID, TELEGRAM_TOKEN,
    TELEGRAM_SPORTS_THREAD_ID, TELEGRAM_POLY_THREAD_ID,
    SPORTS_MIN_EDGE, SPORTS_FOOTBALL_1X2_SHADOW, is_football_1x2,
    SPORTS_TENNIS_ODDS_ONLY_SHADOW, is_tennis_odds_only,
)
from shared.report_docs_cache import stamp

logger = logging.getLogger(__name__)

_BOT_BASE = "https://api.telegram.org/bot"
_HTTP_TIMEOUT = 10.0

# Umbral de cambio de cuota para disparar alerta (10%)
_ODDS_CHANGE_THRESHOLD = 0.10


def _bot_url(method: str) -> str:
    return f"{_BOT_BASE}{TELEGRAM_TOKEN}/{method}"


def _escape_md(text: str) -> str:
    """Escapa caracteres conflictivos en Telegram MarkdownV1 (solo _ y `)."""
    return str(text).replace("_", "\\_").replace("`", "\\`")


def _truncate_reasoning(text: str, max_chars: int = 800) -> str:
    """Trunca en el último punto/exclamación/interrogación para no cortar a mitad de frase."""
    if len(text) <= max_chars:
        return text
    truncated = text[:max_chars]
    for sep in (".", "!", "?"):
        last = truncated.rfind(sep)
        if last > max_chars // 2:
            return truncated[: last + 1]
    return truncated


async def send_message(
    text: str,
    chat_id: str | int | None = None,
    parse_mode: str = "Markdown",
    message_thread_id: int | None = None,
) -> bool:
    """
    Envia mensaje a chat_id via Bot API. Devuelve True si el envio fue exitoso.
    Reintenta hasta 3 veces en 429 usando retry_after del response body.
    Devuelve False sin reintentar en cualquier otro error.
    message_thread_id: topic thread en supergrupos (Sports=4, Polymarket=2, None=General).
    """
    if not TELEGRAM_TOKEN:
        logger.warning("send_message: TELEGRAM_TOKEN no configurado")
        return False

    target = str(chat_id) if chat_id is not None else str(TELEGRAM_CHAT_ID or "")
    if not target:
        logger.warning("send_message: sin chat_id destino")
        return False

    payload = {
        "chat_id": target,
        "text": text,
        "disable_web_page_preview": True,
    }
    if parse_mode:   # omitir la clave si es None/"" — Telegram rechaza parse_mode=null
        payload["parse_mode"] = parse_mode
    if message_thread_id is not None:
        payload["message_thread_id"] = message_thread_id

    for attempt in range(3):
        try:
            async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
                resp = await client.post(_bot_url("sendMessage"), json=payload)

            if resp.status_code == 200:
                return True

            if resp.status_code == 429:
                try:
                    retry_after = int(resp.json().get("parameters", {}).get("retry_after", 5))
                except Exception:
                    retry_after = 5
                logger.warning(
                    "send_message: 429 Too Many Requests — esperando %ds (intento %d/3)",
                    retry_after, attempt + 1,
                )
                await asyncio.sleep(retry_after)
                continue

            logger.error("send_message: Bot API respondio %d — %s", resp.status_code, resp.text[:200])
            return False

        except Exception:
            logger.error("send_message: error en intento %d/3", attempt + 1, exc_info=True)
            if attempt < 2:
                await asyncio.sleep(2)

    logger.error("send_message: todos los reintentos fallaron")
    return False


_SPORT_EMOJI = {
    "football": "⚽", "nba": "🏀", "basketball": "🏀",
    "euroleague": "🏀", "tennis": "🎾",
}

_LEAGUE_LABEL = {
    "SA": "Serie A", "PD": "La Liga", "BL1": "Bundesliga", "FL1": "Ligue 1",
    "CL": "Champions League", "EL": "Europa League", "ECL": "Conference League",
    "TU1": "Süper Lig", "NBA": "NBA", "EUROLEAGUE": "EuroLeague",
    "ATP_FRENCH_OPEN": "ATP Roland Garros", "WTA_FRENCH_OPEN": "WTA Roland Garros",
    "ATP_WIMBLEDON": "ATP Wimbledon", "WTA_WIMBLEDON": "WTA Wimbledon",
    "ATP_US_OPEN": "ATP US Open", "WTA_US_OPEN": "WTA US Open",
    "ATP_BARCELONA": "ATP Barcelona", "ATP_MUNICH": "ATP Munich",
    "WTA_STUTTGART": "WTA Stuttgart",
}

_MARKET_LABEL = {
    "h2h": "1X2", "totals": "Goles O/U", "btts": "Ambos marcan",
    "double_chance": "Doble oportunidad", "asian_handicap": "Hándicap asiático",
    "totals_3.5": "Goles O/U 3.5", "set_handicap": "Hándicap sets",
    "total_sets": "Total sets", "total_games": "Total games",
    "spread": "Hándicap puntos", "player_points": "Puntos jugador",
    "player_rebounds": "Rebotes jugador", "player_assists": "Asistencias jugador",
}


def _format_match_date_madrid(match_date) -> str:
    """
    Convierte match_date (datetime o ISO string) a hora Madrid.
    Devuelve: "📅 Hoy 24/05 a las 21:00 Madrid"
              "📅 Mañana 25/05 a las 02:30 Madrid"
              "📅 26/05 a las 19:00 Madrid"
    Devuelve "" si match_date es None o no parseable.
    """
    from zoneinfo import ZoneInfo

    madrid = ZoneInfo("Europe/Madrid")

    if match_date is None:
        return ""
    if isinstance(match_date, str):
        raw = match_date.strip()
        if not raw:
            return ""
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return ""
    elif hasattr(match_date, "strftime"):
        dt = match_date
    else:
        return ""

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    dt_madrid = dt.astimezone(madrid)
    today_madrid = datetime.now(madrid).date()
    match_day = dt_madrid.date()

    time_str = dt_madrid.strftime("%H:%M")
    date_str = dt_madrid.strftime("%d/%m")

    if match_day == today_madrid:
        return f"📅 Hoy {date_str} a las {time_str} Madrid"
    elif match_day == today_madrid + timedelta(days=1):
        return f"📅 Mañana {date_str} a las {time_str} Madrid"
    else:
        return f"📅 {date_str} a las {time_str} Madrid"


def _shown_intensity(prediction: dict) -> str:
    """Emoji del nivel que ve el canal (shared/signal_tier: el del generador; si no viene, sobre
    el EV con los cortes del motor). Lo usan el formato y el registro en alerts_sent."""
    from shared.signal_tier import shown_emoji
    _ev_raw = prediction.get("ev")
    ev = _ev_raw if _ev_raw is not None else prediction.get("edge")
    return shown_emoji(prediction.get("intensity"), ev)


# Historial por segmento (model_weights/segment_history, lo recalcula el aprendizaje nocturno).
# Se lee como mucho cada 30 min; si falla, la alerta sale sin la línea.
_SEG_TTL_S = 1800
_seg_cache: dict = {"at": None, "doc": None}
_SPORT_NAME = {"football": "Fútbol", "basketball": "Baloncesto", "tennis": "Tenis"}


def _segment_history_doc() -> dict | None:
    now = datetime.now(timezone.utc)
    if _seg_cache["at"] and (now - _seg_cache["at"]).total_seconds() < _SEG_TTL_S:
        return _seg_cache["doc"]
    try:
        from shared.firestore_client import col
        from shared.segment_history import DOC
        snap = col(DOC[0]).document(DOC[1]).get()
        doc = snap.to_dict() if snap.exists else None
        _seg_cache["doc"] = doc if isinstance(doc, dict) else None
    except Exception:
        logger.warning("segment_history: no se pudo leer — alerta sin historial", exc_info=True)
        _seg_cache["doc"] = None
    _seg_cache["at"] = now
    return _seg_cache["doc"]


# Ajustes de la revisión mensual de niveles (shared/tier_review, model_weights/tier_adjustments).
# Solo existen si el usuario aprobó una propuesta (sports-tier-review, confirmar=APLICAR).
_adj_cache: dict = {"at": None, "factors": {}}


def _tier_factors() -> dict:
    now = datetime.now(timezone.utc)
    if _adj_cache["at"] and (now - _adj_cache["at"]).total_seconds() < _SEG_TTL_S:
        return _adj_cache["factors"]
    try:
        from shared.tier_review import current_factors
        f = current_factors()
        _adj_cache["factors"] = f if isinstance(f, dict) else {}
    except Exception:
        logger.warning("tier_adjustments: no se pudo leer — alerta sin ajuste", exc_info=True)
        _adj_cache["factors"] = {}
    _adj_cache["at"] = now
    return _adj_cache["factors"]


def _apply_tier_adjustment(prediction: dict) -> tuple[dict, str]:
    """(señal con nivel y Kelly ajustados, línea explicativa) o (señal intacta, "").
    Solo baja la etiqueta y el Kelly mostrados; EV, cuota y el envío no cambian."""
    try:
        from shared.tier_review import adjust
        adj = adjust(prediction, _tier_factors())
    except Exception:
        logger.warning("send_sports_alert: ajuste de nivel falló — alerta sin ajuste", exc_info=True)
        return prediction, ""
    if not adj:
        return prediction, ""
    out = {**prediction, "intensity": adj["intensity"], "intensity_model": adj["intensity_model"],
           "kelly_fraction": adj["kelly_fraction"], "kelly_model": adj["kelly_model"]}
    line = (f"🔧 Revisión mensual aprobada: nivel {adj['intensity_model']} → {adj['intensity']}, "
            f"Kelly {adj['kelly_model'] * 100:.1f} % → {adj['kelly_fraction'] * 100:.1f} % "
            f"(este segmento ha cumplido {adj['k'] * 100:.0f} % de la ventaja que veía el modelo)")
    return out, line


def _pct(x: float) -> str:
    return f"{x * 100:.0f} %".replace("-", "−")


def _segment_history_line(prediction: dict, history: dict | None) -> str:
    """Línea informativa con el historial del segmento de la alerta ("" sin datos).
    Sin corchetes ni guiones bajos: el mensaje va en Markdown."""
    from shared.segment_history import pick, sport_of, verdict
    if not history:
        return ""
    key, s, n_sport = pick(history, prediction)
    sport = sport_of(prediction.get("sport"))
    if s is None:
        return f"📚 Historial: muestra corta ({n_sport} graduadas en {_SPORT_NAME.get(sport, sport)})"
    _sp, league, market, tier = key.split("|")
    parts = [_SPORT_NAME.get(sport, sport)]
    if league != "*":
        parts.append(_LEAGUE_LABEL.get(league, league))
    if market != "*":
        parts.append(_MARKET_LABEL.get(market, market.replace("_", " ")))
    if tier != "*":
        parts.append(tier)
    label = _escape_md(" · ".join(parts))
    ci = (f" (IC95 {_pct(s['roi_lo'])} a {_pct(s['roi_hi'])})"
          if s.get("roi_lo") is not None else "")
    since = str(history.get("since") or "")[:10]
    since = f"{since[8:10]}/{since[5:7]}" if len(since) == 10 else "?"
    return (f"📚 Historial desde {since} ({label}): {s['wins']}/{s['n']} = {_pct(s['wins'] / s['n'])}"
            f" · esperado por cuota {_pct(s['expected'])} · ROI {_pct(s['roi'])}{ci} · {verdict(s)}")


def _bookmaker_line(bookmaker) -> tuple[str, bool]:
    """(línea de la casa para la alerta, ¿solo referencia?). Sin casa en la señal → ('', False)
    y la alerta sale como siempre. Casa fuera de la lista de casas con licencia en España
    (shared/es_bookmakers.py) → aviso 'solo referencia' y, si la marca tiene versión .es,
    se nombra (su cuota puede ser otra)."""
    if not bookmaker or not str(bookmaker).strip():
        return "", False
    from shared.es_bookmakers import display_name, es_counterpart, is_es_sportsbook

    book = str(bookmaker).strip()
    if is_es_sportsbook(book):
        return f"🏦 Casa: {_escape_md(display_name(book))}\n", False
    line = f"🏦 Casa: {_escape_md(book)} — ⚠️ solo referencia: casa sin licencia en España\n"
    counterpart = es_counterpart(book)
    if counterpart is not None:
        line += f"ℹ️ Existe {_escape_md(counterpart.name)}: su cuota puede ser distinta, compruébala\n"
    return line, True


def _format_alert_unified(prediction: dict) -> str:
    """Formato unificado para todos los deportes y mercados."""
    sport = prediction.get("sport", "football")
    market_type = prediction.get("market_type", "h2h")
    # edge y EV son magnitudes distintas, y la alerta enseñaba solo edge mientras el motor
    # decide por EV (tiers de intensidad, LEAGUE_MIN_EDGE, gate de envío). En cuotas altas
    # divergen mucho: se veía un número que no era el que había filtrado. Ahora salen las
    # dos, etiquetadas, y la intensidad se lee del propio motor.
    edge = float(prediction.get("edge") or 0)
    _ev_raw = prediction.get("ev")
    ev = float(_ev_raw) if _ev_raw is not None else edge
    conf = float(prediction.get("confidence") or 0)
    odds = float(prediction.get("odds") or 0)
    kelly = float(prediction.get("kelly_fraction") or 0)
    league_code = prediction.get("league", "?")

    # Intensidad — el motor ya la calculó sobre EV (value_bet_engine, paso 6) y viaja en
    # la señal. Si no viene (otros generadores), se reconstruye sobre EV, nunca sobre edge.
    _INTENSITY_BY_EMOJI = {
        "🔥": "🔥 SEÑAL FUERTE",
        "✅": "✅ SEÑAL DETECTADA",
        "📊": "📊 SEÑAL MODERADA",
    }
    intensity = _INTENSITY_BY_EMOJI[_shown_intensity(prediction)]

    sport_emoji = _SPORT_EMOJI.get(sport, "🏟")
    league_label = _escape_md(_LEAGUE_LABEL.get(league_code, league_code))
    home = _escape_md(prediction.get("home_team", "?"))
    away = _escape_md(prediction.get("away_team", "?"))

    market_label = _escape_md(_MARKET_LABEL.get(market_type, market_type.replace("_", " ").title()))

    selection = prediction.get("selection") or prediction.get("team_to_back", "?")
    selection = _escape_md(str(selection))

    # Top 3 factores por valor absoluto
    signals = prediction.get("signals") or prediction.get("factors") or {}
    top3 = sorted(signals.items(), key=lambda x: -abs(float(x[1])))[:3]
    factors_text = ", ".join(f"{k.replace('_', ' ')} {float(v):.2f}" for k, v in top3) or "—"

    # Odds movement line
    om = prediction.get("odds_movement") or {}
    om_flag = om.get("flag", "NONE")
    om_line = ""
    if om_flag == "SMART_MONEY":
        pct = abs(float(om.get("pct_change_6h", 0))) * 100
        direction = om.get("direction", "")
        om_line = f"\n📉 Cuota bajó {pct:.0f}% en 6h — posible smart money ({direction})"
    elif om_flag == "FADING":
        pct = abs(float(om.get("pct_change_24h", 0))) * 100
        direction = om.get("direction", "")
        om_line = f"\n📈 Cuota subió {pct:.0f}% en 24h — bookmaker alargando ({direction})"

    _date_madrid = _format_match_date_madrid(prediction.get("match_date"))
    _date_line = f"{_date_madrid}\n" if _date_madrid else ""

    # Casa de la cuota (si la señal la trae). Sin licencia en España → solo referencia:
    # sin stake sugerido (Kelly) ni nada que se lea como instrucción de apuesta. Solo cambia
    # la presentación; la señal se elige y se envía igual (decisión del usuario, 19-nov).
    book_line, reference_only = _bookmaker_line(prediction.get("bookmaker"))
    kelly_line = ("🧮 Sin stake sugerido: cuota de referencia, no apostable desde España"
                  if reference_only else f"🧮 Kelly: {kelly:.1%} del bankroll")

    msg = (
        f"{intensity} | {sport_emoji} {league_label}\n"
        f"{home} vs {away}\n"
        f"{_date_line}"
        f"Mercado: {market_label} | Selección: *{selection}*\n"
        f"Cuota: *{odds:.2f}* | Confianza: *{conf:.0%}*\n"
        f"{book_line}"
        f"EV: *{ev:+.1%}* (es el que filtra) | Edge: *{edge:+.1%}*\n"
        f"Factores: {factors_text}"
        f"{om_line}\n"
        f"{kelly_line}"
    )
    ext_ctx = prediction.get("external_context") or []
    if ext_ctx:
        ctx_str = "; ".join(str(n) for n in ext_ctx[:3])
        msg += f"\n⚠️ Contexto: {ctx_str}"
    if abs(ev) > 0.20:
        msg += "\n⚠️ EV alto — posible sobreestimación del modelo (no validado con histórico)."
    msg += "\n\n⚠️ Apuesta responsablemente. No es asesoramiento financiero."
    return msg


def _format_sports_alert(prediction: dict) -> str:
    """Formatea predicción deportiva. Soporta market_type h2h y totals."""
    home = _escape_md(prediction.get("home_team", "?"))
    away = _escape_md(prediction.get("away_team", "?"))
    league_code = prediction.get("league", "?")
    league = _escape_md(_LEAGUE_LABEL.get(league_code, league_code))
    sport = prediction.get("sport", "football")
    market_type = prediction.get("market_type", "h2h")
    emoji = _SPORT_EMOJI.get(sport, "🏟")

    _date_madrid = _format_match_date_madrid(prediction.get("match_date"))
    date_str = _date_madrid if _date_madrid else "?"

    odds = float(prediction.get("odds") or 0)
    edge = float(prediction.get("edge") or 0)
    confidence = float(prediction.get("confidence") or 0)
    kelly = float(prediction.get("kelly_fraction") or 0)

    if edge >= 0.15:
        label = "🔥 SEÑAL FUERTE"
    elif edge >= 0.10:
        label = "✅ SEÑAL DETECTADA"
    else:
        label = "📊 SEÑAL MODERADA"
    header = f"{emoji} {label}\n\n"
    match_line = f"🏟 {home} vs {away}\n🏆 {league} | {date_str}\n\n"

    if market_type == "totals":
        selection = _escape_md(prediction.get("selection", "Over 2.5"))
        factors = prediction.get("factors", {})
        xg_total = factors.get("expected_total", "?")
        home_xg = factors.get("home_xg")
        away_xg = factors.get("away_xg")
        xg_line = ""
        if home_xg is not None and away_xg is not None:
            xg_line = f"• xG: {float(home_xg):.2f} + {float(away_xg):.2f} = {float(xg_total):.2f} esp.\n"
        bet_line = f"✅ Apostar: *{selection} goles @ {odds:.2f}*\n"
        stats_block = (
            f"📊 Edge: *+{edge:.1%}* | Confianza: *{confidence:.0%}*\n\n"
            f"Modelo Poisson:\n"
            f"{xg_line}"
        )
    else:
        team_to_back = _escape_md(prediction.get("team_to_back", "?"))
        signals = prediction.get("signals", prediction.get("factors", {}))
        poisson = float(signals.get("poisson") or 0)
        elo = float(signals.get("elo") or 0)
        form = float(signals.get("form") or 0)
        h2h_sig = float(signals.get("h2h") or 0)
        bet_line = f"✅ Apostar a: *{team_to_back}* a ganar @ *{odds:.2f}*\n"
        stats_block = (
            f"📊 Edge: *+{edge:.1%}* | Confianza: *{confidence:.0%}*\n\n"
            f"Señales del modelo:\n"
            f"• Poisson: {poisson:.0%} | ELO: {elo:.0%}\n"
            f"• Forma: {form:.0%} | H2H: {h2h_sig:.0%}\n"
        )

    kelly_line = f"\n🧮 Kelly sugerido: {kelly:.1%} del bankroll\n\n"
    footer = "⚠️ Apuesta responsablemente. No es asesoramiento financiero."

    return header + match_line + bet_line + stats_block + kelly_line + footer


_CATEGORY_EMOJI = {
    "crypto":      "🪙",
    "sports":      "🏀",
    "geopolitics": "🌍",
    "economy":     "📉",
    "politics":    "🗳️",
}


def _format_poly_alert(analysis: dict) -> str:
    """Formatea senal de Polymarket con categoria, intensidad, cierre y volumen."""
    from datetime import datetime, timezone

    question = _escape_md(analysis.get("question", "?"))
    market_price_yes = float(analysis.get("market_price_yes", 0))
    real_prob = float(analysis.get("real_prob", 0))
    edge = float(analysis.get("edge") or 0)
    abs_edge = abs(edge)
    confidence = float(analysis.get("confidence") or 0)
    recommendation = analysis.get("recommendation", "PASS")
    reasoning = _escape_md(_truncate_reasoning(str(analysis.get("reasoning", ""))))
    volume_spike = bool(analysis.get("volume_spike", False))
    smart_money = bool(analysis.get("smart_money_detected", False))
    category = str(analysis.get("category") or "").lower()
    volume_24h = float(analysis.get("volume_24h") or 0)

    # FIX-POLY-FORMAT: línea de acción explícita para claridad del outcome
    _action_map = {
        "BUY_YES": "🟢 COMPRAR YES — el mercado infravalora esta probabilidad",
        "BUY_NO":  "🔴 COMPRAR NO — el mercado sobrevalora esta probabilidad",
        "WATCH":   "👁 OBSERVAR — señal débil, monitorear evolución",
    }
    action_line = _action_map.get(recommendation, "") + "\n" if recommendation in _action_map else ""

    # Intensidad basada en edge absoluto
    if abs_edge > 0.15:
        intensity = "🔴 SEÑAL FUERTE"
    elif abs_edge > 0.10:
        intensity = "🟡 SEÑAL DETECTADA"
    else:
        intensity = "🟢 SEÑAL MODERADA"

    # Categoría con emoji
    cat_emoji = _CATEGORY_EMOJI.get(category, "🔮")
    cat_line = f"{cat_emoji} {category}\n" if category else ""

    # Días hasta cierre — icono según urgencia (>30d filtrado en alert_engine)
    close_line = ""
    end_date_iso = analysis.get("end_date_iso")
    if end_date_iso:
        try:
            end_dt = datetime.fromisoformat(str(end_date_iso))
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=timezone.utc)
            days_left = (end_dt - datetime.now(timezone.utc)).days
            date_label = end_dt.strftime("%d/%m")
            if days_left <= 7:
                time_icon = "⚡"
            elif days_left <= 14:
                time_icon = "📅"
            else:
                time_icon = "🕐"
            close_line = f"{time_icon} Cierra en {days_left}d ({date_label})"
            if days_left < 3:
                close_line += " — ⚡ *CIERRA PRONTO* — precio actual muy relevante"
        except Exception:
            pass

    # Volumen 24h
    vol_line = ""
    if volume_24h > 0:
        if volume_24h >= 1_000_000:
            vol_str = f"${volume_24h / 1_000_000:.1f}M"
        elif volume_24h >= 1_000:
            vol_str = f"${volume_24h:,.0f}"
        else:
            vol_str = f"${volume_24h:.0f}"
        vol_line = f"💧 Vol 24h: {vol_str}"

    # Línea combinada cierre + volumen
    meta_parts = [p for p in (close_line, vol_line) if p]
    meta_line = (" | ".join(meta_parts) + "\n") if meta_parts else ""

    # Smart money
    smart_line = "\n🧠 *SMART MONEY detectado*\n" if (volume_spike or smart_money) else "\n"

    # FIX-POLY-LINK: slug es el event slug de Gamma API → URL /event/{slug}.
    # Si slug vacío, usar market_id (condition_id) como fallback con /market/.
    slug = str(analysis.get("slug") or "")
    market_id_fallback = str(analysis.get("market_id") or "")
    if slug:
        link_line = f"🔗 [Ver mercado](https://polymarket.com/event/{slug})\n"
    elif market_id_fallback:
        link_line = f"🔗 [Ver mercado](https://polymarket.com/market/{market_id_fallback})\n"
    else:
        link_line = ""

    whale_info = str(analysis.get("whale_info") or "")
    whale_line = f"{whale_info}\n" if whale_info else ""

    data_quality = str(analysis.get("data_quality") or "")
    data_quality_line = "⚠️ Sin datos externos verificables — ancla: precio mercado ±15%\n" if data_quality == "improvised" else ""

    # Reenvío del mismo mercado+dirección (alert_engine: 1 como máximo, con mejora de precio)
    resend_line = ""
    _rs = analysis.get("alert_resend")
    if isinstance(_rs, dict) and _rs.get("prev_price") is not None:
        try:
            _rs_day = datetime.fromisoformat(str(_rs.get("prev_sent_at"))).strftime("%d/%m")
        except Exception:
            _rs_day = "?"
        resend_line = (
            f"🔁 REENVÍO — ya enviada el {_rs_day} con YES {float(_rs['prev_price']):.0%}; "
            f"ahora precio mejor para esta apuesta. No cuenta como apuesta nueva.\n"
        )

    high_edge_line = (
        "⚠️ Edge alto — posible sobreestimación del modelo (edge no validado con histórico).\n"
        if abs_edge > 0.20 else ""
    )

    return (
        f"🔮 OPORTUNIDAD POLYMARKET — {intensity}\n"
        f"{cat_line}"
        f"{resend_line}"
        f"\n❓ {question}\n\n"
        f"{action_line}"
        f"💰 Precio YES: *{market_price_yes:.0%}* → IA: *{real_prob:.0%}* (*{edge:+.0%}* edge)\n"
        f"🎯 Confianza: *{confidence:.0%}*\n"
        f"{meta_line}"
        f"{link_line}"
        f"{data_quality_line}"
        f"{smart_line}"
        f"{whale_line}"
        f"💭 {reasoning}\n\n"
        f"{high_edge_line}"
        f"⚠️ Apuesta responsablemente. No es asesoramiento financiero."
    )


def _alert_key(data: dict, edge: float = 0.0) -> str:
    """
    Genera clave de deduplicacion. Edge excluido — mismo partido/mercado/seleccion = misma clave.

    Deportes (tiene home_team + away_team + sport):
      Base = "{home}_vs_{away}" en minúsculas.
      Clave = "{base}_{market}_{selection}"
      Esto agrupa todos los juegos de una misma serie (ej. NBA Playoffs Game 3, 4, 5…)
      bajo el mismo slot de dedup, evitando alertas duplicadas cuando varios
      partidos de la misma eliminatoria están en ventana al mismo tiempo.

    Polymarket / mercados sin equipos (no tiene sport):
      Base = match_id / market_id (específico del mercado).
    """
    market = data.get("market_type") or "h2h"
    team = data.get("team_to_back") or data.get("selection") or ""

    home = data.get("home_team", "")
    away = data.get("away_team", "")
    sport = data.get("sport", "")

    if home and away and sport:
        # Dedup basado en equipos — independiente del game-specific match_id
        base = f"{home.lower().strip()}_vs_{away.lower().strip()}"
        return f"{base}_{market}_{team}"

    # Polymarket y otras fuentes sin home/away
    id_field = data.get("match_id") or data.get("market_id") or "unknown"
    return f"{id_field}_{market}_{team}"


def _safe_doc_id(key: str) -> str:
    """Convierte alert_key a Firestore document ID válido (sin / ni caracteres especiales)."""
    return re.sub(r"[^a-zA-Z0-9_-]", "_", str(key))[:500]


def _claim_alert_slot(key: str, alert_type: str) -> bool:
    """
    Reserva atómicamente el slot de dedup para esta alerta.
    - Usa document ID = sanitized key (idempotente, no duplica docs).
    - Pre-escribe ANTES de enviar: reduce ventana de race condition a <20ms.
    - Devuelve True si OK para enviar, False si ya enviado en las últimas 24h.
    - Fail-open: si Firestore falla, devuelve True (prefiere alerta duplicada
      a silencio).
    """
    from shared.firestore_client import col
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=24)
    doc_id = _safe_doc_id(key)
    ref = col("alerts_sent").document(doc_id)
    try:
        snap = ref.get()
        if snap.exists:
            _sat = snap.to_dict().get("sent_at")
            if _sat is not None:
                if hasattr(_sat, "tzinfo") and _sat.tzinfo is None:
                    _sat = _sat.replace(tzinfo=timezone.utc)
                if _sat >= cutoff:
                    logger.info("_claim_alert_slot: dedup 24h → omitida (%s)", key)
                    return False
        # Pre-write antes de enviar — si otro proceso leyó antes que nosotros
        # escribamos, puede haber un duplicado; pero la ventana es <20ms.
        ref.set({"alert_key": key, "sent_at": now, "type": alert_type})
        return True
    except Exception as exc:
        logger.error("_claim_alert_slot(%s): error Firestore → fail-open: %s", key, exc)
        return True


def _release_alert_slot(key: str) -> None:
    """Libera el slot reservado por _claim_alert_slot cuando Telegram no aceptó el
    mensaje: si no, el reintento del agente chocaría con el dedup 24 h sin que nada
    hubiera llegado a Telegram."""
    from shared.firestore_client import col
    try:
        col("alerts_sent").document(_safe_doc_id(key)).delete()
    except Exception as exc:
        logger.error("_release_alert_slot(%s): no se pudo liberar el slot: %s", key, exc)


# ── Una alerta por partido y mercado (baloncesto, fútbol, tenis) ─────────────
# Nació para baloncesto y desde 2026-10-22 cubre también fútbol y tenis: con el dedup
# genérico de 24h la misma señal de fútbol salía cada día hasta el partido (82 de 145
# envíos del 26-sep al 22-oct eran reenvíos). Baloncesto conserva su prefijo de clave
# y su type (sports_bball) para no perder los slots ya tomados.
# La clave genérica (_alert_key) lleva equipo y línea y caduca a las 24h: con los partidos
# de Euroliga visibles una semana antes y 3-4 análisis al día, cada señal se reenviaba a
# diario, cada movimiento de línea (Over 167.5 → 178.5) contaba como señal nueva y un
# cambio de lado del modelo (Barça → Besiktas) salía como alerta contraria.
# Aquí la clave es partido+fecha+mercado y el slot vive hasta el inicio del partido
# (la fecha va en la clave, así que el siguiente cruce de los mismos equipos es otro slot).
# Con el slot tomado solo se reenvía por CAMBIO MATERIAL: mismo lado, misma línea, cuota
# al menos un 5% mejor que la enviada y EV no inferior; un único reenvío por slot.
# Cambio de lado, de línea o solo de tier → nunca.
_BBALL_SPORTS = ("basketball", "nba")
_SLOT_SPORTS = _BBALL_SPORTS + ("football", "tennis")
_BBALL_RESEND_MIN_ODDS_GAIN = 0.05
_BBALL_MAX_RESENDS = 1
_LINE_RE = re.compile(r"\s*([+-]?\d+(?:\.\d+)?)\s*(H1|Q1)?\s*$", re.IGNORECASE)
_BBALL_DOC_SUFFIX_RE = re.compile(r"_(ml(_home|_away)?|spread|tot(_over|_under)?|h1_.*|q1_.*)$")


def _bball_side_and_line(selection: str) -> tuple[str, float | None]:
    """'Over 176.5' → ('over', 176.5) · 'Paris Basketball -4.5' → ('paris basketball', -4.5)
    · 'Real Madrid' → ('real madrid', None) · 'Over 85.5 H1' → ('over', 85.5)."""
    sel = str(selection or "").strip()
    m = _LINE_RE.search(sel)
    if not m:
        return sel.lower(), None
    return sel[:m.start()].strip().lower(), float(m.group(1))


def _bball_slot_key(prediction: dict) -> str | None:
    """{bball|slot}_{home}_vs_{away}_{YYYY-MM-DD}_{mercado}. None si falta fecha o equipos."""
    home = str(prediction.get("home_team") or "").lower().strip()
    away = str(prediction.get("away_team") or "").lower().strip()
    day = str(prediction.get("match_date") or "")[:10]
    if not home or not away or len(day) != 10:
        return None
    market = prediction.get("market_type") or "h2h"
    prefix = "bball" if _is_bball(prediction) else "slot"
    return f"{prefix}_{home}_vs_{away}_{day}_{market}"


def _is_bball(prediction: dict) -> bool:
    return str(prediction.get("sport", "")).lower() in _BBALL_SPORTS


def _bball_resend_decision(prev: dict, side: str, line: float | None,
                           odds: float, ev: float) -> tuple[bool, str]:
    """¿El slot ya tomado admite esta señal? Devuelve (reenviar, motivo).
    El motivo empieza por un código fijo (cambio_lado, cambio_linea, reenvio_usado,
    sin_referencia, cuota_sin_mejora, ev_baja) para poder contar en logs qué corta.
    Un cambio de lado nunca se reenvía: un envío erróneo se corrige a mano con un
    mensaje de anulación."""
    if prev.get("side") != side:
        return False, f"cambio_lado {prev.get('side')!r} → {side!r}"
    if prev.get("line") != line:
        return False, f"cambio_linea {prev.get('line')} → {line}"
    if int(prev.get("resends") or 0) >= _BBALL_MAX_RESENDS:
        return False, "reenvio_usado"
    prev_odds = prev.get("odds")
    prev_ev = prev.get("ev")
    if prev_odds is None or prev_ev is None or float(prev_odds) <= 0:
        return False, "sin_referencia"
    # round: 2.20 → 2.31 es +5% justo, pero 2.2*1.05 = 2.3100000000000005 lo bloqueaba
    if round(odds / float(prev_odds) - 1, 4) < _BBALL_RESEND_MIN_ODDS_GAIN:
        return False, f"cuota_sin_mejora {odds:.2f} sobre {float(prev_odds):.2f}"
    if ev < float(prev_ev):
        return False, f"ev_baja {ev:.3f} bajo el enviado {float(prev_ev):.3f}"
    return True, f"cuota {float(prev_odds):.2f} → {odds:.2f}"


def _claim_match_slot(prediction: dict) -> tuple[bool, float | None]:
    """
    Slot por partido+fecha+mercado (baloncesto, fútbol, tenis), vivo hasta el inicio.
    Devuelve (enviar, cuota_previa): cuota_previa es None en el primer envío y la cuota
    ya enviada en un reenvío por cuota mejorada. Cada señal bloqueada deja en el log
    "BLOQUEADA motivo=<código>". Escrituras con
    precondición (create / update_time) para que dos analyze simultáneos no envíen los
    dos. Fail-open ante error de Firestore, igual que _claim_alert_slot.
    """
    from google.api_core import exceptions as gexc
    from shared.firestore_client import col, get_client

    key = _bball_slot_key(prediction)
    if key is None:  # sin fecha no hay slot por partido → dedup genérico de 24h
        return _claim_alert_slot(_alert_key(prediction), "sports"), None

    selection = prediction.get("selection") or prediction.get("team_to_back")
    if (prediction.get("market_type") or "h2h") == "h2h":
        # 1X2/ML no tiene línea: el número final es parte del nombre ("Stade Brestois 29",
        # "SC Paderborn 07"), no una línea que separar.
        side, line = str(selection or "").strip().lower(), None
    else:
        side, line = _bball_side_and_line(selection)
        # Fútbol/tenis: línea en campo aparte si la selección no la lleva. Baloncesto no:
        # la lleva siempre en la selección.
        if line is None and not _is_bball(prediction) and prediction.get("line") is not None:
            line = float(prediction["line"])
    odds = float(prediction.get("odds") or 0)
    _ev_raw = prediction.get("ev")
    ev = float(_ev_raw) if _ev_raw is not None else float(prediction.get("edge") or 0)
    now = datetime.now(timezone.utc)
    record = {
        "alert_key": key, "type": "sports_bball" if _is_bball(prediction) else "sports_slot",
        "sport": prediction.get("sport"), "sent_at": now,
        "side": side, "line": line, "odds": odds, "ev": ev,
        "selection": prediction.get("selection"),
        "match_date": str(prediction.get("match_date") or ""),
    }
    ref = col("alerts_sent").document(_safe_doc_id(key))
    try:
        snap = ref.get()
        if not snap.exists:
            try:
                ref.create({**record, "resends": 0})
            except gexc.Conflict:  # AlreadyExists hereda de Conflict
                logger.info("_claim_match_slot: BLOQUEADA motivo=carrera_perdida (%s)", key)
                return False, None
            return True, None
        prev = snap.to_dict() or {}
        resend, why = _bball_resend_decision(prev, side, line, odds, ev)
        if not resend:
            logger.info("_claim_match_slot: BLOQUEADA motivo=%s (%s)", why, key)
            return False, None
        try:
            ref.update(
                {**record, "resends": int(prev.get("resends") or 0) + 1},
                option=get_client().write_option(last_update_time=snap.update_time),
            )
        except gexc.FailedPrecondition:
            logger.info("_claim_match_slot: BLOQUEADA motivo=carrera_perdida_reenvio (%s)", key)
            return False, None
        logger.info("_claim_match_slot: REENVÍO por %s (%s)", why, key)
        return True, float(prev["odds"])
    except Exception as exc:
        logger.error("_claim_match_slot(%s): error Firestore → fail-open: %s", key, exc)
        return True, None


async def check_pending_odds_changes(current_odds_by_match: dict[str, float]) -> int:
    """
    Compara cuotas actuales vs cuotas en señales PENDIENTES de Firestore.
    Para cada PARTIDO con cambio > 10% en algún mercado → UNA alerta al topic Sports
    con todos los mercados que se movieron (antes era una alerta por mercado: un
    partido con varios mercados pendientes — h2h/spread/totals/ml_home/ml_away, cada
    uno un doc distinto en `predictions` — mandaba 5-8 mensajes de Telegram en el
    mismo ciclo por el mismo evento, puro ruido).
      - Si el cambio hace edge < 0 en algún mercado → línea marcada como advertencia.

    Args:
        current_odds_by_match: {match_id: cuota_actual} — proporcionado por el analyze.

    Returns:
        Número de alertas (partidos, no mercados) enviadas.
    """
    from shared.firestore_client import col
    from shared.match_timing import signal_is_too_late, kickoff_label

    if not current_odds_by_match:
        return 0

    try:
        pending_docs = list(
            col("predictions")
            .where(filter=FieldFilter("result", "==", None))
            .limit(200)
            .stream()
        )
    except Exception:
        logger.error("check_pending_odds_changes: error leyendo predictions pendientes", exc_info=True)
        return 0

    # Agrupar por partido físico (base_id): cada mercado del mismo partido es un doc
    # distinto en `predictions`, así que se recogen aquí y se manda una sola alerta
    # por partido más abajo.
    grouped: dict[str, list[dict]] = {}
    match_teams: dict[str, tuple[str, str]] = {}

    for doc in pending_docs:
        try:
            pred = doc.to_dict()

            # TIMING_GUARD real (igual que send_sports_alert): partido ya empezado o a
            # menos de SIGNAL_MIN_MINUTES_BEFORE_KICKOFF del inicio. Sustituye al guard
            # casero de 48h, que dejaba pasar cualquier partido ya jugado dentro de esa
            # ventana (Valencia CF vs Real Betis, 2026-08-26: alertado 19h después del
            # pitido inicial — el partido llevaba horas decidido).
            if signal_is_too_late(pred.get("match_date")):
                logger.info(
                    "check_pending_odds_changes: TIMING_GUARD descarta %s vs %s — inicio %s",
                    pred.get("home_team", "?"), pred.get("away_team", "?"),
                    kickoff_label(pred.get("match_date")),
                )
                continue

            # En sombra (1X2 de fútbol, tenis odds-only): tampoco sale su aviso de cambio de cuota.
            if _shadow_kind({**pred, "prediction_id": pred.get("prediction_id") or doc.id}):
                continue

            match_id = str(pred.get("match_id") or doc.id)
            # Extraer el match_id base (sin sufijos de mercado de baloncesto: _ml, _spread,
            # _tot, _h1_*, _q1_* — y los antiguos _ml_home/_ml_away/_tot_over/_tot_under)
            base_id = _BBALL_DOC_SUFFIX_RE.sub("", match_id)

            current_odds = current_odds_by_match.get(base_id) or current_odds_by_match.get(match_id)
            if current_odds is None:
                continue

            original_odds = float(pred.get("odds") or 0)
            if original_odds <= 1.0:
                continue

            pct_change = (current_odds - original_odds) / original_odds
            if abs(pct_change) <= _ODDS_CHANGE_THRESHOLD:
                continue

            # RISING_ODDS_BLOCK: cuota subiendo >20% = bookmaker tiene info negativa
            # (misma lógica que generate_signal en value_bet_engine.py)
            if pct_change > 0.20:
                logger.info(
                    "check_pending_odds_changes(%s): RISING_ODDS_BLOCK — cuota subió %.1f%% "
                    "→ señal descartada (bookmaker info negativa)",
                    match_id, pct_change * 100,
                )
                continue

            calculated_prob = float(pred.get("calculated_prob") or 0)
            new_edge = round(calculated_prob - (1.0 / current_odds), 4) if current_odds > 1 else 0.0

            match_teams.setdefault(base_id, (pred.get("home_team", "?"), pred.get("away_team", "?")))
            grouped.setdefault(base_id, []).append({
                "market": pred.get("market_type", "h2h"),
                "selection": str(pred.get("selection") or pred.get("team_to_back") or "?"),
                "original_odds": original_odds,
                "current_odds": current_odds,
                "pct_change": pct_change,
                "new_edge": new_edge,
                "confidence": float(pred.get("confidence") or 0),
                "kelly": float(pred.get("kelly_fraction") or 0),
            })
        except Exception:
            logger.error(
                "check_pending_odds_changes: error procesando %s", doc.id, exc_info=True
            )

    sent_count = 0
    for base_id, movements in grouped.items():
        # Dedup a nivel de partido: la key incluye cada mercado movido y su cuota actual,
        # así que el mismo estado no repite alerta en 24h (mismo mecanismo de siempre —
        # _claim_alert_slot — pero una key por partido, no por mercado suelto), mientras
        # que un mercado nuevo que se sume o una cuota que siga moviéndose sí generan una
        # key distinta y alertan de nuevo.
        firma = "|".join(
            f"{m['market']}:{m['current_odds']:.2f}"
            for m in sorted(movements, key=lambda m: m["market"])
        )
        alert_key = f"{base_id}_{firma}"
        if not _claim_alert_slot(alert_key, "odds_change"):
            continue

        home, away = match_teams[base_id]
        home, away = _escape_md(home), _escape_md(away)
        accionables = [m for m in movements if m["new_edge"] >= SPORTS_MIN_EDGE]

        lineas_mercado = []
        for m in sorted(movements, key=lambda m: -m["new_edge"]):
            sel = _escape_md(m["selection"])
            pct_str = f"{m['pct_change']:+.1%}"
            marca = "✅" if m["new_edge"] >= SPORTS_MIN_EDGE else ("⚠️" if m["new_edge"] < 0 else "•")
            label = _escape_md(_MARKET_LABEL.get(m["market"], m["market"].replace("_", " ").title()))
            lineas_mercado.append(
                f"{marca} *{sel}* ({label}) @ *{m['current_odds']:.2f}* ({pct_str}) "
                f"— Edge: *{m['new_edge']:+.1%}*"
            )

        if accionables:
            best = max(accionables, key=lambda m: m["new_edge"])
            msg_lines = [
                "✅ SEÑAL POR CAMBIO DE CUOTA",
                f"{home} vs {away}",
                *lineas_mercado,
                f"Confianza: {best['confidence']:.0%} | Kelly: {best['kelly']:.1%}",
            ]
        else:
            msg_lines = [
                "📊 CAMBIO DE CUOTA",
                f"{home} vs {away}",
                *lineas_mercado,
            ]

        msg = "\n".join(msg_lines)
        sent = await send_message(msg, message_thread_id=TELEGRAM_SPORTS_THREAD_ID)
        if sent:
            sent_count += 1
            logger.info(
                "check_pending_odds_changes: alerta partido %s enviada — %d mercado(s) "
                "movido(s), %d accionable(s)",
                base_id, len(movements), len(accionables),
            )
        await asyncio.sleep(0.5)

    return sent_count


def _shadow_kind(prediction: dict) -> str | None:
    """Por qué va en sombra (registrada sin enviar), o None si se envía:
    "1X2" (SPORTS_FOOTBALL_1X2_SHADOW) o "TENIS_ODDS_ONLY" (SPORTS_TENNIS_ODDS_ONLY_SHADOW)."""
    if SPORTS_FOOTBALL_1X2_SHADOW and is_football_1x2(prediction):
        return "1X2"
    if SPORTS_TENNIS_ODDS_ONLY_SHADOW and is_tennis_odds_only(prediction):
        return "TENIS_ODDS_ONLY"
    return None


def _record_sports_sent(prediction: dict, shadow: bool = False) -> None:
    """
    Registro de lo REALMENTE enviado (fútbol, tenis, baloncesto) en alerts_sent, type=sports_sent.
    Fuente de verdad de "qué se alertó", como en Polymarket: predictions.alerted se pierde
    cuando el análisis reescribe el doc, y tenis nunca lo marca. Un doc por predicción y
    selección: un reenvío suma resends y guarda la última cuota/EV, sin crear apuesta nueva;
    odds/ev son los del primer envío. La graduación (result/correct) la escribe
    learning_engine.grade_sent_alerts con la selección enviada y el resultado del partido.
    Nunca lanza: un fallo aquí no debe afectar al envío ya hecho.
    shadow=True (1X2 de fútbol en sombra, SPORTS_FOOTBALL_1X2_SHADOW): mismo doc, pero
    type "sports_shadow" y status "shadow" — no se envió; se gradúa y se mide al cierre igual,
    y queda fuera de todo lo que cuenta lo enviado (ROI por nivel, historial, salud).
    Una re-evaluación del mismo partido y lado no toca el doc (no hubo reenvío).
    """
    from shared.firestore_client import col

    selection = prediction.get("team_to_back") or prediction.get("selection") or ""
    prediction_id = str(prediction.get("prediction_id") or prediction.get("match_id") or "")
    if not prediction_id:
        logger.warning("_record_sports_sent: alerta sin prediction_id — no registrada")
        return
    now = datetime.now(timezone.utc)
    _ev_raw = prediction.get("ev")
    odds = float(prediction.get("odds") or 0) or None
    ev = float(_ev_raw) if _ev_raw is not None else float(prediction.get("edge") or 0)
    ref = col("alerts_sent").document(_safe_doc_id(f"sent_{prediction_id}_{selection}"))
    try:
        snap = ref.get()
        if snap.exists:
            if shadow:
                return
            prev = snap.to_dict() or {}
            ref.update({
                "resends": int(prev.get("resends") or 0) + 1,
                "last_sent_at": now, "last_odds": odds, "last_ev": ev,
                **stamp(),   # copia incremental (shared/report_docs_cache)
            })
            return
        ref.set({
            "type": "sports_shadow" if shadow else "sports_sent",
            "status": "shadow" if shadow else "sent",
            "prediction_id": prediction_id,
            "match_id": str(prediction.get("base_match_id") or prediction.get("match_id") or ""),
            "sport": prediction.get("sport"), "league": prediction.get("league"),
            "market_type": prediction.get("market_type") or "h2h",
            "selection": selection, "team_to_back": prediction.get("team_to_back"),
            "line": prediction.get("line"),
            "home_team": prediction.get("home_team"), "away_team": prediction.get("away_team"),
            "odds": odds, "ev": ev, "intensity": _shown_intensity(prediction),
            # nivel del modelo antes de la revisión mensual (la revisión agrupa por este)
            "intensity_model": prediction.get("intensity_model") or _shown_intensity(prediction),
            # versión del ajuste Poisson (None = sin Poisson real o anterior al 16-nov-2026)
            "poisson_fit": prediction.get("poisson_fit"),
            # mínimo de EV que aplicó el generador (None = mercado sin mínimo o anterior al 19-nov-2026)
            "min_ev": prediction.get("min_ev"),
            "match_date": str(prediction.get("match_date") or ""),
            "sent_at": now, "last_sent_at": now, "last_odds": odds, "last_ev": ev,
            "resends": 0, "result": None, "correct": None,
            **stamp(),   # copia incremental (shared/report_docs_cache)
        })
    except Exception as exc:
        logger.error("_record_sports_sent(%s): error Firestore — %s", prediction_id, exc)


async def send_sports_alert(prediction: dict) -> str:
    """
    Formatea prediccion deportiva y envia a TELEGRAM_CHAT_ID.
    Baloncesto/fútbol/tenis: un envío por partido+fecha+mercado (_claim_match_slot).
    Resto, o sin fecha: dedup 24h via _claim_alert_slot.
    Devuelve "sent", "duplicate" (dedup), "too_late" (TIMING_GUARD), "shadow" (en sombra:
    1X2 de fútbol o tenis odds-only, registrada sin enviar) o "rejected" (Telegram no aceptó el mensaje).
    """
    edge = float(prediction.get("edge") or 0)
    key = _alert_key(prediction, edge)

    # TIMING_GUARD: no enviar alertas de partidos ya empezados o demasiado próximos
    # al inicio (defensa en profundidad: la generación ya filtra, pero una predicción
    # antigua reenviada por otra ruta no debe colarse).
    from shared.match_timing import signal_is_too_late, kickoff_label
    if signal_is_too_late(prediction.get("match_date")):
        logger.info(
            "send_sports_alert: TIMING_GUARD descarta %s vs %s — inicio %s ya pasado/demasiado próximo",
            prediction.get("home_team", "?"), prediction.get("away_team", "?"),
            kickoff_label(prediction.get("match_date")),
        )
        return "too_late"

    # En sombra (1X2 de fútbol, tenis odds-only): se registra (graduable y medible al cierre)
    # y no se envía. No ocupa el slot del partido: si se reactiva, el primer envío sale normal.
    _kind = _shadow_kind(prediction)
    if _kind:
        prediction, _ = _apply_tier_adjustment(prediction)
        _record_sports_sent(prediction, shadow=True)
        logger.info("send_sports_alert: SHADOW_%s — registrada sin enviar (%s)", _kind, key)
        return "shadow"

    # Dedup atómico: pre-escribe antes de enviar
    _resend_from_odds = None
    if str(prediction.get("sport", "")).lower() in _SLOT_SPORTS:
        _ok, _resend_from_odds = _claim_match_slot(prediction)
        if not _ok:
            return "duplicate"
    elif not _claim_alert_slot(key, "sports"):
        return "duplicate"

    prediction, _adj_line = _apply_tier_adjustment(prediction)
    text = _format_alert_unified(prediction)
    if _resend_from_odds is not None:
        text = (
            f"🔁 ACTUALIZACIÓN — misma señal, cuota mejorada "
            f"{_resend_from_odds:.2f} → {float(prediction.get('odds') or 0):.2f}\n" + text
        )

    # Historial del segmento (solo informa; la alerta sale igual si no hay datos).
    try:
        _hist_line = _segment_history_line(prediction, _segment_history_doc())
    except Exception:
        logger.warning("send_sports_alert: historial por segmento falló — alerta sin él", exc_info=True)
        _hist_line = ""
    _extra = "\n".join(x for x in (_adj_line, _hist_line) if x)
    if _extra:
        _footer = "\n\n⚠️ Apuesta responsablemente"
        head, sep, tail = text.rpartition(_footer)
        text = f"{head}\n{_extra}{sep}{tail}" if sep else f"{text}\n{_extra}"

    # Sin línea "Confianza histórica real": comparaba la confianza (acuerdo entre las señales
    # del modelo, 1 − desviación; en mercados alternativos, su probabilidad) con el acierto de
    # todas las predicciones del tramo, enviadas o no. Un 95 % de acuerdo en un visitante a
    # cuota 3.5 espera acertar ~29 %, no 95 %: el ⚠️ salía siempre y no decía nada útil.

    sent = await send_message(text, message_thread_id=TELEGRAM_SPORTS_THREAD_ID)

    if not sent:
        logger.error("send_sports_alert: fallo al enviar (%s)", key)
        return "rejected"

    # Todos los deportes (baloncesto desde el 14-nov): fuente única del historial por segmento.
    _record_sports_sent(prediction)

    await asyncio.sleep(1.1)  # Telegram: max 1 msg/seg por chat
    logger.info("send_sports_alert: alerta enviada para %s (edge=%.3f)", key, edge)
    return "sent"


async def send_poly_alert(analysis: dict) -> str:
    """
    Formatea senal de Polymarket y envia a TELEGRAM_CHAT_ID.
    Dedup 24h via _claim_alert_slot — mismo mecanismo que sports.
    Devuelve "sent", "duplicate" (dedup) o "rejected" (Telegram no aceptó el mensaje;
    el slot se libera para que el reintento no choque con el dedup).
    """
    edge = float(analysis.get("edge") or 0)
    key = _alert_key(analysis, edge)

    # Dedup atómico: pre-escribe antes de enviar
    if not _claim_alert_slot(key, "polymarket"):
        return "duplicate"

    text = _format_alert_unified(analysis) if analysis.get("sport") else _format_poly_alert(analysis)
    sent = await send_message(text, message_thread_id=TELEGRAM_POLY_THREAD_ID)

    if not sent:
        logger.error("send_poly_alert: fallo al enviar (%s)", key)
        _release_alert_slot(key)
        return "rejected"

    await asyncio.sleep(1.1)  # Telegram: max 1 msg/seg por chat
    logger.info("send_poly_alert: alerta enviada para %s (edge=%.3f)", key, edge)
    return "sent"
