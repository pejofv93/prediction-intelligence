"""
Dry-run backfill: ¿cuántos orphan sports_bball encuentran su prediction en Firestore?
Decodifica home/away del alert_key y busca en la colección predictions.
No escribe nada — solo cuenta y reporta.
"""
from __future__ import annotations
import os, sys, re
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from datetime import datetime, timezone
from shared.firestore_client import iter_all, col
from google.cloud.firestore_v1.base_query import FieldFilter

BASKET_SINCE = datetime(2026, 10, 22, 0, 0, 0, tzinfo=timezone.utc)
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

def _decode_alert_key(key: str) -> tuple[str, str, str, str] | None:
    """
    'bball_{home}_vs_{away}_{YYYY-MM-DD}_{market}' → (home, away, date, market)
    La fecha es el primer token que coincide con \d{4}-\d{2}-\d{2}.
    """
    m = re.search(r"(\d{4}-\d{2}-\d{2})", key)
    if not m:
        return None
    date_str = m.group(1)
    date_pos = m.start()
    # todo lo que está antes de la fecha
    before = key[:date_pos].rstrip("_")
    # extraer market: lo que viene después de la fecha_
    after = key[m.end():].lstrip("_")
    market = after or "h2h"
    # dividir before en prefix_home_vs_away
    vs_m = re.search(r"_vs_", before)
    if not vs_m:
        return None
    home = before[before.index("_")+1:vs_m.start()]   # quitar prefix "bball"
    away = before[vs_m.end():]
    return home.strip(), away.strip(), date_str, market.strip()


def main():
    print(SEP)
    print("DRY-RUN BACKFILL: orphan sports_bball → buscar prediction en Firestore")
    print(SEP)

    # --- Paso 1: identificar huérfanos (misma lógica que diag_orphan_dates.py) ---
    bball = []
    for d in iter_all("alerts_sent", where=("type", "==", "sports_bball")):
        p = d.to_dict() if hasattr(d, "to_dict") else d
        ts = _ts(p.get("sent_at") or p.get("created_at"))
        if ts is None or ts < BASKET_SINCE:
            continue
        bball.append(p)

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
    print(f"\nHuérfanos a procesar: {len(orphans)}")

    # --- Paso 2: decodificar alert_key y buscar prediction ---
    matched   = []  # (orphan_bball, prediction_doc)
    no_decode = []  # alert_key no parseable
    no_pred   = []  # decodificado pero sin prediction en Firestore

    for b in orphans:
        key = str(b.get("alert_key") or "")
        decoded = _decode_alert_key(key)
        if decoded is None:
            no_decode.append(b)
            continue

        home, away, date_str, market = decoded
        home_n = _norm(home)
        away_n = _norm(away)

        # Buscar en predictions: home_team exacto (como lo generó el agente)
        # El alert_key usa lower().strip() del home_team original.
        # Probamos: (1) home_team exacto capitalizado, (2) búsqueda fuzzy por fecha
        pred_found = None
        try:
            docs = list(
                col("predictions")
                .where(filter=FieldFilter("match_date", "==", date_str))
                .limit(50)
                .stream()
            )
            for doc in docs:
                p = doc.to_dict() or {}
                ph = _norm(p.get("home_team") or "")
                pa = _norm(p.get("away_team") or "")
                pm = str(p.get("market_type") or "h2h").lower()
                # Match: home_n substring de ph (o viceversa) + away_n ↔ pa + mercado
                home_ok = home_n in ph or ph in home_n or home_n[:8] in ph
                away_ok = away_n in pa or pa in away_n or away_n[:8] in pa
                mkt_ok  = market == pm or market == "h2h"  # h2h siempre aceptable
                if home_ok and away_ok and mkt_ok:
                    pred_found = p
                    break
        except Exception as e:
            print(f"  ERROR buscando prediction para {key}: {e}")

        if pred_found:
            matched.append((b, pred_found))
        else:
            no_pred.append((b, decoded))

    print(f"\n── Resultado del dry-run ──")
    print(f"  Con prediction encontrada       : {len(matched)}")
    print(f"  Sin prediction (no se backfillan): {len(no_pred)}")
    print(f"  alert_key no parseable          : {len(no_decode)}")
    print(f"\n  → Se crearían {len(matched)} sports_sent en el backfill real.")

    if no_pred:
        print(f"\n── Sin prediction (primeros 20) ──")
        hdr = f"  {'match_date':10s}  {'decoded_home':25s}  {'decoded_away':25s}  {'market':8s}"
        print(hdr)
        print("  " + "─" * 72)
        for b, (home, away, date_str, market) in sorted(no_pred, key=lambda x: x[1][2])[:20]:
            print(f"  {date_str:10s}  {home[:25]:25s}  {away[:25]:25s}  {market[:8]}")

    if matched:
        # Resumen de los que sí se podrían backfillar: ligas, fechas
        from collections import Counter
        league_count: Counter = Counter()
        date_count:   Counter = Counter()
        for b, pred in matched:
            league_count[pred.get("league") or "?"] += 1
            date_count[str(pred.get("match_date") or "?")[:10]] += 1

        print(f"\n── Matched: distribución por liga ──")
        for lg, n in league_count.most_common():
            print(f"  {lg:10s}: {n}")

        print(f"\n── Matched: distribución por fecha ──")
        for dt in sorted(date_count):
            print(f"  {dt}: {date_count[dt]}")

    print(f"\n{SEP}")
    print("FIN — solo lectura, nada escrito.")

if __name__ == "__main__":
    main()
