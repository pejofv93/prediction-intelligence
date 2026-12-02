"""
Diagnóstico: señales sports_sent de fútbol sin graduar porque su match_id no
existe en match_results pero SÍ existe un resultado para ese partido por
equipos+fecha (problema cross-source: CL_SF_* vs football-data numeric IDs).

Solo lectura. Para cada sent_* result=None sport=football:
1. Busca el resultado por match_id en match_results.
2. Si no existe, busca por home_team+away_team+match_date en match_results.
3. Clasifica como: graduable_por_equipos | sin_resultado | demasiado_antiguo.
"""
from __future__ import annotations
import os, sys, re
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "services", "sports-agent"))

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from shared.firestore_client import col, iter_all
from google.cloud.firestore_v1.base_query import FieldFilter

SEP = "=" * 72
NOW = datetime.now(timezone.utc)
MAX_AGE = timedelta(days=30)
GRADE_DELAY = timedelta(hours=2)   # tiempo mínimo tras el partido para graduar


def _dt(val) -> datetime | None:
    if not val:
        return None
    try:
        s = str(val).replace("Z", "+00:00").replace(" ", "T")[:19]
        d = datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _names_match(a: str, b: str) -> bool:
    na, nb = _slugify(a), _slugify(b)
    return bool(na and nb) and (na == nb or na in nb or nb in na)


def _lookup_by_teams(home: str, away: str, day: str) -> dict | None:
    """Busca en match_results por equipos + fecha (±1 día)."""
    if not home or not away or not day or len(day) < 10:
        return None
    try:
        from datetime import date
        day_dt = datetime.fromisoformat(day[:10]).date()
        day_before = str(day_dt - timedelta(days=1))
        day_after  = str(day_dt + timedelta(days=1)) + "Z"
        candidates = list(
            col("match_results")
            .where(filter=FieldFilter("match_date", ">=", day_before))
            .where(filter=FieldFilter("match_date", "<=", day_after))
            .stream()
        )
        for snap in candidates:
            d = snap.to_dict() or {}
            if _names_match(d.get("home_team", ""), home) and _names_match(d.get("away_team", ""), away):
                return {**d, "_doc_id": snap.id}
    except Exception as e:
        print(f"    [lookup_by_teams error: {e}]")
    return None


def main() -> None:
    print(SEP)
    print("DIAGNÓSTICO: sports_sent fútbol sin graduar (cross-source match_id)")
    print(f"Ahora: {NOW.strftime('%Y-%m-%d %H:%M UTC')}")
    print(SEP)

    # Cargar índice de match_results (match_id → exists) para lookup rápido
    mr_ids: set[str] = set()
    for d in iter_all("match_results"):
        mr_ids.add(d.id if hasattr(d, "id") else (d.to_dict() or {}).get("match_id", ""))

    total_sent = 0
    ungraded_football = []
    for doc in iter_all("alerts_sent", where=("type", "in", ["sports_sent", "sports_shadow"])):
        p = doc.to_dict() if hasattr(doc, "to_dict") else doc
        total_sent += 1
        if p.get("result") is not None:
            continue
        sport = str(p.get("sport") or "football").lower()
        if sport not in ("football", "soccer"):
            continue
        md = _dt(p.get("match_date") or "")
        if md is None:
            continue
        if md > NOW - GRADE_DELAY:
            continue   # partido no terminado aún
        doc_id = getattr(doc, "id", p.get("_doc_id", "?"))
        ungraded_football.append({
            "doc_id": doc_id,
            "match_id": str(p.get("match_id") or ""),
            "home": p.get("home_team", ""),
            "away": p.get("away_team", ""),
            "match_date": str(p.get("match_date") or ""),
            "age_days": round((NOW - md).total_seconds() / 86400, 1),
        })

    print(f"\nTotal alerts_sent (sports_sent + shadow): {total_sent}")
    print(f"Fútbol sin graduar con match_date pasada: {len(ungraded_football)}")

    if not ungraded_football:
        print("\nNinguno — no hay señales de fútbol sin graduar.")
        print(SEP)
        return

    # Clasificar
    too_old = []
    no_mid_in_mr = []
    graduable_by_teams = []
    truly_missing = []

    for item in ungraded_football:
        if item["age_days"] > MAX_AGE.days:
            too_old.append(item)
            continue
        mid = item["match_id"]
        if mid in mr_ids:
            # El match_id SÍ existe en match_results (bug diferente: quizás winner=None)
            no_mid_in_mr.append({**item, "_in_mr": True})
            continue
        # match_id NO está en match_results → intentar por equipos
        found = _lookup_by_teams(item["home"], item["away"], item["match_date"])
        if found:
            graduable_by_teams.append({**item, "_result_doc": found["_doc_id"],
                                        "_winner": found.get("winner"),
                                        "_goals": f"{found.get('goals_home')}-{found.get('goals_away')}"})
        else:
            truly_missing.append(item)

    print(f"\n  Demasiado antiguas (>{MAX_AGE.days}d):         {len(too_old)}")
    print(f"  match_id en match_results (otro bug):       {len(no_mid_in_mr)}")
    print(f"  GRADUABLES por equipos+fecha (cross-source): {len(graduable_by_teams)}")
    print(f"  Sin resultado en ninguna fuente:             {len(truly_missing)}")

    if graduable_by_teams:
        print(f"\nGRADUABLES por equipos+fecha (caso CL_SF_* vs football-data):")
        for item in graduable_by_teams:
            print(f"  {item['doc_id']}")
            print(f"    match_id={item['match_id']}  →  result_doc={item['_result_doc']}")
            print(f"    {item['home']} vs {item['away']}  {item['match_date'][:16]}")
            print(f"    winner={item['_winner']}  goles={item['_goals']}")

    if no_mid_in_mr:
        print(f"\nMatch_id EN match_results pero sin graduar (posible winner=None):")
        for item in no_mid_in_mr[:5]:
            print(f"  {item['doc_id']} | {item['match_id']} | {item['age_days']}d")

    if truly_missing:
        print(f"\nSin resultado en ninguna fuente ({len(truly_missing)}):")
        for item in truly_missing[:5]:
            print(f"  {item['doc_id']} | {item['match_id']} | {item['age_days']}d | {item['home']} vs {item['away']}")

    print(f"\n{SEP}")


if __name__ == "__main__":
    main()
