"""El 1X2 en sombra (alerts_sent type=sports_shadow) se gradúa y se mide al cierre igual que
lo enviado: ambas pasadas leen los dos tipos, con UNA sola lectura de alerts_sent recientes
(learner/sent_alerts_reader.py, 11-dic)."""
import asyncio
from datetime import datetime, timedelta, timezone

import learner.closing_clv as cc
import learner.learning_engine as le
import learner.sent_alerts_reader as sar


def test_lectura_por_las_copias_recientes_y_con_los_dos_tipos(monkeypatch):
    """28-dic: el lector va por la copia incremental de cada tipo (shared/report_docs_cache) y filtra
    sent_at en Python; ordenado por sent_at; la segunda llamada sale de memoria."""
    import shared.report_docs_cache as rdc
    now = datetime(2026, 12, 11, tzinfo=timezone.utc)
    old = now - timedelta(days=sar.LOOKBACK_DAYS + 1)
    copies = {
        "sports_sent": {"a": {"type": "sports_sent", "sent_at": now - timedelta(days=3)},
                        "d": {"type": "sports_sent", "sent_at": now - timedelta(days=1)},
                        "viejo": {"type": "sports_sent", "sent_at": old},
                        "sin_fecha": {"type": "sports_sent"}},
        "sports_shadow": {"c": {"type": "sports_shadow", "sent_at": now - timedelta(days=2)}},
    }
    calls = []
    monkeypatch.setattr(rdc, "alerts_of_type", lambda t: calls.append(t) or dict(copies.get(t, {})))
    sar.clear_cache()
    out = sar.recent_sports_alerts(now)
    assert [i for i, _ in out] == ["a", "c", "d"]
    assert sorted(calls) == ["sports_sent", "sports_shadow"]
    assert sar.recent_sports_alerts(now) == out and len(calls) == 2      # segunda llamada: de memoria
    sar.clear_cache()


def test_graduacion_y_cierre_comparten_la_lectura(monkeypatch):
    calls = []
    monkeypatch.setattr(sar, "recent_sports_alerts", lambda now=None, days=None: calls.append(1) or [])
    asyncio.run(le.grade_sent_alerts())
    asyncio.run(cc.run_closing_clv(dry_run=True))
    assert len(calls) == 2                       # las dos pasan por el lector (que guarda en memoria)
