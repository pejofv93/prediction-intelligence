"""
Gradúa las predicciones de baloncesto pendientes (correct=None, match_date ya pasada).
Raíz del problema: league=None en predictions hace que _basket_finished_for_league
devuelva [] porque no entra en ninguna rama → nunca se resuelve.

Estrategia:
  1. Deducir liga del match_id: EUR_* → EUROLEAGUE, ACB_* → ACB, else → NBA
  2. Llamar get_basketball_result_by_teams con la liga deducida
  3. Si resuelto: marcar correct=True/False, result, graded_by="backfill_basket_league_fix"
  4. grade_sent_alerts del learning engine recogerá los resultados en la próxima pasada diaria.

Uso: python scripts/backfill_basket_grade.py [--dry-run]
"""
from __future__ import annotations
import asyncio, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from datetime import datetime, timezone, timedelta
import os as _os, sys as _sys
_sports_agent_path = _os.path.join(_os.path.dirname(__file__), "..", "services", "sports-agent")
if _sports_agent_path not in _sys.path:
    _sys.path.insert(0, _sports_agent_path)

from shared.firestore_client import iter_all, col

NOW     = datetime.now(timezone.utc)
DRY_RUN = "--dry-run" in sys.argv
# Graduar solo partidos que acabaron hace más de 2h
CUTOFF  = NOW - timedelta(hours=2)


def _ts(val):
    if val is None:
        return None
    result = None
    if isinstance(val, datetime):
        result = val
    elif isinstance(val, str):
        try:
            result = datetime.fromisoformat(val.replace("Z", "+00:00"))
        except ValueError:
            return None
    if result and result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result


def _deduce_league(match_id: str) -> str:
    """Deduce la liga del partido por el prefijo del match_id."""
    mid = str(match_id).upper()
    if mid.startswith("EUR_"):
        return "EUROLEAGUE"
    if mid.startswith("ACB_"):
        return "ACB"
    return "NBA"


async def _grade_one(pred_id: str, pred: dict) -> dict | None:
    """Intenta resolver y devuelve {result, correct} o None si sin resultado."""
    from collectors.basketball_collector import get_basketball_result_by_teams  # noqa
    home = pred.get("home_team", "")
    away = pred.get("away_team", "")
    md = _ts(pred.get("match_date"))
    if not home or not away or md is None:
        return None
    league = _deduce_league(str(pred.get("match_id") or pred_id))
    date_str = str(md)[:10]
    result = await get_basketball_result_by_teams(
        league, home, away, date_str,
        match_id=str(pred.get("match_id") or pred_id)
    )
    if result is None:
        return None
    correct = (result == "HOME_WIN") if pred.get("selection") in (home, pred.get("home_team")) \
              else (result == "AWAY_WIN")
    # Determinar si la selección enviada ganó
    selection = str(pred.get("selection") or "")
    if not selection:
        # sin selección explícita: inferir de backed/home_team
        selection = str(pred.get("backed") or pred.get("home_team") or "")
    home_n = str(home).lower().strip()
    sel_n  = str(selection).lower().strip()
    if sel_n == home_n or sel_n in home_n or home_n in sel_n:
        correct = (result == "HOME_WIN")
    else:
        correct = (result == "AWAY_WIN")
    return {"result": result, "correct": correct}


async def main_async() -> None:
    print("backfill_basket_grade.py —", "DRY-RUN" if DRY_RUN else "ESCRITURA REAL")
    print(f"Fecha referencia: {NOW.isoformat()[:16]} UTC  |  CUTOFF: {CUTOFF.isoformat()[:16]} UTC\n")

    pending: list[tuple[str, dict]] = []
    for d in iter_all("predictions", where=("sport", "==", "basketball")):
        p = d.to_dict() if hasattr(d, "to_dict") else d
        if p.get("correct") is not None:
            continue  # ya graduado
        md = _ts(p.get("match_date"))
        if md is None or md >= CUTOFF:
            continue  # sin fecha o partido no terminado aún
        pending.append((d.id, p))

    print(f"Predicciones basketball con correct=None y match_date < cutoff: {len(pending)}")

    resolved = 0
    unresolved = 0
    errors = 0
    updates: list[tuple[str, dict]] = []

    for pred_id, pred in pending:
        try:
            gr = await _grade_one(pred_id, pred)
        except Exception as e:
            print(f"  ERROR {pred_id}: {e}")
            errors += 1
            continue
        league_deduced = _deduce_league(str(pred.get("match_id") or pred_id))
        if gr is None:
            print(f"  sin resultado  {pred_id:<20s} [{league_deduced}] "
                  f"{pred.get('home_team','?')} vs {pred.get('away_team','?')} "
                  f"({str(pred.get('match_date','?'))[:10]})")
            unresolved += 1
            continue
        updates.append((pred_id, gr))
        mark = "✓" if gr["correct"] else "✗"
        print(f"  {mark} {pred_id:<20s} [{league_deduced}] "
              f"{pred.get('home_team','?')} vs {pred.get('away_team','?')} "
              f"({str(pred.get('match_date','?'))[:10]}) → {gr['result']}")
        resolved += 1

    print(f"\nResueltos: {resolved} | Sin resultado: {unresolved} | Errores: {errors}")
    print(f"Escrituras pendientes: {len(updates)}")

    if not updates:
        print("Nada que escribir.")
        return
    if DRY_RUN:
        print("[DRY-RUN] Sin escrituras.")
        return

    # Escribir en lotes
    from shared.firestore_client import get_client as _gc
    now_iso = NOW.isoformat()
    db = _gc()
    written = 0
    for i in range(0, len(updates), 400):
        batch = db.batch()
        for pid, gr in updates[i:i + 400]:
            batch.update(col("predictions").document(pid), {
                "result": gr["result"],
                "correct": gr["correct"],
                "graded_at": now_iso,
                "graded_by": "backfill_basket_league_fix",
            })
        batch.commit()
        written += len(updates[i:i + 400])
    print(f"\n✓ {written} predicciones graduadas. grade_sent_alerts las recogerá en la próxima pasada.")


def main() -> None:
    asyncio.run(main_async())

if __name__ == "__main__":
    main()
