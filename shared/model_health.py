"""
Model health monitor — aviso de acierto bajo en las últimas señales ENVIADAS.

Solo avisa: no sube ningún umbral ni suspende ninguna liga/categoría. Antes este
módulo calculaba un "recommended_edge" y una lista de "ligas suspendidas" sobre el
ledger crudo de shadow_trades (Sports y Polymarket mezclados, incluidas señales no
alertadas), y el aviso decía "threshold subido" / "Liga suspendida" aunque nada
leía ese resultado. Ahora hay un grupo por fuente, cada uno sobre lo realmente
enviado:
  - Sports:     fútbol/tenis desde alerts_sent (type=sports_sent) graduado, con la
                marca predictions.alerted mientras no junte 20; baloncesto por la marca.
  - Polymarket: alerts_sent (type=polymarket, status sent/sent_archived) graduadas
                por polymarket_resolver (result win/loss), por resolved_at.
Los dos grupos comparan con el acierto esperado por la cuota de esas mismas señales.
Polymarket usa además un margen según la muestra: un BUY_NO a 0.80 que acierta un 50 %
es malo aunque pase de 45 %, y un BUY_YES a 0.25 que acierta un 30 % va bien aunque no
llegue a 35 % (los antiguos umbrales fijos).
"""
import logging
from datetime import datetime, timezone
from typing import Optional

from google.cloud.firestore_v1.base_query import FieldFilter

from shared.firestore_client import col, iter_all
from shared.signal_tier import tier_of
from shared.shadow_engine import (
    _POLY_SENT_STATUSES, _as_utc_dt, _poly_alert_selection, _poly_decimal_odds,
)

logger = logging.getLogger(__name__)

_LAST_N = 20
_MIN_SAMPLE = 20
_MIN_GAP_VS_EXPECTED = 0.10  # puntos por debajo del acierto esperado por cuota
_Z_ONE_SIDED_95 = 1.645      # Polymarket: el margen crece con el ruido binomial de la muestra
_EPOCH = datetime.min.replace(tzinfo=timezone.utc)

_GROUP_LABELS = {"sports": "⚽ Sports", "polymarket": "🔮 Polymarket"}


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def sports_sent_docs() -> list[dict]:
    """alerts_sent type=sports_sent (dicts). Quien necesita la lista varias veces (el informe
    diario) la lee una vez y la pasa a _sports_alerted_graded y sent_tier_stats."""
    from shared.report_docs_cache import alerts_of_type, snaps_by_id   # copia incremental (28-dic)
    return list(alerts_of_type("sports_sent", full=lambda: snaps_by_id(
        iter_all("alerts_sent", where=("type", "==", "sports_sent")))).values())


def poly_alert_docs() -> list[dict]:
    """alerts_sent type=polymarket (dicts), para leerlas una sola vez por informe."""
    from shared.report_docs_cache import alerts_of_type, snaps_by_id   # copia incremental (28-dic)
    return list(alerts_of_type("polymarket", full=lambda: snaps_by_id(
        iter_all("alerts_sent", where=("type", "==", "polymarket")))).values())


def _sports_alerted_graded(sent_docs: Optional[list] = None) -> list[dict]:
    """
    [{correct, odds, at}] de lo enviado en Sports y ya graduado.

    Fútbol/tenis: alerts_sent type=sports_sent (registro por envío, graduado por
    learning_engine.grade_sent_alerts) en cuanto junta _MIN_SAMPLE graduadas; hasta
    entonces, la marca predictions.alerted de siempre (incompleta: el análisis la borra
    al reescribir el doc). Baloncesto sigue por la marca: su doc no se reescribe.
    """
    sent = []
    for a in (sent_docs if sent_docs is not None else sports_sent_docs()):
        if str(a.get("sport") or "").lower() in ("basketball", "nba"):
            continue  # baloncesto va por la marca (abajo); desde el 14-nov también está aquí
        if a.get("correct") not in (True, False):
            continue  # pendiente o push
        sent.append({
            "correct": a["correct"], "odds": a.get("odds"),
            "at": _as_utc_dt(a.get("match_date")) or _as_utc_dt(a.get("sent_at")),
        })
    use_sent = len(sent) >= _MIN_SAMPLE

    out = sent if use_sent else []
    docs = col("predictions").where(filter=FieldFilter("alerted", "==", True)).stream()
    for doc in docs:
        p = doc.to_dict() or {}
        if p.get("correct") not in (True, False):
            continue
        if use_sent and str(p.get("sport") or "").lower() not in ("basketball", "nba"):
            continue
        out.append({
            "correct": p["correct"],
            "odds": p.get("odds"),
            "at": _as_utc_dt(p.get("match_date")) or _as_utc_dt(p.get("created_at")),
        })
    logger.info(
        "check_model_health(sports): fuente fútbol/tenis = %s (%d graduadas en alerts_sent)",
        "alerts_sent" if use_sent else "marca alerted", len(sent),
    )
    return out


_TIER_MIN_GRADED = 20  # graduadas por nivel antes de mostrar win rate y ROI


def sent_tier_stats(sent_docs: Optional[list] = None) -> dict:
    """
    ROI por nivel sobre lo REALMENTE enviado en Sports: alerts_sent type=sports_sent.

    Un doc por predicción y selección (un reenvío suma resends, no es apuesta nueva).
    Nivel = el que se vio en la alerta (shared/signal_tier: campo intensity; en envíos
    anteriores al 14-nov, reconstruido sobre el EV del primer envío). Cuota del PRIMER envío.
    1u por envío; los push no cuentan. Baloncesto no escribe sports_sent (va por slot de
    partido) y queda fuera; tenis se registra pero no hay fuente de resultados → sin graduar.
    Devuelve {fuerte|detectada|moderada: {sent, graded, wins, pnl}, tennis_ungraded, since}.
    """
    out = {t: {"sent": 0, "graded": 0, "wins": 0, "pnl": 0.0}
           for t in ("fuerte", "detectada", "moderada")}
    out["tennis_ungraded"] = 0
    since = None
    for a in (sent_docs if sent_docs is not None else sports_sent_docs()):
        sent_at = _as_utc_dt(a.get("sent_at"))
        if sent_at and (since is None or sent_at < since):
            since = sent_at
        if str(a.get("sport") or "football").lower() == "tennis":
            if a.get("correct") not in (True, False):
                out["tennis_ungraded"] += 1
            continue
        if str(a.get("sport") or "").lower() in ("basketball", "nba"):
            continue  # registrado desde el 14-nov; el informe por nivel sigue sin él, como antes
        bucket = out[tier_of(a.get("intensity"), a.get("ev"))]
        bucket["sent"] += 1
        if a.get("correct") not in (True, False):
            continue  # pendiente o push
        try:
            odds = float(a.get("odds") or 0)
        except (TypeError, ValueError):
            odds = 0.0
        if a["correct"] and odds <= 1.0:
            continue  # acierto sin cuota del envío: no se puede valorar
        bucket["graded"] += 1
        if a["correct"]:
            bucket["wins"] += 1
            bucket["pnl"] += odds - 1.0
        else:
            bucket["pnl"] -= 1.0
    out["since"] = since
    return out


def _poly_alerted_graded(poly_docs: Optional[list] = None) -> list[dict]:
    """[{correct, odds, at}] de las alertas Polymarket enviadas y resueltas."""
    out = []
    for a in (poly_docs if poly_docs is not None else poly_alert_docs()):
        if a.get("status") not in _POLY_SENT_STATUSES or a.get("result") not in ("win", "loss"):
            continue
        sel = _poly_alert_selection(a)
        mp = a.get("market_price_yes", a.get("last_price"))
        odds = _poly_decimal_odds(sel, float(mp)) if sel and mp is not None else None
        out.append({
            "correct": a["result"] == "win",
            "odds": odds,
            "at": _as_utc_dt(a.get("resolved_at")),
        })
    return out


def _min_gap(expected: float, n: int, sample_aware: bool) -> float:
    """Puntos por debajo del esperado para avisar. sample_aware: max(10 puntos,
    1,645·√(e(1−e)/n)) — con n=20 y e=0,5 son 18 puntos; con e=0,95, 10."""
    if not sample_aware or n <= 0:
        return _MIN_GAP_VS_EXPECTED
    noise = _Z_ONE_SIDED_95 * (expected * (1.0 - expected) / n) ** 0.5
    return round(max(_MIN_GAP_VS_EXPECTED, noise), 4)


def _evaluate_group(signals: list[dict], vs_expected: bool = False,
                    sample_aware: bool = False) -> dict:
    """Acierto de las últimas _LAST_N señales graduadas de un grupo.

    vs_expected=True: solo degradado si el acierto queda al menos el margen por debajo
    del esperado por cuota (_MIN_GAP_VS_EXPECTED; con sample_aware, el que da _min_gap).
    vs_expected=False: umbrales fijos 35% / 45% (ya no lo usa ningún grupo).
    """
    last = sorted(signals, key=lambda s: s.get("at") or _EPOCH, reverse=True)[:_LAST_N]
    n = len(last)
    if n < _MIN_SAMPLE:
        return {
            "status": "SIN MUESTRA", "n": n, "win_rate_last_20": 0.0,
            "expected_win_rate": None, "min_gap": None, "degraded": False,
        }
    win_rate = round(sum(1 for s in last if s["correct"]) / n, 4)
    # Acierto que implican las cuotas de esas mismas señales (1/cuota), como referencia:
    # un 35% de acierto a cuota media 3.0 no es lo mismo que a 1.5.
    implied = [1.0 / float(s["odds"]) for s in last if s.get("odds") and float(s["odds"]) > 1.0]
    expected = round(sum(implied) / len(implied), 4) if implied else None
    min_gap = _min_gap(expected, n, sample_aware) if (vs_expected and expected is not None) else None
    if vs_expected:
        # Contra la cuota: un 40% a cuota media 2.4 es lo esperable, no una degradación.
        if expected is None:
            status = "SIN CUOTAS"
        elif round(expected - win_rate, 4) >= min_gap:  # round: 0.5-0.4 = 0.0999…
            status = "POR DEBAJO DE CUOTA"
        else:
            status = "SALUDABLE"
    elif win_rate < 0.35:
        status = "CRITICO"
    elif win_rate < 0.45:
        status = "DEGRADADO"
    else:
        status = "SALUDABLE"
    return {
        "status": status, "n": n, "win_rate_last_20": win_rate,
        "expected_win_rate": expected,
        "min_gap": min_gap,
        "degraded": status not in ("SALUDABLE", "SIN CUOTAS"),
    }


def check_model_health(
    sports_signals: Optional[list[dict]] = None,
    poly_signals: Optional[list[dict]] = None,
) -> dict:
    """
    Evalúa Sports y Polymarket por separado sobre las señales realmente enviadas.

    Returns:
    {
      "groups": {"sports": {...}, "polymarket": {...}},
         cada grupo: status ("SALUDABLE"|"DEGRADADO"|"CRITICO"|"POR DEBAJO DE CUOTA"|
                             "SIN CUOTAS"|"SIN MUESTRA"|"ERROR"),
                     n, win_rate_last_20, expected_win_rate, degraded
      "degraded": bool  (algún grupo degradado),
      "checked_at": datetime
    }
    """
    # (señales, cargador, margen según la muestra)
    loaders = {"sports": (sports_signals, _sports_alerted_graded, False),
               "polymarket": (poly_signals, _poly_alerted_graded, True)}
    groups = {}
    for name, (signals, loader, sample_aware) in loaders.items():
        try:
            groups[name] = _evaluate_group(
                signals if signals is not None else loader(),
                vs_expected=True, sample_aware=sample_aware,
            )
        except Exception as e:
            logger.error("check_model_health(%s): error — %s", name, e)
            groups[name] = {"status": "ERROR", "n": 0, "win_rate_last_20": 0.0,
                            "expected_win_rate": None, "min_gap": None, "degraded": False}
        logger.info(
            "check_model_health(%s): status=%s n=%d win_rate=%.0f%%",
            name, groups[name]["status"], groups[name]["n"],
            groups[name]["win_rate_last_20"] * 100,
        )

    result = {
        "groups": groups,
        "degraded": any(g["degraded"] for g in groups.values()),
        "checked_at": _now_utc(),
    }
    try:
        col("model_weights").document("health_check").set(result)
    except Exception as e:
        logger.error("check_model_health: error guardando health_check: %s", e)
    return result


def format_health_alert(group_name: str, group: dict) -> str:
    """Aviso Telegram de un grupo degradado. Sin acción automática."""
    label = _GROUP_LABELS.get(group_name, group_name)
    lines = [
        f"⚠️ AVISO MODELO — {label} (sin acción automática)",
        f"Acierto últimas {group.get('n', 0)} señales enviadas: "
        f"{float(group.get('win_rate_last_20') or 0):.0%} ({group.get('status')})",
    ]
    expected = group.get("expected_win_rate")
    if expected is not None:
        _gap = (float(group.get("win_rate_last_20") or 0) - expected) * 100
        lines.append(f"Acierto esperado por cuota de esas señales: {expected:.0%} ({_gap:+.0f} puntos)")
        if group.get("min_gap") is not None:
            lines.append(f"Se avisa a partir de {float(group['min_gap']) * 100:.0f} puntos por debajo del esperado.")
    lines.append("No se cambia ningún umbral ni se suspende nada: solo informativo.")
    return "\n".join(lines)


def format_daily_report(
    health: dict,
    shadow_metrics: dict,
    top_signal: Optional[dict] = None,
    pred_stats: Optional[dict] = None,
    tier_stats: Optional[dict] = None,
    conf_calibration: Optional[dict] = None,
) -> str:
    """
    Formato reporte diario matutino.
    pred_stats: {total, pending, resolved, correct, incorrect, synthetic, real_odds}.
    tier_stats: sent_tier_stats() — lo enviado por nivel, desde alerts_sent (sports_sent).
    conf_calibration: {bucket: {count, correct, rate}} de model_weights.accuracy_by_confidence.
    Estado del modelo basado en win_rate real (shadow_trades):
      > 50% → ✅ SALUDABLE  |  40-50% → ⚠️ ATENCIÓN  |  < 40% → 🔴 REVISAR
    """
    now = datetime.now(timezone.utc)
    fecha = now.strftime("%d/%m/%Y")

    bankroll = float(shadow_metrics.get("current_bankroll") or 50.0)
    avg_clv = float(shadow_metrics.get("avg_clv") or 0.0)
    roi_total = float(shadow_metrics.get("roi_total") or 0.0)
    win_rate = float(shadow_metrics.get("win_rate") or 0.0)
    closed_trades = int(shadow_metrics.get("closed_trades") or 0)
    roi_sports = float(shadow_metrics.get("roi_sports") or 0.0)
    # Desglose sports vs polymarket (mismo P&L, separado por source en shadow_trades)
    roi_poly = float(shadow_metrics.get("roi_poly") or 0.0)
    wr_sports = float(shadow_metrics.get("win_rate_sports") or 0.0)
    wr_poly = float(shadow_metrics.get("win_rate_poly") or 0.0)
    n_sports = int(shadow_metrics.get("n_sports") or 0)
    n_poly = int(shadow_metrics.get("n_poly") or 0)
    pnl_sports = float(shadow_metrics.get("pnl_sports") or 0.0)
    pnl_poly = float(shadow_metrics.get("pnl_poly") or 0.0)
    # Polymarket "emitido real" (solo señales realmente alertadas) vs ledger crudo
    roi_poly_alerted = float(shadow_metrics.get("roi_poly_alerted") or 0.0)
    wr_poly_alerted = float(shadow_metrics.get("win_rate_poly_alerted") or 0.0)
    n_poly_alerted = int(shadow_metrics.get("n_poly_alerted") or 0)
    pending_poly_alerted = int(shadow_metrics.get("pending_poly_alerted") or 0)
    markets_poly_alerted = int(shadow_metrics.get("markets_poly_alerted") or 0)
    pnl_poly_movement = float(shadow_metrics.get("pnl_poly_movement") or 0.0)
    n_poly_movement = int(shadow_metrics.get("n_poly_movement") or 0)

    # Estado del modelo basado en win rate real (no en pesos internos)
    if closed_trades < 10:
        model_status = "SIN DATOS"
        status_emoji = "⏳"
    elif win_rate > 0.50:
        model_status = "SALUDABLE"
        status_emoji = "✅"
    elif win_rate >= 0.40:
        model_status = "ATENCIÓN"
        status_emoji = "⚠️"
    else:
        model_status = "REVISAR"
        status_emoji = "🔴"

    lines = [f"📊 RESUMEN DEL DIA — {fecha}", ""]

    # Bloque de señales deportivas con desglose sintéticas vs cuotas reales
    if pred_stats and pred_stats.get("total", 0) > 0:
        total = pred_stats["total"]
        pending = pred_stats["pending"]
        resolved = pred_stats["resolved"]
        correct = pred_stats["correct"]
        incorrect = pred_stats["incorrect"]
        synthetic = pred_stats.get("synthetic", 0)
        real_odds = pred_stats.get("real_odds", 0)

        # Ventana fija: las 500 predicciones más recientes (sin las de cuotas viejas), no el
        # total histórico; no es la misma cifra que las operaciones cerradas del ROI.
        lines.append(f"📋 Predicciones Sports recientes (últimas 500): {total}")
        if synthetic > 0 or real_odds > 0:
            lines.append(f"  · Con cuotas reales: {real_odds} | Sintéticas Poisson: {synthetic}")
        if resolved > 0:
            lines.append(f"✅ Resueltas: {resolved} ({correct} correctas · {incorrect} falladas)")
        if pending > 0:
            lines.append(f"⏳ Pendientes: {pending}")
    else:
        pending_fb = int(shadow_metrics.get("pending_trades") or 0)
        closed_fb = int(shadow_metrics.get("closed_trades") or 0)
        wins_fb = int(shadow_metrics.get("wins") or 0)
        losses_fb = int(shadow_metrics.get("losses") or 0)
        lines.append(f"⏳ Pendientes: {pending_fb}")
        if closed_fb > 0:
            lines.append(f"✅ Resueltas: {closed_fb} ({wins_fb} correctas · {losses_fb} falladas)")

    lines.append("")

    # P&L simulado con Kelly — desglose de aportación por subsistema
    pnl_simulated = round((bankroll - 50.0), 2)
    pnl_sign = "+" if pnl_simulated >= 0 else ""
    # En unidades (u), como el semanal. El saldo suma TODAS las sources: también los movimientos de
    # Polymarket (seguidor de precios), que no son ni Sports ni Polymarket.
    lines.append(f"💰 Bankroll virtual: {bankroll:.2f}u (50u iniciales {pnl_sign}{pnl_simulated:.2f}u P&L)")
    lines.append(f"  ⚽ Sports: {pnl_sports:+.2f}u | 🔮 Polymarket: {pnl_poly:+.2f}u"
                 + (f" | 📉 Movimientos Polymarket: {pnl_poly_movement:+.2f}u" if n_poly_movement else ""))
    lines.append(f"📈 ROI total: {roi_total:+.1%}")
    lines.append(f"  ⚽ Sports: {roi_sports:+.1%} (win rate {wr_sports:.0%}, {n_sports} operaciones virtuales cerradas)")
    lines.append(f"  🔮 Polymarket — ledger crudo: {roi_poly:+.1%} "
                 f"(win rate {wr_poly:.0%}, {n_poly} operaciones virtuales cerradas)")
    lines.append(
        f"  🔮 Polymarket — emitido real (1u por envío): {roi_poly_alerted:+.1%} "
        f"(win rate {wr_poly_alerted:.0%}, {n_poly_alerted} envíos graduados"
        + (f" de {markets_poly_alerted} mercados" if markets_poly_alerted else "")
        + f", {pending_poly_alerted} pendientes)"
    )

    if avg_clv != 0.0:
        lines.append(f"📐 CLV medio: {avg_clv:+.1%}")

    lines.append("")

    # Estado del modelo (win rate real)
    if closed_trades >= 10:
        lines.append(f"🤖 Modelo: {status_emoji} {model_status} — Win rate: {win_rate:.0%} ({closed_trades} cerrados)")
    else:
        lines.append(f"🤖 Modelo: {status_emoji} {model_status} (< 10 señales cerradas)")

    if top_signal is not None:
        unified_score = top_signal.get("unified_score") or top_signal.get("edge")
        if unified_score is not None:
            market = top_signal.get("market_type") or top_signal.get("market") or top_signal.get("question", "")[:40]
            score_str = f"{unified_score:.0f}/100" if isinstance(unified_score, (int, float)) and unified_score > 1 else f"{float(unified_score):.0%}"
            lines.append(f"\n🏆 Top señal hoy: {market} — Score: {score_str}")

    # Desglose por niveles — lo enviado por Telegram (sent_tier_stats), 1u por envío
    if tier_stats:
        def _tier_line(emoji: str, label: str, b: dict) -> str:
            head = f"{emoji} {label}: {b['sent']} enviadas"
            if b["graded"] < _TIER_MIN_GRADED:
                return f"{head} | Sin datos ({b['graded']}/{_TIER_MIN_GRADED})"
            wr = b["wins"] / b["graded"]
            roi = b["pnl"] / b["graded"]
            return f"{head} | Win rate: {wr:.0%} | ROI: {roi:+.0%} ({b['graded']} graduadas)"

        tiers = [tier_stats.get(t) or {"sent": 0, "graded": 0, "wins": 0, "pnl": 0.0}
                 for t in ("fuerte", "detectada", "moderada")]
        if sum(b["sent"] for b in tiers) > 0:
            _since = tier_stats.get("since")
            _since_str = f" desde {_since.strftime('%d/%m/%Y')}" if _since else ""
            lines.append("")
            lines.append(f"📨 Enviadas por nivel{_since_str} (1u por envío, cuota del primer envío):")
            for (emoji, label), b in zip((("🔥", "Fuertes"), ("✅", "Detectadas"), ("📊", "Moderadas")), tiers):
                lines.append(_tier_line(emoji, label, b))
            _tennis = int(tier_stats.get("tennis_ungraded") or 0)
            _tennis_str = f"; tenis sin graduar ({_tennis} enviadas)" if _tennis else "; tenis sale sin graduar"
            lines.append(f"Baloncesto fuera{_tennis_str}.")

    # Tabla de calibración de confianza
    if conf_calibration:
        _bkt_labels = {
            "65_70": "65-70%",
            "70_80": "70-80%",
            "80_90": "80-90%",
            "90_99": "90-99%",
        }
        _calib_rows = []
        for _bkt, _label in _bkt_labels.items():
            _d = conf_calibration.get(_bkt, {})
            _rate = _d.get("rate")
            _cnt = int(_d.get("count", 0))
            if _cnt >= 5 and _rate is not None:
                _flag = " ⚠️" if _rate < 0.40 else ""
                _calib_rows.append(f"  {_label}: {_rate:.0%} win ({_cnt} señales){_flag}")
        if _calib_rows:
            lines.append("")
            lines.append("🎯 Calibración de confianza (solo fútbol, sin resultado exacto):")
            lines.extend(_calib_rows)

    return "\n".join(lines)
