"""SOLO LECTURA. Nombres de equipo (y su id de Highlightly) de los partidos de una liga y un día en
hl_match_players (consulta div == DIV y date == FECHA: una lectura por partido de ese día). Los
nombres van a OUT_FILE (el workflow lo cifra); al log público, solo el número de partidos.
"""
import os
import re
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from google.cloud.firestore_v1.base_query import FieldFilter  # noqa: E402

from shared.firestore_client import col  # noqa: E402


def main() -> int:
    div, day = os.environ.get("DIV", ""), os.environ.get("FECHA", "")
    if not (re.match(r"^[A-Z0-9]{2,4}$", div) and re.match(r"^\d{4}-\d{2}-\d{2}$", day)):
        print("DIV/FECHA inválidos")
        return 1
    q = col("hl_match_players").where(filter=FieldFilter("div", "==", div)) \
        .where(filter=FieldFilter("date", "==", day))
    lines, n = [], 0
    for s in q.stream():
        n += 1
        d = s.to_dict() or {}
        h, a = d.get("home") or {}, d.get("away") or {}
        lines.append(f"   {s.id}: {h.get('team')} ({h.get('team_id')}) vs {a.get('team')} ({a.get('team_id')}) · "
                     f"jugadores {len(h.get('players') or [])}/{len(a.get('players') or [])} · season {d.get('season')}")
    out = os.environ.get("OUT_FILE")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"\n== hl_match_players {div} {day}: {n} partidos\n" + "\n".join(lines) + "\n")
    print(f"hl_match_players {div} {day}: {n} partidos")
    for season in ("2627", "2526", "2425"):
        for v in (season, int(season)):
            c = int(col("hl_match_players").where(filter=FieldFilter("div", "==", div))
                    .where(filter=FieldFilter("season", "==", v)).count().get()[0][0].value)
            print(f"hl_match_players {div} season={v!r}: {c} partidos")
    return 0


if __name__ == "__main__":
    sys.exit(main())
