"""Borra de Firestore las 15 colecciones de copia (*_backup_*) exportadas el 11-dic y verificadas en el PC
del usuario (sha256 y recuentos OK). Borrado aprobado por el usuario el 11-dic.

Seguridad:
- Lista CERRADA de nombres con el número de documentos que tenía cada una al exportarla. No usa patrones:
  una colección que no esté en la lista no se toca nunca.
- Antes de borrar nada cuenta todas (consulta de recuento, ~1 lectura por 1.000 docs). Si alguna no
  coincide con lo exportado (alguien escribió después) o tiene subcolecciones, no borra NINGUNA.
- Sin CONFIRMAR=BORRAR solo cuenta (simulación).
Coste: una vez, ~23.000 lecturas al listar + ~23.000 borrados (céntimos). Después baja el tamaño ~220 MiB.
Log: nombre de colección (sin prefijo) y números.
Entorno: CONFIRMAR, FIRESTORE_COLLECTION_PREFIX, GOOGLE_CLOUD_PROJECT.
"""
import os
import sys

EXPORTED = {
    "elo_applied_backup_20261012": 4965,
    "match_results_backup_20261027_cl": 184,
    "model_weights_backup_20261109": 1,
    "predictions_backup_20261029_stale": 8,
    "predictions_backup_20261030_basket": 49,
    "shadow_trades_backup_20261015": 1418,
    "shadow_trades_backup_20261016": 1430,
    "shadow_trades_backup_20261022": 1511,
    "team_elo_backup_20260819": 219,
    "team_elo_backup_20260827": 1031,
    "team_elo_backup_20260906": 1190,
    "team_stats_backup_20261008": 3685,
    "team_stats_backup_20261012": 3693,
    "team_stats_backup_20261025": 3658,
    "team_stats_backup_20261029_nba": 2,
}


def check(counts: dict[str, int | None], subcols: dict[str, int]) -> list[str]:
    """Problemas que impiden borrar (vacío = se puede). counts[x]=None si la colección ya no existe."""
    probs = []
    for name, expected in EXPORTED.items():
        got = counts.get(name)
        if got is not None and got != expected:
            probs.append(f"{name}: {got} docs ahora, {expected} exportados")
        if subcols.get(name):
            probs.append(f"{name}: tiene subcolecciones")
    if set(counts) - set(EXPORTED):
        probs.append("colección fuera de la lista")
    return probs


def main() -> int:
    from google.cloud import firestore
    prefix = os.environ.get("FIRESTORE_COLLECTION_PREFIX", "")
    apply = os.environ.get("CONFIRMAR", "") == "BORRAR"
    db = firestore.Client(project=os.environ.get("GOOGLE_CLOUD_PROJECT"))
    existing = {c.id for c in db.collections()}
    counts, subcols = {}, {}
    for name in EXPORTED:
        cid = prefix + name
        if cid not in existing:
            counts[name] = None
            print(f"{name:40} ya no existe")
            continue
        n = db.collection(cid).count().get()[0][0].value
        counts[name] = int(n)
        first = list(db.collection(cid).limit(1).stream())
        subcols[name] = sum(1 for _ in first[0].reference.collections()) if first else 0
        print(f"{name:40} {n:>7} docs (exportados {EXPORTED[name]})")
    probs = check(counts, subcols)
    if probs:
        print("\nNO SE BORRA NADA:\n  " + "\n  ".join(probs))
        return 1
    if not apply:
        print("\nSimulación: todo coincide con lo exportado. Nada borrado (falta CONFIRMAR=BORRAR).")
        return 0
    total = 0
    for name, n in counts.items():
        if not n:
            continue
        col = db.collection(prefix + name)
        deleted = 0
        while True:
            page = list(col.limit(500).select([]).stream())
            if not page:
                break
            batch = db.batch()
            for snap in page:
                batch.delete(snap.reference)
            batch.commit()
            deleted += len(page)
        total += deleted
        print(f"{name:40} borrados {deleted}")
    left = {c.id for c in db.collections()} & {prefix + n for n in EXPORTED}
    print(f"\nBorrados {total} documentos. Colecciones de la lista que quedan: {len(left)}")
    return 0 if not left else 1


if __name__ == "__main__":
    sys.exit(main())
