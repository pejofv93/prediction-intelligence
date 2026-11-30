"""
Backfill shadow=True en predicciones que aparecen en alerts_sent con type=sports_shadow.
Lee prediction_id de cada doc de alerts_sent con type=sports_shadow y marca shadow=True
en el doc correspondiente de predictions si aún no lo tiene.
Una sola operación de escritura (batch update).

Uso: python scripts/backfill_shadow_write.py
"""
from __future__ import annotations
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from shared.firestore_client import iter_all, col
from shared.firestore_client import get_client as _get_fs_client

def main() -> None:
    print("backfill_shadow_write.py — ESCRITURA REAL")

    shadow_pred_ids: set[str] = set()
    for d in iter_all("alerts_sent", where=("type", "==", "sports_shadow")):
        p = d.to_dict() if hasattr(d, "to_dict") else d
        pid = p.get("prediction_id") or p.get("match_id") or ""
        if pid:
            shadow_pred_ids.add(str(pid))

    print(f"alerts_sent type=sports_shadow → {len(shadow_pred_ids)} prediction_ids")

    to_mark: list[str] = []
    not_found = 0
    for pid in sorted(shadow_pred_ids):
        doc = col("predictions").document(pid).get()
        if not doc.exists:
            print(f"  NO ENCONTRADO: {pid}")
            not_found += 1
            continue
        data = doc.to_dict()
        if data.get("shadow") is True:
            print(f"  ya marcado:    {pid}")
            continue
        to_mark.append(pid)
        print(f"  → marcar:      {pid}")

    print(f"\nResumen: {len(to_mark)} a escribir, {not_found} no encontrados")

    if not to_mark:
        print("Nada que hacer.")
        return

    db = _get_fs_client()
    batch = db.batch()
    for pid in to_mark:
        batch.update(col("predictions").document(pid), {"shadow": True})
    batch.commit()
    print(f"✓ {len(to_mark)} docs marcados con shadow=True.")

if __name__ == "__main__":
    main()
