"""firestore_backup_export: tipos de Firestore marcados y solo colecciones de copia."""
import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "ops"))
import firestore_backup_export as fbe  # noqa: E402


def test_encode_tipos():
    t = dt.datetime(2026, 10, 25, 3, 0, tzinfo=dt.timezone.utc)
    out = fbe.encode({"a": t, "b": [b"\x01", {"c": 1.5}], "d": None})
    assert out == {"a": {"__ts__": "2026-10-25T03:00:00+00:00"}, "b": [{"__bytes__": "AQ=="}, {"c": 1.5}], "d": None}


def test_solo_copias_y_con_prefijo():
    names = ["p_team_stats", "p_team_stats_backup_20261025", "p_predictions_backup_20261030_basket",
             "team_stats_backup_20261025", "p_backup_raro", "p_shadow_trades_backup_2026"]
    assert fbe.backup_collections(names, "p_") == [("p_predictions_backup_20261030_basket",
                                                    "predictions_backup_20261030_basket"),
                                                   ("p_team_stats_backup_20261025", "team_stats_backup_20261025")]
    assert [s for _, s in fbe.backup_collections(["team_stats_backup_20261025", "x"], "")] == \
        ["team_stats_backup_20261025"]
