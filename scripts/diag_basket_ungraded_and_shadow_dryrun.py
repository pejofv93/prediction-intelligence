"""
Dos diagnósticos de solo lectura:

PARTE 1 — Baloncesto sin graduar (219/307)
  Por cada doc de alerts_sent con sport=basketball y sin result win/loss,
  comprueba si el partido ya se ha jugado. Agrupa por liga y semana ISO.

PARTE 2 — Backfill shadow DRY-RUN
  Cuenta cuántos docs de predictions necesitan shadow=True:
  exactamente los referenciados por alerts_sent con type=sports_shadow
  que aún no tienen shadow=True.
"""
from __future__ import annotations
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from datetime import datetime, timezone
from shared.firestore_client import iter_all, col

NOW          = datetime.now(timezone.utc)
BASKET_SINCE = datetime(2026, 10, 22, 0, 0, 0, tzinfo=timezone.utc)


def _ts(val):
    if val is None:
        return None
    result: datetime | None = None
    if isinstance(val, datetime):
        result = val
    elif isinstance(val, str):
        try:
            result = datetime.fromisoformat(val.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if result is not None and result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result


# ─────────────────────────────────────────────────────────────
# PARTE 1: baloncesto sin graduar
# ─────────────────────────────────────────────────────────────
def part1_basket_ungraded() -> None:
    print("\n" + "=" * 72)
    print("PARTE 1 — BALONCESTO SIN GRADUAR")
    print("=" * 72)

    ungraded_past: list[dict]   = []  # match_date < NOW  → ya jugado
    ungraded_future: list[dict] = []  # match_date >= NOW → aún no se juega
    no_date: list[dict]         = []

    for d in iter_all("alerts_sent", where=("sport", "==", "basketball")):
        p = d.to_dict() if hasattr(d, "to_dict") else d
        sent_ts = _ts(p.get("created_at") or p.get("sent_at") or p.get("timestamp"))
        if sent_ts is None or sent_ts < BASKET_SINCE:
            continue
        result = p.get("result")
        if result in ("win", "loss"):
            continue  # ya graduada

        md = _ts(p.get("match_date"))
        if md is None:
            no_date.append(p)
        elif md < NOW:
            ungraded_past.append(p)
        else:
            ungraded_future.append(p)

    total_ungraded = len(ungraded_past) + len(ungraded_future) + len(no_date)
    print(f"\nTotal sin graduar (desde 22-oct): {total_ungraded}")
    print(f"  Partido ya jugado (match_date < hoy): {len(ungraded_past)}")
    print(f"  Partido aún no jugado:                {len(ungraded_future)}")
    print(f"  Sin match_date:                       {len(no_date)}")

    # Por liga × semana — solo los ya jugados (problema real)
    if ungraded_past:
        print(f"\n── Ya jugados sin graduar — por liga y semana ──")
        from collections import defaultdict
        by_key: dict[str, list] = defaultdict(list)
        for p in ungraded_past:
            md   = _ts(p.get("match_date"))
            week = md.strftime("%Y-W%V") if md else "?"
            liga = p.get("league") or "?"
            key  = f"{liga:<20s}  {week}"
            by_key[key].append(p)
        for key, rows in sorted(by_key.items(), key=lambda x: (-len(x[1]), x[0])):
            # Causas: sin result_graded_at → nunca llegó el resultado
            sin_graded_at = sum(1 for r in rows if not r.get("result_graded_at"))
            teams = {f"{r.get('home_team','?')} vs {r.get('away_team','?')}" for r in rows}
            teams_str = ", ".join(sorted(teams)[:3]) + ("…" if len(teams) > 3 else "")
            print(f"  {key:<36s}  n={len(rows):3d}  sin result_graded_at={sin_graded_at}  ({teams_str})")

    if ungraded_future:
        print(f"\n── Aún no jugados (normal, no es un problema) ──")
        from collections import defaultdict
        by_liga: dict[str, int] = defaultdict(int)
        for p in ungraded_future:
            by_liga[p.get("league") or "?"] += 1
        for liga, n in sorted(by_liga.items(), key=lambda x: -x[1]):
            print(f"  {liga:<30s}  {n:3d}")


# ─────────────────────────────────────────────────────────────
# PARTE 2: backfill shadow — DRY-RUN
# ─────────────────────────────────────────────────────────────
def part2_shadow_dryrun() -> None:
    print("\n" + "=" * 72)
    print("PARTE 2 — BACKFILL shadow=True — DRY-RUN")
    print("=" * 72)

    # Recoge todos los prediction_id referenciados en alerts_sent con type=sports_shadow
    shadow_pred_ids: set[str] = set()
    sample_docs: list[dict] = []
    for d in iter_all("alerts_sent", where=("type", "==", "sports_shadow")):
        p = d.to_dict() if hasattr(d, "to_dict") else d
        pid = p.get("prediction_id") or p.get("match_id") or ""
        if pid:
            shadow_pred_ids.add(str(pid))
        if len(sample_docs) < 3:
            sample_docs.append({"doc_id": getattr(d, "id", "?"), **{k: v for k, v in p.items()
                                 if k in ("prediction_id", "match_id", "type", "league",
                                          "home_team", "away_team", "shadow", "created_at")}})

    print(f"\nalerts_sent con type=sports_shadow: {len(shadow_pred_ids)} prediction_id únicos")
    if sample_docs:
        print("  Muestra (3 primeros):")
        for s in sample_docs:
            print(f"    {s}")

    if not shadow_pred_ids:
        print("  No hay docs con type=sports_shadow → nada que backfill.")
        return

    # Por cada prediction_id, leer el doc de predictions y comprobar shadow
    already_marked = 0
    needs_mark     = 0
    not_found      = 0
    to_mark_ids: list[str] = []

    for pid in sorted(shadow_pred_ids):
        doc = col("predictions").document(pid).get()
        if not doc.exists:
            not_found += 1
            continue
        data = doc.to_dict()
        if data.get("shadow") is True:
            already_marked += 1
        else:
            needs_mark += 1
            to_mark_ids.append(pid)

    print(f"\nResultado lectura predictions:")
    print(f"  Ya tienen shadow=True : {already_marked}")
    print(f"  NECESITAN shadow=True : {needs_mark}")
    print(f"  Doc no encontrado     : {not_found}")

    if to_mark_ids:
        print(f"\nDocs que recibirían shadow=True ({len(to_mark_ids)}):")
        for pid in to_mark_ids[:20]:
            print(f"  {pid}")
        if len(to_mark_ids) > 20:
            print(f"  … y {len(to_mark_ids) - 20} más")

    print("\n[DRY-RUN] Sin escrituras.")


if __name__ == "__main__":
    part1_basket_ungraded()
    part2_shadow_dryrun()
