"""
Diagnóstico de duplicados en alerts_sent (sports_sent).
Solo lectura.

Busca registros con distintos prediction_id pero mismos equipos + fecha + selección
(mismo partido enviado dos veces desde fuentes distintas: football-data y allsports_uefa).

También verifica el caso concreto: sent_CL_SF_16938980_Galatasaray vs sent_575395.
"""
from __future__ import annotations
import os, sys, re
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from collections import defaultdict
from shared.firestore_client import iter_all

SEP = "=" * 72

def _safe_id(key: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", str(key))[:500]


def _day(match_date: str) -> str:
    return str(match_date or "")[:10]


def main() -> None:
    print(SEP)
    print("DIAGNÓSTICO DUPLICADOS sports_sent — solo lectura")
    print(SEP)

    sent: list[dict] = []
    for d in iter_all("alerts_sent", where=("type", "==", "sports_sent")):
        p = d.to_dict() if hasattr(d, "to_dict") else d
        p["_doc_id"] = getattr(d, "id", None) or p.get("_doc_id", "")
        sent.append(p)

    print(f"\nTotal sports_sent: {len(sent)}")

    # Agrupar por (home_team.lower, away_team.lower, match_date[:10], selection.lower, sport)
    groups: dict[tuple, list[dict]] = defaultdict(list)
    no_key = 0
    for p in sent:
        home = str(p.get("home_team") or "").lower().strip()
        away = str(p.get("away_team") or "").lower().strip()
        day  = _day(p.get("match_date") or "")
        sel  = str(p.get("selection") or p.get("team_to_back") or "").lower().strip()
        sport = str(p.get("sport") or "").lower().strip()
        if not home or not away or not day or not sel:
            no_key += 1
            continue
        groups[(home, away, day, sel, sport)].append(p)

    dupes = {k: v for k, v in groups.items() if len(v) > 1}
    print(f"Sin clave completa (home/away/day/sel vacío): {no_key}")
    print(f"Grupos con ≥2 registros (posibles duplicados): {len(dupes)}")

    if dupes:
        print("\nDetalle:")
        for (home, away, day, sel, sport), recs in sorted(dupes.items(), key=lambda x: x[0][2], reverse=True):
            print(f"\n  {sport or '?'} · {home} vs {away} · {day} · sel={sel}")
            for r in recs:
                pid = r.get("prediction_id") or r.get("match_id") or "?"
                doc_id = r.get("_doc_id", "?")
                dup_of = r.get("duplicate_of", "")
                tag = f"  [dup_of={dup_of}]" if dup_of else ""
                print(f"    doc={doc_id}  prediction_id={pid}  result={r.get('result')}{tag}")

    # Caso concreto Galatasaray
    print(f"\n{SEP}")
    print("CASO CONCRETO: sent_CL_SF_16938980_Galatasaray vs sent_575395")
    for doc_id in ("sent_CL_SF_16938980_Galatasaray", "sent_CL_SF_16938980_h2h_Galatasaray",
                   "sent_575395", "sent_575395_Galatasaray", "sent_575395_h2h_Galatasaray"):
        # busca doc con este id
        matches = [p for p in sent if p.get("_doc_id") == doc_id]
        if matches:
            m = matches[0]
            print(f"  {doc_id}: home={m.get('home_team')} away={m.get('away_team')} "
                  f"date={m.get('match_date')} sel={m.get('selection')} "
                  f"result={m.get('result')} dup_of={m.get('duplicate_of')}")
        else:
            print(f"  {doc_id}: NO ENCONTRADO")

    print(f"\n{SEP}")


if __name__ == "__main__":
    main()
