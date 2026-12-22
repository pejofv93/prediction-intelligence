"""SOLO LECTURA. Nombres de equipo (y su id de Highlightly) de un documento de hl_league_listing
(<liga>_<temporada>, 1 lectura). Los nombres van a OUT_FILE (el workflow lo cifra); al log público
solo el número de equipos. No escribe nada.
"""
import os
import re
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from shared.firestore_client import col  # noqa: E402


def main() -> int:
    doc_id = os.environ.get("LISTING", "")
    if not re.match(r"^[A-Z0-9]{2,4}_\d{4}$", doc_id):
        print("LISTING inválido (p. ej. SP2_2627)")
        return 1
    snap = col("hl_league_listing").document(doc_id).get()
    d = snap.to_dict() or {} if snap.exists else {}
    teams = {}
    for m in d.get("matches") or []:
        teams[m.get("hi")] = m.get("h")
        teams[m.get("ai")] = m.get("a")
    out = os.environ.get("OUT_FILE")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"\n== hl_league_listing/{doc_id}: {len(teams)} equipos, {len(d.get('matches') or [])} partidos\n")
            for tid, name in sorted(teams.items(), key=lambda kv: str(kv[1])):
                f.write(f"   {tid}: {name}\n")
    print(f"Listado {'encontrado' if snap.exists else 'NO encontrado'}: {len(teams)} equipos")
    return 0


if __name__ == "__main__":
    sys.exit(main())
