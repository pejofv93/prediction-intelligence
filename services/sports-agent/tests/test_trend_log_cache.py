"""trend-grade: trend_accuracy_log por la copia incremental de match_preview_docs_cache (17-dic, cuota
gratis de Firestore). Sin red ni Firestore: io de mentira."""
from datetime import datetime, timedelta, timezone

import pytest

from analyzers import match_preview_docs_cache as dc
from analyzers import trend_grader as tg
from tests.test_docs_cache import FakeIO

_REAL_IO = dc.FirestoreIO          # conftest lo sustituye en cada test por una copia vacía


def _row(i, stamp=None):
    d = {"signal_id": f"s{i:05d}", "pattern_type": "series", "market": "btts", "rule_id": "btts.v1",
         "shadow": i % 5 == 0, "team": f"Equipo {i % 40}", "league": "SP1", "match_id": f"m{i}",
         "sample_size": 10, "rate_or_ratio": 0.7, "model_prob": None, "fixture_total_score": 61.5,
         "generated_at": "2026-12-01T07:30:00+00:00", "result": "hit" if i % 3 else "miss",
         "graded_at": f"2026-12-{i % 16 + 1:02d}T06:20:00.123456+00:00", "grade_source": "match_results"}
    if stamp:
        d[dc.STAMP] = stamp
    return d


def test_lectura_completa_y_despues_solo_lo_nuevo(monkeypatch):
    io = FakeIO({f"s{i:05d}": _row(i) for i in range(300)})
    monkeypatch.setattr(dc, "FirestoreIO", lambda: io)
    first = tg._read_accuracy_log()
    assert len(first) == 300 and io.reads["full"] == 300 and io.puts == 1
    # Igual que la lectura de antes en los campos que usan calibración, promociones y resúmenes
    assert first == [{k: v for k, v in _row(i).items() if k in tg.LOG_FIELDS} for i in range(300)]
    assert "grade_source" not in first[0] and "team" not in first[0]
    io.reset()
    io.coll["s99999"] = _row(99999, stamp=dc.stamp_now())
    nxt = tg._read_accuracy_log()
    assert len(nxt) == 301 and io.reads["full"] == 0 and io.total() == 4   # estado, trozo, nueva, recuento
    assert nxt[-1]["signal_id"] == "s99999" and dc.STAMP not in nxt[-1]


def test_fechas_no_texto_salen_como_texto():
    dt = datetime(2026, 12, 1, 7, 30, tzinfo=timezone.utc)
    row = tg._project_log({**_row(1), "generated_at": dt, dc.STAMP: "x", "duplicate_of": "s2"})
    assert row["generated_at"] == str(dt) and dc.STAMP not in row
    assert str(row["generated_at"])[:10] == str(dt)[:10]                  # como lo compara trend_variants
    assert row["duplicate_of"] == "s2"


def test_campos_usados_por_los_resumenes_estan_en_la_copia():
    """Cada r.get("campo") / r["campo"] de las filas del log en los cuatro lectores está en LOG_FIELDS."""
    import re
    from pathlib import Path
    base = Path(tg.__file__).parent
    used = set()
    for name in ("trend_calibration.py", "trend_variants.py", "trend_daily.py", "trend_weekly.py"):
        txt = (base / name).read_text(encoding="utf-8")
        used |= set(re.findall(r"\b(?:r|row)\.get\(\"([a-z_]+)\"", txt))
        used |= set(re.findall(r"\b(?:r|row)\[\"([a-z_]+)\"\]", txt))
    assert used <= set(tg.LOG_FIELDS), used - set(tg.LOG_FIELDS)


def test_clave_de_las_fuentes_del_17_dic_sin_cambios():
    src = dc.Source("x", "hl_team_stats", [("group", "==", "uefa")], dc.project_fields(("a",)))
    assert src.key == '[1, "hl_team_stats", [["group", "==", "uefa"]]]'
    assert tg.accuracy_log_source().key != dc.Source(tg._LOG, tg._LOG, [], tg._project_log).key


def test_fallo_de_lectura_devuelve_none(monkeypatch):
    class Mal(FakeIO):
        def full_read(self, src):
            raise RuntimeError("504")
            yield
    io = Mal({})
    monkeypatch.setattr(dc, "FirestoreIO", lambda: io)
    assert tg._read_accuracy_log() is None


def test_sin_filtro_el_error_de_lectura_sube(monkeypatch):
    import shared.firestore_client as fc

    def boom(*a, **k):
        raise RuntimeError("504")
        yield
    monkeypatch.setattr(fc, "iter_all", boom)
    with pytest.raises(RuntimeError):
        list(_REAL_IO().full_read(tg.accuracy_log_source()))


def test_graduacion_marca_loaded_at(monkeypatch):
    import shared.firestore_client as fc
    written = {}

    class Ref:
        def __init__(self, coll, doc_id):
            self.key = (coll, doc_id)

        def update(self, doc):
            written[self.key] = doc

        def set(self, doc):
            written[self.key] = doc

    class Coll:
        def __init__(self, name):
            self.name = name

        def document(self, doc_id):
            return Ref(self.name, doc_id)

    monkeypatch.setattr(fc, "col", Coll)
    tg._write_grade("s1", _row(1), "hit", "match_results")
    log = written[("trend_accuracy_log", "s1")]
    assert log["result"] == "hit" and log[dc.STAMP] >= "2026-01-01T00:00:00Z"
    assert dc.STAMP not in written[("trend_signals", "s1")]


def test_recarga_semanal_propia():
    assert dc.FULL_EVERY <= dc.full_every(tg._LOG) < dc.FULL_EVERY + timedelta(hours=96)
