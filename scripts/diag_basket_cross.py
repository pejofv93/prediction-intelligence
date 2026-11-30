"""
Solo lectura. Dos diagnósticos:
  A) ¿Cuántos sports_bball (desde 22-oct) no tienen un sports_sent correspondiente?
     Si los hay, son envíos reales que el ROI no cuenta.
  B) Detalle de los 13 sports_sent sin graduar: equipos, fecha, mercado, resultado
     ya disponible en la API (collectors.basketball_collector).
"""
from __future__ import annotations
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
_sports = os.path.join(os.path.dirname(__file__), "..", "services", "sports-agent")
if _sports not in sys.path:
    sys.path.insert(0, _sports)

from datetime import datetime, timezone
from shared.firestore_client import iter_all

BASKET_SINCE = datetime(2026, 10, 22, 0, 0, 0, tzinfo=timezone.utc)
SEP = "=" * 72


def _ts(val):
    if val is None:
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    if isinstance(val, str):
        try:
            return datetime.fromisoformat(val.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _day(val) -> str:
    ts = _ts(val)
    return str(ts)[:10] if ts else ""


# ── A: cruce sports_bball ↔ sports_sent ──────────────────────────────────────

def cross_bball_vs_sent():
    print(SEP)
    print("A) sports_bball sin sports_sent correspondiente (desde 22-oct)")
    print(SEP)

    # Leer sports_bball desde 22-oct
    bball: list[dict] = []
    for d in iter_all("alerts_sent", where=("type", "==", "sports_bball")):
        p = d.to_dict() if hasattr(d, "to_dict") else d
        ts = _ts(p.get("sent_at") or p.get("created_at"))
        if ts is None or ts < BASKET_SINCE:
            continue
        bball.append(p)

    # Leer sports_sent con sport=basketball (todos, incluidos graduados y no)
    sent: list[dict] = []
    for d in iter_all("alerts_sent", where=("type", "==", "sports_sent")):
        p = d.to_dict() if hasattr(d, "to_dict") else d
        sport = str(p.get("sport") or "").lower()
        if sport not in ("basketball", "nba", "euroleague", "eurocup", "acb"):
            # incluir si market parece basket (totals / spread con odds típicas)
            # pero excluir claramente otros deportes
            league = str(p.get("league") or "").upper()
            if not any(x in league for x in ("NBA", "EURO", "ACB", "BBALL", "BASKET")):
                continue
        ts = _ts(p.get("sent_at") or p.get("created_at"))
        if ts is None or ts < BASKET_SINCE:
            continue
        sent.append(p)

    print(f"sports_bball desde 22-oct : {len(bball)}")
    print(f"sports_sent  basket 22-oct: {len(sent)}")

    # Construir índice de sent: (day, normalised_selection) → doc
    def _norm(s: str) -> str:
        import re
        return re.sub(r"[\s\-_]+", " ", str(s or "").lower().strip())

    sent_index: dict[tuple[str, str], list[dict]] = {}
    for s in sent:
        day = _day(s.get("match_date") or s.get("sent_at"))
        # Indexar por (day, home_team), (day, away_team) y (day, selection/team_to_back)
        for field in ("home_team", "away_team", "selection", "team_to_back"):
            val = _norm(s.get(field) or "")
            if val:
                sent_index.setdefault((day, val), []).append(s)

    # Para cada sports_bball buscar si hay un sports_sent con mismo día + side
    orphan = []
    matched = []
    for b in bball:
        day = _day(b.get("match_date") or b.get("sent_at"))
        side = _norm(b.get("side") or b.get("selection") or "")
        # También probar con el selection raw
        sel  = _norm(b.get("selection") or "")
        found = (sent_index.get((day, side)) or
                 sent_index.get((day, sel)) or [])
        if found:
            matched.append(b)
        else:
            orphan.append(b)

    print(f"\nCon sports_sent correspondiente (mismo día+lado): {len(matched)}")
    print(f"Sin sports_sent correspondiente (posible hueco ROI): {len(orphan)}")

    if orphan:
        print(f"\n── Primeros 20 sports_bball huérfanos ──")
        hdr = f"  {'sent_at':19s}  {'match_date':10s}  {'side/selection':35s}  {'odds':>6}"
        print(hdr)
        print("  " + "─" * 78)
        for b in sorted(orphan, key=lambda x: _day(x.get("match_date") or x.get("sent_at")))[:20]:
            day  = _day(b.get("match_date") or b.get("sent_at"))
            sat  = str(_ts(b.get("sent_at")) or "")[:19]
            side = str(b.get("side") or b.get("selection") or "?")[:35]
            odds = str(b.get("odds") or "?")
            print(f"  {sat:19s}  {day:10s}  {side:35s}  {odds:>6}")

        # ¿Tienen también seeded_from? (cleanup script los crea con seeded_from)
        seeded = sum(1 for b in orphan if b.get("seeded_from"))
        direct = len(orphan) - seeded
        print(f"\n  Creados por basket_single_side_cleanup.py (seeded_from presente): {seeded}")
        print(f"  Creados directamente por _claim_match_slot (sin seeded_from)    : {direct}")
        print(f"  → Los de seeded_from son migraciones de historial, no envíos nuevos.")
        print(f"  → Los {direct} sin seeded_from son los que potencialmente faltan en el ROI.")

    print()


# ── B: detalle de los 13 sports_sent sin graduar ─────────────────────────────

def ungraded_sent_detail():
    print(SEP)
    print("B) sports_sent sin graduar — detalle + intento de resultado via API")
    print(SEP)

    ungraded: list[dict] = []
    for d in iter_all("alerts_sent", where=("type", "==", "sports_sent")):
        p = d.to_dict() if hasattr(d, "to_dict") else d
        ts = _ts(p.get("sent_at") or p.get("created_at"))
        if ts is None or ts < BASKET_SINCE:
            continue
        result = p.get("result")
        if result not in ("win", "loss"):
            ungraded.append(p)

    print(f"Total sports_sent sin graduar: {len(ungraded)}\n")
    if not ungraded:
        print("Ninguno — OK.")
        return

    hdr = f"  {'match_date':10s}  {'home_team':20s}  {'away_team':20s}  {'market':10s}  {'selection':25s}  {'odds':>5}  result"
    print(hdr)
    print("  " + "─" * 108)
    for p in sorted(ungraded, key=lambda x: x.get("match_date") or ""):
        md   = str(p.get("match_date") or "?")[:10]
        hm   = str(p.get("home_team") or "?")[:20]
        aw   = str(p.get("away_team") or "?")[:20]
        mk   = str(p.get("market_type") or "?")[:10]
        sel  = str(p.get("selection") or p.get("team_to_back") or "?")[:25]
        odds = str(p.get("odds") or "?")
        rv   = str(p.get("result") or "None")
        print(f"  {md:10s}  {hm:20s}  {aw:20s}  {mk:10s}  {sel:25s}  {odds:>5}  {rv}")

    # Intentar traer resultado via API para cada partido
    print(f"\n── Intentando resultado via API ──")
    try:
        from collectors.basketball_collector import get_basketball_result_by_teams
        api_ok = True
    except ImportError:
        print("  (collectors.basketball_collector no disponible en este entorno)")
        api_ok = False

    if api_ok:
        for p in sorted(ungraded, key=lambda x: x.get("match_date") or ""):
            hm  = p.get("home_team") or ""
            aw  = p.get("away_team") or ""
            md  = str(p.get("match_date") or "")[:10]
            sel = p.get("selection") or p.get("team_to_back") or ""
            mk  = p.get("market_type") or "h2h"
            try:
                res = get_basketball_result_by_teams(hm, aw, md)
                if res:
                    print(f"  {md}  {hm[:20]} vs {aw[:20]}  → {res}")
                else:
                    print(f"  {md}  {hm[:20]} vs {aw[:20]}  → sin resultado en API")
            except Exception as e:
                print(f"  {md}  {hm[:20]} vs {aw[:20]}  → error: {e}")

    print(f"\n{SEP}")


if __name__ == "__main__":
    cross_bball_vs_sent()
    ungraded_sent_detail()
