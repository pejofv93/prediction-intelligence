"""Cuenta y exporta los enriched_matches antiguos a un fichero comprimido (13-dic, dejar el tamaño de
Firestore por debajo de 1 GiB). SOLO LECTURA: no borra ni cambia nada.

Una sola pasada por la colección (una lectura por documento, ~60.000, una vez):
  - cuenta por antigüedad de match_date (sin fecha, < corte, ≥ corte), tipo de match_date y estado, y
    estima el tamaño de los datos (JSON) de lo que se archivaría;
  - escribe los documentos con match_date anterior a hoy − CORTE_DIAS (60 por defecto) en
    OUT_DIR/enriched_matches_old.jsonl.gz, una línea por documento {"id": ..., "data": {...}} con los
    tipos de Firestore marcados (mismo formato que firestore_backup_export.py);
  - OUT_DIR/manifest.json: corte, recuentos, sha256 del fichero y la lista de ids exportados (para que
    un borrado futuro, solo con OK, compruebe que borra exactamente esto).
Los documentos sin match_date legible NO se exportan (se cuentan).
El workflow lo cifra todo antes de subirlo (el repositorio es público).
Log: solo números; nada de ids, equipos ni datos.
Entorno: OUT_DIR, CORTE_DIAS, FIRESTORE_COLLECTION_PREFIX, GOOGLE_CLOUD_PROJECT.
"""
import datetime as dt
import gzip
import hashlib
import json
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from firestore_backup_export import encode  # noqa: E402


def parse_date(v):
    """match_date → datetime UTC, o None. Acepta Timestamp/datetime y texto ISO (con o sin hora/zona)."""
    if isinstance(v, dt.datetime):
        return v if v.tzinfo else v.replace(tzinfo=dt.timezone.utc)
    if isinstance(v, str) and v:
        try:
            d = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    return None


def kind(v) -> str:
    if isinstance(v, dt.datetime):
        return "fecha"
    if isinstance(v, str):
        return "texto"
    return "ausente" if v is None else "otro"


def classify(data: dict, cutoff: dt.datetime) -> str:
    d = parse_date(data.get("match_date"))
    if d is None:
        return "sin_fecha"
    return "antiguo" if d < cutoff else "reciente"


def main() -> int:
    from google.cloud import firestore
    out_dir = os.environ.get("OUT_DIR", "enriched_archive")
    days = int(os.environ.get("CORTE_DIAS", "60"))
    if not 30 <= days <= 3650:
        print("CORTE_DIAS fuera de 30-3650")
        return 1
    prefix = os.environ.get("FIRESTORE_COLLECTION_PREFIX", "")
    db = firestore.Client(project=os.environ.get("GOOGLE_CLOUD_PROJECT"))
    now = dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(days=days)
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "enriched_matches_old.jsonl.gz")

    counts, kinds, status_old, by_month = Counter(), Counter(), Counter(), Counter()
    bytes_old = bytes_all = 0
    ids: list[str] = []
    ref = db.collection(f"{prefix}enriched_matches")
    last = None
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        while True:                     # paginado por id: la colección entera, de 500 en 500
            q = ref.order_by("__name__").limit(500)
            if last is not None:
                q = q.start_after(last)
            page = list(q.stream())
            if not page:
                break
            for snap in page:
                data = snap.to_dict() or {}
                line = json.dumps({"id": snap.id, "data": encode(data)}, ensure_ascii=False, default=str)
                size = len(line.encode("utf-8"))
                bytes_all += size
                kinds[kind(data.get("match_date"))] += 1
                c = classify(data, cutoff)
                counts[c] += 1
                if c == "antiguo":
                    fh.write(line + "\n")
                    ids.append(snap.id)
                    bytes_old += size
                    status_old[str(data.get("status") or "sin estado")[:20]] += 1
                    by_month[parse_date(data.get("match_date")).strftime("%Y-%m")] += 1
            last = page[-1]
    sha = hashlib.sha256(open(path, "rb").read()).hexdigest()
    total = sum(counts.values())
    manifest = {"exported_at": now.isoformat(), "collection": "enriched_matches", "cutoff": cutoff.isoformat(),
                "cutoff_days": days, "total_docs": total, "counts": dict(counts), "match_date_types": dict(kinds),
                "exported_docs": len(ids), "file": os.path.basename(path), "sha256": sha,
                "json_bytes_exported": bytes_old, "json_bytes_all": bytes_all, "ids": sorted(ids)}
    with open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False)
    print(f"Corte: match_date anterior a {cutoff.date().isoformat()} ({days} días)")
    print(f"Documentos: {total} · antiguos {counts['antiguo']} · recientes {counts['reciente']}"
          f" · sin fecha legible {counts['sin_fecha']}")
    print(f"Tipo de match_date: {dict(kinds)}")
    print(f"Antiguos por estado: {dict(status_old.most_common())}")
    print(f"Antiguos por mes: {dict(sorted(by_month.items()))}")
    print(f"Datos (JSON): exportado {bytes_old / 2**20:.1f} MiB de {bytes_all / 2**20:.1f} MiB")
    print(f"Fichero comprimido: {os.path.getsize(path) / 2**20:.1f} MiB · exportados {len(ids)}"
          f" (= antiguos: {len(ids) == counts['antiguo']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
