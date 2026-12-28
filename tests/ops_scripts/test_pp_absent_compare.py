"""pp_absent_compare: dos historiales (regla actual / anterior de lado ausente) sobre los mismos
jugadores, con box scores inventados (sin Firestore)."""
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ops"))
sys.path.insert(0, str(ROOT / "services" / "sports-agent"))
sys.path.insert(0, str(ROOT / "services" / "sports-agent" / "tests"))
sys.path.insert(0, str(ROOT))
import pp_absent_compare as pc  # noqa: E402
from test_player_preview import _season_docs  # noqa: E402


def _docs():
    docs = _season_docs("2526", date(2025, 8, 15), seed=4) + _season_docs("2627", date(2026, 8, 15), seed=5)
    return sorted(docs, key=lambda d: (str(d.get("date"))[:10], str(d.get("match_id"))))


def test_sin_ausentes_las_dos_reglas_coinciden(capsys):
    docs = _docs()
    rows = pc.compare(pc.pp.games_from_docs(docs, pc.pp.ALL_STATS), pc.old_rule_games(docs))
    assert rows and all(abs(r[4] - r[5]) < 1e-12 for r in rows)
    pc.report(rows)
    out = capsys.readouterr().out
    assert "shots_player" in out and "(control)" in out and "Jugador " not in out


def test_regla_anterior_cuenta_el_cero_de_un_lado_sin_remates(capsys):
    docs = _docs()
    # Un lado de 2526 sin remates en todo el equipo: la regla actual lo deja fuera del historial, la
    # anterior cuenta sus ceros → P media de remates más baja con la anterior; a puerta no cambia
    # de regla (control).
    for d in docs:
        if str(d.get("season")) == "2526":
            for p in d["teams"][0]["players"]:
                p["shots_total"] = 0
                p["shots_on_target"] = 0
            break
    new = pc.pp.games_from_docs(docs, pc.pp.ALL_STATS)
    old = pc.old_rule_games(docs)
    assert any("shots" in g["home"].get("absent", ()) or "shots" in g["away"].get("absent", ()) for g in new)
    assert not any("shots" in g["home"].get("absent", ()) or "shots" in g["away"].get("absent", ()) for g in old)
    assert pc.pp.side_absent.__name__ == "side_absent"          # la regla real se restaura
    rows = pc.compare(new, old)
    shots = [r for r in rows if r[1] == "shots_player"]
    # en media más baja (por jugador puede subir: los ceros también bajan la media de la liga y lo que
    # concede el rival)
    assert shots and sum(r[5] for r in shots) < sum(r[4] for r in shots)
