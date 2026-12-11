"""Exporta las colecciones de copia (*_backup_*) de Firestore a ficheros comprimidos (11-dic, dejar el
tamaño por debajo de 1 GiB). SOLO LECTURA: no borra ni cambia nada.

Cada colección → OUT_DIR/{colección sin prefijo}.jsonl.gz, una línea por documento:
  {"id": "...", "data": {...}}  con los tipos de Firestore marcados para poder restaurarlos tal cual:
  fecha → {"__ts__": ISO}, referencia → {"__ref__": ruta}, bytes → {"__bytes__": base64},
  punto → {"__geo__": [lat, lon]}. Las subcolecciones no se exportan (se avisa si las hay).
Además OUT_DIR/manifest.json con documentos y sha256 de cada fichero. El workflow lo cifra todo antes de
subirlo (el repositorio es público).
Coste: una lectura por documento (~23.000, una sola vez).
Log: nombre de colección (sin prefijo) y números; nada de ids ni datos.
Entorno: OUT_DIR, FIRESTORE_COLLECTION_PREFIX, GOOGLE_CLOUD_PROJECT.
"""
import base64
import datetime as dt
import gzip
import hashlib
import json
import os
import re
import sys

BACKUP_RE = re.compile(r"^[a-z_]+_backup_[0-9]{8}(_[a-z0-9]+)?$")


def encode(v):
    if isinstance(v, dict):
        return {k: encode(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [encode(x) for x in v]
    if isinstance(v, dt.datetime):
        return {"__ts__": v.isoformat()}
    if isinstance(v, bytes):
        return {"__bytes__": base64.b64encode(v).decode()}
    if hasattr(v, "latitude") and hasattr(v, "longitude"):
        return {"__geo__": [v.latitude, v.longitude]}
    if hasattr(v, "path") and hasattr(v, "parent"):
        return {"__ref__": v.path}
    return v


def backup_collections(names: list[str], prefix: str) -> list[tuple[str, str]]:
    """[(id real, nombre sin prefijo)] de las colecciones de copia."""
    out = []
    for cid in names:
        short = cid[len(prefix):] if prefix and cid.startswith(prefix) else cid
        if (not prefix or cid.startswith(prefix)) and BACKUP_RE.match(short):
            out.append((cid, short))
    return sorted(out, key=lambda t: t[1])


def main() -> int:
    from google.cloud import firestore
    out_dir = os.environ.get("OUT_DIR", "backup_export")
    prefix = os.environ.get("FIRESTORE_COLLECTION_PREFIX", "")
    db = firestore.Client(project=os.environ.get("GOOGLE_CLOUD_PROJECT"))
    os.makedirs(out_dir, exist_ok=True)
    manifest = {"exported_at": dt.datetime.now(dt.timezone.utc).isoformat(), "collections": {}}
    total = 0
    for cid, short in backup_collections([c.id for c in db.collections()], prefix):
        path = os.path.join(out_dir, f"{short}.jsonl.gz")
        n, subcols, cursor = 0, 0, None
        with gzip.open(path, "wt", encoding="utf-8") as fh:
            while True:
                q = db.collection(cid).order_by("__name__").limit(500)
                if cursor is not None:
                    q = q.start_after(cursor)
                page = list(q.stream())
                for snap in page:
                    fh.write(json.dumps({"id": snap.id, "data": encode(snap.to_dict() or {})},
                                        ensure_ascii=False, separators=(",", ":")) + "\n")
                    n += 1
                    if n <= 3:
                        subcols += sum(1 for _ in snap.reference.collections())
                if len(page) < 500:
                    break
                cursor = page[-1]
        sha = hashlib.sha256(open(path, "rb").read()).hexdigest()
        manifest["collections"][short] = {"docs": n, "file": os.path.basename(path), "sha256": sha,
                                          "bytes": os.path.getsize(path)}
        total += n
        print(f"{short:40} {n:>7} docs  {os.path.getsize(path) / 2**20:7.2f} MiB"
              + ("  (¡tiene subcolecciones, no exportadas!)" if subcols else ""))
    json.dump(manifest, open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8"), indent=1)
    print(f"\nTotal: {len(manifest['collections'])} colecciones, {total} documentos. Nada borrado.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
