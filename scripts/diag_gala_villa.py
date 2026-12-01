"""
Diagnóstico del sports_sent de Galatasaray vs Aston Villa (EL, 24-nov-2026).
Busca el doc, comprueba su match_id en match_results y en predictions.
"""
from __future__ import annotations
import os, sys, re
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from datetime import datetime, timezone
from shared.firestore_client import iter_all, col
from google.cloud.firestore_v1.base_query import FieldFilter

SEP = "=" * 72

def _ts(val):
    if val is None: return None
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    if isinstance(val, str):
        try: return datetime.fromisoformat(val.replace("Z", "+00:00"))
        except ValueError: return None
    return None

def _norm(s): return re.sub(r"[\s\-_]+", " ", str(s or "").lower().strip())

def main():
    print(SEP)
    print("DIAGNÓSTICO: Galatasaray vs Aston Villa (EL, 24-nov-2026)")
    print(SEP)

    # --- 1. Encontrar el sports_sent ---
    target_home = "galatasaray"
    target_away = "aston villa"
    target_date = "2026-11-24"

    found_sent = []
    for d in iter_all("alerts_sent", where=("type", "in", ["sports_sent", "sports_shadow"])):
        p = d.to_dict() if hasattr(d, "to_dict") else p
        p = d.to_dict() if hasattr(d, "to_dict") else {}
        hm = _norm(p.get("home_team") or "")
        aw = _norm(p.get("away_team") or "")
        md = str(p.get("match_date") or "")[:10]
        if md != target_date:
            continue
        if target_home in hm or target_home in aw or target_away in hm or target_away in aw:
            found_sent.append((d.id if hasattr(d, "id") else "?", p))

    print(f"\n1) alerts_sent que coinciden con Galatasaray/Aston Villa el 24-nov:")
    if not found_sent:
        print("   Ninguno encontrado.")
    else:
        for doc_id, p in found_sent:
            print(f"\n   doc_id      : {doc_id}")
            print(f"   type        : {p.get('type')}")
            print(f"   home_team   : {p.get('home_team')}")
            print(f"   away_team   : {p.get('away_team')}")
            print(f"   league      : {p.get('league')}")
            print(f"   sport       : {p.get('sport')}")
            print(f"   match_id    : {p.get('match_id')}")
            print(f"   market_type : {p.get('market_type')}")
            print(f"   selection   : {p.get('selection')}")
            print(f"   result      : {p.get('result')}")
            print(f"   graded_at   : {p.get('graded_at')}")

    # --- 2. Buscar en match_results para cada match_id encontrado ---
    print(f"\n2) match_results para los match_id encontrados:")
    checked_ids: set[str] = set()
    for _, p in found_sent:
        mid = str(p.get("match_id") or "")
        if not mid or mid in checked_ids:
            continue
        checked_ids.add(mid)
        try:
            doc = col("match_results").document(mid).get()
            if doc.exists:
                mr = doc.to_dict() or {}
                print(f"\n   match_id={mid!r} → EN match_results")
                print(f"     winner      : {mr.get('winner')}")
                print(f"     goals_home  : {mr.get('goals_home')}")
                print(f"     goals_away  : {mr.get('goals_away')}")
                print(f"     status      : {mr.get('status')}")
            else:
                print(f"\n   match_id={mid!r} → NO está en match_results")
        except Exception as e:
            print(f"\n   match_id={mid!r} → ERROR al buscar: {e}")

    # --- 3. Buscar en predictions ---
    print(f"\n3) predictions para Galatasaray vs Aston Villa el 24-nov:")
    try:
        docs = list(
            col("predictions")
            .where(filter=FieldFilter("match_date", "==", target_date))
            .limit(100)
            .stream()
        )
        gala_preds = []
        for doc in docs:
            p = doc.to_dict() or {}
            hm = _norm(p.get("home_team") or "")
            aw = _norm(p.get("away_team") or "")
            if target_home in hm or target_home in aw or target_away in hm or target_away in aw:
                gala_preds.append((doc.id, p))

        if not gala_preds:
            print("   Ninguna prediction encontrada.")
        for doc_id, p in gala_preds:
            print(f"\n   pred_id     : {doc_id}")
            print(f"   match_id    : {p.get('match_id')}")
            print(f"   league      : {p.get('league')}")
            print(f"   result      : {p.get('result')}")
            print(f"   market_type : {p.get('market_type')}")
    except Exception as e:
        print(f"   ERROR: {e}")

    # --- 4. Buscar en match_results por league=EL alrededor de la fecha ---
    print(f"\n4) match_results con league=EL cerca del 24-nov (confirmación de colector):")
    try:
        mr_el = list(
            col("match_results")
            .where(filter=FieldFilter("league", "==", "EL"))
            .limit(20)
            .stream()
        )
        if not mr_el:
            print("   Sin docs de EL en match_results → el colector allsports_uefa no escribió EL.")
        else:
            print(f"   {len(mr_el)} docs EL en match_results:")
            for doc in sorted(mr_el, key=lambda d: str((d.to_dict() or {}).get("match_date", ""))):
                dd = doc.to_dict() or {}
                print(f"     {dd.get('match_date','?')[:10]}  {dd.get('home_team','?')} vs {dd.get('away_team','?')}  → winner={dd.get('winner','?')}  id={doc.id}")
    except Exception as e:
        print(f"   ERROR: {e}")

    print(f"\n{SEP}")

if __name__ == "__main__":
    main()
