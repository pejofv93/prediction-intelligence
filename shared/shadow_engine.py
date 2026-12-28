"""
Shadow trading engine — rastrea señales de sports y polymarket como trades virtuales.
Coleccion Firestore: shadow_trades (prefix añadido por col()).
"""
import logging
import uuid
from datetime import datetime, timezone
from statistics import mean, stdev
from typing import Optional

from google.cloud.firestore_v1.base_query import FieldFilter

from shared.firestore_client import col, iter_all
from shared.report_docs_cache import stamp

logger = logging.getLogger(__name__)

_INITIAL_BANKROLL = 50.0
_MIN_STAKE = 0.50
_MAX_STAKE = 25.0
_RETROACTIVE_DOC = "retroactive_done"


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc_dt(v):
    """Normaliza a datetime tz-aware. Acepta datetime (incl. DatetimeWithNanoseconds de
    Firestore), str ISO-8601 o None. Devuelve None si no se puede parsear.

    Existe porque algunos closed_at en shadow_trades quedaron como string ISO (scripts de
    backfill que escriben por REST — p. ej. regrade_alt_markets_backfill.py) y el resto
    como timestamp nativo; mezclarlos en un sorted() reventaba calculate_metrics con
    "'<' not supported between instances of 'str' and 'DatetimeWithNanoseconds'" y la
    función devolvía su dict de ceros (bankroll 50 €, ROI 0 %, 0 señales).
    """
    if v is None:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if isinstance(v, str):
        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return None


def _calc_virtual_stake(kelly: float) -> float:
    return min(_MAX_STAKE, max(_MIN_STAKE, kelly * _INITIAL_BANKROLL))


def _calc_pnl(result: str, virtual_stake: float, odds: float) -> Optional[float]:
    if result == "win":
        return round((odds - 1) * virtual_stake, 4)
    elif result == "loss":
        return round(-virtual_stake, 4)
    elif result == "void":
        return 0.0
    return None


def _poly_decimal_odds(selection: str, market_price_yes: float) -> float:
    """
    Cuota decimal de la apuesta REALMENTE tomada en un mercado Polymarket.

    market_price_yes es siempre el precio del lado YES.
      BUY_YES → compras YES a mp_yes      → cuota 1/mp_yes
      BUY_NO  → compras NO a (1-mp_yes)    → cuota 1/(1-mp_yes)

    Antes se usaba 1/mp_yes para AMBAS direcciones, infravalorando el pago de
    los aciertos BUY_NO (un NO longshot que paga 5-6× se registraba como calderilla).
    """
    sel = (selection or "").upper().strip()
    if not (0.0 < market_price_yes < 1.0):
        return 2.0
    if sel in ("BUY_NO", "NO"):
        return round(1.0 / (1.0 - market_price_yes), 2)
    return round(1.0 / market_price_yes, 2)


def _iter_all_shadow_trades() -> list:
    """Lee shadow_trades entero paginando por nombre de documento (ver shared.firestore_client.iter_all).

    calculate_metrics / _calc_bankroll_after necesitan agregados DE POR VIDA (ROI,
    bankroll, win rate) → no se pueden acotar con limit(). Excluye el doc marcador
    _RETROACTIVE_DOC.
    """
    # 28-dic: por la copia incremental (shared/report_docs_cache, la misma del informe diario): la copia
    # + lo marcado con touched_at desde la anterior; ante cualquier fallo, lectura completa como antes.
    from shared.report_docs_cache import load, snaps_by_id
    docs = load("shadow_trades", "shadow_trades", full=lambda: snaps_by_id(iter_all("shadow_trades")))
    return [d for k, d in docs.items() if k != _RETROACTIVE_DOC]


def _calc_bankroll_after() -> float:
    """Recalcula bankroll desde 50.0 sumando todos los pnl de trades cerrados."""
    try:
        bankroll = _INITIAL_BANKROLL
        for data in _iter_all_shadow_trades():
            if data.get("result") in ("win", "loss", "void") and data.get("pnl_virtual") is not None:
                bankroll += float(data["pnl_virtual"])
        return round(bankroll, 4)
    except Exception as e:
        logger.error("shadow: error calculando bankroll_after: %s", e)
        return _INITIAL_BANKROLL


async def retroactive_eval(db=None) -> dict:
    """
    Una sola vez al deploy. Lee prodpredictions con result!=null y
    prodpoly_predictions con alerted=True. Crea shadow_trades retroactivos.
    Devuelve {"sports": int, "poly": int} con nº de trades creados.
    """
    try:
        guard_doc = col("shadow_trades").document(_RETROACTIVE_DOC).get()
        if guard_doc.exists:
            logger.info("shadow: retroactive_eval ya ejecutada, omitiendo")
            return {"sports": 0, "poly": 0}
    except Exception as e:
        logger.error("shadow: error leyendo guard doc: %s", e)
        return {"sports": 0, "poly": 0}

    sports_count = 0
    poly_count = 0

    # --- Sports predictions con result ---
    try:
        docs = (
            col("predictions")
            .where(filter=FieldFilter("result", "!=", None))
            .limit(200)
            .stream()
        )
        for doc in docs:
            try:
                p = doc.to_dict()
                kelly = float(p.get("kelly_fraction") or 0.05)
                virtual_stake = _calc_virtual_stake(kelly)
                odds = float(p.get("odds") or 2.0)
                result_val = "win" if p.get("correct") else "loss"
                pnl = _calc_pnl(result_val, virtual_stake, odds)

                trade_id = str(uuid.uuid4())
                trade = {
                    "trade_id": trade_id,
                    "signal_id": str(p.get("prediction_id") or p.get("match_id") or doc.id),
                    "source": "sports",
                    "market": str(p.get("market_type") or "1X2"),
                    "selection": str(p.get("team_to_back") or p.get("selection") or ""),
                    "odds": odds,
                    "edge": float(p.get("edge") or 0.0),
                    "confidence": float(p.get("confidence") or 0.0),
                    "kelly_fraction": kelly,
                    "virtual_stake": virtual_stake,
                    "opened_at": p.get("created_at") or _now_utc(),
                    "closed_at": _now_utc(),
                    "result": result_val,
                    "pnl_virtual": pnl,
                    "bankroll_after": _INITIAL_BANKROLL,  # retroactivo no acumula
                    "signal_data": p,
                    "category": str(p.get("league") or p.get("sport") or ""),
                    "unified_score": None,
                }
                col("shadow_trades").document(trade_id).set({**trade, **stamp()})
                sports_count += 1
            except Exception as e:
                logger.error("shadow: error creando trade sports retroactivo: %s", e)
    except Exception as e:
        logger.error("shadow: error leyendo predictions retroactivas: %s", e)

    # --- Poly predictions con alerted=True ---
    try:
        docs = (
            col("poly_predictions")
            .where(filter=FieldFilter("alerted", "==", True))
            .limit(200)
            .stream()
        )
        for doc in docs:
            try:
                p = doc.to_dict()
                edge = float(p.get("edge") or 0.0)
                kelly = min(0.25, max(0.01, edge / 2))
                virtual_stake = _calc_virtual_stake(kelly)
                market_price_yes = float(p.get("market_price_yes") or 0.5)
                recommendation = str(p.get("recommendation") or "YES")
                odds = _poly_decimal_odds(recommendation, market_price_yes)

                trade_id = str(uuid.uuid4())
                question = str(p.get("question") or "")
                trade = {
                    "trade_id": trade_id,
                    "signal_id": str(p.get("market_id") or doc.id),
                    "source": "polymarket",
                    "market": question[:100],
                    "selection": str(p.get("recommendation") or "YES"),
                    "odds": odds,
                    "edge": edge,
                    "confidence": float(p.get("confidence") or 0.0),
                    "kelly_fraction": kelly,
                    "virtual_stake": virtual_stake,
                    "opened_at": p.get("analyzed_at") or _now_utc(),
                    "closed_at": None,
                    "result": "pending",
                    "pnl_virtual": None,
                    "bankroll_after": None,
                    "signal_data": p,
                    "category": p.get("category"),
                    "unified_score": None,
                }
                col("shadow_trades").document(trade_id).set({**trade, **stamp()})
                poly_count += 1
            except Exception as e:
                logger.error("shadow: error creando trade poly retroactivo: %s", e)
    except Exception as e:
        logger.error("shadow: error leyendo poly_predictions retroactivas: %s", e)

    # --- Guardar guard doc ---
    try:
        col("shadow_trades").document(_RETROACTIVE_DOC).set({
            "done": True,
            "at": _now_utc(),
            "sports": sports_count,
            "poly": poly_count,
        })
        logger.info("shadow: retroactive_eval completada — sports=%d poly=%d", sports_count, poly_count)
    except Exception as e:
        logger.error("shadow: error guardando guard doc: %s", e)

    return {"sports": sports_count, "poly": poly_count}


async def track_new_signal(signal: dict, source: str) -> str:
    """Crea trade virtual con result='pending'. Devuelve trade_id."""
    trade_id = str(uuid.uuid4())
    try:
        if source == "sports":
            signal_id = str(signal.get("prediction_id") or signal.get("match_id") or "")
            market = str(signal.get("market_type") or "1X2")
            selection = str(signal.get("team_to_back") or signal.get("selection") or "")
            odds = float(signal.get("odds") or 2.0)
            edge = float(signal.get("edge") or 0.0)
            confidence = float(signal.get("confidence") or 0.0)
            kelly = float(signal.get("kelly_fraction") or 0.05)
            category = str(signal.get("league") or signal.get("sport") or "")
        else:  # polymarket
            signal_id = str(signal.get("market_id") or "")
            question = str(signal.get("question") or "")
            market = question[:100]
            selection = str(signal.get("recommendation") or "YES")
            market_price_yes = float(signal.get("market_price_yes") or 0.5)
            odds = _poly_decimal_odds(selection, market_price_yes)
            edge = float(signal.get("edge") or 0.0)
            confidence = float(signal.get("confidence") or 0.0)
            kelly = min(0.25, max(0.01, edge / 2))
            category = signal.get("category")

        virtual_stake = _calc_virtual_stake(kelly)

        trade = {
            "trade_id": trade_id,
            "signal_id": signal_id,
            "source": source,
            "market": market,
            "selection": selection,
            "odds": odds,
            "edge": edge,
            "confidence": confidence,
            "kelly_fraction": kelly,
            "virtual_stake": virtual_stake,
            "opened_at": _now_utc(),
            "closed_at": None,
            "result": "pending",
            "pnl_virtual": None,
            "bankroll_after": None,
            "signal_data": signal,
            "category": category,
            "unified_score": signal.get("unified_score"),
        }
        col("shadow_trades").document(trade_id).set({**trade, **stamp()})
        logger.info("shadow: trade creado trade_id=%s source=%s market=%s", trade_id, source, market)
    except Exception as e:
        logger.error("shadow: error en track_new_signal: %s", e)

    return trade_id


def calculate_clv(trade: dict, closing_odds: float) -> float:
    """
    CLV = (odds_at_signal / closing_odds) - 1
    CLV > 0: apostaste mejor que el mercado final
    CLV < 0: el mercado era mas inteligente

    trade: dict con campo "odds" (cuota cuando se genero la senal)
    closing_odds: cuota de cierre (ultima antes del partido)

    Returns float rounded to 4 decimal places.
    """
    try:
        odds_at_signal = float(trade.get("odds") or 0)
        if odds_at_signal <= 0 or closing_odds <= 0:
            return 0.0
        clv = (odds_at_signal / closing_odds) - 1.0
        return round(clv, 4)
    except Exception as e:
        logger.error("calculate_clv: error: %s", e)
        return 0.0


async def update_trade_clv(trade_id: str, closing_odds: float) -> None:
    """
    Calcula y guarda CLV para un trade.
    Lee el doc de shadow_trades/{trade_id}, calcula CLV con calculate_clv,
    actualiza el campo "clv" en Firestore.
    """
    try:
        doc_ref = col("shadow_trades").document(trade_id)
        doc = doc_ref.get()
        if not doc.exists:
            logger.error("update_trade_clv: trade_id=%s no encontrado", trade_id)
            return
        trade = doc.to_dict()
        clv = calculate_clv(trade, closing_odds)
        doc_ref.update({"clv": clv, **stamp()})
        logger.info(
            "update_trade_clv: trade_id=%s clv=%.4f closing_odds=%.2f",
            trade_id, clv, closing_odds,
        )
    except Exception as e:
        logger.error("update_trade_clv: error para trade_id=%s: %s", trade_id, e)


async def update_trade_result(
    trade_id: str, result: str, odds_final: float = None, bankroll_state: dict | None = None,
) -> None:
    """Actualiza resultado de un trade. result: 'win'|'loss'|'void'

    bankroll_state: para quien gradúa muchos trades seguidos (resolver). Sin él, cada
    llamada relee todo shadow_trades para calcular bankroll_after. Con él, se lee una
    sola vez (la primera llamada guarda el total en bankroll_state["running"]) y se
    acumula: running += pnl nuevo − pnl previo del trade (si ya estaba cerrado), que es
    exactamente lo que daría releer la colección tras cada escritura.
    """
    try:
        doc_ref = col("shadow_trades").document(trade_id)
        doc = doc_ref.get()
        if not doc.exists:
            logger.error("shadow: trade_id=%s no encontrado", trade_id)
            return

        data = doc.to_dict()
        virtual_stake = float(data.get("virtual_stake") or _MIN_STAKE)

        # Cuota efectiva del lado realmente apostado.
        # Para Polymarket (también polymarket_movement) la dirección importa: BUY_NO paga
        # a 1/(1-mp_yes), no a 1/mp_yes.
        if odds_final is not None:
            effective_odds = odds_final
        elif str(data.get("source") or "").startswith("polymarket"):
            mp_yes = (data.get("signal_data") or {}).get("market_price_yes")
            if mp_yes is not None:
                effective_odds = _poly_decimal_odds(data.get("selection"), float(mp_yes))
            else:
                effective_odds = float(data.get("odds") or 2.0)
        else:
            effective_odds = float(data.get("odds") or 2.0)

        pnl = _calc_pnl(result, virtual_stake, effective_odds)
        if bankroll_state is None:
            bankroll = _calc_bankroll_after()
        else:
            if "running" not in bankroll_state:
                bankroll_state["running"] = _calc_bankroll_after()
            bankroll = bankroll_state["running"]
        # Añadir este trade al bankroll final
        if pnl is not None:
            bankroll = round(bankroll + pnl, 4)

        doc_ref.update({
            **stamp(),
            "result": result,
            "closed_at": _now_utc(),
            "pnl_virtual": pnl,
            "bankroll_after": bankroll,
        })
        logger.info("shadow: trade_id=%s actualizado result=%s pnl=%.2f bankroll=%.2f",
                    trade_id, result, pnl or 0, bankroll)
        if bankroll_state is not None:
            prev_pnl = data.get("pnl_virtual")
            prev_closed = data.get("result") in ("win", "loss", "void") and prev_pnl is not None
            bankroll_state["running"] = round(
                bankroll_state["running"] + (pnl or 0.0) - (float(prev_pnl) if prev_closed else 0.0), 4
            )
    except Exception as e:
        logger.error("shadow: error en update_trade_result: %s", e)


# Envíos Polymarket en alerts_sent: "sent" = vigente; "sent_archived" = envío anterior
# con el mismo alert_key, archivado por check_and_alert al re-alertar.
_POLY_SENT_STATUSES = ("sent", "sent_archived")


def _poly_alert_selection(alert: dict) -> Optional[str]:
    """BUY_YES/BUY_NO ENVIADO: recommendation (alertas nuevas) → direction (antiguas)
    → signo del edge en alert_key "{market_id}_{edge}" (unas pocas de abril)."""
    for key in ("graded_selection", "recommendation", "direction"):
        v = str(alert.get(key) or "").upper()
        if v in ("BUY_YES", "BUY_NO"):
            return v
    try:
        return "BUY_YES" if float(str(alert.get("alert_key") or "").rsplit("_", 1)[1]) >= 0 else "BUY_NO"
    except (IndexError, ValueError):
        return None


def poly_alerted_metrics(resolved_from: datetime = None, resolved_to: datetime = None,
                         alerts: list = None) -> dict:
    """
    Polymarket "emitido real": TODAS las alertas enviadas (alerts_sent) graduadas por
    polymarket_resolver, a 1u por alerta y al precio del momento del envío.

    Sustituye al join con poly_predictions.alerted, que se pisaba en cada reanálisis
    y dejaba solo un subconjunto sesgado (224 de 892 envíos a 2026-10-15).
    Un mercado alertado varias veces cuenta una vez por envío. Sin stake Kelly: las
    líneas de bankroll siguen saliendo de shadow_trades.

    resolved_from/resolved_to acotan por resolved_at (p. ej. resueltas esta semana).
    alerts: los docs (dicts) ya leídos de alerts_sent type=polymarket; None = leerlos aquí.
    """
    out = {"roi": 0.0, "win_rate": 0.0, "n": 0, "wins": 0, "pnl": 0.0, "pending": 0, "markets": 0,
           "by_direction": {"BUY_YES": {"n": 0, "wins": 0, "pnl": 0.0, "roi": 0.0},
                            "BUY_NO": {"n": 0, "wins": 0, "pnl": 0.0, "roi": 0.0}}}
    markets: set = set()
    try:
        if alerts is None:
            from shared.report_docs_cache import alerts_of_type, snaps_by_id   # copia incremental (28-dic)
            alerts = list(alerts_of_type("polymarket", full=lambda: snaps_by_id(
                iter_all("alerts_sent", where=("type", "==", "polymarket")))).values())
        for a in alerts:
            if a.get("status") not in _POLY_SENT_STATUSES or not a.get("market_id"):
                continue
            result = a.get("result")
            if result not in ("win", "loss"):
                if resolved_from is None and resolved_to is None:
                    out["pending"] += 1
                continue
            res_at = _as_utc_dt(a.get("resolved_at"))
            if resolved_from is not None and (res_at is None or res_at < resolved_from):
                continue
            if resolved_to is not None and (res_at is None or res_at >= resolved_to):
                continue
            sel = _poly_alert_selection(a)
            if sel is None:
                continue
            mp = a.get("market_price_yes", a.get("last_price"))
            odds = _poly_decimal_odds(sel, float(mp)) if mp is not None else 2.0
            pnl = (odds - 1.0) if result == "win" else -1.0
            markets.add(str(a.get("market_id")))
            for bucket in (out, out["by_direction"][sel]):
                bucket["n"] += 1
                bucket["pnl"] += pnl
                if result == "win":
                    bucket["wins"] += 1
        for bucket in (out, *out["by_direction"].values()):
            bucket["pnl"] = round(bucket["pnl"], 4)
            bucket["roi"] = round(bucket["pnl"] / bucket["n"], 4) if bucket["n"] else 0.0
        out["win_rate"] = round(out["wins"] / out["n"], 4) if out["n"] else 0.0
        out["markets"] = len(markets)
    except Exception as e:
        logger.error("shadow: error calculando emitido real desde alerts_sent: %s", e)
    return out


def period_metrics(trades: list, source: str, closed_from: datetime, closed_to: datetime) -> dict:
    """
    ROI/win rate de una fuente con closed_at en [closed_from, closed_to), mismo cálculo
    que el ROI por source de calculate_metrics (pnl_virtual / virtual_stake). Para que
    el ROI de la cabecera del semanal cubra la misma semana que su win rate.
    """
    out = {"roi": 0.0, "win_rate": 0.0, "n": 0, "wins": 0, "pnl": 0.0, "stake": 0.0}
    for t in trades:
        if t.get("source") != source or t.get("result") not in ("win", "loss"):
            continue
        closed_at = _as_utc_dt(t.get("closed_at"))
        if closed_at is None or not (closed_from <= closed_at < closed_to):
            continue
        out["n"] += 1
        out["wins"] += t.get("result") == "win"
        out["pnl"] += float(t.get("pnl_virtual") or 0)
        out["stake"] += float(t.get("virtual_stake") or _MIN_STAKE)
    out["pnl"] = round(out["pnl"], 4)
    out["stake"] = round(out["stake"], 4)
    out["roi"] = round(out["pnl"] / out["stake"], 4) if out["stake"] > 0 else 0.0
    out["win_rate"] = round(out["wins"] / out["n"], 4) if out["n"] else 0.0
    return out


def calculate_metrics(trades: list = None, poly_alerts: list = None) -> dict:
    """Calcula métricas de rendimiento. Si trades=None, leerlos de Firestore.
    poly_alerts: alerts_sent type=polymarket ya leídas (para poly_alerted_metrics); None = leerlas."""
    try:
        if trades is None:
            # ROI, bankroll y win rate son agregados de POR VIDA — hay que leer la
            # colección entera, pero paginada: un solo .stream() se pasaba del
            # deadline de 60s de Firestore ("504 Deadline Exceeded") y la función
            # caía en su except → reporte en ceros. Ver _iter_all_shadow_trades.
            trades = _iter_all_shadow_trades()

        closed = [t for t in trades if t.get("result") in ("win", "loss")]
        pending = [t for t in trades if t.get("result") == "pending"]
        wins = [t for t in closed if t.get("result") == "win"]

        # ROI global
        closed_pnl = [float(t.get("pnl_virtual") or 0) for t in closed]
        closed_stakes = [float(t.get("virtual_stake") or _MIN_STAKE) for t in closed]
        total_stake = sum(closed_stakes)
        total_pnl = sum(closed_pnl)
        roi_total = round(total_pnl / total_stake, 4) if total_stake > 0 else 0.0

        # ROI por source
        def _roi_for(source: str):
            src_trades = [t for t in closed if t.get("source") == source]
            s_pnl = sum(float(t.get("pnl_virtual") or 0) for t in src_trades)
            s_stake = sum(float(t.get("virtual_stake") or _MIN_STAKE) for t in src_trades)
            s_wins = [t for t in src_trades if t.get("result") == "win"]
            return {
                "roi": round(s_pnl / s_stake, 4) if s_stake > 0 else 0.0,
                "win_rate": round(len(s_wins) / len(src_trades), 4) if src_trades else 0.0,
                "n": len(src_trades),
                "pnl": round(s_pnl, 4),
                "stake": round(s_stake, 4),
                "wins": len(s_wins),
            }

        # ROI "emitido real": todas las alertas enviadas (alerts_sent), 1u por alerta.
        # El ledger crudo (_roi_for) mezcla señales legacy nunca alertadas.
        _emitted = poly_alerted_metrics(alerts=poly_alerts)

        # Win rate
        win_rate = round(len(wins) / len(closed), 4) if closed else 0.0

        # Avg edge y odds
        all_edges = [float(t.get("edge") or 0) for t in trades]
        all_odds = [float(t.get("odds") or 0) for t in trades]
        avg_edge = round(mean(all_edges), 4) if all_edges else 0.0
        avg_odds = round(mean(all_odds), 4) if all_odds else 0.0

        # Bankroll actual
        pnl_all = [float(t.get("pnl_virtual") or 0) for t in trades if t.get("pnl_virtual") is not None]
        current_bankroll = round(_INITIAL_BANKROLL + sum(pnl_all), 4)

        # Last 20 win rate
        _epoch0 = datetime.min.replace(tzinfo=timezone.utc)
        closed_sorted = sorted(
            closed,
            key=lambda t: _as_utc_dt(t.get("closed_at")) or _epoch0,
        )
        last_20 = closed_sorted[-20:] if len(closed_sorted) >= 20 else closed_sorted
        last_20_wins = [t for t in last_20 if t.get("result") == "win"]
        last_20_win_rate = round(len(last_20_wins) / len(last_20), 4) if last_20 else 0.0

        # Sharpe
        if len(closed_pnl) >= 3:
            try:
                sharpe = round(mean(closed_pnl) / stdev(closed_pnl), 4)
            except Exception:
                sharpe = 0.0
        else:
            sharpe = 0.0

        # Best/worst trade
        best_trade = max(closed_pnl) if closed_pnl else 0.0
        worst_trade = min(closed_pnl) if closed_pnl else 0.0

        # Racha actual
        streak = 0
        if closed_sorted:
            last_result = closed_sorted[-1].get("result")
            for t in reversed(closed_sorted):
                if t.get("result") == last_result:
                    streak += 1
                else:
                    break
            if last_result == "loss":
                streak = -streak

        # By source
        by_source = {
            "sports": _roi_for("sports"),
            "polymarket": _roi_for("polymarket"),
            "polymarket_alerted": _emitted,
            # seguidor de precios: entra en el saldo pero no en Sports ni en Polymarket
            "polymarket_movement": _roi_for("polymarket_movement"),
        }

        # By category
        by_category: dict = {}
        for t in closed:
            cat = t.get("category") or "other"
            if cat not in by_category:
                by_category[cat] = {"pnl": 0.0, "stake": 0.0, "wins": 0, "n": 0}
            by_category[cat]["pnl"] += float(t.get("pnl_virtual") or 0)
            by_category[cat]["stake"] += float(t.get("virtual_stake") or _MIN_STAKE)
            by_category[cat]["n"] += 1
            if t.get("result") == "win":
                by_category[cat]["wins"] += 1
        by_category_out = {}
        for cat, d in by_category.items():
            by_category_out[cat] = {
                "roi": round(d["pnl"] / d["stake"], 4) if d["stake"] > 0 else 0.0,
                "win_rate": round(d["wins"] / d["n"], 4) if d["n"] > 0 else 0.0,
                "n": d["n"],
            }

        # Last 20 roi
        last_20_pnl = sum(float(t.get("pnl_virtual") or 0) for t in last_20)
        last_20_stake = sum(float(t.get("virtual_stake") or _MIN_STAKE) for t in last_20)
        roi_last20 = round(last_20_pnl / last_20_stake, 4) if last_20_stake > 0 else 0.0

        ready_for_real = (
            roi_last20 > 0.10
            and last_20_win_rate > 0.55
            and len(closed) >= 20
        )

        # CLV metrics
        clv_values = [float(t["clv"]) for t in trades if t.get("clv") is not None]
        avg_clv = round(mean(clv_values), 4) if clv_values else 0.0
        clv_positive_rate = (
            round(sum(1 for v in clv_values if v > 0) / len(clv_values), 4)
            if clv_values else 0.0
        )
        clv_edge_confirmed = avg_clv > 0.03

        return {
            "total_trades": len(trades),
            "closed_trades": len(closed),
            "pending_trades": len(pending),
            "wins": len(wins),
            "losses": len(closed) - len(wins),
            "win_rate": win_rate,
            "roi_total": roi_total,
            "roi_sports": by_source["sports"]["roi"],
            "roi_poly": by_source["polymarket"]["roi"],
            # Desglose por subsistema (sports vs polymarket) para reportes
            "win_rate_sports": by_source["sports"]["win_rate"],
            "win_rate_poly": by_source["polymarket"]["win_rate"],
            "n_sports": by_source["sports"]["n"],
            "n_poly": by_source["polymarket"]["n"],
            "pnl_sports": by_source["sports"]["pnl"],
            "pnl_poly": by_source["polymarket"]["pnl"],
            # Polymarket "emitido real" — alerts_sent graduado, 1u por alerta (pnl en u).
            # roi_poly arriba es el LEDGER CRUDO (incluye no-alertadas contaminantes).
            "roi_poly_alerted": by_source["polymarket_alerted"]["roi"],
            "win_rate_poly_alerted": by_source["polymarket_alerted"]["win_rate"],
            "n_poly_alerted": by_source["polymarket_alerted"]["n"],
            "pnl_poly_alerted": by_source["polymarket_alerted"]["pnl"],
            "pending_poly_alerted": by_source["polymarket_alerted"]["pending"],
            "markets_poly_alerted": by_source["polymarket_alerted"].get("markets", 0),
            "pnl_poly_movement": by_source["polymarket_movement"]["pnl"],
            "n_poly_movement": by_source["polymarket_movement"]["n"],
            "roi_last20": roi_last20,
            "last_20_win_rate": last_20_win_rate,
            "avg_edge": avg_edge,
            "avg_odds": avg_odds,
            "current_bankroll": current_bankroll,
            "sharpe": sharpe,
            "best_trade": best_trade,
            "worst_trade": worst_trade,
            "streak": streak,
            "by_source": by_source,
            "by_category": by_category_out,
            "ready_for_real": ready_for_real,
            "avg_clv": avg_clv,
            "clv_positive_rate": clv_positive_rate,
            "clv_edge_confirmed": clv_edge_confirmed,
        }
    except Exception as e:
        logger.error("shadow: error en calculate_metrics: %s", e)
        return {
            "total_trades": 0,
            "closed_trades": 0,
            "pending_trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate": 0.0,
            "roi_total": 0.0,
            "roi_sports": 0.0,
            "roi_poly": 0.0,
            "win_rate_sports": 0.0,
            "win_rate_poly": 0.0,
            "n_sports": 0,
            "n_poly": 0,
            "pnl_sports": 0.0,
            "pnl_poly": 0.0,
            "roi_last20": 0.0,
            "last_20_win_rate": 0.0,
            "avg_edge": 0.0,
            "avg_odds": 0.0,
            "current_bankroll": _INITIAL_BANKROLL,
            "sharpe": 0.0,
            "best_trade": 0.0,
            "worst_trade": 0.0,
            "streak": 0,
            "by_source": {},
            "by_category": {},
            "ready_for_real": False,
            "avg_clv": 0.0,
            "clv_positive_rate": 0.0,
            "clv_edge_confirmed": False,
        }
