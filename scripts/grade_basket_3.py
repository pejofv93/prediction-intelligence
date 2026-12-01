"""
Escribe result/correct en los 3 sports_sent de baloncesto ya jugados.
Busca por home_team+away_team+match_date para encontrar el doc id real.
Solo lectura primero (DRY_RUN=True); cambia a False para escribir.
"""
from __future__ import annotations
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from datetime import datetime, timezone
from shared.firestore_client import col, iter_all

DRY_RUN = os.environ.get("DRY_RUN", "true").lower() != "false"

TARGETS = [
    # (match_date, home_norm, away_norm, selection_norm, result, correct)
    ("2026-11-29", "new york knicks", "atlanta hawks",          "atlanta hawks",          "win",  True),
    ("2026-11-29", "portland trail",  "new orleans pelicans",   "portland trail blazers", "win",  True),
    ("2026-11-30", "sacramento kings","minnesota timberwolv",   "sacramento kings",       "loss", False),
]

def _norm(s: str) -> str:
    return str(s or "").lower().strip()


def main():
    mode = "DRY-RUN" if DRY_RUN else "ESCRIBIR"
    print(f"{'='*60}")
    print(f"Graduar 3 sports_sent baloncesto — modo {mode}")
    print(f"{'='*60}\n")

    # Leer todos los sports_sent sin graduar recientes
    candidates: list[tuple[str, dict]] = []
    for d in iter_all("alerts_sent", where=("type", "==", "sports_sent")):
        p = d.to_dict() if hasattr(d, "to_dict") else d
        md = str(p.get("match_date") or "")[:10]
        if md not in ("2026-11-29", "2026-11-30"):
            continue
        result = p.get("result")
        if result in ("win", "loss"):
            continue  # ya graduado
        candidates.append((d.id if hasattr(d, "id") else d.get("_id", "?"), p))

    print(f"Candidatos sin graduar en 29-30 nov: {len(candidates)}")

    matched = []
    for doc_id, p in candidates:
        hm  = _norm(p.get("home_team") or "")
        aw  = _norm(p.get("away_team") or "")
        sel = _norm(p.get("selection") or p.get("team_to_back") or "")
        md  = str(p.get("match_date") or "")[:10]

        for t_md, t_hm, t_aw, t_sel, t_res, t_cor in TARGETS:
            if (md == t_md
                    and (t_hm in hm or t_hm in aw)
                    and (t_aw in hm or t_aw in aw)
                    and t_sel in sel):
                matched.append((doc_id, p, t_res, t_cor))
                break

    print(f"Documentos que coinciden con los 3 targets: {len(matched)}\n")
    for doc_id, p, res, cor in matched:
        hm  = p.get("home_team") or "?"
        aw  = p.get("away_team") or "?"
        sel = p.get("selection") or "?"
        md  = p.get("match_date") or "?"
        print(f"  doc_id : {doc_id}")
        print(f"  partido: {hm} vs {aw}  ({md})")
        print(f"  sel    : {sel}")
        print(f"  → result={res!r}  correct={cor}")
        if not DRY_RUN:
            col("alerts_sent").document(doc_id).update({"result": res, "correct": cor})
            print(f"  ✓ ESCRITO")
        else:
            print(f"  (DRY-RUN — no escrito)")
        print()

    if len(matched) != 3:
        missing = 3 - len(matched)
        print(f"⚠️  {missing} target(s) no encontrados. Candidatos disponibles:")
        for doc_id, p in candidates:
            print(f"  {p.get('match_date')[:10]}  {p.get('home_team')} vs {p.get('away_team')}  sel={p.get('selection')}")

    print(f"{'='*60}")
    print(f"FIN — modo {mode}")


if __name__ == "__main__":
    main()
