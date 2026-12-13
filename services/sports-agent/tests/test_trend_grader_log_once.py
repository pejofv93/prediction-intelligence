"""run_trend_grader lee trend_accuracy_log una vez y lo pasa a calibración, promociones y resúmenes
(13-dic, cuota gratis de Firestore)."""
import asyncio


def test_grader_reparte_el_log_leido_una_vez(monkeypatch):
    import analyzers.trend_grader as tg
    import analyzers.trend_calibration as tc
    import analyzers.trend_variants as tv
    import analyzers.trend_daily as td
    import analyzers.trend_weekly as tw

    rows = [{"market": "x"}]
    reads = []
    monkeypatch.setattr(tg, "_read_accuracy_log", lambda: reads.append(1) or rows)

    async def none():
        return {}
    monkeypatch.setattr(tg, "grade_series_signals", none)
    monkeypatch.setattr(tg, "grade_rolling_signals", none)
    seen = {}

    def rec(name):
        async def f(*a, **k):
            seen[name] = k.get("log_rows")
            return {}
        return f
    monkeypatch.setattr(tc, "run_trend_calibration", rec("cal"))
    monkeypatch.setattr(tv, "evaluate_promotions", rec("prom"))
    monkeypatch.setattr(td, "run_trend_daily_summary", rec("daily"))
    monkeypatch.setattr(tw, "run_trend_weekly_summary", rec("weekly"))

    asyncio.run(tg.run_trend_grader())
    assert reads == [1]
    assert all(seen[k] is rows for k in ("cal", "prom", "daily", "weekly"))



def test_puntuaciones_solo_de_las_filas_que_no_la_traen(monkeypatch):
    import shared.firestore_client as fc
    import analyzers.trend_weekly as tw

    rows = [{"signal_id": "a", "fixture_total_score": 6.0}, {"signal_id": "b"}, {"signal_id": "c"},
            {"signal_id": "b"}, {}]
    assert tw.missing_score_ids(rows) == ["b", "c"]

    class Snap:
        def __init__(self, i, v):
            self.id, self.v, self.exists = i, v, v is not None

        def to_dict(self):
            return {"fixture_total_score": self.v}

    class Ref:
        def __init__(self, i):
            self.id = i

    class Col:
        def document(self, i):
            return Ref(i)

    asked = []

    class Client:
        def get_all(self, refs, field_paths=None):
            asked.extend(r.id for r in refs)
            return [Snap(r.id, {"b": 7.5}.get(r.id)) for r in refs]

    monkeypatch.setattr(fc, "col", lambda name: Col())
    monkeypatch.setattr(fc, "get_client", lambda: Client())
    assert tw.read_fixture_scores(rows) == {"b": 7.5}
    assert asked == ["b", "c"]
