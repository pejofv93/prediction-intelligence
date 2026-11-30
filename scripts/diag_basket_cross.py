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

    import re as _re

    def _norm(s: str) -> str:
        return _re.sub(r"[\s\-_]+", " ", str(s or "").lower().strip())

    # Índice de sent: (day, normalised_token) → list[doc]
    # Indexamos TODOS los tokens de cada campo relevante para catch fuzzy
    sent_index: dict[tuple[str, str], list[dict]] = {}
    for s in sent:
        day = _day(s.get("match_date") or s.get("sent_at"))
        for field in ("home_team", "away_team", "selection", "team_to_back"):
            val = _norm(s.get(field) or "")
            if val:
                sent_index.setdefault((day, val), []).append(s)
                # También indexar primer token (p.ej. "over" de "over 176.5")
                first = val.split()[0] if val.split() else ""
                if first and first != val:
                    sent_index.setdefault((day, first), []).append(s)

    # También construir índice de sent por (day, home_team_first_word, away_team_first_word)
    # para match por equipos parciales
    sent_by_day: dict[str, list[dict]] = {}
    for s in sent:
        day = _day(s.get("match_date") or s.get("sent_at"))
        sent_by_day.setdefault(day, []).append(s)

    def _has_match(b: dict) -> bool:
        day  = _day(b.get("match_date") or b.get("sent_at"))
        side = _norm(b.get("side") or "")
        sel  = _norm(b.get("selection") or "")
        # 1. Match exacto en índice
        if sent_index.get((day, side)) or sent_index.get((day, sel)):
            return True
        # 2. Match parcial: ¿algún sent del mismo día tiene side como substring?
        candidates = sent_by_day.get(day, [])
        for s in candidates:
            for field in ("home_team", "away_team", "selection", "team_to_back"):
                sv = _norm(s.get(field) or "")
                if side and (side in sv or sv in side):
                    return True
                if sel and (sel in sv or sv.startswith(sel.split()[0]) if sel.split() else False):
                    return True
        return False

    orphan = [b for b in bball if not _has_match(b)]
    matched = [b for b in bball if _has_match(b)]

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
        import asyncio
        NOW = datetime.now(timezone.utc)

        async def _check_all(records):
            results = []
            for p in records:
                hm  = p.get("home_team") or ""
                aw  = p.get("away_team") or ""
                md  = str(p.get("match_date") or "")[:10]
                lg  = p.get("league") or p.get("sport") or "NBA"
                sp  = str(p.get("sport") or "").lower()
                # Excluir registros que no son basket (Galatasaray/Aston Villa es fútbol)
                if sp and sp not in ("basketball", "nba", "euroleague", "eurocup", "acb", ""):
                    results.append((md, hm, aw, "SKIP: sport=" + sp, None))
                    continue
                gd = _ts(md)
                if gd and gd.replace(tzinfo=timezone.utc) > NOW:
                    results.append((md, hm, aw, "futuro", None))
                    continue
                try:
                    res = await get_basketball_result_by_teams(lg, hm, aw, md)
                    results.append((md, hm, aw, res or "sin resultado en API", p))
                except Exception as e:
                    results.append((md, hm, aw, f"error: {e}", None))
            return results

        checks = asyncio.run(_check_all(sorted(ungraded, key=lambda x: x.get("match_date") or "")))
        gradable = []
        for md, hm, aw, verdict, doc in checks:
            flag = "✓ GRADABLE" if verdict in ("HOME_WIN", "AWAY_WIN") else ""
            print(f"  {md}  {hm[:20]} vs {aw[:20]}  → {verdict}  {flag}")
            if flag:
                gradable.append((md, hm, aw, verdict, doc))

        if gradable:
            print(f"\n  Registros gradables ahora: {len(gradable)}")
            print("  (Esperando OK para escribir result en Firestore)")
        else:
            print(f"\n  Sin registros gradables en este momento (juegos futuros o sin resultado API).")

    print(f"\n{SEP}")


if __name__ == "__main__":
    cross_bball_vs_sent()
    ungraded_sent_detail()
