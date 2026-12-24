"""poly_archive_export por partes: recorte al tope sin partir un timestamp y corte fijo."""
import datetime as dt
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "ops"))
import poly_archive_export as pae  # noqa: E402

T = [dt.datetime(2026, 10, 1, h, tzinfo=dt.timezone.utc) for h in range(5)]


def test_menos_que_el_tope_termina():
    rows = [("a", {}, T[0]), ("b", {}, T[1])]
    assert pae.cut_at_tope(rows, 3) == (rows, True)


def test_tope_quita_el_ultimo_grupo_de_timestamp():
    rows = [("a", {}, T[0]), ("b", {}, T[1]), ("c", {}, T[2]), ("d", {}, T[2])]
    out, done = pae.cut_at_tope(rows, 4)
    assert [r[0] for r in out] == ["a", "b"] and done is False
    # El cursor es el último timestamp que queda: la parte siguiente pide timestamp > T[1] y entra T[2].
    assert out[-1][2] == T[1]


def test_tope_todo_un_mismo_timestamp_falla():
    rows = [(str(i), {}, T[0]) for i in range(3)]
    with pytest.raises(ValueError):
        pae.cut_at_tope(rows, 3)


def test_corte_fijo_y_nunca_reciente():
    now = dt.datetime(2026, 12, 24, 16, tzinfo=dt.timezone.utc)
    assert pae.parse_cutoff("2026-11-24", now) == dt.datetime(2026, 11, 24, tzinfo=dt.timezone.utc)
    with pytest.raises(ValueError):
        pae.parse_cutoff("2026-12-01", now)
