"""
Distribución por match_date de los sports_bball huérfanos (sin sports_sent correspondiente).
Responde si hay alguno posterior al 14-nov-2026 (si los hay, el fix f8a7140 no funciona para ellos).
"""
from __future__ import annotations
import os, sys, re
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from datetime import datetime, timezone
from collections import Counter
from shared.firestore_client import iter_all

BASKET_SINCE  = datetime(2026, 10, 22, 0, 0, 0, tzinfo=timezone.utc)
FIX_DATE      = datetime(2026, 11, 14, 0, 0, 0, tzinfo=timezone.utc)
SEP = "=" * 72

def _ts(val):
    if val is None: return None
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    if isinstance(val, str):
        try: return datetime.fromisoformat(val.replace("Z", "+00:00"))
        except ValueError: return None
    return None

def _day(val) -> str:
    ts = _ts(val)
    return str(ts)[:10] if ts else ""

def _norm(s): return re.sub(r"[\s\-_]+", " ", str(s or "").lower().strip())

def main():
    print(SEP)
    print("DISTRIBUCIÓN POR FECHA — sports_bball huérfanos (sin sports_sent correspondiente)")
    print(SEP)

    # Leer sports_bball
    bball = []
    for d in iter_all("alerts_sent", where=("type", "==", "sports_bball")):
        p = d.to_dict() if hasattr(d, "to_dict") else d
        ts = _ts(p.get("sent_at") or p.get("created_at"))
        if ts is None or ts < BASKET_SINCE:
            continue
        bball.append(p)

    # Leer sports_sent basket — índice por (day, side_token)
    sent_index: dict[tuple[str, str], bool] = {}
    sent_by_day: dict[str, list[dict]] = {}
    for d in iter_all("alerts_sent", where=("type", "==", "sports_sent")):
        p = d.to_dict() if hasattr(d, "to_dict") else d
        sport = str(p.get("sport") or "").lower()
        league = str(p.get("league") or "").upper()
        if sport not in ("basketball", "nba", "euroleague", "eurocup", "acb"):
            if not any(x in league for x in ("NBA", "ACB", "BBALL", "BASKET")):
                continue
        ts = _ts(p.get("sent_at") or p.get("created_at"))
        if ts is None or ts < BASKET_SINCE:
            continue
        day = _day(p.get("match_date") or p.get("sent_at"))
        sent_by_day.setdefault(day, []).append(p)
        for field in ("home_team", "away_team", "selection", "team_to_back"):
            val = _norm(p.get(field) or "")
            if val:
                sent_index[(day, val)] = True
                first = val.split()[0] if val.split() else ""
                if first and first != val:
                    sent_index[(day, first)] = True

    def _has_sent(b):
        day  = _day(b.get("match_date") or b.get("sent_at"))
        side = _norm(b.get("side") or "")
        sel  = _norm(b.get("selection") or "")
        if sent_index.get((day, side)) or sent_index.get((day, sel)):
            return True
        for s in sent_by_day.get(day, []):
            for field in ("home_team", "away_team", "selection", "team_to_back"):
                sv = _norm(s.get(field) or "")
                if side and (side in sv or sv in side):
                    return True
                if sel and (sel in sv or sv.startswith(sel.split()[0]) if sel.split() else False):
                    return True
        return False

    orphans = [b for b in bball if not _has_sent(b)]

    print(f"\nTotal sports_bball desde 22-oct : {len(bball)}")
    print(f"Huérfanos (sin sports_sent)     : {len(orphans)}")

    # Distribución por match_date
    by_date: Counter = Counter()
    for b in orphans:
        d = _day(b.get("match_date") or b.get("sent_at"))
        by_date[d] += 1

    pre_fix  = {d: n for d, n in by_date.items() if d < "2026-11-14"}
    post_fix = {d: n for d, n in by_date.items() if d >= "2026-11-14"}

    print(f"\n── Anteriores al 14-nov (esperados — commit f8a7140 no existía aún) ──")
    for d in sorted(pre_fix):
        print(f"  {d}  : {pre_fix[d]:3d}")

    print(f"\n── Posteriores al 14-nov (inesperados — fix debería cubrirlos) ──")
    if post_fix:
        for d in sorted(post_fix):
            print(f"  {d}  : {post_fix[d]:3d}  ⚠️")
        print(f"\n  TOTAL post-fix: {sum(post_fix.values())}")
        print("  → Si hay entradas aquí, _record_sports_sent falló DESPUÉS del fix.")
        # Mostrar los docs post-fix en detalle
        post_docs = [b for b in orphans if _day(b.get("match_date") or b.get("sent_at")) >= "2026-11-14"]
        print(f"\n  Detalle ({len(post_docs)} docs):")
        hdr = f"    {'sent_at':19s}  {'match_date':10s}  {'alert_key':55s}"
        print(hdr)
        print("    " + "─" * 90)
        for b in sorted(post_docs, key=lambda x: _day(x.get("match_date") or x.get("sent_at"))):
            sat  = str(_ts(b.get("sent_at")) or "")[:19]
            day  = _day(b.get("match_date") or b.get("sent_at"))
            key  = str(b.get("alert_key") or "?")[:55]
            print(f"    {sat:19s}  {day:10s}  {key}")
    else:
        print(f"  Ninguno — todos los huérfanos son anteriores al fix. Hipótesis confirmada.")

    print(f"\n{SEP}")

if __name__ == "__main__":
    main()
