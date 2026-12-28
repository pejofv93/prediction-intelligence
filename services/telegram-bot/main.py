"""
telegram-bot — FastAPI service (modo WEBHOOK, no polling)
Telegram envia HTTP POST a /webhook cuando llega un mensaje.
Los agentes llaman POST /send-alert cuando generan senales.
min-instances=0 — compatible con webhook (no necesita conexion permanente).

Configurar webhook tras deploy (solo una vez):
curl -X POST "https://api.telegram.org/bot{TOKEN}/setWebhook?url={CLOUD_RUN_URL}/webhook"
Ver target set-webhook en Makefile.
"""
import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

load_dotenv()

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from shared.config import (
    TELEGRAM_SPORTS_THREAD_ID, TELEGRAM_POLY_THREAD_ID, TELEGRAM_DAILY_THREAD_ID,
    TELEGRAM_TRENDS_THREAD_ID,
)
from fastapi.responses import JSONResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
# httpx loguea la URL completa (con apiKey en query string) a INFO → no exponer claves en logs.
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# Aplica el parche de compatibilidad grpc/firestore al arrancar (ver shared/firestore_client.py).
# Los usos de col() aquí son perezosos; esto garantiza que el parche esté puesto antes.
# Tras logging.basicConfig para que su INFO de confirmación sea visible.
import shared.firestore_client  # noqa: F401,E402

app = FastAPI(title="telegram-bot")

# Lecturas de Firestore por ruta y colección (21-dic, cuota gratis): línea "lecturas Firestore
# (telegram-bot) …" en el log cada 5 min como mucho y al apagar. Solo cuenta.
from shared.read_counter import install as _install_read_counter  # noqa: E402
_install_read_counter(app, "telegram-bot")

CLOUD_RUN_TOKEN = os.environ.get("CLOUD_RUN_TOKEN", "")


def verify_token(x_cloud_token: str = Header(...)) -> None:
    if x_cloud_token != CLOUD_RUN_TOKEN:
        raise HTTPException(status_code=401, detail="Unauthorized")


# Etiqueta legible por mercado para el reporte semanal — ver _describe_bet().
_MARKET_LABELS: dict[str, str] = {
    "h2h":            "1X2",
    "totals":         "Más/Menos goles",
    "asian_handicap": "Hándicap",
    "spread":         "Hándicap",
    "btts":           "Ambos marcan",
    "correct_score":  "Marcador exacto",
    "double_chance":  "Doble oportunidad",
}


def _is_basketball_pred(pred: dict) -> bool:
    """Mismo criterio que learning_engine._is_basketball."""
    return (str(pred.get("sport", "")).lower() in ("basketball", "nba")
            or str(pred.get("league", "")).upper() in ("NBA", "ACB", "EUROLEAGUE"))


def _trade_is_basketball(trade: dict) -> bool:
    """shadow_trade de baloncesto: por la señal guardada o, si falta, por la liga (category)."""
    return (_is_basketball_pred(trade.get("signal_data") or {})
            or str(trade.get("category") or "").upper() in ("NBA", "ACB", "EUROLEAGUE"))


def _describe_bet(pred: dict) -> str:
    """
    "Equipo A vs Equipo B (mercado: selección)" para best_match/worst_match del reporte
    semanal. Antes solo mostraba los nombres de los equipos (home_team vs away_team) sin
    decir qué se apostó — en mercados alternativos (totals/hándicap/marcador exacto) eso
    hacía parecer invertida una señal que en realidad iba sobre goles/marcador, no sobre
    quién ganaba (ver sesión 2026-08-25, caso Hull City AFC vs Manchester United FC).
    """
    home = pred.get("home_team", "?")
    away = pred.get("away_team", "?")
    market = str(pred.get("market_type") or "h2h").lower()
    label = _MARKET_LABELS.get(market, market or "1X2")
    if market == "totals" and _is_basketball_pred(pred):
        label = "Más/Menos puntos"
    selection = pred.get("team_to_back") or pred.get("selection") or "?"
    return f"{home} vs {away} ({label}: {selection})"


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.post("/webhook")
async def webhook(request: Request) -> JSONResponse:
    """
    Recibe updates de Telegram → despacha a handlers.py.
    NO protegido con x-cloud-token — Telegram lo llama directamente.
    Siempre devuelve 200 OK para que Telegram no reintente el envio.
    """
    try:
        update = await request.json()
    except Exception:
        logger.error("webhook: JSON invalido en request")
        return JSONResponse({"ok": True})

    try:
        from handlers import dispatch_update
        await dispatch_update(update)
    except Exception:
        logger.error("webhook: error en dispatch_update", exc_info=True)

    return JSONResponse({"ok": True})


@app.post("/run-btc-snapshot", dependencies=[Depends(verify_token)])
async def run_btc_snapshot() -> JSONResponse:
    """202 → background: guarda snapshot BTC en Firestore."""
    asyncio.create_task(_bg_btc_snapshot())
    return JSONResponse(status_code=202, content={"status": "accepted", "job": "btc-snapshot"})


async def _bg_btc_snapshot() -> None:
    try:
        # Import inline para no fallar si binance_tracker no está disponible
        from realtime.binance_tracker import save_btc_snapshot
        await save_btc_snapshot()
        logger.info("btc-snapshot: guardado en Firestore")
    except Exception as e:
        logger.error("btc-snapshot: error — %s", e, exc_info=True)


@app.post("/run-odds-check", dependencies=[Depends(verify_token)])
async def run_odds_check() -> JSONResponse:
    """
    Lee odds_cache de Firestore y compara contra predicciones pendientes.
    Envia alerta Telegram si una cuota cambia >10% respecto a la original.
    Llamado por sports-agent al final de /run-analyze.
    """
    asyncio.create_task(_bg_odds_check())
    return JSONResponse(status_code=202, content={"status": "accepted", "job": "odds-check"})


async def _bg_odds_check() -> None:
    try:
        from shared.firestore_client import col
        from alert_manager import check_pending_odds_changes

        # Leer cuotas actuales desde odds_cache (poblado por _save_odds_cache en sports-agent)
        odds_docs = list(col("odds_cache").limit(500).stream())
        current_odds_by_match: dict[str, float] = {}
        for doc in odds_docs:
            data = doc.to_dict()
            mid = data.get("fixture_id") or doc.id
            home_odds = float(data.get("home_odds") or 0)
            if mid and home_odds > 1.0:
                current_odds_by_match[str(mid)] = home_odds

        if not current_odds_by_match:
            logger.info("odds-check: odds_cache vacía — nada que comparar")
            return

        sent = await check_pending_odds_changes(current_odds_by_match)
        logger.info("odds-check: %d alertas de cambio de cuota enviadas", sent)
    except Exception as e:
        logger.error("odds-check: error — %s", e, exc_info=True)


@app.post("/send-alert", dependencies=[Depends(verify_token)])
async def send_alert(request: Request) -> JSONResponse:
    """
    Recibe senal de sports-agent o polymarket-agent → envia alerta Telegram.
    Body: {"type": "sports"|"polymarket", "data": {...}}
    """
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON invalido")

    alert_type = body.get("type", "")
    data = body.get("data", {})

    if not alert_type or not data:
        raise HTTPException(status_code=400, detail="Faltan campos 'type' o 'data'")

    from alert_manager import send_sports_alert, send_poly_alert, send_message

    # Resultado: "sent" | "shadow" | "duplicate" | "too_late" | "rejected" | "empty" | "unknown_type".
    # Solo "sent" responde 200: los agentes que miran el código HTTP (polymarket-agent)
    # no deben marcar como enviada una alerta que no llegó a Telegram.
    async def _plain(text: str, **kw) -> str:
        if not text:
            return "empty"
        return "sent" if await send_message(text, **kw) else "rejected"

    try:
        if alert_type == "sports":
            outcome = await send_sports_alert(data)
        elif alert_type == "polymarket":
            outcome = await send_poly_alert(data)
        elif alert_type == "polymarket_resolution":
            # Resoluciones y movimientos bruscos: texto sin formato que lleva la pregunta del
            # mercado tal cual; un "_" o "*" en ella rompía las entidades Markdown (400).
            outcome = await _plain(data.get("text", ""), parse_mode=None,
                                   message_thread_id=TELEGRAM_POLY_THREAD_ID)
        elif alert_type == "arbitrage":
            outcome = await _plain(data.get("message", ""), message_thread_id=TELEGRAM_SPORTS_THREAD_ID)
        elif alert_type == "matched":
            # Detector back/lay (surebets + coberturas) → canal General (thread None).
            # Texto plano (parse_mode=None) para evitar errores de entidades Markdown.
            outcome = await _plain(data.get("text", ""), parse_mode=None, message_thread_id=None)
        elif alert_type == "trend":
            # Feed de tendencias estadísticas (sin cuotas/EV) → tema propio "Tendencias".
            # Aislado del resto: nunca toca predictions/shadow_trades/accuracy_log.
            # parse_mode=None: nombres de equipo pueden traer caracteres que rompen
            # entidades Markdown (mismo motivo que el tipo "matched").
            # data.format="html": el informe diario de señales (HTML de Telegram, texto escapado).
            outcome = await _plain(data.get("text", ""),
                                   parse_mode="HTML" if data.get("format") == "html" else None,
                                   message_thread_id=TELEGRAM_TRENDS_THREAD_ID)
        else:
            logger.warning("send-alert: tipo desconocido '%s'", alert_type)
            outcome = "unknown_type"
    except Exception:
        logger.error("send-alert: error enviando alerta tipo=%s", alert_type, exc_info=True)
        outcome = "rejected"

    # "shadow" (1X2 de fútbol en sombra): 202, registrada y no enviada (sent=False).
    status = {"sent": 200, "shadow": 202, "duplicate": 409, "too_late": 409,
              "empty": 400, "unknown_type": 400}.get(outcome, 502)
    logger.info("send-alert: tipo=%s resultado=%s http=%d", alert_type, outcome, status)
    return JSONResponse(
        {"ok": outcome == "sent", "sent": outcome == "sent", "reason": outcome},
        status_code=status,
    )


@app.post("/daily-report", dependencies=[Depends(verify_token)])
async def daily_report() -> JSONResponse:
    """
    Genera y envia el reporte diario a Telegram.
    Llamado por Cloud Scheduler o GitHub Actions a las 07:00 UTC.

    Se ejecuta SÍNCRONO (await directo), no como tarea en segundo plano. Antes
    hacía asyncio.create_task(...) y devolvía 202 al instante — pero Cloud Run
    solo asigna CPU mientras hay una request en curso; en cuanto la respuesta
    202 salía, la tarea de fondo quedaba sin CPU hasta la siguiente request que
    tocase esa instancia. Confirmado en logs de producción del 11-sep: el POST
    llegó a las 12:00:02 UTC (el cron de GitHub Actions se retrasó 5h respecto
    a las 07:00 programadas — ajeno a este código), check_model_health() se
    completó a las 12:00:19, y calculate_metrics() no falló con
    "504 Deadline Exceeded" hasta las 12:05:21 — casi 5 minutos después, y justo
    cuando empezó a llegar tráfico nuevo al contenedor (send-alert). La consulta
    en sí no tarda 5 minutos; el proceso estuvo congelado sin CPU hasta que otra
    request lo reactivó, momento en el que el deadline interno de Firestore ya
    llevaba rato superado. Al hacerlo síncrono, la CPU queda asignada durante
    todo el cálculo porque forma parte de la misma request.
    """
    await _bg_daily_report()
    return JSONResponse(status_code=200, content={"status": "sent", "job": "daily-report"})


async def _bg_daily_report() -> None:
    """
    1. check_model_health() → health dict
    2. calculate_metrics() → shadow_metrics (ROI/bankroll de shadow_trades)
    3. Contar predictions sports directamente (result=None/correct) para estadísticas reales
    4. Buscar top signal en predictions (result==None, unified_score DESC)
    5. format_daily_report(health, shadow_metrics, top_signal, pred_stats)
    6. Por cada grupo degradado (sports / polymarket): send_message(format_health_alert(...))
    """
    try:
        from google.cloud.firestore_v1.base_query import FieldFilter
        from shared.model_health import (
            check_model_health, format_health_alert, format_daily_report, sent_tier_stats,
            sports_sent_docs, _sports_alerted_graded, _poly_alerted_graded,
        )
        from shared.shadow_engine import calculate_metrics
        from shared.firestore_client import col
        from alert_manager import send_message

        # 22-dic: cada colección se lee UNA vez y se pasa a quien la usa (antes alerts_sent de
        # Polymarket y de sports_sent se leían dos veces cada una). Mismo resultado.
        _sent_docs = _poly_docs = None
        try:
            _sent_docs = sports_sent_docs()
        except Exception as _se:
            logger.warning("daily-report: error leyendo alerts_sent sports_sent — %s", _se)
        # Fase 2 (22-dic): Polymarket y shadow_trades por la copia incremental (shared/report_docs_cache):
        # solo lo cambiado desde la última copia; ante cualquier fallo, lectura completa como antes.
        from shared import report_docs_cache as _rdc
        try:
            _poly_docs = list(_rdc.load("poly_alerts", "alerts_sent", ("type", "==", "polymarket")).values())
        except Exception as _pe0:
            logger.warning("daily-report: error leyendo alerts_sent polymarket — %s", _pe0)
        _trades = None
        try:
            from shared.shadow_engine import _RETROACTIVE_DOC
            _trades = [d for k, d in _rdc.load("shadow_trades", "shadow_trades").items()
                       if k != _RETROACTIVE_DOC]
        except Exception as _te0:
            logger.warning("daily-report: error leyendo shadow_trades — %s", _te0)
        def _signals(fn, docs):
            # Si falla, None: check_model_health lo intenta por su cuenta y marca el grupo ERROR
            # igual que antes.
            if docs is None:
                return None
            try:
                return fn(docs)
            except Exception:
                return None

        health = check_model_health(
            sports_signals=_signals(_sports_alerted_graded, _sent_docs),
            poly_signals=_signals(_poly_alerted_graded, _poly_docs),
        )
        shadow_metrics = calculate_metrics(_trades, poly_alerts=_poly_docs)

        # Contar predicciones sports — separando sintéticas (POISSON_SYNTHETIC) de cuotas reales
        pred_stats = {
            "total": 0, "pending": 0, "resolved": 0, "correct": 0, "incorrect": 0,
            "synthetic": 0, "real_odds": 0,
        }
        try:
            # 500 más recientes por created_at: determinista. Antes era limit(500) sin
            # order_by → rebanada arbitraria por doc-id que derivaba al crecer la colección.
            all_preds = list(
                col("predictions")
                .order_by("created_at", direction="DESCENDING")
                .limit(500)
                .stream()
            )
            for doc in all_preds:
                d = doc.to_dict()
                if d.get("stale_odds"):
                    continue  # cuotas viejas (odds_cache, 27-29 oct): no cuentan
                pred_stats["total"] += 1
                is_synthetic = d.get("is_synthetic", False) or d.get("source", "") == "POISSON_SYNTHETIC"
                if is_synthetic:
                    pred_stats["synthetic"] += 1
                else:
                    pred_stats["real_odds"] += 1
                if d.get("result") is None and d.get("correct") is None:
                    pred_stats["pending"] += 1
                else:
                    pred_stats["resolved"] += 1
                    if d.get("correct") is True:
                        pred_stats["correct"] += 1
                    elif d.get("correct") is False:
                        pred_stats["incorrect"] += 1
        except Exception as _pe:
            logger.warning("daily-report: error leyendo predictions — %s", _pe)

        # ROI por nivel: lo realmente enviado (alerts_sent sports_sent), no el ledger de predictions
        tier_stats: dict = {}
        try:
            tier_stats = sent_tier_stats(_sent_docs)
        except Exception as _te:
            logger.warning("daily-report: error leyendo alerts_sent por nivel — %s", _te)

        # Buscar top signal
        top_signal = None
        try:
            docs = list(
                col("predictions")
                .where(filter=FieldFilter("result", "==", None))
                .order_by("unified_score", direction="DESCENDING")
                .limit(1)
                .stream()
            )
            if docs:
                top_signal = docs[0].to_dict()
            else:
                docs = list(
                    col("poly_predictions")
                    .where(filter=FieldFilter("alerted", "==", False))
                    .order_by("edge", direction="DESCENDING")
                    .limit(1)
                    .stream()
                )
                if docs:
                    top_signal = docs[0].to_dict()
        except Exception:
            pass

        # Leer calibración de confianza desde model_weights
        _conf_calibration: dict = {}
        try:
            _mw = col("model_weights").document("current").get()
            if _mw.exists:
                _conf_calibration = _mw.to_dict().get("accuracy_by_confidence", {})
        except Exception:
            pass

        report = format_daily_report(
            health, shadow_metrics, top_signal, pred_stats, tier_stats,
            conf_calibration=_conf_calibration,
        )
        await send_message(report, message_thread_id=TELEGRAM_DAILY_THREAD_ID)

        # Un aviso por grupo (Sports / Polymarket), nunca mezclados
        for _group_name, _group in (health.get("groups") or {}).items():
            if _group.get("degraded"):
                await send_message(
                    format_health_alert(_group_name, _group),
                    message_thread_id=TELEGRAM_DAILY_THREAD_ID,
                )

        logger.info("daily-report: enviado correctamente")
    except Exception as e:
        logger.error("daily-report: error — %s", e, exc_info=True)


@app.post("/dispatch", dependencies=[Depends(verify_token)])
async def dispatch(request: Request) -> JSONResponse:
    """
    Repartidor de pasadas programadas (dispatcher.py + shared/dispatch_schedule.py).
    Lo llaman el Worker de Cloudflare (cada 5 min) y dispatch-fallback.yml cada hora; idempotente.
    La respuesta incluye cuántas llamadas hubo en la última hora por origen.
    """
    import asyncio
    from dispatcher import run_dispatch, source_of
    src = source_of(request.headers.get("user-agent", ""))
    res = await asyncio.get_event_loop().run_in_executor(None, lambda: run_dispatch(source=src))
    if res.get("avisos"):
        from alert_manager import send_message
        for text in res["avisos"]:
            if not await send_message(text, message_thread_id=TELEGRAM_DAILY_THREAD_ID):
                logger.error("dispatch: Telegram no aceptó el aviso de workflow desactivado")
    return JSONResponse(res, status_code=500 if res.get("error") else 200)


@app.post("/send-trends-summary", dependencies=[Depends(verify_token)])
async def send_trends_summary(force: bool = False, preview: bool = False, day: str = "") -> JSONResponse:
    """
    Resumen diario de fichas de Tendencias (trends_summary.py) en el hilo de Tendencias.
    Una vez por día de Madrid (trends_summary_sent/{día}, create()); force=true lo repite.
    La respuesta lleva solo recuentos.

    preview=true (vista previa, 17-dic): NO envía nada ni marca el día como enviado (0 escrituras);
    devuelve el resumen con el criterio actual y con el nuevo (ALL_MARKETS_LIVE): número de mensajes,
    largos, píldoras, documentos leídos por colección y el TEXTO de cada mensaje (lleva nombres de
    jugadores: quien lo llame no debe sacarlo a un log público). day=AAAA-MM-DD elige el día de Madrid
    (solo con preview; por defecto, hoy).
    """
    import asyncio
    from datetime import date as _date
    from shared.firestore_client import col
    from alert_manager import send_message
    import trends_summary as ts

    now = datetime.now(timezone.utc)
    if day and not preview:
        return JSONResponse({"error": "day solo vale con preview=true"}, status_code=400)
    if day:
        try:
            day, lo, hi = ts.window_for_day(_date.fromisoformat(day))
        except ValueError:
            return JSONResponse({"error": "day inválido (AAAA-MM-DD)"}, status_code=400)
    else:
        day, lo, hi = ts.day_window(now)
    avisos: list[str] = []
    reads: dict = {}
    previews = await asyncio.get_event_loop().run_in_executor(
        None, lambda: ts.read_day_previews(lo, hi, avisos, reads))
    if preview:
        return JSONResponse({**ts.preview_day(previews, day, avisos),
                             "reads": reads, "reads_total": sum(reads.values()), "avisos": avisos})
    msgs = ts.build_messages(previews, day, avisos)
    out = {"day": day.isoformat(), "matches": len(previews), "messages": len(msgs), "sent": 0}
    if not msgs:
        return JSONResponse({**out, "reason": "sin fichas hoy"})
    ref = col("trends_summary_sent").document(day.isoformat())
    if not force:
        try:
            ref.create({"day": day.isoformat(), "at": now, "matches": len(previews)})
        except Exception as exc:
            if type(exc).__name__ in ("AlreadyExists", "Conflict"):
                return JSONResponse({**out, "reason": "ya enviado hoy"})
            raise
    for m in msgs:
        if await send_message(m, parse_mode="HTML", message_thread_id=TELEGRAM_TRENDS_THREAD_ID):
            out["sent"] += 1
    if out["sent"] < len(msgs):
        logger.error("send-trends-summary: Telegram no aceptó %d de %d mensajes", len(msgs) - out["sent"], len(msgs))
        return JSONResponse(out, status_code=502)
    return JSONResponse(out)


@app.post("/send-weekly-report", dependencies=[Depends(verify_token)])
async def send_weekly_report() -> JSONResponse:
    """
    Llamado por weekly-report.yml scheduler (lunes 08:00 UTC).
    Construye week_stats desde Firestore y envia reporte via Telegram.

    Queries:
    1. accuracy_log donde week == current_week
    2. model_weights doc 'current'
    3. predictions donde created_at >= semana_actual
    4. poly_predictions donde analyzed_at >= semana_actual
    """
    import asyncio
    from google.cloud.firestore_v1.base_query import FieldFilter
    from shared.firestore_client import col
    from shared.report_generator import generate_weekly_report
    from alert_manager import send_message

    try:
        now = datetime.now(timezone.utc)

        # El reporte del lunes cubre la semana que ACABA DE TERMINAR (lun-dom anterior).
        # week_end = este lunes 00:00 UTC  |  week_start = el lunes anterior 00:00 UTC
        week_end = (now - timedelta(days=now.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        week_start = week_end - timedelta(weeks=1)
        prev_week_dt = week_end - timedelta(days=1)  # domingo de la semana que acaba
        prev_iso = prev_week_dt.isocalendar()
        prev_week = f"{prev_iso[0]}-W{prev_iso[1]:02d}"

        # 1. accuracy_log semana anterior (la que acaba de terminar)
        log_docs = list(
            col("accuracy_log")
            .where(filter=FieldFilter("week", "==", prev_week))
            .limit(1)
            .stream()
        )
        log = log_docs[0].to_dict() if log_docs else {}

        # 2. model_weights doc current
        weights_doc = col("model_weights").document("current").get()
        weights_data = weights_doc.to_dict() if weights_doc.exists else {}
        weights_after = weights_data.get("weights", {})
        weights_before = log.get("weights_start", weights_after)

        # 3. predictions de la semana anterior
        pred_docs = list(
            col("predictions")
            .where(filter=FieldFilter("created_at", ">=", week_start))
            .where(filter=FieldFilter("created_at", "<", week_end))
            .stream()
        )
        week_preds = [p for p in (d.to_dict() for d in pred_docs) if not p.get("stale_odds")]

        best_match = "N/A"
        best_edge = 0.0
        best_result = "N/A"
        worst_match = "N/A"
        worst_edge = 0.0
        worst_error = "N/A"

        # Mejor/Peor señal: solo lo ENVIADO a Telegram (alerts_sent sports_sent). predictions guarda
        # todo lo generado (sombra y sin enviar, también baloncesto): W49 sacó como "Peor señal" un
        # "Ambos marcan" que nunca se envió.
        # La misma lectura da la línea "Enviadas" del bloque de fútbol (weekly_football).
        import weekly_football as wf
        _sent_docs: list[dict] = []
        try:
            from shared.model_health import sports_sent_docs   # copia incremental (28-dic)
            _sent_docs = sports_sent_docs()
            _sent_ok = True
        except Exception:
            logger.warning("send-weekly-report: no se pudo leer alerts_sent (sin enviadas ni mejor/peor señal)",
                           exc_info=True)
            _sent_ok = False
        _sent_keys = {str(a.get("prediction_id") or "") for a in _sent_docs}
        _sent_keys.discard("")
        sent_football = wf.sent_week(_sent_docs, week_start, week_end)
        sent_preds = [p for d, p in zip(pred_docs, (d.to_dict() for d in pred_docs))
                      if not p.get("stale_odds")
                      and any(str(k) in _sent_keys for k in (p.get("prediction_id"), d.id) if k)]

        if sent_preds:
            correct_preds = [p for p in sent_preds if p.get("correct") is True]
            if correct_preds:
                best_pred = max(correct_preds, key=lambda p: float(p.get("edge") or 0))
                best_match = _describe_bet(best_pred)
                best_edge = float(best_pred.get("edge") or 0)
                best_result = best_pred.get("result", "N/A") or "N/A"

            wrong_preds = [p for p in sent_preds if p.get("correct") is False]
            if wrong_preds:
                worst_pred = min(wrong_preds, key=lambda p: float(p.get("confidence") or 1))
                worst_match = _describe_bet(worst_pred)
                worst_edge = float(worst_pred.get("edge") or 0)
                worst_error = worst_pred.get("error_type", "N/A") or "N/A"

        # 4. poly_predictions de la semana anterior
        poly_preds: list[dict] = []
        try:
            poly_docs = list(
                col("poly_predictions")
                .where(filter=FieldFilter("analyzed_at", ">=", week_start))
                .where(filter=FieldFilter("analyzed_at", "<", week_end))
                .stream()
            )
            poly_preds = [d.to_dict() for d in poly_docs]
        except Exception:
            logger.warning("send-weekly-report: error en query analyzed_at — usando fallback", exc_info=True)

        # Fallback: si la query por rango devuelve vacío, cargar las últimas 200 y filtrar en Python
        if not poly_preds:
            try:
                _fb_all = [d.to_dict() for d in col("poly_predictions").limit(200).stream()]
                for _p in _fb_all:
                    _aat = _p.get("analyzed_at")
                    if _aat is None:
                        continue
                    if hasattr(_aat, "tzinfo") and _aat.tzinfo is None:
                        _aat = _aat.replace(tzinfo=timezone.utc)
                    if week_start <= _aat < week_end:
                        poly_preds.append(_p)
                if poly_preds:
                    logger.info(
                        "send-weekly-report: poly fallback encontró %d docs en %s",
                        len(poly_preds), prev_week,
                    )
            except Exception:
                logger.warning("send-weekly-report: error en poly fallback", exc_info=True)

        poly_total = len(poly_preds)
        poly_alerts = sum(1 for p in poly_preds if p.get("alerted") is True)
        poly_avg_edge = (
            sum(float(p.get("edge") or 0) for p in poly_preds) / poly_total
            if poly_total > 0
            else 0.0
        )

        # Accuracy BUY_YES / BUY_NO (solo mercados ya resueltos).
        # Esquema real escrito por polymarket_resolver: result="win"/"loss",
        # outcome="YES"/"NO", resolved_at=<ts>. NO existe campo booleano "resolved"
        # ni outcome=="correct" — leerlos daba siempre 0/0 (bug histórico).
        #
        # OJO: esto NO se puede derivar de poly_preds (arriba) — poly_preds está
        # acotado por analyzed_at, que es cuándo se ANALIZÓ el mercado, no cuándo
        # RESOLVIÓ. Polymarket puede tardar semanas o meses en resolver un mercado
        # tras analizarlo, así que "analizado esta semana AND ya resuelto" es casi
        # siempre un conjunto vacío por diseño — daba 0/0 casi todas las semanas
        # aunque sí hubiera resoluciones reales esa semana (bug descubierto 2026-09-12).
        # Fix: query propia por resolved_at en la ventana de la semana.
        # Fuente: alerts_sent graduado por polymarket_resolver (cada envío cuenta, con
        # la dirección ENVIADA). poly_predictions.alerted/recommendation no sirven: la
        # marca se pisaba al reanalizar y la recomendación cambia tras el envío.
        from shared.shadow_engine import poly_alerted_metrics
        _wk = await asyncio.get_event_loop().run_in_executor(
            None, lambda: poly_alerted_metrics(resolved_from=week_start, resolved_to=week_end)
        )
        poly_buy_yes_correct = _wk["by_direction"]["BUY_YES"]["wins"]
        poly_buy_no_correct = _wk["by_direction"]["BUY_NO"]["wins"]
        poly_buy_yes_total = _wk["by_direction"]["BUY_YES"]["n"]
        poly_buy_no_total = _wk["by_direction"]["BUY_NO"]["n"]
        if not _wk["n"]:
            logger.info(
                "send-weekly-report: 0 alertas poly resueltas (resolved_at) en ventana %s "
                "(BUY_YES/BUY_NO 0/0 legítimo, no bug de conteo)", prev_week,
            )

        # Mejor señal poly (mayor edge entre las alertadas)
        alerted_poly = [p for p in poly_preds if p.get("alerted") is True]
        poly_best_market = "—"
        poly_best_edge = 0.0
        if alerted_poly:
            best_poly = max(alerted_poly, key=lambda p: abs(float(p.get("edge") or 0)))
            _q = str(best_poly.get("question") or "")
            poly_best_market = _q if len(_q) <= 120 else _q[:119].rstrip() + "…"
            poly_best_edge = abs(float(best_poly.get("edge") or 0))

        # Confianza media REAL de las señales emitidas esta semana (no la media de
        # los pesos del ensemble — eso mide otra cosa y siempre ronda el 25% porque
        # 4 pesos normalizados a sumar ~1.0 dan de media ~1/4 sea cual sea la
        # confianza real de las señales; bug descubierto 2026-09-12).
        # week_preds = predictions creadas esa semana → cada doc ES una señal
        # emitida (los filtros bloqueados se guardan en filter_blocks, no aquí).
        _signal_confidences = [
            float(p["confidence"]) for p in week_preds
            if p.get("confidence") is not None
        ] + [
            float(p["confidence"]) for p in alerted_poly
            if p.get("confidence") is not None
        ]
        avg_signal_confidence = (
            sum(_signal_confidences) / len(_signal_confidences) if _signal_confidences else 0.0
        )
        n_signal_confidence = len(_signal_confidences)

        # Bankroll virtual (shadow trades) — ejecutar en executor para no bloquear event loop
        # Una sola lectura de shadow_trades: acumulado (bloque de bankroll) y ROI de Sports
        # de la semana (cabecera, mismo periodo que el win rate de accuracy_log).
        # La cabecera de Sports es de fútbol (como "Resueltas", que sale de accuracy_log y no
        # cuenta baloncesto); el baloncesto va en su propia línea.
        sports_week: dict = {}
        basket_week: dict = {}
        movement: dict = {"pnl": 0.0, "n": 0}
        try:
            from shared.shadow_engine import _iter_all_shadow_trades, calculate_metrics, period_metrics
            def _metrics() -> tuple[dict, dict, dict, dict]:
                _trades = _iter_all_shadow_trades()
                _foot = [t for t in _trades if not _trade_is_basketball(t)]
                _bask = [t for t in _trades if _trade_is_basketball(t)]
                # El saldo suma TODAS las sources; polymarket_movement (seguidor de precios)
                # no salía en ninguna línea de P&L.
                _mov = [t for t in _trades if t.get("source") == "polymarket_movement"
                        and t.get("pnl_virtual") is not None]
                return (calculate_metrics(_trades),
                        period_metrics(_foot, "sports", week_start, week_end),
                        period_metrics(_bask, "sports", week_start, week_end),
                        {"pnl": round(sum(float(t["pnl_virtual"]) for t in _mov), 4), "n": len(_mov)})

            shadow_metrics, sports_week, basket_week, movement = (
                await asyncio.get_event_loop().run_in_executor(None, _metrics))
        except Exception:
            logger.warning("send-weekly-report: error calculando shadow_metrics", exc_info=True)
            shadow_metrics = {}

        # CLV real al cierre (fútbol 1X2), separado por versión del Poisson: lo enviado y,
        # aparte, el 1X2 en sombra (registrado sin enviar desde el 23-nov-2026)
        clv_close: dict = {}
        clv_close_shadow: dict = {}
        try:
            from shared.clv_summary import split_by_type, summarize
            from shared.config import SPORTS_GRADED_TYPES
            from shared.firestore_client import iter_all
            from shared.report_docs_cache import alerts_of_type, snaps_by_id   # copia incremental (28-dic)
            def _clv() -> tuple[dict, dict]:
                docs = [d for t in SPORTS_GRADED_TYPES for d in alerts_of_type(t, full=lambda t=t: snaps_by_id(
                    iter_all("alerts_sent", where=("type", "==", t)))).values()]
                sent, shadow = split_by_type(docs)
                return summarize(sent, now), summarize(shadow, now)
            clv_close, clv_close_shadow = await asyncio.get_event_loop().run_in_executor(None, _clv)
        except Exception:
            logger.warning("send-weekly-report: error calculando el CLV al cierre", exc_info=True)

        # Sports: si accuracy_log está vacío, calcular desde week_preds directamente.
        # IMPORTANTE: solo contar predicciones RESUELTAS (correct != None).
        # Las pendientes (correct=None) son partidos futuros — no son fallos.
        _sp_total = int(log.get("predictions_total", 0))
        _sp_correct = int(log.get("predictions_correct", 0))
        _sp_acc = float(log.get("accuracy", 0.0))
        if _sp_total == 0 and week_preds:
            _resolved = [p for p in week_preds if p.get("correct") is not None]
            _sp_total = len(_resolved)
            _sp_correct = sum(1 for p in _resolved if p.get("correct") is True)
            _sp_acc = _sp_correct / _sp_total if _sp_total > 0 else 0.0
            _pending = len(week_preds) - len(_resolved)
            logger.info(
                "send-weekly-report: accuracy_log vacío para %s — %d resueltas / %d pendientes",
                prev_week, _sp_total, _pending,
            )

        # Construir week_stats
        _pending_count = sum(1 for p in week_preds if p.get("correct") is None)
        week_stats = {
            "week": prev_week,
            "predictions_total": _sp_total,
            "predictions_correct": _sp_correct,
            "accuracy": _sp_acc,
            "predictions_pending": _pending_count,
            "prev_week_accuracy": log.get("prev_week_accuracy"),
            "accuracy_by_league": log.get("accuracy_by_league", {}),
            "league_record": log.get("league_record", {}),
            "league_record_since": log.get("league_record_since"),
            "best_match": best_match,
            "best_edge": best_edge,
            "best_result": best_result,
            "worst_match": worst_match,
            "worst_edge": worst_edge,
            "worst_error": worst_error,
            "poly_total": poly_total,
            "poly_alerts": poly_alerts,
            "poly_avg_edge": poly_avg_edge,
            "poly_buy_yes_correct": poly_buy_yes_correct,
            "poly_buy_yes_total": poly_buy_yes_total,
            "poly_buy_no_correct": poly_buy_no_correct,
            "poly_buy_no_total": poly_buy_no_total,
            "poly_best_market": poly_best_market,
            "poly_best_edge": poly_best_edge,
            "avg_signal_confidence": avg_signal_confidence,
            "n_signal_confidence": n_signal_confidence,
            "bankroll_current": shadow_metrics.get("current_bankroll", 50.0),
            "roi_total": shadow_metrics.get("roi_total", 0.0),
            "roi_sports": shadow_metrics.get("roi_sports", 0.0),
            # Cabecera de Sports: ROI de shadow_trades cerrados en la misma semana que el win rate
            "roi_sports_week": sports_week.get("roi", 0.0),
            "n_sports_week": sports_week.get("n", 0),
            "roi_basket_week": basket_week.get("roi", 0.0),
            "n_basket_week": basket_week.get("n", 0),
            "pnl_poly_movement": movement["pnl"],
            "n_poly_movement": movement["n"],
            "clv_close": clv_close,
            "clv_close_shadow": clv_close_shadow,
            "roi_poly": shadow_metrics.get("roi_poly", 0.0),
            "win_rate": shadow_metrics.get("win_rate", 0.0),
            "win_rate_sports": shadow_metrics.get("win_rate_sports", 0.0),
            "win_rate_poly": shadow_metrics.get("win_rate_poly", 0.0),
            "n_sports": shadow_metrics.get("n_sports", 0),
            "n_poly": shadow_metrics.get("n_poly", 0),
            "pnl_sports": shadow_metrics.get("pnl_sports", 0.0),
            "pnl_poly": shadow_metrics.get("pnl_poly", 0.0),
            # Polymarket "emitido real" (solo alertadas) vs ledger crudo (roi_poly arriba)
            "roi_poly_alerted": shadow_metrics.get("roi_poly_alerted", 0.0),
            "win_rate_poly_alerted": shadow_metrics.get("win_rate_poly_alerted", 0.0),
            "n_poly_alerted": shadow_metrics.get("n_poly_alerted", 0),
            "pnl_poly_alerted": shadow_metrics.get("pnl_poly_alerted", 0.0),
            "pending_poly_alerted": shadow_metrics.get("pending_poly_alerted", 0),
            "markets_poly_alerted": shadow_metrics.get("markets_poly_alerted", 0),
            "closed_trades": shadow_metrics.get("closed_trades", 0),
            "streak": shadow_metrics.get("streak", 0),
        }

        report_text = generate_weekly_report(week_stats, weights_before, weights_after)
        if _sent_ok:
            report_text = wf.rewrite(report_text, sent_football)
        if not await send_message(report_text, message_thread_id=TELEGRAM_DAILY_THREAD_ID):
            logger.error("send-weekly-report: Telegram no aceptó el reporte de %s", prev_week)
            return JSONResponse(
                {"ok": False, "week": prev_week, "reason": "rejected"}, status_code=502,
            )

        logger.info(
            "send-weekly-report: enviado para %s (%d preds, %d poly)",
            prev_week,
            week_stats["predictions_total"],
            poly_total,
        )
        return JSONResponse({"ok": True, "week": prev_week})

    except Exception:
        logger.error("send-weekly-report: error no controlado", exc_info=True)
        # Intentar enviar un mensaje de error al dueño
        try:
            from alert_manager import send_message
            await send_message("⚠️ Error generando reporte semanal. Revisa los logs.", message_thread_id=TELEGRAM_DAILY_THREAD_ID)
        except Exception:
            pass
        raise HTTPException(status_code=500, detail="Error generando reporte semanal")
