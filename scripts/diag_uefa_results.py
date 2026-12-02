"""
Diagnóstico de resultados UEFA (EL/ECL) — solo lectura.

Comprueba:
1. season_id cacheado en Firestore para cada liga UEFA
2. Recuento de match_results por liga y rango de fechas
3. Predicciones EL/ECL sin resultado en match_results (candidatos a no graduadas)
4. Upcoming_matches EL/ECL con match_date en el pasado que no tienen resultado
"""
from __future__ import annotations
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "services", "sports-agent"))

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from shared.firestore_client import col, iter_all
from google.cloud.firestore_v1.base_query import FieldFilter

SEP = "=" * 72
NOW = datetime.now(timezone.utc)
SEASON_START = datetime(2026, 8, 1, tzinfo=timezone.utc)   # inicio temporada 26/27


def _dt(val) -> datetime | None:
    if not val:
        return None
    try:
        s = str(val).replace("Z", "+00:00").replace(" ", "T")[:19]
        d = datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def main() -> None:
    print(SEP)
    print("DIAGNÓSTICO UEFA EL/ECL RESULTADOS — solo lectura")
    print(f"Ahora: {NOW.strftime('%Y-%m-%d %H:%M UTC')}")
    print(SEP)

    # 1. Season IDs cacheados
    print("\n1) Season IDs cacheados (api_meta/uefa_seasons)")
    snap = col("api_meta").document("uefa_seasons").get()
    if snap.exists:
        d = snap.to_dict() or {}
        for lg in ("CL", "EL", "ECL", "NL"):
            entry = d.get(lg) or {}
            sid = entry.get("season_id")
            label = entry.get("label")
            disc = entry.get("discovered_at")
            age_days = round((NOW - _dt(disc)).total_seconds() / 86400, 1) if disc else "?"
            print(f"  {lg}: season_id={sid}  label={label}  discovered_at={str(disc)[:16]}  age={age_days}d")
    else:
        print("  NO EXISTE el doc api_meta/uefa_seasons")

    # 2. match_results por liga y rango de fechas
    print("\n2) match_results por liga (esta temporada: desde 2026-08-01)")
    by_league: dict[str, list] = defaultdict(list)
    for d in iter_all("match_results"):
        md = d.to_dict() if hasattr(d, "to_dict") else d
        lg = md.get("league") or "?"
        mdate = md.get("match_date") or md.get("date") or ""
        dt = _dt(mdate)
        if dt and dt < SEASON_START:
            continue
        by_league[lg].append(md)

    for lg in sorted(by_league):
        docs = by_league[lg]
        dates = sorted(md.get("match_date") or md.get("date") or "" for md in docs)
        dates = [d for d in dates if d]
        rng = f"{dates[0][:10]} – {dates[-1][:10]}" if dates else "?"
        print(f"  {lg}: {len(docs)} resultados  rango={rng}")

    # 3. Predicciones EL/ECL sin resultado en match_results
    print("\n3) Predicciones EL/ECL (esta temporada) sin resultado en match_results")
    el_ecl_results = set()
    for d in by_league.get("EL", []) + by_league.get("ECL", []):
        el_ecl_results.add(str(d.get("match_id") or ""))

    missing_preds = []
    for d in iter_all("predictions"):
        p = d.to_dict() if hasattr(d, "to_dict") else d
        lg = p.get("league") or ""
        if lg not in ("EL", "ECL"):
            continue
        mid = str(p.get("match_id") or "")
        result = p.get("result")
        mdate = p.get("match_date") or p.get("match_start") or ""
        dt = _dt(mdate)
        if dt and dt < SEASON_START:
            continue
        if result is None and mid not in el_ecl_results:
            missing_preds.append({"match_id": mid, "league": lg, "match_date": mdate,
                                   "home": p.get("home_team"), "away": p.get("away_team")})

    print(f"  Predicciones EL/ECL sin resultado: {len(missing_preds)}")
    for p in missing_preds[:10]:
        print(f"    {p['league']} {p['match_id']} {p['match_date'][:16] if p['match_date'] else '?'} "
              f"{p['home']} vs {p['away']}")
    if len(missing_preds) > 10:
        print(f"    ... y {len(missing_preds) - 10} más")

    # 4. upcoming_matches EL/ECL con match_date en el pasado
    print("\n4) upcoming_matches EL/ECL con match_date > 2h en el pasado (candidatos a poda sin resultado)")
    cutoff = NOW - timedelta(hours=2)
    stale_upcoming = []
    for d in col("upcoming_matches").where(
        filter=FieldFilter("source", "==", "allsports_uefa")
    ).stream():
        m = d.to_dict() or {}
        lg = m.get("league") or ""
        if lg not in ("EL", "ECL"):
            continue
        mdate = m.get("match_date") or m.get("date") or ""
        dt = _dt(mdate)
        if dt and dt < cutoff:
            mid = str(m.get("match_id") or "")
            has_result = mid in el_ecl_results
            stale_upcoming.append({
                "match_id": mid, "league": lg, "match_date": mdate,
                "status": m.get("status"), "has_result": has_result,
                "home": m.get("home_team"), "away": m.get("away_team"),
            })

    stale_without_result = [x for x in stale_upcoming if not x["has_result"]]
    print(f"  upcoming_matches EL/ECL con match_date pasada: {len(stale_upcoming)}")
    print(f"  De esos, SIN resultado en match_results: {len(stale_without_result)}")
    for x in stale_without_result[:10]:
        print(f"    {x['league']} {x['match_id']} {x['match_date'][:16]} "
              f"{x['home']} vs {x['away']}  status={x['status']}")
    if len(stale_without_result) > 10:
        print(f"    ... y {len(stale_without_result) - 10} más")

    print(f"\n{SEP}")


if __name__ == "__main__":
    main()
