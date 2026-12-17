"""Lectura por temporada (11-dic, Firestore a cuota gratis): filtro season «in» en la consulta y, si
Firestore la rechaza, lectura como antes. Sin Firestore: iter_all y col de mentira."""
import shared.firestore_client as fc
from analyzers import match_preview_store as st
from analyzers import match_preview_uefa_live as ul


class _Snap:
    def __init__(self, d):
        self._d = d

    def to_dict(self):
        return self._d


def test_season_values_texto_y_numero():
    assert st.season_values({"2526", "2627"}) == ["2526", 2526, "2627", 2627]
    assert st.season_values([2025]) == ["2025", 2025]


def test_read_seasons_filtra_en_la_consulta(monkeypatch):
    calls = []

    def fake(name, where=None, **kw):
        calls.append((name, where))
        return iter([_Snap({"season": "2526"})])
    monkeypatch.setattr(fc, "iter_all", fake)
    out = st.read_seasons("hl_match_players", ("div", "==", "E0"), ["2526", 2526])
    assert out == [{"season": "2526"}]
    assert calls == [("hl_match_players", [("div", "==", "E0"), ("season", "in", ["2526", 2526])])]


def test_read_seasons_si_firestore_la_rechaza_lee_como_antes(monkeypatch):
    calls = []

    def fake(name, where=None, **kw):
        calls.append(where)
        if isinstance(where, list):
            raise RuntimeError("FailedPrecondition")
        return iter([_Snap({"season": "2324"}), _Snap({"season": "2526"})])
    monkeypatch.setattr(fc, "iter_all", fake)
    out = st.read_seasons("hl_team_stats", ("group", "==", "uefa"), [2025])
    assert len(out) == 2 and calls[-1] == ("group", "==", "uefa")


def test_uefa_lee_solo_sus_temporadas(monkeypatch):
    """Desde el 17-dic por la copia incremental (match_preview_docs_cache) con el mismo filtro."""
    from analyzers import match_preview_docs_cache as dc
    seen = []

    def fake_load(src, now, save=False, io=None):
        seen.append((src.coll, src.where, save))
        return {"1": {"date": "2025-10-01"}, "2": {"date": "2023-10-01"}, "3": {"date": None}}, {}
    monkeypatch.setattr(dc, "load", fake_load)
    assert ul.hl_start_years({"2526", "2425"}) == [2024, 2025]
    docs = ul._read_uefa_docs({"2526", "2425"})
    assert docs == [{"date": "2025-10-01"}]                              # el filtro por fecha sigue
    assert seen == [("hl_team_stats", [("group", "==", "uefa"), ("season", "in", ["2024", 2024, "2025", 2025])],
                     False)]


def test_iter_all_acepta_varios_filtros(monkeypatch):
    applied = []

    class Q:
        def where(self, filter=None):
            applied.append((filter.field_path, filter.op_string, filter.value))
            return self

        def order_by(self, *a, **k):
            return self

        def limit(self, n):
            return self

        def stream(self):
            return iter([])
    monkeypatch.setattr(fc, "col", lambda name: Q())
    assert list(fc.iter_all("x", where=[("a", "==", 1), ("b", "in", [2, 3])])) == []
    assert applied == [("a", "==", 1), ("b", "in", [2, 3])]
    applied.clear()
    list(fc.iter_all("x", where=("a", "==", 1)))
    assert applied == [("a", "==", 1)]


def test_fichas_femeninas_leen_solo_temporada_actual_y_anterior(monkeypatch):
    import analyzers.match_preview_store as st
    import analyzers.match_preview_women_store as ws
    calls = []
    monkeypatch.setattr(st, "read_seasons", lambda coll, base, seasons: calls.append((coll, base, seasons)) or [])
    assert ws.read_women_docs([2025, 2026]) == []
    assert calls == [("hl_team_stats", ("group", "==", "women"), ["2025", 2025, "2026", 2026])]


def test_copas_leen_hl_matches_desde_la_temporada_anterior(monkeypatch):
    from datetime import datetime, timezone
    import shared.firestore_client as fc
    import analyzers.match_preview_cups_live as cl
    assert cl.hl_matches_since(datetime(2026, 12, 13, tzinfo=timezone.utc)) == "2025-07-01"
    assert cl.hl_matches_since(datetime(2027, 3, 1, tzinfo=timezone.utc)) == "2025-07-01"
    assert cl.hl_matches_since(datetime(2027, 8, 1, tzinfo=timezone.utc)) == "2026-07-01"
    seen = []

    class Snap:
        def to_dict(self):
            return {"date": "2026-01-01"}

    class Q:
        def where(self, filter=None):
            seen.append((filter.field_path, filter.op_string, filter.value))
            return self

        def stream(self):
            return iter([Snap()])
    monkeypatch.setattr(fc, "col", lambda name: Q())
    assert cl._read_hl_matches(datetime(2026, 12, 13, tzinfo=timezone.utc)) == [{"date": "2026-01-01"}]
    assert seen == [("date", ">=", "2025-07-01")]
