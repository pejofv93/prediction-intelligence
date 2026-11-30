"""
Diagnóstico alerts_sent baloncesto sin graduar — solo lectura.
Responde: ¿cuántas son real/shadow? ¿cuántas de partidos ya jugados?
Y repite el ROI incluyendo las que se pueden forzar a graduar.
"""
from __future__ import annotations
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from datetime import datetime, timezone
from shared.firestore_client import iter_all

BASKET_SINCE = datetime(2026, 10, 22, 0, 0, 0, tzinfo=timezone.utc)
NOW          = datetime.now(timezone.utc)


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


def main():
    sep = "=" * 72
    print(sep)
    print("BALONCESTO — DESGLOSE alerts_sent sin graduar (desde 22-oct-2026)")
    print(sep)

    graded   = []
    ungraded = []

    for d in iter_all("alerts_sent", where=("sport", "==", "basketball")):
        p = d.to_dict() if hasattr(d, "to_dict") else d
        ts = _ts(p.get("created_at") or p.get("sent_at") or p.get("timestamp"))
        if ts is None or ts < BASKET_SINCE:
            continue
        result = p.get("result")
        if result in ("win", "loss"):
            graded.append(p)
        else:
            ungraded.append(p)

    print(f"\nTotal alerts_sent basket desde 22-oct : {len(graded) + len(ungraded)}")
    print(f"  Graduadas (win/loss)                : {len(graded)}")
    print(f"  Sin graduar                         : {len(ungraded)}")

    if not ungraded:
        print("\nNo hay sin graduar — diagnóstico completo.")
        return

    # --- Desglose de las sin graduar ---
    # 1. Por tipo (sports_sent vs sports_shadow vs otro)
    by_type: dict[str, int] = {}
    for p in ungraded:
        t = p.get("type") or p.get("alert_type") or "?"
        by_type[t] = by_type.get(t, 0) + 1

    print(f"\n── Por tipo (enviadas reales vs shadow) ──")
    for t, n in sorted(by_type.items(), key=lambda x: -x[1]):
        print(f"  {t:30s} {n:5d}")

    # 2. Por valor actual de result
    by_result: dict[str, int] = {}
    for p in ungraded:
        r = str(p.get("result", "None"))
        by_result[r] = by_result.get(r, 0) + 1

    print(f"\n── Por valor de 'result' ──")
    for r, n in sorted(by_result.items(), key=lambda x: -x[1]):
        print(f"  {r:30s} {n:5d}")

    # 3. Partidos ya jugados (game_date / match_date en el pasado)
    past, future, no_date = [], [], []
    for p in ungraded:
        gd = _ts(p.get("game_date") or p.get("match_date") or p.get("event_date"))
        if gd is None:
            no_date.append(p)
        else:
            gd_aware = gd if gd.tzinfo else gd.replace(tzinfo=timezone.utc)
            if gd_aware < NOW:
                past.append(p)
            else:
                future.append(p)

    print(f"\n── Por estado del partido ──")
    print(f"  Partido ya jugado (game_date < ahora) : {len(past)}")
    print(f"  Partido futuro   (game_date > ahora)  : {len(future)}")
    print(f"  Sin fecha de partido                   : {len(no_date)}")

    # Muestra los primeros 10 "ya jugados sin graduar"
    if past:
        print(f"\n── Primeros 10 partidos jugados SIN graduar ──")
        hdr = f"  {'tipo':20s} {'game_date':20s} {'team_home':20s} {'team_away':20s} {'result_val'}"
        print(hdr)
        print("  " + "─" * 95)
        for p in sorted(past, key=lambda x: _ts(x.get("game_date") or x.get("match_date") or x.get("event_date")) or NOW)[:10]:
            gd  = _ts(p.get("game_date") or p.get("match_date") or p.get("event_date"))
            typ = (p.get("type") or p.get("alert_type") or "?")[:20]
            hm  = (p.get("team_home") or p.get("home") or "?")[:20]
            aw  = (p.get("team_away") or p.get("away") or "?")[:20]
            rv  = str(p.get("result", "None"))
            print(f"  {typ:20s} {str(gd)[:19]:20s} {hm:20s} {aw:20s} {rv}")

    # --- ¿Qué pasa si contamos solo las "real" (sports_sent) enviadas? ---
    real_graded  = [p for p in graded   if (p.get("type") or p.get("alert_type") or "") == "sports_sent"]
    real_ungrad  = [p for p in ungraded if (p.get("type") or p.get("alert_type") or "") == "sports_sent"]
    shad_graded  = [p for p in graded   if (p.get("type") or p.get("alert_type") or "") == "sports_shadow"]
    shad_ungrad  = [p for p in ungraded if (p.get("type") or p.get("alert_type") or "") == "sports_shadow"]

    print(f"\n── Resumen enviadas reales (sports_sent) ──")
    print(f"  Graduadas  : {len(real_graded)}")
    print(f"  Sin graduar: {len(real_ungrad)}")

    print(f"\n── Resumen shadow (sports_shadow) ──")
    print(f"  Graduadas  : {len(shad_graded)}")
    print(f"  Sin graduar: {len(shad_ungrad)}")

    # Campos disponibles en las sin graduar para diagnóstico
    if ungraded:
        sample = ungraded[0]
        print(f"\n── Campos presentes en 1 registro sin graduar ──")
        print(f"  {sorted(sample.keys())}")

    print(f"\n{sep}")


if __name__ == "__main__":
    main()
