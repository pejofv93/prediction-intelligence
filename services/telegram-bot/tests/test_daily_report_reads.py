"""22-dic: el informe diario lee alerts_sent (sports_sent y polymarket) UNA vez y pasa los docs.
Comprueba que el resultado es idéntico al de antes (cada función leyendo por su cuenta) y que se
lee cada tipo una sola vez."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import shared.model_health as mh
import shared.shadow_engine as se

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _sports():
    out = []
    for i in range(30):
        out.append({"type": "sports_sent", "sport": ["football", "tennis", "basketball"][i % 3],
                    "correct": [True, False, None][i % 3] if i % 5 else True,
                    "odds": 1.5 + (i % 4) * 0.4, "ev": 0.05 + (i % 3) * 0.05,
                    "intensity": ["fuerte", "detectada", "moderada", None][i % 4],
                    "match_date": (T0 + timedelta(days=i)).isoformat(),
                    "sent_at": T0 + timedelta(days=i)})
    return out


def _poly():
    out = []
    for i in range(40):
        out.append({"type": "polymarket", "status": ["sent", "shadow", "sent"][i % 3],
                    "market_id": f"m{i % 17}", "result": ["win", "loss", None, "loss"][i % 4],
                    "selection": ["BUY_YES", "BUY_NO"][i % 2], "market_price_yes": 0.2 + (i % 6) * 0.1,
                    "resolved_at": T0 + timedelta(hours=7 * i), "alert_key": f"k_{(-1) ** i}"})
    return out


def _trades():
    return [{"source": ["sports", "polymarket", "polymarket_movement"][i % 3],
             "result": ["win", "loss", "pending"][i % 3], "pnl_virtual": (i % 5) - 2.0,
             "virtual_stake": 1 + i % 3, "edge": 0.1, "odds": 2.0, "category": ["a", "b"][i % 2],
             "closed_at": T0 + timedelta(hours=i), "clv": 0.01 * (i % 4)} for i in range(25)]


class _Snap:
    def __init__(self, d):
        self._d = d

    def to_dict(self):
        return dict(self._d)


def _fake_iter_all(calls):
    data = {"sports_sent": _sports(), "polymarket": _poly()}

    def it(coll, where=None, **_):
        assert coll == "alerts_sent"
        calls.append(where[2])
        return [_Snap(d) for d in data[where[2]]]
    return it


def _strip(h):
    return {k: v for k, v in h.items() if k != "checked_at"}


def test_resultado_identico_y_una_lectura_por_tipo():
    calls: list = []
    fake = _fake_iter_all(calls)
    with patch.object(mh, "iter_all", fake), patch.object(se, "iter_all", fake), \
         patch.object(mh, "col", MagicMock()):
        # Antes: cada función lee por su cuenta.
        before_h = mh.check_model_health()
        before_t = mh.sent_tier_stats()
        before_m = se.calculate_metrics(_trades())
        n_before = len(calls)
        calls.clear()
        # Ahora: una lectura por tipo y se pasan los docs.
        sent, poly = mh.sports_sent_docs(), mh.poly_alert_docs()
        after_h = mh.check_model_health(sports_signals=mh._sports_alerted_graded(sent),
                                        poly_signals=mh._poly_alerted_graded(poly))
        after_t = mh.sent_tier_stats(sent)
        after_m = se.calculate_metrics(_trades(), poly_alerts=poly)
    assert _strip(after_h) == _strip(before_h)
    assert after_t == before_t
    assert after_m == before_m
    assert n_before == 4
    assert sorted(calls) == ["polymarket", "sports_sent"]


def test_bg_daily_report_lee_cada_tipo_una_vez():
    """Fase 2: Polymarket, shadow_trades y (28-dic) sports_sent por la copia incremental. El
    resultado (mensaje enviado) es el mismo que leyendo todo como antes."""
    import main
    import shared.report_docs_cache as rdc
    calls: list = []
    fake = _fake_iter_all(calls)
    trades = {f"t{i}": t for i, t in enumerate(_trades())}
    trades[se._RETROACTIVE_DOC] = {"marker": True}

    def fake_load(name, coll, where=None, **_):
        calls.append(f"copia:{name}")
        if coll == "shadow_trades":
            return dict(trades)
        if name == "sports_sent":                     # 28-dic: también por la copia
            return {f"s{i}": d for i, d in enumerate(_sports())}
        return {f"p{i}": d for i, d in enumerate(_poly())}
    sent_msgs: list = []

    async def _send(text, **_):
        sent_msgs.append(text)
    q = MagicMock()
    q.order_by.return_value = q
    q.limit.return_value = q
    q.where.return_value = q
    q.stream.return_value = []
    coll = MagicMock()
    coll.return_value = q
    with patch.object(mh, "iter_all", fake), patch.object(se, "iter_all", fake), \
         patch.object(mh, "col", MagicMock()), \
         patch.object(se, "_iter_all_shadow_trades", lambda: _trades()), \
         patch("shared.firestore_client.col", coll), \
         patch("alert_manager.send_message", AsyncMock(side_effect=_send)):
        # Antes (lectura completa de todo): referencia.
        def no_copy(name, coll, where=None, full=None, **_):
            if full is None:
                raise RuntimeError("sin copia")
            return full()                           # lectura completa del llamador, como antes
        with patch.object(rdc, "load", no_copy):
            asyncio.run(main._bg_daily_report())
        before = list(sent_msgs)
        calls.clear()
        sent_msgs.clear()
        with patch.object(rdc, "load", fake_load):
            asyncio.run(main._bg_daily_report())
    assert sorted(calls) == ["copia:poly_alerts", "copia:shadow_trades", "copia:sports_sent"]
    assert sent_msgs and sent_msgs == before
