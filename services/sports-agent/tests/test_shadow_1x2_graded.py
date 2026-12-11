"""El 1X2 en sombra (alerts_sent type=sports_shadow) se gradúa y se mide al cierre igual que
lo enviado: ambas pasadas leen los dos tipos, con UNA sola lectura de alerts_sent recientes
(learner/sent_alerts_reader.py, 11-dic)."""
import asyncio
from datetime import datetime, timedelta, timezone

import learner.closing_clv as cc
import learner.learning_engine as le
import learner.sent_alerts_reader as sar
import shared.firestore_client as fc


class _Snap:
    def __init__(self, i, d):
        self.id, self._d = i, d

    def to_dict(self):
        return self._d


def _fake_col(monkeypatch, docs, page=2):
    """col("alerts_sent") de mentira: guarda los filtros y pagina como Firestore."""
    log = {"filters": [], "orders": [], "queries": 0}

    class Q:
        def __init__(self, after=None):
            self.after = after

        def where(self, filter=None):
            log["filters"].append((filter.field_path, filter.op_string, filter.value))
            return self

        def order_by(self, f):
            log["orders"].append(f)
            return self

        def limit(self, n):
            return self

        def start_after(self, snap):
            return Q(after=snap)

        def stream(self):
            log["queries"] += 1
            start = 0 if self.after is None else docs.index(self.after) + 1
            return iter(docs[start:start + page])

    monkeypatch.setattr(fc, "col", lambda name: Q())
    monkeypatch.setattr(sar, "PAGE", page)
    sar.clear_cache()
    return log


def test_lectura_unica_reciente_y_con_los_dos_tipos(monkeypatch):
    docs = [_Snap("a", {"type": "sports_sent"}), _Snap("b", {"type": "poly"}),
            _Snap("c", {"type": "sports_shadow"}), _Snap("d", {"type": "sports_sent"}), _Snap("e", {"type": "x"})]
    log = _fake_col(monkeypatch, docs)
    now = datetime(2026, 12, 11, tzinfo=timezone.utc)
    out = sar.recent_sports_alerts(now)
    assert [i for i, _ in out] == ["a", "c", "d"]                     # paginado, sin los otros tipos
    assert log["filters"][0] == ("sent_at", ">=", now - timedelta(days=sar.LOOKBACK_DAYS))
    assert set(log["orders"]) == {"sent_at"} and log["queries"] == 3
    assert sar.recent_sports_alerts(now) == out and log["queries"] == 3   # segunda llamada: de memoria
    sar.clear_cache()


def test_graduacion_y_cierre_comparten_la_lectura(monkeypatch):
    calls = []
    monkeypatch.setattr(sar, "recent_sports_alerts", lambda now=None, days=None: calls.append(1) or [])
    asyncio.run(le.grade_sent_alerts())
    asyncio.run(cc.run_closing_clv(dry_run=True))
    assert len(calls) == 2                       # las dos pasan por el lector (que guarda en memoria)
