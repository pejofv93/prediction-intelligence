"""Exporta a ficheros comprimidos lo que se va a archivar de Polymarket (22-dic, OK del usuario: dejar
Firestore por debajo de 1 GiB). SOLO LECTURA: no borra ni cambia nada.

  - poly_price_history con timestamp anterior a hoy − CORTE_DIAS (30): una consulta por rango de
    timestamp (una lectura por documento exportado).
  - poly_markets cerrados: closed == True, o end_date ya pasada (Polymarket está en pausa: muchos
    mercados terminaron después del último escaneo y siguen con closed=false). Se lee la colección
    entera (una lectura por documento) y solo se exportan los cerrados.
Las predicciones (poly_predictions) NO se tocan.

Salida en OUT_DIR (el workflow la cifra entera para bajarla al PC):
  - poly_price_history_old.jsonl.gz y poly_markets_closed.jsonl.gz: una línea por documento
    {"id": ..., "data": {...}} con los tipos de Firestore marcados (firestore_backup_export.encode);
  - manifest.json: corte, recuentos, bytes, sha256 de cada fichero y de su lista de ids ordenados.
En IDS_DIR (va a la caché privada de Actions, no al artefacto público) las dos listas de ids, para
que poly_archive_delete.py borre exactamente eso sin volver a leer.
Log: solo números. Entorno: OUT_DIR, IDS_DIR, CORTE_DIAS, FIRESTORE_COLLECTION_PREFIX,
GOOGLE_CLOUD_PROJECT.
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


def ids_sha(ids) -> str:
    return hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()


def as_utc(v):
    if isinstance(v, dt.datetime):
        return v if v.tzinfo else v.replace(tzinfo=dt.timezone.utc)
    if isinstance(v, str) and v:
        try:
            d = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    return None


def market_closed(data: dict, now: dt.datetime) -> str | None:
    """Motivo por el que el mercado está cerrado, o None si sigue abierto / sin fecha."""
    if data.get("closed") is True:
        return "closed"
    end = as_utc(data.get("end_date"))
    if end is not None and end < now:
        return "end_date_pasada"
    return None


def _write(path: str, snaps_data) -> tuple[list[str], int]:
    ids, size = [], 0
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        for sid, data in snaps_data:
            line = json.dumps({"id": sid, "data": encode(data)}, ensure_ascii=False, default=str)
            fh.write(line + "\n")
            ids.append(sid)
            size += len(line.encode("utf-8"))
    return ids, size


def _sha_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    from google.cloud import firestore
    from google.cloud.firestore_v1.base_query import FieldFilter
    out_dir = os.environ.get("OUT_DIR", "poly_archive")
    ids_dir = os.environ.get("IDS_DIR", "poly_archive_ids")
    days = int(os.environ.get("CORTE_DIAS", "30"))
    if not 30 <= days <= 3650:
        print("CORTE_DIAS fuera de 30-3650")
        return 1
    prefix = os.environ.get("FIRESTORE_COLLECTION_PREFIX", "")
    db = firestore.Client(project=os.environ.get("GOOGLE_CLOUD_PROJECT"))
    now = dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(days=days)
    os.makedirs(out_dir, exist_ok=True)
    os.makedirs(ids_dir, exist_ok=True)
    manifest = {"exported_at": now.isoformat(), "cutoff_days": days, "cutoff": cutoff.isoformat()}

    if os.environ.get("SOLO_CONTAR") == "si":
        # Solo recuentos (count(): ~1 lectura por cada 1.000 entradas de índice), sin exportar nada.
        def cnt(q) -> int:
            return int(q.count().get()[0][0].value)
        ph, pm = db.collection(f"{prefix}poly_price_history"), db.collection(f"{prefix}poly_markets")
        print(f"poly_price_history: total {cnt(ph)} · anteriores a {cutoff.date()} "
              f"{cnt(ph.where(filter=FieldFilter('timestamp', '<', cutoff)))}")
        print(f"poly_markets: total {cnt(pm)} · closed=true {cnt(pm.where(filter=FieldFilter('closed', '==', True)))}"
              f" · end_date pasada {cnt(pm.where(filter=FieldFilter('end_date', '<', now)))}")
        return 0

    # 1. Historial de precios anterior al corte (consulta por rango: solo se leen esos).
    ph = db.collection(f"{prefix}poly_price_history")
    by_month = Counter()

    def price_rows():
        last = None
        while True:
            q = ph.where(filter=FieldFilter("timestamp", "<", cutoff)).order_by("timestamp") \
                  .order_by("__name__").limit(500)
            if last is not None:
                q = q.start_after(last)
            page = list(q.stream())
            if not page:
                return
            for s in page:
                d = s.to_dict() or {}
                ts = as_utc(d.get("timestamp"))
                by_month[ts.strftime("%Y-%m") if ts else "sin fecha"] += 1
                yield s.id, d
            last = page[-1]
    path_p = os.path.join(out_dir, "poly_price_history_old.jsonl.gz")
    ids_p, bytes_p = _write(path_p, price_rows())
    total_p = int(ph.count().get()[0][0].value)
    manifest["poly_price_history"] = {
        "file": os.path.basename(path_p), "sha256": _sha_file(path_p), "exported": len(ids_p),
        "total_docs": total_p, "json_bytes": bytes_p, "ids_sha256": ids_sha(ids_p), "by_month": dict(by_month)}
    print(f"poly_price_history: {len(ids_p)} anteriores a {cutoff.date()} de {total_p} · "
          f"{bytes_p / 2**20:.1f} MiB de datos (JSON) · por mes {dict(sorted(by_month.items()))}")

    # 2. Mercados cerrados (lectura de la colección entera, se exportan solo los cerrados).
    pm = db.collection(f"{prefix}poly_markets")
    reasons, total_m = Counter(), 0
    closed_rows: list = []
    last = None
    while True:
        q = pm.order_by("__name__").limit(500)
        if last is not None:
            q = q.start_after(last)
        page = list(q.stream())
        if not page:
            break
        for s in page:
            total_m += 1
            d = s.to_dict() or {}
            why = market_closed(d, now)
            reasons[why or "abierto/sin fecha"] += 1
            if why:
                closed_rows.append((s.id, d))
        last = page[-1]
    path_m = os.path.join(out_dir, "poly_markets_closed.jsonl.gz")
    ids_m, bytes_m = _write(path_m, closed_rows)
    manifest["poly_markets"] = {
        "file": os.path.basename(path_m), "sha256": _sha_file(path_m), "exported": len(ids_m),
        "total_docs": total_m, "json_bytes": bytes_m, "ids_sha256": ids_sha(ids_m), "reasons": dict(reasons)}
    print(f"poly_markets: {len(ids_m)} cerrados de {total_m} · {bytes_m / 2**20:.1f} MiB de datos (JSON) · "
          f"{dict(reasons)}")

    with open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=1)
    for name, ids in (("poly_price_history", ids_p), ("poly_markets", ids_m)):
        with open(os.path.join(ids_dir, f"{name}.ids"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(sorted(ids)) + "\n")
    print(f"Huellas de ids: poly_price_history {manifest['poly_price_history']['ids_sha256']} · "
          f"poly_markets {manifest['poly_markets']['ids_sha256']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
