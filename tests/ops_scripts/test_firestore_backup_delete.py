"""firestore_backup_delete: no borra nada si algo no coincide con lo exportado."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "ops"))
import firestore_backup_delete as fbd  # noqa: E402


def test_lista_cerrada_de_15_que_suman_lo_exportado():
    assert len(fbd.EXPORTED) == 15 and sum(fbd.EXPORTED.values()) == 23044
    assert all("_backup_" in n for n in fbd.EXPORTED)


def test_coincide_se_puede_borrar():
    assert fbd.check(dict(fbd.EXPORTED), {}) == []


def test_ya_borrada_no_bloquea():
    counts = dict(fbd.EXPORTED, team_stats_backup_20261008=None)
    assert fbd.check(counts, {}) == []


def test_recuento_distinto_o_subcolecciones_bloquean():
    counts = dict(fbd.EXPORTED, team_stats_backup_20261008=3686)
    assert fbd.check(counts, {}) and fbd.check(dict(fbd.EXPORTED), {"team_elo_backup_20260819": 1})
    assert fbd.check(dict(fbd.EXPORTED, team_stats=10), {})
