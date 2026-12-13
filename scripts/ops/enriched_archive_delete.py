"""Borra de Firestore los enriched_matches archivados el 13-dic-2026 (enriched_archive_export.py; copia
verificada en el PC: C:\\Users\\Usuario\\copias_firestore_2026-12-13\\enriched_archive). Borrado con OK
del usuario del 13-dic.

Lista cerrada: busca los documentos con match_date anterior al corte EXACTO de la exportación y solo
borra si son los mismos: mismo número (EXPECTED_COUNT) y misma huella sha256 de sus ids ordenados
(EXPECTED_IDS_SHA256, calculada del manifiesto). Si algo no coincide, no borra nada.
Sin CONFIRMAR=BORRAR solo cuenta (simulación). Borra por tandas de 500 y vuelve a contar al final.
Coste: una lectura por documento candidato (~43.000) y un borrado por documento, una vez.
Log: solo números. Entorno: CONFIRMAR, FIRESTORE_COLLECTION_PREFIX, GOOGLE_CLOUD_PROJECT.
"""
import hashlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from enriched_archive_export import parse_date  # noqa: E402

import datetime as dt  # noqa: E402

CUTOFF = dt.datetime.fromisoformat("2026-10-14T09:32:44.716870+00:00")
EXPECTED_COUNT = 43044
EXPECTED_IDS_SHA256 = "4f9ec574710caa5f93405a67a87bda81f121783ec012c447841550ec07b861df"
QUERY_BELOW = "2026-10-15"          # match_date es texto ISO: < este día cubre todo lo anterior al corte


def ids_sha(ids) -> str:
    return hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()


def candidates(snaps, cutoff=CUTOFF) -> list:
    """Los snapshots con match_date anterior al corte exacto (mismo criterio que la exportación)."""
    out = []
    for s in snaps:
        d = parse_date((s.to_dict() or {}).get("match_date"))
        if d is not None and d < cutoff:
            out.append(s)
    return out


def check(snaps) -> list[str]:
    problems = []
    if len(snaps) != EXPECTED_COUNT:
        problems.append(f"documentos {len(snaps)} ≠ exportados {EXPECTED_COUNT}")
    if ids_sha([s.id for s in snaps]) != EXPECTED_IDS_SHA256:
        problems.append("la huella de los ids no coincide con el manifiesto")
    return problems


def main() -> int:
    from google.cloud import firestore
    from google.cloud.firestore_v1.base_query import FieldFilter
    apply = os.environ.get("CONFIRMAR", "") == "BORRAR"
    prefix = os.environ.get("FIRESTORE_COLLECTION_PREFIX", "")
    db = firestore.Client(project=os.environ.get("GOOGLE_CLOUD_PROJECT"))
    ref = db.collection(f"{prefix}enriched_matches")

    def query():
        return ref.where(filter=FieldFilter("match_date", "<", QUERY_BELOW)).select(["match_date"]).stream()

    snaps = candidates(query())
    print(f"Corte: match_date anterior a {CUTOFF.isoformat()}")
    print(f"Candidatos: {len(snaps)} · esperados {EXPECTED_COUNT}")
    problems = check(snaps)
    if problems:
        print("NO SE BORRA NADA: " + "; ".join(problems))
        return 1
    print("Coinciden número y huella de ids con el manifiesto.")
    if not apply:
        print("Simulación: nada borrado (falta CONFIRMAR=BORRAR).")
        return 0
    deleted = 0
    for i in range(0, len(snaps), 500):
        batch = db.batch()
        for s in snaps[i:i + 500]:
            batch.delete(s.reference)
        batch.commit()
        deleted += len(snaps[i:i + 500])
    left = len(candidates(query()))
    print(f"Borrados {deleted}. Quedan con match_date anterior al corte: {left}")
    return 0 if left == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
