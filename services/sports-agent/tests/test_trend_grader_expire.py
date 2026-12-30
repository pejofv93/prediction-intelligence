"""Señales de tendencia que ya no se pueden graduar salen de las pendientes (graded = "caducada") en
vez de releerse en cada pasada (28-dic, cuota gratis de Firestore)."""
import asyncio
from datetime import datetime, timedelta, timezone

import analyzers.trend_grader as tg
import shared.firestore_client as fc

TODAY = datetime.now(timezone.utc).date()
OLD = (TODAY - timedelta(days=tg._GRADE_MAX_AGE_DAYS + 3)).isoformat()
RECENT = (TODAY - timedelta(days=2)).isoformat()


class _Snap:
    def __init__(self, i, d, exists=True):
        self.id, self._d, self.exists = i, d, exists

    def to_dict(self):
        return dict(self._d)


def _fake(monkeypatch, pending):
    updates = {}

    class Doc:
        def __init__(self, coll, i):
            self.coll, self.i = coll, i

        def get(self):
            return _Snap(self.i, {}, exists=False)          # match_results: sin resultado

        def update(self, d):
            updates[(self.coll, self.i)] = d

    class Q:
        def __init__(self, coll):
            self.coll = coll

        def where(self, filter=None):
            return self

        def stream(self):
            return iter(pending)

        def document(self, i):
            return Doc(self.coll, i)

    monkeypatch.setattr(fc, "col", lambda name: Q(name))
    return updates


def test_series_sin_resultado_caduca_solo_pasado_el_plazo(monkeypatch):
    up = _fake(monkeypatch, [_Snap("viejo", {"pattern_type": "series", "match_id": "m1", "match_date": OLD}),
                             _Snap("reciente", {"pattern_type": "model", "match_id": "m2", "match_date": RECENT})])
    out = asyncio.run(tg.grade_series_signals())
    assert out == {"graded": 0, "skipped": 1}
    assert set(up) == {("trend_signals", "viejo")}
    assert up[("trend_signals", "viejo")]["graded"] == "caducada"
    assert up[("trend_signals", "viejo")]["expired_reason"] == "sin_resultado"
    assert "touched_at" in up[("trend_signals", "viejo")]          # la copia incremental la ve


def test_rolling_de_liga_sin_csv_caduca_pasado_el_plazo(monkeypatch):
    up = _fake(monkeypatch, [_Snap("sin_csv_viejo", {"pattern_type": "rolling", "league": "ZZZ", "match_date": OLD}),
                             _Snap("sin_csv_reciente", {"pattern_type": "rolling", "league": "ZZZ", "match_date": RECENT}),
                             _Snap("sin_fecha", {"pattern_type": "rolling", "league": "ZZZ"})])
    out = asyncio.run(tg.grade_rolling_signals())
    assert out["skipped"] == 1
    assert set(up) == {("trend_signals", "sin_csv_viejo")}
    assert up[("trend_signals", "sin_csv_viejo")]["expired_reason"] == "liga_sin_csv"
