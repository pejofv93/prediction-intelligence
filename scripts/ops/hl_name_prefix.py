"""SOLO LECTURA. Los N primeros nombres DISTINTOS de home_team en hl_match_players que empiezan por
PREFIJO (una consulta de rango con limit(1) por nombre: N lecturas), con su liga, temporada y fecha.
Los nombres van a OUT_FILE (el workflow lo cifra); al log público, solo cuántos.
"""
import os
import re
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from google.cloud.firestore_v1.base_query import FieldFilter  # noqa: E402

from shared.firestore_client import col  # noqa: E402


def main() -> int:
    prefix, n = os.environ.get("PREFIJO", ""), int(os.environ.get("N", "3"))
    if not re.match(r"^[A-Za-z][A-Za-z .'-]{1,30}$", prefix) or not 1 <= n <= 5:
        print("PREFIJO/N inválidos")
        return 1
    lines, lo, op = [], prefix, ">="
    for _ in range(n):
        q = (col("hl_match_players").where(filter=FieldFilter("home_team", op, lo))
             .where(filter=FieldFilter("home_team", "<", prefix + "\uf8ff"))
             .order_by("home_team").limit(1))
        snaps = list(q.stream())
        if not snaps:
            break
        d = snaps[0].to_dict() or {}
        teams = [(t.get("side"), t.get("team"), t.get("team_id")) for t in d.get("teams") or []]
        lines.append(f"   {d.get('home_team')!r} · liga {d.get('div')} · temporada {d.get('season')} · "
                     f"fecha {d.get('date')} · teams {teams}")
        lo, op = d.get("home_team"), ">"
    out = os.environ.get("OUT_FILE")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"\n== home_team que empiezan por {prefix!r}\n" + "\n".join(lines) + "\n")
    print(f"Nombres distintos encontrados: {len(lines)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
